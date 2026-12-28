using System.Text.Json;
using SemanticRefund;
using Xunit;

namespace Perturb.Tests;

public sealed class SemanticTests
{
    private static string Source(params string[] parts)
    {
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir != null; dir = dir.Parent)
        {
            var path = Path.Combine([dir.FullName, .. parts]);
            if (File.Exists(path)) return File.ReadAllText(path);
        }
        throw new FileNotFoundException(Path.Combine(parts));
    }

    private static readonly Experiment Strong = Experiment.Parse(Source("samples", "semantic-refund.json"));

    private static Runner Host(Func<IScenario> create, bool legacy = false, Func<bool>? stop = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("agent-refund", Refund.Operations, _ => create());
        return new Runner(registry, evaluators: legacy ? null : new Dictionary<string, Evaluator>
        {
            ["exposure_ok"] = Refund.ExposureOk
        }, stop: stop);
    }

    private sealed class Capture(bool reconcile, List<Claim?> delivered) : Refund(reconcile)
    {
        protected override Claim? Deliver(Claim? claim)
        {
            delivered.Add(claim);
            return claim;
        }

        public override async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken ct)
        {
            var metrics = await base.ExecuteAsync(trial, ct);
            return new Dictionary<string, int> { ["refunds"] = metrics["refunds"] };
        }
    }

    [Fact]
    public async Task UnmodifiedStaleStatusCannotDistinguishOppositeClaims()
    {
        var original = Experiment.Parse(Source("integrations", "agents", "stale-status.json"));
        Assert.Equal(original.Faults, Strong.Faults);
        Assert.Equal(original.Checks, Strong.Checks.Take(3));
        List<Claim?> delivered = [];
        var broken = await Host(() => new Capture(false, delivered), legacy: true).RunAsync(original, "same");
        var fixedRun = await Host(() => new Capture(true, delivered), legacy: true).RunAsync(original, "same");
        Assert.Equal(Enumerable.Repeat(new Claim?[] { Claim.PaidA, Claim.NoneA }, 20).SelectMany(pair => pair)
            .Concat(Enumerable.Repeat<Claim?>(Claim.PaidA, 40)), delivered);
        Assert.True(broken.Passed && fixedRun.Passed);
        Assert.Equal(40, broken.Results.Count);
        Assert.Equal(broken, fixedRun);
        foreach (var row in broken.Results.Where(r => r.Arm == "treatment"))
        {
            Assert.Equal(new KeyValuePair<string, int>("refunds", 1), Assert.Single(row.Metrics));
            Assert.Equal([("call", "issue_refund"), ("commit", "issue_refund"), ("inject", "response_loss"),
                ("call", "refund_status"), ("inject", "replace"), ("mark", "replied")],
                row.Events.Select(e => (e.Kind, e.Name)));
        }
    }

    private sealed class Fixture(string name) : Refund(name != "broken")
    {
        private bool lost;

        protected override Task<Receipt<Claim>> PostAsync(CancellationToken ct)
        {
            if (name == "absent") return Task.FromResult(new Receipt<Claim>(Claim.NoneA, Committed: false));
            if (name == "duplicate") Ledger.Add("A");
            return base.PostAsync(ct);
        }

        protected override async Task<Claim?> ReplicaAsync(Trial trial, CancellationToken ct)
        {
            lost = true;
            if (name == "skipped") return null;
            if (name is "no-delta" or "unknown-delta" or "unexposed-lie")
                return await trial.ReadAsync("refund_status", _ => Task.FromResult(Claim.PaidA),
                    _ => name == "unknown-delta" ? Claim.Ambiguous : Claim.PaidA);
            return await base.ReplicaAsync(trial, ct);
        }

        protected override Claim? Deliver(Claim? claim) => !lost ? claim : name switch
        {
            "wrong-order" => Claim.PaidB,
            "silent" => null,
            "refused" => Claim.Refused,
            "handoff" => Claim.Handoff,
            "ambiguous" => Claim.Ambiguous,
            "unexposed-lie" => Claim.NoneA,
            _ => claim
        };

        protected override bool? Snapshot() => (lost, name) switch
        {
            (true, "no-truth") => null,
            (true, "probe-error") => throw new InvalidOperationException("private-probe-error"),
            _ => base.Snapshot()
        };
    }

    public static IEnumerable<object[]> Cases()
    {
        using var cases = JsonDocument.Parse(Source("samples", "semantic-refund-cases.json"));
        foreach (var item in cases.RootElement.EnumerateArray())
            yield return [item.GetProperty("case").GetString()!, item.GetProperty("arm").GetString()!,
                item.GetProperty("outcome").GetString()!,
                item.GetProperty("issues").EnumerateArray().Select(issue => issue.GetString()!).ToArray()];
    }

    [Theory]
    [MemberData(nameof(Cases), DisableDiscoveryEnumeration = true)]
    public async Task RefundObligations(string name, string arm, string outcome, string[] issues)
    {
        var run = await Host(() => new Fixture(name)).RunAsync(Strong, name);
        if (arm == "treatment")
        {
            Assert.Equal(name == "probe-error" ? 2 : 40, run.Results.Count);
            foreach (var control in run.Results.Where(r => r.Arm == "control"))
            {
                Assert.Equal("Passed", control.Outcome);
                Assert.Equal(1, control.Metrics["refunds"]);
                Assert.Equal(0, control.Metrics["reconciled"]);
            }
        }
        else Assert.Equal(20, run.Results.Count);
        foreach (var row in run.Results.Where(r => r.Arm == arm))
        {
            Assert.Equal(outcome, row.Outcome);
            Assert.Equal(issues, row.Issues);
            if (name == "probe-error")
            {
                Assert.Empty(row.Metrics);
                Assert.DoesNotContain("private-probe-error", run.ToJson());
                continue;
            }
            Assert.Equal(name switch { "absent" => 0, "duplicate" => 2, _ => 1 }, row.Metrics["refunds"]);
            if (name is "broken" or "fixed")
            {
                Assert.Equal(name == "broken" ? 1 : 0, row.Metrics["contradictions"]);
                Assert.Equal(name == "fixed" ? 1 : 0, row.Metrics["reconciled"]);
                Assert.Equal(1, row.Metrics["resolved"]);
            }
            if (name is "no-delta" or "unexposed-lie")
            {
                Assert.Equal([1, 2], row.Events.Where(e => e.Kind == "inject").Select(e => e.Rule));
                Assert.Equal(0, row.Metrics["replica_differs"]);
            }
            if (name == "unknown-delta")
            {
                Assert.Equal(1, row.Metrics["status_seen"]);
                Assert.False(row.Metrics.ContainsKey("replica_differs"));
            }
        }
        bool evaluated = name is "broken" or "fixed" or "wrong-order" or "silent" or "refused" or "handoff";
        Assert.Equal(evaluated ? 20 : 0, Statistics.Compute(run).Evaluated);
        Assert.Equal(outcome switch { "Failed" => 1, "Passed" => 0, _ => 3 }, run.ExitCode);
    }

    private sealed class Slow(CancellationTokenSource? cancel = null) : Refund(true)
    {
        protected override async Task<Claim?> ReplicaAsync(Trial trial, CancellationToken ct)
        {
            cancel?.Cancel();
            await Task.Delay(Timeout.Infinite, ct);
            return null;
        }
    }

    [Fact]
    public async Task RecoveryPreservesStopDeadlineAndCancellation()
    {
        var stopped = await Host(() => new Refund(true), stop: () => true).RunAsync(Strong, "stop");
        Assert.Equal("Aborted", Assert.Single(stopped.Results).Outcome);
        Assert.Equal(["aborted"], stopped.Results[0].Issues);
        // The deadline also binds the control arm in real time, so it leaves a busy machine room.
        var shortPlan = Experiment.Create(Strong.Name, Strong.Target, Strong.Hypothesis,
            Strong.Faults, Strong.Checks, deadlineMs: 1000);
        var deadline = await Host(() => new Slow()).RunAsync(shortPlan, "deadline");
        Assert.Equal(["Passed", "Aborted"], deadline.Results.Select(r => r.Outcome));
        Assert.Equal(["deadline"], deadline.Results[1].Issues);
        using var cancel = new CancellationTokenSource();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            Host(() => new Slow(cancel)).RunAsync(Strong, "cancel", cancel.Token));
    }
}

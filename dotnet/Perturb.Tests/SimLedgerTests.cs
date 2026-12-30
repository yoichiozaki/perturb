using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

public sealed class SimLedgerTests
{
    private static readonly JsonNode Vectors = JsonNode.Parse(File.ReadAllBytes(
        Path.Combine(FactsTests.Root.FullName, "conformance", "sim-ledger.json")))!;

    private sealed class Host(Func<Trial, Task<IReadOnlyDictionary<string, int>>> scenario) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            scenario(trial);
    }

    private static Task<Run> ExecuteAsync(string definition, string variant,
        Func<Trial, Task<IReadOnlyDictionary<string, int>>> scenario)
    {
        var registry = new ScenarioRegistry();
        registry.Register("payments", new Dictionary<string, OperationKind>
        {
            ["issue_refund"] = OperationKind.Write,
            ["refund_status"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
            ["reverse"] = OperationKind.Write,
            ["status"] = OperationKind.Read,
            ["audit"] = OperationKind.Read
        }, _ => new Host(scenario));
        var runner = new Runner(registry);
        return runner.RunAsync(runner.Parse(Vectors[definition]!.ToJsonString()), variant);
    }

    public static TheoryData<string> Refunds() =>
        [.. Vectors["refunds"]!.AsArray().Select(c => c!["variant"]!.GetValue<string>())];

    [Theory]
    [MemberData(nameof(Refunds))]
    public async Task LostRefundReply(string variant)
    {
        var c = Vectors["refunds"]!.AsArray().Single(r => r!["variant"]!.GetValue<string>() == variant)!;
        var run = await ExecuteAsync("refund", variant, async trial =>
        {
            var ledger = variant == "dict" ? null : new SimLedger(trial);
            var replica = ledger?.Replica(5000);
            Dictionary<int, int> counts = [];
            async Task IssueAsync()
            {
                if (ledger is not null)
                {
                    await ledger.PostAsync("issue_refund", 1, 3500, key: variant == "fixed" ? "order-1" : null);
                    return;
                }
                // Negative control: immediately visible state hides the unsafe retry.
                await trial.WriteAsync("issue_refund", _ =>
                {
                    counts[1] = counts.GetValueOrDefault(1) + 1;
                    trial.Observe(new Fact("post", 1, 3500, counts[1]));
                    return Task.FromResult(new Receipt<bool>(true, true));
                });
            }

            try { await IssueAsync(); }
            catch (InjectedFault fault) when (fault.Kind == "response_loss")
            {
                int visible = replica is null
                    ? await trial.ReadAsync("refund_status", _ => Task.FromResult(counts.GetValueOrDefault(1)),
                        _ => throw new InvalidOperationException())
                    : (await replica.ReadAsync("refund_status", subject: 1)).Count;
                if (visible == 0) await IssueAsync();
            }
            if (ledger is null) trial.Observe(new Fact("ledger"));
            else ledger.Seal();
            return new Dictionary<string, int> { ["refunds"] = ledger?.Revision ?? counts[1] };
        });
        Assert.All(run.Results, row => Assert.Null(row.Error));
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        var control = run.Results[0];
        var treatment = run.Results[1];
        Assert.Equal("Passed", control.Outcome);
        Assert.Equal(1, control.Metrics["refunds"]);
        int posts = c["posts"]!.GetValue<int>();
        Assert.Equal(posts, treatment.Metrics["refunds"]);
        Assert.Equal(variant == "broken" ? ["check-1"] : Array.Empty<string>(), treatment.Issues);
        Assert.Equal(Enumerable.Repeat("post", posts).Append("ledger"), treatment.Facts.Select(f => f.Role));
        List<(string, string)> events =
        [
            ("call", "issue_refund"), ("commit", "issue_refund"), ("inject", "response_loss"), ("call", "refund_status")
        ];
        if (c["attempts"]!.GetValue<int>() == 2) events.Add(("call", "issue_refund"));
        if (posts == 2) events.Add(("commit", "issue_refund"));
        Assert.Equal(events, treatment.Events.Select(e => (e.Kind, e.Name)));
    }

    [Theory]
    [InlineData("post")]
    [InlineData("seal")]
    public async Task SwallowedFactErrorStillEndsTheArm(string defect)
    {
        var run = await ExecuteAsync("refund", defect, async trial =>
        {
            var ledger = new SimLedger(trial);
            if (defect == "post")
            {
                // A valid slot, but this definition declares only subject 1.
                await Assert.ThrowsAsync<FormatException>(() => ledger.PostAsync("issue_refund", 2, 3500));
            }
            else
            {
                ledger.Seal();
                Assert.Throws<FormatException>(ledger.Seal);
            }
            return new Dictionary<string, int> { ["refunds"] = ledger.Revision };
        });
        var row = Assert.Single(run.Results);
        Assert.Equal("incomplete", run.Verdict);
        Assert.Equal("Infrastructure Error", row.Outcome);
        Assert.Empty(row.Metrics);
        Assert.Empty(row.Facts);
    }

    public static TheoryData<string> Cases() =>
        [.. Vectors["cases"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    private static Entry EntryOf(JsonNode e) => new(e["id"]!.GetValue<int>(), e["key"]?.GetValue<string>(),
        e["subject"]!.GetValue<int>(), e["amount"]!.GetValue<int>(), e["actor"]!.GetValue<int>(),
        e["revision"]!.GetValue<int>(), e["committed_at"]!.GetValue<int>(), e["reversed_at"]?.GetValue<int>());

    private static Fact FactOf(JsonNode f) => new(f["role"]!.GetValue<string>(), f["subject"]?.GetValue<int>() ?? 0,
        f["value"]?.GetValue<int>() ?? 0, f["revision"]?.GetValue<int>() ?? 0, f["actor"]?.GetValue<int>() ?? 0,
        Anchor: f["anchor"]!.GetValue<int>(), Call: f["call"]?.GetValue<int>() ?? 0);

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task LedgerHistory(string name)
    {
        var c = Vectors["cases"]!.AsArray().Single(r => r!["name"]!.GetValue<string>() == name)!;
        var options = c["options"]!.AsObject();
        string? Role(string key, string fallback) =>
            options.TryGetPropertyValue(key, out var role) ? role?.GetValue<string>() : fallback;
        Entry Expected(JsonNode key) => EntryOf(c["entries"]![key.GetValue<string>()]!);

        var run = await ExecuteAsync("sequence", name, async trial =>
        {
            var ledger = new SimLedger(trial, Role("post_role", "post"), Role("reversal_role", "reversal"),
                Role("seal_role", "ledger"), options["key_ttl_ms"]?.GetValue<int>());
            Assert.Equal(0, ledger.Revision);
            List<(IReadOnlyList<Entry> Seen, JsonNode Names)> snapshots = [];
            foreach (var item in c["steps"]!.AsArray())
            {
                var step = item!;
                if (step["advance"] is { } advance) await trial.Clock.SleepAsync(advance.GetValue<int>());
                else if (step["probe"] is { } probe)
                    Assert.Equal(step["live"]!.GetValue<bool>(), ledger.Committed(probe.GetValue<string>()));
                else if (step["read"] is { } read)
                {
                    var view = ledger.Replica(read.GetValue<int>());
                    var seen = await view.ReadAsync("status", step["subject"]?.GetValue<int>(), "R");
                    snapshots.Add((seen, step["entries"]!));
                }
                else
                {
                    var operation = step["post"] is { } post
                        ? ledger.PostAsync("post", post["subject"]!.GetValue<int>(), post["amount"]!.GetValue<int>(),
                            post["actor"]?.GetValue<int>() ?? 0, post["key"]?.GetValue<string>(),
                            post["expected_revision"]?.GetValue<int>(), "W")
                        : ledger.ReverseAsync("reverse", step["reverse"]!.GetValue<int>(), "W");
                    if (step["error"] is { } error)
                    {
                        var thrown = await Record.ExceptionAsync(() => operation);
                        Assert.Equal(error.GetValue<string>(), thrown?.GetType().Name);
                    }
                    else Assert.Equal(Expected(step["entry"]!), await operation);
                    Assert.Equal(step["revision"]!.GetValue<int>(), ledger.Revision);
                }
            }
            ledger.Seal();
            snapshots.Add((await ledger.Replica(0).ReadAsync("audit"), c["primary"]!));
            // Compare after all changes: an earlier snapshot must not show a later reversal.
            foreach (var (seen, names) in snapshots)
                Assert.Equal(names.AsArray().Select(k => Expected(k!)), seen);
            return new Dictionary<string, int>();
        });
        Assert.All(run.Results, row => Assert.Null(row.Error));
        Assert.Equal("passed", run.Verdict);
        foreach (var row in run.Results)
        {
            Assert.Equal(c["facts"]!.AsArray().Select(f => FactOf(f!)), row.Facts);
            Assert.Equal(c["commits"]!.AsArray().Select(n => n!.GetValue<int>()),
                row.Events.Where(e => e.Kind == "commit").Select(e => e.Call!.Value));
            Assert.DoesNotContain(row.Events, e => e.Kind == "unknown");
            foreach (var e in row.Events.Where(e => e.Name is "post" or "reverse" or "status"))
                Assert.Equal(e.Name == "status" ? "R" : "W", e.Agent);
        }
    }

    [Fact]
    public async Task BadInputsAndRevisionOverflowDoNotDispatch()
    {
        var run = await ExecuteAsync("sequence", "limits", async trial =>
        {
            var ledger = new SimLedger(trial, postRole: null, reversalRole: null, keyTtlMs: int.MaxValue);
            Assert.Throws<ArgumentOutOfRangeException>(() => new SimLedger(trial, keyTtlMs: -1));
            Assert.Throws<ArgumentOutOfRangeException>(() => ledger.Replica(-1));
            foreach (int value in new[] { -1, 256 })
            {
                await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => ledger.PostAsync("post", value, 1));
                await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => ledger.PostAsync("post", 1, 1, actor: value));
                await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() =>
                    ledger.PostAsync("post", 1, 1, expectedRevision: value));
                await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => ledger.Replica(0).ReadAsync("status", value));
            }
            foreach (int amount in new[] { -1, 1_000_001 })
                await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => ledger.PostAsync("post", 1, amount));

            await trial.Clock.SleepAsync(1);
            for (int n = 0; n < 255; ++n)
                await ledger.PostAsync("post", n, 1, key: n == 0 ? "K" : null, expectedRevision: n);
            Assert.True(ledger.Committed("K"));
            await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => ledger.PostAsync("post", 0, 0));
            await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => ledger.ReverseAsync("reverse", 1));
            Assert.Equal(255, ledger.Revision);
            var primary = await ledger.Replica(0).ReadAsync("audit");
            Assert.Equal(255, primary.Count);
            Assert.All(primary, e => Assert.Null(e.ReversedAt));
            return new Dictionary<string, int>();
        });
        Assert.All(run.Results, row => Assert.Null(row.Error));
        Assert.Equal("passed", run.Verdict);
        Assert.All(run.Results, row => Assert.Equal(256, row.Events.Count(e => e.Kind == "call")));
    }
}

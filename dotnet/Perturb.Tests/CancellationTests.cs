using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// A request cancelled while its call owes an injection ends its arm as Infrastructure Error (#48), with the shared
/// cases of conformance/cancellation.json, and a child that its arm cancels is joined before the arm is judged.
/// </summary>
public sealed class CancellationTests
{
    private static readonly JsonNode Vectors = Load();

    // A gather hands each member its turn through the thread pool while a request bound runs in real time; a pool
    // starved at the start of a parallel mutation baseline delayed a turn past the bound, and the arm was Not
    // Exercised. Threads up to this floor start at once instead of at the pool's injection rate.
    static CancellationTests()
    {
        ThreadPool.GetMinThreads(out int workers, out int completion);
        ThreadPool.SetMinThreads(Math.Max(workers, 64), completion);
    }

    private static JsonNode Load()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "cancellation.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "cancellation.json")))!;
    }

    private static readonly Dictionary<string, OperationKind> Operations = new()
    {
        ["x"] = OperationKind.Call,
        ["y"] = OperationKind.Call,
    };

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static Runner Create(JsonArray steps, IEnumerable<string> kinds)
    {
        var registry = new ScenarioRegistry();
        registry.Register("cancel", Operations, _ => new Lambda(async (t, _) =>
        {
            int errors = 0;
            async Task CallAsync(JsonNode step)
            {
                string name = step["call"]!.GetValue<string>();
                try
                {
                    if (step["bound"] is { } bound)
                    {
                        using var request = new CancellationTokenSource(bound.GetValue<int>());
                        await new Port(t).CallAsync(name, _ => Task.FromResult("ok"), cancellationToken: request.Token);
                    }
                    else
                    {
                        await t.CallAsync(name, _ => Task.FromResult("ok"));
                    }
                }
                catch (Exception)
                {
                    Interlocked.Increment(ref errors);
                }
            }
            foreach (var step in steps)
            {
                if (step!["gather"] is JsonArray members)
                    await t.GatherAsync(members.Select(m => (Func<CancellationToken, Task>)(_ => CallAsync(m!))).ToArray());
                else
                    await CallAsync(step);
            }
            return new Dictionary<string, int> { ["errors"] = errors };
        }));
        var handlers = kinds.ToDictionary(k => k, _ => (FaultHandler)(async (_, ct) =>
        {
            await Task.Delay(Timeout.Infinite, ct);
            return FaultEffect.Continue;
        }));
        return new Runner(registry, handlers);
    }

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var c in Vectors["cases"]!.AsArray()) data.Add(c!["name"]!.GetValue<string>());
        return data;
    }

    private static string Format(TraceEvent e) =>
        string.Join(' ', new[] { e.Kind, e.Name }.Concat(e.Exposure is { } exposure ? [exposure] : []));

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task ACancelledRequestThatOwesAnInjectionEndsItsArm(string name)
    {
        var c = Vectors["cases"]!.AsArray().Single(v => v!["name"]!.GetValue<string>() == name)!;
        var kinds = c["kinds"]!.AsArray().Select(k => k!.GetValue<string>()).ToArray();
        var plan = Experiment.Parse(c["definition"]!.ToJsonString(), kinds.ToHashSet());
        var run = await Create(c["steps"]!.AsArray(), kinds).RunAsync(plan);
        Assert.Equal(c["rows"]!.AsArray().Select(r => r!.GetValue<string>()), run.Results.Select(r => r.Outcome));
        Assert.Equal(c["events"]!.AsArray().Select(e => e!.GetValue<string>()), run.Results[^1].Events.Select(Format));
        // The runtime's own reader accepts every record it writes, and refuses a completed arm that ended before its
        // selected injections.
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
        if (c["forged"] is not JsonObject forged) return;
        var document = JsonNode.Parse(run.ToJson())!;
        var row = document["results"]!.AsArray()[^1]!.AsObject();
        foreach (var (key, value) in forged)
        {
            if (key == "events")
            {
                var kept = row["events"]!.AsArray().Take(value!.GetValue<int>()).Select(e => e!.DeepClone()).ToArray();
                row["events"] = new JsonArray(kept);
            }
            else
            {
                row[key] = value!.DeepClone();
            }
        }
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
    }

    private static readonly Experiment Child = Experiment.Parse("""
        {"apiVersion": "perturb.dev/v1", "name": "cancel-child", "target": "cancel",
         "hypothesis": "A child that its arm cancels is joined before the arm is judged.", "trials": 2, "seed": 0,
         "faults": [{"operation": "x", "kind": "fail"}], "checks": [{"kind": "max", "metric": "errors", "limit": 0}]}
        """);

    // The scenario forks a child that waits for the scenario's release, then calls x: in a treatment the fail
    // escapes, the arm cancels the child, and the child cleans up for 10 ms and, with stops, stops the arm.
    private static Runner Children(bool stops, List<int> cleaned, List<int> seen)
    {
        var registry = new ScenarioRegistry();
        registry.Register("cancel", Operations, _ => new Lambda(async (t, _) =>
        {
            lock (seen) seen.Add(cleaned.Count);
            var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var child = t.Fork(async ct =>
            {
                try
                {
                    started.SetResult();
                    await release.Task.WaitAsync(ct);
                }
                catch (OperationCanceledException)
                {
                    await Task.Delay(10, CancellationToken.None);
                    lock (cleaned) cleaned.Add(t.Number);
                    if (stops) t.Stop();
                    throw;
                }
            });
            await started.Task;
            await t.CallAsync("x", _ => Task.FromResult("ok"));
            release.SetResult();
            await child;
            return new Dictionary<string, int> { ["errors"] = 0 };
        }));
        return new Runner(registry);
    }

    [Fact]
    public async Task AChildThatStopsWhenItsArmCancelsItAbortsTheArm()
    {
        List<int> cleaned = [], seen = [];
        var run = await Children(stops: true, cleaned, seen).RunAsync(Child);
        Assert.Equal(["Passed", "Aborted"], run.Results.Select(r => r.Outcome));
        Assert.Equal(["aborted"], run.Results[^1].Issues);
        Assert.Equal([1], cleaned);
    }

    [Fact]
    public async Task AChildThatTheArmCancelsCleansUpBeforeTheNextArm()
    {
        List<int> cleaned = [], seen = [];
        var run = await Children(stops: false, cleaned, seen).RunAsync(Child);
        Assert.Equal(["Passed", "Failed", "Passed", "Failed"], run.Results.Select(r => r.Outcome));
        Assert.Equal(["unhandled"], run.Results[^1].Issues);
        Assert.Equal([0, 0, 1, 1], seen);
        Assert.Equal([1, 2], cleaned);
    }

    [Fact]
    public async Task TheCallersCancellationWinsOverAnArmThatStopped()
    {
        using var caller = new CancellationTokenSource();
        var registry = new ScenarioRegistry();
        registry.Register("cancel", Operations, _ => new Lambda((t, _) =>
        {
            if (t.Arm == "treatment")
            {
                caller.Cancel();
                t.Stop();
            }
            return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["errors"] = 0 });
        }));
        var stopped = Experiment.Parse("""
            {"apiVersion": "perturb.dev/v1", "name": "cancel-stopped", "target": "cancel",
             "hypothesis": "The caller's cancellation wins over an arm that stopped.", "trials": 1, "seed": 0,
             "faults": [{"operation": "x", "kind": "fail"}], "checks": [{"kind": "max", "metric": "errors", "limit": 0}]}
            """);
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            () => new Runner(registry).RunAsync(stopped, cancellationToken: caller.Token));
    }

    [Fact]
    public async Task TheCallersCancellationInAJudgmentWinsOverALatchedDefect()
    {
        using var caller = new CancellationTokenSource();
        var registry = new ScenarioRegistry();
        registry.Register("cancel", Operations, _ => new Lambda(async (t, _) =>
        {
            await t.CallAsync("x", _ => Task.FromResult("ok"));
            if (t.Arm == "treatment")
            {
                // The defect latches although the scenario catches it.
                try { await t.CallAsync("unregistered", _ => Task.FromResult("ok")); }
                catch (InvalidOperationException) { }
            }
            return new Dictionary<string, int> { ["errors"] = 0 };
        }));
        var evaluators = new Dictionary<string, Evaluator>
        {
            ["judge"] = (observation, _) =>
            {
                if (observation.Arm == "treatment") caller.Cancel();
                return ValueTask.FromResult<bool?>(true);
            },
        };
        var latched = Experiment.Parse("""
            {"apiVersion": "perturb.dev/v1", "name": "cancel-latched", "target": "cancel",
             "hypothesis": "The caller's cancellation wins over an arm that a defect ends.", "trials": 1, "seed": 0,
             "faults": [{"operation": "x", "kind": "delay", "ms": 1}], "checks": [{"kind": "evaluator", "name": "judge"}]}
            """);
        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            () => new Runner(registry, evaluators: evaluators).RunAsync(latched, cancellationToken: caller.Token));
    }
}
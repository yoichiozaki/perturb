using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>Virtual time for the members of a gather (ADR 0065, #81).</summary>
public sealed class ConcurrentTests
{
    private static readonly DirectoryInfo Root = FindRoot();
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "concurrent.json")))!;
    private static readonly Dictionary<string, Task<JsonNode>> Runs = [];

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "concurrent.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir;
    }

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    public static TheoryData<string> RunNames() =>
        [.. Vectors["runs"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> Forgeries() =>
        [.. Vectors["forgeries"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    private static string Definition(JsonNode? changes)
    {
        var definition = Vectors["definition"]!.DeepClone().AsObject();
        foreach (var (key, value) in changes?.AsObject() ?? [])
        {
            if (value is null) definition.Remove(key);
            else definition[key] = value.DeepClone();
        }
        return definition.ToJsonString();
    }

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static Runner Host(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body)
    {
        var registry = new ScenarioRegistry();
        registry.Register("concurrent", Vectors["operations"]!.AsObject().ToDictionary(
            o => o.Key, o => Enum.Parse<OperationKind>(o.Value!.GetValue<string>(), ignoreCase: true)), _ => new Lambda(body));
        return new Runner(registry);
    }

    private static IReadOnlyDictionary<string, int> Calls(int calls) => new Dictionary<string, int> { ["calls"] = calls };

    // Each member interprets its script, as conformance/concurrent.json describes.
    private static Runner Scripted(JsonArray members) => Host(async (t, _) =>
    {
        int calls = 0;
        var scripts = members.Select(m => m!.AsArray().Select(s => (Step: s![0]!.GetValue<string>(), Argument: s[1]!))
            .ToArray()).ToArray();

        Func<CancellationToken, Task> Member(int index) => async ct =>
        {
            string agent = $"m{index + 1}";
            foreach (var (step, argument) in scripts[index])
            {
                if (step == "sleep")
                {
                    await t.Clock.SleepAsync(argument.GetValue<int>(), ct);
                    continue;
                }
                if (step == "loop")
                {
                    for (int i = 0; i < argument.GetValue<int>(); i++) await t.Clock.SleepAsync(1, ct);
                    continue;
                }
                if (step == "mark")
                {
                    t.Mark(argument.GetValue<string>(), agent);
                    continue;
                }
                Interlocked.Increment(ref calls);
                try
                {
                    if (step is "call" or "escape") await t.CallAsync(argument.GetValue<string>(), _ => Task.FromResult("ok"), agent);
                    else if (step == "write")
                        await t.WriteAsync(argument.GetValue<string>(), _ => Task.FromResult(new Receipt<bool>(true, true)), agent);
                    else
                        await t.CallAsync("slow", async c =>
                        {
                            await t.Clock.SleepAsync(argument.GetValue<int>(), c);
                            return "ok";
                        }, agent);
                }
                catch (InjectedFault) when (step != "escape")
                {
                }
            }
        };

        await t.GatherAsync([.. Enumerable.Range(0, scripts.Length).Select(Member)]);
        return Calls(calls);
    });

    private static Task<JsonNode> RunAsync(string name)
    {
        lock (Runs)
        {
            if (!Runs.TryGetValue(name, out var run))
            {
                var c = Case("runs", name);
                var runner = Scripted(c["members"]!.AsArray());
                var plan = runner.Parse(Definition(c["changes"]));
                run = Runs[name] = Task.Run(async () => JsonNode.Parse((await runner.RunAsync(plan, "custom")).ToJson())!);
            }
            return run;
        }
    }

    [Theory]
    [MemberData(nameof(RunNames))]
    public async Task MembersShareTheClock(string name)
    {
        var c = Case("runs", name);
        var document = await RunAsync(name);
        Assert.Equal(c["verdict"]!.GetValue<string>(), document["verdict"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(c["results"], document["results"]), document["results"]!.ToJsonString());
        Assert.Equal(c["verdict"]!.GetValue<string>(), Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())).Verdict);
    }

    private static void Edit(JsonNode document, JsonArray edits)
    {
        foreach (var edit in edits)
        {
            var path = edit!["path"]!.AsArray().ToArray();
            JsonNode node = document;
            foreach (var key in path[..^1])
                node = key!.GetValueKind() == JsonValueKind.Number ? node[key.GetValue<int>()]! : node[key.GetValue<string>()]!;
            var last = path[^1]!;
            bool index = last.GetValueKind() == JsonValueKind.Number;
            // A removed list item shifts the rest, as Python's del does.
            if (edit["remove"]?.GetValue<bool>() == true)
            {
                if (index) node.AsArray().RemoveAt(last.GetValue<int>());
                else node.AsObject().Remove(last.GetValue<string>());
            }
            else if (index) node[last.GetValue<int>()] = edit["value"]?.DeepClone();
            else node[last.GetValue<string>()] = edit["value"]?.DeepClone();
        }
    }

    [Theory]
    [MemberData(nameof(Forgeries))]
    public async Task ForgeryVectors(string name)
    {
        var c = Case("forgeries", name);
        var original = await RunAsync(c["run"]!.GetValue<string>());
        var document = original.DeepClone();
        Edit(document, c["edits"]!.AsArray());
        var refused = Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
        if (c["error"] is { } error) Assert.Equal(error.GetValue<string>(), refused.Message);
        if (c["control"] is JsonArray control)
        {
            Edit(document, control);
            Assert.Equal(original["verdict"]!.GetValue<string>(), Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())).Verdict);
        }
    }

    private static Task<Run> Lease(string name, string variant, Action<JsonObject>? change = null)
    {
        var definition = JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "experiments", "domains", $"{name}.json")))!
            .AsObject();
        change?.Invoke(definition);
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        return runner.RunAsync(runner.Parse(definition.ToJsonString()), variant);
    }

    [Fact]
    public async Task AStalledLeaseHolderRefundsTwiceWithoutFencing()
    {
        // Worker 1's refund stalls for 15,000 ms; worker 2 wakes at 12,000 ms, takes the expired lease and refunds;
        // worker 1's refund lands at 15,000.
        var broken = await Lease("lease-expiry", "broken");
        var treated = broken.Results[1];
        Assert.Equal(("violation", "Failed"), (broken.Verdict, treated.Outcome));
        Assert.Equal(["check-1", "check-3"], treated.Issues);
        Assert.Equal(new Dictionary<string, int> { ["refunds"] = 2 }, treated.Metrics);
        Assert.Equal([("worker-2", 12_000), ("worker-1", 15_000)], treated.Events
            .Where(e => e.Kind == "commit" && e.Name == "issue_refund").Select(e => (e.Agent, e.Time!.Value)));
        // The late refund's fact names the call that slept, after worker 2's events.
        int slept = treated.Events.Single(e => (e.Kind, e.Name, e.Agent) == ("call", "issue_refund", "worker-1")).Seq;
        Assert.Equal([(2, slept + 5), (1, slept)], treated.Facts.Select(f => (f.Value, f.Call)));
        Assert.True(treated.Facts[1].Anchor > slept + 5);
        var fix = await Lease("lease-expiry", "fixed");
        Assert.Equal("passed", fix.Verdict);
        Assert.Equal(new Dictionary<string, int> { ["refunds"] = 1 }, fix.Results[1].Metrics);
        Assert.Contains(("fenced", "worker-1", 15_000), fix.Results[1].Events.Select(e => (e.Name, e.Agent, e.Time ?? -1)));
        foreach (var run in new[] { broken, fix })
            Assert.Equal(run.Verdict, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())).Verdict);
    }

    [Fact]
    public async Task AStallInsideTheLeasePassesBoth()
    {
        // Negative control: a stall that ends before the lease does lets worker 2 find the refund posted, so neither
        // variant refunds twice.
        foreach (var variant in new[] { "broken", "fixed" })
        {
            var run = await Lease("lease-short", variant);
            Assert.Equal("passed", run.Verdict);
            Assert.Equal(new Dictionary<string, int> { ["refunds"] = 1 }, run.Results[1].Metrics);
        }
    }

    [Fact]
    public async Task WithoutDomainsTheStandbyCannotWait()
    {
        // Negative control: without domains the members do not share a clock, so the standby's wait is refused rather
        // than run in an order timing chose.
        var run = await Lease("lease-expiry", "broken", d =>
        {
            d.Remove("domains");
            d["faults"] = JsonNode.Parse("""[{"kind":"fail","operation":"status","agent":"worker-2"}]""");
        });
        var row = Assert.Single(run.Results);
        Assert.Equal(("Infrastructure Error", "infrastructure"), (row.Outcome, Assert.Single(row.Issues)));
    }

    private static string Plan(string extra = "") => Definition(extra == "" ? null : JsonNode.Parse(extra));

    private static Task<Run> Go(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body, string plan)
    {
        var runner = Host(body);
        return runner.RunAsync(runner.Parse(plan), "custom");
    }

    [Fact]
    public async Task AMemberCannotSleepBesideAForkedTask()
    {
        var run = await Go(async (t, _) =>
        {
            var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var child = t.Fork(ct => release.Task.WaitAsync(ct));
            try
            {
                await t.GatherAsync(ct => t.Clock.SleepAsync(1, ct));
            }
            finally
            {
                release.TrySetResult();
                await child;
            }
            return Calls(0);
        }, Plan());
        var row = Assert.Single(run.Results);
        Assert.Equal(("Infrastructure Error", "infrastructure"), (row.Outcome, Assert.Single(row.Issues)));
    }

    [Fact]
    public async Task TheScenarioCannotSleepWhileAMemberRuns()
    {
        var run = await Go(async (t, _) =>
        {
            var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var gathered = t.GatherAsync(ct => t.Clock.SleepAsync(5, ct), ct => release.Task.WaitAsync(ct));
            try
            {
                await t.Clock.SleepAsync(1);
            }
            finally
            {
                release.TrySetResult();
                try { await gathered; }
                catch (Exception) { }
            }
            return Calls(0);
        }, Plan());
        var row = Assert.Single(run.Results);
        Assert.Equal(("Infrastructure Error", "infrastructure"), (row.Outcome, Assert.Single(row.Issues)));
    }

    [Fact]
    public async Task AMemberThatWaitsOnAnotherHoldsTimeUntilTheDeadline()
    {
        // A wait the engine cannot see is a cycle: the member waiting on the event runs as far as the scheduler knows,
        // so the sleeper never wakes, and the real deadline ends the arm instead of a spin.
        var run = await Go(async (t, _) =>
        {
            var ready = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            await t.GatherAsync(ct => ready.Task.WaitAsync(ct), async ct =>
            {
                await t.Clock.SleepAsync(100, ct);
                ready.TrySetResult();
            });
            return Calls(0);
        }, Plan("""{"deadline_ms":300}"""));
        var row = Assert.Single(run.Results);
        Assert.Equal(("Aborted", "deadline"), (row.Outcome, Assert.Single(row.Issues)));
    }

    [Fact]
    public async Task AStopWhileMembersSleepRecordsNoLaterTime()
    {
        var run = await Go(async (t, _) =>
        {
            await t.GatherAsync(async ct =>
            {
                await t.Clock.SleepAsync(500, ct);
                await t.CallAsync("a", _ => Task.FromResult("ok"));
            }, async ct =>
            {
                await t.CallAsync("b", _ => Task.FromResult("ok"));
                if (t.Arm == "treatment") t.Stop();
            });
            return Calls(0);
        }, Plan("""{"faults":[{"kind":"outage","domain":"service","ms":100}]}"""));
        var (control, treated) = (run.Results[0], run.Results[1]);
        Assert.Equal([("b", 0), ("a", 500)], control.Events.Where(e => e.Kind == "call").Select(e => (e.Name, e.Time!.Value)));
        Assert.Equal(("Aborted", "aborted"), (treated.Outcome, Assert.Single(treated.Issues)));
        // The release at 100 would be recorded only if the clock moved.
        Assert.Equal(["outage", "call"], treated.Events.Select(e => e.Kind));
        Assert.All(treated.Events, e => Assert.Equal(0, e.Time));
    }

    [Fact]
    public async Task ADeferralThatOnlyASleeperPassesIsIneffective()
    {
        // R-ATTEMPT-2 (#106): the sleeping member has not finished, so the deferred call lets it go first, but it
        // records only a note before it finishes. A note never counts, so the deferral changed nothing.
        var run = await Go(async (t, _) =>
        {
            await t.GatherAsync(
                ct => t.CallAsync("a", _ => Task.FromResult("ok")),
                async ct =>
                {
                    await t.Clock.SleepAsync(100, ct);
                    t.Note("woke");
                });
            return Calls(1);
        }, Plan("""{"faults":[{"operation":"a","kind":"defer"}]}"""));
        var treated = run.Results[1];
        Assert.Equal([("call", "a", null), ("inject", "defer", "ineffective"), ("note", "woke", null)],
            treated.Events.Select(e => (e.Kind, e.Name, e.Exposure)));
        Assert.Equal(("Not Exercised", "unexposed-1"), (treated.Outcome, Assert.Single(treated.Issues)));
    }
}

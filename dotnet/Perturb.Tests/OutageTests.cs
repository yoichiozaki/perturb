using System.Diagnostics;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>Outages of failure domains in virtual time (ADR 0030, #37).</summary>
public sealed class OutageTests
{
    private static readonly DirectoryInfo Root = FindRoot();
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "outage.json")))!;
    private static readonly Dictionary<string, Task<Run>> Runs = [];

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "outage.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir;
    }

    private static string Definition(JsonNode? changes)
    {
        var definition = JsonNode.Parse(File.ReadAllText(Path.Combine(Root.FullName, Vectors["base"]!.GetValue<string>())))!
            .AsObject();
        foreach (var (key, value) in changes?.AsObject() ?? [])
        {
            if (value is null) definition.Remove(key);
            else definition[key] = value.DeepClone();
        }
        return definition.ToJsonString();
    }

    private static Task<Run> ExecuteAsync(JsonNode? changes, string variant)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        return runner.RunAsync(runner.Parse(Definition(changes)), variant);
    }

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    private static TheoryData<string> Names(string section) =>
        [.. Vectors[section]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> Definitions() => Names("definitions");
    public static TheoryData<string> Invalid() => Names("invalid");
    public static TheoryData<string> Unrunnable() => Names("unrunnable");
    public static TheoryData<string> Stock() => Names("runs");
    public static TheoryData<string> Forgeries() => Names("forgeries");
    public static TheoryData<string> Designs() => Names("designs");

    private static Task<Run> RunAsync(string name)
    {
        lock (Runs)
        {
            if (!Runs.TryGetValue(name, out var run))
            {
                var c = Case("runs", name);
                run = Runs[name] = ExecuteAsync(c["changes"], c["variant"]!.GetValue<string>());
            }
            return run;
        }
    }

    [Theory]
    [MemberData(nameof(Definitions))]
    public void DefinitionVectors(string name)
    {
        var c = Case("definitions", name);
        var plan = Experiment.Parse(Definition(c["changes"]));
        var canonical = JsonNode.Parse(plan.Definition().GetRawText())!.AsObject();
        var expected = c["canonical"]!.AsObject();
        Assert.True(JsonNode.DeepEquals(expected["faults"], canonical["faults"]), name);
        Assert.True(JsonNode.DeepEquals(expected["domains"], canonical["domains"]), name);
        // The domains follow the ordinal order of their names, whatever order the definition gives them (#56).
        Assert.Equal(expected["domains"]!.AsObject().Select(p => p.Key), canonical["domains"]!.AsObject().Select(p => p.Key));
        // The domains close the canonical definition.
        Assert.Equal("domains", canonical.Last().Key);
        Assert.Equal(plan.Definition().GetRawText(), Experiment.Parse(canonical.ToJsonString()).Definition().GetRawText());
        Assert.NotEmpty(plan.Domains);
    }

    [Theory]
    [MemberData(nameof(Invalid))]
    public void InvalidDefinitions(string name) =>
        Assert.Throws<FormatException>(() => Experiment.Parse(Definition(Case("invalid", name)["changes"])));

    [Theory]
    [MemberData(nameof(Unrunnable))]
    public async Task UnrunnableDefinitions(string name)
    {
        var error = await Assert.ThrowsAnyAsync<Exception>(() => ExecuteAsync(Case("unrunnable", name)["changes"], "broken"));
        Assert.Contains("ledger", error.Message, StringComparison.Ordinal);
    }

    [Theory]
    [MemberData(nameof(Stock))]
    public async Task RunVectors(string name)
    {
        var c = Case("runs", name);
        var run = await RunAsync(name);
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        var expected = c["treatment"]!;
        var design = Experiment.Parse(run.Design.GetRawText());
        var treatments = run.Results.Where(r => r.Arm == "treatment").ToList();
        Assert.Equal(design.Trials, treatments.Count);
        foreach (var row in treatments)
        {
            Assert.Equal(expected["outcome"]!.GetValue<string>(), row.Outcome);
            Assert.Equal(expected["issues"]!.AsArray().Select(i => i!.GetValue<string>()), row.Issues);
            Assert.Equal(expected["metrics"]!.AsObject().Select(m => (m.Key, m.Value!.GetValue<int>())).OrderBy(m => m.Key),
                row.Metrics.Select(m => (m.Key, m.Value)).OrderBy(m => m.Key));
            var transitions = row.Events.Where(e => e.Kind is "outage" or "release")
                .Select(e => $"{e.Seq} {e.Kind} {e.Rule} {e.Time}");
            Assert.Equal(c["transitions"]!.AsArray().Select(t =>
                string.Join(' ', t!.AsArray().Select(p => p!.ToString()))), transitions);
            Assert.All(row.Events.Where(e => e.Kind is "outage" or "release"),
                e => Assert.Equal(("perturb", design.Faults[e.Rule - 1].Domain), (e.Agent, e.Name)));
            Assert.Equal(c["struck"]!.GetValue<int>(), row.Events.Count(e => e.Kind == "inject" && e.Name == "outage"));
        }
        bool timed = design.Domains.Count != 0;
        foreach (var row in run.Results)
        {
            // Every event of a timed record has a time, and it never runs backwards.
            Assert.All(row.Events, e => Assert.Equal(timed, e.Time is not null));
            if (timed) Assert.Equal(row.Events.Select(e => e.Time).Order(), row.Events.Select(e => e.Time));
            if (row.Arm == "control") Assert.DoesNotContain(row.Events, e => e.Kind is "outage" or "release");
        }
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
    }

    [Fact]
    public async Task AnOutageFailsWhatIndependentRulesPass()
    {
        // The exit test: the broken agent refunds twice through a thirty-second outage; the fixed one reconciles from
        // the status once payments return.
        Assert.Equal(("violation", "passed"), ((await RunAsync("broken")).Verdict, (await RunAsync("fixed")).Verdict));
        // Negative control: independent per-call rules cannot hold both operations down together, and the same broken
        // agent passes.
        Assert.Equal("passed", (await RunAsync("v1-broken")).Verdict);
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plan = runner.Parse(File.ReadAllText(Path.Combine(Root.FullName, "experiments", "domains", "reconcile-v1.json")));
        foreach (var variant in new[] { "broken", "fixed" })
            Assert.Equal("passed", (await runner.RunAsync(plan, variant)).Verdict);
    }

    [Theory]
    [MemberData(nameof(Forgeries))]
    public async Task ForgeryVectors(string name)
    {
        var c = Case("forgeries", name);
        var document = JsonNode.Parse((await RunAsync(c["run"]!.GetValue<string>())).ToJson())!;
        foreach (var edit in c["edits"]!.AsArray())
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
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
    }

    private static readonly JsonNode Clock = Vectors["clock"]!;
    public static TheoryData<string> ClockRuns() => [.. Clock["runs"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];
    public static TheoryData<string> ClockForgeries() =>
        [.. Clock["forgeries"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    private static async Task<JsonNode> ClockRunAsync(string name)
    {
        var c = Clock["runs"]!.AsArray().Single(r => r!["name"]!.GetValue<string>() == name)!;
        var definition = Clock["definition"]!.DeepClone().AsObject();
        foreach (var (key, value) in c["changes"]!.AsObject()) definition[key] = value!.DeepClone();
        var script = c["script"]!.AsArray().Select(s => (Step: s![0]!.GetValue<string>(), Argument: s[1]!)).ToArray();
        var registry = new ScenarioRegistry();
        registry.Register("clock", Clock["operations"]!.AsObject().ToDictionary(
            o => o.Key, o => Enum.Parse<OperationKind>(o.Value!.GetValue<string>(), ignoreCase: true)), _ => new Lambda(async (t, _) =>
        {
            int calls = 0;
            foreach (var (step, argument) in script)
            {
                if (step == "sleep")
                {
                    await t.Clock.SleepAsync(argument.GetValue<int>());
                    continue;
                }
                calls++;
                try
                {
                    if (step == "call") await t.CallAsync(argument.GetValue<string>(), _ => Task.FromResult("ok"));
                    else await t.WriteAsync(argument.GetValue<string>(), _ => Task.FromResult(new Receipt<bool>(true, true)));
                }
                catch (InjectedFault)
                {
                }
            }
            return Metrics(("calls", calls));
        }));
        var runner = new Runner(registry);
        return JsonNode.Parse((await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom")).ToJson())!;
    }

    [Theory]
    [MemberData(nameof(ClockRuns))]
    public async Task TheClockStopsAtItsLimit(string name)
    {
        // A delay that reaches the limit, and a release due at it, are recorded; one past it aborts the arm at the delay;
        // a response_loss keeps its commit's time even when time passes afterwards (#61).
        var c = Clock["runs"]!.AsArray().Single(r => r!["name"]!.GetValue<string>() == name)!;
        var document = await ClockRunAsync(name);
        Assert.Equal(c["verdict"]!.GetValue<string>(), document["verdict"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(c["results"], document["results"]), document["results"]!.ToJsonString());
        Assert.Equal(c["verdict"]!.GetValue<string>(), Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())).Verdict);
    }

    [Theory]
    [MemberData(nameof(ClockForgeries))]
    public async Task ClockForgeryVectors(string name)
    {
        var c = Clock["forgeries"]!.AsArray().Single(r => r!["name"]!.GetValue<string>() == name)!;
        var document = await ClockRunAsync(c["run"]!.GetValue<string>());
        foreach (var edit in c["edits"]!.AsArray())
        {
            var path = edit!["path"]!.AsArray().ToArray();
            JsonNode node = document;
            foreach (var key in path[..^1])
                node = key!.GetValueKind() == JsonValueKind.Number ? node[key.GetValue<int>()]! : node[key.GetValue<string>()]!;
            var last = path[^1]!;
            if (last.GetValueKind() == JsonValueKind.Number) node[last.GetValue<int>()] = edit["value"]?.DeepClone();
            else node[last.GetValue<string>()] = edit["value"]?.DeepClone();
        }
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
    }

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static Runner Host(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body,
        Func<bool>? stop = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("clock", new Dictionary<string, OperationKind>
        {
            ["read"] = OperationKind.Read,
            ["other"] = OperationKind.Read
        }, _ => new Lambda(body));
        return new Runner(registry, stop: stop);
    }

    private static string Plan(string faults, bool domains = true, string extra = "") =>
        $$"""
        {"apiVersion":"perturb.dev/v3alpha1","name":"clock","target":"clock","hypothesis":"The clock behaves as the contract says.",
         "trials":1,"seed":1,"faults":[{{faults}}],"checks":[{"kind":"require","event":"done"}]
         {{(domains ? ""","domains":{"store":["read"]}""" : "")}}{{extra}}}
        """;

    private static Task<Run> Go(Runner runner, string plan) => runner.RunAsync(runner.Parse(plan), "custom");

    private static Task<string> Value(Trial t, string name = "read") => t.ReadAsync(name, _ => Task.FromResult("ok"));

    private static IReadOnlyDictionary<string, int> Metrics(params (string Key, int Value)[] pairs) =>
        pairs.ToDictionary(p => p.Key, p => p.Value);

    [Fact]
    public async Task ADelayAdvancesVirtualTimeWithoutWaiting()
    {
        var runner = Host(async (t, _) =>
        {
            await Value(t);
            t.Mark("done");
            return Metrics(("now", t.Clock.Now));
        });
        var watch = Stopwatch.StartNew();
        var run = await Go(runner, Plan("""{"kind":"delay","operation":"read","ms":50000}"""));
        Assert.True(watch.Elapsed < TimeSpan.FromSeconds(10));
        Assert.Equal(50000, run.Results[1].Metrics["now"]);
        Assert.Equal([0, 0, 50000], run.Results[1].Events.Select(e => e.Time!.Value));
        Assert.Equal(0, run.Results[0].Metrics["now"]);
        // Without domains the clock still advances, but the delay waits in real time and no event records the clock.
        watch.Restart();
        var untimed = await Go(runner, Plan("""{"kind":"delay","operation":"read","ms":200}""", domains: false));
        // A timer may fire one clock interrupt early by the Stopwatch: up to 15.6 ms on Windows.
        Assert.True(watch.Elapsed >= TimeSpan.FromMilliseconds(200 - 16), $"{watch.Elapsed.TotalMilliseconds} ms");
        Assert.Equal(200, untimed.Results[1].Metrics["now"]);
        Assert.All(untimed.Results[1].Events, e => Assert.Null(e.Time));
    }

    [Fact]
    public async Task WaitsReleaseTimedOutagesOnTheWay()
    {
        var runner = Host(async (t, _) =>
        {
            int failures = 0;
            while (true)
            {
                try
                {
                    await Value(t);
                    break;
                }
                catch (InjectedFault)
                {
                    failures++;
                    await t.Clock.SleepAsync(400);
                }
            }
            t.Mark("done");
            return Metrics(("failures", failures), ("now", t.Clock.Now));
        });
        var treatment = (await Go(runner, Plan("""{"kind":"outage","domain":"store","ms":1000}"""))).Results[1];
        Assert.Equal((3, 1200), (treatment.Metrics["failures"], treatment.Metrics["now"]));
        var release = treatment.Events.Single(e => e.Kind == "release");
        // Recorded when the clock passed it, during the wait from 800 to 1200.
        Assert.Equal(1000, release.Time);
        Assert.Equal(1200, treatment.Events[release.Seq].Time);
    }

    public static TheoryData<string> Defects() =>
        ["member", "child", "beside-child", "too-long", "backwards"];

    [Theory]
    [MemberData(nameof(Defects))]
    public async Task WaitsThatTimingCouldReorderAreHostDefects(string name)
    {
        var runner = Host(async (t, _) =>
        {
            switch (name)
            {
                case "member":
                    await t.GatherAsync(_ => t.Clock.SleepAsync(1));
                    break;
                case "child":
                    await t.Fork(_ => t.Clock.SleepAsync(1));
                    break;
                case "beside-child":
                    var child = t.Fork(ct => Task.Delay(50, ct));
                    await t.Clock.SleepAsync(1);
                    await child;
                    break;
                case "too-long":
                    await t.Clock.SleepAsync(86_400_001);
                    break;
                case "backwards":
                    await t.Clock.SleepAsync(-1);
                    break;
            }
            return Metrics();
        });
        var run = await Go(runner, Plan("""{"kind":"fail","operation":"read"}"""));
        Assert.All(run.Results, r => Assert.Equal(("Infrastructure Error", "infrastructure"), (r.Outcome, Assert.Single(r.Issues))));
    }

    [Fact]
    public async Task AWaitInsideAnOperationIsAllowed()
    {
        var runner = Host(async (t, _) =>
        {
            Task<string> Member(CancellationToken _) => t.ReadAsync("read", async ct =>
            {
                await t.Clock.SleepAsync(700, ct);
                return "ok";
            });
            await t.GatherAsync(Member, Member);
            t.Mark("done");
            return Metrics(("now", t.Clock.Now));
        });
        var run = await Go(runner, Plan("""{"kind":"fail","operation":"other"}"""));
        Assert.All(run.Results, r => Assert.Equal(1400, r.Metrics["now"]));
    }

    [Fact]
    public async Task TheClockStopsTheArmPastADay()
    {
        var runner = Host(async (t, _) =>
        {
            for (int i = 0; i < 2; i++) await t.Clock.SleepAsync(50_000_000);
            t.Mark("done");
            return Metrics();
        });
        var run = await Go(runner, Plan("""{"kind":"fail","operation":"read"}"""));
        Assert.All(run.Results, r => Assert.Equal(("Aborted", "aborted"), (r.Outcome, Assert.Single(r.Issues))));
    }

    [Fact]
    public async Task StopAndDeadlineEndAnArmInsideAnOutage()
    {
        bool stopping = false;
        async Task<IReadOnlyDictionary<string, int>> Stuck(Trial t, CancellationToken ct)
        {
            int failures = 0;
            while (true)
            {
                try
                {
                    await Value(t);
                    t.Mark("done");
                    return Metrics();
                }
                catch (InjectedFault)
                {
                    stopping = ++failures == 3;
                    await Task.Delay(10, ct);
                }
            }
        }
        const string outage = """{"kind":"outage","domain":"store"}""";
        // The deadline is real time and also binds the control arm, so it leaves a busy machine room; at 10 ms a
        // failure the treatment still stays under max_calls.
        var deadline = await Go(Host(Stuck), Plan(outage, extra: ""","deadline_ms":1000,"max_calls":256"""));
        // The deadline can end that treatment just after its third failure, on a busy machine, and leave the flag set.
        stopping = false;
        var stopped = await Go(Host(Stuck, () => stopping), Plan(outage));
        foreach (var (run, issue, calls) in new[] { (deadline, "deadline", (int?)null), (stopped, "aborted", 3) })
        {
            var control = run.Results[0];
            Assert.Equal((issue, "Passed", ""), (issue, control.Outcome, string.Join(",", control.Issues)));
            var treatment = run.Results[1];
            Assert.Equal(("Aborted", issue), (treatment.Outcome, Assert.Single(treatment.Issues)));
            // The outage is still down when the arm ends; nothing releases it.
            Assert.Equal("outage", treatment.Events.First(e => e.Rule != 0).Kind);
            Assert.DoesNotContain(treatment.Events, e => e.Kind == "release");
            if (calls is int n) Assert.Equal(n, treatment.Events.Count(e => e.Kind == "call"));
            Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
        }
    }

    [Fact]
    public async Task SearchPlacesTheDefinitionsOutageFromEachCallIntoItsDomain()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plan = runner.Parse(Definition(null));
        var result = await runner.ExploreAsync(plan, "fixed", depth: 1);
        var stated = plan.Faults.Single(f => f.Kind == "outage");
        // The control calls issue_refund and then notify; only the first is in payments.
        Assert.Equal([stated with { Start = 1 }], result.Candidates.SelectMany(c => c.Faults).Where(f => f.Kind == "outage"));
        var read = Exploration.Parse(Encoding.UTF8.GetBytes(result.ToJson()));
        static IEnumerable<string> Members(Experiment e) => e.Domains.Select(d => $"{d.Name}: {string.Join(',', d.Operations)}");
        Assert.Equal(Members(plan), Members(read.Design));
        Assert.Equal(["payments: issue_refund,refund_status"], Members(plan));
        var faults = new JsonArray([.. JsonNode.Parse(Definition(null))!["faults"]!.AsArray()
            .Where(f => f!["kind"]!.GetValue<string>() != "outage").Select(f => f!.DeepClone())]);
        var unplaced = await runner.ExploreAsync(runner.Parse(Definition(new JsonObject { ["faults"] = faults })), "fixed", depth: 1);
        var placed = unplaced.Candidates.SelectMany(c => c.Faults).ToList();
        Assert.NotEmpty(placed);
        Assert.DoesNotContain(placed, f => f.Kind == "outage");
    }

    // compare, pool and compare-search take two definitions that differ only in the order of their domains as one
    // executable design, and refuse other members or another order of the faults (#56).
    [Theory]
    [MemberData(nameof(Designs))]
    public async Task DesignVectors(string name)
    {
        var c = Case("designs", name);
        var before = await ExecuteAsync(c["before"], "fixed");
        var after = await ExecuteAsync(c["after"], "fixed");
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var first = await runner.ExploreAsync(runner.Parse(Definition(c["before"])), "fixed", depth: 1);
        var second = await runner.ExploreAsync(runner.Parse(Definition(c["after"])), "fixed", depth: 1);
        Action[] actions =
        [
            () => Comparison.Compute(before, after),
            () => Pool.Compute([before, after]),
            () => SearchComparison.Compute(first, second),
        ];
        if (c["same"]!.GetValue<bool>())
        {
            // One executable design writes one record.
            Assert.Equal(Manifestless(before.ToJson()), Manifestless(after.ToJson()));
            foreach (var action in actions) action();
        }
        else
        {
            foreach (var action in actions)
                Assert.Contains("same executable experiment", Assert.Throws<ArgumentException>(action).Message,
                    StringComparison.Ordinal);
        }
    }

    private static string Manifestless(string record)
    {
        var node = JsonNode.Parse(record)!.AsObject();
        node.Remove("manifest");
        return node.ToJsonString();
    }
}

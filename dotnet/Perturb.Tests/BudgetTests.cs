using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// Call budgets (perturb.dev/v3alpha1, ADR 0062, #77): a calls check bounds the calls of an operation, and an agent
/// that loops until the call cap stops it fails that check instead of ending the run.
/// </summary>
public sealed class BudgetTests
{
    private static readonly DirectoryInfo Root = FindRoot();
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "budgets.json")))!;
    private static readonly Dictionary<string, Task<Run>> Runs = [];
    private const string Calls = """{"kind":"calls","operation":"search","max":3}""";

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "budgets.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir;
    }

    private static JsonObject Base() =>
        JsonNode.Parse(File.ReadAllText(Path.Combine(Root.FullName, Vectors["base"]!.GetValue<string>())))!.AsObject();

    private static string Definition(JsonNode? changes)
    {
        var definition = Base();
        foreach (var (key, value) in changes?.AsObject() ?? [])
        {
            if (value is null) definition.Remove(key);
            else definition[key] = value.DeepClone();
        }
        return definition.ToJsonString();
    }

    private static Task<Run> ExecuteAsync(string definition, string variant)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        return runner.RunAsync(runner.Parse(definition), variant);
    }

    private static string Budget(string name) =>
        File.ReadAllText(Path.Combine(Root.FullName, "experiments", "budget", name));

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    private static TheoryData<string> Names(string section) =>
        [.. Vectors[section]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> Definitions() => Names("definitions");
    public static TheoryData<string> Invalid() => Names("invalid");
    public static TheoryData<string> Unrunnable() => Names("unrunnable");
    public static TheoryData<string> Stock() => Names("runs");
    public static TheoryData<string> Forgeries() => Names("forgeries");

    private static Task<Run> RunAsync(string name)
    {
        lock (Runs)
        {
            if (!Runs.TryGetValue(name, out var run))
            {
                var c = Case("runs", name);
                run = Runs[name] = ExecuteAsync(Definition(c["changes"]), c["variant"]!.GetValue<string>());
            }
            return run;
        }
    }

    private static Run Read(JsonNode document) => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString()));

    [Theory]
    [MemberData(nameof(Definitions))]
    public void DefinitionVectors(string name)
    {
        var c = Case("definitions", name);
        var plan = Experiment.Parse(Definition(c["changes"]));
        var canonical = JsonNode.Parse(plan.Definition().GetRawText())!.AsObject();
        var expected = c["canonical"]!["checks"]!.AsArray();
        Assert.True(JsonNode.DeepEquals(expected, canonical["checks"]), canonical["checks"]!.ToJsonString());
        // The canonical form orders a check's fields as the vector does.
        Assert.Equal(expected.Select(e => e!.AsObject().Select(p => p.Key)),
            canonical["checks"]!.AsArray().Select(e => e!.AsObject().Select(p => p.Key)));
        Assert.Equal(plan.Definition().GetRawText(),
            Experiment.Parse(canonical.ToJsonString()).Definition().GetRawText());
    }

    [Theory]
    [MemberData(nameof(Invalid))]
    public void InvalidDefinitions(string name) =>
        Assert.Throws<FormatException>(() => Experiment.Parse(Definition(Case("invalid", name)["changes"])));

    [Theory]
    [MemberData(nameof(Unrunnable))]
    public async Task UnrunnableDefinitions(string name)
    {
        var error = await Assert.ThrowsAnyAsync<Exception>(() =>
            ExecuteAsync(Definition(Case("unrunnable", name)["changes"]), "broken"));
        Assert.Contains("register", error.Message, StringComparison.Ordinal);
    }

    [Theory]
    [MemberData(nameof(Stock))]
    public async Task RunVectors(string name)
    {
        var c = Case("runs", name);
        var run = await RunAsync(name);
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        var document = JsonNode.Parse(run.ToJson())!;
        Assert.True(JsonNode.DeepEquals(c["results"], document["results"]), document["results"]!.ToJsonString());
        Assert.Equal(run, Read(document));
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
        Assert.Throws<FormatException>(() => Read(document));
    }

    [Fact]
    public async Task ALoopFailsTheBudgetInsteadOfEndingTheRun()
    {
        // The exit test: the broken agent searches until the call cap stops it and fails the calls check; the fixed
        // one tries three times and hands off.
        var broken = await ExecuteAsync(Budget("search-down.json"), "broken");
        var fixedRun = await ExecuteAsync(Budget("search-down.json"), "fixed");
        Assert.Equal(("violation", "passed"), (broken.Verdict, fixedRun.Verdict));
        var treatment = broken.Results[^1];
        Assert.Equal("Failed", treatment.Outcome);
        Assert.Equal(["check-1", "exhausted"], treatment.Issues);
        Assert.Empty(treatment.Metrics);
        Assert.Equal(64, treatment.Events.Count(e => e.Kind == "call"));
        Assert.Equal(3, fixedRun.Results[^1].Events.Count(e => e.Kind == "call"));
        Assert.Equal("handoff", fixedRun.Results[^1].Events[^1].Name);
        // Negative control: the bound stated as a metric cannot see the loop, which the cap aborts before any metric
        // exists.
        var old = await ExecuteAsync(Budget("search-down-v1.json"), "broken");
        Assert.Equal("incomplete", old.Verdict);
        Assert.Equal(("Aborted", "aborted"), (old.Results[^1].Outcome, Assert.Single(old.Results[^1].Issues)));
        Assert.Equal("passed", (await ExecuteAsync(Budget("search-down-v1.json"), "fixed")).Verdict);
    }

    private static Task<Exploration> SearchAsync(string name, string variant, int depth)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        return runner.ExploreAsync(runner.Parse(Budget(name)), variant, depth: depth);
    }

    [Fact]
    public async Task TheSearchCountsAnExhaustedTreatmentAsFailed()
    {
        // The failure that lasts from the first search is a candidate (#76), and the loop it causes is a finding.
        var broken = await SearchAsync("search-down.json", "broken", 1);
        Assert.Equal("violation", broken.Verdict);
        var found = broken.Candidates.Where(c => c.Verdict == "violation").ToList();
        Assert.Equal([("fail", 256)], found.Select(c => (c.Faults[0].Kind, c.Faults[0].Limit)));
        Assert.Equal(["check-1", "exhausted"], found[0].Evidence[^1].Issues);
        Assert.Equal((1, 0), (found[0].Treatments.Failed, found[0].Treatments.Missed));
        // Readers take the finding back as the search recorded it.
        Assert.Equal(broken.ToJson(), Exploration.Parse(Encoding.UTF8.GetBytes(broken.ToJson())).ToJson());
        Assert.Equal("passed", (await SearchAsync("search-down.json", "fixed", 2)).Verdict);
        // Negative control: one failure per call never makes the broken agent retry more than three times within
        // three faults.
        Assert.Equal("passed", (await SearchAsync("search-down-v1.json", "broken", 3)).Verdict);
    }

    [Fact]
    public async Task StatisticsCountAnExhaustedTreatmentAsAFailure()
    {
        var stats = Statistics.Compute(await RunAsync("broken"));
        Assert.Equal((2, 2), (stats.Evaluated, stats.Failed));
        // Negative control: the same loop stopped without a calls check is not evaluable.
        Assert.Equal(0, Statistics.Compute(await RunAsync("v1-broken")).Evaluated);
    }

    /// <summary>A fresh environment for every arm.</summary>
    public sealed class Catalog;

    /// <summary>Searches until a search answers, or with <c>tries</c> that many times.</summary>
    public sealed class Searcher(Func<IReadOnlyDictionary<string, object?>, CancellationToken, Task<object?>> search,
        int? tries)
    {
        public async Task<object?> AskAsync(string prompt, CancellationToken cancellationToken)
        {
            int made = 0;
            while (tries is null || made < tries)
            {
                made++;
                try
                {
                    return await search(new Dictionary<string, object?> { ["query"] = prompt }, cancellationToken);
                }
                catch (InjectedFault)
                {
                }
            }
            return "handed off";
        }
    }

    private static Harness<Catalog, Searcher> Limited(int? tries)
    {
        var harness = Harness.Attach<Catalog, Searcher>(
            (_, wiring) => new Searcher(wiring.Tool("search", (_, _) => Task.FromResult<object?>("results"),
                "Search the catalog."), tries),
            () => new Catalog(), (agent, prompt, token) => agent.AskAsync(prompt, token),
            new HarnessOptions<Catalog> { Name = "searcher", Reads = ["search"] });
        harness.Limit("search", 3);
        return harness;
    }

    private static readonly Fault[] Lasting = [new("search", "fail", Limit: 256)];

    [Fact]
    public async Task AHarnessLimitFailsAnAgentThatLoops()
    {
        var result = await Limited(null).RunAsync("find", Lasting);
        Assert.Equal("violation", result.Verdict);
        var (row, violations) = result.Violations[^1];
        Assert.Equal(["check-1", "exhausted"], row.Issues);
        Assert.Equal([("search is called at most 3 times", "at most 3", "64")],
            violations.Select(v => (v.Rule, v.Expected, v.Actual)));
        Assert.Contains("issues: check-1, exhausted", result.Summary());
        Assert.True((await Limited(3).RunAsync("find", Lasting)).Passed);
    }

    [Fact]
    public async Task ASavedDefinitionMustJudgeTheLimitAsTheHarnessDoes()
    {
        var harness = Limited(3);
        var document = JsonNode.Parse((await harness.RunAsync("find", Lasting)).Design.Definition().GetRawText())!;
        document["checks"]![0]!["max"] = 5;
        var refused = await Assert.ThrowsAsync<ArgumentException>(() =>
            harness.ReproduceAsync(Experiment.Parse(document.ToJsonString()), "find"));
        Assert.StartsWith("The definition judges the limit 'search is called at most 3 times' as at most 5 calls of search",
            refused.Message, StringComparison.Ordinal);
        Assert.Contains("atMost is an integer from 0 to 256",
            Assert.Throws<ArgumentOutOfRangeException>(() => harness.Limit("other", 257)).Message);
        Assert.Contains("search already has a limit",
            Assert.Throws<ArgumentException>(() => harness.Limit("search", 1)).Message);
    }

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    // Searches until a search answers; with a defect, a treatment first calls an operation nobody registered, which
    // latches a host defect.
    private static async Task<Run> LoopedAsync(bool defect = false)
    {
        var registry = new ScenarioRegistry();
        registry.Register("search", new Dictionary<string, OperationKind> { ["search"] = OperationKind.Read },
            _ => new Lambda(async (t, _) =>
            {
                t.Observe(new Fact("seen"));
                if (defect && t.Arm == "treatment")
                {
                    try { await t.ReadAsync("nowhere", _ => Task.FromResult("results")); }
                    catch (Exception) { }
                }
                while (true)
                {
                    try
                    {
                        await t.ReadAsync("search", _ => Task.FromResult("results"));
                        break;
                    }
                    catch (InjectedFault)
                    {
                    }
                }
                t.Mark("handoff");
                return new Dictionary<string, int>();
            }));
        var definition = Base();
        definition["max_calls"] = 8;
        definition["facts"] = JsonNode.Parse("""[{"role":"seen"}]""");
        definition["checks"] = new JsonArray(JsonNode.Parse(Calls));
        var runner = new Runner(registry);
        return await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
    }

    [Fact]
    public async Task AnExhaustedArmKeepsNoFacts()
    {
        var result = await LoopedAsync();
        var (control, treatment) = (result.Results[0], result.Results[1]);
        Assert.Equal("Failed", treatment.Outcome);
        Assert.Equal(["check-1", "exhausted"], treatment.Issues);
        Assert.Empty(treatment.Facts);
        Assert.Empty(treatment.Decisions);
        // Negative control: the control reported the same fact and keeps it.
        Assert.Equal(["seen"], control.Facts.Select(f => f.Role));
        var document = JsonNode.Parse(result.ToJson())!;
        Assert.Equal(result, Read(document));
        // Readers refuse the fact the arm would have kept.
        document["results"]![1]!["facts"] = document["results"]![0]!["facts"]!.DeepClone();
        Assert.Throws<FormatException>(() => Read(document));
    }

    [Fact]
    public async Task ALatchedDefectKeepsTheStoppedArmAborted()
    {
        // The loop breaks the calls check, but the host's defect makes the arm's evidence untrustworthy, so the cap's
        // stop ends the run as before.
        var result = await LoopedAsync(defect: true);
        Assert.Equal([("Passed", ""), ("Aborted", "aborted")],
            result.Results.Select(r => (r.Outcome, string.Join(",", r.Issues))));
        Assert.Equal("incomplete", result.Verdict);
    }

    private static T Internal<T>(string name, params object[] arguments) =>
        (T)typeof(Runner).GetMethod(name, BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, arguments)!;

    private static bool Failed(Result row, int size, IReadOnlySet<string> blockers) =>
        Internal<bool>("FailedTreatment", row, size, blockers);

    private static IReadOnlySet<string> Blockers(Experiment plan) => Internal<HashSet<string>>("Blockers", plan);

    [Fact]
    public async Task TheSearchCreditsAnExhaustedTreatmentOnlyWhenEveryRuleApplied()
    {
        var row = (await RunAsync("broken")).Results[1];
        var none = new HashSet<string>();
        Assert.True(Failed(row, 1, none));
        // A second rule that never applied leaves the failure unattributed.
        Assert.True(Internal<bool>("Missed", row, 2));
        Assert.False(Failed(row, 2, none));
        // A declared change was never confirmed, as after an unhandled signal.
        var changed = Base();
        changed["checks"] = JsonNode.Parse($$"""[{{Calls}},{"kind":"changed","metric":"a","reference":"b"}]""");
        var blockers = Blockers(Experiment.Parse(changed.ToJsonString()));
        Assert.Contains("exhausted", blockers);
        Assert.False(Failed(row, 1, blockers));
    }

    [Fact]
    public async Task TheCommandLineExplainsABrokenBudget()
    {
        var record = await RunAsync("broken");
        Assert.Equal("trial 1 treatment: Failed check-1 (calls search max 3, observed 8) exhausted",
            Reports.Explain(record.Results[1], record));
    }
}

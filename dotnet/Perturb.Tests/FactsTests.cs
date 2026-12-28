using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>Facts and the closed fact checks count and permits (ADR 0026, #35).</summary>
public sealed class FactsTests
{
    internal static readonly DirectoryInfo Root = FindRoot();
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "facts.json")))!;
    private static readonly Dictionary<string, Task<Run>> Runs = [];

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "facts.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir;
    }

    private static JsonObject Definition(JsonNode checks)
    {
        var definition = Vectors["base"]!.DeepClone().AsObject();
        definition["checks"] = checks.DeepClone();
        definition["facts"] = Vectors["declarations"]!.DeepClone();
        return definition;
    }

    private static List<Fact> Facts(JsonNode observed)
    {
        List<Fact> facts = [];
        foreach (var item in observed.AsArray())
        {
            int Slot(string name) => item![name]?.GetValue<int>() ?? 0;
            var fact = new Fact(item!["role"]!.GetValue<string>(), Slot("subject"), Slot("value"), Slot("revision"),
                Slot("actor"), Slot("unit"), Slot("source"), item["complete"]?.GetValue<bool>() ?? true);
            facts.AddRange(Enumerable.Repeat(fact, item["repeat"]?.GetValue<int>() ?? 1));
        }
        return facts;
    }

    // Reports the facts through the runtime, as a host does, and returns the control arm: it decides every fact check.
    private static async Task<Result> ObserveAsync(JsonObject definition, List<Fact> facts)
    {
        var registry = new ScenarioRegistry();
        registry.Register("stock", new Dictionary<string, OperationKind> { ["hold"] = OperationKind.Write },
            _ => new Lambda((t, _) =>
            {
                foreach (var fact in facts) t.Observe(fact);
                return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["short"] = 0 });
            }));
        var runner = new Runner(registry);
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
        return run.Results[0];
    }

    private static JsonNode Stated(Decision d)
    {
        var node = new JsonObject();
        if (d.Passed is { } passed) node["passed"] = passed;
        node["reason"] = d.Reason;
        node["fact"] = d.Fact;
        node["reference"] = d.Reference;
        return node;
    }

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    private static TheoryData<string> Names(string section) =>
        [.. Vectors[section]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> Operators() => Names("operators");
    public static TheoryData<string> Admission() => Names("admission");
    public static TheoryData<string> Invalid() => Names("invalid");
    public static TheoryData<string> Stock() => Names("runs");
    public static TheoryData<string> Forgeries() => Names("forgeries");

    [Theory]
    [MemberData(nameof(Operators))]
    public async Task OperatorVectors(string name)
    {
        var c = Case("operators", name);
        var row = await ObserveAsync(Definition(c["checks"]!), Facts(c["observed"]!));
        Assert.NotEqual("Infrastructure Error", row.Outcome);
        Assert.True(JsonNode.DeepEquals(c["decisions"], new JsonArray([.. row.Decisions.Select(Stated)])),
            $"{name}: {new JsonArray([.. row.Decisions.Select(Stated)]).ToJsonString()}");
    }

    [Theory]
    [MemberData(nameof(Admission))]
    public async Task AdmissionVectors(string name)
    {
        var c = Case("admission", name);
        var facts = Facts(c["observed"]!);
        var row = await ObserveAsync(Definition(Vectors["admission_checks"]!), facts);
        if (c["admitted"]!.GetValue<bool>())
        {
            Assert.NotEqual("Infrastructure Error", row.Outcome);
            Assert.Equal(facts.Count, row.Facts.Count);
            return;
        }
        Assert.Equal("Infrastructure Error", row.Outcome);
        Assert.Empty(row.Facts);
        // Negative control: every fact before the last is admitted.
        var head = await ObserveAsync(Definition(Vectors["admission_checks"]!), facts[..^1]);
        Assert.NotEqual("Infrastructure Error", head.Outcome);
    }

    [Theory]
    [MemberData(nameof(Invalid))]
    public void InvalidDefinitions(string name)
    {
        var c = Case("invalid", name);
        var definition = Definition(new JsonArray(JsonNode.Parse("""{"kind":"max","metric":"short","limit":0}""")));
        foreach (var (key, value) in c["definition"]!.AsObject()) definition[key] = value?.DeepClone();
        foreach (var removed in c["remove"]?.AsArray() ?? []) definition.Remove(removed!.GetValue<string>());
        Assert.Throws<FormatException>(() => Experiment.Parse(definition.ToJsonString()));
    }

    private static Task<Run> RunAsync(string name)
    {
        lock (Runs)
        {
            if (!Runs.TryGetValue(name, out var run))
            {
                var c = Case("runs", name);
                var runner = new Runner(ScenarioRegistry.BuiltIns());
                var plan = runner.Parse(File.ReadAllText(Path.Combine(Root.FullName, c["definition"]!.GetValue<string>())));
                run = Runs[name] = runner.RunAsync(plan, c["variant"]!.GetValue<string>());
            }
            return run;
        }
    }

    [Theory]
    [MemberData(nameof(Stock))]
    public async Task StockRuns(string name)
    {
        var c = Case("runs", name);
        var run = await RunAsync(name);
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
        var rows = JsonNode.Parse(run.ToJson())!["results"]!.AsArray();
        if (c["treatment"] is not JsonObject expected)
        {
            // Negative control: the same fault, judged by its end state alone, passes the agent that sold the last
            // unit twice. v1 rows keep no facts.
            Assert.All(rows, row => Assert.False(row!.AsObject().ContainsKey("facts") || row.AsObject().ContainsKey("decisions")));
            Assert.All(run.Results, row => Assert.Empty(row.Facts));
            return;
        }
        foreach (var row in rows)
        {
            var roles = row!["facts"]!.AsArray().Select(f => f!["role"]!.GetValue<string>()).ToArray();
            if (row["arm"]!.GetValue<string>() == "treatment")
            {
                Assert.True(JsonNode.DeepEquals(expected["issues"], row["issues"]));
                Assert.Equal(expected["roles"]!.AsArray().Select(r => r!.GetValue<string>()), roles);
                Assert.Equal(expected["anchors"]!.AsArray().Select(a => a!.GetValue<int>()),
                    row["facts"]!.AsArray().Select(f => f!["anchor"]!.GetValue<int>()));
                Assert.True(JsonNode.DeepEquals(expected["decisions"], row["decisions"]));
            }
            else
            {
                // Without a fault the orders run one after the other: one hold.
                Assert.Equal(["unit", "hold", "ledger"], roles);
                Assert.Equal(new[] { 0, 2, row["events"]!.AsArray().Count },
                    row["facts"]!.AsArray().Select(f => f!["anchor"]!.GetValue<int>()));
                Assert.All(row["decisions"]!.AsArray(), d => Assert.True(d!["passed"]!.GetValue<bool>()));
            }
        }
    }

    [Theory]
    [MemberData(nameof(Forgeries))]
    public async Task ForgeryVectors(string name)
    {
        var c = Case("forgeries", name);
        var document = Edit(JsonNode.Parse((await RunAsync(c["run"]!.GetValue<string>())).ToJson())!, c["edits"]!.AsArray());
        var bytes = Encoding.UTF8.GetBytes(document.ToJsonString());
        if (c["accepted"] is not JsonObject expected)
        {
            Assert.Throws<FormatException>(() => Run.Parse(bytes));
            return;
        }
        var read = Run.Parse(bytes);
        Assert.Equal(expected["verdict"]!.GetValue<string>(), read.Verdict);
        Assert.True(JsonNode.DeepEquals(document, JsonNode.Parse(read.ToJson())));
    }

    private static JsonNode Edit(JsonNode document, JsonArray edits)
    {
        foreach (var edit in edits)
        {
            var path = edit!["path"]!.AsArray();
            var node = document;
            foreach (var key in path.Take(path.Count - 1))
                node = key!.GetValueKind() == System.Text.Json.JsonValueKind.Number ? node[key.GetValue<int>()]! : node[key.GetValue<string>()]!;
            var last = path[^1]!;
            bool index = last.GetValueKind() == System.Text.Json.JsonValueKind.Number;
            if (edit["move"] is JsonArray move)
            {
                var array = node[last.GetValue<string>()]!.AsArray();
                var item = array[move[0]!.GetValue<int>()]!;
                array.RemoveAt(move[0]!.GetValue<int>());
                array.Insert(move[1]!.GetValue<int>(), item);
            }
            else if (edit["remove"]?.GetValue<bool>() == true)
            {
                if (index) node.AsArray().RemoveAt(last.GetValue<int>());
                else node.AsObject().Remove(last.GetValue<string>());
            }
            else if (index) node[last.GetValue<int>()] = edit["value"]?.DeepClone();
            else node[last.GetValue<string>()] = edit["value"]?.DeepClone();
        }
        return document;
    }

    private static async Task<Run> CustomAsync(string definition, Action<Trial> body)
    {
        var registry = new ScenarioRegistry();
        registry.Register("stock", new Dictionary<string, OperationKind> { ["hold"] = OperationKind.Write },
            _ => new Lambda((t, _) =>
            {
                body(t);
                return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["short"] = 0 });
            }));
        var runner = new Runner(registry);
        return await runner.RunAsync(runner.Parse(File.ReadAllText(Path.Combine(Root.FullName, definition))), "custom");
    }

    [Fact]
    public async Task AFactTheDefinitionDoesNotAllowIsAHostDefect()
    {
        var run = await CustomAsync("experiments/stock/hold.json", t =>
        {
            t.Observe(new Fact("unit", Subject: 1));
            // A framework may swallow the error; the defect still ends the arm.
            try { t.Observe(new Fact("ghost")); }
            catch (Exception) { }
        });
        var row = Assert.Single(run.Results);
        // The admitted fact before the defect is not kept: the row has no decision.
        Assert.Equal(("Infrastructure Error", "infrastructure"), (row.Outcome, row.Issues.Single()));
        Assert.Empty(row.Facts);
        Assert.Empty(row.Decisions);
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
        // Negative control: a declared fact in range is recorded.
        var recorded = await CustomAsync("experiments/stock/hold.json", t =>
        {
            t.Observe(new Fact("unit", Subject: 1));
            t.Observe(new Fact("ledger"));
        });
        Assert.Equal(["unit", "ledger"], recorded.Results[0].Facts.Select(f => f.Role));
        Assert.Equal("Passed", recorded.Results[0].Outcome);
    }

    [Fact]
    public async Task AnAnchoredFactIsRefused()
    {
        var run = await CustomAsync("experiments/stock/hold.json", t => t.Observe(new Fact("unit", Subject: 1, Anchor: 1)));
        Assert.Equal("Infrastructure Error", run.Results[0].Outcome);
    }

    [Fact]
    public async Task ADefinitionWithoutDeclarationsRecordsNoFacts()
    {
        var run = await CustomAsync("experiments/stock/hold-v1.json", t => t.Observe(new Fact("anything", Subject: 200)));
        Assert.All(run.Results, row => Assert.Empty(row.Facts));
        Assert.Equal("Passed", run.Results[0].Outcome);
    }

    [Fact]
    public void ADefinitionRoundTripsItsFacts()
    {
        var plan = Experiment.Parse(File.ReadAllText(Path.Combine(Root.FullName, "experiments", "stock", "hold.json")));
        var definition = JsonNode.Parse(plan.Definition().GetRawText())!.AsObject();
        var keys = definition.Select(p => p.Key).ToList();
        Assert.Equal("facts", keys[keys.IndexOf("checks") + 1]);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(Experiment.Parse(definition.ToJsonString()).Definition().GetRawText()),
            definition));
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(
            """{"kind":"permits","grant":["unit","release"],"consume":["hold"],"scope":["subject"],"closed":"ledger"}"""),
            definition["checks"]![0]));
        Assert.Equal(4, plan.Facts.Count);
        Assert.True(plan.Facts[3].Seal);
    }

    [Theory]
    [InlineData("broken")]
    [InlineData("fixed")]
    public async Task ExploringFindsTheOversoldUnit(string variant)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plan = runner.Parse(File.ReadAllText(Path.Combine(Root.FullName, "experiments", "stock", "hold.json")));
        var found = await runner.ExploreAsync(plan, variant, 2);
        var findings = found.Candidates.Where(c => c.Verdict == "violation").ToList();
        if (variant == "broken")
        {
            var finding = Assert.Single(findings);
            Assert.Equal([("defer", "hold", (int?)1)], finding.Faults.Select(f => (f.Kind, f.Operation, f.Invocation)));
            Assert.Equal(["check-1"], finding.Issues);
            Assert.Single(found.Findings);
            Assert.Equal(4, Assert.Single(found.Findings).Facts.Count);
        }
        else Assert.Empty(findings);
        var read = Exploration.Parse(Encoding.UTF8.GetBytes(found.ToJson()));
        Assert.Equal(found.ToJson(), read.ToJson());
    }
}

/// <summary>The command line's text, read from the process-wide console, so it runs alone.</summary>
[Collection(nameof(ProcessEnvironment))]
public sealed class FactsConsoleTests
{
    [Fact]
    public async Task ADryRunPrintsEveryFieldOfAFactCheck()
    {
        var output = new StringWriter();
        var console = Console.Out;
        Console.SetOut(output);
        try
        {
            Assert.Equal(0, await Perturb.Cli.Commands.ExecuteAsync(
                ["run", Path.Combine(FactsTests.Root.FullName, "experiments", "stock", "hold.json"), "--dry-run"]));
        }
        finally { Console.SetOut(console); }
        var lines = output.ToString().Split(Environment.NewLine);
        // As Python's json.dumps writes them: the lists too, in field order.
        Assert.Contains("  check 1: permits {\"grant\": [\"unit\", \"release\"], \"consume\": [\"hold\"], "
            + "\"scope\": [\"subject\"], \"closed\": \"ledger\"}", lines);
        Assert.Contains("  check 2: count {\"role\": \"hold\", \"max\": 1, \"per\": [\"actor\"], \"closed\": \"ledger\"}", lines);
        Assert.Contains("  check 3: max {\"metric\": \"short\", \"limit\": 0}", lines);
    }
}

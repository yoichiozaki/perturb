using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>Sampling and tolerance in definitions (ADR 0027, #36).</summary>
public sealed class SamplingTests : IDisposable
{
    private static readonly DirectoryInfo Root = FindRoot();
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "sampling.json")))!;
    private static readonly Dictionary<string, Task<Run>> Runs = [];
    private static readonly string[] Fields = ["sampling", "tolerance", "confidence"];
    private readonly string root = Directory.CreateTempSubdirectory("perturb-sampling-").FullName;

    public void Dispose() => Directory.Delete(root, recursive: true);

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "sampling.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir;
    }

    private static string Definition(JsonNode? changes, int? seed = null)
    {
        var definition = JsonNode.Parse(File.ReadAllText(Path.Combine(Root.FullName, Vectors["base"]!.GetValue<string>())))!
            .AsObject();
        foreach (var (key, value) in changes?.AsObject() ?? [])
        {
            if (value is null) definition.Remove(key);
            else definition[key] = value.DeepClone();
        }
        if (seed is { } s) definition["seed"] = s;
        return definition.ToJsonString();
    }

    private static Task<Run> ExecuteAsync(JsonNode? changes, string variant, int? seed = null)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        return runner.RunAsync(runner.Parse(Definition(changes, seed)), variant);
    }

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    private static TheoryData<string> Names(string section) =>
        [.. Vectors[section]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> Definitions() => Names("definitions");
    public static TheoryData<string> Invalid() => Names("invalid");
    public static TheoryData<string> Stock() => Names("runs");
    public static TheoryData<string> Forgeries() => Names("forgeries");
    public static TheoryData<string> Pools() => Names("pools");
    public static TheoryData<string> Comparisons() => Names("comparisons");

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

    private static JsonNode? Stated(Assurance? a) => a is null ? null : new JsonObject
    {
        ["bound"] = a.Bound,
        ["confidence"] = a.Confidence,
        ["evaluated"] = a.Evaluated,
        ["failed"] = a.Failed,
        ["required"] = a.Required,
        ["verdict"] = a.Verdict,
        ["reason"] = a.Reason
    };

    [Theory]
    [MemberData(nameof(Definitions))]
    public void DefinitionVectors(string name)
    {
        var c = Case("definitions", name);
        var plan = Experiment.Parse(Definition(c["changes"]));
        var canonical = JsonNode.Parse(plan.Definition().GetRawText())!.AsObject();
        var keys = canonical.Select(p => p.Key).ToList();
        var declared = keys.Where(Fields.Contains).ToList();
        var expected = c["canonical"]!.AsObject();
        // The declaration closes the canonical definition, in a fixed order.
        Assert.Equal(expected.Select(p => p.Key), declared);
        Assert.Equal(declared, keys[(keys.Count - declared.Count)..]);
        foreach (var (key, value) in expected) Assert.True(JsonNode.DeepEquals(value, canonical[key]), key);
        Assert.Equal((plan.Sampling, plan.Tolerance, plan.Confidence),
            (expected["sampling"]?.GetValue<string>(), expected["tolerance"]?.GetValue<int>(),
                expected["confidence"]?.GetValue<int>()));
        Assert.Equal(plan.Definition().GetRawText(), Experiment.Parse(canonical.ToJsonString()).Definition().GetRawText());
    }

    [Theory]
    [MemberData(nameof(Invalid))]
    public void InvalidDefinitions(string name)
    {
        var c = Case("invalid", name);
        var refused = Assert.Throws<FormatException>(() => Experiment.Parse(Definition(c["changes"])));
        if (c["error"] is { } error) Assert.Equal(error.GetValue<string>(), refused.Message);
    }

    public static TheoryData<string, string> Misreads()
    {
        var data = new TheoryData<string, string>();
        foreach (var (seed, _) in Vectors["misreads"]!.AsObject())
        {
            data.Add(seed, "broken");
            data.Add(seed, "fixed");
        }
        return data;
    }

    [Theory]
    [MemberData(nameof(Misreads))]
    public async Task AMisreadRetriesTheRefund(string seed, string variant)
    {
        var run = await ExecuteAsync(new JsonObject { ["trials"] = 100 }, variant, int.Parse(seed));
        var treatments = run.Results.Where(r => r.Arm == "treatment").ToList();
        var retried = treatments.Where(r => r.Metrics["retries"] > 0).Select(r => r.Trial).ToList();
        Assert.Equal(Vectors["misreads"]![seed]!.AsArray().Select(n => n!.GetValue<int>()), retried);
        Assert.All(run.Results.Where(r => r.Arm == "control"),
            r => Assert.Equal((1, 0), (r.Metrics["refunds"], r.Metrics["retries"])));
        // Without an idempotency key the retry posts a second refund.
        Assert.Equal(variant == "broken" ? retried : [],
            treatments.Where(r => r.Metrics["refunds"] == 2).Select(r => r.Trial).ToList());
        Assert.All(treatments, r => Assert.InRange(r.Metrics["refunds"], 1, 2));
    }

    [Theory]
    [MemberData(nameof(Stock))]
    public async Task RunVectors(string name)
    {
        var c = Case("runs", name);
        var run = await RunAsync(name);
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        Assert.Equal(c["verdict"]!.GetValue<string>() == "passed", run.Passed);
        Assert.True(JsonNode.DeepEquals(c["assurance"], Stated(run.Assurance)), name);
        var document = JsonNode.Parse(run.ToJson())!.AsObject();
        Assert.Equal(c["assurance"] is not null, document.ContainsKey("assurance"));
        Assert.Equal(c["failed"]!.AsArray().Select(n => n!.GetValue<int>()),
            run.Results.Where(r => r.Outcome == "Failed").Select(r => r.Trial));
        Assert.All(run.Results.Where(r => r.Outcome == "Failed"), r => Assert.Equal("treatment", r.Arm));
        Assert.Equal(c["wilson"]!.GetValue<bool>(), Statistics.Compute(run).Wilson95 is not null);
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
    }

    [Fact]
    public async Task TheSameEvidenceWithoutADeclarationPasses()
    {
        // Negative control: 20 clean treatments pass a v1 definition, which claims nothing about a rate; declared with
        // a tolerance they are too few.
        var old = await RunAsync("v1-broken");
        var now = await RunAsync("20-broken");
        Assert.Equal(("passed", "incomplete"), (old.Verdict, now.Verdict));
        static IEnumerable<string> Rows(Run run) => run.Results.Select(r =>
            $"{r.Trial} {r.Arm} {r.Outcome} {string.Join(',', r.Metrics.OrderBy(m => m.Key, StringComparer.Ordinal))}");
        Assert.Equal(Rows(old), Rows(now));
        Assert.Contains("too_few", Assert.ThrowsAny<Exception>(now.AssertPassed).Message, StringComparison.Ordinal);
    }

    [Theory]
    [MemberData(nameof(Forgeries))]
    public async Task ForgeryVectors(string name)
    {
        var c = Case("forgeries", name);
        var document = JsonNode.Parse((await RunAsync(c["run"]!.GetValue<string>())).ToJson())!;
        foreach (var edit in c["edits"]!.AsArray())
        {
            var path = edit!["path"]!.AsArray().Select(p => p!.GetValue<string>()).ToArray();
            var node = path[..^1].Aggregate(document, (n, key) => n[key]!).AsObject();
            if (edit["remove"]?.GetValue<bool>() == true) node.Remove(path[^1]);
            else node[path[^1]] = edit["value"]?.DeepClone();
        }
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

    [Theory]
    [MemberData(nameof(Pools))]
    public async Task PoolVectors(string name)
    {
        var c = Case("pools", name);
        var runs = new List<Run>();
        foreach (var seed in c["seeds"]!.AsArray())
            runs.Add(await ExecuteAsync(c["changes"], c["variant"]!.GetValue<string>(), seed!.GetValue<int>()));
        if (c["refused"]?.GetValue<bool>() == true)
        {
            var error = Assert.ThrowsAny<ArgumentException>(() => Pool.Compute(runs, c["bound"]!.GetValue<int>()));
            Assert.Contains("without a bound", error.Message, StringComparison.Ordinal);
            return;
        }
        var pool = Pool.Compute(runs);
        Assert.Equal(c["verdict"]!.GetValue<string>(), pool.Verdict);
        Assert.True(JsonNode.DeepEquals(c["assurance"], Stated(pool.Assurance)), name);
    }

    [Theory]
    [MemberData(nameof(Comparisons))]
    public async Task ComparisonVectors(string name)
    {
        var c = Case("comparisons", name);
        var change = Comparison.Compute(await ExecuteAsync(c["changes"], "broken"), await ExecuteAsync(c["changes"], "fixed"));
        Assert.Equal((c["method"]!.GetValue<string>(), c["verdict"]!.GetValue<string>(), c["paired"]!.GetValue<string>()),
            (change.Method, change.Verdict, change.Paired!.Verdict));
    }

    private sealed class Probe(string acts) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            char act = trial.Arm == "treatment" ? acts[trial.Number - 1] : 'p';
            try
            {
                await trial.ReadAsync("get", _ => Task.FromResult("ok"));
            }
            catch (InjectedFault) when (act == 'c')
            {
                throw;
            }
            catch (InjectedFault)
            {
            }
            try
            {
                await trial.CallAsync("put", _ => Task.FromResult(1));
            }
            catch (InjectedFault)
            {
            }
            return new Dictionary<string, int> { ["ok"] = act == 'v' ? 0 : 1 };
        }
    }

    public static TheoryData<string> Crashes() =>
        [.. Vectors["crashes"]!["cases"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    // The case's definition run with the probe acting as side says.
    private static Task<Run> CrashingAsync(JsonObject c, string side)
    {
        var definition = Vectors["crashes"]!["definition"]!.DeepClone().AsObject();
        foreach (var (key, value) in c["changes"]!.AsObject())
        {
            if (value is null) definition.Remove(key);
            else definition[key] = value.DeepClone();
        }
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind>
        {
            ["get"] = OperationKind.Read,
            ["put"] = OperationKind.Call
        }, _ => new Probe(Vectors["crashes"]![side]!.GetValue<string>()));
        var runner = new Runner(registry);
        return runner.RunAsync(runner.Parse(definition.ToJsonString()));
    }

    [Theory]
    [MemberData(nameof(Crashes))]
    public async Task ACrashOnTheFaultIsAFailureInV3(string name)
    {
        var c = Vectors["crashes"]!["cases"]!.AsArray().Single(v => v!["name"]!.GetValue<string>() == name)!.AsObject();
        var before = await CrashingAsync(c, "before");
        var after = await CrashingAsync(c, "after");
        static int[] Counts(Run run) => [Statistics.Compute(run).Evaluated, Statistics.Compute(run).Failed];
        static int[] Expected(JsonNode? node) => [.. node!.AsArray().Select(n => n!.GetValue<int>())];
        Assert.Equal([Expected(c["before"]), Expected(c["after"])], [Counts(before), Counts(after)]);
        var change = Comparison.Compute(before, after);
        Assert.Equal((c["method"]!.GetValue<string>(), c["verdict"]!.GetValue<string>(), c["paired"]!.GetValue<string>(),
            c["pairs"]!.GetValue<int>()), (change.Method, change.Verdict, change.Paired!.Verdict, change.Paired.Pairs));
        Assert.Equal(c["warnings"]!.AsArray().Select(w => w!.GetValue<string>()), change.Warnings);
        Assert.True(JsonNode.DeepEquals(c["assurance"], Stated(after.Assurance)), name);
        Assert.True(JsonNode.DeepEquals(c["assurance"], Stated(Pool.Compute([after]).Assurance)), name);
        // A reader recomputes the assurance from the rows and refuses one that differs.
        Assert.Equal(after, Run.Parse(Encoding.UTF8.GetBytes(after.ToJson())));
    }

    [Fact]
    public async Task AttritionBlocksAnImprovement()
    {
        var changes = new JsonObject { ["sampling"] = "scripted", ["tolerance"] = null, ["confidence"] = null };
        var before = await ExecuteAsync(changes, "broken");
        var after = await ExecuteAsync(changes, "fixed");
        var change = Comparison.Compute(before, after);
        Assert.Equal(("improved", "improved"), (change.Verdict, change.Paired!.Verdict));
        // The last treatment of the fixed run never ran.
        var shortRun = after with { Results = [.. after.Results.SkipLast(1)] };
        change = Comparison.Compute(before, shortRun);
        Assert.Contains("attrition", change.Warnings);
        Assert.Equal(("insufficient", "insufficient"), (change.Verdict, change.Paired!.Verdict));
        // Attrition never hides a regression.
        change = Comparison.Compute(shortRun, before);
        Assert.Equal(("regressed", "regressed"), (change.Verdict, change.Paired!.Verdict));
    }

    [Fact]
    public async Task ExplorationRefusesIndependentSampling()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var error = await Assert.ThrowsAnyAsync<ArgumentException>(
            () => runner.ExploreAsync(runner.Parse(Definition(null)), "fixed", 1));
        Assert.Contains("cannot sample independent trials", error.Message, StringComparison.Ordinal);
        var scripted = runner.Parse(Definition(new JsonObject
        {
            ["trials"] = 2,
            ["sampling"] = "scripted",
            ["tolerance"] = null,
            ["confidence"] = null
        }));
        var found = await runner.ExploreAsync(scripted, "fixed", 1);
        Assert.Equal("scripted", Exploration.Parse(Encoding.UTF8.GetBytes(found.ToJson())).Design.Sampling);
        var document = JsonNode.Parse(found.ToJson())!;
        document["design"]!["sampling"] = "independent";
        var refused = Assert.Throws<FormatException>(() => Exploration.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
        Assert.Contains("cannot sample independent trials", refused.Message, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("fixed", null, null)]
    [InlineData("20-broken", "error", "too_few")]
    [InlineData("no-tolerance", "error", "no_tolerance")]
    [InlineData("broken", "skipped", "failure")]
    [InlineData("v1-broken", "absent", null)]
    [InlineData("scripted-broken", "absent", null)]
    public async Task JUnitStatesTheAssurance(string name, string? element, string? message)
    {
        var run = await RunAsync(name);
        Reports.Write(run, root);
        string junit = File.ReadAllText(Path.Combine(root, "junit.xml"));
        int start = junit.IndexOf("<testsuite", StringComparison.Ordinal);
        string head = junit[start..junit.IndexOf('>', start)];
        int index = junit.LastIndexOf("<testcase classname=\"outage\" name=\"assurance\"", StringComparison.Ordinal);
        if (element == "absent")
        {
            Assert.True(index < 0 && !head.Contains("skipped=", StringComparison.Ordinal));
            return;
        }
        Assert.Equal(element == "skipped", head.Contains("skipped=\"1\"", StringComparison.Ordinal));
        string tail = junit[index..];
        if (element is null) Assert.StartsWith("<testcase classname=\"outage\" name=\"assurance\" />", tail, StringComparison.Ordinal);
        else Assert.Contains($"<{element} message=\"{message}\">Assurance: ", tail, StringComparison.Ordinal);
        int errors = run.Results.Count(r => r.Outcome is not ("Passed" or "Failed")) + (element == "error" ? 1 : 0);
        Assert.Contains($"errors=\"{errors}\"", head, StringComparison.Ordinal);
    }
}

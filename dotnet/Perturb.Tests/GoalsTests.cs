using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>Checks that judge only controls (ADR 0053, #72): the shared vectors of conformance/goals.json.</summary>
public sealed class GoalsTests
{
    private static readonly JsonNode Vectors = JsonNode.Parse(File.ReadAllBytes(Path.Combine(FindRoot(), "conformance",
        "goals.json")))!;

    private static string FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "goals.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir.FullName;
    }

    private sealed class Body(JsonNode @case) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            string arm = "control";
            try { await trial.CallAsync("step", _ => Task.FromResult("ok")); }
            catch (InjectedFault) { arm = "treatment"; }
            return @case[arm]!.AsObject().ToDictionary(p => p.Key, p => p.Value!.GetValue<int>());
        }
    }

    private static JsonNode Case(string name) =>
        Vectors["cases"]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!;

    private static async Task<Run> RecordAsync(JsonNode @case)
    {
        var registry = new ScenarioRegistry();
        registry.Register("goal", new Dictionary<string, OperationKind> { ["step"] = OperationKind.Call },
            _ => new Body(@case));
        var runner = new Runner(registry);
        return await runner.RunAsync(runner.Parse(Vectors["definition"]!.ToJsonString()), "custom");
    }

    public static TheoryData<string> Cases() => [.. Vectors["cases"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> Forgeries() =>
        [.. Vectors["forged"]!.AsArray().Select(f => f!["name"]!.GetValue<string>())];

    public static TheoryData<string> Invalid() =>
        [.. Vectors["invalid"]!.AsArray().Select(i => i!["name"]!.GetValue<string>())];

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task AGoalJudgesOnlyTheControls(string name)
    {
        var @case = Case(name);
        var run = await RecordAsync(@case);
        Assert.Equal(@case["outcomes"]!.AsArray().Select(o => o!.GetValue<string>()), run.Results.Select(r => r.Outcome));
        Assert.Equal(@case["issues"]!.AsArray().Select(i => string.Join(",", i!.AsArray().Select(x => x!.GetValue<string>()))),
            run.Results.Select(r => string.Join(",", r.Issues)));
        Assert.Equal(@case["verdict"]!.GetValue<string>(), run.Verdict);
        Assert.Equal(run.Verdict, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())).Verdict);
    }

    [Theory]
    [MemberData(nameof(Forgeries))]
    public async Task AForgedGoalIsRefused(string name)
    {
        var forgery = Vectors["forged"]!.AsArray().Single(f => f!["name"]!.GetValue<string>() == name)!;
        var document = JsonNode.Parse((await RecordAsync(Case(forgery["case"]!.GetValue<string>()))).ToJson())!;
        var path = forgery["path"]!.AsArray();
        var node = document;
        foreach (var key in path.Take(path.Count - 1))
            node = key!.GetValueKind() == System.Text.Json.JsonValueKind.Number ? node[key.GetValue<int>()]! : node[key.GetValue<string>()]!;
        var last = path[^1]!;
        if (forgery["value"] is null)
        {
            if (last.GetValueKind() == System.Text.Json.JsonValueKind.Number) node.AsArray().RemoveAt(last.GetValue<int>());
            else node.AsObject().Remove(last.GetValue<string>());
        }
        else if (last.GetValueKind() == System.Text.Json.JsonValueKind.Number) node[last.GetValue<int>()] = forgery["value"]!.DeepClone();
        else node[last.GetValue<string>()] = forgery["value"]!.DeepClone();
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
    }

    [Theory]
    [MemberData(nameof(Invalid))]
    public void AnInvalidGoalIsRefused(string name)
    {
        var invalid = Vectors["invalid"]!.AsArray().Single(i => i!["name"]!.GetValue<string>() == name)!;
        var definition = Vectors["definition"]!.DeepClone();
        if (invalid["apiVersion"] is { } version) definition["apiVersion"] = version.DeepClone();
        if (invalid.AsObject().TryGetPropertyValue("sampling", out var sampling) && sampling is null)
            definition.AsObject().Remove("sampling");
        definition["checks"] = new JsonArray(invalid["check"]!.DeepClone());
        Assert.Throws<FormatException>(() => Experiment.Parse(definition.ToJsonString()));
    }

    [Fact]
    public void TheDefinitionWritesTheArmAfterTheLimit()
    {
        var plan = Experiment.Parse(Vectors["definition"]!.ToJsonString());
        var written = JsonNode.Parse(plan.Definition().GetRawText())!;
        Assert.Equal(Vectors["definition"]!["checks"]!.ToJsonString(), written["checks"]!.ToJsonString());
        Assert.Equal(["kind", "metric", "limit", "arm"], written["checks"]![0]!.AsObject().Select(p => p.Key));
    }
}

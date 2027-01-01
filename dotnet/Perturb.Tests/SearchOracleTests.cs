using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>The native search and verify-search reader against R-SEARCH (#94).</summary>
public sealed class SearchOracleTests
{
    private static readonly string Root = Path.Combine(FactsTests.Root.FullName, "conformance");
    private static readonly Dictionary<string, JsonObject> Cases =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, "search-oracle.json")))!["cases"]!.AsArray()
            .OfType<JsonObject>().ToDictionary(c => (string)c["name"]!, StringComparer.Ordinal);

    public static TheoryData<string> Searches()
    {
        var data = new TheoryData<string>();
        foreach (string name in Cases.Keys) data.Add(name);
        return data;
    }

    public static TheoryData<string, string> Forgeries()
    {
        var data = new TheoryData<string, string>();
        foreach (var (name, c) in Cases)
            foreach (var (rule, _) in c["forgeries"]!.AsObject()) data.Add(name, rule);
        return data;
    }

    private static JsonObject Load(string name) =>
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, "scripts", $"{name}.json")))!.AsObject();

    private static Exploration Read(JsonNode record) => Exploration.Parse(Encoding.UTF8.GetBytes(record.ToJsonString()));

    private sealed class Workload(JsonObject script, JsonObject? second, Script.State? state, Action started) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            started();
            var chosen = trial.Number == 2 && second is not null ? second : script;
            return new Script(chosen, state).ExecuteAsync(trial, cancellationToken);
        }
    }

    [Theory]
    [MemberData(nameof(Searches))]
    public async Task TheSearchWritesTheOracleRecord(string name)
    {
        var c = Cases[name];
        var options = c["options"]!;
        var script = Load((string)c["script"]!);
        var second = c["second"] is { } other ? Load((string)other!) : null;
        var state = new Script.State();
        var handlers = Script.Handlers(script, state);
        int parallel = (int?)options["parallel"] ?? 1;
        Assert.True(handlers.Count == 0 || parallel == 1);
        int arms = 0, recorded = 0, polls = 0;
        int? stop = (int?)options["stop"], stopPoll = (int?)options["stopPoll"];
        bool Stopped() => Volatile.Read(ref recorded) == stop ||
            (recorded > 0 && Interlocked.Increment(ref polls) == stopPoll);
        var registry = new ScenarioRegistry();
        registry.Register((string)c["definition"]!["target"]!, Script.Operations(script),
            _ => new Workload(script, second, handlers.Count == 0 ? null : state, () => Interlocked.Increment(ref arms)));
        var runner = new Runner(registry, handlers, stop: Stopped);
        var plan = runner.Parse(c["definition"]!.ToJsonString());
        var saved = c["resume"] is { } prior ? Read(Cases[(string)prior!]["expected"]!) : null;
        var manifest = new Dictionary<string, string> { ["workload"] = (string)script["name"]! };
        Exploration found;
        try
        {
            BoundaryTests.SearchLimit.Value = (int?)options["limit"];
            found = await runner.ExploreAsync(plan, (string?)options["variant"] ?? "custom",
                depth: (int?)options["depth"] ?? 2, budget: (int?)options["budget"] ?? 256,
                parallel: parallel, work: (int?)options["work"], resume: saved, manifest: manifest,
                alone: options["alone"]?.AsArray().Select(op => (string)op!),
                progress: count => Volatile.Write(ref recorded, count));
        }
        finally
        {
            BoundaryTests.SearchLimit.Value = null;
        }
        var actual = JsonNode.Parse(found.ToJson())!;
        var labels = actual["manifest"]!.AsObject();
        foreach (var key in labels.Select(p => p.Key).Where(k => k.StartsWith("perturb.", StringComparison.Ordinal)).ToArray())
            labels.Remove(key);
        Assert.True(JsonNode.DeepEquals(c["expected"], actual), $"{name}: {actual.ToJsonString()}");
        Assert.True(JsonNode.DeepEquals(actual, JsonNode.Parse(Read(actual).ToJson())));
        if (c["arms"] is { } count) Assert.Equal((int)count, arms);
    }

    [Theory]
    [MemberData(nameof(Forgeries))]
    public void TheSearchReaderRefusesAForgery(string name, string rule)
    {
        var c = Cases[name];
        Assert.True(JsonNode.DeepEquals(c["expected"], JsonNode.Parse(Read(c["expected"]!).ToJson())));
        Assert.Throws<FormatException>(() => Read(c["forgeries"]![rule]!));
    }
}

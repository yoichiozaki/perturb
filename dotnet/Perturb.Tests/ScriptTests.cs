using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>
/// Both SDKs against the reference interpreter (#32). conformance/oracle.json holds the record that
/// conformance/oracle.py computes for each script and definition. The SDK must write exactly that record, its reader
/// must accept it, and its reader must refuse every mutant record the oracle marks as a forgery.
/// </summary>
public sealed class ScriptTests
{
    [Theory]
    [InlineData("""{"unknown":"x"}""")]
    [InlineData("""{"mark":"x","extra":true}""")]
    [InlineData("""{"mark":"x","note":"y"}""")]
    [InlineData("""{"read":"x","value":"a","posted":"b"}""")]
    [InlineData("""{"write":"x","key":"k","commit":"maybe"}""")]
    [InlineData("""{"write":"x","key":"k","commit":"fresh","again":{"key":"x"}}""")]
    [InlineData("""{"write":"x","key":"k","commit":"fresh","again":{"key":"x","commit":"fresh","extra":true}}""")]
    [InlineData("""{"settle":false}""")]
    [InlineData("""{"settle":1}""")]
    [InlineData("""{"wait":-1}""")]
    [InlineData("""{"expose":"unknown"}""")]
    [InlineData("""{"if":"x","is":"y","then":[],"else":[{"count":"x","extra":1}]}""")]
    [InlineData("""{"try":[],"catch":[{"unknown":"x"}]}""")]
    [InlineData("""{"gather":[[{"call":"x","extra":1}]]}""")]
    [InlineData("""{"observe":"x","color":1}""")]
    [InlineData("""{"observe":1}""")]
    [InlineData("""{"observe":"x","subject":"1"}""")]
    [InlineData("""{"observe":"x","subject":true}""")]
    [InlineData("""{"observe":"x","complete":1}""")]
    [InlineData("""{"observe":"x","times":0}""")]
    [InlineData("""{"observe":"x","states":"subject"}""")]
    [InlineData("""{"gather":[[{"observe":"x"}]]}""")]
    [InlineData("""{"call":"x","inside":[{"mark":"y"}]}""")]
    [InlineData("""{"call":"x","inside":[{"observe":"y","extra":1}]}""")]
    [InlineData("""{"read":"x","value":"a","inside":[{"join":"y"}]}""")]
    [InlineData("""{"read":"x","value":"a","unchanged":true,"inside":[]}""")]
    [InlineData("""{"spawn":"x"}""")]
    [InlineData("""{"spawn":"x","steps":[{"call":"y"}]}""")]
    [InlineData("""{"attempt":1}""")]
    [InlineData("""{"attempt":"x","agent":"y"}""")]
    [InlineData("""{"omit":["x"]}""")]
    [InlineData("""{"read":"x","value":"a","inside":[{"attempt":"y"}]}""")]
    [InlineData("""{"call":"x","inside":[{"omit":"y"}]}""")]
    public void RejectsInvalidStepsBeforeRunning(string json)
    {
        var script = new JsonObject
        {
            ["name"] = "test",
            ["operations"] = new JsonObject(),
            ["steps"] = new JsonArray(JsonNode.Parse(json)),
            ["metrics"] = new JsonObject(),
        };
        Assert.Throws<ArgumentException>(() => new Script(script));
    }

    [Fact]
    public void RejectsUnknownScriptFields()
    {
        var script = new JsonObject
        {
            ["name"] = "test",
            ["operations"] = new JsonObject(),
            ["steps"] = new JsonArray(),
            ["metrics"] = new JsonObject(),
            ["extra"] = true,
        };
        Assert.Throws<ArgumentException>(() => new Script(script));
    }

    [Fact]
    public void RejectsBuiltInCustomHandlers()
    {
        var script = new JsonObject
        {
            ["name"] = "test",
            ["operations"] = new JsonObject(),
            ["steps"] = new JsonArray(),
            ["metrics"] = new JsonObject(),
            ["handlers"] = new JsonObject { ["outage"] = new JsonObject { ["effect"] = "continue" } },
        };
        Assert.Throws<ArgumentException>(() => new Script(script));
    }

    private static readonly DirectoryInfo Root = FindRoot();
    // generate.py --sweep points the tests at more sampled cases.
    private static readonly JsonArray Cases = JsonNode.Parse(File.ReadAllBytes(
        Environment.GetEnvironmentVariable("PERTURB_ORACLE") is { Length: > 0 } swept
            ? swept
            : Path.Combine(Root.FullName, "conformance", "oracle.json")))!["cases"]!.AsArray();
    private static readonly Dictionary<string, JsonObject> Scripts = Directory
        .GetFiles(Path.Combine(Root.FullName, "conformance", "scripts"), "*.json")
        .Select(path => JsonNode.Parse(File.ReadAllBytes(path))!.AsObject())
        .ToDictionary(script => (string)script["name"]!, StringComparer.Ordinal);

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "oracle.json"))) dir = dir.Parent;
        return dir ?? throw new DirectoryNotFoundException("conformance/oracle.json");
    }

    public static TheoryData<string> CaseNames()
    {
        var data = new TheoryData<string>();
        foreach (var c in Cases) data.Add((string)c!["name"]!);
        return data;
    }

    public static TheoryData<string, string> ForgeryNames()
    {
        var data = new TheoryData<string, string>();
        foreach (var c in Cases)
            foreach (var (rule, _) in c!["forgeries"]!.AsObject())
                data.Add((string)c["name"]!, rule);
        return data;
    }

    private static JsonObject Case(string name) => Cases.Single(c => (string)c!["name"]! == name)!.AsObject();

    private static async Task<JsonObject> RecordAsync(JsonNode definition, string name)
    {
        var script = Scripts[name];
        var state = new Script.State();
        var registry = new ScenarioRegistry();
        registry.Register(name, Script.Operations(script), _ => new Script(script, state));
        var runner = new Runner(registry, Script.Handlers(script, state));
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
        return JsonNode.Parse(run.ToJson())!.AsObject();
    }

    private static readonly string[] FactFields =
        ["role", "subject", "value", "revision", "actor", "unit", "source", "complete", "anchor", "call"];
    private static readonly string[] DecisionFields = ["passed", "reason", "fact", "reference"];
    private static readonly string[] AssuranceFields =
        ["bound", "confidence", "evaluated", "failed", "required", "verdict", "reason"];

    // A row's facts or decisions as the values of their fields, null for the passed that an unknown decision omits.
    private static JsonArray Values(JsonArray items, string[] fields) =>
        new([.. items.Select(item => new JsonArray([.. fields.Select(field => item![field]?.DeepClone())]))]);

    private static JsonArray Objects(JsonArray items, string[] fields) =>
        new([.. items.Select(item => new JsonObject(fields.Zip(item!.AsArray())
            .Where(pair => pair.Second is not null)
            .Select(pair => KeyValuePair.Create(pair.First, pair.Second?.DeepClone()))))]);

    private static JsonObject Compact(JsonObject record)
    {
        var rows = new JsonArray();
        foreach (var row in record["results"]!.AsArray())
        {
            var events = new JsonArray();
            foreach (var e in row!["events"]!.AsArray())
            {
                var item = new JsonArray(e!["kind"]!.DeepClone(), e["name"]!.DeepClone(), e["agent"]!.DeepClone(),
                    e["rule"]!.DeepClone());
                if (e["call"] is { } call) item.Add(call.DeepClone());
                if (e["stop"] is { } stop)
                {
                    item.Add(stop.DeepClone());
                    item.Add(e["exposure"]!.DeepClone());
                }
                if (e["time"] is { } time) item.Add(new JsonArray("time", time.DeepClone()));
                if ((bool?)e["gather"] == true) item.Add(JsonValue.Create("gather"));
                events.Add(item);
            }
            var compact = new JsonObject
            {
                ["trial"] = row["trial"]!.DeepClone(),
                ["arm"] = row["arm"]!.DeepClone(),
                ["outcome"] = row["outcome"]!.DeepClone(),
                ["issues"] = row["issues"]!.DeepClone(),
                ["metrics"] = row["metrics"]!.DeepClone(),
                ["events"] = events,
            };
            if (row["facts"] is { } facts) compact["facts"] = Values(facts.AsArray(), FactFields);
            if (row["decisions"] is { } decisions) compact["decisions"] = Values(decisions.AsArray(), DecisionFields);
            rows.Add(compact);
        }
        var compacted = new JsonObject { ["verdict"] = record["verdict"]!.DeepClone(), ["results"] = rows };
        if (record["assurance"] is { } assurance)
            compacted["assurance"] = new JsonArray([.. AssuranceFields.Select(field => assurance[field]?.DeepClone())]);
        return compacted;
    }

    private static JsonObject Expand(JsonObject record, JsonObject forged)
    {
        bool attempts = (string)record["apiVersion"]! == Experiment.V3;
        var rows = new JsonArray();
        foreach (var row in forged["results"]!.AsArray())
        {
            var events = new JsonArray();
            int seq = 0;
            foreach (var node in row!["events"]!.AsArray())
            {
                var item = node!.AsArray().Select(x => x?.DeepClone()).ToList();
                string kind = (string)item[0]!;
                var e = new JsonObject
                {
                    ["seq"] = ++seq,
                    ["kind"] = kind,
                    ["name"] = item[1],
                    ["agent"] = item[2],
                    ["rule"] = item[3],
                };
                bool gather = item.Count > 4 && item[^1] is JsonValue last && last.TryGetValue(out string? text)
                    && text == "gather";
                if (gather) item.RemoveAt(item.Count - 1);
                int? time = null;
                if (item.Count > 4 && item[^1] is JsonArray timed && timed.Count == 2
                    && (string?)timed[0] == "time")
                {
                    time = (int)timed[1]!;
                    item.RemoveAt(item.Count - 1);
                }
                if (attempts && kind is "inject" or "commit" or "unknown" or "complete")
                {
                    e["call"] = item[4];
                    if (kind == "inject")
                    {
                        e["stop"] = item[5];
                        e["exposure"] = item[6];
                    }
                }
                if (gather) e["gather"] = true;
                if (time is { } at) e["time"] = at;
                events.Add(e);
            }
            var copy = row.DeepClone().AsObject();
            copy["events"] = events;
            if (copy["facts"] is { } facts) copy["facts"] = Objects(facts.AsArray(), FactFields);
            if (copy["decisions"] is { } decisions) copy["decisions"] = Objects(decisions.AsArray(), DecisionFields);
            rows.Add(copy);
        }
        var result = record.DeepClone().AsObject();
        result["verdict"] = forged["verdict"]!.DeepClone();
        result["results"] = rows;
        result.Remove("assurance");
        // Unlike a row's, an assurance states its null fields.
        if (forged["assurance"] is { } assurance)
            result["assurance"] = new JsonObject(AssuranceFields.Zip(assurance.AsArray())
                .Select(pair => KeyValuePair.Create(pair.First, pair.Second?.DeepClone())));
        return result;
    }

    private static bool Accepted(JsonObject record)
    {
        try
        {
            Run.Parse(Encoding.UTF8.GetBytes(record.ToJsonString()));
            return true;
        }
        catch (FormatException)
        {
            return false;
        }
    }

    [Theory]
    [MemberData(nameof(CaseNames))]
    public async Task TheSdkWritesTheRecordTheOracleComputes(string name)
    {
        var c = Case(name);
        var record = await RecordAsync(c["definition"]!, (string)c["script"]!);
        var actual = Compact(record);
        Assert.True(JsonNode.DeepEquals(c["expected"], actual), $"{name}: {actual.ToJsonString()}");
        Assert.True(Accepted(record));
    }

    [Theory]
    [MemberData(nameof(ForgeryNames))]
    public async Task TheReaderRefusesARecordThatBreaksARule(string name, string rule)
    {
        var c = Case(name);
        var record = await RecordAsync(c["definition"]!, (string)c["script"]!);
        Assert.True(Accepted(record));
        var forged = Expand(record, c["forgeries"]![rule]!.AsObject());
        Assert.True(JsonNode.DeepEquals(c["forgeries"]![rule], Compact(forged)));
        Assert.False(Accepted(forged), $"The reader accepted a record that breaks {rule}.");
    }

    [Fact]
    public async Task TheRefundScriptsReproduceTheGoldenTrace()
    {
        var golden = JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "refund.golden.json")))!;
        var definition = JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "experiments", "refund.json")))!.AsObject();
        foreach (var variant in new[] { "broken", "fixed" })
        {
            definition["target"] = $"refund-{variant}";
            var record = await RecordAsync(definition, $"refund-{variant}");
            var treatments = record["results"]!.AsArray().Where(r => (string)r!["arm"]! == "treatment").ToList();
            Assert.Equal((int)definition["trials"]!, treatments.Count);
            foreach (var row in treatments)
                Assert.Equal(golden[variant]!.ToJsonString(), new JsonArray(row!["events"]!.AsArray()
                    .Select(e => (JsonNode)new JsonArray(e!["kind"]!.DeepClone(), e["name"]!.DeepClone())).ToArray()).ToJsonString());
            Assert.Equal(variant == "broken" ? "violation" : "passed", (string)record["verdict"]!);
        }
    }
}

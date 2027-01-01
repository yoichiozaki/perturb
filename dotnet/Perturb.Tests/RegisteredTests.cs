using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>What a perturb.dev/v3 record registered (ADR 0052, #71).</summary>
public sealed class RegisteredTests
{
    private static readonly DirectoryInfo Root = FindRoot();
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "registered.json")))!;
    private static readonly string Rename = Vectors["rename"]!.GetValue<string>();
    private static readonly Dictionary<string, Task<string>> Made = [];

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "registered.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir;
    }

    private static Task<string> Once(string key, Func<Task<string>> make)
    {
        lock (Made)
        {
            if (!Made.TryGetValue(key, out var made)) made = Made[key] = make();
            return made;
        }
    }

    private static Experiment Load(Runner runner, JsonNode settings) => runner.Parse(
        File.ReadAllText(Path.Combine(Root.FullName, settings["definition"]!.GetValue<string>())));

    private static Task<string> Record(string name) => Once($"run {name}", async () =>
    {
        var settings = Vectors["runs"]![name]!;
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        return (await runner.RunAsync(Load(runner, settings), settings["variant"]!.GetValue<string>())).ToJson();
    });

    private static Task<string> Searched(string name, IReadOnlyDictionary<string, string>? manifest = null) =>
        Once($"search {name} {string.Join(',', (manifest ?? new Dictionary<string, string>()).Select(m => $"{m.Key}={m.Value}"))}",
            async () =>
            {
                var settings = Vectors["searches"]![name]!;
                var runner = new Runner(ScenarioRegistry.BuiltIns());
                return (await runner.ExploreAsync(Load(runner, settings), settings["variant"]!.GetValue<string>(),
                    settings["depth"]!.GetValue<int>(), settings["budget"]!.GetValue<int>(), manifest: manifest)).ToJson();
            });

    private static bool Accepted(JsonNode document, bool search)
    {
        var bytes = Encoding.UTF8.GetBytes(document.ToJsonString());
        try
        {
            if (search) Exploration.Parse(bytes);
            else Run.Parse(bytes);
        }
        catch (FormatException)
        {
            return false;
        }
        return true;
    }

    private static List<JsonNode> Rows(JsonNode document, bool search)
    {
        if (!search) return [.. document["results"]!.AsArray().Select(r => r!)];
        var boundary = document["boundary"]!;
        return
        [
            .. boundary["baseline"]!.AsArray().Select(r => r!),
            .. boundary["extended"]!.AsArray().SelectMany(x => x!["rows"]!.AsArray().Select(r => r!)),
            .. document["candidates"]!.AsArray().SelectMany(c => c!["evidence"]!.AsArray().Select(r => r!)),
        ];
    }

    // Each document with one call, commit or unknown effect, or one listed call, renamed to an operation that was not
    // registered.
    private static IEnumerable<JsonNode> Renamed(string text, bool search)
    {
        var rows = Rows(JsonNode.Parse(text)!, search);
        for (int r = 0; r < rows.Count; r++)
        {
            var events = rows[r]["events"]!.AsArray();
            for (int n = 0; n < events.Count; n++)
            {
                if (events[n]!["kind"]!.GetValue<string>() is not ("call" or "commit" or "unknown")) continue;
                var copied = JsonNode.Parse(text)!;
                Rows(copied, search)[r]["events"]![n]!["name"] = Rename;
                yield return copied;
            }
        }
        if (!search) yield break;
        int calls = JsonNode.Parse(text)!["boundary"]!["calls"]!.AsArray().Count;
        for (int n = 0; n < calls; n++)
        {
            var copied = JsonNode.Parse(text)!;
            copied["boundary"]!["calls"]![n]!["operation"] = Rename;
            yield return copied;
        }
    }

    public static TheoryData<string, bool> Sources()
    {
        var data = new TheoryData<string, bool>();
        foreach (var name in Vectors["runs"]!.AsObject().Select(p => p.Key)) data.Add(name, false);
        foreach (var name in Vectors["searches"]!.AsObject().Select(p => p.Key)) data.Add(name, true);
        return data;
    }

    [Theory]
    [MemberData(nameof(Sources))]
    public async Task ARecordStatesWhatWasRegisteredAndRefusesARenamedOperation(string name, bool search)
    {
        var settings = Vectors[search ? "searches" : "runs"]![name]!;
        string text = search ? await Searched(name) : await Record(name);
        var document = JsonNode.Parse(text)!;
        Assert.True(JsonNode.DeepEquals(settings["registered"], document["registered"]));
        Assert.Equal(settings["keys"]!.AsArray().Select(k => k!.GetValue<string>()),
            document.AsObject().Select(p => p.Key));
        Assert.True(Accepted(document, search));
        var renamed = Renamed(text, search).ToList();
        Assert.Equal(settings["renamed"]!.GetValue<int>(), renamed.Count);
        Assert.DoesNotContain(renamed, d => Accepted(d, search));
    }

    public static TheoryData<string> Runs()
    {
        var data = new TheoryData<string>();
        foreach (var name in Vectors["runs"]!.AsObject().Select(p => p.Key)) data.Add(name);
        return data;
    }

    [Theory]
    [MemberData(nameof(Runs))]
    public async Task AnAgentRenamedInEveryEventStaysUndetectable(string name)
    {
        var document = JsonNode.Parse(await Record(name))!;
        foreach (var row in document["results"]!.AsArray())
            foreach (var e in row!["events"]!.AsArray())
                e!["agent"] = e["agent"]!.GetValue<string>() + "x";
        Assert.True(Accepted(document, false));
    }

    public static TheoryData<string> Cases()
    {
        var data = new TheoryData<string>();
        foreach (var c in Vectors["cases"]!.AsArray()) data.Add(c!["name"]!.GetValue<string>());
        return data;
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task RegisteredVectors(string name)
    {
        var c = Vectors["cases"]!.AsArray().Single(x => x!["name"]!.GetValue<string>() == name)!;
        bool search = c["search"] is not null;
        var document = JsonNode.Parse(search ? await Searched(c["search"]!.GetValue<string>())
            : await Record(c["run"]!.GetValue<string>()))!;
        foreach (var edit in c["edits"]?.AsArray() ?? [])
        {
            var path = edit!["path"]!.AsArray().Select(k => k!.GetValue<string>()).ToArray();
            var node = document;
            foreach (var key in path[..^1]) node = node[key]!;
            if (edit["remove"]?.GetValue<bool>() == true) node.AsObject().Remove(path[^1]);
            else node[path[^1]] = edit["value"]!.DeepClone();
        }
        if (c["operations"] is { } count)
        {
            var registered = document["registered"]!;
            var operations = registered["operations"]!.AsObject().ToDictionary(p => p.Key, p => p.Value!.GetValue<string>(),
                StringComparer.Ordinal);
            for (int n = 0; operations.Count < count.GetValue<int>(); n++) operations.TryAdd($"o{n:000}", "call");
            registered["operations"] = new JsonObject(operations.OrderBy(p => p.Key, StringComparer.Ordinal)
                .Select(p => KeyValuePair.Create(p.Key, (JsonNode?)JsonValue.Create(p.Value))));
        }
        Assert.Equal(c["accepted"]?.GetValue<bool>() == true, Accepted(document, search));
    }

    public static TheoryData<string> Comparisons()
    {
        var data = new TheoryData<string>();
        foreach (var c in Vectors["comparisons"]!.AsArray()) data.Add(c!["name"]!.GetValue<string>());
        return data;
    }

    private static Registered Stated(JsonNode value) => new(
        value["operations"]!.AsObject().ToDictionary(p => p.Key,
            p => Enum.Parse<OperationKind>(p.Value!.GetValue<string>(), ignoreCase: true)),
        value["kinds"]!.AsObject().ToDictionary(p => p.Key,
            p => Enum.Parse<FaultPhase>(p.Value!.GetValue<string>(), ignoreCase: true)));

    [Theory]
    [MemberData(nameof(Comparisons))]
    public async Task TwoSearchesCompareByTheirFindingsAndNameWhatDiffers(string name)
    {
        var c = Vectors["comparisons"]!.AsArray().Single(x => x!["name"]!.GetValue<string>() == name)!;
        async Task<Exploration> Side(JsonNode given)
        {
            var manifest = given["manifest"]!.AsObject().ToDictionary(p => p.Key, p => p.Value!.GetValue<string>());
            var found = Exploration.Parse(Encoding.UTF8.GetBytes(await Searched(c["search"]!.GetValue<string>(), manifest)));
            if (given["registered"] is { } registered) found = found with { Registered = Stated(registered) };
            if (given["environment"] is { } environment)
            {
                var entries = new Dictionary<string, string>(found.Manifest);
                foreach (var (key, value) in environment.AsObject()) entries[key] = value!.GetValue<string>();
                found = found with { Manifest = entries };
            }
            return found;
        }
        var change = SearchComparison.Compute(await Side(c["before"]!), await Side(c["after"]!));
        Assert.Equal(c["verdict"]!.GetValue<string>(), change.Verdict);
        var document = JsonNode.Parse(change.ToJson())!;
        Assert.True(JsonNode.DeepEquals(c["registered"], document["registered"]), document["registered"]!.ToJsonString());
        Assert.True(JsonNode.DeepEquals(c["manifest"], document["manifest"]), document["manifest"]!.ToJsonString());
        var lines = change.Lines();
        var expected = c["lines"]!.AsArray().Select(l => l!.GetValue<string>()).ToArray();
        Assert.Equal(expected, lines.Skip(lines.Count - expected.Length));
    }

    [Fact]
    public async Task AComparisonOfTwoRunsNamesWhatTheirHostsRegistered()
    {
        var before = Run.Parse(Encoding.UTF8.GetBytes(await Record("hold")));
        var after = before with
        {
            Registered = new Registered(
                new Dictionary<string, OperationKind>(before.Registered!.Operations) { ["audit"] = OperationKind.Call },
                new Dictionary<string, FaultPhase>()),
        };
        var change = JsonNode.Parse(Comparison.Compute(before, after).ToJson())!["registered"];
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""
            {"added": {"operations": {"audit": "call"}, "kinds": {}}, "removed": {"operations": {}, "kinds": {}}}
            """), change), change?.ToJsonString());
        var refused = Assert.Throws<ArgumentException>(() => Comparison.Compute([before, after], [before]));
        Assert.Contains("registrations differ", refused.Message);
    }

    private static Experiment Definition(Runner runner, string name, Action<JsonNode>? change = null)
    {
        var raw = JsonNode.Parse(File.ReadAllText(Path.Combine(Root.FullName,
            Vectors["runs"]![name]!["definition"]!.GetValue<string>())))!;
        change?.Invoke(raw);
        return runner.Parse(raw.ToJsonString());
    }

    // A runner of the built-in simulations whose stock and attempts targets register 257 operations in all.
    private static Runner Many(string target)
    {
        var builtIns = ScenarioRegistry.BuiltIns();
        var plan = Definition(new Runner(builtIns), "inflight");
        var registry = new ScenarioRegistry();
        var resolved = typeof(ScenarioRegistry).GetMethod("Resolve",
            System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Instance)!.Invoke(builtIns, [plan])!;
        var operations = (IReadOnlyDictionary<string, OperationKind>)resolved.GetType().GetProperty("Operations")!.GetValue(resolved)!;
        var create = (Func<string, IScenario>)resolved.GetType().GetProperty("Create")!.GetValue(resolved)!;
        var many = new Dictionary<string, OperationKind>(operations);
        for (int n = 0; many.Count < 257; n++) many.TryAdd($"o{n:000}", OperationKind.Call);
        registry.Register(target, many, create);
        return new Runner(registry);
    }

    [Fact]
    public async Task AV3RunRegistersAtMost256Operations()
    {
        var plan = Definition(new Runner(ScenarioRegistry.BuiltIns()), "inflight");
        var refused = await Assert.ThrowsAsync<FormatException>(() => Many(plan.Target).RunAsync(plan));
        Assert.Contains("at most 256 operations", refused.Message);
        // v1 records list no registrations, so the bound does not apply there.
        var v1 = Definition(new Runner(ScenarioRegistry.BuiltIns()), "inflight", raw =>
        {
            raw["apiVersion"] = "perturb.dev/v1";
            raw.AsObject().Remove("sampling");
            var checks = raw["checks"]!.AsArray();
            foreach (var check in checks.Where(c => c!["kind"]!.GetValue<string>() == "committed").ToArray())
                checks.Remove(check);
        });
        Assert.NotNull(await Many(plan.Target).RunAsync(v1));
    }

    [Fact]
    public async Task OnlyAV3SearchRecordsAManifest()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var v1 = Definition(runner, "inflight", raw =>
        {
            raw["apiVersion"] = "perturb.dev/v1";
            raw.AsObject().Remove("sampling");
            var checks = raw["checks"]!.AsArray();
            foreach (var check in checks.Where(c => c!["kind"]!.GetValue<string>() == "committed").ToArray())
                checks.Remove(check);
        });
        var refused = await Assert.ThrowsAsync<ArgumentException>(() =>
            runner.ExploreAsync(v1, manifest: new Dictionary<string, string> { ["model"] = "m" }));
        Assert.Contains("records a manifest", refused.Message);
        var secret = await Assert.ThrowsAsync<ArgumentException>(() => runner.ExploreAsync(Definition(runner, "inflight"),
            manifest: new Dictionary<string, string> { ["token"] = "x" }));
        Assert.Contains("credential", secret.Message);
    }
}

using System.Reflection;
using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>The search boundary of a perturb.dev/v3alpha1 exploration (#38).</summary>
public sealed class BoundaryTests
{
    private static readonly DirectoryInfo Root = FindRoot();
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "boundary.json")))!;
    private static readonly Dictionary<string, Task<Exploration>> Searches = [];

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "boundary.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir;
    }

    private static Task<Exploration> Search(string name)
    {
        lock (Searches)
        {
            if (!Searches.TryGetValue(name, out var search)) search = Searches[name] = Start(name);
            return search;
        }
    }

    private static Task<Exploration> Start(string name)
    {
        var settings = Vectors["searches"]![name]!;
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var definition = JsonNode.Parse(File.ReadAllText(Path.Combine(Root.FullName,
            (settings["definition"] ?? Vectors["definition"])!.GetValue<string>())))!;
        if (settings["trials"] is { } trials) definition["trials"] = trials.DeepClone();
        if (settings["faults"] is { } faults) definition["faults"] = faults.DeepClone();
        var plan = runner.Parse(definition.ToJsonString());
        return runner.ExploreAsync(plan, settings["variant"]!.GetValue<string>(),
            settings["depth"]!.GetValue<int>(), settings["budget"]!.GetValue<int>(),
            alone: settings["alone"]?.AsArray().Select(a => a!.GetValue<string>()));
    }

    // The size a search's record may reach in this flow; a test lowers it for its own searches (#62).
    internal static AsyncLocal<int?> SearchLimit => (AsyncLocal<int?>)typeof(Runner)
        .GetField("SearchLimit", BindingFlags.NonPublic | BindingFlags.Static)!.GetValue(null)!;

    private static string Temporary() => Path.Combine(Path.GetTempPath(), $"perturb-boundary-{Guid.NewGuid():N}");

    private sealed class Body(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial);
    }

    // A runner whose probe target makes one call of tell, as the agent the trial names.
    private static Runner Tells(Func<Trial, string> agent, IEnumerable<string> operations)
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe", operations.Prepend("tell").ToDictionary(o => o, _ => OperationKind.Call),
            _ => new Body(async trial =>
            {
                await trial.CallAsync("tell", _ => Task.FromResult(0), agent(trial));
                return new Dictionary<string, int> { ["count"] = 0 };
            }));
        return new Runner(registry);
    }

    // A definition of 32 permits checks over 24 roles with 64-character names, and as many failure domains of 16 such
    // operations: the largest definitions a reader takes.
    private static JsonObject Permits(int scope, string hypothesis, int domains = 0)
    {
        var roles = Enumerable.Range(0, 24).Select(i => $"r{i:00}".PadRight(64, 'x')).ToArray();
        string[] kinds = ["grant", "consume", "revoke"];
        var definition = new JsonObject
        {
            ["apiVersion"] = "perturb.dev/v3alpha1",
            ["name"] = "permits",
            ["target"] = "probe",
            ["hypothesis"] = hypothesis,
            ["trials"] = 1,
            ["seed"] = 0,
            ["faults"] = new JsonArray(new JsonObject { ["operation"] = "tell", ["kind"] = "fail" }),
            ["facts"] = new JsonArray([.. roles.Select(r => (JsonNode)new JsonObject { ["role"] = r })]),
            ["checks"] = new JsonArray([.. Enumerable.Range(0, 32).Select(k =>
            {
                var check = new JsonObject { ["kind"] = "permits" };
                for (int j = 0; j < kinds.Length; j++)
                    check[kinds[j]] = new JsonArray([.. Enumerable.Range(0, 8)
                        .Select(i => JsonValue.Create(roles[(k + j * 8 + i) % 24])!)]);
                check["scope"] = new JsonArray([.. new[] { "subject", "value", "revision", "actor", "unit" }
                    .Take(scope).Select(s => JsonValue.Create(s)!)]);
                return (JsonNode)check;
            })]),
        };
        if (domains > 0)
            definition["domains"] = new JsonObject(Enumerable.Range(0, domains).Select(i =>
                KeyValuePair.Create($"d{i}".PadRight(64, 'd'), (JsonNode?)new JsonArray([.. Enumerable.Range(0, 16)
                    .Select(j => JsonValue.Create($"o{i}{j:00}".PadRight(64, 'y'))!)]))));
        return definition;
    }

    private static IEnumerable<string> Operations(JsonObject definition) =>
        definition["domains"] is JsonObject domains
            ? domains.SelectMany(d => d.Value!.AsArray().Select(o => o!.GetValue<string>()))
            : [];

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

    public static TheoryData<string> Cases() => [.. Vectors["cases"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task BoundaryVectors(string name)
    {
        var c = Vectors["cases"]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!;
        var found = await Search(c["search"]!.GetValue<string>());
        var document = Edit(JsonNode.Parse(found.ToJson())!, c["edits"]!.AsArray());
        var bytes = Encoding.UTF8.GetBytes(document.ToJsonString());
        if (c["accepted"] is not JsonObject expected)
        {
            Assert.Throws<FormatException>(() => Exploration.Parse(bytes));
            return;
        }
        var read = Exploration.Parse(bytes);
        Assert.True(JsonNode.DeepEquals(document, JsonNode.Parse(read.ToJson())));
        Assert.Equal(expected["verdict"]!.GetValue<string>(), read.Verdict);
        Assert.Equal(expected["complete"]!.GetValue<bool>(), read.Complete);
        var boundary = document["boundary"]!;
        foreach (var (key, value) in expected)
            if (key is not ("verdict" or "complete"))
                Assert.True(JsonNode.DeepEquals(value, boundary[key]), key);
    }

    [Fact]
    public async Task ABudgetCutSearchReportsWhatItLeftUnrun()
    {
        var cut = await Search("cut");
        var full = await Search("full");
        Assert.NotNull(cut.Boundary);
        Assert.NotNull(full.Boundary);
        // The cut search found the same eligible sets the full search ran, and says that the budget left all but two
        // of them unrun.
        Assert.Equal(9, cut.Boundary.Eligible);
        Assert.Equal(full.Boundary.Attempted, cut.Boundary.Eligible);
        Assert.Equal((2, 7, false), (cut.Boundary.Attempted, cut.Boundary.Budget, cut.Complete));
        Assert.Equal("incomplete", cut.Verdict);
        // Negative control: a budget the search does not reach omits nothing.
        Assert.Equal((0, 0, true), (full.Boundary.Budget, full.Boundary.Stopped, full.Complete));
        var read = Exploration.Parse(Encoding.UTF8.GetBytes(cut.ToJson()));
        Assert.Equal(cut.ToJson(), read.ToJson());
    }

    [Fact]
    public async Task AFaultOnAnOperationTriedAloneIsNeverCombined()
    {
        // #72: the search tries every fault on stock by itself and extends no candidate that holds one; the rest of the
        // search still combines.
        var every = await Search("hold");
        var alone = await Search("hold-alone");
        Assert.NotNull(every.Boundary);
        Assert.NotNull(alone.Boundary);
        var combined = alone.Candidates.Where(c => c.Faults.Count > 1).ToArray();
        Assert.NotEmpty(combined);
        Assert.DoesNotContain(combined, c => c.Faults.Any(f => f.Operation == "stock"));
        var singles = every.Candidates.Where(c => c.Faults.Count == 1).Select(c => c.Faults[0]).ToArray();
        Assert.Equal(singles, alone.Candidates.Where(c => c.Faults.Count == 1).Select(c => c.Faults[0]));
        Assert.Contains(singles, f => f.Operation == "stock");
        Assert.Equal(["stock"], alone.Boundary.Alone);
        Assert.Equal(12, alone.Boundary.Combined);
        // Negative control: the same search without it combines stock faults.
        Assert.Contains(every.Candidates, c => c.Faults.Count > 1 && c.Faults.Any(f => f.Operation == "stock"));
        Assert.Empty(every.Boundary.Alone);
        Assert.Equal(0, every.Boundary.Combined);
    }

    [Fact]
    public async Task OnlyAV3SearchTriesRegisteredOperationsAlone()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plan = runner.Parse(File.ReadAllText(Path.Combine(Root.FullName, "experiments", "attempts", "inflight.json")));
        var old = runner.Parse(File.ReadAllText(Path.Combine(Root.FullName, "experiments", "attempts", "inflight-v1.json")));
        var unknown = await Assert.ThrowsAsync<ArgumentException>(() => runner.ExploreAsync(plan, alone: ["transfer"]));
        Assert.Contains("'transfer' is tried alone but not registered", unknown.Message, StringComparison.Ordinal);
        var v1 = await Assert.ThrowsAsync<ArgumentException>(() => runner.ExploreAsync(old, alone: ["refund"]));
        Assert.Contains("records the operations it tries alone", v1.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ASearchEndsBeforeItsRecordOutgrowsWhatAReaderReads()
    {
        var full = await Search("full");
        string directory = Temporary();
        try
        {
            Reports.WriteExploration(full, Path.Combine(directory, "full"));
            int whole = (int)new FileInfo(Path.Combine(directory, "full", "explore.json")).Length;
            // The search bounds its record from above: its fourteen counts may still take nine digits each, false and
            // incomplete are a byte longer than true and violation, and the first entry of each list it filled has no
            // comma. Every runtime stops at the same candidate.
            SearchLimit.Value = whole + 14 * 9 + 2 + 3;
            Assert.Equal(full.ToJson(), (await Start("full")).ToJson());
            SearchLimit.Value = whole + 14 * 9 + 2 + 2;
            var last = await Start("full");
            Assert.Equal((8, 1), (last.Candidates.Count, last.Boundary!.Size));
            SearchLimit.Value = whole / 2;
            var cut = await Start("full");
            // The search ran a candidate it could not record: that set and the ones after it are omitted by size,
            // not by the budget or a stop (#62).
            int count = cut.Candidates.Count;
            Assert.InRange(count, 1, full.Candidates.Count - 1);
            Assert.True(JsonNode.DeepEquals(JsonNode.Parse(cut.ToJson())!["candidates"],
                new JsonArray([.. JsonNode.Parse(full.ToJson())!["candidates"]!.AsArray().Take(count)
                    .Select(c => c!.DeepClone())])));
            Assert.Equal((false, "incomplete"), (cut.Complete, cut.Verdict));
            Assert.Equal((0, 0), (cut.Boundary!.Budget, cut.Boundary.Stopped));
            Assert.Equal(full.Boundary!.Attempted - count, cut.Boundary.Size);
            Assert.Equal(full.Boundary.Eligible, cut.Boundary.Eligible);
            Reports.WriteExploration(cut, Path.Combine(directory, "cut"));
            string path = Path.Combine(directory, "cut", "explore.json");
            Assert.True(new FileInfo(path).Length <= whole / 2);
            Assert.Equal(cut.ToJson(), Exploration.Parse(File.ReadAllBytes(path)).ToJson());
        }
        finally
        {
            SearchLimit.Value = null;
            Directory.Delete(directory, recursive: true);
        }
    }

    // A v1 record may take 96 MiB and a v3alpha1 record 128 MiB, whose densest form has more values per event (#74).
    // Each is read at its limit and refused one byte over; the v3alpha1 record is read past 96 MiB. Spaces after a
    // record leave its JSON value unchanged.
    [Theory]
    [InlineData("perturb.dev/v1", 96, "Only a perturb.dev/v3alpha1 run may exceed 96 MiB.")]
    [InlineData("perturb.dev/v3alpha1", 128, "Run exceeds 128 MiB.")]
    public async Task AReaderTakesARecordUpToItsVersionsLimit(string version, int mebibytes, string refused)
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Idle());
        var runner = new Runner(registry);
        var run = await runner.RunAsync(runner.Parse($$"""
            {"apiVersion":"{{version}}","name":"probe","target":"probe","trials":1,"seed":0,
             "hypothesis":"No extra writes.","faults":[{"operation":"post","kind":"response_loss"}],
             "checks":[{"kind":"max","metric":"count","limit":1}]}
            """));
        byte[] record = Encoding.UTF8.GetBytes(run.ToJson());
        int limit = mebibytes * 1024 * 1024;
        var padded = new byte[limit + 1];
        record.CopyTo(padded, 0);
        padded.AsSpan(record.Length).Fill((byte)' ');
        Assert.Equal(run, Run.Parse(padded.AsSpan(0, limit)));
        Assert.Equal(refused, Assert.Throws<FormatException>(() => Run.Parse(padded)).Message);
    }

    private sealed class Idle : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["count"] = 0 });
    }

    [Fact]
    public async Task AReaderTakesAnExplorationUpTo128MiB()
    {
        // An explore.json is v3alpha1, so it may take what a v3alpha1 record may (#74); spaces after it leave its JSON
        // value unchanged.
        var full = await Search("full");
        byte[] document = Encoding.UTF8.GetBytes(full.ToJson());
        const int limit = 128 * 1024 * 1024;
        var padded = new byte[limit + 1];
        document.CopyTo(padded, 0);
        padded.AsSpan(document.Length).Fill((byte)' ');
        Assert.Equal(full.ToJson(), Exploration.Parse(padded.AsSpan(0, limit)).ToJson());
        Assert.Equal("Exploration exceeds 128 MiB.", Assert.Throws<FormatException>(() => Exploration.Parse(padded)).Message);
    }

    [Fact]
    public async Task EveryTrialsVariedCallsAreReadBack()
    {
        // Each trial's control makes one call as another agent, so the one frontier lists three varied calls: more
        // than budget + 1 times the calls an arm may make, the bound before #62.
        var runner = Tells(trial => $"a{trial.Number}", []);
        var plan = runner.Parse("""
            {"apiVersion":"perturb.dev/v3alpha1","name":"varied","target":"probe","trials":3,"seed":0,"max_calls":1,
             "hypothesis":"Each trial calls as another agent.",
             "faults":[{"operation":"tell","kind":"fail"}],"checks":[{"kind":"max","metric":"count","limit":0}]}
            """);
        var found = await runner.ExploreAsync(plan, budget: 1);
        Assert.Equal([("a1", 1), ("a2", 1), ("a3", 1)], found.Varied.Select(v => (v.Agent, v.Trials)));
        string directory = Temporary();
        try
        {
            Reports.WriteExploration(found, directory);
            var read = Exploration.Parse(File.ReadAllBytes(Path.Combine(directory, "explore.json")));
            Assert.Equal(found.Varied, read.Varied);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    // A search of trials that look looks(n) times and then tell, with failures tolerated, for a definition whose fail
    // on tell lasts.
    private static Task<Exploration> Lasting(Func<int, int> looks, string version = "perturb.dev/v3alpha1")
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe",
            new Dictionary<string, OperationKind> { ["look"] = OperationKind.Call, ["tell"] = OperationKind.Call },
            _ => new Body(async trial =>
            {
                for (int i = 0; i < looks(trial.Number); i++) await Quiet(trial, "look");
                await Quiet(trial, "tell");
                return new Dictionary<string, int> { ["count"] = 0 };
            }));
        var runner = new Runner(registry);
        var plan = runner.Parse($$"""
            {"apiVersion":"{{version}}","name":"lasting","target":"probe","trials":2,"seed":0,
             "hypothesis":"A failing tell is tolerated.",
             "faults":[{"operation":"tell","kind":"fail","limit":2}],"checks":[{"kind":"max","metric":"count","limit":0}]}
            """);
        return runner.ExploreAsync(plan, depth: 1);

        static async Task Quiet(Trial trial, string name)
        {
            try
            {
                await trial.CallAsync(name, _ => Task.FromResult(0));
            }
            catch (InjectedFault)
            {
            }
        }
    }

    [Fact]
    public async Task AFailureThatLastsStartsOnlyWhereEveryArmMadeTheCall()
    {
        // #76: tell is the second call of trial 1 and the third of trial 2, so the search lists it without an ordinal
        // and places the failure that lasts only from a call every arm made at the same one.
        var varied = await Lasting(n => n);
        Assert.Equal([("look", 1, 1), ("tell", 1, 0)],
            varied.Boundary!.Calls.Select(c => (c.Operation, c.Invocation, c.Ordinal)));
        var placed = varied.Candidates.SelectMany(c => c.Faults).ToList();
        Assert.Contains(new Fault("tell", "fail", "agent", Invocation: 1), placed);
        Assert.DoesNotContain(placed, f => f.Invocation is null);
        Assert.Equal(varied.ToJson(), Exploration.Parse(Encoding.UTF8.GetBytes(varied.ToJson())).ToJson());
        // Negative control: when every arm tells second, the failure lasts from call 2.
        var steady = await Lasting(_ => 1);
        Assert.Equal([1, 2], steady.Boundary!.Calls.Select(c => c.Ordinal));
        Assert.Equal([new Fault("tell", "fail", "agent", Start: 2, Limit: 2)],
            steady.Candidates.SelectMany(c => c.Faults).Where(f => f.Invocation is null));
        // A v1 search places only faults at one call, as before.
        var legacy = await Lasting(_ => 1, "perturb.dev/v1");
        Assert.NotEmpty(legacy.Candidates);
        Assert.All(legacy.Candidates.SelectMany(c => c.Faults), f => Assert.NotNull(f.Invocation));
    }

    [Fact]
    public async Task AFindingPast64KiBIndentedIsWrittenCompact()
    {
        var definition = Permits(5, "No role uses a permit it was not granted.");
        var runner = Tells(_ => "agent", Operations(definition));
        var found = await runner.ExploreAsync(runner.Parse(definition.ToJsonString()));
        var finding = found.Findings[0];
        string directory = Temporary();
        try
        {
            // run reads a definition of at most 64 KiB: the finding is written so that run reads it back as the
            // design that found the violation (#62).
            Reports.WriteExploration(found, directory);
            byte[] written = File.ReadAllBytes(Path.Combine(directory, "finding-1.json"));
            Assert.DoesNotContain((byte)'\n', written);
            Assert.Equal(finding.Definition().GetRawText(), Experiment.Parse(written).Definition().GetRawText());
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }

    [Fact]
    public async Task AFindingPast64KiBEvenCompactIsRefused()
    {
        // The definition fits in 65,491 bytes; its finding adds an agent, an invocation and a name suffix, and takes
        // 65,591 even compact. Every runtime derives it, and refuses it before any file is written (#62).
        var definition = Permits(2, new string('h', 256), domains: 8);
        var runner = Tells(_ => new string('a', 64), Operations(definition));
        var plan = runner.Parse(definition.ToJsonString());
        Assert.Equal(65491, Encoding.UTF8.GetByteCount(plan.Definition().GetRawText()));
        var found = await runner.ExploreAsync(plan);
        Assert.Equal(["violation", "violation"], found.Candidates.Select(c => c.Verdict));
        string directory = Temporary();
        var error = Assert.Throws<ArgumentException>(() => Reports.WriteExploration(found, directory));
        Assert.StartsWith("Finding 1 takes 65591 bytes even compact, and run reads a definition of at most 65,536; "
            + "nothing was written (", error.Message);
        Assert.False(Directory.Exists(directory));
    }
    [Fact]
    public async Task AV1SearchRecordsNoBoundary()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plan = runner.Parse(File.ReadAllText(Path.Combine(Root.FullName, "experiments", "attempts", "inflight-v1.json")));
        var found = await runner.ExploreAsync(plan, depth: 1);
        Assert.Null(found.Boundary);
        Assert.All(found.Candidates, c => Assert.Equal(0, c.Exposed));
        var document = JsonNode.Parse(found.ToJson())!;
        Assert.Null(document["boundary"]);
        Assert.All(document["candidates"]!.AsArray(), c => Assert.False(c!.AsObject().ContainsKey("exposed")));
        // The refunds are made inside a gather, which only a v3alpha1 record states.
        var events = document["candidates"]!.AsArray().SelectMany(c => c!["evidence"]!.AsArray())
            .SelectMany(row => row!["events"]!.AsArray()).ToArray();
        Assert.NotEmpty(events);
        Assert.All(events, e => Assert.False(e!.AsObject().ContainsKey("gather")));
        var v3 = await runner.ExploreAsync(runner.Parse(File.ReadAllText(Path.Combine(Root.FullName, "experiments",
            "attempts", "inflight.json"))), depth: 1);
        Assert.Equal(["refund"], v3.Boundary!.Baseline.SelectMany(row => row.Events).Where(e => e.Gather == true)
            .Select(e => e.Name).Distinct());
    }
}

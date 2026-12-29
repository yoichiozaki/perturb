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
            if (!Searches.TryGetValue(name, out var search))
            {
                var settings = Vectors["searches"]![name]!;
                var runner = new Runner(ScenarioRegistry.BuiltIns());
                var definition = JsonNode.Parse(File.ReadAllText(Path.Combine(Root.FullName,
                    (settings["definition"] ?? Vectors["definition"])!.GetValue<string>())))!;
                if (settings["trials"] is { } trials) definition["trials"] = trials.DeepClone();
                if (settings["faults"] is { } faults) definition["faults"] = faults.DeepClone();
                var plan = runner.Parse(definition.ToJsonString());
                search = Searches[name] = runner.ExploreAsync(plan, settings["variant"]!.GetValue<string>(),
                    settings["depth"]!.GetValue<int>(), settings["budget"]!.GetValue<int>());
            }
            return search;
        }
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

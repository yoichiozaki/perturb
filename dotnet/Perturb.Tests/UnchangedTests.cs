using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>A replacement that changed nothing (ADR 0073, #84).</summary>
public sealed class UnchangedTests
{
    private static readonly DirectoryInfo Root = FindRoot();
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root.FullName, "conformance", "unchanged.json")))!;
    private static readonly Dictionary<string, Task<JsonNode>> Runs = [];

    private static DirectoryInfo FindRoot()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "unchanged.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return dir;
    }

    private static JsonObject Case(string section, string name) =>
        Vectors[section]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    public static TheoryData<string> RunNames() =>
        [.. Vectors["runs"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    public static TheoryData<string> Forgeries() =>
        [.. Vectors["forgeries"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    private static string Definition(JsonNode? changes)
    {
        var definition = Vectors["definition"]!.DeepClone().AsObject();
        foreach (var (key, value) in changes?.AsObject() ?? [])
        {
            if (value is null) definition.Remove(key);
            else definition[key] = value.DeepClone();
        }
        return definition.ToJsonString();
    }

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static string Replacement(string label) => label == "same" ? throw new UnchangedException() : label;

    // Each member interprets its script, as conformance/unchanged.json describes.
    private static Runner Scripted(JsonArray members)
    {
        var scripts = members.Select(m => m!.AsArray().Select(s => (Step: s![0]!.GetValue<string>(),
            Argument: s[1]!.GetValue<string>())).ToArray()).ToArray();
        var registry = new ScenarioRegistry();
        registry.Register("unchanged", Vectors["operations"]!.AsObject().ToDictionary(
            o => o.Key, o => Enum.Parse<OperationKind>(o.Value!.GetValue<string>(), ignoreCase: true)),
            _ => new Lambda(async (t, _) =>
            {
                int calls = 0, stale = 0;

                Func<CancellationToken, Task> Member(int index) => async ct =>
                {
                    string agent = $"m{index + 1}";
                    foreach (var (step, argument) in scripts[index])
                    {
                        Interlocked.Increment(ref calls);
                        try
                        {
                            if (step == "read")
                            {
                                string value = await t.ReadAsync(argument, _ => Task.FromResult("ok"), Replacement, agent);
                                if (value != "ok") Interlocked.Increment(ref stale);
                            }
                            else await t.CallAsync(argument, _ => Task.FromResult("ok"), agent);
                        }
                        catch (InjectedFault)
                        {
                        }
                    }
                };

                await t.GatherAsync([.. Enumerable.Range(0, scripts.Length).Select(Member)]);
                return new Dictionary<string, int> { ["calls"] = calls, ["stale"] = stale };
            }));
        return new Runner(registry);
    }

    private static Task<JsonNode> RunAsync(string name)
    {
        lock (Runs)
        {
            if (!Runs.TryGetValue(name, out var run))
            {
                var c = Case("runs", name);
                var runner = Scripted(c["members"]!.AsArray());
                var plan = runner.Parse(Definition(c["changes"]));
                run = Runs[name] = Task.Run(async () => JsonNode.Parse((await runner.RunAsync(plan, "custom")).ToJson())!);
            }
            return run;
        }
    }

    [Theory]
    [MemberData(nameof(RunNames))]
    public async Task AnUnchangedReplacementIsIneffective(string name)
    {
        var c = Case("runs", name);
        var document = await RunAsync(name);
        Assert.Equal(c["verdict"]!.GetValue<string>(), document["verdict"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(c["results"], document["results"]), document["results"]!.ToJsonString());
        Assert.Equal(c["verdict"]!.GetValue<string>(), Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())).Verdict);
    }

    [Theory]
    [MemberData(nameof(Forgeries))]
    public async Task ForgeriesOfAnUnchangedReplacement(string name)
    {
        var c = Case("forgeries", name);
        var document = (await RunAsync(c["run"]!.GetValue<string>())).DeepClone();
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
}

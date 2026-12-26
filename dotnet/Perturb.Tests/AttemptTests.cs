using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>perturb.dev/v3alpha1: every injection and commit names the attempt it belongs to.</summary>
public sealed class AttemptTests
{
    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static JsonArray Cases()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "attempts.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "attempts.json")))!["cases"]!.AsArray();
    }

    // Two writers in one gather; each posting records the attempt that made it.
    private static async Task<JsonNode> ExecuteAsync(JsonNode definition, IReadOnlySet<int> commits, string? effect)
    {
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda(async (t, ct) =>
            {
                List<int> postings = [];
                async Task Attempt(int n)
                {
                    try
                    {
                        await t.WriteAsync("post", _ =>
                        {
                            if (!commits.Contains(n)) return Task.FromResult(new Receipt<bool>(false, false));
                            lock (postings) postings.Add(t.Attempt!.Value);
                            return Task.FromResult(new Receipt<bool>(true, true));
                        }, "worker");
                    }
                    catch (InjectedFault) { }
                }
                await t.GatherAsync(_ => Attempt(1), _ => Attempt(2));
                return new Dictionary<string, int> { ["postings"] = postings.Count, ["first"] = postings.FirstOrDefault() };
            }));
        Dictionary<string, FaultHandler>? handlers = effect is null ? null : new()
        {
            ["throttle"] = (_, _) => ValueTask.FromResult(effect == "fail" ? FaultEffect.Fail : FaultEffect.Continue)
        };
        var runner = new Runner(registry, handlers);
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()), "custom");
        return JsonNode.Parse(run.ToJson())!;
    }

    private static bool Accepted(JsonNode record)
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

    [Fact]
    public async Task TheRuntimeWritesTheSharedRecordsAndTheReaderAcceptsThem()
    {
        var valid = Cases().Where(c => c!["valid"]!.GetValue<bool>()).ToArray();
        Assert.Equal(5, valid.Length);
        foreach (var c in valid)
        {
            string name = c!["name"]!.GetValue<string>();
            var commits = c["commits"]!.AsArray().Select(n => n!.GetValue<int>()).ToHashSet();
            string? effect = c["handler"]?.GetValue<string>();
            var document = await ExecuteAsync(c["definition"]!, commits, effect);
            Assert.Equal(Experiment.V3, document["apiVersion"]!.GetValue<string>());
            Assert.True(JsonNode.DeepEquals(c["record"]!["design"], document["design"]), name);
            Assert.True(JsonNode.DeepEquals(c["record"]!["results"], document["results"]), name);
            Assert.Equal(Experiment.V3, Run.Parse(Encoding.UTF8.GetBytes(c["record"]!.ToJsonString())).ApiVersion);

            // Negative control: the same definition under v1 loses a reply past the rule's limit or writes a record its
            // own reader refuses.
            var definition = c["definition"]!.DeepClone();
            definition["apiVersion"] = Experiment.Version;
            var old = await ExecuteAsync(definition, commits, effect);
            int losses = old["results"]!.AsArray()[^1]!["events"]!.AsArray()
                .Count(e => e!["name"]!.GetValue<string>() == "response_loss");
            Assert.Equal((c["v1"]!["losses"]!.GetValue<int>(), c["v1"]!["accepted"]!.GetValue<bool>()),
                (losses, Accepted(old)));
        }
    }

    [Fact]
    public void TheReaderRefusesForgedAttempts()
    {
        var forged = Cases().Where(c => !c!["valid"]!.GetValue<bool>()).ToArray();
        Assert.Equal(12, forged.Length);
        foreach (var c in forged)
            Assert.False(Accepted(c!["record"]!), c["name"]!.GetValue<string>());
    }

    [Fact]
    public void ADefinitionKeepsItsContract()
    {
        string definition = Cases()[0]!["definition"]!.ToJsonString();
        var plan = Experiment.Parse(definition);
        Assert.Equal(Experiment.V3, plan.ApiVersion);
        Assert.Equal(Experiment.V3, plan.Definition().GetProperty("apiVersion").GetString());
        Assert.Throws<ArgumentException>(() => plan.Definition(version: Experiment.Version));
        var current = Experiment.Parse(definition.Replace(Experiment.V3, Experiment.Version));
        Assert.Equal(Experiment.Version, current.ApiVersion);
        Assert.Throws<ArgumentException>(() => current.Definition(version: Experiment.V3));
    }

    [Fact]
    public async Task ExplorationRefusesV3Alpha1ForNow()
    {
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda((_, _) => Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int>())));
        var runner = new Runner(registry);
        var plan = Experiment.Parse(Cases()[0]!["definition"]!.ToJsonString());
        var error = await Assert.ThrowsAsync<ArgumentException>(() => runner.ExploreAsync(plan, "custom"));
        Assert.Contains("v3alpha1", error.Message);
    }

    [Fact]
    public async Task AttemptNamesTheRunningCallOnly()
    {
        List<int?> seen = [];
        var registry = new ScenarioRegistry();
        registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
            _ => new Lambda(async (t, _) =>
            {
                seen.Add(t.Attempt);
                t.Mark("ready");
                await t.WriteAsync("post", _ =>
                {
                    seen.Add(t.Attempt);
                    return Task.FromResult(new Receipt<bool>(true, true));
                }, "worker");
                seen.Add(t.Attempt);
                return new Dictionary<string, int> { ["postings"] = 1, ["first"] = 0 };
            }));
        var plan = Experiment.Parse(Cases().Where(c => c!["valid"]!.GetValue<bool>()).Last()!["definition"]!.ToJsonString());
        var run = await new Runner(registry).RunAsync(plan, "custom");
        Assert.Equal("call", run.Results[0].Events[1].Kind);
        Assert.Equal([null, 2, null], seen.Take(3));
    }
}

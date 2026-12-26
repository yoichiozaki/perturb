using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>perturb.dev/v3alpha1: two effects never act in one later phase of one call.</summary>
public sealed class PhaseTests
{
    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static readonly JsonNode Vectors = Load();

    private static JsonNode Load()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "phases.json"))) dir = dir.Parent;
        Assert.NotNull(dir);
        return JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "phases.json")))!;
    }

    private static readonly FaultHandler Continue = (_, _) => ValueTask.FromResult(FaultEffect.Continue);

    private static Dictionary<string, FaultHandler> Handlers() => Vectors["phases"]!.AsObject().ToDictionary(
        p => p.Key,
        p => FaultPhases.Phased(Enum.Parse<FaultPhase>(p.Value!.GetValue<string>(), ignoreCase: true), Continue));

    private static (Runner Runner, List<bool> Started) Create()
    {
        List<bool> started = [];
        var registry = new ScenarioRegistry();
        registry.Register("phases", Vectors["operations"]!.AsObject().ToDictionary(
                p => p.Key, p => Enum.Parse<OperationKind>(p.Value!.GetValue<string>(), ignoreCase: true)),
            _ => new Lambda((_, _) =>
            {
                started.Add(true);
                return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["done"] = 1 });
            }));
        return (new Runner(registry, Handlers()), started);
    }

    private static Experiment Plan(JsonNode faults, string version = Experiment.V3) => Experiment.Parse(new JsonObject
    {
        ["apiVersion"] = version,
        ["name"] = "phases",
        ["target"] = "phases",
        ["hypothesis"] = "Every rule's effect reaches the agent.",
        ["trials"] = 1,
        ["seed"] = 0,
        ["max_calls"] = Vectors["max_calls"]!.GetValue<int>(),
        ["faults"] = faults.DeepClone(),
        ["checks"] = new JsonArray(new JsonObject { ["kind"] = "max", ["metric"] = "done", ["limit"] = 1 }),
    }.ToJsonString(), Handlers().Keys.ToHashSet(StringComparer.Ordinal));

    private static string Message(JsonNode c)
    {
        var rules = c["refused"]!["rules"]!.AsArray().Select(r => r!.GetValue<int>()).ToArray();
        var faults = c["faults"]!.AsArray();
        string Kind(int n) => faults[n - 1]!["kind"]!.GetValue<string>();
        return $"Faults {rules[0]} ({Kind(rules[0])}) and {rules[1]} ({Kind(rules[1])}) can act in the " +
            $"{c["refused"]!["phase"]!.GetValue<string>()} phase of one call of " +
            $"'{faults[rules[0] - 1]!["operation"]!.GetValue<string>()}', where only one effect can";
    }

    [Fact]
    public async Task TheRuntimeRefusesTwoEffectsInOnePhaseOfOneCall()
    {
        var cases = Vectors["cases"]!.AsArray();
        Assert.Equal(27, cases.Count);
        foreach (var c in cases)
        {
            string name = c!["name"]!.GetValue<string>();
            var (runner, started) = Create();
            var plan = Plan(c["faults"]!);
            if (c["refused"] is null)
            {
                await runner.RunAsync(plan, "custom");
                Assert.True(started.Count > 0, name);
            }
            else
            {
                var refused = await Assert.ThrowsAsync<FormatException>(() => runner.RunAsync(plan, "custom"));
                Assert.StartsWith(Message(c), refused.Message);
                Assert.Throws<FormatException>(() => runner.Validate(plan));
                Assert.Empty(started);
            }
            // Negative control: v1 keeps the last effect and accepts every case.
            started.Clear();
            await runner.RunAsync(Plan(c["faults"]!, Experiment.Version), "custom");
            Assert.True(started.Count > 0, name);
        }
    }

    [Fact]
    public async Task ExplorationRefusesBeforeItsFirstRun()
    {
        var (runner, started) = Create();
        var c = Vectors["cases"]!.AsArray().First(c => c!["name"]!.GetValue<string>() == "cut-then-truncate");
        var refused = await Assert.ThrowsAsync<FormatException>(() => runner.ExploreAsync(Plan(c!["faults"]!), "custom"));
        Assert.StartsWith("Faults 1 (cut) and 2 (truncate)", refused.Message);
        Assert.Empty(started);
    }

    [Fact]
    public void APhaseTravelsWithItsHandler()
    {
        var merged = new Dictionary<string, FaultHandler>(Handlers()) { ["plain"] = Continue };
        Assert.Equal(FaultPhase.Response, FaultPhases.Of(merged["cut"]));
        Assert.Equal(FaultPhase.Dispatch, FaultPhases.Of(merged["session_lost"]));
        Assert.Equal(FaultPhase.Admit, FaultPhases.Of(merged["gate"]));
        Assert.Equal(FaultPhase.Admit, FaultPhases.Of(merged["plain"]));
        // Without the declaration both rules are admit effects, so nothing is refused.
        var registry = new ScenarioRegistry();
        registry.Register("phases", new Dictionary<string, OperationKind> { ["model"] = OperationKind.Call },
            _ => throw new InvalidOperationException("Not run."));
        var plain = new Runner(registry, new Dictionary<string, FaultHandler> { ["cut"] = Continue, ["truncate"] = Continue });
        plain.Validate(Plan(new JsonArray(new JsonObject { ["operation"] = "model", ["kind"] = "cut" },
            new JsonObject { ["operation"] = "model", ["kind"] = "truncate" })));
        Assert.Throws<ArgumentException>(() => FaultPhases.Phased(FaultPhase.Acknowledge, Continue));
        Assert.Throws<ArgumentException>(() => FaultPhases.Phased((FaultPhase)7, Continue));
        Assert.Throws<ArgumentNullException>(() => FaultPhases.Phased(FaultPhase.Response, null!));
    }
}

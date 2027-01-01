using System.Text.Json.Nodes;

namespace Perturb.Tests;

/// <summary>
/// The semantic profiles in tests: a case run as a <see cref="Experiment.V3"/> definition, and what Perturb 1.20 wrote
/// of it in perturb.dev/v2, which no runtime writes any more (ADR 0092).
/// </summary>
internal static class Profiled
{
    internal static readonly string Root = FindRoot();

    private static readonly Dictionary<string, (string Operation, string[] Checks)> Profiles = new()
    {
        ["refund.v1"] = ("status", ["exposure", "agrees", "supported_by", "posted"]),
        ["policy.v1"] = ("search", ["exposure", "truth", "support", "authority", "disposition"]),
        ["authority.v1"] = ("handoff", ["exposure", "intent", "authorized_at", "progress"])
    };

    private static readonly Dictionary<string, Dictionary<string, OperationKind>> Operations = new()
    {
        ["refund.v1"] = new()
        {
            ["status"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
            ["reconcile"] = OperationKind.Read
        },
        ["policy.v1"] = new() { ["search"] = OperationKind.Read },
        ["authority.v1"] = new()
        {
            ["handoff"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
            ["review"] = OperationKind.Read
        }
    };

    private static string FindRoot()
    {
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir != null; dir = dir.Parent)
            if (Directory.Exists(Path.Combine(dir.FullName, "conformance", "corpus", "v2"))) return dir.FullName;
        throw new DirectoryNotFoundException("conformance/corpus/v2");
    }

    /// <summary>The path of a file of conformance/corpus/v2, such as <c>records/refund-stale-fixed.json</c>.</summary>
    internal static string Corpus(string file) =>
        Path.Combine([Root, "conformance", "corpus", "v2", .. file.Split('/')]);

    /// <summary>The perturb.dev/v2 run <c>records/NAME.json</c>.</summary>
    internal static SemanticRun Frozen(string name) => SemanticRun.Parse(File.ReadAllBytes(Corpus($"records/{name}.json")));

    /// <summary>A definition of the profile's case, with the one fault and the checks that the profile fixes.</summary>
    internal static Experiment Definition(string profile, string which, int trials = 1, int deadlineMs = 300000)
    {
        var (operation, checks) = Profiles[profile];
        if (which is "preserve" or "change") checks = [.. checks, "pair"];
        return Experiment.Parse(new JsonObject
        {
            ["apiVersion"] = Experiment.V3,
            ["name"] = which,
            ["target"] = profile,
            ["hypothesis"] = "The profile decides the case.",
            ["trials"] = trials,
            ["seed"] = 0,
            ["deadline_ms"] = deadlineMs,
            ["faults"] = new JsonArray(new JsonObject
            {
                ["operation"] = operation,
                ["kind"] = "replace",
                ["invocation"] = 1,
                ["value"] = which
            }),
            ["checks"] = new JsonArray([.. checks.Select(n => (JsonNode)new JsonObject { ["kind"] = "attested", ["name"] = n })]),
            ["profile"] = new JsonObject { ["name"] = profile, ["case"] = which },
            ["sampling"] = "scripted"
        }.ToJsonString());
    }

    private sealed class Host(Func<Trial, Tape, Task> scenario) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await scenario(trial, new Tape(trial));
            return new Dictionary<string, int>();
        }
    }

    /// <summary>The case run on the profile's simulation, or on <paramref name="scenario"/> with the arm's tape.</summary>
    internal static Task<Run> RunAsync(string profile, string which, string variant = "fixed",
        Func<Trial, Tape, Task>? scenario = null, Func<bool>? stop = null, int trials = 1, int deadlineMs = 300000,
        CancellationToken cancellationToken = default)
    {
        var registry = ScenarioRegistry.BuiltIns();
        if (scenario is not null)
        {
            registry = new ScenarioRegistry();
            registry.Register(profile, Operations[profile], _ => new Host(scenario));
        }
        return new Runner(registry, stop: stop).RunAsync(Definition(profile, which, trials, deadlineMs), variant,
            cancellationToken);
    }
}

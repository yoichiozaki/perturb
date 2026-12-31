using System.Collections.Frozen;

namespace Perturb;

public enum OperationKind { Read, Write, Call }

/// <summary>
/// What a write did: its value for the agent, whether it changed state and the exception its action ended in.
/// <see cref="Unknown"/> says the host cannot tell; only <see cref="Experiment.V3"/> definitions record that, as an
/// <c>unknown</c> event.
/// </summary>
public readonly record struct Receipt<T>(T Value, bool Committed)
{
    /// <summary>The host cannot tell whether the write changed state. <see cref="Committed"/> is then false.</summary>
    public bool IsUnknown { get; init; }

    /// <summary>The exception the write's action ended in, which the call raises to the agent.</summary>
    public Exception? Error { get; init; }

    /// <summary>A receipt for a write whose effect the host cannot determine, such as a request that timed out at a
    /// remote service after it may have posted.</summary>
    public static Receipt<T> Unknown(T value) => new(value, false) { IsUnknown = true };

    /// <summary>
    /// A receipt for a write whose action threw <paramref name="error"/>, saying whether it changed state first
    /// (null when the host cannot tell). In <see cref="Experiment.V3"/> the call records the commit or the unknown
    /// effect and then throws <paramref name="error"/> to the agent, unless a <c>response_loss</c> selected for the call
    /// applies after the commit and throws in its place. In <see cref="Experiment.Version"/> the call only throws it.
    /// </summary>
    public static Receipt<T> Failed(Exception error, bool? committed)
    {
        ArgumentNullException.ThrowIfNull(error);
        return new(default!, committed == true) { IsUnknown = committed is null, Error = error };
    }
}

/// <summary>One isolated arm. Await all child operations before returning independent measurements.</summary>
public interface IScenario : IAsyncDisposable
{
    Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken);
    ValueTask IAsyncDisposable.DisposeAsync() => ValueTask.CompletedTask;
}

public sealed partial class ScenarioRegistry
{
    internal sealed record Target(FrozenDictionary<string, OperationKind> Operations, Func<string, IScenario> Create,
        bool BuiltIn = false, Func<string, RecordedScript?, IScenario>? Recorded = null);
    private readonly Dictionary<string, Target> targets = [];

    public static ScenarioRegistry BuiltIns()
    {
        var registry = new ScenarioRegistry();
        registry.Register("refund", new Dictionary<string, OperationKind>
        {
            ["lookup"] = OperationKind.Read,
            ["issue_refund"] = OperationKind.Write,
            ["status"] = OperationKind.Read
        }, variant => new RefundScenario(variant));
        RegisterAdditional(registry);
        // A profile's built-in simulation runs a definition that names the profile (ADR 0028). A proposal has none.
        foreach (string profile in Semantic.Profiles.Where(p => Semantic.Resolve(p).Simulate != null))
            registry.Register(profile, Semantic.Resolve(profile).Operations, variant => new Semantic.Profiled(profile, variant));
        foreach (string name in registry.targets.Keys.ToArray())
            registry.targets[name] = registry.targets[name] with { BuiltIn = true };
        return registry;
    }

    static partial void RegisterAdditional(ScenarioRegistry registry);

    /// <summary>
    /// Register a host that can replay model decisions offline. Each fresh arm receives its variant and the
    /// definition's script, or null for an ordinary run. A host registered with <see cref="Register"/> instead
    /// refuses scripts before constructing a scenario.
    /// </summary>
    public void RegisterRecorded(string target, IReadOnlyDictionary<string, OperationKind> operations,
        Func<string, RecordedScript?, IScenario> factory)
    {
        ArgumentNullException.ThrowIfNull(factory);
        Register(target, operations, variant => factory(variant, null));
        targets[target] = targets[target] with { Recorded = factory };
    }

    public void Register(string target, IReadOnlyDictionary<string, OperationKind> operations, Func<string, IScenario> factory)
    {
        ArgumentNullException.ThrowIfNull(factory);
        Experiment.ValidateLabel(target);
        foreach (var (name, kind) in operations)
        {
            Experiment.ValidateLabel(name);
            if (!Enum.IsDefined(kind)) throw new ArgumentOutOfRangeException(nameof(operations));
        }
        targets.Add(target, new(operations.ToFrozenDictionary(StringComparer.Ordinal), factory));
    }

    internal Target Resolve(Experiment experiment)
    {
        if (!targets.TryGetValue(experiment.Target, out var target))
            throw new FormatException($"Target '{experiment.Target}' is not registered; register it with the ScenarioRegistry " +
                $"or use one of: {string.Join(", ", targets.Keys.Order(StringComparer.Ordinal))}.");
        if (experiment.Profile is { } profile)
        {
            var fixedOperations = Semantic.Resolve(profile.Name).Operations;
            if (fixedOperations.Count != target.Operations.Count
                || fixedOperations.Any(o => !target.Operations.TryGetValue(o.Key, out var kind) || kind != o.Value))
                throw new FormatException($"Profile {profile.Name} reads its facts from the operations " +
                    $"{string.Join(", ", fixedOperations.Select(o => $"{o.Key} ({o.Value.ToString().ToLowerInvariant()})"))}; " +
                    "register exactly those.");
        }
        foreach (var domain in experiment.Domains)
            foreach (var member in domain.Operations)
                if (!target.Operations.ContainsKey(member))
                    throw new FormatException($"Domain '{domain.Name}' names '{member}'; register that operation before running.");
        if (experiment.Script is { } script)
            foreach (string operation in script.Control.Concat(script.Treatment).SelectMany(t => t.Tools).Prepend(script.Operation))
                if (!target.Operations.ContainsKey(operation))
                    throw new FormatException($"The script names '{operation}'; register that operation before running.");
        int n = 0;
        foreach (var fault in experiment.Faults)
        {
            ++n;
            if (fault.Kind == "outage") continue;
            if (!target.Operations.TryGetValue(fault.Operation, out var operation))
                throw new FormatException($"Fault {n} targets '{fault.Operation}'; register that operation before running.");
            if (fault.Kind == "response_loss" && operation != OperationKind.Write)
                throw new FormatException($"Fault {n}: response_loss requires a write with a commit receipt.");
            if (fault.Kind == "late" && operation != OperationKind.Write)
                throw new FormatException($"Fault {n}: late requires a write with a commit receipt.");
            if (fault.Kind == "redeliver" && operation != OperationKind.Write)
                throw new FormatException($"Fault {n}: redeliver requires a write with a commit receipt.");
            if (fault.Kind == "replace" && operation != OperationKind.Read)
                throw new FormatException($"Fault {n}: replace requires a read boundary returning a label.");
        }
        return target;
    }
}

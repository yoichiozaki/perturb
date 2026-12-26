using System.Collections.Frozen;

namespace Perturb;

public enum OperationKind { Read, Write, Call }

/// <summary>
/// What a write did: its value for the agent and whether it changed state. <see cref="Unknown"/> says the host cannot
/// tell; only <see cref="Experiment.V3"/> definitions record that, as an <c>unknown</c> event.
/// </summary>
public readonly record struct Receipt<T>(T Value, bool Committed)
{
    /// <summary>The host cannot tell whether the write changed state. <see cref="Committed"/> is then false.</summary>
    public bool IsUnknown { get; init; }

    /// <summary>A receipt for a write whose effect the host cannot determine, such as a request that timed out at a
    /// remote service after it may have posted.</summary>
    public static Receipt<T> Unknown(T value) => new(value, false) { IsUnknown = true };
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
        bool BuiltIn = false);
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
        foreach (string name in registry.targets.Keys.ToArray())
            registry.targets[name] = registry.targets[name] with { BuiltIn = true };
        return registry;
    }

    static partial void RegisterAdditional(ScenarioRegistry registry);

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
        int n = 0;
        foreach (var fault in experiment.Faults)
        {
            ++n;
            if (!target.Operations.TryGetValue(fault.Operation, out var operation))
                throw new FormatException($"Fault {n} targets '{fault.Operation}'; register that operation before running.");
            if (fault.Kind == "response_loss" && operation != OperationKind.Write)
                throw new FormatException($"Fault {n}: response_loss requires a write with a commit receipt.");
            if (fault.Kind == "replace" && operation != OperationKind.Read)
                throw new FormatException($"Fault {n}: replace requires a read boundary returning a label.");
        }
        return target;
    }
}

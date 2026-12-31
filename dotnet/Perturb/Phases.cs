namespace Perturb;

/// <summary>
/// Where an effect acts on a call. Any number of <see cref="Admit"/> effects run in order before the call is sent; at
/// most one effect acts in each later phase. <c>replace</c>, <c>late</c> and <c>redeliver</c> are the built-in
/// <see cref="Dispatch"/> effects and <c>response_loss</c> the only <see cref="Acknowledge"/> effect.
/// </summary>
public enum FaultPhase
{
    /// <summary>Before the call is sent: the default for a custom kind.</summary>
    Admit,
    /// <summary>What is sent, or whether it is.</summary>
    Dispatch,
    /// <summary>What comes back.</summary>
    Response,
    /// <summary>After a write commits: <c>response_loss</c> only.</summary>
    Acknowledge,
}

/// <summary>Declares and reads the phase of a custom fault kind's handler.</summary>
public static class FaultPhases
{
    /// <summary>
    /// Declare where the effect of a custom kind whose handler continues acts. In <see cref="Experiment.V3"/>, the
    /// <see cref="Runner"/> refuses two rules that could act in one dispatch or response phase of one call. The phase
    /// travels with the returned handler when it is copied into another dictionary; wrapping it again loses it.
    /// </summary>
    /// <exception cref="ArgumentException"><paramref name="phase"/> is <see cref="FaultPhase.Acknowledge"/> or
    /// undefined.</exception>
    public static FaultHandler Phased(FaultPhase phase, FaultHandler handler)
    {
        ArgumentNullException.ThrowIfNull(handler);
        if (phase is not (FaultPhase.Admit or FaultPhase.Dispatch or FaultPhase.Response))
            throw new ArgumentException("Declare Admit, Dispatch or Response; Acknowledge belongs to response_loss, " +
                "which acts after the write commits.", nameof(phase));
        return new Carrier(phase, handler).InvokeAsync;
    }

    /// <summary>The phase <see cref="Phased"/> declared for <paramref name="handler"/>, else <see cref="FaultPhase.Admit"/>.</summary>
    public static FaultPhase Of(FaultHandler handler)
    {
        ArgumentNullException.ThrowIfNull(handler);
        return handler.Target is Carrier carrier ? carrier.Phase : FaultPhase.Admit;
    }

    private sealed class Carrier(FaultPhase phase, FaultHandler handler)
    {
        public FaultPhase Phase { get; } = phase;

        public ValueTask<FaultEffect> InvokeAsync(FaultContext context, CancellationToken cancellationToken) =>
            handler(context, cancellationToken);
    }

    // The phase an effect of kind acts in: replace, late and redeliver at dispatch, response_loss at acknowledge, a
    // custom kind where its host declared, and every other kind at admit (ADR 0023).
    internal static FaultPhase OfKind(string kind, IReadOnlyDictionary<string, FaultPhase> declared) => kind switch
    {
        "replace" or "late" or "redeliver" => FaultPhase.Dispatch,
        "response_loss" => FaultPhase.Acknowledge,
        _ => declared.TryGetValue(kind, out var phase) ? phase : FaultPhase.Admit,
    };

    // Its name in a record.
    internal static string Name(FaultPhase phase) => phase.ToString().ToLowerInvariant();

    // Refuse two rules that can act in one later phase of one call. Only a custom kind and redeliver continue past their
    // phase; replace, late and response_loss end the call, so a later rule never acts after them.
    internal static void Refuse(Experiment experiment, IReadOnlyDictionary<string, FaultHandler> handlers)
    {
        var declared = handlers.ToDictionary(h => h.Key, h => Of(h.Value), StringComparer.Ordinal);
        FaultPhase PhaseOf(string kind) => OfKind(kind, declared);
        var faults = experiment.Faults;
        for (int i = 0; i < faults.Count; i++)
        {
            var shared = PhaseOf(faults[i].Kind);
            if (shared == FaultPhase.Admit || (Experiment.IsBuiltIn(faults[i].Kind) && faults[i].Kind != "redeliver"))
                continue;
            for (int j = i + 1; j < faults.Count; j++)
                if (faults[j].Operation == faults[i].Operation && PhaseOf(faults[j].Kind) == shared
                    && !Apart(faults[i], faults[j], experiment.MaxCalls))
                    throw new FormatException(
                        $"Faults {i + 1} ({faults[i].Kind}) and {j + 1} ({faults[j].Kind}) can act in the " +
                        $"{Name(shared)} phase of one call of '{faults[i].Operation}', where only " +
                        "one effect can; aim them at different invocations, agents or call windows.");
        }
    }

    // Whether two rules provably never select the same call. Conservative: it reads the fields, not the draws, so rules
    // that never meet can still fail it. A rule's k-th invocation is at least the arm's k-th call, and every rule counts
    // the calls of its own operation, agent and mark.
    internal static bool Apart(Fault a, Fault b, int maxCalls)
    {
        if (a.Chance == 0 || b.Chance == 0) return true;
        if (a.Agent != null && b.Agent != null && a.Agent != b.Agent) return true;
        int aFirst = Math.Max(a.Start, a.Invocation ?? 1), aLast = Math.Min(a.End, maxCalls);
        int bFirst = Math.Max(b.Start, b.Invocation ?? 1), bLast = Math.Min(b.End, maxCalls);
        if (aFirst > aLast || bFirst > bLast || aLast < bFirst || bLast < aFirst) return true;
        return a.Invocation != null && b.Invocation != null && a.Invocation != b.Invocation && a.Agent == b.Agent
            && a.After == b.After;
    }
}

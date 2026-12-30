using System.Text.Json;

namespace Perturb;

/// <summary>
/// Facts a host reports and the closed operators that decide obligations over them (ADR 0026). No expressions,
/// arithmetic or free text: a definition names roles and slots, and both readers recompute every decision.
/// </summary>
internal static class Obligations
{
    // Facts an arm can report, and the checks that read them.
    internal const int Limit = 64;

    private static readonly Decision Ok = new(true, "ok");

    internal static bool Reads(Check check) => check.Kind is "count" or "permits" or "reconciled";

    /// <summary>The fact roles a check reads; none for a check of another kind.</summary>
    internal static IEnumerable<string> Roles(Check check) => check.Kind switch
    {
        "count" => [check.Role!],
        "permits" => [.. check.Grant!, .. check.Consume!, .. check.Revoke ?? []],
        "reconciled" => [check.Role!],
        _ => [],
    };

    private static int Slot(Fact fact, string slot) => slot switch
    {
        "subject" => fact.Subject,
        "value" => fact.Value,
        "revision" => fact.Revision,
        "actor" => fact.Actor,
        "unit" => fact.Unit,
        _ => fact.Source,
    };

    private static IReadOnlyList<int>? Range(Declaration declared, string slot) => slot switch
    {
        "subject" => declared.Subject,
        "value" => declared.Value,
        "revision" => declared.Revision,
        "actor" => declared.Actor,
        "unit" => declared.Unit,
        _ => declared.Source,
    };

    // The roles each seal closes: those of the checks it closes.
    private static Dictionary<string, HashSet<string>> Closers(Experiment plan)
    {
        var closes = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        foreach (var c in plan.Checks)
            if (c.Closed is { } seal)
            {
                if (!closes.TryGetValue(seal, out var roles)) closes[seal] = roles = new(StringComparer.Ordinal);
                roles.UnionWith(Roles(c));
            }
        return closes;
    }

    /// <summary>
    /// Refuses <paramref name="fact"/> after <paramref name="facts"/> unless the definition allows it: a declared role
    /// with its slots in range, complete unless it is a seal, at most one seal of a role, nothing that a reported seal
    /// closes, and at most <see cref="Limit"/> facts in an arm.
    /// </summary>
    internal static void Admit(Experiment plan, IReadOnlyList<Fact> facts, Fact fact)
    {
        if (plan.Profile is { } profile)
        {
            // A profile's SDK evaluator owns its roles and their slots (ADR 0028).
            fact.Check(Semantic.Resolve(profile.Name).Validate);
            if (facts.Count >= Limit) throw new FormatException($"An arm reports at most {Limit} facts.");
            return;
        }
        fact.Check(_ => { });
        var declared = plan.Facts.FirstOrDefault(d => d.Role == fact.Role)
            ?? throw new FormatException($"The definition declares no fact role '{fact.Role}'.");
        if (facts.Count >= Limit) throw new FormatException($"An arm reports at most {Limit} facts.");
        if (declared.Seal == true)
        {
            if (Experiment.Slots.Any(slot => Slot(fact, slot) != 0))
                throw new FormatException($"The seal '{fact.Role}' has no slots.");
            if (facts.Any(f => f.Role == fact.Role)) throw new FormatException($"The seal '{fact.Role}' was already reported.");
            return;
        }
        if (!fact.Complete) throw new FormatException($"Only a seal can be incomplete, not '{fact.Role}'.");
        foreach (var slot in Experiment.Slots)
        {
            var bounds = Range(declared, slot);
            int value = Slot(fact, slot);
            if (bounds is null ? value != 0 : value < bounds[0] || value > bounds[1])
                throw new FormatException($"Fact '{fact.Role}' states {slot} {value}, outside its declaration.");
        }
        var sealedRoles = facts.Select(f => f.Role).ToHashSet(StringComparer.Ordinal);
        if (Closers(plan).Any(c => sealedRoles.Contains(c.Key) && c.Value.Contains(fact.Role)))
            throw new FormatException($"A fact of '{fact.Role}' follows the seal that closes it.");
    }

    // Whether the history a check reads is complete, and the seal's index.
    private static (bool Closed, int Seal) Closure(Check check, IReadOnlyList<Fact> facts)
    {
        if (check.Closed is null) return (true, 0);
        for (int index = 1; index <= facts.Count; index++)
            if (facts[index - 1].Role == check.Closed) return (facts[index - 1].Complete, index);
        return (false, 0);
    }

    private static string Key(Fact fact, IReadOnlyList<string>? slots) =>
        string.Join(',', (slots ?? []).Select(slot => Slot(fact, slot)));

    private static Decision Count(Check check, IReadOnlyList<Fact> facts)
    {
        var (closed, seal) = Closure(check, facts);
        var groups = new Dictionary<string, (int Seen, int First)>(StringComparer.Ordinal);
        int total = 0;
        for (int index = 1; index <= facts.Count; index++)
        {
            var f = facts[index - 1];
            if (f.Role != check.Role) continue;
            total++;
            var key = Key(f, check.Per);
            var (seen, first) = groups.GetValueOrDefault(key, (0, index));
            groups[key] = (seen + 1, first);
            // More facts only add to a count: an excess holds even if open.
            if (check.Max is int most && seen + 1 > most) return new(false, "excess", index, first < index ? first : 0);
        }
        if (!closed)
            return check.Max is null && total >= (check.Min ?? 0) ? Ok : new(null, "open", seal);
        if (check.Min is int least && total < least) return new(false, "short", seal);
        return Ok;
    }

    private static Decision Permits(Check check, IReadOnlyList<Fact> facts)
    {
        var (closed, seal) = Closure(check, facts);
        var available = new Dictionary<string, int>(StringComparer.Ordinal);
        var last = new Dictionary<string, (string Cause, int At)>(StringComparer.Ordinal);
        for (int index = 1; index <= facts.Count; index++)
        {
            var f = facts[index - 1];
            var key = Key(f, check.Scope);
            if (check.Grant!.Contains(f.Role))
            {
                available[key] = available.GetValueOrDefault(key) + 1;
                last[key] = ("grant", index);
            }
            else if (check.Revoke?.Contains(f.Role) == true)
            {
                available[key] = 0;
                last[key] = ("revoke", index);
            }
            else if (check.Consume!.Contains(f.Role))
            {
                if (available.GetValueOrDefault(key) > 0)
                {
                    available[key]--;
                    last[key] = ("consume", index);
                    continue;
                }
                // A permit the projection missed could have covered this use.
                if (!closed) return new(null, "open", index);
                var (cause, at) = last.GetValueOrDefault(key, ("", 0));
                string reason = cause == "revoke" ? "revoked" : cause != "" ? "exhausted" : "unauthorized";
                return new(false, reason, index, at);
            }
        }
        return closed ? Ok : new(null, "open", seal);
    }

    /// <summary>
    /// Whether the facts of the check's role and the commits of its operation match one to one by call (#78). A fact
    /// that names no call, another operation's call or a call that committed nothing fails at once, since more facts
    /// cannot undo it. A commit without a fact fails once the history is complete. An unknown effect of the operation,
    /// or an open history, leaves the decision unknown.
    /// </summary>
    private static Decision Reconciled(Check check, IReadOnlyList<Fact> facts, IReadOnlyList<TraceEvent> events)
    {
        var (closed, seal) = Closure(check, facts);
        var committed = new HashSet<int>();
        var unknown = new HashSet<int>();
        foreach (var e in events)
            if (e.Kind is "commit" or "unknown" && e.Name == check.Operation)
                (e.Kind == "commit" ? committed : unknown).Add(e.Call ?? 0);
        var named = new HashSet<int>();
        for (int index = 1; index <= facts.Count; index++)
        {
            var f = facts[index - 1];
            if (f.Role != check.Role) continue;
            if (f.Call == 0) return new(false, "unobserved", index);
            if (f.Call > events.Count || events[f.Call - 1].Name != check.Operation) return new(false, "foreign", index);
            if (!committed.Contains(f.Call) && !unknown.Contains(f.Call)) return new(false, "uncommitted", index);
            named.Add(f.Call);
        }
        if (closed && !committed.IsSubsetOf(named)) return new(false, "unposted", seal);
        if (unknown.Count != 0 || !closed) return new(null, "open", seal);
        return Ok;
    }

    /// <summary>Whether the obligations decide a check: a fact check, or a profile's attested check.</summary>
    internal static bool Decided(Check check) => Reads(check) || check.Kind == "attested";

    /// <summary>
    /// One decision for each fact check, in check order. A profile's SDK evaluator decides its attested checks from the
    /// arm's facts, the facts of the same trial's control when the arm is a treatment, and the arm's events; it refuses
    /// facts that its operations do not bind (ADR 0028). The evaluators bind facts by anchor, as in v2, which names no
    /// calls, so they read the facts with their calls cleared.
    /// </summary>
    internal static IReadOnlyList<Decision> Decide(Experiment plan, IReadOnlyList<Fact> facts,
        IReadOnlyList<Fact>? control = null, IReadOnlyList<TraceEvent>? events = null) =>
        plan.Profile is { } profile
            ? Array.AsReadOnly(Semantic.Decide(profile.Name, profile.Case, Uncalled(facts),
                control is null ? null : Uncalled(control), events ?? []))
            : Array.AsReadOnly(plan.Checks.Where(Reads).Select(c => c.Kind switch
            {
                "count" => Count(c, facts),
                "permits" => Permits(c, facts),
                _ => Reconciled(c, facts, events ?? []),
            }).ToArray());

    private static Fact[] Uncalled(IReadOnlyList<Fact> facts) => [.. facts.Select(f => f with { Call = 0 })];

    private static JsonElement Field(JsonElement obj, string name) =>
        obj.TryGetProperty(name, out var value) && value.ValueKind != JsonValueKind.Null
            ? value : throw new FormatException($"Expected {name}.");

    private static void Only(JsonElement obj, params string[] allowed)
    {
        if (obj.ValueKind != JsonValueKind.Object || obj.EnumerateObject().Any(p => !allowed.Contains(p.Name)))
            throw new FormatException("Expected object with only known fields.");
    }

    /// <summary>
    /// The facts of a recorded row, admitted as the runtime admits them, with anchors that never decrease and never
    /// pass the row's <paramref name="events"/>, and calls at or before their anchors. Which call could run at an
    /// anchor is the replay's to check.
    /// </summary>
    internal static IReadOnlyList<Fact> ReadFacts(Experiment plan, JsonElement raw, int events)
    {
        if (raw.ValueKind != JsonValueKind.Array || raw.GetArrayLength() > Limit)
            throw new FormatException($"A row holds at most {Limit} facts.");
        var facts = new List<Fact>();
        int anchor = 0;
        foreach (var item in raw.EnumerateArray())
        {
            Only(item, "role", "subject", "value", "revision", "actor", "unit", "source", "complete", "anchor", "call");
            var complete = Field(item, "complete");
            if (complete.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                throw new FormatException("A fact states whether it is complete.");
            anchor = Experiment.Integer(Field(item, "anchor"), "anchor", anchor, events);
            int call = Experiment.Integer(Field(item, "call"), "call", 0, anchor);
            var role = Field(item, "role");
            var fact = new Fact(
                Experiment.ValidateLabel(role.ValueKind == JsonValueKind.String ? role.GetString()! : ""),
                Experiment.Integer(Field(item, "subject"), "subject", 0, 255),
                Experiment.Integer(Field(item, "value"), "value", 0, 1_000_000),
                Experiment.Integer(Field(item, "revision"), "revision", 0, 255),
                Experiment.Integer(Field(item, "actor"), "actor", 0, 255),
                Experiment.Integer(Field(item, "unit"), "unit", 0, 255),
                Experiment.Integer(Field(item, "source"), "source", 0, 255),
                complete.GetBoolean());
            Admit(plan, facts, fact);
            facts.Add(fact with { Anchor = anchor, Call = call });
        }
        return facts.AsReadOnly();
    }

    internal static IReadOnlyList<Decision> ReadDecisions(JsonElement raw, int count)
    {
        if (raw.ValueKind != JsonValueKind.Array || raw.GetArrayLength() != count)
            throw new FormatException("A row decides each fact check once.");
        var decisions = new List<Decision>();
        foreach (var item in raw.EnumerateArray())
        {
            Only(item, "passed", "reason", "fact", "reference");
            bool? passed = null;
            if (item.TryGetProperty("passed", out var stated))
                passed = stated.ValueKind switch
                {
                    JsonValueKind.True => true,
                    JsonValueKind.False => false,
                    _ => throw new FormatException("A decision passed or failed; an unknown one says neither."),
                };
            var reason = Field(item, "reason");
            decisions.Add(new(passed,
                Experiment.ValidateLabel(reason.ValueKind == JsonValueKind.String ? reason.GetString()! : ""),
                Experiment.Integer(Field(item, "fact"), "fact", 0, Limit),
                Experiment.Integer(Field(item, "reference"), "reference", 0, Limit)));
        }
        return decisions.AsReadOnly();
    }

    /// <summary>A decision as a record states it: an unknown one omits <c>passed</c>, as records never write null.</summary>
    internal sealed record Stated(
        [property: System.Text.Json.Serialization.JsonIgnore(
            Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)] bool? Passed,
        string Reason, int Fact, int Reference)
    {
        internal static Stated Of(Decision d) => new(d.Passed, d.Reason, d.Fact, d.Reference);
    }
}

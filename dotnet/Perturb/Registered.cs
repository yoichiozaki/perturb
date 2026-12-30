using System.Collections.ObjectModel;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Perturb;

/// <summary>
/// What the host registered for an <see cref="Experiment.V3"/> run or search (ADR 0052): the capability of each
/// operation and the phase of each custom kind. A record lists them in ordinal order; they are declarations, which
/// readers hold the design and the evidence to.
/// </summary>
public sealed class Registered : IEquatable<Registered>
{
    /// <summary>The most operations an <see cref="Experiment.V3"/> record registers.</summary>
    public const int MaxOperations = 256;

    /// <summary>The most custom kinds an <see cref="Experiment.V3"/> record registers.</summary>
    public const int MaxKinds = 64;

    public Registered(IReadOnlyDictionary<string, OperationKind> operations,
        IReadOnlyDictionary<string, FaultPhase> kinds)
    {
        ArgumentNullException.ThrowIfNull(operations);
        ArgumentNullException.ThrowIfNull(kinds);
        Operations = new ReadOnlyDictionary<string, OperationKind>(
            new SortedDictionary<string, OperationKind>(operations.ToDictionary(), StringComparer.Ordinal));
        Kinds = new ReadOnlyDictionary<string, FaultPhase>(
            new SortedDictionary<string, FaultPhase>(kinds.ToDictionary(), StringComparer.Ordinal));
    }

    /// <summary>Each registered operation and its capability, in ordinal order.</summary>
    public IReadOnlyDictionary<string, OperationKind> Operations { get; }

    /// <summary>Each registered custom kind and the phase its effect acts in, in ordinal order.</summary>
    public IReadOnlyDictionary<string, FaultPhase> Kinds { get; }

    internal static Registered Of(IReadOnlyDictionary<string, OperationKind> operations,
        IReadOnlyDictionary<string, FaultHandler> handlers) =>
        new(operations, handlers.ToDictionary(h => h.Key, h => FaultPhases.Of(h.Value), StringComparer.Ordinal));

    internal Registrations Document() => new(Names(Operations), Names(Kinds));

    private static ReadOnlyDictionary<string, string> Names<T>(IReadOnlyDictionary<string, T> entries)
        where T : struct, Enum
    {
        var names = new Dictionary<string, string>(StringComparer.Ordinal);
        foreach (var (key, value) in entries.OrderBy(e => e.Key, StringComparer.Ordinal))
            names.Add(key, value.ToString().ToLowerInvariant());
        return new(names);
    }

    internal void Write(Utf8JsonWriter w)
    {
        var document = Document();
        w.WriteStartObject("registered");
        foreach (var (name, entries) in new[] { ("operations", document.Operations), ("kinds", document.Kinds) })
        {
            w.WriteStartObject(name);
            foreach (var (key, value) in entries) w.WriteString(key, value);
            w.WriteEndObject();
        }
        w.WriteEndObject();
    }

    /// <summary>
    /// Read what a record says the host registered, in ordinal order. <see cref="Fits"/> then checks each name,
    /// capability, phase and count as the runtime checked them when it ran.
    /// </summary>
    internal static Registered Read(JsonElement raw)
    {
        if (raw.ValueKind != JsonValueKind.Object || raw.EnumerateObject().Select(p => p.Name).Order(StringComparer.Ordinal)
                .SequenceEqual(["kinds", "operations"]) is false
            || raw.GetProperty("operations") is not { ValueKind: JsonValueKind.Object } operations
            || raw.GetProperty("kinds") is not { ValueKind: JsonValueKind.Object } kinds)
            throw new FormatException("Registrations map operations and kinds.");
        string[] names = [.. operations.EnumerateObject().Select(p => p.Name)];
        string[] kindNames = [.. kinds.EnumerateObject().Select(p => p.Name)];
        if (!names.SequenceEqual(names.Order(StringComparer.Ordinal))
            || !kindNames.SequenceEqual(kindNames.Order(StringComparer.Ordinal)))
            throw new FormatException("Registrations are listed in ordinal order.");
        var capabilities = new Dictionary<string, OperationKind>(StringComparer.Ordinal);
        foreach (var p in operations.EnumerateObject())
            capabilities.Add(p.Name, p.Value.ValueKind == JsonValueKind.String ? p.Value.GetString() switch
            {
                "read" => OperationKind.Read,
                "write" => OperationKind.Write,
                "call" => OperationKind.Call,
                _ => throw new FormatException($"Declare '{p.Name}' as read, write or call."),
            } : throw new FormatException($"Declare '{p.Name}' as read, write or call."));
        var phases = new Dictionary<string, FaultPhase>(StringComparer.Ordinal);
        foreach (var p in kinds.EnumerateObject())
            phases.Add(p.Name, p.Value.ValueKind == JsonValueKind.String ? p.Value.GetString() switch
            {
                "admit" => FaultPhase.Admit,
                "dispatch" => FaultPhase.Dispatch,
                "response" => FaultPhase.Response,
                _ => throw new FormatException($"'{p.Name}' must act in admit, dispatch or response."),
            } : throw new FormatException($"'{p.Name}' must act in admit, dispatch or response."));
        return new(capabilities, phases);
    }

    /// <summary>
    /// Refuse registrations the runtime would have refused (a name that is not a label, a built-in kind, more than 256
    /// operations or 64 kinds) and a design they could not have run: a fault on an operation that was not registered,
    /// replace off a read, response_loss or a committed check off a write, a domain member or a custom kind that was not
    /// registered, a profile's operations other than the registered ones, or two rules in one later phase of a call.
    /// </summary>
    internal void Fits(Experiment plan)
    {
        try
        {
            var registry = new ScenarioRegistry();
            registry.Register(plan.Target, Operations, _ => throw new InvalidOperationException("A record never runs."));
            var handlers = Kinds.ToDictionary(k => k.Key, k => FaultPhases.Phased(k.Value, Unused),
                StringComparer.Ordinal);
            var evaluators = plan.Checks.Where(c => c is { Kind: "evaluator", Name: not null }).Select(c => c.Name!)
                .Distinct(StringComparer.Ordinal).ToDictionary(name => name, _ => (Evaluator)Unjudged, StringComparer.Ordinal);
            new Runner(registry, handlers, evaluators).Validate(plan);
        }
        catch (Exception refused) when (refused is FormatException or ArgumentException)
        {
            throw new FormatException($"The design does not fit what the record registered: {refused.Message}", refused);
        }

        static ValueTask<FaultEffect> Unused(FaultContext context, CancellationToken cancellationToken) =>
            throw new InvalidOperationException("A record never runs.");

        static ValueTask<bool?> Unjudged(Observation observation, CancellationToken cancellationToken) =>
            throw new InvalidOperationException("A record never runs.");
    }

    /// <summary>What <paramref name="after"/> registered that <paramref name="before"/> did not, and the reverse.</summary>
    internal static RegisteredChange Change(Registered before, Registered after)
    {
        Registrations b = before.Document(), a = after.Document();
        static ReadOnlyDictionary<string, string> Only(IReadOnlyDictionary<string, string> x,
            IReadOnlyDictionary<string, string> y)
        {
            var only = new Dictionary<string, string>(StringComparer.Ordinal);
            foreach (var (key, value) in x)
                if (!y.TryGetValue(key, out var other) || other != value) only.Add(key, value);
            return new(only);
        }
        return new(new(Only(a.Operations, b.Operations), Only(a.Kinds, b.Kinds)),
            new(Only(b.Operations, a.Operations), Only(b.Kinds, a.Kinds)));
    }

    public bool Equals(Registered? other) => other is not null
        && Operations.Count == other.Operations.Count && Kinds.Count == other.Kinds.Count
        && Operations.All(o => other.Operations.TryGetValue(o.Key, out var kind) && kind == o.Value)
        && Kinds.All(k => other.Kinds.TryGetValue(k.Key, out var phase) && phase == k.Value);

    public override bool Equals(object? obj) => Equals(obj as Registered);

    public override int GetHashCode() => HashCode.Combine(Operations.Count, Kinds.Count);
}

/// <summary>Operations by capability and custom kinds by phase, as records and comparisons state them (ADR 0052).</summary>
public sealed record Registrations(
    [property: JsonPropertyName("operations")] IReadOnlyDictionary<string, string> Operations,
    [property: JsonPropertyName("kinds")] IReadOnlyDictionary<string, string> Kinds);

/// <summary>
/// What the later side registered that the earlier did not (<c>Added</c>) and the reverse (<c>Removed</c>); a changed
/// capability or phase is both.
/// </summary>
public sealed record RegisteredChange(
    [property: JsonPropertyName("added")] Registrations Added,
    [property: JsonPropertyName("removed")] Registrations Removed)
{
    internal static readonly RegisteredChange None = new(
        new(ReadOnlyDictionary<string, string>.Empty, ReadOnlyDictionary<string, string>.Empty),
        new(ReadOnlyDictionary<string, string>.Empty, ReadOnlyDictionary<string, string>.Empty));

    internal IEnumerable<string> Lines() =>
        from side in new[] { ("added", Added), ("removed", Removed) }
        from part in new[] { ("operation", side.Item2.Operations), ("kind", side.Item2.Kinds) }
        from entry in part.Item2
        select $"  registered: {side.Item1} {part.Item1} {entry.Key} ({entry.Value})";

    internal void Write(Utf8JsonWriter w)
    {
        w.WriteStartObject("registered");
        foreach (var (name, side) in new[] { ("added", Added), ("removed", Removed) })
        {
            w.WriteStartObject(name);
            foreach (var (part, entries) in new[] { ("operations", side.Operations), ("kinds", side.Kinds) })
            {
                w.WriteStartObject(part);
                foreach (var (key, value) in entries) w.WriteString(key, value);
                w.WriteEndObject();
            }
            w.WriteEndObject();
        }
        w.WriteEndObject();
    }
}

/// <summary>A manifest entry that differs between two searches; null where one side has no such entry.</summary>
public sealed record ManifestChange(string Entry, string? Before, string? After);

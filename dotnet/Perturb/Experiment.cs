using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace Perturb;

public sealed record Fault(string Operation, string Kind, string? Agent = null, string? After = null, int? Invocation = null,
    int Chance = 10000, int Start = 1, int End = 256, int Limit = 1, int? Ms = null, string? Value = null);

/// <summary>
/// A declared check. <c>evaluator</c> checks (v1 only) name a host evaluator registered with the <see cref="Runner"/>.
/// </summary>
public sealed record Check(string Kind, string? Metric = null, int? Limit = null, string? Event = null,
    string? Prior = null, string? Reset = null, string? Then = null, int? Steps = null, string? Name = null)
{
    /// <summary>The independent metric for an agrees or changed check.</summary>
    public string? Reference { get; init; }

    /// <summary>
    /// The write of a committed check (<see cref="Experiment.V3"/> only): its <see cref="Metric"/> names the call that
    /// committed this operation, or 0 when none did.
    /// </summary>
    public string? Operation { get; init; }
}

/// <summary>An immutable, validated experiment definition. Bind its target with Runner.Validate before execution.</summary>
public sealed partial class Experiment
{
    public const string Version = "perturb.dev/v1";
    /// <summary>The Perturb 0.1.0 contract. Definitions and records in it remain readable.</summary>
    public const string LegacyVersion = "perturb.dev/v1alpha1";
    /// <summary>
    /// The opt-in evidence contract for 2.0: every injection and commit names the call it belongs to. Its definitions
    /// have the fields of <see cref="Version"/> and may add committed checks.
    /// </summary>
    public const string V3 = "perturb.dev/v3alpha1";
    /// <summary>The SDK release recorded as the perturb.version manifest entry.</summary>
    public const string SdkVersion = "1.0.0";
    public const int ByteLimit = 65536;
    private const int DefaultDeadlineMs = 300_000;
    public string Name { get; }
    public string Target { get; }
    public string Hypothesis { get; }
    public int Trials { get; }
    public int Seed { get; }
    public int MaxCalls { get; }
    /// <summary>Per arm wall-clock limit. When it elapses the arm ends Aborted with the issue "deadline".</summary>
    public int DeadlineMs { get; }
    public IReadOnlyList<Fault> Faults { get; }
    public IReadOnlyList<Check> Checks { get; }
    /// <summary>
    /// The evidence contract that runs of this definition record: <see cref="Version"/>, also for a legacy
    /// definition, or <see cref="V3"/>.
    /// </summary>
    public string ApiVersion { get; }

    private static readonly JsonSerializerOptions DefinitionJson = new JsonSerializerOptions
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        DefaultIgnoreCondition = JsonIgnoreCondition.WhenWritingNull
    }.Generated();

    internal sealed record Document(
        [property: JsonPropertyName("apiVersion")] string ApiVersion,
        [property: JsonPropertyName("name")] string Name,
        [property: JsonPropertyName("target")] string Target,
        [property: JsonPropertyName("hypothesis")] string Hypothesis,
        [property: JsonPropertyName("trials")] int Trials,
        [property: JsonPropertyName("seed")] int Seed,
        [property: JsonPropertyName("max_calls")] int MaxCalls,
        [property: JsonPropertyName("deadline_ms")] int? DeadlineMs,
        [property: JsonPropertyName("faults")] IReadOnlyList<Fault> Faults,
        [property: JsonPropertyName("checks")] IReadOnlyList<Check> Checks);

    /// <summary>Keeps the 1.x binary signature; source callers bind to the overload with <c>apiVersion</c>.</summary>
    [System.ComponentModel.EditorBrowsable(System.ComponentModel.EditorBrowsableState.Never)]
    public static Experiment Create(string name, string target, string hypothesis, IReadOnlyList<Fault> faults,
        IReadOnlyList<Check> checks, int trials, int seed, int maxCalls, IReadOnlySet<string>? customFaults,
        int deadlineMs) =>
        Create(name, target, hypothesis, faults, checks, trials, seed, maxCalls, customFaults, deadlineMs, Version);

    public static Experiment Create(string name, string target, string hypothesis, IReadOnlyList<Fault> faults,
        IReadOnlyList<Check> checks, int trials = 1, int seed = 0, int maxCalls = 64,
        IReadOnlySet<string>? customFaults = null, int deadlineMs = DefaultDeadlineMs, string apiVersion = Version) =>
        Parse(JsonSerializer.Serialize(
            new Document(apiVersion, name, target, hypothesis, trials, seed, maxCalls, deadlineMs, faults, checks),
            DefinitionJson.Contract<Document>()), customFaults);

    /// <summary>
    /// The expanded definition, in its own contract unless <paramref name="version"/> names another. The legacy form
    /// omits fields its contract did not have and refuses a design it cannot express: a non-default deadline, a custom
    /// fault kind, a delay over 1,000 ms, metric relations or an evaluator check. No definition changes into or out of
    /// <see cref="V3"/>, whose runs record different evidence.
    /// </summary>
    public JsonElement Definition(bool redact = false, string? version = null) => JsonSerializer.SerializeToElement(
        new Document(
            (version ??= ApiVersion) switch
            {
                _ when (version == V3) != (ApiVersion == V3) => throw new ArgumentException(
                    $"A {ApiVersion} definition cannot be written as {version}.", nameof(version)),
                Version or V3 => version,
                LegacyVersion when DeadlineMs == DefaultDeadlineMs && Faults.All(f => IsLegacyBuiltIn(f.Kind) && (f.Ms ?? 0) <= 1000)
                    && Checks.All(c => c.Kind is not ("evaluator" or "agrees" or "changed")) => version,
                LegacyVersion => throw new ArgumentException(
                    "perturb.dev/v1alpha1 cannot express deadline_ms, custom fault kinds, defer, delays over 1000 ms, metric relations or evaluator checks.",
                    nameof(version)),
                _ => throw new ArgumentException("Unsupported apiVersion.", nameof(version)),
            },
            Name,
            Target,
            redact ? "redacted" : Hypothesis,
            Trials,
            Seed,
            MaxCalls,
            version == LegacyVersion ? null : DeadlineMs,
            Faults,
            Checks),
        DefinitionJson.Contract<Document>());

    /// <summary>
    /// A stable identifier for a prompt or schema that does not record its content: "sha256:" followed by
    /// the first 16 lowercase hex digits of the UTF-8 SHA-256 digest. Use it for manifest values.
    /// </summary>
    public static string Fingerprint(string content) =>
        "sha256:" + Convert.ToHexStringLower(SHA256.HashData(new UTF8Encoding(false, true).GetBytes(content)))[..16];

    public static Experiment Parse(string json, IReadOnlySet<string>? customFaults = null)
    {
        var utf8 = new UTF8Encoding(false, true);
        if (utf8.GetByteCount(json) > ByteLimit) throw new FormatException("Experiment exceeds 64 KiB.");
        return Parse(utf8.GetBytes(json), customFaults);
    }

    public static Experiment Parse(ReadOnlyMemory<byte> utf8, IReadOnlySet<string>? customFaults = null)
    {
        if (utf8.Length > ByteLimit) throw new FormatException("Experiment exceeds 64 KiB.");
        using var doc = JsonDocument.Parse(utf8, new() { MaxDepth = 16, AllowDuplicateProperties = false });
        return new Experiment(doc.RootElement, customFaults);
    }

    internal static Experiment ParseElement(JsonElement root, IReadOnlySet<string>? customFaults = null) =>
        new(root, customFaults);

    private Experiment(JsonElement root, IReadOnlySet<string>? customFaults)
    {
        var version = Text(root, "apiVersion");
        if (version is not (Version or LegacyVersion or V3)) throw new FormatException("Unsupported apiVersion.");
        ApiVersion = version == V3 ? V3 : Version;
        Fields(root, "apiVersion", "name", "target", "hypothesis", "trials", "seed", "max_calls", "faults", "checks",
            version == LegacyVersion ? null : "deadline_ms");
        Name = Label(root, "name");
        Target = Label(root, "target");
        Hypothesis = Text(root, "hypothesis");
        if (string.IsNullOrWhiteSpace(Hypothesis) || Hypothesis.Length > 256 || Hypothesis.Any(c => c is < ' ' or > '~'))
            throw new FormatException("Invalid hypothesis.");
        Trials = Number(root, "trials", 1, 100);
        Seed = Number(root, "seed", 0, 1_000_000);
        MaxCalls = Number(root, "max_calls", 1, 256, 64);
        DeadlineMs = Number(root, "deadline_ms", 100, 3_600_000, DefaultDeadlineMs);
        bool legacy = version == LegacyVersion;
        Faults = Array.AsReadOnly(Items(root, "faults", 16).Select(f => ReadFault(f, customFaults, legacy)).ToArray());
        for (int i = 0; i < Faults.Count; i++)
            if (Faults[i].Ms is int ms && ms >= DeadlineMs)
                throw new FormatException($"Fault {i + 1}: the delay must be shorter than deadline_ms.");
        string? conflict = Faults.Where(f => f.Kind == "replace").Select(f => f.Operation)
            .Intersect(Faults.Where(f => f.Kind == "response_loss").Select(f => f.Operation), StringComparer.Ordinal)
            .Order(StringComparer.Ordinal).FirstOrDefault();
        if (conflict is not null)
            throw new FormatException($"Operation '{conflict}' cannot use both replace (read) and response_loss (write).");
        Checks = Array.AsReadOnly(Items(root, "checks", 32).Select(c => ReadCheck(c, legacy)).ToArray());
        if (version != V3 && Checks.Any(c => c.Kind == "committed"))
            throw new FormatException(
                $"A committed check needs apiVersion {V3}: earlier records do not name the call that committed.");
    }

    private static Fault ReadFault(JsonElement item, IReadOnlySet<string>? customFaults, bool legacy)
    {
        var kind = Label(item, "kind");
        if (legacy && !IsLegacyBuiltIn(kind))
            throw new FormatException($"Fault kind '{kind}' needs apiVersion {Version}; {LegacyVersion} has built-in kinds only.");
        if (!IsBuiltIn(kind) && customFaults?.Contains(kind) != true)
            throw new FormatException($"Unknown fault kind '{kind}': use delay, timeout, fail, replace, response_loss or defer, " +
                "or register a handler for a custom kind with the Runner.");
        Fields(item, "operation", "kind", "agent", "after", "invocation", "chance", "start", "end", "limit",
            kind == "delay" ? "ms" : null, kind == "replace" ? "value" : null);
        var start = Number(item, "start", 1, 256, 1);
        return new Fault(Label(item, "operation"), kind, OptionalLabel(item, "agent"), OptionalLabel(item, "after"),
            item.TryGetProperty("invocation", out _) ? Number(item, "invocation", 1, 256) : null,
            Number(item, "chance", 0, 10000, 10000), start, Number(item, "end", start, 256, 256),
            Number(item, "limit", 1, 256, 1), kind == "delay" ? Number(item, "ms", 1, legacy ? 1000 : 60_000) : null,
            kind == "replace" ? Label(item, "value") : null);
    }

    internal static bool IsBuiltIn(string kind) => IsLegacyBuiltIn(kind) || kind == "defer";

    private static bool IsLegacyBuiltIn(string kind) =>
        kind is "delay" or "replace" or "timeout" or "fail" or "response_loss";

    private static Check ReadCheck(JsonElement item, bool legacy)
    {
        var kind = Label(item, "kind");
        switch (kind)
        {
            case "evaluator" when !legacy:
                Fields(item, "kind", "name");
                return new(kind, Name: Label(item, "name"));
            case "evaluator":
                throw new FormatException($"Evaluator checks need apiVersion {Version}.");
            case "agrees" or "changed":
                if (legacy) throw new FormatException($"Metric relations need apiVersion {Version}.");
                Fields(item, "kind", "metric", "reference");
                var metric = Label(item, "metric");
                var reference = Label(item, "reference");
                if (metric == reference) throw new FormatException("A metric cannot be its own reference.");
                return new(kind, metric) { Reference = reference };
            case "max" or "min":
                Fields(item, "kind", "metric", "limit");
                return new(kind, Label(item, "metric"), Number(item, "limit", 0, 1_000_000));
            case "require":
                Fields(item, "kind", "event");
                return new(kind, Event: Label(item, "event"));
            case "before":
                Fields(item, "kind", "event", "prior", "reset");
                return new(kind, Event: Label(item, "event"), Prior: Label(item, "prior"), Reset: OptionalLabel(item, "reset"));
            case "within":
                Fields(item, "kind", "event", "then", "steps");
                return new(kind, Event: Label(item, "event"), Then: Label(item, "then"), Steps: Number(item, "steps", 1, 256));
            case "committed":
                Fields(item, "kind", "operation", "metric");
                return new(kind, Label(item, "metric")) { Operation = Label(item, "operation") };
            default:
                throw new FormatException(
                    $"Unknown check kind '{kind}': use max, min, require, before, within, agrees, changed, evaluator or committed.");
        }
    }

    private static void Fields(JsonElement obj, params string?[] allowed)
    {
        if (obj.ValueKind != JsonValueKind.Object || obj.EnumerateObject().Any(p => !allowed.Contains(p.Name)))
            throw new FormatException("Expected object with only known fields.");
    }

    private static JsonElement.ArrayEnumerator Items(JsonElement obj, string field, int max)
    {
        if (!obj.TryGetProperty(field, out var items) || items.ValueKind != JsonValueKind.Array
            || items.GetArrayLength() < 1 || items.GetArrayLength() > max)
            throw new FormatException($"Invalid {field} array.");
        return items.EnumerateArray();
    }

    private static string Text(JsonElement obj, string field)
    {
        if (obj.ValueKind != JsonValueKind.Object || !obj.TryGetProperty(field, out var value)
            || value.ValueKind != JsonValueKind.String)
            throw new FormatException($"Expected {field} string.");
        return value.GetString()!;
    }

    [GeneratedRegex(@"\A[A-Za-z][A-Za-z0-9_.-]{0,63}\z")]
    private static partial Regex LabelPattern();

    public static string ValidateLabel(string value) =>
        LabelPattern().IsMatch(value) ? value : throw new FormatException("Invalid label.");

    private static string Label(JsonElement obj, string field) => ValidateLabel(Text(obj, field));

    private static string? OptionalLabel(JsonElement obj, string field) => obj.TryGetProperty(field, out _) ? Label(obj, field) : null;

    private static int Number(JsonElement obj, string field, int min, int max, int? fallback = null)
    {
        if (!obj.TryGetProperty(field, out var value) && fallback.HasValue) return fallback.Value;
        if (value.ValueKind != JsonValueKind.Number || !value.TryGetInt32(out var number) || number < min || number > max)
            throw new FormatException($"Invalid {field} integer.");
        return number;
    }
}

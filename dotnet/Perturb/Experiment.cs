using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace Perturb;

/// <summary>
/// A fault rule. An <c>outage</c> (<see cref="Experiment.V3"/>, ADR 0030) takes down a declared domain rather than
/// acting on the calls of one operation: its <see cref="Operation"/> is null and <see cref="Domain"/> names the domain.
/// </summary>
public sealed record Fault(string Operation, string Kind, string? Agent = null, string? After = null, int? Invocation = null,
    int Chance = 10000, int Start = 1, int End = 256, int Limit = 1, int? Ms = null, string? Value = null)
{
    /// <summary>For an <c>outage</c>: the declared domain it takes down.</summary>
    public string? Domain { get; init; }

    /// <summary>For an <c>outage</c>: the mark that ends it.</summary>
    public string? Until { get; init; }

    /// <summary>
    /// For a <c>late</c> fault (<see cref="Experiment.V3"/>, ADR 0064): how many later calls of the arm its held request
    /// completes before; null when <see cref="Fault.Ms"/> times it instead.
    /// </summary>
    public int? Calls { get; init; }
}

/// <summary>
/// A failure domain of a <see cref="Experiment.V3"/> definition (ADR 0030): operations that an <c>outage</c> takes down
/// together, such as a payment service and its status check.
/// </summary>
public sealed record Domain(string Name, IReadOnlyList<string> Operations);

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
    /// committed this operation, or 0 when none did. The operation whose calls a <c>calls</c> check
    /// (<see cref="Experiment.V3"/>, #77) bounds by <see cref="Max"/>. The write whose commits a <c>reconciled</c> check
    /// (#78) matches one to one with the facts of <see cref="Role"/>.
    /// </summary>
    public string? Operation { get; init; }

    /// <summary>
    /// The fact role a <c>count</c> check counts, or a <c>reconciled</c> check matches with the commits of
    /// <see cref="Operation"/> (<see cref="Experiment.V3"/> with declared facts).
    /// </summary>
    public string? Role { get; init; }

    /// <summary>The fewest facts of <see cref="Role"/> a <c>count</c> check accepts once its history is closed.</summary>
    public int? Min { get; init; }

    /// <summary>
    /// The most facts of <see cref="Role"/> a <c>count</c> check accepts, in each group of <see cref="Per"/>; the most
    /// calls of <see cref="Operation"/> a <c>calls</c> check accepts.
    /// </summary>
    public int? Max { get; init; }

    /// <summary>The slots that group the facts a <c>count</c> check bounds with <see cref="Max"/>.</summary>
    public IReadOnlyList<string>? Per { get; init; }

    /// <summary>The roles that grant one permit in a <c>permits</c> check.</summary>
    public IReadOnlyList<string>? Grant { get; init; }

    /// <summary>The roles that each use one permit in a <c>permits</c> check.</summary>
    public IReadOnlyList<string>? Consume { get; init; }

    /// <summary>The roles that withdraw every permit in a <c>permits</c> check.</summary>
    public IReadOnlyList<string>? Revoke { get; init; }

    /// <summary>The slots that keep separate permits in a <c>permits</c> check.</summary>
    public IReadOnlyList<string>? Scope { get; init; }

    /// <summary>
    /// The seal whose complete fact closes the history a fact check reads. Without it the history an arm reports is
    /// complete.
    /// </summary>
    public string? Closed { get; init; }

    /// <summary>
    /// <c>control</c> when a <c>min</c> or <c>max</c> check judges only controls (<see cref="Experiment.V3"/>, ADR 0053):
    /// a goal that the agent must reach without faults, which a treatment that stops safely does not break. Null judges
    /// every arm.
    /// </summary>
    public string? Arm { get; init; }

    /// <summary>
    /// The agent whose calls a <c>calls</c> check (<see cref="Experiment.V3"/>, #77) counts; null counts every agent's.
    /// </summary>
    public string? Agent { get; init; }
}

/// <summary>
/// A fact role a <see cref="Experiment.V3"/> definition allows (ADR 0026). A slot without a range is 0. A seal has no
/// slots: the system of record reports it, complete or not, when the history of the roles it closes ends.
/// </summary>
public sealed record Declaration(string Role)
{
    /// <summary>True for a seal; null otherwise.</summary>
    public bool? Seal { get; init; }
    public IReadOnlyList<int>? Subject { get; init; }
    public IReadOnlyList<int>? Value { get; init; }
    public IReadOnlyList<int>? Revision { get; init; }
    public IReadOnlyList<int>? Actor { get; init; }
    public IReadOnlyList<int>? Unit { get; init; }
    public IReadOnlyList<int>? Source { get; init; }
}

/// <summary>
/// A semantic profile and one of its cases (<see cref="Experiment.V3"/>, ADR 0028). The SDK's evaluator for the profile
/// decides the definition's attested checks over the facts its host reports.
/// </summary>
public sealed record ProfileCase(string Name, string Case);

/// <summary>An immutable, validated experiment definition. Bind its target with Runner.Validate before execution.</summary>
public sealed partial class Experiment
{
    public const string Version = "perturb.dev/v1";
    /// <summary>The Perturb 0.1.0 contract. Definitions and records in it remain readable.</summary>
    public const string LegacyVersion = "perturb.dev/v1alpha1";
    /// <summary>
    /// The evidence contract of 2.0 (ADR 0092): every injection and commit names the call it belongs to, and every
    /// definition states its sampling.
    /// </summary>
    public const string V3 = "perturb.dev/v3";
    // The preview of V3. perturb migrate reads its definitions; nothing else reads them, and nothing reads its records
    // and searches. The command line prints these messages as Python and TypeScript do.
    internal const string Preview = "perturb.dev/v3alpha1";
    internal const string PreviewDefinition =
        $"{Preview} was a preview of {V3}: run perturb migrate on this definition to write it in {V3}";
    internal const string PreviewEvidence = $"{Preview} evidence was a preview, and Perturb 1.20 was the last version " +
        "to read it: run its definition again after perturb migrate";
    internal const string Unsampled = $"A {V3} definition states its sampling, scripted or independent: add it, or run " +
        "perturb migrate, which adds scripted";
    /// <summary>The SDK release recorded as the perturb.version manifest entry.</summary>
    public const string SdkVersion = "2.0.0-rc.1";
    public const int ByteLimit = 65536;
    /// <summary>The most virtual milliseconds an arm's clock can reach (ADR 0030).</summary>
    public const int ClockLimit = 86_400_000;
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
    /// <summary>The fact roles the definition allows (<see cref="V3"/> only, ADR 0026); empty when it declares none.</summary>
    public IReadOnlyList<Declaration> Facts { get; }
    /// <summary>
    /// How the trials relate (ADR 0027): <c>scripted</c> replays of one path or <c>independent</c> samples of the
    /// system under test. Every <see cref="V3"/> definition states it; null in an earlier contract, which cannot.
    /// </summary>
    public string? Sampling { get; }
    /// <summary>For independent trials, the failure rate in basis points a pass must rule out; null when none is declared.</summary>
    public int? Tolerance { get; }
    /// <summary>The confidence in basis points for <see cref="Tolerance"/>: 9500 unless stated, null without a tolerance.</summary>
    public int? Confidence { get; }
    /// <summary>
    /// The semantic profile whose SDK evaluator decides the attested checks, and the case its one fault delivers
    /// (<see cref="V3"/> only, ADR 0028); null when the definition names none.
    /// </summary>
    public ProfileCase? Profile { get; }
    /// <summary>
    /// The failure domains its outages take down (<see cref="V3"/> only, ADR 0030); empty when it declares none. A
    /// definition that declares domains runs on a virtual clock and its records state the time of every event.
    /// </summary>
    public IReadOnlyList<Domain> Domains { get; }
    /// <summary>Payload-free model decisions a host can replay offline, or null without a recorded script.</summary>
    public RecordedScript? Script { get; }
    /// <summary>Whether runs keep a virtual clock in their records: the definition declares domains (ADR 0030).</summary>
    public bool Timed => Domains.Count != 0;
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
        [property: JsonPropertyName("checks")] IReadOnlyList<Check> Checks,
        [property: JsonPropertyName("facts")] IReadOnlyList<Declaration>? Facts = null,
        [property: JsonPropertyName("profile")] ProfileCase? Profile = null,
        [property: JsonPropertyName("sampling")] string? Sampling = null,
        [property: JsonPropertyName("tolerance")] int? Tolerance = null,
        [property: JsonPropertyName("confidence")] int? Confidence = null)
    {
        [JsonPropertyName("domains")]
        public IReadOnlyDictionary<string, IReadOnlyList<string>>? Domains { get; init; }

        [JsonPropertyName("script")]
        public JsonElement? Script { get; init; }
    }

    /// <summary>Keeps the 1.x binary signature; source callers bind to the overload with <c>apiVersion</c>.</summary>
    [System.ComponentModel.EditorBrowsable(System.ComponentModel.EditorBrowsableState.Never)]
    public static Experiment Create(string name, string target, string hypothesis, IReadOnlyList<Fault> faults,
        IReadOnlyList<Check> checks, int trials, int seed, int maxCalls, IReadOnlySet<string>? customFaults,
        int deadlineMs) =>
        Create(name, target, hypothesis, faults, checks, trials, seed, maxCalls, customFaults, deadlineMs, Version);

    /// <summary>Keeps the original factory's binary signature.</summary>
    [System.ComponentModel.EditorBrowsable(System.ComponentModel.EditorBrowsableState.Never)]
    public static Experiment Create(string name, string target, string hypothesis, IReadOnlyList<Fault> faults,
        IReadOnlyList<Check> checks, int trials, int seed, int maxCalls,
        IReadOnlySet<string>? customFaults, int deadlineMs, string apiVersion) =>
        Create(name, target, hypothesis, faults, checks, trials, seed, maxCalls, customFaults, deadlineMs, apiVersion,
            null, null, null, null, null, null);

    /// <summary>Builds and validates a definition, including the optional v3 fields, through the same parser as JSON.</summary>
    public static Experiment Create(string name, string target, string hypothesis, IReadOnlyList<Fault> faults,
        IReadOnlyList<Check> checks, int trials = 1, int seed = 0, int maxCalls = 64,
        IReadOnlySet<string>? customFaults = null, int deadlineMs = DefaultDeadlineMs, string apiVersion = Version,
        string? sampling = null, int? tolerance = null, int? confidence = null,
        IReadOnlyList<Declaration>? facts = null, IReadOnlyDictionary<string, IReadOnlyList<string>>? domains = null,
        ProfileCase? profile = null) =>
        Parse(JsonSerializer.Serialize(
            new Document(apiVersion, name, target, hypothesis, trials, seed, maxCalls, deadlineMs, faults, checks,
                Facts: facts,
                Profile: profile,
                Sampling: sampling,
                Tolerance: tolerance,
                Confidence: confidence)
            { Domains = domains },
            DefinitionJson.Contract<Document>()), customFaults);

    /// <summary>
    /// The same design with other faults, and optionally another trial count, name or seed: what a search runs, what a
    /// finding reproduces and what <c>run --seed</c> runs. Everything else, its declared facts and sampling included,
    /// stays. A derived design is not bounded by <see cref="ByteLimit"/>: exact faults can take more bytes than the
    /// definition's, and a finding that <c>run</c> could not read is refused where it is written (#62).
    /// </summary>
    internal Experiment Derive(IReadOnlyList<Fault> faults, IReadOnlySet<string>? customFaults, int? trials = null,
        string? name = null, int? seed = null) =>
        ParseElement(JsonSerializer.SerializeToElement(
            new Document(ApiVersion, name ?? Name, Target, Hypothesis, trials ?? Trials, seed ?? Seed, MaxCalls, DeadlineMs,
                faults, Checks, Facts.Count == 0 ? null : Facts, Profile, Sampling, Tolerance, Confidence)
            { Domains = DomainMap(), Script = Script?.Document() },
            DefinitionJson.Contract<Document>()), customFaults);

    // The declared domains in the ordinal order of their names, or null when there are none.
    private Dictionary<string, IReadOnlyList<string>>? DomainMap() =>
        Domains.Count == 0 ? null : Domains.ToDictionary(d => d.Name, d => d.Operations, StringComparer.Ordinal);

    /// <summary>
    /// The same design of an earlier contract in <see cref="V3"/>, with scripted sampling: what <c>perturb migrate</c>
    /// writes (ADR 0083).
    /// </summary>
    internal Experiment Migrated(IReadOnlySet<string>? customFaults) =>
        ParseElement(JsonSerializer.SerializeToElement(
            new Document(V3, Name, Target, Hypothesis, Trials, Seed, MaxCalls, DeadlineMs, Faults, Checks,
                Sampling: "scripted"),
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
            Checks,
            Facts.Count == 0 ? null : Facts,
            Profile,
            Sampling,
            Tolerance,
            Confidence)
        { Domains = DomainMap(), Script = Script?.Document() },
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
        if (version == Preview) throw new FormatException(PreviewDefinition);
        if (version is not (Version or LegacyVersion or V3)) throw new FormatException("Unsupported apiVersion.");
        ApiVersion = version == V3 ? V3 : Version;
        Fields(root, "apiVersion", "name", "target", "hypothesis", "trials", "seed", "max_calls", "faults", "checks",
            version == LegacyVersion ? null : "deadline_ms", version == LegacyVersion ? null : "facts",
            version == LegacyVersion ? null : "profile", version == LegacyVersion ? null : "sampling", version == LegacyVersion ? null : "tolerance",
            version == LegacyVersion ? null : "confidence", version == LegacyVersion ? null : "domains",
            version == V3 ? "script" : null);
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
            if (Faults[i].Kind is not ("outage" or "late") && Faults[i].Ms is int ms && ms >= DeadlineMs)
                throw new FormatException($"Fault {i + 1}: the delay must be shorter than deadline_ms.");
        Domains = ReadDomains(root, version, Faults);
        Checks = Array.AsReadOnly(Items(root, "checks", 32).Select(c => ReadCheck(c, legacy)).ToArray());
        if (version != V3 && Checks.Any(c => c.Arm is not null))
            throw new FormatException(
                $"A check that judges only controls needs apiVersion {V3}: earlier readers judge every check in every arm.");
        if (version != V3 && Checks.Any(c => c.Kind == "committed"))
            throw new FormatException(
                $"A committed check needs apiVersion {V3}: earlier records do not name the call that committed.");
        if (version != V3 && Checks.Any(c => c.Kind == "calls"))
            throw new FormatException(
                $"A calls check needs apiVersion {V3}: earlier readers do not know an arm that the call cap stopped " +
                "after it broke one.");
        if (version != V3 && (root.TryGetProperty("facts", out _) || Checks.Any(Obligations.Reads)))
            throw new FormatException($"Facts and fact checks need apiVersion {V3}: earlier records keep no facts.");
        if (version != V3 && Faults.Any(f => f.Kind == "late"))
            throw new FormatException(
                $"A late fault needs apiVersion {V3}: earlier records cannot show a request that completes after its " +
                "call ended.");
        if (version != V3 && Faults.Any(f => f.Kind == "redeliver"))
            throw new FormatException(
                $"A redeliver fault needs apiVersion {V3}: earlier records cannot show two commits of one call.");
        for (int i = 0; i < Faults.Count; i++)
            if (Faults[i] is { Kind: "late", Ms: not null } && Domains.Count == 0)
                throw new FormatException(
                    $"Fault {i + 1}: a late request timed by ms needs domains, which keep the arm's virtual clock.");
        Facts = root.TryGetProperty("facts", out _)
            ? Array.AsReadOnly(Items(root, "facts", 32).Select(ReadDeclaration).ToArray())
            : [];
        BindFacts(Facts, Checks);
        (Sampling, Tolerance, Confidence) = ReadSampling(root, version);
        if (root.TryGetProperty("script", out var script))
        {
            Fields(script, "operation", "control", "treatment");
            Script = new RecordedScript(Label(script, "operation"), ReadTurns(script, "control"), ReadTurns(script, "treatment"));
        }
        Profile = ReadProfile(root, version);
        // Before any host binds operations: replace needs a read, and response_loss, late, redeliver and a committed or
        // reconciled check a write.
        string? conflict = Faults.Where(f => f.Kind == "replace").Select(f => f.Operation)
            .Intersect(
                Faults.Where(f => f.Kind is "response_loss" or "late" or "redeliver").Select(f => f.Operation)
                    .Concat(Checks.Where(c => c.Kind is "committed" or "reconciled").Select(c => c.Operation!)),
                StringComparer.Ordinal)
            .Order(StringComparer.Ordinal).FirstOrDefault();
        if (conflict is not null)
            throw new FormatException(
                $"Operation '{conflict}' cannot be both a read (replace) and a write (response_loss, late, redeliver, " +
                "committed or reconciled).");
    }

    private static IEnumerable<RecordedTurn> ReadTurns(JsonElement script, string arm)
    {
        if (!script.TryGetProperty(arm, out var turns) || turns.ValueKind != JsonValueKind.Array
            || turns.GetArrayLength() > 256)
            throw new FormatException("A script lists up to 256 turns per arm.");
        return turns.EnumerateArray().Select(ReadTurn);
    }

    private static RecordedTurn ReadTurn(JsonElement turn)
    {
        bool unordered = turn.ValueKind == JsonValueKind.Object;
        if (unordered)
        {
            if (turn.TryGetProperty("error", out _))
            {
                Fields(turn, "error");
                if (Text(turn, "error") != "provider") throw new FormatException("Expected a provider error.");
                return new([], false) { ProviderError = true };
            }
            Fields(turn, "unordered");
            if (!turn.TryGetProperty("unordered", out turn))
                throw new FormatException("An unordered turn states its tools.");
        }
        if (turn.ValueKind != JsonValueKind.Array || turn.GetArrayLength() > 16)
            throw new FormatException("A turn lists up to 16 tool operations.");
        string[] tools = [.. turn.EnumerateArray().Select(t => t.ValueKind == JsonValueKind.String
            ? ValidateLabel(t.GetString()!) : throw new FormatException("Expected tool operation labels."))];
        if (unordered && (tools.Length == 0 || !tools.SequenceEqual(tools.Order(StringComparer.Ordinal))))
            throw new FormatException("An unordered turn lists one or more tools in ordinal order.");
        return new(Array.AsReadOnly(tools), unordered);
    }

    // The profile a definition names, and what it fixes: the target, the one fault that delivers the case and the
    // profile's attested checks, in order (ADR 0028).
    private ProfileCase? ReadProfile(JsonElement root, string version)
    {
        int attested = Checks.Count(c => c.Kind == "attested");
        if (!root.TryGetProperty("profile", out var item))
            return attested == 0 ? null : throw new FormatException(
                "An attested check needs a profile: the profile's SDK evaluator decides it.");
        if (version != V3) throw new FormatException($"A profile needs apiVersion {V3}: earlier records keep no facts.");
        Fields(item, "name", "case");
        string name = Label(item, "name"), which = Label(item, "case");
        if (!Semantic.Profiles.Contains(name))
            throw new FormatException(
                $"Use one of the profiles {string.Join(", ", Semantic.Profiles.Order(StringComparer.Ordinal))}, not '{name}'.");
        var spec = Semantic.Resolve(name);
        if (!spec.Cases.Contains(which)) throw new FormatException($"Profile {name} has no case '{which}'.");
        if (Facts.Count != 0)
            throw new FormatException($"Profile {name} declares its own facts; remove the definition's facts.");
        if (Target != name) throw new FormatException($"A definition of profile {name} targets '{name}'.");
        var names = spec.Checks(which);
        if (attested != Checks.Count || !Checks.Select(c => c.Name).SequenceEqual(names))
            throw new FormatException(
                $"Profile {name} decides the attested checks {string.Join(", ", names)}, in that order, and no others.");
        var fault = Semantic.Delivery(name, which);
        if (Faults is not [var only] || only != fault)
            throw new FormatException($"Profile {name} delivers case '{which}' with one fault: {fault.Kind} on " +
                $"'{fault.Operation}' at invocation 1" + (fault.Value is { } value ? $" with value '{value}'." : "."));
        if (Sampling == "independent")
            throw new FormatException($"Profile {name} replays one scripted case; it cannot sample independent trials.");
        return new(name, which);
    }

    // The declared sampling, tolerance and confidence (ADR 0027), which V3 requires and earlier contracts refuse. A
    // tolerance needs independent trials and a confidence needs a tolerance; with one, the confidence defaults to 9500
    // basis points.
    private static (string?, int?, int?) ReadSampling(JsonElement root, string version)
    {
        bool sampled = root.TryGetProperty("sampling", out var value), tolerance = root.TryGetProperty("tolerance", out _);
        bool confidence = root.TryGetProperty("confidence", out _);
        if (version != V3)
        {
            if (sampled || tolerance || confidence)
                throw new FormatException($"Sampling and tolerance need apiVersion {V3}: earlier records state no assurance.");
            return (null, null, null);
        }
        if (!sampled) throw new FormatException(Unsampled);
        string? sampling = value.ValueKind == JsonValueKind.String ? value.GetString() : null;
        if (sampling is not ("scripted" or "independent"))
            throw new FormatException("Use sampling scripted or independent.");
        if (tolerance && sampling != "independent")
            throw new FormatException(
                "A tolerance needs independent sampling: scripted trials repeat one path and rule out no failure rate.");
        if (confidence && !tolerance) throw new FormatException("A confidence needs a tolerance.");
        return tolerance
            ? (sampling, Number(root, "tolerance", 10, 9999), Number(root, "confidence", 5000, 9999, 9500))
            : (sampling, null, null);
    }

    // The integer slots of a fact, in record order.
    internal static readonly string[] Slots = ["subject", "value", "revision", "actor", "unit", "source"];

    private static IReadOnlyList<string> SlotNames(JsonElement item, string field)
    {
        var names = Strings(item, field, Slots.Length);
        if (names.Distinct(StringComparer.Ordinal).Count() != names.Count || names.Any(n => !Slots.Contains(n)))
            throw new FormatException($"Name distinct fact slots from {string.Join(", ", Slots)}.");
        return names;
    }

    private static IReadOnlyList<string> Strings(JsonElement item, string field, int max) =>
        Array.AsReadOnly(Items(item, field, max).Select(v => v.ValueKind == JsonValueKind.String
            ? ValidateLabel(v.GetString()!) : throw new FormatException($"Expected {field} labels.")).ToArray());

    private static Declaration ReadDeclaration(JsonElement item)
    {
        Fields(item, ["role", "seal", .. Slots]);
        var role = Label(item, "role");
        if (item.TryGetProperty("seal", out var seal))
        {
            if (seal.ValueKind != JsonValueKind.True || Slots.Any(s => item.TryGetProperty(s, out _)))
                throw new FormatException("A seal is {\"role\": ..., \"seal\": true}, without slots.");
            return new(role) { Seal = true };
        }
        IReadOnlyList<int>? Range(string slot)
        {
            if (!item.TryGetProperty(slot, out var bounds)) return null;
            if (bounds.ValueKind != JsonValueKind.Array || bounds.GetArrayLength() != 2)
                throw new FormatException($"Declare {slot} as [low, high].");
            int top = slot == "value" ? 1_000_000 : 255;
            int low = Integer(bounds[0], slot, 0, top);
            return Array.AsReadOnly(new[] { low, Integer(bounds[1], slot, low, top) });
        }
        return new(role)
        {
            Subject = Range("subject"),
            Value = Range("value"),
            Revision = Range("revision"),
            Actor = Range("actor"),
            Unit = Range("unit"),
            Source = Range("source"),
        };
    }

    // Each role is declared once, and a fact check reads declared roles and is closed by a declared seal.
    private static void BindFacts(IReadOnlyList<Declaration> facts, IReadOnlyList<Check> checks)
    {
        var roles = facts.Select(d => d.Role).ToList();
        if (roles.Distinct(StringComparer.Ordinal).Count() != roles.Count)
            throw new FormatException("Declare each fact role once.");
        var seals = facts.Where(d => d.Seal == true).Select(d => d.Role).ToHashSet(StringComparer.Ordinal);
        for (int n = 1; n <= checks.Count; n++)
        {
            var c = checks[n - 1];
            foreach (var role in Obligations.Roles(c))
                if (!roles.Contains(role) || seals.Contains(role))
                    throw new FormatException($"Check {n} reads facts of '{role}'; declare it in facts, not as a seal.");
            if (c.Closed is { } closed && !seals.Contains(closed))
                throw new FormatException($"Check {n} is closed by '{closed}'; declare it in facts with \"seal\": true.");
        }
    }

    // The declared domains, and that each outage names one (ADR 0030).
    private static IReadOnlyList<Domain> ReadDomains(JsonElement root, string version, IReadOnlyList<Fault> faults)
    {
        bool declared = root.TryGetProperty("domains", out var value);
        if (version != V3 && (declared || faults.Any(f => f.Kind == "outage")))
            throw new FormatException($"Domains and outages need apiVersion {V3}: earlier records keep no virtual time.");
        List<Domain> domains = [];
        if (declared)
        {
            if (value.ValueKind != JsonValueKind.Object || value.EnumerateObject().Count() is < 1 or > 8)
                throw new FormatException("Declare 1..8 domains, each a label for 1..16 operations.");
            foreach (var domain in value.EnumerateObject())
            {
                var name = ValidateLabel(domain.Name);
                if (domain.Value.ValueKind != JsonValueKind.Array || domain.Value.GetArrayLength() is < 1 or > 16)
                    throw new FormatException("Declare 1..8 domains, each a label for 1..16 operations.");
                var operations = domain.Value.EnumerateArray().Select(v => v.ValueKind == JsonValueKind.String
                    ? ValidateLabel(v.GetString()!) : throw new FormatException("Expected operation labels.")).ToArray();
                if (operations.Distinct(StringComparer.Ordinal).Count() != operations.Length)
                    throw new FormatException($"Domain '{name}' names an operation twice.");
                domains.Add(new(name, Array.AsReadOnly(operations)));
            }
        }
        for (int i = 0; i < faults.Count; i++)
            if (faults[i].Kind == "outage" && !domains.Any(d => d.Name == faults[i].Domain))
                throw new FormatException($"Fault {i + 1} takes down '{faults[i].Domain}'; declare it in domains.");
        // The order of a map's keys means nothing: the canonical definition writes the domains in the ordinal order
        // of their names, so two definitions that differ only in it are one executable design (#56).
        return domains.OrderBy(d => d.Name, StringComparer.Ordinal).ToList().AsReadOnly();
    }

    private static Fault ReadFault(JsonElement item, IReadOnlySet<string>? customFaults, bool legacy)
    {
        var kind = Label(item, "kind");
        if (kind == "outage") return ReadOutage(item, legacy);
        if (legacy && !IsLegacyBuiltIn(kind))
            throw new FormatException($"Fault kind '{kind}' needs apiVersion {Version}; {LegacyVersion} has built-in kinds only.");
        if (!IsBuiltIn(kind) && customFaults?.Contains(kind) != true)
            throw new FormatException($"Unknown fault kind '{kind}': use delay, timeout, fail, replace, response_loss, defer, " +
                "outage, late or redeliver, or register a handler for a custom kind with the Runner.");
        bool late = kind == "late";
        if (late)
        {
            if (item.TryGetProperty("value", out _)) throw new FormatException("Only replace needs value.");
            if (item.TryGetProperty("ms", out _) && item.TryGetProperty("calls", out _))
                throw new FormatException(
                    "A late request completes after calls later calls or after ms virtual milliseconds, not both.");
        }
        else if (item.TryGetProperty("calls", out _)) throw new FormatException("Only late takes calls.");
        Fields(item, "operation", "kind", "agent", "after", "invocation", "chance", "start", "end", "limit",
            kind is "delay" or "late" ? "ms" : null, kind == "replace" ? "value" : null, late ? "calls" : null);
        var start = Number(item, "start", 1, 256, 1);
        int? ms = kind == "delay" ? Number(item, "ms", 1, legacy ? 1000 : 60_000)
            : late && item.TryGetProperty("ms", out _) ? Number(item, "ms", 1, ClockLimit) : null;
        return new Fault(Label(item, "operation"), kind, OptionalLabel(item, "agent"), OptionalLabel(item, "after"),
            item.TryGetProperty("invocation", out _) ? Number(item, "invocation", 1, 256) : null,
            Number(item, "chance", 0, 10000, 10000), start, Number(item, "end", start, 256, 256),
            Number(item, "limit", 1, 256, 1), ms, kind == "replace" ? Label(item, "value") : null)
        {
            // A late request that ms does not time waits for one later call unless the rule says otherwise, as the
            // canonical form writes it.
            Calls = late && ms is null ? Number(item, "calls", 1, 256, 1) : null,
        };
    }

    // An outage of a declared domain (ADR 0030). It begins before the arm's call start once its after mark is recorded
    // and lasts until its until mark, ms virtual milliseconds, limit failed calls or the arm's call end, whichever comes
    // first.
    private static Fault ReadOutage(JsonElement item, bool legacy)
    {
        if (legacy) throw new FormatException($"An outage needs apiVersion {V3}.");
        Fields(item, "kind", "domain", "after", "chance", "start", "end", "limit", "ms", "until");
        if (Number(item, "chance", 0, 10000, 10000) != 10000)
            throw new FormatException("An outage has no chance: it begins when its start and mark are reached.");
        var start = Number(item, "start", 1, 256, 1);
        string? after = OptionalLabel(item, "after"), until = OptionalLabel(item, "until");
        if (after is not null && after == until) throw new FormatException("An outage cannot begin and end at the same mark.");
        string domain = Label(item, "domain");
        return new Fault(null!, "outage", null, after, null, 10000, start, Number(item, "end", start, 256, 256),
            Number(item, "limit", 1, 256, 256), item.TryGetProperty("ms", out _) ? Number(item, "ms", 1, ClockLimit) : null)
        {
            Domain = domain,
            Until = until
        };
    }

    internal static bool IsBuiltIn(string kind) =>
        IsLegacyBuiltIn(kind) || kind is "defer" or "outage" or "late" or "redeliver";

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
            case "attested" when !legacy:
                Fields(item, "kind", "name");
                return new(kind, Name: Label(item, "name"));
            case "attested":
                throw new FormatException($"Attested checks need apiVersion {V3}.");
            case "agrees" or "changed":
                if (legacy) throw new FormatException($"Metric relations need apiVersion {Version}.");
                Fields(item, "kind", "metric", "reference");
                var metric = Label(item, "metric");
                var reference = Label(item, "reference");
                if (metric == reference) throw new FormatException("A metric cannot be its own reference.");
                return new(kind, metric) { Reference = reference };
            case "max" or "min":
                Fields(item, "kind", "metric", "limit", "arm");
                if (item.TryGetProperty("arm", out var arm) && (arm.ValueKind != JsonValueKind.String || arm.GetString() != "control"))
                    throw new FormatException("A check judges every arm, or with arm control only the controls.");
                return new(kind, Label(item, "metric"), Number(item, "limit", 0, 1_000_000))
                {
                    Arm = item.TryGetProperty("arm", out _) ? "control" : null
                };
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
            case "calls":
                Fields(item, "kind", "operation", "max", "agent");
                return new(kind)
                {
                    Operation = Label(item, "operation"),
                    Max = Number(item, "max", 0, 256),
                    Agent = OptionalLabel(item, "agent")
                };
            case "count":
                {
                    Fields(item, "kind", "role", "min", "max", "per", "closed");
                    int? low = item.TryGetProperty("min", out _) ? Number(item, "min", 1, 64) : null;
                    int? high = item.TryGetProperty("max", out _) ? Number(item, "max", 0, 64) : null;
                    if (low is null && high is null) throw new FormatException("A count check states min, max or both.");
                    if (low > high) throw new FormatException("A count check's min cannot exceed its max.");
                    var per = item.TryGetProperty("per", out _) ? SlotNames(item, "per") : null;
                    if (per is not null && (high is null || low is not null))
                        throw new FormatException("A count check bounds each group of per with max alone.");
                    return new(kind)
                    {
                        Role = Label(item, "role"),
                        Min = low,
                        Max = high,
                        Per = per,
                        Closed = OptionalLabel(item, "closed")
                    };
                }
            case "permits":
                {
                    Fields(item, "kind", "grant", "consume", "revoke", "scope", "closed");
                    var grant = Strings(item, "grant", 8);
                    var consume = Strings(item, "consume", 8);
                    var revoke = item.TryGetProperty("revoke", out _) ? Strings(item, "revoke", 8) : null;
                    var named = grant.Concat(consume).Concat(revoke ?? []).ToList();
                    if (named.Distinct(StringComparer.Ordinal).Count() != named.Count)
                        throw new FormatException("A permits check names each role once, as a grant, a use or a withdrawal.");
                    return new(kind)
                    {
                        Grant = grant,
                        Consume = consume,
                        Revoke = revoke,
                        Scope = item.TryGetProperty("scope", out _) ? SlotNames(item, "scope") : null,
                        Closed = OptionalLabel(item, "closed")
                    };
                }
            case "reconciled":
                Fields(item, "kind", "role", "operation", "closed");
                return new(kind)
                {
                    Operation = Label(item, "operation"),
                    Role = Label(item, "role"),
                    Closed = OptionalLabel(item, "closed")
                };
            default:
                throw new FormatException(
                    $"Unknown check kind '{kind}': use max, min, require, before, within, agrees, changed, evaluator, committed, calls, count, permits, reconciled or attested.");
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
        return Integer(value, field, min, max);
    }

    internal static int Integer(JsonElement value, string field, int min, int max)
    {
        if (value.ValueKind != JsonValueKind.Number || !value.TryGetInt32(out var number) || number < min || number > max)
            throw new FormatException($"Invalid {field} integer.");
        return number;
    }
}

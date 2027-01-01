using System.Collections.Frozen;
using System.Collections.ObjectModel;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Perturb;

public sealed record Result(int Trial, string Arm, string Outcome, IReadOnlyList<string> Issues,
    IReadOnlyDictionary<string, int> Metrics, IReadOnlyList<TraceEvent> Events)
{
    /// <summary>
    /// The exception behind an Infrastructure Error or an unhandled fault, for the calling test only. Records never
    /// contain it, because its message can hold customer data.
    /// </summary>
    [JsonIgnore]
    public Exception? Error { get; init; }

    /// <summary>
    /// The facts the host reported in the arm (<see cref="Experiment.V3"/> with declared facts, ADR 0026). An arm that
    /// ended without a decision keeps none, as it keeps no metrics.
    /// </summary>
    [JsonIgnore]
    public IReadOnlyList<Fact> Facts { get; init; } = [];

    /// <summary>One decision for each fact check, in check order; none for an arm that ended without a decision.</summary>
    [JsonIgnore]
    public IReadOnlyList<Decision> Decisions { get; init; } = [];

    // Whether the design declares facts: then the record states both lists for every row, even when empty.
    [JsonIgnore]
    internal bool Declared { get; init; }

    [JsonInclude, JsonPropertyName("facts"), JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    internal IReadOnlyList<Fact>? FactsDocument => Declared ? Facts : null;

    [JsonInclude, JsonPropertyName("decisions"), JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    internal IReadOnlyList<Obligations.Stated>? DecisionsDocument =>
        Declared ? [.. Decisions.Select(Obligations.Stated.Of)] : null;
}

public sealed partial record Run(string ApiVersion, string Name, string Target, string Variant,
    IReadOnlyList<Result> Results, JsonElement Design)
{
    /// <summary>The most a reader reads of a record: all of it for an <see cref="Experiment.V3"/> record or exploration,
    /// <see cref="V1ByteLimit"/> for a v1 or v1alpha1 record (#74).</summary>
    public const int ByteLimit = 128 * 1024 * 1024;

    /// <summary>The most a reader takes of a v1 or v1alpha1 record, whose densest form has fewer values per event.</summary>
    public const int V1ByteLimit = 96 * 1024 * 1024;

    /// <summary>Provenance: automatic perturb.* entries followed by host entries. Legacy records have none.</summary>
    [JsonIgnore]
    public IReadOnlyDictionary<string, string> Manifest { get; init; } = FrozenDictionary<string, string>.Empty;

    [JsonInclude, JsonPropertyName("manifest"), JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    internal IReadOnlyDictionary<string, string>? Document => ApiVersion == Experiment.LegacyVersion ? null : Manifest;

    /// <summary>
    /// What the host registered (ADR 0052), stated by <see cref="Experiment.V3"/> records only; a declaration, not
    /// evidence. Runs with the same evidence are equal whatever they registered.
    /// </summary>
    [JsonIgnore]
    public Registered? Registered { get; init; }

    [JsonInclude, JsonPropertyName("registered"), JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    internal Registrations? RegisteredDocument => ApiVersion != Experiment.V3 ? null
        : (Registered ?? throw new InvalidOperationException($"A {Experiment.V3} record states what the host registered."))
            .Document();

    /// <summary>
    /// The run's result in one word, as run.json states it: <c>passed</c> when every planned arm passed,
    /// <c>violation</c> when an arm is Failed (a check was violated or an injected signal went unhandled), and
    /// <c>incomplete</c> when the run did not pass for any other reason. They match <see cref="ExitCode"/> 0, 1 and 3.
    /// For a definition that declares independent sampling it is the verdict of <see cref="Assurance"/>, so too few
    /// evaluable treatments for the tolerance are <c>incomplete</c>.
    /// </summary>
    [JsonIgnore]
    public string Verdict => Assurance?.Verdict ?? Arms;

    // Legacy records keep their original shape, which had no verdict.
    [JsonInclude, JsonPropertyName("verdict"), JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    internal string? VerdictDocument => ApiVersion == Experiment.LegacyVersion ? null : Verdict;

    /// <summary>
    /// For a definition that declares independent sampling (ADR 0027), the failure rate its evaluable treatments rule
    /// out; null otherwise. It is <c>passed</c> only when every planned arm passed and at least <c>Required</c>
    /// treatments were evaluated, and <c>incomplete</c> with reason <c>no_tolerance</c> when the definition states no
    /// tolerance.
    /// </summary>
    [JsonIgnore]
    public Assurance? Assurance
    {
        get
        {
            if (Sampling != "independent") return null;
            var evaluated = Results.Where(r => Statistics.Evaluable(this, r)).ToArray();
            return Perturb.Assurance.Evaluate(Tolerance, Confidence, Design.GetProperty("trials").GetInt32(),
                evaluated.Length, evaluated.Count(r => r.Outcome == "Failed"), null, Arms);
        }
    }

    [JsonInclude, JsonPropertyName("assurance"), JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    internal Assurance? AssuranceDocument => Assurance;

    // What the arms decided, before any declared tolerance.
    internal string Arms => Complete ? "passed" : Results.Any(r => r.Outcome == "Failed") ? "violation" : "incomplete";

    internal string? Sampling => Design.TryGetProperty("sampling", out var value) ? value.GetString() : null;

    internal int? Tolerance => Design.TryGetProperty("tolerance", out var value) ? value.GetInt32() : null;

    internal int? Confidence => Design.TryGetProperty("confidence", out var value) ? value.GetInt32() : null;

    /// <summary>Runs with the same evidence are equal. Provenance differs by SDK and host, so the manifest is ignored.</summary>
    public bool Equals(Run? other) => ReferenceEquals(this, other) || other is not null
        && ApiVersion == other.ApiVersion && Name == other.Name && Target == other.Target && Variant == other.Variant
        && JsonElement.DeepEquals(Design, other.Design) && Results.SequenceEqual(other.Results, Evidence.Instance);

    public override int GetHashCode() => HashCode.Combine(ApiVersion, Name, Target, Variant, Results.Count);

    private sealed class Evidence : IEqualityComparer<Result>
    {
        public static readonly Evidence Instance = new();

        public bool Equals(Result? x, Result? y) => ReferenceEquals(x, y) || x is not null && y is not null
            && x.Trial == y.Trial && x.Arm == y.Arm && x.Outcome == y.Outcome && x.Issues.SequenceEqual(y.Issues)
            && x.Metrics.Count == y.Metrics.Count
            && x.Metrics.All(m => y.Metrics.TryGetValue(m.Key, out int value) && value == m.Value)
            && x.Events.SequenceEqual(y.Events) && x.Facts.SequenceEqual(y.Facts) && x.Decisions.SequenceEqual(y.Decisions);

        public int GetHashCode(Result obj) => HashCode.Combine(obj.Trial, obj.Arm, obj.Outcome);
    }

    // Deserialize only contract members; [JsonIgnore] alone accepts silently supplied fields like error or verdict.
    // 1.0.0 wrote v1 records without the derived verdict, so it is optional for readers. A row states facts and
    // decisions exactly when its design declares facts, which only the reader of the design can tell.
    internal sealed record Row(int Trial, string Arm, string Outcome, IReadOnlyList<string> Issues,
        IReadOnlyDictionary<string, int> Metrics, IReadOnlyList<TraceEvent> Events, JsonElement Facts = default,
        JsonElement Decisions = default);

    internal sealed record Record(string ApiVersion, string Name, string Target, string Variant,
        IReadOnlyList<Row> Results, JsonElement Design, JsonElement Manifest = default, JsonElement Verdict = default,
        JsonElement Assurance = default, JsonElement Registered = default);

    [JsonIgnore]
    public bool Passed => Verdict == "passed";

    // Every planned arm passed, in order, and every treatment injected.
    private bool Complete => Results.Count > 0 && Results.Count == 2 * Design.GetProperty("trials").GetInt32() &&
        Results.Select((r, i) => r.Outcome == "Passed" && r.Trial == i / 2 + 1 &&
            (i % 2 == 0 || r.Events.Any(e => e.Kind == "inject")) &&
            r.Arm == (i % 2 == 0 ? "control" : "treatment")).All(valid => valid);

    internal static readonly JsonSerializerOptions Json = new JsonSerializerOptions
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        AllowDuplicateProperties = false,
        RespectRequiredConstructorParameters = true,
        RespectNullableAnnotations = true,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        MaxDepth = 16
    }.Generated();

    /// <summary>
    /// The record as run.json holds it: compact JSON with the fields in the order and the numbers in the form the Python
    /// SDK writes, so that the three command lines write the same bytes (ADR 0046). An <see cref="Experiment.V3"/> record
    /// is in the canonical encoding (ADR 0080).
    /// </summary>
    public string ToJson()
    {
        string json = JsonSerializer.Serialize(this, Json.Contract<Run>());
        return ApiVersion == Experiment.V3 ? CanonicalJson.Write(json)
            : PythonJson.Write(json, PythonJson.Layout.Compact, Order);
    }

    private static readonly string[] RecordFields =
        ["apiVersion", "name", "target", "variant", "results", "design", "registered", "verdict", "assurance", "manifest"];

    // The order of Python's definition(): its fields, then apiVersion, then the declarations that came later.
    private static readonly string[] DesignFields =
    [
        "name", "target", "hypothesis", "faults", "checks", "facts", "trials", "seed", "max_calls", "deadline_ms",
        "apiVersion", "profile", "sampling", "tolerance", "confidence", "domains", "script"
    ];

    internal static string[]? Order(string path) => path switch { "" => RecordFields, "design" => DesignFields, _ => null };

    /// <summary>The CLI exit code: 0 passed, 1 an arm is Failed, 3 the run did not pass for another reason.</summary>
    [JsonIgnore]
    public int ExitCode => Verdict switch { "passed" => 0, "violation" => 1, _ => 3 };

    /// <summary>Throws <see cref="InvalidOperationException"/> listing every arm that did not pass and its cause.</summary>
    public void AssertPassed()
    {
        if (Passed) return;
        var lines = new List<string> { $"{Name} ({Variant}) did not pass:" };
        foreach (var r in Results.Where(r => r.Outcome != "Passed"))
            lines.Add($"  trial {r.Trial} {r.Arm}: {r.Outcome} [{string.Join(", ", r.Issues)}]" +
                (r.Error is { } error ? $" caused by {Authored.Cause(error)}" : ""));
        int planned = 2 * Design.GetProperty("trials").GetInt32();
        if (Results.Count < planned)
            lines.Add($"  {Results.Count} of {planned} arms ran; a failed control skips its treatment and a terminal outcome ends the run");
        if (Assurance is { } assurance) lines.Add($"  {assurance.Text()}");
        throw new InvalidOperationException(string.Join(Environment.NewLine, lines));
    }

    /// <summary>The recorded design as an experiment, accepting the custom kinds it names.</summary>
    internal Experiment Plan() => Experiment.ParseElement(Design,
        Design.GetProperty("faults").EnumerateArray().Select(f => f.GetProperty("kind").GetString()!)
            .ToHashSet(StringComparer.Ordinal));

    /// <summary>The design as the current contract states it, so a legacy record compares with its migration.</summary>
    internal JsonElement ExecutableDesign() => Plan().Definition();

    // Reject input with more JSON containers or values than any valid record has, before decoding:
    // a small file of empty objects would otherwise allocate GBs during deserialization.
    private static void WithinStructure(ReadOnlySpan<byte> utf8)
    {
        const int rows = 200, events = 2048, text = 40 * 128;
        // Declared facts (ADR 0026): 32 declarations with six ranges each, four role lists in each of 32 checks, and per
        // row 64 facts of 10 fields and 32 decisions of at most 4.
        const int declared = 32 * 6 + 32 * 4, facts = 64, decisions = 32;
        const int maxObjects = 64 + 32 + text + rows * (events + 2 + facts + decisions);
        const int maxArrays = 64 + declared + text + rows * 4;
        // Per row: 9 per event (8 between the fields of a timed v3 injection, 1 after it), then fields, issues
        // and metrics, and 10 per fact and 4 per decision.
        const int maxValues = 8192 + 32 * 64 + text + rows * (events * 9 + 322 + facts * 10 + decisions * 4);
        if (utf8.Count((byte)'{') > maxObjects || utf8.Count((byte)'[') > maxArrays || utf8.Count((byte)',') > maxValues)
            throw new FormatException("Record has more entries than a valid record can have.");
    }

    // Refuse evidence of the preview of V3, which no later version reads (ADR 0092), before anything else it states. A
    // file this cannot read states no version; the reader that follows says why.
    private static void RefusePreview(ReadOnlySpan<byte> utf8)
    {
        var reader = new Utf8JsonReader(utf8, new JsonReaderOptions { MaxDepth = 16 });
        try
        {
            if (!reader.Read() || reader.TokenType != JsonTokenType.StartObject) return;
            while (reader.Read() && reader.TokenType == JsonTokenType.PropertyName)
            {
                bool version = reader.ValueTextEquals("apiVersion"u8);
                reader.Read();
                if (version && reader.TokenType == JsonTokenType.String && reader.ValueTextEquals(Experiment.Preview))
                    throw new FormatException(Experiment.PreviewEvidence);
                if (version) return;
                reader.Skip();
            }
        }
        catch (JsonException) { }
    }

    public static Run Parse(ReadOnlySpan<byte> utf8)
    {
        if (utf8.Length > ByteLimit) throw new FormatException("Run exceeds 128 MiB.");
        WithinStructure(utf8);
        RefusePreview(utf8);
        var run = JsonSerializer.Deserialize(utf8, Json.Contract<Record>()) ?? throw new FormatException("Expected a run.");
        if (utf8.Length > V1ByteLimit && run.ApiVersion != Experiment.V3)
            throw new FormatException($"Only a {Experiment.V3} run may exceed 96 MiB.");
        return FromRecord(run);
    }

    // With controls, a record of control arms only, as an exploration's baseline holds (#54). An exploration's rows
    // pass the registrations it read and fitted to its design.
    internal static Run FromRecord(Record run, bool controls = false, Registered? given = null)
    {
        if (run.ApiVersion is not (Experiment.Version or Experiment.LegacyVersion or Experiment.V3)
            || run.Results.Count is < 1 or > 200)
            throw new FormatException("Invalid run version or result count.");
        bool legacy = run.ApiVersion == Experiment.LegacyVersion;
        if (legacy != (run.Manifest.ValueKind == JsonValueKind.Undefined)) throw new FormatException("Invalid manifest.");
        bool fit = run.ApiVersion == Experiment.V3 && given is null;
        if (fit != (run.Registered.ValueKind != JsonValueKind.Undefined))
            throw new FormatException($"A {Experiment.V3} record states what the host registered; no other record does.");
        var registered = fit ? Perturb.Registered.Read(run.Registered) : given;
        Experiment.ValidateLabel(run.Name);
        Experiment.ValidateLabel(run.Target);
        Experiment.ValidateLabel(run.Variant);
        if (run.Design.ValueKind != JsonValueKind.Object || !run.Design.TryGetProperty("faults", out var rules)
            || rules.ValueKind != JsonValueKind.Array) throw new FormatException("Missing design.");
        // A v3 design may name only the custom kinds its record registered.
        var kinds = new HashSet<string>(registered?.Kinds.Keys ?? [], StringComparer.Ordinal);
        foreach (var rule in rules.EnumerateArray())
        {
            if (rule.ValueKind != JsonValueKind.Object || !rule.TryGetProperty("kind", out var kind)
                || kind.ValueKind != JsonValueKind.String) throw new FormatException("Invalid rule.");
            if (registered is null) kinds.Add(kind.GetString()!);
        }
        var plan = Experiment.ParseElement(run.Design, kinds);
        if (plan.Name != run.Name || plan.Target != run.Target || plan.Hypothesis != "redacted"
            || (plan.ApiVersion == Experiment.V3) != (run.ApiVersion == Experiment.V3)
            || !JsonElement.DeepEquals(plan.Definition(version: run.ApiVersion), run.Design)) throw new FormatException("Invalid design.");
        if (fit) registered!.Fits(plan);
        var manifest = legacy ? new Dictionary<string, string>(StringComparer.Ordinal) : ReadManifest(run.Manifest);
        int trial = 1;
        string arm = "control";
        var results = new List<Result>(run.Results.Count);
        foreach (var raw in run.Results)
        {
            if (raw == null) throw new FormatException("Invalid trial ordering.");
            var row = new Result(raw.Trial, raw.Arm, raw.Outcome, raw.Issues, raw.Metrics, raw.Events);
            if (trial > plan.Trials || row.Trial != trial || row.Arm != arm || arm == "ended")
                throw new FormatException("Invalid trial ordering.");
            // A profile's operations are the registered ones, so this holds a profiled row to its profile too.
            if (registered is not null && row.Events is { } events && events.Any(e => e is { Kind: "call" }
                    && !registered.Operations.ContainsKey(e.Name)
                || e is { Kind: "commit" or "unknown" }
                    && (!registered.Operations.TryGetValue(e.Name, out var capability) || capability != OperationKind.Write)))
                throw new FormatException("A row calls only registered operations, and only a registered write commits " +
                    "or leaves its effect unknown.");
            // A treatment follows the passing control of its trial.
            var control = arm == "treatment" ? results[^1].Facts : null;
            row = Obligated(row, raw, plan, control);
            ValidateRow(row, plan, legacy, control);
            results.Add(row);
            if (row.Outcome is "Aborted" or "Infrastructure Error") arm = "ended";
            else if (arm == "control" && row.Outcome == "Passed" && !controls) arm = "treatment";
            else
            {
                trial++;
                arm = "control";
            }
        }
        if (arm == "treatment" || (arm != "ended" && trial != plan.Trials + 1))
            throw new FormatException("Incomplete trial record.");
        var parsed = new Run(run.ApiVersion, run.Name, run.Target, run.Variant, results.AsReadOnly(), run.Design)
        {
            Manifest = new ReadOnlyDictionary<string, string>(manifest),
            Registered = registered,
        };
        if (run.Verdict.ValueKind != JsonValueKind.Undefined && (legacy || run.Verdict.ValueKind != JsonValueKind.String
            || run.Verdict.GetString() != parsed.Verdict))
            throw new FormatException("The recorded verdict does not match the evidence.");
        var assurance = parsed.Assurance;
        if ((run.Assurance.ValueKind != JsonValueKind.Undefined) != (assurance is not null)
            || assurance is not null && Perturb.Assurance.Read(run.Assurance) != assurance)
            throw new FormatException("The recorded assurance does not match the evidence.");
        return parsed;
    }

    internal static Dictionary<string, string> ReadManifest(JsonElement raw)
    {
        var manifest = new Dictionary<string, string>(StringComparer.Ordinal);
        if (raw.ValueKind != JsonValueKind.Object) throw new FormatException("Invalid manifest.");
        foreach (var entry in raw.EnumerateObject())
        {
            if (manifest.Count == 40 || entry.Value.ValueKind != JsonValueKind.String
                || entry.Value.GetString() is not { } value || !Runner.ManifestValue().IsMatch(value)
                || !manifest.TryAdd(Experiment.ValidateLabel(entry.Name), value))
                throw new FormatException("Invalid manifest.");
        }
        return manifest;
    }

    // The facts and decisions of a row (ADR 0026): a row that ended without a decision keeps no facts, as no metrics;
    // every other row states the decisions its facts give. A profile's rows keep facts too (ADR 0028).
    private static Result Obligated(Result row, Row raw, Experiment plan, IReadOnlyList<Fact>? control)
    {
        if (plan.Facts.Count == 0 && plan.Profile is null)
        {
            if (raw.Facts.ValueKind != JsonValueKind.Undefined || raw.Decisions.ValueKind != JsonValueKind.Undefined)
                throw new FormatException("Only a design that declares facts records them.");
            return row;
        }
        if (row.Issues == null || row.Events == null) throw new FormatException("Invalid row.");
        bool terminal = row.Outcome is "Aborted" or "Infrastructure Error" || row.Issues is ["unhandled"]
            || row.Issues is [.., "exhausted"];
        var facts = Obligations.ReadFacts(plan, raw.Facts, row.Events.Count);
        if (terminal && facts.Count != 0) throw new FormatException("A row that ended without a decision keeps no facts.");
        var expected = terminal ? [] : Obligations.Decide(plan, facts, control, row.Events);
        var decisions = Obligations.ReadDecisions(raw.Decisions, expected.Count);
        if (!decisions.SequenceEqual(expected))
            throw new FormatException("The decisions differ from what the row's facts show.");
        return row with { Facts = facts, Decisions = decisions, Declared = true };
    }

    private static void ValidateRow(Result row, Experiment plan, bool legacy, IReadOnlyList<Fact>? control)
    {
        if (row.Metrics.Count > Runner.MaxMetrics) throw new FormatException("Too many metrics.");
        foreach (var (metric, value) in row.Metrics)
        {
            Experiment.ValidateLabel(metric);
            if (value is < 0 or > 1_000_000) throw new FormatException("Invalid metric.");
        }
        if (row.Events.Count > 2048) throw new FormatException("Too many events.");
        var (injected, unfinished) = plan.ApiVersion == Experiment.V3 ? Attempts(row, plan) : Trace(row, plan, legacy);

        if (row.Issues is [.., "exhausted"])
        {
            // The call cap stopped the arm after it broke the calls checks its issues name (#77): the record shows the
            // cap, max_calls calls or more than 2,028 events, and owes nothing it could not finish.
            if (row.Outcome != "Failed" || row.Metrics.Count != 0 || row.Issues.Count < 2
                || !row.Issues.Take(row.Issues.Count - 1).SequenceEqual(Runner.Exhausted(plan, row.Events))
                || (row.Events.Count(e => e.Kind == "call") != plan.MaxCalls && row.Events.Count <= 2028))
                throw new FormatException(
                    "An exhausted arm is Failed for the calls checks it broke, without metrics, after the call cap " +
                    "stopped it.");
            return;
        }
        if (row.Issues is ["aborted"] or ["deadline"] or ["infrastructure"] or ["unhandled"])
        {
            string outcome = row.Issues[0] switch
            {
                "aborted" or "deadline" => "Aborted",
                "infrastructure" => "Infrastructure Error",
                _ => "Failed"
            };
            if (row.Outcome != outcome || row.Metrics.Count != 0) throw new FormatException("Invalid incomplete row.");
            if (row.Issues is ["deadline"] && legacy)
                throw new FormatException("Legacy v1alpha1 records cannot contain deadline aborts.");
            if (row.Issues is ["unhandled"] && (row.Arm != "treatment" || !injected))
                throw new FormatException("Unhandled signal requires an injected treatment arm.");
            return;
        }
        if (unfinished) throw new FormatException("A completed arm cannot end before its selected injections.");
        ValidateOutcome(row, plan, legacy, injected, control);
    }

    // Whether a built-in effect ends the call it is injected into. A custom effect ends it when its handler returns
    // Fail, and a replace unless its replacement changed nothing (ADR 0073).
    private static readonly FrozenDictionary<string, bool> Ends = new Dictionary<string, bool>(StringComparer.Ordinal)
    {
        ["fail"] = true,
        ["timeout"] = true,
        ["response_loss"] = true,
        ["delay"] = false,
        ["defer"] = false,
        ["outage"] = true,
        ["late"] = true,
        ["redeliver"] = false,
    }.ToFrozenDictionary(StringComparer.Ordinal);

    // What each effect may record that it did. A built-in effect that ends the call or waits is applied; a deferral is
    // applied only when another call went first; a custom effect that its handler continued is whatever its adapter
    // reported, or unknown. The runtime attests deferrals and reports; readers check the set.
    private static readonly FrozenDictionary<string, string[]> Exposures = new Dictionary<string, string[]>(StringComparer.Ordinal)
    {
        ["fail"] = ["applied"],
        ["timeout"] = ["applied"],
        ["replace"] = ["applied", "ineffective"],
        ["response_loss"] = ["applied"],
        ["delay"] = ["applied"],
        ["defer"] = ["applied", "ineffective"],
        ["outage"] = ["applied"],
        ["late"] = ["applied", "ineffective"],
        ["redeliver"] = ["applied", "ineffective"],
    }.ToFrozenDictionary(StringComparer.Ordinal);
    private static readonly string[] Custom = ["applied", "ineffective", "unknown"];

    /// <summary>
    /// Replays a v3 trace, where every injection and commit names its call. Returns whether the arm injected and
    /// whether a selected injection is still owed at the end. A call runs alone until it defers, sleeps or ends, so its
    /// injections follow it before any other call or commit; a deferred call can commit later, after calls it let pass,
    /// and so can a call that a delay put to sleep in a gather, once the clock reached its wake-up (ADR 0065).
    /// A fact that names a call must be anchored while that call could still run (#78). The request of a call that a
    /// late injection ended completes once, as that call, right before the call that makes it due or when the host
    /// settles (ADR 0064). A call that a redeliver injection hit records what each of its two deliveries did, the second
    /// right after the first (ADR 0066).
    /// </summary>
    private static (bool Injected, bool Unfinished) Attempts(Result row, Experiment plan)
    {
        var schedule = new Schedule(plan, row.Trial, row.Arm == "treatment");
        var reads = plan.Faults.Where(f => f.Kind == "replace").Select(f => f.Operation).ToFrozenSet(StringComparer.Ordinal);
        // An arm that ended early can leave a custom handler unresolved: its injection still claims to stop the call,
        // and nobody knows what it did.
        bool ended = row.Issues is ["aborted"] or ["deadline"] or ["infrastructure"] or [.., "exhausted"];
        var calls = new Dictionary<int, (TraceEvent Event, List<int> Losses)>();
        // A call may commit while it is eligible: it is current or deferred, it has recorded every selected injection,
        // no injection ended it and it has not committed yet. The current call holds the arm's gate; it ends when
        // another call starts or another call commits, unless it deferred.
        var eligible = new HashSet<int>();
        var deferred = new HashSet<int>();
        // Calls whose host code may still run, and where each stopped: a call runs until its commit, its unknown effect
        // or another call's event, unless it deferred. A handler or a replacement still runs after a stopping
        // injection, so the injection does not end it.
        var running = new HashSet<int>();
        var stopped = new Dictionary<int, int>();
        int current = 0, sequence = 0;
        Queue<int> pending = new();
        (int Call, int Rule)? owed = null;
        // The time of the commit whose response_loss is owed: the loss ends the call with its commit, at once.
        int? committedAt = null;
        bool injected = false;
        // Calls whose deferral is recorded as applied while only notes, transitions and their own injections have been
        // recorded since: a deferral is applied only if a mark or an event of another call happened while it held its
        // call. It holds the call after the call's last injection and before the call ends, so a mark between the
        // call's injections is no witness, and the row cannot end before one.
        var quiet = new HashSet<int>();
        // The exposure of each call's deferrals: they wait together, once.
        var holds = new Dictionary<int, string?>();
        // Outages (ADR 0030): the transitions the record owes next, in order, and after transitions recorded before a
        // call, how many there were.
        bool timed = plan.Timed;
        var queue = new Queue<Schedule.Transition>(schedule.Opening());
        int before = 0;
        // The time a delay advanced the clock to, once the releases it passed are recorded; whether the current call
        // has injections to record before any time can pass; and whether its next event must be the outage that fails
        // it.
        long? floor = null;
        bool still = false, strike = false;
        // Delays at calls of a gather member (ADR 0065): the call sleeps on the clock while the other members run, so
        // it holds no gate until it wakes. Each such call, until its next own event, with the time it wakes and the
        // injections it still owes; and whether one would wake past the clock's limit.
        var parked = new Dictionary<int, (long Wake, List<int> Owes)>();
        bool beyond = false;
        // Late requests (ADR 0064): each call a late injection ended and whose request is still held, in admission
        // order, with its rule index, the later calls it still waits for or the time it is due; the exposure of each
        // late injection; the calls whose request completed; the call whose completion runs, from the seq of its
        // complete; and the completions recorded at one point, with what was held and due there.
        var holding = new SortedDictionary<int, (int Index, int? Left, int? At)>();
        var lates = new Dictionary<int, string>();
        var finished = new HashSet<int>();
        int completing = 0, since = 0;
        var windows = new Dictionary<int, (int Start, int Stop)>();
        List<int> group = [], groupHeld = [], groupDue = [];
        int groupTime = 0;
        // Redeliveries (ADR 0066): the exposure of each call's redeliver injection, and the call whose second delivery
        // may record what it did next.
        var again = new Dictionary<int, string?>();
        int second = 0;

        void Leave()
        {
            if (!deferred.Contains(current)) eligible.Remove(current);
        }

        void End(TraceEvent e)
        {
            foreach (int c in running.ToArray())
                if (c == e.Call || (c != e.Seq && !deferred.Contains(c)))
                {
                    running.Remove(c);
                    stopped[c] = e.Seq;
                }
        }

        void Transition(TraceEvent e, Schedule.Transition made)
        {
            if (e.Kind != made.Kind || e.Rule != made.Rule + 1 || e.Name != plan.Faults[made.Rule].Domain
                || e.Agent != "perturb" || e.Time != made.Time)
                throw new FormatException("Outage transition does not match its schedule.");
        }

        // The completions recorded at one point are those the next call made due, or every held request when the host
        // settled.
        void Close(bool next)
        {
            if (!group.SequenceEqual(groupHeld) && !(next && group.SequenceEqual(groupDue)))
                throw new FormatException("Late requests complete before the call that makes them due, or all at once " +
                    "when the host settles, in admission order.");
            group.Clear();
        }

        foreach (var e in row.Events)
        {
            if (e == null || e.Seq != ++sequence
                || e.Kind is not ("call" or "commit" or "unknown" or "inject" or "mark" or "note" or "outage" or "release"
                    or "complete")
                || (e.Kind is "outage" or "release" && !timed) || (e.Time != null) != timed
                || e.Time is < 0 or > Experiment.ClockLimit)
                throw new FormatException("Invalid event.");
            Experiment.ValidateLabel(e.Agent);
            Experiment.ValidateLabel(e.Name);
            bool owner = e.Kind is "inject" or "commit" or "unknown" or "complete";
            if (owner != (e.Call != null) || (e.Kind == "inject") != (e.Stop != null)
                || (e.Kind == "inject") != (e.Exposure != null) || (e.Exposure != null && !Custom.Contains(e.Exposure))
                || (e.Call is int named && (named < 1 || named >= e.Seq || row.Events[named - 1].Kind != "call")))
                throw new FormatException("An injection or commit must name a call event.");
            // Written only for a call inside a gather with another member.
            if (e.Gather != null && (e.Kind != "call" || e.Gather != true))
                throw new FormatException("A call states gather only when it was in one.");
            if (e.Kind is "inject" or "outage" or "release" or "complete"
                    ? row.Arm == "control" || e.Rule < 1 || e.Rule > plan.Faults.Count
                    : e.Rule != 0)
                throw new FormatException("Invalid injection.");
            bool redelivery = e.Kind is "commit" or "unknown" && e.Call == second;
            second = 0;
            if (owed is { } due && (e.Kind != "inject" || e.Call != due.Call) && !redelivery)
                throw new FormatException("A selected response_loss must follow its commit.");
            if (owed != null && timed && e.Time != committedAt)
                throw new FormatException("A response_loss is recorded at the time of its commit.");
            if (strike && (e.Kind != "inject" || e.Call != current))
                throw new FormatException("A call into a domain that is down fails at once.");
            strike = false;
            if (timed)
            {
                int time = e.Time!.Value;
                if (time < schedule.Clock) throw new FormatException("Virtual time cannot run backwards.");
                if (floor is { } reached && queue.Count == 0)
                {
                    if (time < reached) throw new FormatException("A delay advances virtual time by its duration.");
                    schedule.Clock = (int)reached;
                    floor = null;
                }
                // Only a delay or a custom effect can let time pass before a call has recorded its injections.
                if (still && queue.Count == 0 && time != schedule.Clock)
                    throw new FormatException("Virtual time passed before a call's injection.");
                if (schedule.Due() is { } lapse && lapse.Time <= time)
                {
                    // A timed release is recorded when the clock reaches it, before anything else at that time.
                    if (queue.Count != 0 || before != 0)
                        throw new FormatException("Outage transition does not match its schedule.");
                    Transition(e, schedule.Lapse(lapse.Time, lapse.Rule));
                    continue;
                }
                if (before != 0 && time != schedule.Clock)
                    throw new FormatException("Outage transitions before a call must precede it.");
                schedule.Clock = time;
                if (queue.TryDequeue(out var next))
                {
                    Transition(e, next);
                    if (before != 0) before++;
                    continue;
                }
                if (e.Kind is "outage" or "release")
                {
                    // The transitions of the window of the call that follows.
                    var made = before == 0 ? schedule.Entering() : [];
                    if (made.Count == 0) throw new FormatException("Outage transition does not match its schedule.");
                    Transition(e, made[0]);
                    queue = new(made.Skip(1));
                    before = 1;
                    continue;
                }
                if (before != 0 && e.Kind != "call")
                    throw new FormatException("Outage transitions before a call must precede it.");
            }
            if (e.Kind == "note") continue;
            // A completion's own commit or unknown, and marks while it runs, keep its window open (ADR 0064); any other
            // event closes it, and any event but another completion closes the completions recorded at one point.
            bool mine = completing != 0 && (e.Kind == "mark" || (e.Kind is "commit" or "unknown" && e.Call == completing));
            if (completing != 0 && !mine)
            {
                windows[completing] = (since, e.Seq);
                completing = 0;
            }
            int admission = group.Count != 0 ? groupTime : e.Time ?? 0;
            if (group.Count != 0 && e.Kind != "complete" && !mine) Close(e.Kind == "call");
            int own = e.Kind is "inject" or "commit" or "unknown" ? e.Call!.Value : 0;
            if (e.Kind is "commit" or "unknown" && quiet.Contains(own))
                throw new FormatException("A deferral recorded as applied needs a mark or another call's event before its call ends.");
            // A mark while the current call still owes an injection came before that call's deferral began to wait.
            quiet.RemoveWhere(held => held != own && !(e.Kind == "mark" && pending.Count != 0 && held == current));
            if (e.Kind == "mark")
            {
                queue = new(schedule.Marked(e.Name));
                continue;
            }
            if (owed == null && parked.Remove(own, out var sleep))
            {
                // A sleeping call resumes when the clock reaches its wake-up, with the injections it still owes.
                if ((e.Time ?? 0) < sleep.Wake) throw new FormatException("A delay advances virtual time by its duration.");
                if (pending.Count != 0 || (sleep.Owes.Count != 0 && e.Kind != "inject"))
                    throw new FormatException("Selected injection missing after its call.");
                if (e.Kind == "inject")
                {
                    current = own;
                    pending = new(sleep.Owes);
                }
            }
            if (e.Kind != "inject" && pending.Count != 0) throw new FormatException("Selected injection missing after its call.");
            if (e.Kind == "complete")
            {
                // The request of a call that a late injection ended completes once, as that call, after the calls
                // before have ended.
                int origin = e.Call!.Value;
                if (!calls.TryGetValue(origin, out var opened) || !holding.TryGetValue(origin, out var entry)
                    || opened.Event.Name != e.Name || opened.Event.Agent != e.Agent || e.Rule != entry.Index + 1
                    || (group.Count != 0 && origin < group[^1]))
                    throw new FormatException("A complete names a request that a late injection holds, once, in admission order.");
                if (group.Count == 0)
                {
                    groupHeld = [.. holding.Keys];
                    groupTime = e.Time ?? 0;
                    groupDue = [.. holding.Where(h => h.Value.Left == 1 || (h.Value.At is int at && at <= groupTime)).Select(h => h.Key)];
                }
                group.Add(origin);
                holding.Remove(origin);
                finished.Add(origin);
                Leave();
                End(e);
                current = 0;
                (completing, since) = (origin, e.Seq);
                continue;
            }
            if (e.Kind == "call")
            {
                if (schedule.Calls >= plan.MaxCalls || sequence - before > 2029)
                    throw new FormatException("Recorded call exceeds the arm budget.");
                if (before == 0 && schedule.Entering().Count != 0)
                    throw new FormatException("Outage transition missing before a call.");
                // Every held late request counts the call; one it makes due completed before it.
                foreach (int c in holding.Keys.ToArray())
                {
                    var (index, left, at) = holding[c];
                    if (left == 1 || (at is int dueAt && dueAt <= admission))
                        throw new FormatException("A late request completes before the call that makes it due.");
                    holding[c] = (index, left - 1, at);
                }
                before = 0;
                Leave();
                End(e);
                running.Add(e.Seq);
                current = e.Seq;
                List<int> losses = [];
                var selected = schedule.Enter(e.Name, e.Agent);
                // A call into a domain that is down fails before any rule acts.
                if (schedule.Covering(e.Name) is int down)
                {
                    pending.Enqueue(down);
                    strike = true;
                }
                else
                    foreach (var index in selected)
                    {
                        if (plan.Faults[index].Kind == "response_loss") losses.Add(index);
                        else pending.Enqueue(index);
                    }
                still = pending.Count != 0;
                calls[current] = (e, losses);
                eligible.Add(current);
            }
            else if (e.Kind is "commit" or "unknown" && mine)
            {
                // What a completing request did: no response_loss follows it, and it ends no other call.
                var origin = calls[e.Call!.Value].Event;
                if (origin.Name != e.Name || origin.Agent != e.Agent)
                    throw new FormatException("Commit must match an open call.");
                windows[completing] = (since, e.Seq);
                completing = 0;
            }
            else if (e.Kind is "commit" or "unknown")
            {
                // An unknown effect ends its call where a commit would, but no response_loss follows it.
                int target = e.Call!.Value;
                if ((!eligible.Contains(target) && !redelivery) || calls[target].Event.Name != e.Name
                    || calls[target].Event.Agent != e.Agent || reads.Contains(e.Name))
                    throw new FormatException("Commit must match an open call.");
                if (redelivery && again[target] != "applied")
                    throw new FormatException("A redeliver injection is applied when its second delivery ran.");
                if (current != target) Leave();
                End(e);
                eligible.Remove(target);
                current = 0;
                // The second delivery records what it did right after the first.
                if (again.ContainsKey(target) && !redelivery) second = target;
                if (e.Kind == "commit" && schedule.Lost(calls[target].Losses) is int lost)
                    (owed, committedAt) = ((target, lost), e.Time);
            }
            else
            {
                int index = e.Rule - 1;
                var rule = plan.Faults[index];
                int? expected;
                int source;
                if (owed is { } loss)
                    (expected, source) = (loss.Rule, loss.Call);
                else
                    (expected, source) = (pending.TryDequeue(out var next) ? next : null, current);
                if (source == 0 || e.Call != source || expected != index || calls[source].Event.Agent != e.Agent
                    || rule.Kind != e.Name || (Ends.TryGetValue(rule.Kind, out bool ends) && e.Stop != ends)
                    || (rule.Kind == "replace" && e.Stop != (e.Exposure == "applied"))
                    || !Exposures.GetValueOrDefault(rule.Kind, Custom).Contains(e.Exposure)
                    || (e.Stop == true && e.Exposure != "applied" && rule.Kind != "late"
                        && !(ended && !Exposures.ContainsKey(rule.Kind) && e.Exposure == "unknown")))
                    throw new FormatException("Injection does not match schedule or phase.");
                schedule.Applications[index]++;
                injected = true;
                owed = null;
                if (rule.Kind == "late")
                {
                    holding[source] = (index, rule.Calls, rule.Ms is int wait ? (e.Time ?? 0) + wait : null);
                    lates[source] = e.Exposure!;
                }
                if (rule.Kind == "outage") queue = new(schedule.Struck(index));
                if (rule.Kind == "redeliver") again[source] = e.Exposure;
                else if (e.Stop == true && rule.Kind != "response_loss" && again.GetValueOrDefault(source) == "applied")
                    throw new FormatException("A redeliver injection is applied when its second delivery ran.");
                if (timed && rule.Kind == "delay" && calls[source].Event.Gather == true)
                {
                    // The call sleeps while the other members run, and the clock passes the releases on the way when it
                    // advances.
                    long wake = (long)schedule.Clock + rule.Ms!.Value;
                    parked[source] = (wake, [.. pending]);
                    beyond |= wake > Experiment.ClockLimit;
                    pending.Clear();
                    deferred.Add(source);
                    if (current == source) current = 0;
                }
                else if (timed && rule.Kind == "delay")
                {
                    // The delay advanced the clock at once, recording the releases it passed at their own times.
                    int start = schedule.Clock;
                    long target = (long)start + rule.Ms!.Value;
                    floor = target;
                    if (target <= Experiment.ClockLimit)
                    {
                        while (schedule.Due() is { } passed && passed.Time <= target)
                            queue.Enqueue(schedule.Lapse(passed.Time, passed.Rule));
                        schedule.Clock = start;
                    }
                }
                if (rule.Kind == "defer")
                {
                    // Only another member of its gather can go first (R-GATHER-2).
                    if (e.Exposure == "applied" && calls[source].Event.Gather != true)
                        throw new FormatException("A defer is applied only at a call in a gather.");
                    deferred.Add(source);
                    if (!holds.TryAdd(source, e.Exposure) && holds[source] != e.Exposure)
                        throw new FormatException("The deferrals of a call wait together, so they record one exposure.");
                    if (e.Exposure == "applied") quiet.Add(source);
                }
                if (e.Stop == true)
                {
                    pending.Clear();
                    eligible.Remove(source);
                    if (current == source) current = 0;
                }
                // A custom handler may wait on the clock inside the operation.
                still = pending.Count != 0 && Exposures.ContainsKey(rule.Kind);
            }
        }
        if (quiet.Count != 0)
            throw new FormatException("A deferral recorded as applied needs a mark or another call's event after its call's injections.");
        if (completing != 0) windows[completing] = (since, 2049);
        if (group.Count != 0 && !ended) Close(false);
        foreach (var (c, exposure) in lates)
            if ((exposure == "applied") != finished.Contains(c))
                throw new FormatException("A late injection is applied exactly when its request completed.");
        foreach (var f in row.Facts)
        {
            var (start, stop) = windows.GetValueOrDefault(f.Call);
            if (f.Call != 0 && (!calls.ContainsKey(f.Call)
                    || (f.Anchor >= stopped.GetValueOrDefault(f.Call, 2049) && !(start <= f.Anchor && f.Anchor < stop))))
                throw new FormatException("A fact names a call that could not run at its anchor.");
        }
        // A delay past the clock's limit stops the arm at once.
        if (floor > Experiment.ClockLimit && row.Issues is not ["aborted"])
            throw new FormatException("A delay past the clock's limit ends its arm as Aborted at the delay.");
        if (beyond && row.Issues is not ["aborted"])
            throw new FormatException("A delay past the clock's limit ends its arm as Aborted at the delay.");
        bool owing = parked.Values.Any(p => p.Owes.Count != 0);
        bool immediate = owed != null || queue.Count != 0 || before != 0;
        bool unfinished = pending.Count != 0 || immediate || owing;
        if (unfinished && row.Issues is ["unhandled"])
        {
            // A gather finishes before raising (R-GATHER-4). A signal outside it can instead cancel a separate
            // child's delay (ADR 0043), never split a commit from its loss or interrupt an outage step.
            bool gathered = owing || (pending.Count != 0 && calls[current].Event.Gather == true);
            bool delayed = pending.Count == 0 ||
                row.Events.LastOrDefault(e => e.Kind == "inject" && e.Call == current)?.Name == "delay";
            if (immediate || !delayed || !row.Events.Any(e => e.Kind == "inject" && e.Stop == true
                && e.Name != "replace" && (!gathered || calls[e.Call!.Value].Event.Gather != true)))
                throw new FormatException("An unhandled signal cannot leave a required injection or outage step unfinished");
        }
        return (injected, unfinished);
    }

    /// <summary>Replays a v1 or v1alpha1 trace; returns what <see cref="Attempts"/> returns.</summary>
    private static (bool Injected, bool Unfinished) Trace(Result row, Experiment plan, bool legacy,
        Dictionary<int, int>? sources = null)
    {
        int sequence = 0;
        TraceEvent? call = null;
        var schedule = new Schedule(plan, row.Trial, row.Arm == "treatment");
        var reads = plan.Faults.Where(f => f.Kind == "replace").Select(f => f.Operation).ToFrozenSet(StringComparer.Ordinal);
        Queue<int> pending = new();
        int? loss = null;
        bool injected = false;
        // A call that defer let other calls pass can commit after them. held keeps such calls, oldest first, with the
        // response_loss each selected.
        bool deferred = false;
        List<(TraceEvent Call, int? Loss)> held = [];
        // The engine records a selected response_loss right after the commit it follows.
        bool owed = false;
        int? owedRule = null;
        int committed = 0;
        foreach (var e in row.Events)
        {
            if (e == null || e.Seq != ++sequence || e.Kind is not ("call" or "commit" or "inject" or "mark" or "note")
                || (legacy && e.Kind == "note") || e.Call != null || e.Stop != null || e.Exposure != null
                || e.Gather != null || e.Time != null)
                throw new FormatException("Invalid event.");
            Experiment.ValidateLabel(e.Agent);
            Experiment.ValidateLabel(e.Name);
            if (owed && !(e.Kind == "inject" && e.Rule >= 1 && e.Rule <= plan.Faults.Count
                    && plan.Faults[e.Rule - 1].Kind == "response_loss"))
                throw new FormatException("A selected response_loss must follow its commit.");
            if (e.Kind == "mark") schedule.Marks.Add(e.Name);
            if (e.Kind == "call")
            {
                if (pending.Count != 0) throw new FormatException("Selected injection missing after its call.");
                if (schedule.Calls >= plan.MaxCalls || sequence > 2029)
                    throw new FormatException("Recorded call exceeds the arm budget.");
                if (call != null && deferred) held.Add((call, loss));
                call = e;
                deferred = false;
                loss = null;
                foreach (var index in schedule.Enter(e.Name, e.Agent))
                {
                    if (plan.Faults[index].Kind == "response_loss") loss ??= index;
                    else pending.Enqueue(index);
                }
            }
            if (e.Kind == "commit")
            {
                if (pending.Count != 0) throw new FormatException("Commit without a matching dispatch.");
                if (reads.Contains(e.Name)) throw new FormatException("Commit cannot follow a read operation.");
                if (call != null && deferred)
                {
                    held.Add((call, loss));
                    call = null;
                }
                // The record does not name the call that committed. A selected response_loss follows its commit at
                // once, so the next event tells which selection the committing call made. Calls with the same
                // operation, agent and selection are interchangeable; the current call goes first because a held
                // call it passed can still commit.
                var following = sequence < row.Events.Count ? row.Events[sequence] : null;
                int? wanted = following is { Kind: "inject" } && following.Rule >= 1 && following.Rule <= plan.Faults.Count
                    && plan.Faults[following.Rule - 1].Kind == "response_loss" ? following.Rule - 1 : null;
                bool same = call != null && call.Name == e.Name && call.Agent == e.Agent;
                List<int> candidates = [];
                for (int n = 0; n < held.Count; n++)
                    if (held[n].Call.Name == e.Name && held[n].Call.Agent == e.Agent) candidates.Add(n);
                if (same && (loss == wanted || !candidates.Any(n => held[n].Loss == wanted)))
                {
                    committed = call!.Seq;
                    call = null;
                    owedRule = loss;
                }
                else
                {
                    int match = candidates.Count == 0 ? -1 : candidates.FirstOrDefault(n => held[n].Loss == wanted, candidates[0]);
                    if (match < 0) throw new FormatException("Commit without a matching dispatch.");
                    // An intervening non-deferred call must have finished before a held call resumed.
                    call = null;
                    committed = held[match].Call.Seq;
                    owedRule = held[match].Loss;
                    held.RemoveAt(match);
                }
                owed = owedRule != null;
            }
            if (e.Kind == "inject")
            {
                if (row.Arm == "control" || e.Rule < 1 || e.Rule > plan.Faults.Count) throw new FormatException("Invalid injection.");
                int index = e.Rule - 1;
                var rule = plan.Faults[index];
                bool afterCommit = rule.Kind == "response_loss";
                var source = afterCommit ? (sequence > 1 ? row.Events[sequence - 2] : null) : call;
                bool eligible = afterCommit ? owedRule == index : pending.TryDequeue(out var next) && next == index;
                if (!eligible || source == null || rule.Kind != e.Name || e.Agent != source.Agent
                    || (afterCommit && source.Kind != "commit"))
                    throw new FormatException("Injection does not match schedule or phase.");
                sources?.Add(e.Seq, afterCommit ? committed : source.Seq);
                schedule.Applications[index]++;
                if (afterCommit) (owed, owedRule) = (false, null);
                if (rule.Kind == "defer") deferred = true;
                if (rule.Kind is "fail" or "timeout" or "replace")
                {
                    pending.Clear();
                    (call, deferred) = (null, false);
                }
                injected = true;
            }
            else if (e.Rule != 0) throw new FormatException("Unexpected rule.");
        }
        return (injected, pending.Count != 0 || owed);
    }

    private static void ValidateOutcome(Result row, Experiment plan, bool legacy, bool injected, IReadOnlyList<Fact>? control)
    {
        bool failed = false, missing = false, missed = false;
        var observation = new Observation(row.Trial, row.Arm, row.Metrics, row.Events) { Facts = row.Facts };
        var decided = Obligations.Decide(plan, row.Facts, row.Arm == "treatment" ? control : null, row.Events);
        int order = 0;
        var expectedIssues = new List<string>();
        for (int i = 0; i < plan.Checks.Count; i++)
        {
            // Evaluator verdicts are attested by the host that ran them.
            if (plan.Checks[i].Kind == "evaluator") continue;
            bool? ok = Obligations.Decided(plan.Checks[i]) ? decided[order++].Passed : Runner.Evaluate(plan.Checks[i], observation);
            if (ok != true) expectedIssues.Add(ok == false ? $"check-{i + 1}" : $"missing-{i + 1}");
        }
        if (row.Arm == "treatment") expectedIssues.AddRange(Runner.RuleIssues(plan, row.Events));
        if (plan.Script?.Diverged(row.Arm, row.Events) == true) expectedIssues.Add("diverged");
        var declared = new List<string>();
        bool seenMiss = false;
        int lastCheck = 0, lastMiss = 0;
        foreach (var issue in row.Issues)
        {
            if (issue == "diverged")
            {
                if (row.Issues[^1] != issue) throw new FormatException("Divergence is the last issue.");
                missing = true;
                declared.Add(issue);
                continue;
            }
            if (issue == null || issue.Split('-') is not [var kind, var text] || text.StartsWith('0')
                || !int.TryParse(text, System.Globalization.NumberStyles.None, null, out int n) || n <= 0)
                throw new FormatException("Invalid issue.");
            bool rule = kind is "miss" or "unexposed";
            int count = rule ? plan.Faults.Count : plan.Checks.Count;
            if (rule)
            {
                if (row.Arm != "treatment" || n > count || n <= lastMiss)
                    throw new FormatException($"Invalid or out-of-order issue {issue}.");
                seenMiss = true;
                lastMiss = n;
                missed = true;
            }
            else if (kind is "check" or "missing")
            {
                if (seenMiss || n <= lastCheck)
                    throw new FormatException($"Duplicate, conflicting or out-of-order issue {issue}.");
                // 0.1.0 numbered unnamed evaluators after the checks; only legacy records may refer past them.
                if (n > count && (!legacy || n > 256))
                    throw new FormatException($"Issue {issue} refers to no declared rule or check.");
                lastCheck = n;
                if (kind == "check") failed = true;
                else missing = true;
            }
            else throw new FormatException("Unknown issue.");
            if (rule || (n <= count && plan.Checks[n - 1].Kind != "evaluator")) declared.Add(issue);
        }
        var expected = failed ? "Failed" : missing ? "Inconclusive" : missed ? "Not Exercised" : "Passed";
        if (!declared.SequenceEqual(expectedIssues) || row.Outcome != expected || (row.Arm == "treatment" && !injected && !missed))
            throw new FormatException("Outcome does not match evidence.");
    }
}

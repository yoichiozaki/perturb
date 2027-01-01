using System.Collections.Frozen;
using System.Globalization;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;

namespace Perturb;

/// <summary>
/// A candidate's treatment arms by what they showed. <c>Failed</c> counts those that failed with every fault fired and
/// every declared change confirmed. <c>Missed</c> counts those in which a fault did not fire; a trial whose control did not pass has no treatment. The observed
/// failure rate is <c>Failed / (Passed + Failed)</c>.
/// </summary>
public sealed record Treatments(int Passed, int Failed, int Missed);

/// <summary>
/// What one rule of a candidate did in its treatment arms, in <see cref="Experiment.V3"/>: the treatments in which its
/// injection was <c>applied</c>, <c>ineffective</c>, or stayed <c>unknown</c>. A candidate's rule targets one call, so
/// it is injected at most once per treatment; the treatments it is missing from never reached that call.
/// </summary>
public sealed record Exposure(int Applied, int Ineffective, int Unknown);

/// <summary>
/// One explored fault set, its verdict and the issues of its arms that did not pass. The verdict is <c>violation</c>
/// when a treatment counts toward <c>Failed</c>, <c>passed</c> when the run passed, <c>ineffective</c> in
/// <see cref="Experiment.V3"/> when every control passed and every treatment changed nothing (each is Not Exercised
/// only because a fault that fired was <c>ineffective</c> at its call, never <c>unknown</c>), and <c>incomplete</c>
/// otherwise, including when only a control failed. <c>Evidence</c> holds the rows of the first trial that shows the
/// verdict: one whose treatment failed for a violation, one with an arm that did not pass for an incomplete or
/// ineffective candidate, and the first trial for a pass.
/// </summary>
public sealed record Candidate(IReadOnlyList<Fault> Faults, string Verdict, IReadOnlyList<string> Issues,
    IReadOnlyList<Result> Evidence, Treatments Treatments)
{
    /// <summary>One <see cref="Exposure"/> per fault in <see cref="Experiment.V3"/>; empty in v1.</summary>
    public IReadOnlyList<Exposure> Exposures { get; init; } = [];

    /// <summary>The treatments in which every rule applied, in <see cref="Experiment.V3"/>; 0 in v1.</summary>
    public int Exposed { get; init; }
}

/// <summary>
/// A call that only some arms made after their last injection, so it was not explored: the k-th
/// <c>Invocation</c> of <c>Operation</c> by <c>Agent</c>, made in <c>Trials</c> of the trials. <c>After</c> is the
/// number of the candidate whose treatments showed it, or 0 for the control.
/// </summary>
public sealed record VariedCall(int After, string Operation, string Agent, int Invocation, int Trials);

/// <summary>
/// A call the search placed faults on: the k-th <c>Invocation</c> of <c>Operation</c> by <c>Agent</c>, which every
/// arm made after its last injection. <c>After</c> is the candidate whose treatments made it, or 0 for the control.
/// <c>Ordinal</c> is its number among the arm's calls when every arm made it at the same one, else 0; a failure that
/// lasts or an outage starts there, so it goes only on a call with an ordinal (#76). <c>Committed</c>,
/// <c>Concurrent</c> and <c>Offers</c> hold in every one of those arms; they decide which effects can act there.
/// <see cref="Phase"/> is set on the call that candidate's last fault hit when that effect continued the call in every
/// arm: the search puts only effects of a later phase there (ADR 0066).
/// </summary>
public sealed record SearchedCall(int After, string Operation, string Agent, int Invocation, int Ordinal,
    OperationKind Capability, bool Committed, bool Concurrent, IReadOnlyList<string> Offers)
{
    /// <summary>The phase of the effect that call already holds, or null for a call made after the last injection.</summary>
    public FaultPhase? Phase { get; init; }
}

/// <summary>
/// The rows of trials 2 to <c>Trials</c> of candidate <c>After</c>, which passed and was extended. Its treatments, with
/// the first trial in its evidence, made the calls listed after it.
/// </summary>
public sealed record Extension(int After, IReadOnlyList<Result> Rows);

/// <summary>
/// The space an <see cref="Experiment.V3"/> search covered and what it left out. <c>Eligible</c> fault sets could act
/// at their calls: <c>Attempted</c> ran (<c>Passed</c>, <c>Violation</c>, <c>Incomplete</c> and <c>Ineffective</c> by verdict;
/// <c>Exposed</c> had a treatment in which every rule applied), <c>Superset</c> contained a finding, and
/// <c>Budget</c>, <c>Stopped</c> or <c>Size</c> were still pending when the budget, a stop or the size of the record
/// ended the search: the next candidate would have taken <c>explore.json</c> past what a reader reads. Pending sets are
/// those the search had discovered; the candidates it did not run could have extended it. <c>Incompatible</c> counts
/// placements on a matching call where the effect cannot act (<c>defer</c> outside a gather, <c>replace</c> off a
/// read, <c>response_loss</c> on a write that did not commit, a kind the adapter did not offer), <c>Varied</c> the
/// calls only some arms made, and <c>Combined</c> the fault sets that would add a fault on an operation of
/// <c>Alone</c> to others; none is eligible. A fault on an operation of <c>Alone</c> is tried only by itself, and a
/// candidate that holds one is never extended (#72). <c>Baseline</c> (the definition's control arms, which made the first
/// calls), <c>Extended</c> (an <see cref="Extension"/> per extended candidate when the definition has several trials)
/// and <c>Calls</c> are what a reader needs to replay the search, with the exploration's registrations. The offers of
/// <c>Calls</c> are declarations of the host; the rest of each call is shown by the arms that made it.
/// </summary>
public sealed record Boundary(IReadOnlyList<Result> Baseline,
    IReadOnlyList<Extension> Extended, IReadOnlyList<SearchedCall> Calls, int Eligible,
    int Attempted, int Passed, int Violation, int Incomplete, int Ineffective, int Exposed, int Incompatible,
    int Superset, int Varied, int Budget, int Stopped, int Size = 0)
{
    /// <summary>The operations whose faults the search tried only by themselves, in ordinal order.</summary>
    public IReadOnlyList<string> Alone { get; init; } = [];

    /// <summary>The fault sets that would have added a fault on an operation of <see cref="Alone"/> to others.</summary>
    public int Combined { get; init; }
}

/// <summary>
/// The fault sets <see cref="Runner.ExploreAsync"/> ran, in order, and what they found. <c>Control</c> is the verdict of
/// the definition's control arms, which must pass before any fault runs. <c>Complete</c> is false when the budget, a
/// stop or the size of the record ended the search before every candidate up to <c>Depth</c> faults ran. <c>Varied</c>
/// lists the calls the search did not explore because only some trials made them.
/// </summary>
public sealed partial record Exploration(Experiment Design, string Variant, int Depth, int Budget, string Control,
    IReadOnlyList<Candidate> Candidates, bool Complete, IReadOnlyList<VariedCall> Varied)
{
    /// <summary>The proposal limit of a v3 search, including the drain, or null for unlimited.</summary>
    public int? Work { get; init; }

    /// <summary>The cut that ended a v3 search: budget, stop, work or size. Not a verdict.</summary>
    public string? Halt { get; init; }

    /// <summary>The cursor of a stop that interrupted the proposal count, otherwise null.</summary>
    public int? StoppedAt { get; init; }

    /// <summary>Proposals examined, including pruned ones and the drain. Derived on replay.</summary>
    public int Examined { get; init; }

    /// <summary>The searched space in <see cref="Experiment.V3"/>; null in v1.</summary>
    public Boundary? Boundary { get; init; }

    /// <summary>
    /// The rows of the definition's control arms, the only arms of the definition that a search runs, with their
    /// errors, in memory only; a <see cref="Experiment.V3"/> record keeps them in <see cref="Boundary"/>, and a search
    /// read from a file has none.
    /// </summary>
    public IReadOnlyList<Result> Baseline { get; init; } = [];

    /// <summary>What the host registered (ADR 0052), stated by an <see cref="Experiment.V3"/> search; null in v1.</summary>
    public Registered? Registered { get; init; }

    /// <summary>
    /// The provenance an <see cref="Experiment.V3"/> search records, with the rules of a run's manifest: automatic
    /// perturb.* entries followed by host entries. A v1 search records none.
    /// </summary>
    public IReadOnlyDictionary<string, string> Manifest { get; init; } = FrozenDictionary<string, string>.Empty;

    /// <summary>The most faults one candidate combines, as a definition holds at most 16.</summary>
    public const int MaxDepth = 16;
    /// <summary>The most candidates one exploration runs.</summary>
    public const int MaxBudget = 10000;
    /// <summary>The largest explicit proposal budget.</summary>
    public const int MaxWork = 1_000_000;
    internal const string WorkError = "work must be from 1 to 1000000";
    internal const string HaltError = "The exploration's halt or work differs from its replay";

    // A search enumerates fault schedules and judges each by its arms; it does not sample a failure rate (ADR 0027).
    internal const string Sampled = "A search enumerates fault schedules; it cannot sample independent trials. " +
        "Explore a copy without sampling, or with scripted sampling.";

    // A profile definition replays one scripted case with the one fault that delivers it (ADR 0028).
    internal const string Profiled = "A profile fixes the one fault that delivers its case; a search cannot vary it. " +
        "Explore the scenario with a definition that names no profile.";

    /// <summary>
    /// <c>violation</c> for a finding or a failing control, <c>incomplete</c> for an empty or incomplete search, an
    /// incomplete candidate or a search in which no candidate passed (every one changed nothing), else <c>passed</c>.
    /// They match <see cref="ExitCode"/> 1, 3 and 0.
    /// </summary>
    public string Verdict => Control != "passed" ? Control
        : Candidates.Any(c => c.Verdict == "violation") ? "violation"
        : !Complete || !Candidates.Any(c => c.Verdict == "passed") || Candidates.Any(c => c.Verdict == "incomplete")
            ? "incomplete" : "passed";

    public int ExitCode => Verdict switch { "passed" => 0, "violation" => 1, _ => 3 };

    // Definitions hold printable ASCII only. Writing it unescaped, as Python's json module does, keeps the files of the
    // two SDKs identical when a hypothesis has an apostrophe or angle brackets. The files are JSON, never inline HTML.
    internal static readonly JsonWriterOptions FileOptions = new()
    {
        Indented = true,
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };

    /// <summary>One definition per violating candidate: the explored design with that candidate's faults, named
    /// <c>&lt;name&gt;-finding-N</c>.</summary>
    public IReadOnlyList<Experiment> Findings
    {
        get
        {
            // A candidate's custom kinds ran with registered handlers, including kinds an adapter offered that the
            // design never named.
            string stem = Design.Name.Length > 50 ? Design.Name[..50] : Design.Name;
            return Candidates.Where(c => c.Verdict == "violation").Select((c, i) => Design.Derive(c.Faults,
                c.Faults.Select(f => f.Kind).Where(k => !Experiment.IsBuiltIn(k)).ToHashSet(StringComparer.Ordinal),
                name: $"{stem}-finding-{i + 1}")).ToArray().AsReadOnly();
        }
    }

    /// <summary>The <c>explore.json</c> document, in the canonical encoding for <see cref="Experiment.V3"/>
    /// (ADR 0080).</summary>
    public string ToJson() => Design.ApiVersion == Experiment.V3 ? CanonicalJson.Write(ToJson(indented: false))
        : ToJson(indented: true);

    internal string ToJson(bool indented)
    {
        using var buffer = new MemoryStream();
        using (var w = new Utf8JsonWriter(buffer, FileOptions with { Indented = indented }))
        {
            w.WriteStartObject();
            w.WriteString("apiVersion", Design.ApiVersion);
            w.WriteString("name", Design.Name);
            w.WriteString("target", Design.Target);
            w.WriteString("variant", Variant);
            w.WriteNumber("depth", Depth);
            w.WriteNumber("budget", Budget);
            if (Design.ApiVersion == Experiment.V3 && Work is { } work) w.WriteNumber("work", work);
            w.WriteString("control", Control);
            w.WriteBoolean("complete", Complete);
            if (Design.ApiVersion == Experiment.V3 && Halt is { } halt) w.WriteString("halt", halt);
            if (Design.ApiVersion == Experiment.V3 && StoppedAt is { } at) w.WriteNumber("stoppedAt", at);
            w.WriteString("verdict", Verdict);
            w.WriteStartArray("candidates");
            foreach (var c in Candidates) WriteCandidate(w, c, Design.ApiVersion == Experiment.V3);
            w.WriteEndArray();
            w.WriteStartArray("findings");
            for (int n = 1; n <= Candidates.Count; n++)
                if (Candidates[n - 1].Verdict == "violation") w.WriteNumberValue(n);
            w.WriteEndArray();
            w.WriteStartArray("varied");
            foreach (var v in Varied) WriteVaried(w, v);
            w.WriteEndArray();
            if (Boundary is { } b) WriteBoundary(w, b);
            w.WritePropertyName("design");
            Design.Definition(redact: true).WriteTo(w);
            if (Design.ApiVersion == Experiment.V3)
            {
                (Registered ?? throw new InvalidOperationException(
                    $"A {Experiment.V3} exploration states what the host registered.")).Write(w);
                w.WriteStartObject("manifest");
                foreach (var (key, value) in Manifest) w.WriteString(key, value);
                w.WriteEndObject();
            }
            w.WriteEndObject();
        }
        return Encoding.UTF8.GetString(buffer.ToArray());
    }

    /// <summary>The bytes a part takes in a compact <c>explore.json</c>, with the comma before it, as Python's
    /// <c>json.dumps</c> writes it, only in ASCII, so that every SDK stops a search at the same candidate.</summary>
    internal static int SizeOf(Action<Utf8JsonWriter> write)
    {
        using var buffer = new MemoryStream();
        using (var w = new Utf8JsonWriter(buffer, FileOptions with { Indented = false })) write(w);
        return PythonJson.Write(Encoding.UTF8.GetString(buffer.ToArray()), PythonJson.Layout.Compact).Length + 1;
    }

    internal static void WriteCandidate(Utf8JsonWriter w, Candidate c, bool v3)
    {
        w.WriteStartObject();
        w.WriteStartArray("faults");
        foreach (var f in c.Faults) WriteFault(w, f);
        w.WriteEndArray();
        w.WriteString("verdict", c.Verdict);
        w.WriteStartObject("treatments");
        w.WriteNumber("passed", c.Treatments.Passed);
        w.WriteNumber("failed", c.Treatments.Failed);
        w.WriteNumber("missed", c.Treatments.Missed);
        w.WriteEndObject();
        if (v3)
        {
            w.WriteStartArray("exposures");
            foreach (var x in c.Exposures)
            {
                w.WriteStartObject();
                w.WriteNumber("applied", x.Applied);
                w.WriteNumber("ineffective", x.Ineffective);
                w.WriteNumber("unknown", x.Unknown);
                w.WriteEndObject();
            }
            w.WriteEndArray();
            w.WriteNumber("exposed", c.Exposed);
        }
        w.WriteStartArray("issues");
        foreach (var issue in c.Issues) w.WriteStringValue(issue);
        w.WriteEndArray();
        w.WriteStartArray("evidence");
        foreach (var row in c.Evidence) WriteRow(w, row);
        w.WriteEndArray();
        w.WriteEndObject();
    }

    // A candidate's fault as explore.json writes it: an outage of a domain from a call, a failure that lasts from a
    // call (#76), or an effect at one call.
    internal static void WriteFault(Utf8JsonWriter w, Fault f)
    {
        w.WriteStartObject();
        if (f.Kind == "outage")
        {
            w.WriteString("kind", f.Kind);
            w.WriteString("domain", f.Domain);
            w.WriteNumber("start", f.Start);
            w.WriteNumber("limit", f.Limit);
            if (f.Ms is { } duration) w.WriteNumber("ms", duration);
            if (f.Until is { } until) w.WriteString("until", until);
        }
        else if (f.Invocation is null)
        {
            w.WriteString("operation", f.Operation);
            w.WriteString("kind", f.Kind);
            w.WriteString("agent", f.Agent);
            w.WriteNumber("start", f.Start);
            w.WriteNumber("limit", f.Limit);
        }
        else
        {
            w.WriteString("operation", f.Operation);
            w.WriteString("kind", f.Kind);
            w.WriteString("agent", f.Agent);
            w.WriteNumber("invocation", f.Invocation.Value);
            if (f.Ms is { } ms) w.WriteNumber("ms", ms);
            if (f.Value is { } value) w.WriteString("value", value);
            if (f.Calls is { } calls) w.WriteNumber("calls", calls);
        }
        w.WriteEndObject();
    }

    internal static void WriteVaried(Utf8JsonWriter w, VariedCall v)
    {
        w.WriteStartObject();
        w.WriteNumber("after", v.After);
        w.WriteString("operation", v.Operation);
        w.WriteString("agent", v.Agent);
        w.WriteNumber("invocation", v.Invocation);
        w.WriteNumber("trials", v.Trials);
        w.WriteEndObject();
    }

    // A candidate's fault as the command lines print it: an outage of a domain or a failure that lasts from a call
    // (#76), or an effect at one.
    internal static string Describe(Fault f)
    {
        string limit = f.Limit != 256 ? $", at most {f.Limit} calls" : "";
        if (f.Kind == "outage")
            return $"outage of {f.Domain} from call {f.Start}" + (f.Ms is { } duration ? $" for {duration} ms" : "")
                + (f.Until is { } until ? $" until {until}" : "") + limit;
        if (f.Invocation is null) return $"{f.Kind} on {f.Operation} from call {f.Start} by {f.Agent}{limit}";
        return $"{f.Kind}{(f.Ms is { } ms ? $" {ms} ms" : f.Value is { } value ? $" {value}" : "")}" +
            $"{(f.Calls is { } calls ? $" after {calls} calls" : "")} on {f.Operation} #{f.Invocation} by {f.Agent}";
    }

    internal static void WriteExtension(Utf8JsonWriter w, Extension x)
    {
        w.WriteStartObject();
        w.WriteNumber("after", x.After);
        w.WriteStartArray("rows");
        foreach (var row in x.Rows) WriteRow(w, row);
        w.WriteEndArray();
        w.WriteEndObject();
    }

    internal static void WriteCall(Utf8JsonWriter w, SearchedCall c)
    {
        w.WriteStartObject();
        w.WriteNumber("after", c.After);
        w.WriteString("operation", c.Operation);
        w.WriteString("agent", c.Agent);
        w.WriteNumber("invocation", c.Invocation);
        w.WriteNumber("ordinal", c.Ordinal);
        w.WriteString("capability", c.Capability.ToString().ToLowerInvariant());
        w.WriteBoolean("committed", c.Committed);
        w.WriteBoolean("concurrent", c.Concurrent);
        w.WriteStartArray("offers");
        foreach (var kind in c.Offers) w.WriteStringValue(kind);
        w.WriteEndArray();
        if (c.Phase is { } phase) w.WriteString("phase", FaultPhases.Name(phase));
        w.WriteEndObject();
    }

    private static void WriteBoundary(Utf8JsonWriter w, Boundary b)
    {
        w.WriteStartObject("boundary");
        w.WriteStartArray("baseline");
        foreach (var row in b.Baseline) WriteRow(w, row);
        w.WriteEndArray();
        w.WriteStartArray("extended");
        foreach (var x in b.Extended) WriteExtension(w, x);
        w.WriteEndArray();
        w.WriteStartArray("calls");
        foreach (var c in b.Calls) WriteCall(w, c);
        w.WriteEndArray();
        w.WriteStartArray("alone");
        foreach (var operation in b.Alone) w.WriteStringValue(operation);
        w.WriteEndArray();
        w.WriteNumber("eligible", b.Eligible);
        w.WriteNumber("attempted", b.Attempted);
        w.WriteNumber("passed", b.Passed);
        w.WriteNumber("violation", b.Violation);
        w.WriteNumber("incomplete", b.Incomplete);
        w.WriteNumber("ineffective", b.Ineffective);
        w.WriteNumber("exposed", b.Exposed);
        w.WriteStartObject("omitted");
        w.WriteNumber("incompatible", b.Incompatible);
        w.WriteNumber("superset", b.Superset);
        w.WriteNumber("varied", b.Varied);
        w.WriteNumber("alone", b.Combined);
        w.WriteNumber("budget", b.Budget);
        w.WriteNumber("stopped", b.Stopped);
        w.WriteNumber("size", b.Size);
        w.WriteEndObject();
        w.WriteEndObject();
    }

    // A run.json row, with metrics in ordinal order as both SDKs write them.
    private static void WriteRow(Utf8JsonWriter w, Result row)
    {
        w.WriteStartObject();
        w.WriteNumber("trial", row.Trial);
        w.WriteString("arm", row.Arm);
        w.WriteString("outcome", row.Outcome);
        w.WriteStartArray("issues");
        foreach (var issue in row.Issues) w.WriteStringValue(issue);
        w.WriteEndArray();
        w.WriteStartObject("metrics");
        foreach (var (key, value) in row.Metrics.OrderBy(m => m.Key, StringComparer.Ordinal)) w.WriteNumber(key, value);
        w.WriteEndObject();
        w.WriteStartArray("events");
        foreach (var e in row.Events)
        {
            w.WriteStartObject();
            w.WriteNumber("seq", e.Seq);
            w.WriteString("kind", e.Kind);
            w.WriteString("name", e.Name);
            w.WriteString("agent", e.Agent);
            w.WriteNumber("rule", e.Rule);
            if (e.Call is { } call) w.WriteNumber("call", call);
            if (e.Stop is { } stop) w.WriteBoolean("stop", stop);
            if (e.Exposure is { } exposure) w.WriteString("exposure", exposure);
            if (e.Gather is { } gather) w.WriteBoolean("gather", gather);
            if (e.Time is { } at) w.WriteNumber("time", at);
            w.WriteEndObject();
        }
        w.WriteEndArray();
        if (row.Declared)
        {
            w.WriteStartArray("facts");
            foreach (var f in row.Facts)
            {
                w.WriteStartObject();
                w.WriteString("role", f.Role);
                w.WriteNumber("subject", f.Subject);
                w.WriteNumber("value", f.Value);
                w.WriteNumber("revision", f.Revision);
                w.WriteNumber("actor", f.Actor);
                w.WriteNumber("unit", f.Unit);
                w.WriteNumber("source", f.Source);
                w.WriteBoolean("complete", f.Complete);
                w.WriteNumber("anchor", f.Anchor);
                w.WriteNumber("call", f.Call);
                w.WriteEndObject();
            }
            w.WriteEndArray();
            w.WriteStartArray("decisions");
            foreach (var d in row.Decisions)
            {
                w.WriteStartObject();
                if (d.Passed is { } passed) w.WriteBoolean("passed", passed);
                w.WriteString("reason", d.Reason);
                w.WriteNumber("fact", d.Fact);
                w.WriteNumber("reference", d.Reference);
                w.WriteEndObject();
            }
            w.WriteEndArray();
        }
        w.WriteEndObject();
    }
}

public sealed partial class Runner
{
    // Signals every boundary can raise; the definition's own effects follow them.
    private static readonly string[] Signals = ["fail", "timeout", "response_loss"];

    // Ordinal is the call's number in every arm, or 0 when the arms made it at different ones (#76). Phase is that of
    // the continuing effect the candidate's last fault put on this call, which it already holds; only a later phase
    // goes there (ADR 0066).
    internal sealed record Site(string Operation, string Agent, int Invocation, OperationKind Capability, bool Committed,
        bool Concurrent, IReadOnlySet<string> Offers, int Ordinal = 0, FaultPhase? Phase = null);

    // An arm's row and the facts the engine kept about its calls.
    internal sealed record Arm(Result Row, IReadOnlyDictionary<int, CallFacts> Facts);

    // A fault without its place. A definition's effect keeps its operation and agent: a replace value, for one, is a
    // value of that read's type. A failure that lasts fails up to Limit calls of the site's operation and agent from
    // the site's call on; an outage takes Domain down from there with the Limit, Ms and Until of the definition's
    // rule (#76). A late effect keeps the Calls of the definition's rule (ADR 0064). Phase is where it acts on a call
    // (ADR 0023).
    internal sealed record Effect(string Kind, int? Ms = null, string? Value = null, string? Operation = null,
        string? Agent = null, bool Offered = false, bool Lasts = false, string? Domain = null,
        IReadOnlySet<string>? Members = null, int Limit = 256, string? Until = null, int? Calls = null,
        FaultPhase Phase = FaultPhase.Admit)
    {
        // Whether it belongs there: its operation and agent, if it names them, or a member of the domain it takes
        // down.
        public bool Matches(Site site) => Domain is not null
            ? Members!.Contains(site.Operation)
            : (Operation is null || Operation == site.Operation) && (Agent is null || Agent == site.Agent);

        // Whether it can act there, so that no candidate misses. Only for a site it matches.
        public bool Fits(Site site) => Lasts || Domain is not null ? site.Ordinal > 0
            : Offered ? site.Offers.Contains(Kind) : Kind switch
            {
                "defer" => site.Concurrent,
                "replace" => site.Capability == OperationKind.Read,
                "response_loss" or "late" or "redeliver" => site.Capability == OperationKind.Write && site.Committed,
                _ => true
            };

        // Whether it puts a fault on an operation tried alone.
        public bool Lone(Site site, IReadOnlySet<string> alone) =>
            Domain is not null ? Members!.Overlaps(alone) : alone.Contains(site.Operation);

        // The rule it is at that site.
        public Fault At(Site site) => Domain is not null
            ? new Fault(null!, "outage", null, null, null, 10000, site.Ordinal, 256, Limit, Ms) { Domain = Domain, Until = Until }
            : Lasts
                ? new Fault(site.Operation, Kind, site.Agent, Start: site.Ordinal, Limit: Limit)
                : new Fault(site.Operation, Kind, site.Agent, Invocation: site.Invocation, Ms: Ms, Value: Value) { Calls = Calls };
    }

    // Whether a candidate's fault is on an operation tried alone: its own, or for an outage a member of its domain.
    internal static bool Lone(Fault fault, Experiment experiment, IReadOnlySet<string> alone) => fault.Kind == "outage"
        ? experiment.Domains.Any(d => d.Name == fault.Domain && d.Operations.Any(alone.Contains))
        : alone.Contains(fault.Operation);

    // The effects a search places, in the order it places them at each site: the signals, defer, each registered
    // custom kind, each other effect the definition names and then, in v3alpha1, each failure that lasts and each
    // outage the definition names, in its order (#76). A fail or timeout rule with a limit above 1 and no invocation
    // lasts: it is placed from each call of its operation (and agent, if it names one) on, with its limit. An outage
    // rule is placed from each call into its domain on, with its limit, ms and until. A search places neither unless
    // the definition names it: a fault that does not end would fail every goal the checks set, whatever the agent
    // does. A late rule the definition names is placed, like response_loss, at each call of its write that committed
    // in every arm (ADR 0064), and so is a redeliver rule (ADR 0066). Each effect states its phase, from the custom
    // kinds' phases.
    internal static List<Effect> Effects(Experiment experiment, IEnumerable<string> kinds,
        IReadOnlyDictionary<string, FaultPhase>? phases = null)
    {
        var declared = phases ?? FrozenDictionary<string, FaultPhase>.Empty;
        FaultPhase Phase(string kind) => FaultPhases.OfKind(kind, declared);
        string[] automatic = [.. Signals, "defer"];
        List<Effect> effects = [.. automatic.Select(kind => new Effect(kind, Phase: Phase(kind)))];
        effects.AddRange(kinds.Select(kind => new Effect(kind, Offered: true, Phase: Phase(kind))));
        foreach (var f in experiment.Faults)
            // An outage takes down a domain, not a call; it is placed below.
            if (f.Kind != "outage" && !(automatic.Contains(f.Kind) && f.Ms is null && f.Value is null))
                effects.Add(new Effect(f.Kind, f.Ms, f.Value, f.Operation, f.Agent, Calls: f.Calls, Phase: Phase(f.Kind)));
        if (experiment.ApiVersion != Experiment.V3) return effects;
        foreach (var f in experiment.Faults)
            if (f.Kind == "outage")
                effects.Add(new Effect("outage", f.Ms, Domain: f.Domain,
                    Members: experiment.Domains.First(d => d.Name == f.Domain).Operations.ToHashSet(StringComparer.Ordinal),
                    Limit: f.Limit, Until: f.Until));
            else if (f.Kind is "fail" or "timeout" && f.Limit > 1 && f.Invocation is null)
                effects.Add(new Effect(f.Kind, Operation: f.Operation, Agent: f.Agent, Lasts: true, Limit: f.Limit));
        return effects;
    }

    // Issues that keep a failure from being attributed to the faults: a declared change that left no evidence, and
    // then an unhandled signal or the call cap's stop, which bypass all probes.
    internal static HashSet<string> Blockers(Experiment experiment)
    {
        var blockers = new HashSet<string>(StringComparer.Ordinal);
        for (int i = 0; i < experiment.Checks.Count; i++)
            if (experiment.Checks[i].Kind == "changed") blockers.Add($"missing-{i + 1}");
        if (blockers.Count > 0)
        {
            blockers.Add("unhandled");
            blockers.Add("exhausted");
        }
        return blockers;
    }

    /// <summary>
    /// The order a search proposes fault sets in and what it counts. Frontiers are (prefix, sites) pairs, first in
    /// first out; each proposes its prefix plus one effect at one site, site by site. A proposal already run is
    /// skipped, as is a superset of a finding; a failure that lasts from a call contains the same kind at that call
    /// (#76). A fault on an operation of <c>alone</c> goes only on the empty prefix; added to another it is counted,
    /// not proposed. Both <see cref="ExploreAsync"/> and the reader of its document drive this, so they cannot
    /// disagree about the boundary.
    /// </summary>
    internal sealed class Search
    {
        private readonly IReadOnlyList<Effect> effects;
        private readonly IReadOnlySet<string> alone;
        private readonly int? work;
        public int Examined { get; private set; }
        public string? Cut { get; private set; }
        // A stop already latched at a cut finishes at most the current accounting page. Speculation must not
        // advance into another page while a candidate of this one has yet to commit.
        public bool PageEnd => Examined > 0 && Examined % 128 == 0;
        private readonly HashSet<string> combined = new(StringComparer.Ordinal);
        private readonly Queue<(Fault[] Prefix, IReadOnlyList<Site> Sites)> frontiers = new();
        private IEnumerator<(Fault[] Prefix, Site Site, Effect Effect, HashSet<Fault> Covered)>? current;
        private readonly HashSet<string> seen = new(StringComparer.Ordinal);
        private readonly List<HashSet<Fault>> found = [];
        private readonly HashSet<string> fitting = new(StringComparer.Ordinal);
        private readonly HashSet<string> incompatible = new(StringComparer.Ordinal);
        private readonly HashSet<string> superset = new(StringComparer.Ordinal);
        // Each proposal's faults with the single fault that each failure that lasts contains, as first proposed.
        private readonly Dictionary<string, HashSet<Fault>> covers = new(StringComparer.Ordinal);

        public Search(IReadOnlyList<Effect> effects, IReadOnlySet<string>? alone = null, int? work = null)
        {
            this.effects = effects;
            this.alone = alone ?? new HashSet<string>(StringComparer.Ordinal);
            this.work = work;
        }

        public void Add(Fault[] prefix, IReadOnlyList<Site> sites) => frontiers.Enqueue((prefix, sites));

        private IEnumerable<(Fault[] Prefix, Site Site, Effect Effect, HashSet<Fault> Covered)> Propose(
            (Fault[] Prefix, IReadOnlyList<Site> Sites) frontier)
        {
            var covered = covers.GetValueOrDefault(Key(frontier.Prefix)) ?? new HashSet<Fault>(frontier.Prefix);
            foreach (var site in frontier.Sites)
                foreach (var effect in effects)
                {
                    // A call that holds a continuing effect takes only an effect of a later phase (ADR 0066); the
                    // phases are declared in their order.
                    if (!effect.Matches(site) || (site.Phase is { } held && effect.Phase <= held)) continue;
                    yield return (frontier.Prefix, site, effect, covered);
                }
        }

        /// <summary>The next fault set to run, or null when no frontier has one.</summary>
        public Fault[]? Next(bool speculative = false, Func<bool>? poll = null)
        {
            while (true)
            {
                if (Cut is not null || (speculative && PageEnd)) return null;
                if (current is null)
                {
                    if (!frontiers.TryDequeue(out var frontier)) return null;
                    current = Propose(frontier).GetEnumerator();
                }
                if (!current.MoveNext())
                {
                    current.Dispose();
                    current = null;
                    continue;
                }
                // At the exact limit, peek only for existence before charging a placement.
                if (Examined == work)
                {
                    Cut = "work";
                    return null;
                }
                if (poll?.Invoke() == true)
                {
                    Cut = "stop";
                    return null;
                }
                Examined++;
                var (prefix, site, effect, basis) = current.Current;
                var fault = effect.At(site);
                Fault[] proposal = [.. prefix, fault];
                string key = Key(proposal);
                if (!effect.Fits(site))
                {
                    incompatible.Add(key);
                    continue;
                }
                if (prefix.Length > 0 && effect.Lone(site, alone))
                {
                    combined.Add(key);
                    continue;
                }
                fitting.Add(key);
                if (seen.Contains(key)) continue;
                HashSet<Fault> covered = [.. basis, fault];
                if (effect.Lasts)
                    covered.Add(new Fault(site.Operation, effect.Kind, site.Agent, Invocation: site.Invocation));
                if (found.Any(f => f.IsSubsetOf(covered)))
                {
                    superset.Add(key);
                    continue;
                }
                covers.TryAdd(key, covered);
                seen.Add(key);
                return proposal;
            }
        }

        public void Ran(Fault[] faults, string verdict)
        {
            seen.Add(Key(faults));
            if (verdict == "violation") found.Add([.. faults]);
        }

        /// <summary>Whether a reserved proposal became a superset of a finding committed while it ran.</summary>
        public bool BecameSuperset(Fault[] faults)
        {
            string key = Key(faults);
            var covered = covers.GetValueOrDefault(key) ?? new HashSet<Fault>(faults);
            if (!found.Any(f => f.IsSubsetOf(covered))) return false;
            superset.Add(key);
            return true;
        }

        /// <summary>Pending proposals, including lookahead, against committed findings only.</summary>
        public int Drain(IEnumerable<Fault[]>? buffered = null, Func<bool>? stop = null, int? stoppedAt = null,
            CancellationToken cancellationToken = default)
        {
            int pending = buffered?.Count(f => !BecameSuperset(f)) ?? 0;
            bool latched = stop?.Invoke() == true;
            bool Interrupted()
            {
                cancellationToken.ThrowIfCancellationRequested();
                return stoppedAt is not null ? Examined == stoppedAt : latched ? PageEnd : stop?.Invoke() == true;
            }
            while (Next(poll: Interrupted) is not null) pending++;
            return pending;
        }

        public string? Halt(string control, IReadOnlyList<Result> baseline, int pending, bool over, bool sized)
        {
            if (control == "incomplete" && baseline.Any(StopAborted)) return "stop";
            return Cut ?? (pending == 0 ? null : over ? "budget" : sized ? "size" : "stop");
        }

        public int Superset => superset.Count;

        public int Incompatible => incompatible.Count(key => !fitting.Contains(key));

        public int Combined => combined.Count;
    }

    /// <summary>
    /// Searches the faults <paramref name="experiment"/> allows for minimal sets that violate its checks. Runs the
    /// control arms of the definition's trials once; they must pass and list the calls. Its own treatments are not
    /// candidates, so they do not run. Each candidate replaces the definition's faults
    /// with exact faults, one per call it targets (operation, agent and invocation), and keeps everything else. The
    /// fail, timeout and response_loss signals go on every call, <c>defer</c> on every call made inside a gather with
    /// another member, and each registered custom kind on every call whose adapter offers it
    /// (the HTTP adapter offers <c>cut</c>); each other effect of the definition's faults goes on
    /// every call of that fault's operation (and agent, if it names one). replace goes only on reads and response_loss
    /// only on writes that committed. A candidate that passes is extended, up to <paramref name="depth"/> faults, by the
    /// calls every one of its treatments made after its last injection; calls that only some arms made are recorded in
    /// <see cref="Exploration.Varied"/> instead. At most <paramref name="budget"/> candidates run; supersets of a
    /// violation are skipped. The Runner's stop predicate ends the search early. An <see cref="Experiment.V3"/> search
    /// states the registered operations and kinds and the <paramref name="manifest"/>, with the rules of a run's.
    /// </summary>
    /// <param name="manifest">
    /// Host provenance such as a model or prompt fingerprint, as <see cref="RunAsync"/> takes it; only an
    /// <see cref="Experiment.V3"/> search records one.
    /// </param>
    /// <param name="alone">
    /// Registered operations, such as a model an adapter observes, whose faults are tried only by themselves: no
    /// candidate adds one to another fault and none that holds one is extended, so one search tries the model's faults
    /// alone and combines the tools'. Only an <see cref="Experiment.V3"/> search records them.
    /// </param>
    /// <param name="progress">
    /// Called with the number of candidates recorded after each one, as a command line reports how far a search got.
    /// </param>
    public Task<Exploration> ExploreAsync(Experiment experiment, string variant = "fixed", int depth = 2,
        int budget = 256, CancellationToken cancellationToken = default,
        IReadOnlyDictionary<string, string>? manifest = null, IEnumerable<string>? alone = null,
        Action<int>? progress = null) =>
        ExploreAsync(experiment, variant, depth, budget, cancellationToken, manifest, alone, progress, parallel: 1);

    /// <summary>Search the experiment with optional parallel execution and verified continuation.</summary>
    /// <param name="parallel">The maximum proposals to run at once, from 1 to 64. It does not change the record.</param>
    /// <param name="resume">A previously verified, cut v3 exploration to continue without rerunning its candidates.</param>
    [System.Runtime.CompilerServices.OverloadResolutionPriority(-1)]
    public Task<Exploration> ExploreAsync(Experiment experiment, string variant = "fixed", int depth = 2,
        int budget = 256, CancellationToken cancellationToken = default,
        IReadOnlyDictionary<string, string>? manifest = null, IEnumerable<string>? alone = null,
        Action<int>? progress = null, int parallel = 1, Exploration? resume = null) =>
        ExploreAsync(experiment, variant, depth, budget, cancellationToken, manifest, alone, progress, parallel,
            resume, work: null);

    /// <summary>Explore with a v3 proposal budget, including pruned placements and the drain.</summary>
    /// <param name="work">1 to 1000000, default unlimited or the verified resume's proposal limit.</param>
    [System.Runtime.CompilerServices.OverloadResolutionPriority(-2)]
    public async Task<Exploration> ExploreAsync(Experiment experiment, string variant = "fixed", int depth = 2,
        int budget = 256, CancellationToken cancellationToken = default,
        IReadOnlyDictionary<string, string>? manifest = null, IEnumerable<string>? alone = null,
        Action<int>? progress = null, int parallel = 1, Exploration? resume = null, int? work = null)
    {
        cancellationToken.ThrowIfCancellationRequested();
        IReadOnlyDictionary<string, string> provenance = Provenance(manifest);
        if (depth is < 1 or > Exploration.MaxDepth)
            throw new ArgumentOutOfRangeException(nameof(depth), $"depth must be from 1 to {Exploration.MaxDepth}.");
        if (budget is < 1 or > Exploration.MaxBudget)
            throw new ArgumentOutOfRangeException(nameof(budget), $"budget must be from 1 to {Exploration.MaxBudget}.");
        if (work is < 1 or > Exploration.MaxWork)
            throw new ArgumentOutOfRangeException(null, Exploration.WorkError);
        if (parallel is < 1 or > 64)
            throw new ArgumentOutOfRangeException(nameof(parallel), "parallel must be from 1 to 64.");
        ArgumentNullException.ThrowIfNull(experiment);
        if (work is not null && experiment.ApiVersion != Experiment.V3)
            throw new ArgumentException($"Only a {Experiment.V3} exploration records a work budget");
        if (experiment.Sampling == "independent") throw new ArgumentException(Exploration.Sampled, nameof(experiment));
        if (experiment.Profile is not null) throw new ArgumentException(Exploration.Profiled, nameof(experiment));
        if (manifest is { Count: > 0 } && experiment.ApiVersion != Experiment.V3)
            throw new ArgumentException($"Only a {Experiment.V3} exploration records a manifest.", nameof(manifest));
        string[] lone = [.. (alone ?? []).Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal)];
        if (lone.Length > 0 && experiment.ApiVersion != Experiment.V3)
            throw new ArgumentException($"Only a {Experiment.V3} exploration records the operations it tries alone.",
                nameof(alone));
        if (handlers.Count > Registered.MaxKinds)
            throw new ArgumentException(
                $"A search registers at most {Registered.MaxKinds} custom kinds, the most its record lists.",
                nameof(experiment));
        var target = Resolve(experiment);
        if (lone.Any(o => o is null)) throw new ArgumentNullException(nameof(alone));
        if (lone.FirstOrDefault(o => !target.Operations.ContainsKey(o)) is { } unknown)
            throw new ArgumentException($"Operation '{unknown}' is tried alone but not registered.", nameof(alone));
        var single = lone.ToHashSet(StringComparer.Ordinal);
        var custom = handlers.Keys.ToHashSet(StringComparer.Ordinal);
        bool v3 = experiment.ApiVersion == Experiment.V3;
        if (resume is not null)
        {
            if (!v3) throw new ArgumentException($"Only a {Experiment.V3} exploration can be resumed.", nameof(resume));
            // The search bounds its compact form; the indented one can pass the limit of a checkpoint it accepted.
            byte[] saved = Encoding.UTF8.GetBytes(resume.ToJson(indented: false));
            if (saved.Length > (ReadLimit.Value ?? Exploration.ByteLimit))
                throw new FormatException("Exploration exceeds 128 MiB.");
            resume = Exploration.Parse(saved);
            if (!JsonElement.DeepEquals(experiment.Definition(redact: true), resume.Design.Definition(redact: true)))
                throw new ArgumentException("The resume design differs from the requested design.", nameof(resume));
            if (resume.Design.Target != experiment.Target)
                throw new ArgumentException("The resume target differs from the requested target.", nameof(resume));
            if (resume.Variant != variant)
                throw new ArgumentException("The resume variant differs from the requested variant.", nameof(resume));
            if (resume.Depth != depth)
                throw new ArgumentException("The resume depth differs from the requested depth.", nameof(resume));
            if (resume.Boundary is not { } savedBoundary
                || !savedBoundary.Alone.SequenceEqual(lone, StringComparer.Ordinal))
                throw new ArgumentException("The resume alone set differs from the requested alone set.", nameof(resume));
            if (budget < resume.Candidates.Count)
                throw new ArgumentException("The resume budget is below the saved candidate count.", nameof(budget));
            work ??= resume.Work;
            if (work < resume.Examined)
                throw new ArgumentException("Resume work cannot be below the saved proposal count");
        }
        string[] kinds = [.. handlers.Keys.Order(StringComparer.Ordinal)];
        var stated = v3 ? Registered.Of(target.Operations, handlers) : null;
        if (resume is not null && !stated!.Equals(resume.Registered))
            throw new ArgumentException("The resume registrations differ from the current registrations.", nameof(resume));
        // A stop during the baseline leaves no control verdict to continue from: run the search from its start.
        if (resume is { Control: "incomplete", Halt: "stop" }) resume = null;
        if (resume is { Complete: true } || resume is { Control: not "passed" })
            return resume;
        if (resume is not null) provenance = resume.Manifest;
        // The phases of the registered kinds, which a v3alpha1 search uses to put a second effect on a call that its
        // last one continued.
        var phases = stated?.Kinds;
        bool halted = false;
        // Once seen, by the search or by a running arm, a stop holds: no later proposal starts and no arm goes on, even
        // if the host's predicate changes its answer. Arms run in parallel, so the latch is only ever set.
        bool Stopped()
        {
            if (!halted && (Environment.GetEnvironmentVariable("PERTURB_STOP") == "1" || stop?.Invoke() == true))
                halted = true;
            return halted;
        }
        // The definition's own treatments are not candidates, and one that ended its run would keep the later
        // controls from running (#54). A verified resume already carries those controls.
        var controls = resume is null
            ? (await RunArmsAsync(experiment, controls: true).ConfigureAwait(false)).Arms
            : [.. resume.Baseline.Select(row => new Arm(row, new Dictionary<int, CallFacts>()))];
        string control = resume?.Control ?? (controls.Any(a => a.Row.Outcome == "Failed") ? "violation"
            : controls.Length == experiment.Trials && controls.All(a => a.Row.Outcome == "Passed") ? "passed"
            : "incomplete");
        var search = new Search(Effects(experiment, kinds, phases), single, work);
        var blockers = Blockers(experiment);
        List<Candidate> candidates = [];
        List<VariedCall> varied = [];
        List<SearchedCall> calls = [];
        List<Extension> extended = [];
        var rows = resume?.Baseline ?? controls.Select(a => a.Row).ToArray().AsReadOnly();
        bool complete = control == "passed";
        // The compact explore.json the search has recorded so far, with its counts at their widest: a v3alpha1 search
        // stops before a candidate would take it past what a reader reads (#62).
        long used = 0, limit = SearchLimit.Value ?? Exploration.ByteLimit;
        if (v3)
        {
            var skeleton = new Exploration(experiment, variant, depth, budget, control, [], false, [])
            {
                Boundary = BoundaryOf(rows, [], [], [], new Search([]), 0, 0, 0, alone: lone),
                Registered = stated,
                Manifest = provenance,
                Work = work,
            };
            used = PythonJson.Write(skeleton.ToJson(indented: false), PythonJson.Layout.Compact).Length + Digits;
        }
        int pending = 0;
        bool sized = false;
        if (resume is null && complete)
        {
            var (every, found, others) = Frontier(0, controls);
            used += Parts(found, others);
            Extend([], every, found, others);
        }
        else if (resume is not null)
        {
            var savedCalls = resume.Boundary!.Calls.ToLookup(c => c.After);
            var savedVaried = resume.Varied.ToLookup(v => v.After);
            var savedExtended = resume.Boundary.Extended.ToDictionary(x => x.After);
            SearchedCall[] first = [.. savedCalls[0]];
            VariedCall[] firstVaried = [.. savedVaried[0]];
            used += Parts(first, firstVaried);
            Extend([], SavedSites(first), first, firstVaried);
            foreach (var candidate in resume.Candidates)
            {
                cancellationToken.ThrowIfCancellationRequested();
                var proposal = search.Next();
                if (proposal is null || !proposal.SequenceEqual(candidate.Faults))
                    throw new ArgumentException("The resume candidates do not replay in proposal order.", nameof(resume));
                int number = candidates.Count + 1;
                SearchedCall[] found = [.. savedCalls[number]];
                // The new budget can take more digits than the saved one, so even a saved candidate may no longer fit.
                if (!Record(proposal, candidate, SavedSites(found), found, [.. savedVaried[number]],
                    savedExtended.GetValueOrDefault(number)))
                {
                    Cut([proposal]);
                    break;
                }
            }
        }
        // Proposals run as slots free up and commit in proposal order, each as soon as those before it have.
        var flight = new Queue<(Fault[] Faults, Task<(Candidate Candidate, Run Result, Arm[] Arms)> Work)>();
        using var flightCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        System.Runtime.ExceptionServices.ExceptionDispatchInfo? failure = null;
        try
        {
            while (complete)
            {
                cancellationToken.ThrowIfCancellationRequested();
                // The next proposal's turn, which a serial search would start now. A stop drops what ran ahead of it,
                // completed or not: speculative work has no effect on the record.
                if (candidates.Count >= budget || Stopped())
                {
                    Cut(flight.Select(f => f.Faults));
                    break;
                }
                while (flight.Count < parallel && candidates.Count + flight.Count < budget && !Stopped()
                    && search.Next(v3 && flight.Count > 0, () => v3 && search.PageEnd && Stopped()) is { } next)
                    flight.Enqueue((next, parallel == 1
                        ? RunCandidateAsync(next, cancellationToken)
                        : Task.Run(() => RunInFlightAsync(next), CancellationToken.None)));
                if (flight.Count == 0)
                {
                    Cut([]);
                    break;
                }
                var (faults, execution) = flight.Peek();
                var (candidate, result, arms) = await execution.ConfigureAwait(false);
                cancellationToken.ThrowIfCancellationRequested();
                flight.Dequeue();
                if (search.BecameSuperset(faults)) continue;
                // An arm the stop ended says nothing about its faults; its proposal stays pending.
                if (result.Results.Any(StopAborted) && Stopped())
                {
                    Cut([faults, .. flight.Select(f => f.Faults)]);
                    break;
                }
                int number = candidates.Count + 1;
                bool grows = Extends(candidate);
                var (every, found, others) = grows
                    ? Frontier(number, [.. arms.Where(a => a.Row.Arm == "treatment")])
                    : ([], [], []);
                var later = grows && v3 && experiment.Trials > 1
                    ? new Extension(number, result.Results.Where(r => r.Trial > 1).ToArray().AsReadOnly())
                    : null;
                if (!Record(faults, candidate, every, found, others, later))
                {
                    Cut([faults, .. flight.Select(f => f.Faults)]);
                    break;
                }
                progress?.Invoke(candidates.Count);
            }
        }
        catch when (failure is not null && !cancellationToken.IsCancellationRequested)
        {
            // The proposal that failed, not an earlier one canceled because of it.
            failure.Throw();
            throw;
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw new OperationCanceledException(cancellationToken);
        }
        finally
        {
            if (flight.Count > 0)
            {
                CancelFlight();
                await Task.WhenAll(flight.Select(f => (Task)f.Work))
                    .ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
            }
        }
        cancellationToken.ThrowIfCancellationRequested();
        bool over = candidates.Count >= budget;
        string? halt = search.Halt(control, rows, pending, over, sized);
        return new Exploration(experiment, variant, depth, budget, control, candidates.AsReadOnly(), complete,
            varied.AsReadOnly())
        {
            Boundary = v3
                ? BoundaryOf(rows, extended, calls, candidates, search, varied.Count, over ? pending : 0,
                    over || sized ? 0 : pending, sized ? pending : 0, lone)
                : null,
            Baseline = rows,
            Registered = stated,
            Manifest = v3 ? provenance : FrozenDictionary<string, string>.Empty,
            Work = work,
            Halt = v3 ? halt : null,
            StoppedAt = search.Cut == "stop" ? search.Examined : null,
            Examined = search.Examined,
        };

        async Task<(Run Result, Arm[] Arms)> RunArmsAsync(Experiment design, bool controls = false,
            CancellationToken? token = null)
        {
            List<IReadOnlyDictionary<int, CallFacts>> facts = [];
            var result = await RunCoreAsync(design, variant, null, facts, token ?? cancellationToken, controls, Stopped)
                .ConfigureAwait(false);
            // Arms that share an environment or an agent cannot run at once; any other error is its arm's outcome.
            if (parallel > 1 && result.Results.Select(r => r.Error).OfType<HarnessException>()
                .FirstOrDefault(e => e.Isolation) is { } shared)
                System.Runtime.ExceptionServices.ExceptionDispatchInfo.Throw(shared);
            return (result, [.. result.Results.Zip(facts, (row, calls) => new Arm(row, calls))]);
        }

        async Task<(Candidate Candidate, Run Result, Arm[] Arms)> RunInFlightAsync(Fault[] faults)
        {
            try { return await RunCandidateAsync(faults, flightCancellation.Token).ConfigureAwait(false); }
            catch (Exception error)
            {
                Interlocked.CompareExchange(ref failure,
                    System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(error), null);
                CancelFlight();
                throw;
            }
        }

        void CancelFlight()
        {
            try { flightCancellation.Cancel(); }
            catch (AggregateException) { }
        }

        // A drain never runs a candidate or discovers a new frontier.
        void Cut(IEnumerable<Fault[]> reserved)
        {
            pending = search.Drain(reserved, v3 ? Stopped : null, cancellationToken: cancellationToken);
            complete = pending == 0 && search.Cut is null;
        }

        // Records a candidate, or returns false when it would take explore.json past what a reader reads.
        bool Record(Fault[] faults, Candidate candidate, IReadOnlyList<Site> every, SearchedCall[] found,
            VariedCall[] others, Extension? later)
        {
            int number = candidates.Count + 1;
            if (v3)
            {
                long added = Exploration.SizeOf(w => Exploration.WriteCandidate(w, candidate, true))
                    + (candidate.Verdict == "violation" ? Exploration.SizeOf(w => w.WriteNumberValue(number)) : 0)
                    + Parts(found, others)
                    + (later is { } x ? Exploration.SizeOf(w => Exploration.WriteExtension(w, x)) : 0);
                if (used + added > limit)
                {
                    sized = true;
                    return false;
                }
                used += added;
            }
            candidates.Add(candidate);
            search.Ran(faults, candidate.Verdict);
            Extend(faults, every, found, others);
            if (later is not null) extended.Add(later);
            return true;
        }

        async Task<(Candidate Candidate, Run Result, Arm[] Arms)> RunCandidateAsync(
            Fault[] faults, CancellationToken token)
        {
            var design = experiment.Derive(faults, custom);
            var (result, arms) = await RunArmsAsync(design, token: token).ConfigureAwait(false);
            var treated = result.Results.Where(r => r.Arm == "treatment").ToArray();
            var treatments = new Treatments(treated.Count(r => r.Outcome == "Passed"),
                treated.Count(r => FailedTreatment(r, faults.Length, blockers)),
                treated.Count(r => Missed(r, faults.Length)));
            string verdict = treatments.Failed > 0 ? "violation" : result.Verdict == "passed" ? "passed"
                : Ineffective(result.Results, experiment.Trials) ? "ineffective" : "incomplete";
            List<string> issues = [];
            foreach (var issue in result.Results.Where(r => r.Outcome != "Passed").SelectMany(r => r.Issues))
                if (!issues.Contains(issue)) issues.Add(issue);
            var candidate = new Candidate(Array.AsReadOnly(faults), verdict, issues.AsReadOnly(),
                Evidence(verdict, result.Results, faults.Length, blockers), treatments)
            {
                Exposures = v3 ? Exposures(treated, faults.Length) : [],
                Exposed = v3 ? Exposed(treated, faults.Length) : 0,
            };
            return (candidate, result, arms);
        }

        (List<Site> Every, SearchedCall[] Found, VariedCall[] Others) Frontier(int after, IReadOnlyList<Arm> arms)
        {
            var (every, some) = Sites(arms, target.Operations, phases, experiment.Timed);
            return (every,
                [.. every.Select(s => new SearchedCall(after, s.Operation, s.Agent, s.Invocation, s.Ordinal,
                    s.Capability, s.Committed, s.Concurrent,
                    Array.AsReadOnly(s.Offers.Order(StringComparer.Ordinal).ToArray())) { Phase = s.Phase })],
                [.. some.Select(s => new VariedCall(after, s.Site.Operation, s.Site.Agent, s.Site.Invocation, s.Trials))]);
        }

        static long Parts(SearchedCall[] found, VariedCall[] others) =>
            found.Sum(c => (long)Exploration.SizeOf(w => Exploration.WriteCall(w, c)))
            + others.Sum(v => (long)Exploration.SizeOf(w => Exploration.WriteVaried(w, v)));

        void Extend(Fault[] prefix, IReadOnlyList<Site> every, SearchedCall[] found, VariedCall[] others)
        {
            varied.AddRange(others);
            calls.AddRange(found);
            if (every.Count > 0) search.Add(prefix, every);
        }

        bool Extends(Candidate candidate) => candidate.Verdict == "passed" && candidate.Faults.Count < depth
            && !candidate.Faults.Any(f => Lone(f, experiment, single));

        static Site[] SavedSites(SearchedCall[] saved) => [.. saved.Select(c => new Site(c.Operation, c.Agent,
            c.Invocation, c.Capability, c.Committed, c.Concurrent, c.Offers.ToHashSet(StringComparer.Ordinal),
            c.Ordinal, c.Phase))];
    }

    // An arm that a stop, or a call past the cap, ended.
    private static bool StopAborted(Result row) => row.Outcome == "Aborted" && row.Issues is ["aborted"];

    // The most a reader reads of explore.json (Exploration.ByteLimit), unless a test lowers it for its own flow.
    private static readonly AsyncLocal<int?> SearchLimit = new();

    // The most a resume reads of its checkpoint (Exploration.ByteLimit), unless a test lowers it for its own flow.
    private static readonly AsyncLocal<int?> ReadLimit = new();

    // Six counts add at most four digits each, six more add eight each, and two pending counts stay zero.
    // That leaves 54 bytes for halt and stoppedAt (at most 38) without moving the original size cut.
    private const int Digits = 14 * 9;

    internal static Boundary BoundaryOf(IReadOnlyList<Result> baseline,
        IReadOnlyList<Extension> extended, IReadOnlyList<SearchedCall> calls, IReadOnlyList<Candidate> candidates,
        Search search, int varied, int budget, int stopped, int size = 0, IReadOnlyList<string>? alone = null) =>
        new(baseline.ToArray().AsReadOnly(), extended.ToArray().AsReadOnly(),
            calls.ToArray().AsReadOnly(),
            candidates.Count + search.Superset + budget + stopped + size, candidates.Count,
            candidates.Count(c => c.Verdict == "passed"), candidates.Count(c => c.Verdict == "violation"),
            candidates.Count(c => c.Verdict == "incomplete"), candidates.Count(c => c.Verdict == "ineffective"),
            candidates.Count(c => c.Exposed > 0), search.Incompatible, search.Superset, varied, budget, stopped, size)
        {
            Alone = (alone ?? []).ToArray().AsReadOnly(),
            Combined = search.Combined,
        };

    // A treatment that changed nothing: Not Exercised only because rules that fired never applied (unexposed-N), and
    // every injection of those rules was ineffective, never unknown (#50).
    internal static bool Idle(Result row)
    {
        if (row.Arm != "treatment" || row.Outcome != "Not Exercised" || row.Issues.Count == 0
            || !row.Issues.All(i => i.StartsWith("unexposed-", StringComparison.Ordinal)))
            return false;
        var rules = row.Issues.Select(i => int.Parse(i["unexposed-".Length..], CultureInfo.InvariantCulture))
            .ToHashSet();
        return row.Events.Where(e => e.Kind == "inject" && rules.Contains(e.Rule))
            .All(e => e.Exposure == "ineffective");
    }

    // Every control passed and every treatment changed nothing (#50).
    internal static bool Ineffective(IReadOnlyList<Result> rows, int trials)
    {
        var controls = rows.Where(r => r.Arm == "control").ToArray();
        var treated = rows.Where(r => r.Arm == "treatment").ToArray();
        return controls.Length == trials && treated.Length == trials && controls.All(r => r.Outcome == "Passed")
            && treated.All(Idle);
    }

    // The treatments in which every rule applied.
    internal static int Exposed(IEnumerable<Result> treated, int size) => treated.Count(r => r.Arm == "treatment"
        && r.Events.Where(e => e.Kind == "inject" && e.Exposure == "applied").Select(e => e.Rule).Distinct().Count(rule
            => rule >= 1 && rule <= size) == size);

    internal static string Key(IEnumerable<Fault> faults) => string.Join('\n', faults
        .Select(f => $"{f.Operation} {f.Agent} {f.Invocation} {f.Kind} {f.Ms} {f.Value} {f.Start} {f.Limit} {f.Domain} {f.Until} {f.Calls}")
        .Order(StringComparer.Ordinal));

    // Each rule's treatments by what its injections did there (#76).
    internal static Exposure[] Exposures(IEnumerable<Result> treated, int size)
    {
        var counts = new int[size, 3];
        foreach (var row in treated.Where(r => r.Arm == "treatment"))
            foreach (var (rule, exposure) in ShownExposures(row))
                counts[rule - 1, exposure switch { "applied" => 0, "ineffective" => 1, _ => 2 }]++;
        return [.. Enumerable.Range(0, size).Select(i => new Exposure(counts[i, 0], counts[i, 1], counts[i, 2]))];
    }

    // What each rule injected in a treatment did there: applied if one of its injections applied, else unknown if one
    // stayed unknown, else ineffective. Rules without a stated exposure are left out.
    internal static Dictionary<int, string> ShownExposures(Result row)
    {
        var shown = new Dictionary<int, string>();
        foreach (var e in row.Events)
            if (e.Kind == "inject" && e.Exposure is { } exposure)
                shown[e.Rule] = shown.GetValueOrDefault(e.Rule) is { } held && Rank(held) <= Rank(exposure)
                    ? held : exposure;
        return shown;

        static int Rank(string exposure) => exposure switch { "applied" => 0, "unknown" => 1, _ => 2 };
    }

    // A rule that did not fire, or in v3alpha1 never applied, cannot be credited with a failure. An unhandled signal,
    // or the call cap after a broken calls check (#77), ends the arm before evaluation can add miss-N or unexposed-N
    // issues.
    internal static bool Missed(Result row, int size) => row.Issues is ["unhandled"] or [.., "exhausted"]
        ? row.Events.Where(e => e.Kind == "inject" && e.Exposure is null or "applied").Select(e => e.Rule).Distinct().Count() < size
        : row.Issues.Any(i => i.StartsWith("miss-", StringComparison.Ordinal)
            || i.StartsWith("unexposed-", StringComparison.Ordinal));

    // Require injection and any declared change evidence before attribution.
    internal static bool FailedTreatment(Result row, int size, IReadOnlySet<string> blockers) =>
        row.Arm == "treatment" && row.Outcome == "Failed" && !Missed(row, size) && !blockers.Overlaps(row.Issues);

    // The rows of the first trial that shows the verdict; for a pass, the first trial.
    private static IReadOnlyList<Result> Evidence(string verdict, IReadOnlyList<Result> rows, int size,
        IReadOnlySet<string> blockers)
    {
        var shown = rows.FirstOrDefault(r => verdict switch
        {
            "violation" => FailedTreatment(r, size, blockers),
            "passed" => true,
            _ => r.Outcome != "Passed"
        });
        return shown is null ? [] : rows.Where(r => r.Trial == shown.Trial).ToArray().AsReadOnly();
    }

    // The calls each arm made after its own last injection, first appearance first: those every arm made, and those
    // only some made, with how many. A call is the k-th invocation of its operation by its agent, counted from the
    // start. A write is committed, a call concurrent (made inside a gather with another member) and a kind offered
    // there when that holds in every arm; its ordinal is its number among the arm's calls when that is the same in
    // every arm (#76). With phases, a v3alpha1 search's, the same call comes first when every arm's last injection, the
    // candidate's last fault at its exact call, continued that call: its phase is set, and only a later phase goes
    // there (ADR 0066). A delay counts only in a timed arm, where it moves the clock.
    internal static (List<Site> Every, List<(Site Site, int Trials)> Some) Sites(IReadOnlyList<Arm> arms,
        IReadOnlyDictionary<string, OperationKind> operations, IReadOnlyDictionary<string, FaultPhase>? phases = null,
        bool timed = false)
    {
        List<(string Operation, string Agent, int Invocation)> order = [];
        var made = new Dictionary<(string, string, int), int>();
        var commits = new Dictionary<(string, string, int), int>();
        var concurrent = new Dictionary<(string, string, int), int>();
        var offers = new Dictionary<(string, string, int), HashSet<string>>();
        var ordinals = new Dictionary<(string, string, int), HashSet<int>>();
        var none = new CallFacts(false, FrozenSet<string>.Empty);
        // The call each arm's last injection continued, with its phase, and what each arm showed there. The fault is
        // exact, so every arm that continued names one call.
        List<((string Operation, string Agent, int Invocation) Call, FaultPhase Phase)?> same = [];
        List<(int Ordinal, CallFacts Facts)> kept = [];
        foreach (var (row, facts) in arms)
        {
            var injection = row.Events.LastOrDefault(e => e.Kind == "inject");
            int last = injection?.Seq ?? 0;
            var hit = phases is not null && injection is { Stop: false } && (timed || injection.Name != "delay")
                ? injection
                : null;
            (string, string, int)? held = null;
            var counts = new Dictionary<(string, string), int>();
            int ordinal = 0;
            foreach (var e in row.Events)
            {
                if (e.Kind != "call") continue;
                ordinal++;
                int n = counts[(e.Name, e.Agent)] = counts.GetValueOrDefault((e.Name, e.Agent)) + 1;
                if (hit is not null && e.Seq == hit.Call)
                {
                    held = (e.Name, e.Agent, n);
                    kept.Add((ordinal, facts.GetValueOrDefault(e.Seq, none)));
                }
                if (e.Seq <= last) continue;
                var key = (e.Name, e.Agent, n);
                if (made.TryAdd(key, 1)) order.Add(key);
                else made[key]++;
                var fact = facts.GetValueOrDefault(e.Seq, none);
                commits[key] = commits.GetValueOrDefault(key) + (fact.Committed ? 1 : 0);
                concurrent[key] = concurrent.GetValueOrDefault(key) + (fact.Concurrent ? 1 : 0);
                if (offers.TryGetValue(key, out var offered)) offered.IntersectWith(fact.Offers);
                else offers[key] = new(fact.Offers, StringComparer.Ordinal);
                if (ordinals.TryGetValue(key, out var at)) at.Add(ordinal);
                else ordinals[key] = [ordinal];
            }
            same.Add(hit is null || held is not { } call ? null : (call, FaultPhases.OfKind(hit.Name, phases!)));
        }
        List<Site> every = [];
        List<(Site, int)> some = [];
        if (same.Count > 0 && same[0] is { } only && !same.Contains(null))
        {
            var places = kept.Select(k => k.Ordinal).ToHashSet();
            var offered = new HashSet<string>(kept[0].Facts.Offers, StringComparer.Ordinal);
            foreach (var (_, f) in kept) offered.IntersectWith(f.Offers);
            // response_loss, the one effect of the last phase, ends its call.
            every.Add(new Site(only.Call.Operation, only.Call.Agent, only.Call.Invocation, operations[only.Call.Operation],
                kept.All(k => k.Facts.Committed), kept.All(k => k.Facts.Concurrent), offered,
                places.Count == 1 ? places.Single() : 0, only.Phase));
        }
        foreach (var key in order)
        {
            var site = new Site(key.Operation, key.Agent, key.Invocation, operations[key.Operation],
                commits[key] == arms.Count, concurrent[key] == arms.Count, offers[key],
                ordinals[key].Count == 1 ? ordinals[key].Single() : 0);
            if (made[key] == arms.Count) every.Add(site);
            else some.Add((site, made[key]));
        }
        return (every, some);
    }
}

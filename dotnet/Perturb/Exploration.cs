using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;

namespace Perturb;

/// <summary>
/// One explored fault set, its run's verdict and the issues of its arms that did not pass. <c>Evidence</c> holds the
/// rows of the first trial that shows the verdict: one with a Failed arm for a violation, one with an arm that did not
/// pass for an incomplete run, and the first trial for a pass.
/// </summary>
public sealed record Candidate(IReadOnlyList<Fault> Faults, string Verdict, IReadOnlyList<string> Issues,
    IReadOnlyList<Result> Evidence);

/// <summary>
/// The fault sets <see cref="Runner.ExploreAsync"/> ran, in order, and what they found. <c>Control</c> is the verdict of
/// the definition's control arms, which must pass before any fault runs. <c>Complete</c> is false when the budget or a
/// stop ended the search before every candidate up to <c>Depth</c> faults ran.
/// </summary>
public sealed record Exploration(Experiment Design, string Variant, int Depth, int Budget, string Control,
    IReadOnlyList<Candidate> Candidates, bool Complete)
{
    /// <summary>The most faults one candidate combines, as a definition holds at most 16.</summary>
    public const int MaxDepth = 16;
    /// <summary>The most candidates one exploration runs.</summary>
    public const int MaxBudget = 10000;

    /// <summary>
    /// <c>violation</c> when a candidate (or the control) has a Failed arm, <c>incomplete</c> when the search or a
    /// candidate did not finish, else <c>passed</c>. They match <see cref="ExitCode"/> 1, 3 and 0.
    /// </summary>
    public string Verdict => Control != "passed" ? Control
        : Candidates.Any(c => c.Verdict == "violation") ? "violation"
        : !Complete || Candidates.Any(c => c.Verdict == "incomplete") ? "incomplete" : "passed";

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
            var custom = Design.Faults.Select(f => f.Kind).Where(k => !Experiment.IsBuiltIn(k)).ToHashSet(StringComparer.Ordinal);
            string stem = Design.Name.Length > 50 ? Design.Name[..50] : Design.Name;
            return Candidates.Where(c => c.Verdict == "violation").Select((c, i) => Experiment.Create($"{stem}-finding-{i + 1}",
                Design.Target, Design.Hypothesis, c.Faults, Design.Checks, Design.Trials, Design.Seed, Design.MaxCalls,
                custom, Design.DeadlineMs)).ToArray().AsReadOnly();
        }
    }

    /// <summary>The <c>explore.json</c> document.</summary>
    public string ToJson() => ToJson(indented: true);

    internal string ToJson(bool indented)
    {
        using var buffer = new MemoryStream();
        using (var w = new Utf8JsonWriter(buffer, FileOptions with { Indented = indented }))
        {
            w.WriteStartObject();
            w.WriteString("apiVersion", Experiment.Version);
            w.WriteString("name", Design.Name);
            w.WriteString("target", Design.Target);
            w.WriteString("variant", Variant);
            w.WriteNumber("depth", Depth);
            w.WriteNumber("budget", Budget);
            w.WriteString("control", Control);
            w.WriteBoolean("complete", Complete);
            w.WriteString("verdict", Verdict);
            w.WriteStartArray("candidates");
            foreach (var c in Candidates)
            {
                w.WriteStartObject();
                w.WriteStartArray("faults");
                foreach (var f in c.Faults)
                {
                    w.WriteStartObject();
                    w.WriteString("operation", f.Operation);
                    w.WriteString("kind", f.Kind);
                    w.WriteString("agent", f.Agent);
                    w.WriteNumber("invocation", f.Invocation ?? 0);
                    if (f.Ms is { } ms) w.WriteNumber("ms", ms);
                    if (f.Value is { } value) w.WriteString("value", value);
                    w.WriteEndObject();
                }
                w.WriteEndArray();
                w.WriteString("verdict", c.Verdict);
                w.WriteStartArray("issues");
                foreach (var issue in c.Issues) w.WriteStringValue(issue);
                w.WriteEndArray();
                w.WriteStartArray("evidence");
                foreach (var row in c.Evidence) WriteRow(w, row);
                w.WriteEndArray();
                w.WriteEndObject();
            }
            w.WriteEndArray();
            w.WriteStartArray("findings");
            for (int n = 1; n <= Candidates.Count; n++)
                if (Candidates[n - 1].Verdict == "violation") w.WriteNumberValue(n);
            w.WriteEndArray();
            w.WritePropertyName("design");
            Design.Definition(redact: true).WriteTo(w);
            w.WriteEndObject();
        }
        return Encoding.UTF8.GetString(buffer.ToArray());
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
            w.WriteEndObject();
        }
        w.WriteEndArray();
        w.WriteEndObject();
    }
}

public sealed partial class Runner
{
    // Signals every boundary can raise; the definition's own effects follow them.
    private static readonly string[] Signals = ["fail", "timeout", "response_loss"];

    private sealed record Site(string Operation, string Agent, int Invocation, OperationKind Capability, bool Committed);

    // A fault without its place. A definition's effect keeps its operation and agent: a replace value, for one, is a
    // value of that read's type.
    private sealed record Effect(string Kind, int? Ms = null, string? Value = null, string? Operation = null,
        string? Agent = null)
    {
        // Whether it belongs there and can fire there, so that no candidate misses.
        public bool Fits(Site site) => (Operation is null || Operation == site.Operation)
            && (Agent is null || Agent == site.Agent) && Kind switch
            {
                "replace" => site.Capability == OperationKind.Read,
                "response_loss" => site.Capability == OperationKind.Write && site.Committed,
                _ => true
            };
    }

    /// <summary>
    /// Searches the faults <paramref name="experiment"/> allows for minimal sets that violate its checks. Runs the
    /// definition once; its control arms must pass and list the calls. Each candidate replaces the definition's faults
    /// with exact faults, one per call it targets (operation, agent and invocation), and keeps everything else. The
    /// fail, timeout and response_loss signals go on every call; each other effect of the definition's faults goes on
    /// every call of that fault's operation (and agent, if it names one). replace goes only on reads and response_loss
    /// only on writes that committed. A candidate that passes is extended, up to <paramref name="depth"/> faults, by the
    /// calls its own treatment made after its last injection. At most <paramref name="budget"/> candidates run;
    /// supersets of a violation are skipped. The Runner's stop predicate ends the search early.
    /// </summary>
    public async Task<Exploration> ExploreAsync(Experiment experiment, string variant = "fixed", int depth = 2,
        int budget = 256, CancellationToken cancellationToken = default)
    {
        if (depth is < 1 or > Exploration.MaxDepth)
            throw new ArgumentOutOfRangeException(nameof(depth), $"depth must be from 1 to {Exploration.MaxDepth}.");
        if (budget is < 1 or > Exploration.MaxBudget)
            throw new ArgumentOutOfRangeException(nameof(budget), $"budget must be from 1 to {Exploration.MaxBudget}.");
        var target = Resolve(experiment);
        var custom = handlers.Keys.ToHashSet(StringComparer.Ordinal);
        var baseline = await RunAsync(experiment, variant, cancellationToken).ConfigureAwait(false);
        var controls = baseline.Results.Where(r => r.Arm == "control").ToArray();
        string control = controls.All(r => r.Outcome == "Passed") ? "passed"
            : controls.Any(r => r.Outcome == "Failed") ? "violation" : "incomplete";
        List<Effect> effects = [.. Signals.Select(kind => new Effect(kind))];
        foreach (var f in experiment.Faults)
            if (!(Signals.Contains(f.Kind) && f.Ms is null && f.Value is null))
                effects.Add(new Effect(f.Kind, f.Ms, f.Value, f.Operation, f.Agent));
        var queue = new Queue<Fault[]>();
        var seen = new HashSet<string>(StringComparer.Ordinal);
        List<Candidate> candidates = [];
        List<HashSet<Fault>> found = [];
        bool complete = control == "passed";
        if (complete) Extend([], controls);
        while (queue.TryDequeue(out var faults))
        {
            if (found.Any(f => f.IsSubsetOf(faults))) continue;
            if (candidates.Count >= budget || stop?.Invoke() == true)
            {
                complete = false;
                break;
            }
            var design = Experiment.Create(experiment.Name, experiment.Target, experiment.Hypothesis, faults,
                experiment.Checks, experiment.Trials, experiment.Seed, experiment.MaxCalls, custom, experiment.DeadlineMs);
            var result = await RunAsync(design, variant, cancellationToken).ConfigureAwait(false);
            List<string> issues = [];
            foreach (var issue in result.Results.Where(r => r.Outcome != "Passed").SelectMany(r => r.Issues))
                if (!issues.Contains(issue)) issues.Add(issue);
            candidates.Add(new Candidate(Array.AsReadOnly(faults), result.Verdict, issues.AsReadOnly(),
                Evidence(result)));
            if (result.Verdict == "violation") found.Add([.. faults]);
            else if (result.Verdict == "passed" && faults.Length < depth)
                Extend(faults, result.Results.Where(r => r.Arm == "treatment"));
        }
        return new Exploration(experiment, variant, depth, budget, control, candidates.AsReadOnly(), complete);

        void Extend(Fault[] prefix, IEnumerable<Result> arms)
        {
            foreach (var site in Sites(arms, target.Operations))
                foreach (var effect in effects.Where(e => e.Fits(site)))
                {
                    Fault[] faults = [.. prefix, new Fault(site.Operation, effect.Kind, site.Agent,
                        Invocation: site.Invocation, Ms: effect.Ms, Value: effect.Value)];
                    if (seen.Add(Key(faults))) queue.Enqueue(faults);
                }
        }
    }

    private static string Key(IEnumerable<Fault> faults) => string.Join('\n', faults
        .Select(f => $"{f.Operation} {f.Agent} {f.Invocation} {f.Kind} {f.Ms} {f.Value}").Order(StringComparer.Ordinal));

    // The rows of the first trial that shows the run's verdict; for a pass, the first trial.
    private static IReadOnlyList<Result> Evidence(Run run)
    {
        var shown = run.Results.FirstOrDefault(r => run.Verdict switch
        {
            "violation" => r.Outcome == "Failed",
            "passed" => true,
            _ => r.Outcome != "Passed"
        });
        return shown is null ? [] : run.Results.Where(r => r.Trial == shown.Trial).ToArray().AsReadOnly();
    }

    // The calls after each arm's last injection, first appearance first. A call is the k-th invocation of its operation
    // by its agent, counted from the start.
    private static List<Site> Sites(IEnumerable<Result> arms, IReadOnlyDictionary<string, OperationKind> operations)
    {
        List<Site> sites = [];
        var index = new Dictionary<(string, string, int), int>();
        foreach (var arm in arms)
        {
            int last = arm.Events.Where(e => e.Kind == "inject").Select(e => e.Seq).DefaultIfEmpty(0).Max();
            var counts = new Dictionary<(string, string), int>();
            int current = -1;
            foreach (var e in arm.Events)
            {
                if (e.Kind == "call")
                {
                    int n = counts[(e.Name, e.Agent)] = counts.GetValueOrDefault((e.Name, e.Agent)) + 1;
                    current = -1;
                    if (e.Seq > last && index.TryAdd((e.Name, e.Agent, n), sites.Count))
                    {
                        current = sites.Count;
                        sites.Add(new Site(e.Name, e.Agent, n, operations[e.Name], false));
                    }
                }
                // Calls are serialized, so a commit belongs to the latest call.
                else if (e.Kind == "commit" && current >= 0) sites[current] = sites[current] with { Committed = true };
            }
        }
        return sites;
    }
}

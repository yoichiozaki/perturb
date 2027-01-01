using System.Collections.Concurrent;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Perturb;

/// <summary>
/// A tool the agent offers its model, as its framework describes it. <see cref="ReadOnly"/> is structured metadata,
/// such as MCP's <c>readOnlyHint</c>, or null when the framework states nothing.
/// </summary>
public sealed record Tool(string Name, string Description = "", JsonElement? Parameters = null, bool? ReadOnly = null)
{
    /// <summary>The sub-agent whose calls these are, or null for the harness's own agent.</summary>
    public string? Agent { get; init; }
}

/// <summary>
/// The harness was used in a way that cannot give evidence, such as an agent built once and reused across arms, or a
/// rule that measured a value it cannot judge. The arm ends as Infrastructure Error; summaries print this message,
/// which never holds the agent's data.
/// </summary>
public sealed class HarnessException(string message) : Exception(message)
{
    /// <summary>
    /// Whether a factory broke arm isolation: it returned an environment or agent of an earlier arm, or one whose
    /// identity cannot be followed. A parallel search is refused for it, whichever arm it happened in.
    /// </summary>
    internal bool Isolation { get; init; }
}

/// <summary>
/// A business rule measured on the environment. An invariant must hold in every arm; a goal must hold in every
/// control, so an agent that does nothing cannot pass, and is not judged under a fault.
/// </summary>
public sealed partial record Rule(string Id, string Text, bool Goal, int? AtMost, int? AtLeast)
{
    /// <summary>The largest count a rule measures.</summary>
    public const int MaxMetric = 1_000_000;

    internal const string GoalPrefix = "goal.";
    private const int IdLength = 48;

    public bool Counted => AtMost is not null || AtLeast is not null;

    public string Expected => (AtLeast, AtMost) switch
    {
        ({ } low, { } high) => $"from {low} to {high}",
        (null, { } high) => $"at most {high}",
        ({ } low, null) => $"at least {low}",
        _ => "holds",
    };

    public string Actual(int? value) => value is not { } v ? "not measured"
        : Counted ? v.ToString(System.Globalization.CultureInfo.InvariantCulture) : v == 1 ? "holds" : "broken";

    public bool Holds(int value) => !Counted ? value == 1
        : (AtLeast is not { } low || value >= low) && (AtMost is not { } high || value <= high);

    internal IReadOnlyList<Check> Checks()
    {
        // A goal judges only controls, so every reader recomputes it from the record (ADR 0053).
        string? arm = Goal ? "control" : null;
        if (!Counted) return [new Check("min", Id, 1) { Arm = arm }];
        List<Check> checks = [];
        if (AtLeast is { } low) checks.Add(new Check("min", Id, low) { Arm = arm });
        if (AtMost is { } high) checks.Add(new Check("max", Id, high) { Arm = arm });
        return checks;
    }

    internal int? Metric(bool? value) => value is { } v ? (v ? 1 : 0) : null;

    internal int? Metric(int? value) => value switch
    {
        null => null,
        _ when !Counted => throw new HarnessException(
            $"Rule '{Text}' must return true, false or null, not a count; give atMost or atLeast to bound a count"),
        < 0 or > MaxMetric => throw new HarnessException(
            $"Rule '{Text}' must measure an integer from 0 to {MaxMetric}, not {value}; state a sign as a predicate instead"),
        { } v => v,
    };

    /// <summary>
    /// The id a rule gets from its text: its ASCII words in lower case, joined by hyphens, at most 48 characters. Any
    /// other character separates words, even one whose lower case is ASCII, such as the Kelvin sign; both SDKs compute
    /// it alike.
    /// </summary>
    public static string Slug(string text)
    {
        ArgumentNullException.ThrowIfNull(text);
        string slug = "";
        foreach (Match word in Words().Matches(text))
        {
            string lower = word.Value.ToLowerInvariant();
            string longer = slug.Length > 0 ? $"{slug}-{lower}" : lower;
            if (longer.Length > IdLength) break;
            slug = longer;
        }
        if (slug.Length == 0)
            throw new ArgumentException($"Give the rule '{text}' an id: its text has no ASCII words.", nameof(text));
        if (char.IsAsciiLetter(slug[0])) return slug;
        string prefixed = $"rule-{slug}";
        return prefixed.Length > IdLength ? prefixed[..IdLength] : prefixed;
    }

    [GeneratedRegex("[A-Za-z0-9]+")]
    private static partial Regex Words();
}

/// <summary>
/// How the harness registered a tool: as a <c>Read</c>, a <c>Write</c> (with a commit probe) or an opaque
/// <c>Call</c>, and why: <c>declared</c> by the host, stated by the framework's <c>metadata</c>, or <c>unknown</c>.
/// </summary>
public sealed record Classified(Tool Tool, OperationKind Capability, string Source);

/// <summary>What the harness can test on this agent, and what it cannot.</summary>
public sealed record Capabilities(string Name, string Framework, IReadOnlyList<Classified> Tools,
    IReadOnlyList<string> Seams, IReadOnlyList<string> Stale, int Goals, int Invariants)
{
    /// <summary>
    /// Whether the adapter runs the tool calls of one model answer that the framework runs at once as one gather
    /// (ADR 0067). Init-only, so that the constructor and <c>Deconstruct</c> keep their signatures.
    /// </summary>
    public bool Gathers { get; init; }

    /// <summary>The registered operations: every tool, then every seam as a call.</summary>
    public IReadOnlyDictionary<string, OperationKind> Operations
    {
        get
        {
            var found = new Dictionary<string, OperationKind>(StringComparer.Ordinal);
            foreach (var c in Tools) found[c.Tool.Name] = c.Capability;
            foreach (var seam in Seams) found[seam] = OperationKind.Call;
            return found;
        }
    }

    /// <summary>Each fault family and whether it can reach this agent.</summary>
    public IReadOnlyList<(string Fault, string Status)> Faults
    {
        get
        {
            var writes = Tools.Where(c => c.Capability == OperationKind.Write).Select(c => c.Tool.Name).ToArray();
            bool reads = Tools.Any(c => c.Capability == OperationKind.Read);
            string tools = Tools.Count > 0 ? "supported" : "no tools";
            bool model = Seams.Contains("model");
            string unwired = "model not wired through Perturb";
            return
            [
                ("Tool failure (fail)", tools),
                ("Tool timeout (timeout)", tools),
                ("Lost reply after a commit (response_loss)",
                    writes.Length > 0 ? $"supported on {string.Join(", ", writes)}" : "needs a write tool with a commit probe"),
                ("Stale read (replace)", Stale.Count > 0 ? $"supported on {string.Join(", ", Stale)}"
                    : reads ? "needs a stale fixture" : "needs a read tool and a stale fixture"),
                ("Model errors (fail as 500, timeout, unauthorized 401, forbidden 403; rate_limit 429 on request)",
                    model ? "supported" : unwired),
                ("Model responses (cut, truncate, malformed_arguments, content_filter, prompt_filter, unknown_tool, " +
                    "wrong_type_arguments, repeated_call, refusal, stream_error)",
                    model ? "supported on Chat Completions and Responses" : unwired),
                ("Reordered parallel tool calls (defer)", Tools.Count == 0 ? "no tools"
                    : Gathers ? "supported when the framework runs an answer's tool calls at once"
                    : "unordered: the adapter does not group an answer's tool calls"),
            ];
        }
    }

    /// <summary>What cannot be tested, and how to close each gap.</summary>
    public IReadOnlyList<string> Gaps
    {
        get
        {
            List<string> gaps = [];
            foreach (var c in Tools)
            {
                if (c.Capability == OperationKind.Call && c.Source == "unknown")
                    gaps.Add($"{c.Tool.Name}: side effects unknown, so a lost reply after a commit and a stale read are " +
                        "not explored; declare it in reads or give it a commit probe");
                else if (c.Capability == OperationKind.Call && c.Tool.ReadOnly == false)
                    gaps.Add($"{c.Tool.Name}: its framework says it may write, but it has no commit probe, so a lost " +
                        "reply after a commit is not explored");
            }
            if (!Seams.Contains("model")) gaps.Add("the model is not wired through Perturb: no model fault runs");
            if (Goals == 0)
                gaps.Add("no goal: an agent that does nothing passes every invariant; add a goal that a control must reach");
            if (Invariants == 0) gaps.Add("no invariant: no rule is checked under a fault");
            return gaps;
        }
    }

    public override string ToString()
    {
        int width = Tools.Count == 0 ? 4 : Tools.Max(c => c.Tool.Name.Length);
        var lines = new List<string> { $"Agent: {Name}", "", $"Framework: {Framework}", "", "Tools:" };
        foreach (var c in Tools)
        {
            string capability = Harness.Lower(c.Capability);
            string evidence = c.Capability switch
            {
                OperationKind.Write => "commit probe",
                OperationKind.Read when Stale.Contains(c.Tool.Name) => "stale fixture",
                _ => "",
            };
            string row = $"  {c.Tool.Name.PadRight(width)}  {capability,-5}  {c.Source,-8}  {evidence}".TrimEnd();
            lines.Add(c.Tool.Agent is { } by ? $"{row}  by {by}" : row);
        }
        if (Tools.Count == 0) lines.Add("  none found");
        lines.AddRange(["", "Seams: " + (Seams.Count > 0 ? string.Join(", ", Seams) : "none"), "", "Faults:"]);
        lines.AddRange(Faults.Select(f => $"  {f.Fault}: {f.Status}"));
        lines.AddRange(["", "Gaps:"]);
        lines.AddRange(Gaps.Count > 0 ? Gaps.Select(g => $"  {g}") : ["  none"]);
        return string.Join("\n", lines);
    }
}

/// <summary>
/// What one arm's agent factory receives: the arm's environment and the seams through which Perturb reaches the
/// agent's dependencies. While the harness discovers the agent, <see cref="Discovering"/> is true, there is no trial,
/// and the seams pass everything through unchanged.
/// </summary>
public sealed class Wiring<TEnv>
{
    private readonly Trial? trial;
    private readonly IReadOnlyDictionary<string, Func<TEnv, object?>> commits;
    private readonly IReadOnlyDictionary<string, Func<TEnv, IReadOnlyDictionary<string, object?>, object?>> stale;
    internal readonly List<Tool> Offered = [];
    internal readonly Dictionary<string, IReadOnlyDictionary<string, FaultHandler>> SeamFaults =
        new(StringComparer.Ordinal);
    internal bool Requested { get; private set; }
    internal bool Gathers { get; private set; }

    internal Wiring(string agent, TEnv environment, Trial? trial,
        IReadOnlyDictionary<string, Func<TEnv, object?>> commits,
        IReadOnlyDictionary<string, Func<TEnv, IReadOnlyDictionary<string, object?>, object?>> stale)
    {
        Agent = agent;
        Environment = environment;
        this.trial = trial;
        this.commits = commits;
        this.stale = stale;
    }

    public TEnv Environment { get; }

    /// <summary>The agent name every operation of this harness is recorded under.</summary>
    public string Agent { get; }

    public bool Discovering => trial is null;

    /// <summary>The arm's trial, for adapters; there is none while the harness discovers the agent.</summary>
    public Trial Trial => trial ?? throw new InvalidOperationException(
        "There is no trial while Perturb discovers the agent; check wiring.Discovering first.");

    /// <summary>
    /// Whether this arm can fault <paramref name="operation"/>: false only while the harness discovers the agent. An
    /// adapter wraps a seam only when it is faulted and otherwise passes the dependency through.
    /// </summary>
    public bool Faulted(string operation) => trial is not null;

    /// <summary>
    /// Report the tools the agent offers its model. Framework adapters call it; a tool that is not offered is not
    /// registered, so calling it ends the arm as Infrastructure Error.
    /// </summary>
    public void Offer(IEnumerable<Tool> tools)
    {
        ArgumentNullException.ThrowIfNull(tools);
        Offered.AddRange(tools);
    }

    /// <summary>
    /// Declare that the agent shows its tools only in its first model request. The harness then sends one request
    /// while it discovers the agent; the adapter offers the tools it sees and stops the request before it reaches the
    /// model.
    /// </summary>
    public void Request() => Requested = true;

    /// <summary>
    /// Declare that the adapter runs the tool calls of one model answer that the framework runs at once as one gather,
    /// through <see cref="Port.MemberAsync{T}(int, int, int, Func{CancellationToken, Task{T}}, CancellationToken)"/>, so
    /// that <c>defer</c> can reorder them (ADR 0067). The capabilities report it.
    /// </summary>
    public void Gather() => Gathers = true;

    /// <summary>
    /// Declare a <c>Call</c> operation that an adapter observes, such as the model, with the custom fault kinds the
    /// adapter handles.
    /// </summary>
    public void Seam(string operation, IReadOnlyDictionary<string, FaultHandler>? faults = null) =>
        SeamFaults[Experiment.ValidateLabel(operation)] =
            faults?.ToDictionary(StringComparer.Ordinal) ?? new Dictionary<string, FaultHandler>();

    /// <summary>The commit probes of the write tools, bound to this arm's environment.</summary>
    public IReadOnlyDictionary<string, Func<object?>> Probes() =>
        commits.ToDictionary(p => p.Key, p => (Func<object?>)(() => p.Value(Environment)), StringComparer.Ordinal);

    /// <summary>
    /// The stale fixtures of the read tools, bound to this arm's environment: the answer a replaced read returns, in
    /// the tool's own shape, from the fault's label and the call's arguments.
    /// </summary>
    public IReadOnlyDictionary<string, Func<string, IReadOnlyDictionary<string, object?>, object?>> Fixtures() =>
        stale.ToDictionary(p => p.Key,
            p => (Func<string, IReadOnlyDictionary<string, object?>, object?>)((_, arguments) =>
                p.Value(Environment, arguments)), StringComparer.Ordinal);

    /// <summary>Keeps the 1.x binary signature; source callers bind to the overload with <c>agent</c>.</summary>
    [System.ComponentModel.EditorBrowsable(System.ComponentModel.EditorBrowsableState.Never)]
    public Func<IReadOnlyDictionary<string, object?>, CancellationToken, Task<object?>> Tool(string name,
        Func<IReadOnlyDictionary<string, object?>, CancellationToken, Task<object?>> call, string description) =>
        Tool(name, call, description, null);

    /// <summary>
    /// Offer a tool that a custom agent invokes itself, and return it wired through the arm: each invocation is the
    /// tool's operation, as the harness registered it. A read returns the stale fixture's answer under a
    /// <c>replace</c> fault; a write commits only when its probe's version changes during the call.
    /// <paramref name="agent"/> names the agent of a multi-agent system that calls the tool, when it is not the
    /// harness's agent; the capabilities show it and each call records it. While the harness discovers the agent,
    /// the tool is <paramref name="call"/> itself.
    /// </summary>
    public Func<IReadOnlyDictionary<string, object?>, CancellationToken, Task<object?>> Tool(string name,
        Func<IReadOnlyDictionary<string, object?>, CancellationToken, Task<object?>> call, string description = "",
        string? agent = null)
    {
        ArgumentNullException.ThrowIfNull(name);
        ArgumentNullException.ThrowIfNull(call);
        Offer([new Tool(name, description) { Agent = agent }]);
        if (trial is null) return call;
        if (!trial.Operations.TryGetValue(name, out var kind))
            throw new ArgumentException($"Register tool '{name}' with the Perturb scenario.", nameof(name));
        var port = new Port(trial);
        var probe = commits.GetValueOrDefault(name);
        var fixture = stale.GetValueOrDefault(name);
        string caller = agent ?? Agent;
        var environment = Environment;
        return (arguments, cancellationToken) =>
        {
            ArgumentNullException.ThrowIfNull(arguments);
            Task<object?> Invoke(CancellationToken token) => call(arguments, token);
            return kind switch
            {
                OperationKind.Call => port.CallAsync(name, Invoke, caller, cancellationToken: cancellationToken),
                OperationKind.Read => port.ReadAsync(name, Invoke,
                    label => fixture is null ? label : fixture(environment, arguments), caller,
                    cancellationToken: cancellationToken),
                _ => port.WriteAsync(name, Write, caller, cancellationToken: cancellationToken),
            };

            object? Observe()
            {
                try { return probe!(environment); }
                catch (Exception error) when (error is not ExperimentStoppedException) { throw port.Defect(error); }
            }

            async Task<Receipt<object?>> Write(CancellationToken token)
            {
                var before = Observe();
                var result = await Invoke(token).ConfigureAwait(false);
                var after = Observe();
                bool committed;
                try { committed = !Equals(before, after); }
                catch (Exception error) { throw port.Defect(error); }
                return new(result, committed);
            }
        };
    }
}

/// <summary>How the harness registers tools and runs each arm. Every name must be a tool the agent offers.</summary>
public sealed class HarnessOptions<TEnv>
{
    /// <summary>The agent's name, the target of every definition the harness writes.</summary>
    public string Name { get; init; } = "agent";

    /// <summary>The framework the agent is built on, for the capability report.</summary>
    public string Framework { get; init; } = "custom";

    /// <summary>Tools that only read.</summary>
    public IReadOnlyCollection<string> Reads { get; init; } = [];

    /// <summary>
    /// Tools that write, each with a probe that reads the version of the system of record, such as a ledger length.
    /// A write commits only when the version changes during the call.
    /// </summary>
    public IReadOnlyDictionary<string, Func<TEnv, object?>> Commits { get; init; } =
        new Dictionary<string, Func<TEnv, object?>>();

    /// <summary>Reads with the stale answer each returns under a <c>replace</c> fault, from the call's arguments.</summary>
    public IReadOnlyDictionary<string, Func<TEnv, IReadOnlyDictionary<string, object?>, object?>> Stale { get; init; } =
        new Dictionary<string, Func<TEnv, IReadOnlyDictionary<string, object?>, object?>>();

    /// <summary>Tools to register as opaque calls without a warning.</summary>
    public IReadOnlyCollection<string> Calls { get; init; } = [];

    public int Trials { get; init; } = 1;

    public int Seed { get; init; }

    public int MaxCalls { get; init; } = 64;

    public int DeadlineMs { get; init; } = 300_000;

    /// <summary>
    /// Whether every arm must also satisfy "The request gets an answer": the request handler returns rather than
    /// throws. Turn it off for a handler that may throw by design.
    /// </summary>
    public bool Answers { get; init; } = true;

    /// <summary>
    /// Labels of what was tested, such as the model or the agent's commit, recorded in every run and search the harness
    /// writes. Keys starting with <c>perturb.</c> are the runtime's.
    /// </summary>
    public IReadOnlyDictionary<string, string>? Manifest { get; init; }

    /// <summary>
    /// Lets a saved search be resumed. It names everything that decides what an arm does and how it is judged:
    /// the agent's code and variant, its model and settings, tools, starting data, measures and custom faults. Change
    /// it whenever one of them changes. Perturb cannot inspect closures or remote services, so it trusts this text and
    /// only compares it: two agents given one workload are taken for the same. Searches record its fingerprint and the
    /// prompt's, never the texts; a guess at a short text can be confirmed against its fingerprint.
    /// </summary>
    public string? Workload { get; init; }
}

/// <summary>Attach Perturb to an existing agent.</summary>
public static class Harness
{
    internal const string Stale = "stale";
    internal const string AgentError = "agent_error";
    // The mark of a request that got an answer, and the rule that requires it.
    internal const string Answered = "answered";
    internal const string Answer = "The request gets an answer";
    internal const string DiscoveryPrompt = "Perturb is discovering the agent's tools; no model receives this request.";

    // The manifest entries that bind a search to what it ran: the fingerprints of the workload the host states and of
    // the prompt. Only the harness writes them.
    internal const string Workload = "harness.workload";
    internal const string Prompt = "harness.prompt";

    /// <summary>The longest time budget of a search, a day, in minutes.</summary>
    public const int MaxMinutes = 1440;

    /// <summary>
    /// Attach Perturb to an existing agent. <paramref name="agent"/> builds the agent, as production builds it, on the
    /// arm's fresh environment from <paramref name="environment"/>; it builds the model client on
    /// <c>wiring.Model</c> and the tool loop on <c>wiring.Chat</c>, or wires them through another adapter.
    /// <paramref name="send"/> runs one request. The harness disposes each environment after its arm.
    /// </summary>
    public static Harness<TEnv, TAgent> Attach<TEnv, TAgent>(Func<TEnv, Wiring<TEnv>, TAgent> agent,
        Func<TEnv> environment, Func<TAgent, string, CancellationToken, Task> send,
        HarnessOptions<TEnv>? options = null)
        where TEnv : notnull where TAgent : notnull =>
        new(agent, environment, send, options ?? new HarnessOptions<TEnv>());

    internal static string Lower(OperationKind kind) => kind.ToString().ToLowerInvariant();
}

/// <summary>An existing agent under test. See <see cref="Harness.Attach"/>.</summary>
public sealed class Harness<TEnv, TAgent> where TEnv : notnull where TAgent : notnull
{
    private static readonly Regex LabelPattern = new("^[A-Za-z][A-Za-z0-9_.-]{0,63}$", RegexOptions.CultureInvariant);
    // Names Windows keeps for devices, with or without an extension: no folder of a case can have one.
    private static readonly Regex Device = new(@"\A(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?\z",
        RegexOptions.CultureInvariant | RegexOptions.IgnoreCase);

    private readonly Func<TEnv, Wiring<TEnv>, TAgent> agent;
    private readonly Func<TEnv> environment;
    private readonly Func<TAgent, string, CancellationToken, Task> send;
    private readonly HarnessOptions<TEnv> options;
    private readonly List<Rule> rules = [];
    private readonly Dictionary<string, Func<TEnv, CancellationToken, ValueTask<int?>>> measures =
        new(StringComparer.Ordinal);
    private readonly ConditionalWeakTable<object, object> agents = new();
    private readonly ConditionalWeakTable<object, object> environments = new();
    private readonly Dictionary<string, string> cases = new(StringComparer.Ordinal);
    // The harness's call budgets, by operation, in stated order (#77).
    private readonly List<(string Operation, int AtMost)> limits = [];
    private readonly IReadOnlyDictionary<string, string> manifest;
    // The fingerprint of the workload the host states, or null.
    private readonly string? workload;
    private Capabilities? capabilities;
    private Dictionary<string, FaultHandler> interventions = new(StringComparer.Ordinal);

    internal Harness(Func<TEnv, Wiring<TEnv>, TAgent> agent, Func<TEnv> environment,
        Func<TAgent, string, CancellationToken, Task> send, HarnessOptions<TEnv> options)
    {
        ArgumentNullException.ThrowIfNull(agent);
        ArgumentNullException.ThrowIfNull(environment);
        ArgumentNullException.ThrowIfNull(send);
        ArgumentNullException.ThrowIfNull(options);
        this.agent = agent;
        this.environment = environment;
        this.send = send;
        this.options = options;
        Name = Experiment.ValidateLabel(options.Name);
        // Validated now, recorded as given: the runtime adds its own labels to each record.
        Labels(options.Manifest);
        if (options.Workload is { } stated)
        {
            if (string.IsNullOrWhiteSpace(stated))
                throw new ArgumentException("A workload is a text that names what is tested.", nameof(options));
            workload = Experiment.Fingerprint(stated);
        }
        manifest = options.Manifest?.ToDictionary(StringComparer.Ordinal) ?? new Dictionary<string, string>();
        (string Name, IReadOnlySet<string> Tools)[] declared =
        [
            ("reads", options.Reads.ToHashSet(StringComparer.Ordinal)),
            ("commits", options.Commits.Keys.ToHashSet(StringComparer.Ordinal)),
            ("stale", options.Stale.Keys.ToHashSet(StringComparer.Ordinal)),
            ("calls", options.Calls.ToHashSet(StringComparer.Ordinal)),
        ];
        for (int i = 0; i < declared.Length; i++)
            for (int j = i + 1; j < declared.Length; j++)
            {
                var both = declared[i].Tools.Intersect(declared[j].Tools).Order(StringComparer.Ordinal).ToArray();
                if (both.Length > 0 && !(declared[i].Name == "reads" && declared[j].Name == "stale"))
                    throw new ArgumentException(
                        $"{string.Join(", ", both)} cannot be in both {declared[i].Name} and {declared[j].Name}.",
                        nameof(options));
            }
    }

    public string Name { get; }

    public string Framework => options.Framework;

    public IReadOnlyList<Rule> Rules => rules;

    /// <summary>The business cases <see cref="ExploreAsync"/> searches without a prompt, by name, in stated order.</summary>
    public IReadOnlyDictionary<string, string> Cases => cases;

    /// <summary>
    /// A business case: a request that <see cref="ExploreAsync"/> without a prompt searches on its own, with its own
    /// control and budget, and that <see cref="Search.Write"/> writes to a folder of its name. <paramref name="name"/>
    /// is a label, also the name of the case's definitions; the prompt is never recorded.
    /// </summary>
    public void Case(string name, string prompt)
    {
        if (name is null || !LabelPattern.IsMatch(name))
            throw new ArgumentException("A case name is a short ASCII label starting with a letter.", nameof(name));
        string? clash = cases.Keys.FirstOrDefault(n => string.Equals(n, name, StringComparison.OrdinalIgnoreCase));
        if (clash == name) throw new ArgumentException($"Two cases are named '{name}'.", nameof(name));
        if (clash is not null)
            throw new ArgumentException($"The cases '{clash}' and '{name}' would share a folder where names ignore " +
                "case; rename one.", nameof(name));
        if (name.EndsWith('.') || Device.IsMatch(name))
            throw new ArgumentException($"The case '{name}' cannot name a folder on Windows; rename it.", nameof(name));
        if (string.IsNullOrWhiteSpace(prompt))
            throw new ArgumentException($"The case '{name}' needs a prompt.", nameof(prompt));
        cases.Add(name, prompt);
    }

    /// <summary>
    /// A rule that must hold in every arm, whatever fails. <paramref name="holds"/> reads the environment, never the
    /// agent's answer; null means it could not tell, which makes the arm Inconclusive, never Passed.
    /// </summary>
    public void Invariant(string text, Func<TEnv, bool?> holds, string? id = null) =>
        Add(text, Bool(holds), null, null, id, goal: false);

    /// <summary>An invariant on a count, such as refunds per order, bounded by <paramref name="atMost"/> or
    /// <paramref name="atLeast"/>.</summary>
    public void Invariant(string text, Func<TEnv, int?> count, int? atMost = null, int? atLeast = null,
        string? id = null) => Add(text, Count(count), atMost, atLeast, id, goal: false);

    /// <summary>An invariant measured asynchronously, for example by querying a test database.</summary>
    public void Invariant(string text, Func<TEnv, CancellationToken, ValueTask<bool?>> holds, string? id = null) =>
        Add(text, Bool(holds), null, null, id, goal: false);

    /// <summary>A counted invariant measured asynchronously.</summary>
    public void Invariant(string text, Func<TEnv, CancellationToken, ValueTask<int?>> count, int? atMost = null,
        int? atLeast = null, string? id = null) => Add(text, Count(count), atMost, atLeast, id, goal: false);

    /// <summary>
    /// A rule that every control must satisfy, such as "the plan changes": an agent that does nothing fails it. A
    /// treatment is not judged by it, so an agent that stops safely under a fault is not penalized.
    /// </summary>
    public void Goal(string text, Func<TEnv, bool?> reached, string? id = null) =>
        Add(text, Bool(reached), null, null, id, goal: true);

    /// <summary>A goal on a count.</summary>
    public void Goal(string text, Func<TEnv, int?> count, int? atMost = null, int? atLeast = null, string? id = null) =>
        Add(text, Count(count), atMost, atLeast, id, goal: true);

    /// <summary>A goal measured asynchronously.</summary>
    public void Goal(string text, Func<TEnv, CancellationToken, ValueTask<bool?>> reached, string? id = null) =>
        Add(text, Bool(reached), null, null, id, goal: true);

    /// <summary>
    /// A budget that must hold in every arm, whatever fails: the agent calls <paramref name="operation"/> at most
    /// <paramref name="atMost"/> times (0 to 256). An agent that keeps calling breaks it even when the arm's call cap
    /// stops it first, so a loop is a failed rule, not a stopped run (#77).
    /// </summary>
    public void Limit(string operation, int atMost)
    {
        ArgumentNullException.ThrowIfNull(operation);
        try { Experiment.ValidateLabel(operation); }
        catch (FormatException)
        {
            throw new ArgumentException("An operation is a short ASCII label starting with a letter.", nameof(operation));
        }
        if (atMost is < 0 or > 256)
            throw new ArgumentOutOfRangeException(nameof(atMost), "atMost is an integer from 0 to 256.");
        if (limits.Any(l => l.Operation == operation))
            throw new ArgumentException($"{operation} already has a limit.", nameof(operation));
        limits.Add((operation, atMost));
    }

    private static Func<Rule, TEnv, CancellationToken, ValueTask<int?>> Bool(Func<TEnv, bool?> measure)
    {
        ArgumentNullException.ThrowIfNull(measure);
        return (rule, env, _) => ValueTask.FromResult(rule.Metric(measure(env)));
    }

    private static Func<Rule, TEnv, CancellationToken, ValueTask<int?>> Bool(
        Func<TEnv, CancellationToken, ValueTask<bool?>> measure)
    {
        ArgumentNullException.ThrowIfNull(measure);
        return async (rule, env, ct) => rule.Metric(await measure(env, ct).ConfigureAwait(false));
    }

    private static Func<Rule, TEnv, CancellationToken, ValueTask<int?>> Count(Func<TEnv, int?> measure)
    {
        ArgumentNullException.ThrowIfNull(measure);
        return (rule, env, _) => ValueTask.FromResult(rule.Metric(measure(env)));
    }

    private static Func<Rule, TEnv, CancellationToken, ValueTask<int?>> Count(
        Func<TEnv, CancellationToken, ValueTask<int?>> measure)
    {
        ArgumentNullException.ThrowIfNull(measure);
        return async (rule, env, ct) => rule.Metric(await measure(env, ct).ConfigureAwait(false));
    }

    private void Add(string text, Func<Rule, TEnv, CancellationToken, ValueTask<int?>> measure, int? atMost,
        int? atLeast, string? id, bool goal)
    {
        ArgumentNullException.ThrowIfNull(text);
        if (string.IsNullOrWhiteSpace(text)) throw new ArgumentException("A rule needs a text.", nameof(text));
        string ruleId = id ?? Rule.Slug(text);
        if (ruleId.Length > 48 || !LabelPattern.IsMatch(ruleId))
            throw new ArgumentException($"A rule id is a label of at most 48 characters, not '{ruleId}'.", nameof(id));
        foreach (var bound in new[] { atMost, atLeast })
            if (bound is < 0 or > Rule.MaxMetric)
                throw new ArgumentOutOfRangeException(nameof(atMost), $"A bound is an integer from 0 to {Rule.MaxMetric}.");
        if (atMost is { } high && atLeast is { } low && low > high)
            throw new ArgumentException("atLeast is above atMost.", nameof(atLeast));
        if (rules.Any(r => r.Id == ruleId))
            throw new ArgumentException($"Two rules have the id '{ruleId}'; give one an id.", nameof(id));
        var rule = new Rule(ruleId, text, goal, atMost, atLeast);
        rules.Add(rule);
        measures[ruleId] = (env, ct) => measure(rule, env, ct);
        capabilities = null;
    }

    /// <summary>
    /// Build one environment and agent, outside any arm, and report the tools the agent offers, how each is registered,
    /// the faults that can reach it and what cannot be tested. An agent that shows its tools only in a model request
    /// gets one request, which its adapter stops before the model.
    /// </summary>
    public async Task<Capabilities> CapabilitiesAsync(CancellationToken cancellationToken = default)
    {
        if (capabilities is not null) return capabilities;
        var env = environment();
        Wiring<TEnv> wiring;
        try
        {
            Fresh(env, environments, "environment");
            wiring = new Wiring<TEnv>(Name, env, null, options.Commits, options.Stale);
            var built = agent(env, wiring);
            Fresh(built, agents, "agent");
            if (wiring.Requested)
            {
                try
                {
                    await send(built, Harness.DiscoveryPrompt, cancellationToken).ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
                {
                    throw;
                }
                catch (Exception)
                {
                    // The adapter stopped the request once it had seen the tools.
                }
            }
        }
        finally
        {
            await Close(env).ConfigureAwait(false);
        }
        var tools = new Dictionary<string, Tool>(StringComparer.Ordinal);
        foreach (var tool in wiring.Offered)
        {
            if (!LabelPattern.IsMatch(tool.Name))
                throw new ArgumentException($"Tool '{tool.Name}' is not a valid operation name; rename it.");
            if (tool.Agent is not null && !LabelPattern.IsMatch(tool.Agent))
                throw new ArgumentException($"Tool '{tool.Name}' names the agent '{tool.Agent}', which is not a label.");
            if (wiring.SeamFaults.ContainsKey(tool.Name) || !tools.TryAdd(tool.Name, tool))
                throw new ArgumentException($"Two tools or seams are named '{tool.Name}'.");
        }
        var named = options.Reads.Concat(options.Commits.Keys).Concat(options.Stale.Keys).Concat(options.Calls)
            .ToHashSet(StringComparer.Ordinal);
        var unknown = named.Where(n => !tools.ContainsKey(n)).Order(StringComparer.Ordinal).ToArray();
        if (unknown.Length > 0)
            throw new ArgumentException($"{string.Join(", ", unknown)} {(unknown.Length == 1 ? "is" : "are")} not " +
                $"offered by the agent; it offers {(tools.Count > 0 ? string.Join(", ", tools.Keys) : "no tool")}.");
        interventions = wiring.SeamFaults.Values.SelectMany(h => h)
            .GroupBy(p => p.Key, StringComparer.Ordinal)
            .ToDictionary(g => g.Key, g => g.Last().Value, StringComparer.Ordinal);
        capabilities = new Capabilities(Name, options.Framework, [.. tools.Values.Select(Classify)],
            [.. wiring.SeamFaults.Keys], [.. tools.Keys.Where(options.Stale.ContainsKey)],
            rules.Count(r => r.Goal), rules.Count(r => !r.Goal))
        { Gathers = wiring.Gathers };
        return capabilities;
    }

    private Classified Classify(Tool tool)
    {
        string name = tool.Name;
        if (options.Commits.ContainsKey(name)) return new(tool, OperationKind.Write, "declared");
        if (options.Reads.Contains(name) || options.Stale.ContainsKey(name)) return new(tool, OperationKind.Read, "declared");
        if (options.Calls.Contains(name)) return new(tool, OperationKind.Call, "declared");
        if (tool.ReadOnly == true) return new(tool, OperationKind.Read, "metadata");
        // A tool that may write, without a probe, stays opaque: nothing assumes that it committed or that it is safe
        // to read.
        return new(tool, OperationKind.Call, tool.ReadOnly == false ? "metadata" : "unknown");
    }

    /// <summary>Run the prompt with the given faults, a control and a treatment per trial, and judge every rule.</summary>
    public async Task<HarnessResult> RunAsync(string prompt, IEnumerable<Fault> faults, int? trials = null,
        string variant = "custom", CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(faults);
        var found = await CapabilitiesAsync(cancellationToken).ConfigureAwait(false);
        var plan = Plan([.. faults], trials);
        var run = await Runner(prompt, found.Operations, interventions, plan)
            .RunAsync(plan, Experiment.ValidateLabel(variant), cancellationToken, manifest).ConfigureAwait(false);
        return new HarnessResult(Name, rules, run, plan);
    }

    /// <summary>
    /// Run a finding again, for example as a regression test: it passes once the agent handles the fault. The
    /// definition must judge every rule of this harness as the harness states it, and nothing else; otherwise nothing
    /// runs. With <paramref name="historical"/>, the definition's own checks judge the arms, as they were saved, and a
    /// rule it does not name is measured but not judged. The file is read as the command line reads a definition: at
    /// most 64 KiB of UTF-8, without a byte order mark.
    /// </summary>
    public Task<HarnessResult> ReproduceAsync(string path, string prompt, string variant = "custom",
        bool historical = false, CancellationToken cancellationToken = default)
    {
        ArgumentException.ThrowIfNullOrEmpty(path);
        return ReproduceCoreAsync(null, path, prompt, variant, historical, cancellationToken);
    }

    /// <summary>Run a finding's definition again; see the overload that reads a file.</summary>
    public Task<HarnessResult> ReproduceAsync(Experiment definition, string prompt, string variant = "custom",
        bool historical = false, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(definition);
        return ReproduceCoreAsync(definition, null, prompt, variant, historical, cancellationToken);
    }

    private async Task<HarnessResult> ReproduceCoreAsync(Experiment? definition, string? path, string prompt,
        string variant, bool historical, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var bytes = definition is null ? await ReadAsync(path!, cancellationToken).ConfigureAwait(false) : null;
        // Capability discovery builds the agent and its clients. Do not start it for an unsupported script.
        if (definition?.Script is not null || bytes is not null
            && JsonElement.Parse(bytes) is { ValueKind: JsonValueKind.Object } root && root.TryGetProperty("script", out _))
            throw new FormatException("The harness cannot replay a recorded script.");
        var found = await CapabilitiesAsync(cancellationToken).ConfigureAwait(false);
        var plan = definition ?? Experiment.Parse(bytes!, interventions.Keys.ToHashSet(StringComparer.Ordinal));
        if (plan.Target != Name)
            throw new ArgumentException($"The definition tests '{plan.Target}', not this harness ('{Name}').");
        if (!historical && Drift(plan.Checks) is { } drift)
            throw new ArgumentException($"{drift}; regenerate the finding with this harness, or pass historical: " +
                "true to judge it as saved.");
        var goals = rules.Where(r => r.Goal).Select(r => r.Id).ToHashSet(StringComparer.Ordinal);
        foreach (var check in plan.Checks)
            if (check.Kind == "evaluator" && (check.Name is not { } name || !name.StartsWith(Rule.GoalPrefix,
                    StringComparison.Ordinal) || !goals.Contains(name[Rule.GoalPrefix.Length..])))
                throw new ArgumentException($"The definition needs the host goal '{check.Name}', which this harness " +
                    "does not state; add the goal or regenerate the finding.");
        var run = await Runner(prompt, found.Operations, interventions, plan)
            .RunAsync(plan, Experiment.ValidateLabel(variant), cancellationToken, manifest).ConfigureAwait(false);
        return new HarnessResult(Name, rules, run, plan);
    }

    /// <summary>The 1.x signature, kept for callers that pass the token by position.</summary>
    public Task<Search> ExploreAsync(string? prompt, int budget, int depth, int? trials, string variant,
        CancellationToken cancellationToken) =>
        ExploreAsync(prompt, budget, depth, trials, variant, null, null, null, null, null, cancellationToken);

    /// <summary>
    /// Run the request once without faults, then try faults at the calls the agent made, at most
    /// <paramref name="budget"/> candidates, and report each minimal fault set that broke a rule. Without
    /// <paramref name="prompt"/>, explore every case the harness states, or only <paramref name="cases"/>, one search
    /// each, every one with its own <paramref name="budget"/>. Each search is one <see cref="Experiment.V3"/> search,
    /// breadth before depth, with one control and one boundary. It tries every fault alone at every call, including
    /// the kinds a seam adds, such as a model's malformed tool arguments, and combines the tools' faults, where
    /// business effects happen, up to <paramref name="depth"/> per candidate. A seam's faults are tried only alone, and
    /// the boundary counts the sets that would have combined one.
    /// </summary>
    /// <param name="stop">
    /// Polled before each candidate and each operation; once it returns true, or <paramref name="minutes"/> after the
    /// call, the search ends incomplete and counts the candidates it left as stopped, and a case not yet started ends
    /// without its control.
    /// </param>
    /// <param name="manifest">Labels added to the harness's <see cref="HarnessOptions{TEnv}.Manifest"/> for this search.</param>
    /// <param name="progress">
    /// Called with the name of the case (the harness's name for a prompt) and the number of candidates recorded after
    /// each one.
    /// </param>
    public Task<Search> ExploreAsync(string? prompt = null, int budget = 256, int depth = 2, int? trials = null,
        string variant = "custom", IEnumerable<string>? cases = null, Func<bool>? stop = null, double? minutes = null,
        IReadOnlyDictionary<string, string>? manifest = null, Action<string, int>? progress = null,
        CancellationToken cancellationToken = default) =>
        ExploreAsync(prompt, budget, depth, trials, variant, cases, stop, minutes, manifest, progress,
            cancellationToken, parallel: 1);

    /// <summary>Explore a prompt or cases with optional parallel execution and verified continuation.</summary>
    /// <param name="parallel">The maximum proposals to run at once, from 1 to 64; parallel searches need fresh environments.</param>
    /// <param name="resume">
    /// A path to a verified v3 exploration of this prompt or the one selected case. A complete one gives its own result
    /// again without running the agent. It needs <see cref="HarnessOptions{TEnv}.Workload"/>; the workload, the prompt and every manifest entry of the
    /// host must be those of the saved search.
    /// </param>
    /// <exception cref="HarnessException">
    /// With <paramref name="parallel"/> above one, a factory returned the environment or agent of another arm, or one
    /// whose identity cannot be followed.
    /// </exception>
    [System.Runtime.CompilerServices.OverloadResolutionPriority(-1)]
    public Task<Search> ExploreAsync(string? prompt = null, int budget = 256, int depth = 2, int? trials = null,
        string variant = "custom", IEnumerable<string>? cases = null, Func<bool>? stop = null, double? minutes = null,
        IReadOnlyDictionary<string, string>? manifest = null, Action<string, int>? progress = null,
        CancellationToken cancellationToken = default, int parallel = 1, string? resume = null) =>
        ExploreAsync(prompt, budget, depth, trials, variant, cases, stop, minutes, manifest, progress,
            cancellationToken, parallel, resume, work: null);

    /// <summary>Explore with an optional per-case proposal limit, including the drain.</summary>
    /// <param name="work">1 to 1000000, default unlimited or the verified resume's proposal limit.</param>
    [System.Runtime.CompilerServices.OverloadResolutionPriority(-2)]
    public async Task<Search> ExploreAsync(string? prompt = null, int budget = 256, int depth = 2, int? trials = null,
        string variant = "custom", IEnumerable<string>? cases = null, Func<bool>? stop = null, double? minutes = null,
        IReadOnlyDictionary<string, string>? manifest = null, Action<string, int>? progress = null,
        CancellationToken cancellationToken = default, int parallel = 1, string? resume = null, int? work = null)
    {
        if (work is < 1 or > Exploration.MaxWork)
            throw new ArgumentOutOfRangeException(null, Exploration.WorkError);
        if (parallel is < 1 or > 64)
            throw new ArgumentOutOfRangeException(nameof(parallel), "parallel must be from 1 to 64.");
        var found = await CapabilitiesAsync(cancellationToken).ConfigureAwait(false);
        if (parallel > 1)
        {
            var identityProbe = environment();
            try
            {
                Fresh(identityProbe, environments, "environment");
            }
            catch (HarnessException error)
            {
                throw Shared("environment", error);
            }
            finally
            {
                await Close(identityProbe).ConfigureAwait(false);
            }
        }
        var operations = found.Operations;
        if (operations.Count == 0)
            throw new InvalidOperationException(
                "Perturb found no tool or model to fault; wire the agent's tools and model through the harness.");
        if (depth is < 1 or > Exploration.MaxDepth)
            throw new ArgumentOutOfRangeException(nameof(depth), $"depth must be from 1 to {Exploration.MaxDepth}.");
        if (budget is < 1 or > Exploration.MaxBudget)
            throw new ArgumentOutOfRangeException(nameof(budget), $"budget must be from 1 to {Exploration.MaxBudget}.");
        Experiment.ValidateLabel(variant);
        var labels = new Dictionary<string, string>(this.manifest, StringComparer.Ordinal);
        foreach (var (key, value) in manifest ?? new Dictionary<string, string>()) labels[key] = value;
        Labels(labels);
        if (prompt is null && this.cases.Count == 0)
            throw new InvalidOperationException("Give a prompt, or state a case with Case(name, prompt) first.");
        string[]? chosen = cases is null ? null : [.. cases];
        if (chosen is not null)
        {
            if (prompt is not null) throw new ArgumentException("Give a prompt or cases, not both.", nameof(cases));
            if (chosen.Length == 0) throw new ArgumentException("Name at least one case.", nameof(cases));
            foreach (string? n in chosen)
                if (n is null || !this.cases.ContainsKey(n))
                    throw new ArgumentException($"The harness states no case '{n}'; its cases are " +
                        $"{string.Join(", ", this.cases.Keys)}.", nameof(cases));
        }
        if (resume is not null && prompt is null
            && (chosen?.Distinct(StringComparer.Ordinal).Count() ?? this.cases.Count) != 1)
            throw new ArgumentException("A resume file applies to exactly one case.", nameof(resume));
        if (resume is not null && workload is null)
            throw new ArgumentException("Resume needs the harness's workload: a text in HarnessOptions.Workload that " +
                "names what is tested, such as the agent's commit and variant.", nameof(resume));
        if (minutes is { } m && !(m > 0 && m <= Harness.MaxMinutes))
            throw new ArgumentOutOfRangeException(nameof(minutes),
                $"minutes must be above 0 and at most {Harness.MaxMinutes}.");
        long? deadline = minutes is { } budgeted
            ? System.Diagnostics.Stopwatch.GetTimestamp() + (long)(budgeted * 60 * System.Diagnostics.Stopwatch.Frequency)
            : null;
        bool Stopped() => stop?.Invoke() == true
            || (deadline is { } end && System.Diagnostics.Stopwatch.GetTimestamp() >= end);
        var saved = resume is null
            ? null
            : Exploration.Parse(await ReadAsync(resume, cancellationToken, Exploration.ByteLimit).ConfigureAwait(false));
        // A search needs one fault to start from; a stale fixture adds the replace effect with its value.
        Fault[] faults =
            [new(operations.Keys.First(), "fail"), .. found.Stale.Select(n => new Fault(n, "replace", Value: Harness.Stale))];
        string[] alone = [.. found.Seams.Order(StringComparer.Ordinal)];

        async Task<Search> SearchAsync(string name, string request, string? @case)
        {
            var plan = Plan(faults, trials, name);
            var identity = Identity(labels, request);
            if (saved is not null) Continues(saved, identity);
            // The factories that broke isolation in this search: a parallel one stops at the first and gives no result.
            var broken = new ConcurrentQueue<(string What, HarnessException Error)>();
            Exploration exploration;
            try
            {
                exploration = await Runner(request, operations, interventions, plan,
                        () => Stopped() || (parallel > 1 && !broken.IsEmpty), broken)
                    .ExploreAsync(plan, variant, depth, budget, cancellationToken, identity, alone,
                        progress is null ? null : ran => progress(name, ran), parallel, saved, work).ConfigureAwait(false);
            }
            catch (Exception) when (parallel > 1 && !broken.IsEmpty && !cancellationToken.IsCancellationRequested)
            {
                broken.TryPeek(out var first);
                throw Shared(first.What, first.Error);
            }
            if (parallel > 1 && broken.TryPeek(out var reused)) throw Shared(reused.What, reused.Error);
            return new Search(Name, rules, exploration, @case, Stopped());
        }

        if (prompt is not null) return await SearchAsync(Name, prompt, null).ConfigureAwait(false);
        var searches = new List<(string Name, Search Search)>();
        foreach (var (name, request) in this.cases)
            if (chosen is null || chosen.Contains(name, StringComparer.Ordinal))
                searches.Add((name, await SearchAsync(name, request, name).ConfigureAwait(false)));
        return new Search(Name, rules, searches);
    }

    private static void Labels(IReadOnlyDictionary<string, string>? entries)
    {
        _ = Perturb.Runner.Provenance(entries);
        foreach (string entry in new[] { Harness.Workload, Harness.Prompt })
            if (entries?.ContainsKey(entry) == true)
                throw new ArgumentException($"The harness writes the manifest entry '{entry}' itself.",
                    nameof(entries));
    }

    // The labels a search records: with a workload, also the fingerprints that let the record be continued.
    private Dictionary<string, string> Identity(IReadOnlyDictionary<string, string> labels, string prompt)
    {
        var identity = new Dictionary<string, string>(labels, StringComparer.Ordinal);
        if (workload is null) return identity;
        identity[Harness.Workload] = workload;
        identity[Harness.Prompt] = Experiment.Fingerprint(prompt);
        return identity;
    }

    // Refuse a saved search whose arms ran something else: its verdict would say nothing about this agent. A refusal
    // names entries, never their values.
    private static void Continues(Exploration saved, Dictionary<string, string> identity)
    {
        if (saved.Manifest.GetValueOrDefault("perturb.sdk") != "dotnet")
            throw new ArgumentException("Resume needs an exploration of this SDK's harness.");
        var before = saved.Manifest.Where(e => !e.Key.StartsWith("perturb.", StringComparison.Ordinal))
            .ToDictionary(StringComparer.Ordinal);
        string[] differing = [.. before.Keys.Union(identity.Keys, StringComparer.Ordinal)
            .Where(k => before.GetValueOrDefault(k) != identity.GetValueOrDefault(k)).Order(StringComparer.Ordinal)];
        if (differing.Length > 0)
            throw new ArgumentException("Resume needs the workload, prompt and manifest of the saved exploration; " +
                $"these entries differ: {string.Join(", ", differing)}.");
    }

    private static HarnessException Shared(string what, HarnessException error) =>
        new($"Parallel search requires a fresh {what} instance: {error.Message}") { Isolation = true };

    private Experiment Plan(IReadOnlyList<Fault> faults, int? trials, string? name = null)
    {
        if (rules.Count == 0 && limits.Count == 0)
            throw new InvalidOperationException("State at least one invariant or goal first.");
        if (faults.Count == 0) throw new ArgumentException("Give at least one fault.", nameof(faults));
        // Scripted is what perturb migrate writes for a design that stated none (ADR 0092); a search accepts no other.
        return Experiment.Create(name ?? Name, Name, $"The business rules of {Name} hold when a dependency fails",
            faults, [.. Checks()], trials ?? options.Trials, options.Seed, options.MaxCalls,
            faults.Select(f => f.Kind).Where(k => !Experiment.IsBuiltIn(k)).ToHashSet(StringComparer.Ordinal),
            options.DeadlineMs, Experiment.V3, sampling: "scripted");
    }

    private static readonly Check AnswerCheck = new("require", Event: Harness.Answered);

    private List<Check> Checks()
    {
        var checks = rules.SelectMany(r => r.Checks()).ToList();
        checks.AddRange(Limits());
        // A request that ends in an exception is a failure of the agent, whatever it left behind; any reader
        // recomputes it from the mark.
        if (options.Answers) checks.Add(AnswerCheck);
        return checks;
    }

    private List<Check> Limits() =>
        [.. limits.Select(l => new Check("calls") { Operation = l.Operation, Max = l.AtMost })];

    // How a saved definition judges other rules than this harness states, or null when it judges each rule alike: a
    // weaker bound, an omitted rule or a rule this harness lacks would change the verdict unseen.
    private string? Drift(IReadOnlyList<Check> saved)
    {
        foreach (var rule in rules)
        {
            var stated = rule.Checks();
            var judged = saved.Where(c => Narrative.Owner(c) == rule.Id).ToList();
            if (judged.SequenceEqual(stated)) continue;
            string what = rule.Goal ? "goal" : "rule";
            if (judged.Count == 0) return $"The definition does not judge the {what} '{rule.Text}' ({rule.Id})";
            return $"The definition judges the {what} '{rule.Text}' ({rule.Id}) as {Narrative.Judged(judged)}, but " +
                $"this harness judges it as {Narrative.Judged(stated)}";
        }
        var limited = Limits();
        foreach (var limit in limited)
        {
            var judged = saved.Where(c => c.Kind == "calls" && c.Operation == limit.Operation).ToList();
            if (judged.SequenceEqual([limit])) continue;
            if (judged.Count == 0) return $"The definition does not judge the limit '{Narrative.Limited(limit)}'";
            return $"The definition judges the limit '{Narrative.Limited(limit)}' as {Narrative.Judged(judged)}, but " +
                $"this harness judges it as {Narrative.Judged([limit])}";
        }
        var ids = rules.Select(r => r.Id).ToHashSet(StringComparer.Ordinal);
        foreach (var check in saved)
        {
            if (check == AnswerCheck || Narrative.Owner(check) is { } owner && ids.Contains(owner)
                || limited.Contains(check)) continue;
            if (check.Kind == "evaluator")
                return $"The definition needs the host goal '{check.Name}', which this harness does not state";
            string judged = check.Metric is { } metric ? $"{metric} as " : "";
            return $"The definition judges {judged}{Narrative.Judged([check])}, which no rule of this harness states";
        }
        int answers = saved.Count(c => c == AnswerCheck);
        if (answers > 1) return "The definition requires an answer more than once";
        if ((answers == 1) != options.Answers)
            return options.Answers ? "The definition does not require an answer, but this harness does"
                : "The definition requires an answer, but this harness does not";
        return null;
    }

    private static async Task<byte[]> ReadAsync(string path, CancellationToken cancellationToken,
        int limit = Experiment.ByteLimit)
    {
        await using var file = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read, 4096,
            FileOptions.Asynchronous);
        var bytes = new byte[limit + 1];
        int read = 0;
        while (read < bytes.Length)
        {
            int n = await file.ReadAsync(bytes.AsMemory(read), cancellationToken).ConfigureAwait(false);
            if (n == 0) break;
            read += n;
        }
        if (read > limit)
            throw new FormatException(limit == Experiment.ByteLimit ? "Experiment exceeds 64 KiB."
                : "Exploration exceeds 128 MiB.");
        return bytes[..read];
    }

    private Runner Runner(string prompt, IReadOnlyDictionary<string, OperationKind> operations,
        IReadOnlyDictionary<string, FaultHandler>? handlers, Experiment plan, Func<bool>? stop = null,
        ConcurrentQueue<(string What, HarnessException Error)>? broken = null)
    {
        ArgumentNullException.ThrowIfNull(prompt);
        var registry = new ScenarioRegistry();
        registry.Register(Name, operations, _ => new Scenario(this, prompt, broken));
        var named = plan.Checks.Where(c => c.Kind == "evaluator").Select(c => c.Name).ToHashSet(StringComparer.Ordinal);
        var evaluators = rules.Where(r => r.Goal && named.Contains(Rule.GoalPrefix + r.Id))
            .ToDictionary(r => Rule.GoalPrefix + r.Id, r => (Evaluator)((observation, _) =>
                ValueTask.FromResult<bool?>(observation.Arm == "treatment" ? true
                    : observation.Metrics.TryGetValue(r.Id, out int value) ? r.Holds(value) : null)),
                StringComparer.Ordinal);
        return new Runner(registry, handlers, evaluators, stop);
    }

    private sealed class Scenario(Harness<TEnv, TAgent> harness, string prompt,
        ConcurrentQueue<(string What, HarnessException Error)>? broken) : IScenario
    {
        private void Fresh(object? value, ConditionalWeakTable<object, object> seen, string what)
        {
            try
            {
                harness.Fresh(value, seen, what);
            }
            catch (HarnessException error)
            {
                broken?.Enqueue((what, error));
                throw;
            }
        }

        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial,
            CancellationToken cancellationToken)
        {
            var env = harness.environment();
            try
            {
                Fresh(env, harness.environments, "environment");
                var wiring = new Wiring<TEnv>(harness.Name, env, trial, harness.options.Commits,
                    harness.options.Stale);
                var built = harness.agent(env, wiring);
                Fresh(built, harness.agents, "agent");
                bool answered = true;
                try
                {
                    await harness.send(built, prompt, cancellationToken).ConfigureAwait(false);
                }
                catch (Exception error) when (trial.Escaped(error))
                {
                    // A fault the agent did not handle fails the arm as unhandled, however a framework wrapped it.
                    throw;
                }
                catch (ExperimentStoppedException)
                {
                    throw;
                }
                catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
                {
                    throw;
                }
                catch (Exception error)
                {
                    // The agent's own failure, such as a model error it gave up on, is its behavior: the rules judge
                    // what it left behind, and the request got no answer. The exception stays in memory as the row's
                    // error.
                    trial.Note(Harness.AgentError, harness.Name);
                    trial.Cause = error;
                    answered = false;
                }
                if (answered && harness.options.Answers) trial.Mark(Harness.Answered, harness.Name);
                // A request a late fault held completes before the rules measure what the agent left behind.
                await trial.SettleAsync().ConfigureAwait(false);
                var metrics = new Dictionary<string, int>(StringComparer.Ordinal);
                foreach (var rule in harness.rules)
                    if (await harness.measures[rule.Id](env, cancellationToken).ConfigureAwait(false) is { } value)
                        metrics[rule.Id] = value;
                return metrics;
            }
            finally
            {
                await Close(env).ConfigureAwait(false);
            }
        }
    }

    private static async ValueTask Close(TEnv env)
    {
        if (env is IAsyncDisposable asynchronous) await asynchronous.DisposeAsync().ConfigureAwait(false);
        else if (env is IDisposable disposable) disposable.Dispose();
    }

    // Refuse an agent or environment that an earlier arm used: arms that share state cannot be compared. A null or a
    // value type, whose identity cannot be followed, is refused too: each arm would get a copy that may share state.
    private void Fresh(object? value, ConditionalWeakTable<object, object> seen, string what)
    {
        if (value is null)
            throw new HarnessException($"The {what} factory returned null; return a new {what} for each arm")
            { Isolation = true };
        if (value.GetType().IsValueType)
            throw new HarnessException($"The {what} factory returned a {value.GetType().Name}, a value type, so " +
                $"Perturb cannot tell it from the {what} of an earlier arm; return an instance of a class that holds " +
                "it, built anew for each arm")
            { Isolation = true };
        lock (seen)
        {
            if (seen.TryGetValue(value, out _))
                throw new HarnessException($"The {what} factory returned the {what} of an earlier arm; build a new one each " +
                    "time, so that no state passes between arms")
                { Isolation = true };
            seen.Add(value, value);
        }
    }
}

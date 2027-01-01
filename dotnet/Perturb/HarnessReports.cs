using System.Globalization;
using System.Text.Json;

namespace Perturb;

/// <summary>A rule an arm broke: its text, what it expected and what the environment showed.</summary>
public sealed record Violation(string Rule, string Expected, string Actual);

/// <summary>
/// A minimal fault set that broke a rule, with what happened and a definition that reproduces it.
/// <see cref="Hints"/> are where to look, not facts. <see cref="Unhandled"/> says the injected fault escaped the
/// agent: nothing handled it.
/// </summary>
public sealed record Finding(int Number, IReadOnlyList<Fault> Faults, IReadOnlyList<Violation> Violations, int Failed,
    int Treatments, IReadOnlyList<string> Steps, IReadOnlyList<string> Hints, Experiment Definition,
    bool Unhandled = false)
{
    public string Trigger => string.Join("; ", Faults.Select(f => Narrative.Fault(f, Definition.Target)));
}

/// <summary>
/// Findings that break the same rules after a fault at the same operation, simplest first; <see cref="Unhandled"/>
/// groups the faults that escaped the agent. They may still have different causes.
/// </summary>
public sealed record FindingGroup(IReadOnlyList<string> Rules, string Operation, IReadOnlyList<Finding> Findings,
    bool Unhandled = false)
{
    public string Title
    {
        get
        {
            string broke = string.Join("; ", Rules);
            if (!Unhandled) return $"{broke}, after a fault on {Operation}";
            string escaped = $"A fault on {Operation} escaped the agent";
            return broke.Length > 0 ? $"{escaped}, and it broke: {broke}" : escaped;
        }
    }
}

/// <summary>The outcome of a run or a reproduction, with the rules it broke.</summary>
public sealed class HarnessResult
{
    private readonly string name;
    private readonly IReadOnlyList<Rule> rules;

    internal HarnessResult(string name, IReadOnlyList<Rule> rules, Run run, Experiment design)
    {
        this.name = name;
        this.rules = [.. rules];
        Run = run;
        Design = design;
    }

    public Run Run { get; }

    /// <summary>The definition that ran.</summary>
    public Experiment Design { get; }

    public string Verdict => Run.Verdict;

    public bool Passed => Run.Verdict == "passed";

    /// <summary>Each failed arm with the rules it broke.</summary>
    public IReadOnlyList<(Result Row, IReadOnlyList<Violation> Violations)> Violations =>
        [.. Run.Results.Where(r => r.Outcome == "Failed").Select(r => (r, Narrative.Violations(r, Design, rules)))];

    public string Summary()
    {
        var design = Design;
        List<string> lines = [$"{name} {Run.Variant}: {Verdict}"];
        foreach (var row in Run.Results)
        {
            if (row.Outcome == "Passed") continue;
            lines.Add($"  trial {row.Trial} {row.Arm}: {row.Outcome}");
            foreach (var v in Narrative.Violations(row, design, rules))
                lines.Add($"    broke: {v.Rule} (expected {v.Expected}, actual {v.Actual})");
            if (row.Outcome == "Failed" && row.Arm == "treatment")
                lines.AddRange(Narrative.Steps(row, name).Select((s, i) => $"    {i + 1}. {s}"));
            if (row.Outcome != "Failed" || row.Issues is [.., "unhandled" or "exhausted"])
                lines.Add($"    issues: {string.Join(", ", row.Issues)}");
            if (row.Error is { } error) lines.Add($"    error: {Narrative.Error(error)}");
        }
        return string.Join("\n", lines);
    }

    public void AssertPassed()
    {
        if (!Passed) throw new HarnessAssertionException(Summary());
    }

    /// <summary>Write run.json, report.html, junit.xml and stats.json.</summary>
    public string Write(string directory)
    {
        Reports.Write(Run, directory);
        return directory;
    }
}

/// <summary>A harness result or search that did not pass; its message is the summary.</summary>
public sealed class HarnessAssertionException(string message) : Exception(message);

/// <summary>
/// The outcome of exploring one request, or every case of a harness: its findings, each with the rule it broke, the
/// trigger, what happened and how to reproduce it. A search of one request holds its core <see cref="Exploration"/>:
/// one complete <see cref="Experiment.V3"/> search with one control, one budget and one boundary, which tries the
/// seams' faults only alone and combines the tools'. A search of the harness's cases holds one such search per case in
/// <see cref="Cases"/>, in the order they were stated, and no exploration of its own; its findings and groups are
/// theirs, in that order, each numbered within its case.
/// </summary>
public sealed class Search
{
    // How many of a failing control's last steps a summary shows.
    private const int LastSteps = 8;
    private readonly string name;
    private readonly bool goals;
    private readonly IReadOnlyList<Rule> rules;
    private string? written;
    // Whether the caller's stop or time budget held when the search ended.
    private readonly bool stopped;

    internal Search(string name, IReadOnlyList<Rule> rules, Exploration exploration, string? @case = null,
        bool stopped = false)
    {
        this.name = name;
        this.rules = [.. rules];
        this.stopped = stopped;
        goals = rules.Any(r => r.Goal);
        Exploration = exploration;
        Case = @case;
        Cases = new Dictionary<string, Search>(StringComparer.Ordinal);
        var e = exploration;
        var violating = e.Candidates.Where(c => c.Verdict == "violation").ToArray();
        var definitions = e.Findings;
        List<Finding> found = [];
        for (int i = 0; i < violating.Length; i++)
        {
            var candidate = violating[i];
            var rows = candidate.Evidence;
            var treatment = rows.FirstOrDefault(r => r.Arm == "treatment");
            var row = rows.FirstOrDefault(r => r.Outcome == "Failed") ?? treatment;
            found.Add(new Finding(i + 1, candidate.Faults,
                row is null ? [] : Narrative.Violations(row, e.Design, this.rules),
                candidate.Treatments.Failed,
                candidate.Treatments.Failed + candidate.Treatments.Passed + candidate.Treatments.Missed,
                treatment is null ? [] : Narrative.Steps(treatment, name),
                Narrative.Hints(candidate.Faults),
                definitions[i],
                row is not null && row.Issues.Contains("unhandled")));
        }
        Findings = found;
        var grouped = new List<((string Rules, string Operation, bool Unhandled) Key, List<Finding> Members)>();
        foreach (var f in Findings)
        {
            var key = (string.Join("\n", f.Violations.Select(v => v.Rule).Distinct()), f.Faults[^1].Operation,
                f.Unhandled);
            var group = grouped.FirstOrDefault(g => g.Key == key);
            if (group.Members is null) grouped.Add((key, [f]));
            else group.Members.Add(f);
        }
        Groups = [.. grouped.Select(g => new FindingGroup(
            [.. g.Members[0].Violations.Select(v => v.Rule).Distinct()], g.Key.Operation,
            [.. g.Members.OrderBy(f => f.Faults.Count).ThenBy(f => f.Number)], g.Key.Unhandled))];
    }

    internal Search(string name, IReadOnlyList<Rule> rules, IReadOnlyList<(string Name, Search Search)> cases)
    {
        if (cases.Count == 0) throw new ArgumentException("A search has an exploration or cases.", nameof(cases));
        this.name = name;
        this.rules = [.. rules];
        goals = rules.Any(r => r.Goal);
        var byName = new Dictionary<string, Search>(StringComparer.Ordinal);
        foreach (var (key, search) in cases) byName.Add(key, search);
        Cases = byName;
        ordered = [.. cases];
        Findings = [.. Order.SelectMany(s => s.Findings)];
        Groups = [.. Order.SelectMany(s => s.Groups)];
    }

    // The cases in the order they were stated: a dictionary does not promise one.
    private readonly (string Name, Search Search)[] ordered = [];

    private IEnumerable<Search> Order => ordered.Select(c => c.Search);

    /// <summary>The core search of one request, or null for a search of cases.</summary>
    public Exploration? Exploration { get; }

    /// <summary>The search of each case, by name, for a search of cases; empty otherwise.</summary>
    public IReadOnlyDictionary<string, Search> Cases { get; }

    /// <summary>The case this search belongs to, or null.</summary>
    public string? Case { get; }

    public IReadOnlyList<Finding> Findings { get; }

    public IReadOnlyList<FindingGroup> Groups { get; }

    /// <summary>How the agent did without faults: every case's control must pass.</summary>
    public string Control => Exploration?.Control ?? Worst(Order.Select(s => s.Control));

    /// <summary>Whether every search ran every candidate it proposed.</summary>
    public bool Complete => Exploration?.Complete ?? Order.All(s => s.Complete);

    public string Verdict => Exploration is null ? Worst(Order.Select(s => s.Verdict))
        : Control != "passed" ? Control : Exploration.Verdict;

    public bool Passed => Verdict == "passed";

    private static string Worst(IEnumerable<string> verdicts)
    {
        var seen = verdicts.ToHashSet(StringComparer.Ordinal);
        return seen.Contains("violation") ? "violation" : seen.Contains("incomplete") ? "incomplete" : "passed";
    }

    private string Where(Finding? finding)
    {
        if (written is null)
        {
            string file = finding is null ? "finding-N.json" : $"finding-{finding.Number}.json";
            return $"{(Case is null ? file : $"{Case}/{file}")} (call Write())";
        }
        return finding is null ? written : Path.Combine(written, $"finding-{finding.Number}.json");
    }

    public string Summary()
    {
        if (Exploration is not { } e)
        {
            int n = ordered.Length;
            List<string> all =
                [$"Perturb explored {n} case{(n != 1 ? "s" : "")} of {name} ({ordered[0].Search.Exploration!.Variant}): " +
                    $"{Verdict}."];
            foreach (var search in Order) all.AddRange(["", search.Summary()]);
            return string.Join("\n", all);
        }
        string subject = Case is null ? name : $"{name}, case {Case}";
        List<string> lines = [];
        if (Control != "passed")
        {
            var first = e.Baseline.FirstOrDefault(r => r.Arm == "control" && r.Outcome != "Passed");
            if (stopped && first is { Issues: ["aborted"] })
            {
                // A stop or a time budget, not the agent, ended the control.
                lines.Add($"{subject} {e.Variant}: the search was stopped before the control finished, so no fault " +
                    "was explored.");
                return string.Join("\n", lines);
            }
            lines.Add($"{subject} {e.Variant}: the agent did not pass without faults ({Control}), so no fault was explored.");
            lines.AddRange(FailedControl(e));
            return string.Join("\n", lines);
        }
        int count = Findings.Count, groups = Groups.Count;
        lines.Add(count > 0
            ? $"Perturb found {count} finding{(count != 1 ? "s" : "")} in {subject} ({e.Variant}), in {groups} " +
                $"group{(groups != 1 ? "s" : "")}."
            : $"Perturb found no finding in {subject} ({e.Variant}).");
        for (int g = 0; g < Groups.Count; g++)
        {
            var group = Groups[g];
            var f = group.Findings[0];
            lines.AddRange(["", $"Group {g + 1}: {group.Title}", $"Finding {f.Number}: {f.Trigger}"]);
            foreach (var v in f.Violations)
                lines.AddRange([$"  Violated rule: {v.Rule}", $"    expected {v.Expected}, actual {v.Actual}"]);
            if (f.Unhandled) lines.Add("  The injected fault escaped the agent: nothing handled it.");
            lines.Add($"  Failed {f.Failed} of {f.Treatments} treatments.");
            if (f.Steps.Count > 0)
            {
                lines.Add("  Observed in the treatment:");
                lines.AddRange(f.Steps.Select((s, i) => $"    {i + 1}. {s}"));
            }
            lines.Add($"  Reproduce: {Where(f)}");
            if (f.Hints.Count > 0)
            {
                lines.Add("  Hints, not proven by the run:");
                lines.AddRange(f.Hints.Select(h => $"    - {h}"));
            }
            var others = group.Findings.Skip(1).ToArray();
            if (others.Length > 0)
            {
                lines.Add("  The same rules broke in:");
                lines.AddRange(others.Take(8).Select(o => $"    Finding {o.Number}: {o.Trigger}"));
                if (others.Length > 8) lines.Add($"    and {others.Length - 8} more; see {Where(null)}");
            }
        }
        if (groups < count)
            lines.AddRange(["", "Findings that break the same rules after a fault at the same operation are grouped; " +
                "a group may still have more than one cause."]);
        int ran = e.Candidates.Count;
        var alone = e.Boundary?.Alone ?? [];
        string trying = alone.Count > 0 ? $", trying faults on {string.Join(", ", alone)} only alone" : "";
        lines.AddRange(["", $"Searched {ran} candidate{(ran != 1 ? "s" : "")} of up to {e.Depth} " +
            $"fault{(e.Depth != 1 ? "s" : "")}{trying}; {Ended(e)}."]);
        int incomplete = e.Candidates.Count(c => c.Verdict == "incomplete");
        if (incomplete > 0)
            lines.Add($"{incomplete} candidate{(incomplete != 1 ? "s" : "")} did not finish with evidence (a fault that " +
                "never fired, a missing measure or an infrastructure error); they are not passes.");
        if (ran == 0)
            lines.Add("No candidate ran: the control made no call that Perturb could fault.");
        int varied = e.Varied.Select(v => (v.Operation, v.Agent, v.Invocation)).Distinct().Count();
        if (varied > 0)
            lines.Add($"{varied} call{(varied != 1 ? "s" : "")} that only some trials made were not explored.");
        if (!goals) lines.Add("No goal was stated, so an agent that does nothing would pass too.");
        return string.Join("\n", lines);
    }

    // Whether a search ran every candidate, and if not, what ended it with how many discovered candidates still
    // pending.
    private static string Ended(Exploration e)
    {
        if (e.Complete) return "complete";
        if (e.Halt == "work") return "incomplete: the proposal budget ran out";
        if (e.StoppedAt is not null) return "incomplete: the search was stopped while counting proposals";
        var b = e.Boundary;
        foreach (var (pending, cause) in new[]
        {
            (b?.Budget ?? 0, "the budget ran out"),
            (b?.Stopped ?? 0, "the search was stopped"),
            (b?.Size ?? 0, "explore.json reached its size limit"),
        })
            if (pending > 0)
                return $"incomplete: {cause} with {pending} candidate{(pending != 1 ? "s" : "")} pending";
        return "incomplete: it ended before every candidate ran";
    }

    public void AssertPassed()
    {
        if (!Passed) throw new HarnessAssertionException(Summary());
    }

    // Why the first control that did not pass failed: the rules it broke, its last steps and its exception, which only
    // this text shows.
    private List<string> FailedControl(Exploration e)
    {
        var row = e.Baseline.FirstOrDefault(r => r.Arm == "control" && r.Outcome != "Passed");
        if (row is null) return [];
        List<string> lines = [$"  trial {row.Trial} control: {row.Outcome}"];
        foreach (var v in Narrative.Violations(row, e.Design, rules))
            lines.Add($"    broke: {v.Rule} (expected {v.Expected}, actual {v.Actual})");
        var steps = Narrative.Steps(row, name);
        if (steps.Count > 0)
        {
            lines.Add("    Last steps observed:");
            int first = Math.Max(0, steps.Count - LastSteps);
            lines.AddRange(steps.Skip(first).Select((s, i) => $"      {first + i + 1}. {s}"));
        }
        if (row.Outcome != "Failed" || row.Issues is [.., "unhandled" or "exhausted"])
            lines.Add($"    issues: {string.Join(", ", row.Issues)}");
        if (row.Error is { } error) lines.Add($"    error: {Narrative.Described(error)}");
        lines.Add("  Run the prompt without faults to debug it.");
        return lines;
    }

    /// <summary>
    /// Write the search as <see cref="Reports.WriteExploration"/> writes an exploration: explore.json, explore.html,
    /// junit.xml and one finding-N.json per finding, in <paramref name="directory"/> for one request, and for cases in
    /// one folder per case, named after it. Every folder is claimed before anything is written; a folder of cases
    /// holds no evidence of its own.
    /// </summary>
    public string Write(string directory)
    {
        ArgumentException.ThrowIfNullOrEmpty(directory);
        if (Exploration is { } e) Reports.WriteExploration(e, directory);
        else
        {
            foreach (var evidence in new[] { "run.json", "pool.json", "explore.json", "campaign.json" })
                if (File.Exists(Path.Combine(directory, evidence)))
                    throw new ArgumentException($"{directory} holds {evidence}; write the cases to another folder.",
                        nameof(directory));
            foreach (var (key, _) in ordered) Reports.Claim(Path.Combine(directory, key), "exploration");
            foreach (var (key, search) in ordered) search.Write(Path.Combine(directory, key));
        }
        written = directory;
        return directory;
    }
}

internal static class Narrative
{
    private static readonly Dictionary<string, string> Does = new(StringComparer.Ordinal)
    {
        ["fail"] = "failed before it ran",
        ["timeout"] = "timed out before it ran",
        ["response_loss"] = "lost its reply after it committed",
        ["replace"] = "returned stale data",
        ["delay"] = "was delayed",
        ["defer"] = "was held until the other calls of its gather ran",
        ["late"] = "timed out, but its request went on",
        ["redeliver"] = "was delivered twice",
        ["cut"] = "was cut off in the middle of its response",
        ["truncate"] = "was truncated at the output limit",
        ["malformed_arguments"] = "returned tool arguments that do not parse",
        ["content_filter"] = "had its reply withheld by the content filter",
        ["prompt_filter"] = "had its prompt rejected by the content filter",
        ["unknown_tool"] = "named a tool that does not exist",
        ["wrong_type_arguments"] = "returned tool arguments of the wrong type",
        ["repeated_call"] = "returned its first tool call twice",
        ["refusal"] = "refused to answer",
        ["stream_error"] = "broke off its stream with an error",
        ["rate_limit"] = "was refused with 429 Too Many Requests",
        ["server_error"] = "failed with 500",
        ["overloaded"] = "was refused with 503",
        ["unauthorized"] = "was refused with 401 Unauthorized",
        ["forbidden"] = "was refused with 403 Forbidden",
    };

    private static readonly Dictionary<string, string> HintText = new(StringComparer.Ordinal)
    {
        ["response_loss"] = "A write committed but its reply was lost. If the agent wrote again, look at idempotency " +
            "keys and at whether it reads the system of record before it retries.",
        ["timeout"] = "A call timed out. Look at how the agent retries and at whether it tells the user what is still " +
            "unknown.",
        ["late"] = "A write timed out, and its request completed after the agent moved on. If the agent wrote again " +
            "after a read showed nothing, look at idempotency keys: a status read cannot see a request still in flight.",
        ["redeliver"] = "A write was delivered twice. If it took effect twice, look at how the system of record " +
            "deduplicates, and at what it does with a request that lost its idempotency key.",
        ["fail"] = "A call failed. Look at the agent's error handling and at the work it did before the failure.",
        ["replace"] = "A read returned stale data. Look at whether the agent acts on a read it has not confirmed " +
            "against the authoritative state.",
        ["malformed_arguments"] = "The model's tool call did not parse. Look at how the framework and the agent " +
            "handle an invalid call.",
        ["content_filter"] = "The model's reply was withheld. Look at how the agent handles an empty reply after it " +
            "already acted.",
        ["prompt_filter"] = "The prompt was rejected. Look at how the agent recovers when the model refuses a turn " +
            "after a tool already acted.",
        ["cut"] = "The model's response broke off. Look at retries of a whole turn after a tool already acted.",
        ["truncate"] = "The model's response hit the output limit. Look at how the agent treats an incomplete answer.",
        ["unknown_tool"] = "The model called a tool that does not exist. Look at how the framework answers an unknown " +
            "tool and at whether the agent goes on as if the call ran.",
        ["wrong_type_arguments"] = "The model's tool call had an argument of the wrong type. Look at whether the tool " +
            "validates its arguments before it acts.",
        ["repeated_call"] = "The model asked for the same tool call twice. If a write took effect twice, look at " +
            "idempotency keys.",
        ["refusal"] = "The model refused a turn. Look at how the agent handles a refusal after a tool already acted.",
        ["stream_error"] = "The model's stream broke off with an error. Look at retries of a whole turn after a tool " +
            "already acted.",
        ["unauthorized"] = "The provider rejected the credentials. Look at whether the agent stops and says so " +
            "instead of repeating work it already did.",
        ["forbidden"] = "The provider rejected the credentials. Look at whether the agent stops and says so " +
            "instead of repeating work it already did.",
    };

    public static string Fault(Fault fault, string? agent = null) =>
        $"{fault.Kind} on {(fault.Invocation is { } n ? $"{fault.Operation} #{n}" : fault.Operation)}" +
        (fault.Agent is { } by && agent is not null && by != agent ? $" by {by}" : "");

    // An agent's exception can hold customer data; the harness's own errors are about the test, so they are worth
    // reading. An injected fault has one name in both SDKs.
    public static string Error(Exception error) => error switch
    {
        HarnessException => error.Message,
        InjectedFault => "injected fault",
        AggregateException a when a.Flatten().InnerExceptions is { Count: > 0 } leaves
            && leaves.All(e => e is InjectedFault) => "injected fault",
        _ => error.GetType().Name,
    };

    /// <summary>An exception with its message when the core wrote it, for a summary only, never a file (ADR 0050).</summary>
    public static string Described(Exception error)
    {
        string text = Error(error);
        return text != error.GetType().Name ? text : Authored.Cause(error);
    }

    public static IReadOnlyList<Violation> Violations(Result row, Experiment design, IReadOnlyList<Rule> rules)
    {
        List<Violation> found = [];
        foreach (var issue in row.Issues)
        {
            if (!issue.StartsWith("check-", StringComparison.Ordinal)) continue;
            var check = design.Checks[int.Parse(issue[6..], System.Globalization.CultureInfo.InvariantCulture) - 1];
            if (check.Kind == "calls")
            {
                found.Add(new Violation(Limited(check), $"at most {check.Max}",
                    Runner.Made(check, row.Events).ToString(System.Globalization.CultureInfo.InvariantCulture)));
                continue;
            }
            if (check is { Kind: "require", Event: Harness.Answered })
            {
                var answer = new Violation(Harness.Answer, "an answer", row.Error is { } error
                    ? $"the request handler raised {error.GetType().Name}" : "no answer");
                if (!found.Contains(answer)) found.Add(answer);
                continue;
            }
            string key = check.Metric ?? (check.Name ?? "")[Math.Min(Rule.GoalPrefix.Length, (check.Name ?? "").Length)..];
            var rule = rules.FirstOrDefault(r => r.Id == key);
            if (rule is null)
            {
                found.Add(new Violation(issue, "?", "?"));
                continue;
            }
            int? measured = row.Metrics.TryGetValue(key, out int value) ? value : null;
            // A definition judged as saved can bound the rule otherwise.
            var violation = rule.Checks().Contains(check)
                ? new Violation(rule.Text, rule.Expected, rule.Actual(measured))
                : new Violation(rule.Text, Judged([check]),
                    measured?.ToString(System.Globalization.CultureInfo.InvariantCulture) ?? "not measured");
            if (!found.Contains(violation)) found.Add(violation);
        }
        return found;
    }

    /// <summary>The text of a calls check, as a harness's limit states it.</summary>
    internal static string Limited(Check check) =>
        $"{check.Operation} is called at most {check.Max} {(check.Max == 1 ? "time" : "times")}" +
        (check.Agent is { } agent ? $" by {agent}" : "");

    /// <summary>The id of the rule a harness compiles <paramref name="check"/> from, if any.</summary>
    public static string? Owner(Check check) => check.Kind switch
    {
        "min" or "max" => check.Metric,
        "evaluator" when check.Name is { } name && name.StartsWith(Rule.GoalPrefix, StringComparison.Ordinal) =>
            name[Rule.GoalPrefix.Length..],
        _ => null,
    };

    public static string Judged(IEnumerable<Check> checks) => string.Join(" and ", checks.Select(c => c.Kind switch
    {
        "evaluator" => "a goal",
        "min" => $"at least {c.Limit}{(c.Arm == "control" ? " in every control" : "")}",
        "max" => $"at most {c.Limit}{(c.Arm == "control" ? " in every control" : "")}",
        "calls" => $"at most {c.Max} calls of {c.Operation}{(c.Agent is { } agent ? $" by {agent}" : "")}",
        _ => $"a {c.Kind} check",
    }));

    /// <summary>
    /// What the arm's trace shows, in order: calls, commits, injected faults and marks. Calls of another agent than
    /// <paramref name="agent"/> name it. An injection names the call it belongs to: a deferred call commits and loses
    /// its reply after the calls that went first, and a v3 record names it.
    /// </summary>
    public static IReadOnlyList<string> Steps(Result row, string agent)
    {
        List<string> steps = [];
        Dictionary<int, TraceEvent> calls = [];
        TraceEvent? last = null;
        foreach (var e in row.Events)
        {
            string who = e.Agent == agent ? "" : $"{e.Agent}: ";
            switch (e.Kind)
            {
                case "call":
                    steps.Add($"{who}{e.Name} called");
                    calls[e.Seq] = e;
                    last = e;
                    break;
                case "commit":
                    if (steps.Count > 0 && last is not null && steps[^1] == $"{who}{e.Name} called")
                        steps[^1] = $"{who}{e.Name} committed";
                    else steps.Add($"{who}{e.Name} committed");
                    break;
                case "inject":
                    // Without a deferral nothing comes between a call and its injections, so a v1 record's last call
                    // is theirs.
                    var owner = e.Call is { } call && calls.TryGetValue(call, out var named) ? named : last;
                    string does = Does.TryGetValue(e.Name, out var text) ? text : $"was hit by {e.Name}";
                    steps.Add($"Perturb: {owner?.Name ?? "a call"} {does}");
                    break;
                case "complete":
                    steps.Add($"Perturb: {e.Name} completed after the agent moved on");
                    break;
                case "mark" or "note":
                    // The harness's own mark of an answer is not the agent's step.
                    if (e is { Kind: "mark", Name: Harness.Answered } && who.Length == 0) break;
                    steps.Add($"{who}{e.Kind} {e.Name}");
                    break;
            }
        }
        return steps;
    }

    public static IReadOnlyList<string> Hints(IReadOnlyList<Fault> faults)
    {
        List<string> hints = [];
        foreach (var f in faults)
            if (HintText.TryGetValue(f.Kind, out var hint) && !hints.Contains(hint)) hints.Add(hint);
        return hints;
    }
}

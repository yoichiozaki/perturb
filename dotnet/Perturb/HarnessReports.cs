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
    public string Trigger => string.Join("; ", Faults.Select(Narrative.Fault));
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

/// <summary>One search of an exploration: what it tried and the core exploration that records every candidate it ran.</summary>
public sealed record Stage(string Title, Exploration Exploration);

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
            if (row.Outcome != "Failed" || row.Issues.Contains("unhandled"))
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
/// The outcome of an exploration: its findings, each with the rule it broke, the trigger, what happened and how to
/// reproduce it. An exploration runs in stages, each a complete core search with its own control;
/// <see cref="Skipped"/> says why a planned stage did not run. A fault set that an earlier stage already reported is
/// not reported again.
/// </summary>
public sealed class Search
{
    // How many of a failing control's last steps a summary shows.
    private const int LastSteps = 8;
    private readonly string name;
    private readonly bool goals;
    private readonly IReadOnlyList<Rule> rules;
    private string? written;

    internal Search(string name, IReadOnlyList<Rule> rules, IReadOnlyList<Stage> stages, string? skipped = null)
    {
        if (stages.Count == 0) throw new ArgumentException("A search has at least one stage.", nameof(stages));
        this.name = name;
        this.rules = [.. rules];
        goals = rules.Any(r => r.Goal);
        Stages = [.. stages];
        Skipped = skipped;
        List<Finding> found = [];
        var reported = new HashSet<string>(StringComparer.Ordinal);
        foreach (var stage in Stages)
        {
            var e = stage.Exploration;
            var violating = e.Candidates.Where(c => c.Verdict == "violation").ToArray();
            var definitions = e.Findings;
            for (int i = 0; i < violating.Length; i++)
            {
                var candidate = violating[i];
                if (!reported.Add(Key(candidate.Faults))) continue;
                int n = found.Count + 1;
                var rows = candidate.Evidence;
                var treatment = rows.FirstOrDefault(r => r.Arm == "treatment");
                var row = rows.FirstOrDefault(r => r.Outcome == "Failed") ?? treatment;
                var definition = definitions[i];
                string stem = e.Design.Name.Length > 50 ? e.Design.Name[..50] : e.Design.Name;
                found.Add(new Finding(n, candidate.Faults,
                    row is null ? [] : Narrative.Violations(row, e.Design, rules),
                    candidate.Treatments.Failed,
                    candidate.Treatments.Failed + candidate.Treatments.Passed + candidate.Treatments.Missed,
                    treatment is null ? [] : Narrative.Steps(treatment, name),
                    Narrative.Hints(candidate.Faults),
                    definition.Derive(definition.Faults, definition.Faults.Select(f => f.Kind)
                        .Where(k => !Experiment.IsBuiltIn(k)).ToHashSet(StringComparer.Ordinal),
                        name: $"{stem}-finding-{n}"),
                    row is not null && row.Issues.Contains("unhandled")));
            }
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

    private static string Key(IReadOnlyList<Fault> faults) =>
        string.Join("\n", faults.Select(f => f.ToString()).Order(StringComparer.Ordinal));

    public IReadOnlyList<Stage> Stages { get; }

    public string? Skipped { get; }

    public IReadOnlyList<Finding> Findings { get; }

    public IReadOnlyList<FindingGroup> Groups { get; }

    /// <summary>How the agent did without faults: every stage's control must pass.</summary>
    public string Control
    {
        get
        {
            var controls = Stages.Select(s => s.Exploration.Control).ToHashSet(StringComparer.Ordinal);
            return controls.Contains("violation") ? "violation" : controls.Contains("incomplete") ? "incomplete"
                : "passed";
        }
    }

    /// <summary>Whether every planned stage ran every candidate it proposed.</summary>
    public bool Complete => Skipped is null && Stages.All(s => s.Exploration.Complete);

    public string Verdict
    {
        get
        {
            if (Control != "passed") return Control;
            var verdicts = Stages.Select(s => s.Exploration.Verdict).ToHashSet(StringComparer.Ordinal);
            if (verdicts.Contains("violation")) return "violation";
            return verdicts.SetEquals(["passed"]) && Skipped is null ? "passed" : "incomplete";
        }
    }

    public bool Passed => Verdict == "passed";

    private string Where(Finding? finding) => written is null
        ? $"{(finding is null ? "finding-N.json" : $"finding-{finding.Number}.json")} (call Write())"
        : finding is null ? written : Path.Combine(written, $"finding-{finding.Number}.json");

    public string Summary()
    {
        var e = Stages[0].Exploration;
        List<string> lines = [];
        if (Control != "passed")
        {
            lines.Add($"{name} {e.Variant}: the agent did not pass without faults ({Control}), so no fault was explored.");
            lines.AddRange(FailedControl());
            return string.Join("\n", lines);
        }
        int count = Findings.Count, groups = Groups.Count;
        lines.Add(count > 0
            ? $"Perturb found {count} finding{(count != 1 ? "s" : "")} in {name} ({e.Variant}), in {groups} " +
                $"group{(groups != 1 ? "s" : "")}."
            : $"Perturb found no finding in {name} ({e.Variant}).");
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
        lines.Add("");
        foreach (var stage in Stages)
        {
            var s = stage.Exploration;
            int ran = s.Candidates.Count;
            string state = s.Complete ? "complete"
                : "incomplete: the budget or a stop ended it before every candidate ran";
            lines.Add($"{stage.Title}: {ran} candidate{(ran != 1 ? "s" : "")} of up to {s.Depth} " +
                $"fault{(s.Depth != 1 ? "s" : "")}; {state}.");
        }
        if (Skipped is not null) lines.Add(Skipped);
        var candidates = Stages.SelectMany(s => s.Exploration.Candidates).ToArray();
        int incomplete = candidates.Count(c => c.Verdict == "incomplete");
        if (incomplete > 0)
            lines.Add($"{incomplete} candidate{(incomplete != 1 ? "s" : "")} did not finish with evidence (a fault that " +
                "never fired, a missing measure or an infrastructure error); they are not passes.");
        if (candidates.Length == 0)
            lines.Add("No candidate ran: the control made no call that Perturb could fault.");
        int varied = Stages.SelectMany(s => s.Exploration.Varied).Select(v => (v.Operation, v.Agent, v.Invocation))
            .Distinct().Count();
        if (varied > 0)
            lines.Add($"{varied} call{(varied != 1 ? "s" : "")} that only some trials made were not explored.");
        if (!goals) lines.Add("No goal was stated, so an agent that does nothing would pass too.");
        return string.Join("\n", lines);
    }

    public void AssertPassed()
    {
        if (!Passed) throw new HarnessAssertionException(Summary());
    }

    // Why the first control that did not pass failed: the rules it broke, its last steps and its exception, which only
    // this text shows.
    private List<string> FailedControl()
    {
        foreach (var stage in Stages)
        {
            var e = stage.Exploration;
            var row = e.Baseline.FirstOrDefault(r => r.Arm == "control" && r.Outcome != "Passed");
            if (row is null) continue;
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
            if (row.Outcome != "Failed" || row.Issues.Contains("unhandled"))
                lines.Add($"    issues: {string.Join(", ", row.Issues)}");
            if (row.Error is { } error) lines.Add($"    error: {Narrative.Described(error)}");
            lines.Add("  Run the prompt without faults to debug it.");
            return lines;
        }
        return [];
    }

    /// <summary>
    /// Write one finding-N.json per finding and, for each stage, explore.json, explore.html and junit.xml in
    /// <c>stage-N</c>. Finding files and stage folders of an earlier search are removed; a stage folder that holds
    /// anything else is left alone. Every folder is claimed before anything is written.
    /// </summary>
    public string Write(string directory)
    {
        ArgumentException.ThrowIfNullOrEmpty(directory);
        foreach (var evidence in new[] { "run.json", "pool.json", "explore.json" })
            if (File.Exists(Path.Combine(directory, evidence)))
                throw new ArgumentException($"{directory} holds {evidence}; write the search to another folder.",
                    nameof(directory));
        for (int n = 0; n < Stages.Count; n++) Reports.Claim(Path.Combine(directory, $"stage-{n + 1}"), "exploration");
        // A finding run cannot read is refused before anything is written.
        var outputs = Findings.Select(f => ($"finding-{f.Number}.json", Reports.Finding(f.Definition, f.Number)))
            .ToList();
        for (int n = 0; n < Stages.Count; n++)
            Reports.WriteExploration(Stages[n].Exploration, Path.Combine(directory, $"stage-{n + 1}"));
        var stale = Directory.GetFiles(directory, "finding-*.json").Where(p =>
        {
            string file = Path.GetFileName(p);
            return file.Length > 13 && file[8..^5].All(char.IsAsciiDigit) && !outputs.Any(o => o.Item1 == file);
        }).ToList();
        Reports.Publish(directory, outputs, stale);
        foreach (var folder in Directory.GetDirectories(directory, "stage-*"))
        {
            string number = Path.GetFileName(folder)[6..];
            if (number.Length == 0 || number[0] == '0' || !number.All(char.IsAsciiDigit)
                || (number.Length < 10 && int.Parse(number, CultureInfo.InvariantCulture) <= Stages.Count))
                continue;
            var entries = Directory.GetFileSystemEntries(folder);
            if (entries.Length > 0 && entries.All(e => File.Exists(e) && OwnStageFile(Path.GetFileName(e))))
            {
                foreach (var entry in entries) File.Delete(entry);
                Directory.Delete(folder);
            }
        }
        written = directory;
        return directory;
    }

    private static bool OwnStageFile(string name) => name is "explore.json" or "explore.html" or "junit.xml"
        || (name.StartsWith("finding-", StringComparison.Ordinal) && name.EndsWith(".json", StringComparison.Ordinal)
            && name.Length > 13 && name[8..^5].All(char.IsAsciiDigit));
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
        ["cut"] = "was cut off in the middle of its response",
        ["truncate"] = "was truncated at the output limit",
        ["malformed_arguments"] = "returned tool arguments that do not parse",
        ["content_filter"] = "had its reply withheld by the content filter",
        ["prompt_filter"] = "had its prompt rejected by the content filter",
        ["rate_limit"] = "was refused with 429 Too Many Requests",
        ["server_error"] = "failed with 500",
        ["overloaded"] = "was refused with 503",
    };

    private static readonly Dictionary<string, string> HintText = new(StringComparer.Ordinal)
    {
        ["response_loss"] = "A write committed but its reply was lost. If the agent wrote again, look at idempotency " +
            "keys and at whether it reads the system of record before it retries.",
        ["timeout"] = "A call timed out. Look at how the agent retries and at whether it tells the user what is still " +
            "unknown.",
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
    };

    public static string Fault(Fault fault) =>
        $"{fault.Kind} on {(fault.Invocation is { } n ? $"{fault.Operation} #{n}" : fault.Operation)}";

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
        "min" => $"at least {c.Limit}",
        "max" => $"at most {c.Limit}",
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

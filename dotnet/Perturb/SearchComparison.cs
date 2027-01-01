using System.Text;
using System.Text.Json;

namespace Perturb;

/// <summary>One exploration of a <see cref="SearchComparison"/>, in brief.</summary>
public sealed record SearchSide(string Variant, int Depth, int Budget, string Control, bool Complete, string Verdict,
    int Candidates, int Findings);

/// <summary>
/// A fault set that violated a check in one exploration, and how the other one judged it: <c>violation</c>,
/// <c>passed</c>, <c>incomplete</c>, <c>ineffective</c> or <c>not run</c>. <c>Finding</c> numbers it among the findings
/// (<c>finding-N.json</c>) of the later exploration for a new, persisting, masked or unsearched finding, else of the
/// earlier one; <c>Issues</c> are that candidate's. <c>By</c>, for a masked finding only, numbers the earlier findings
/// it contains.
/// </summary>
public sealed record SearchChange(int Finding, IReadOnlyList<Fault> Faults, IReadOnlyList<string> Issues, string Before,
    string After, IReadOnlyList<int>? By = null);

/// <summary>
/// A call the earlier search placed faults on after <c>Faults</c> (none for the control) that the later search made in
/// only <c>Trials</c> of its arms there: the k-th <c>Invocation</c> of <c>Operation</c> by <c>Agent</c>.
/// </summary>
public sealed record LostCall(IReadOnlyList<Fault> Faults, string Operation, string Agent, int Invocation, int Trials);

/// <summary>
/// The findings of a later exploration against those of an earlier one of the same executable definition, matched by
/// their exact fault sets (ADR 0039, #53). A later finding whose fault set violated a check before is
/// <c>Persisting</c> when it breaks no check the earlier finding did not, and <c>New</c> otherwise. One whose set the
/// earlier search did not run is <c>Masked</c> when the set contains earlier findings (<c>By</c>): the earlier search
/// skipped it as their superset. A failure that lasts from a call contains the fail at the call the earlier search
/// listed at that ordinal after the same faults (#76). It is <c>Unsearched</c> when the earlier search could not cover it: the set has more
/// faults than its depth or a kind it did not register, a budget or a stop ended it, or one of its incomplete
/// candidates is the set or a part of it. Any other later finding is <c>New</c>. An earlier finding is <c>Fixed</c>
/// when the later search ran its fault set and passed, and <c>Unresolved</c> when it left it incomplete or ineffective
/// or did not run it. A call the earlier search placed faults on after some fault set (or none) is <c>Lost</c> when the
/// later search made it in only some of its arms after the same set; a call the agent no longer makes is not lost.
/// <c>Verdict</c> is <c>violation</c> for a new finding or a later control that failed, <c>incomplete</c> when
/// <c>Reasons</c> say why the comparison cannot vouch for what it did not find (among them a masked finding that broke
/// a check its earlier findings did not, an unsearched finding and a lost call, while one placement that changed
/// nothing is no reason by itself), and <c>passed</c> otherwise: a persisting or masked finding is known, so it does
/// not fail the comparison.
/// </summary>
public sealed record SearchComparison(string Name, string Target, SearchSide Before, SearchSide After, string Verdict,
    IReadOnlyList<SearchChange> New, IReadOnlyList<SearchChange> Persisting, IReadOnlyList<SearchChange> Masked,
    IReadOnlyList<SearchChange> Unsearched, IReadOnlyList<SearchChange> Fixed, IReadOnlyList<SearchChange> Unresolved,
    IReadOnlyList<LostCall> Lost, IReadOnlyList<string> Reasons)
{
    /// <summary>
    /// What the hosts of the two searches registered differently (ADR 0052). It never decides the verdict: a kind only
    /// the later search registered makes the findings that use it unsearched.
    /// </summary>
    public RegisteredChange Registered { get; init; } = RegisteredChange.None;

    /// <summary>The host's manifest entries that differ between the two searches, in ordinal order; they never decide
    /// the verdict. The perturb.* entries describe the SDK, not the system, and are never compared.</summary>
    public IReadOnlyList<ManifestChange> Manifest { get; init; } = [];

    // Both searches have one definition, so one version.
    internal Provenance Provenance { get; init; }

    /// <summary>0 passed, 1 violation, 3 incomplete, as the command lines exit.</summary>
    public int ExitCode => Verdict switch { "passed" => 0, "violation" => 1, _ => 3 };

    /// <exception cref="ArgumentException">The explorations come from different executable definitions.</exception>
    public static SearchComparison Compute(Exploration before, Exploration after)
    {
        ArgumentNullException.ThrowIfNull(before);
        ArgumentNullException.ThrowIfNull(after);
        if (!JsonElement.DeepEquals(before.Design.Definition(redact: true), after.Design.Definition(redact: true)))
            throw new ArgumentException("Compare searches of the same executable experiment definition.", nameof(after));
        var known = Firsts(before);
        var now = Firsts(after);
        var found = before.Candidates.Where(c => c.Verdict == "violation")
            .Select((c, i) => (Number: i + 1, Set: Set(c.Faults), Candidate: c)).ToList();
        var stalledBefore = before.Candidates.Where(c => c.Verdict == "incomplete").Select(c => Set(c.Faults)).ToList();
        var registered = (before.Registered?.Kinds.Keys ?? []).ToHashSet(StringComparer.Ordinal);
        var unregistered = (after.Registered?.Kinds.Keys ?? []).Where(k => !registered.Contains(k))
            .ToHashSet(StringComparer.Ordinal);
        var numbers = new Dictionary<string, int>(StringComparer.Ordinal);
        for (int i = 0; i < before.Candidates.Count; i++) numbers.TryAdd(Key(before.Candidates[i].Faults), i + 1);
        var listed = before.Boundary?.Calls ?? [];

        // The set with the fail each failure that lasts in it contains, where the earlier search listed the call it
        // starts from.
        HashSet<string> Covered(Candidate c)
        {
            var held = Set(c.Faults);
            for (int i = 0; i < c.Faults.Count; i++)
            {
                var f = c.Faults[i];
                if (f.Kind == "outage" || f.Invocation is not null) continue;
                int? after = i == 0 ? 0 : numbers.TryGetValue(Key(c.Faults.Take(i)), out var m) ? m : null;
                held.UnionWith(Set(listed
                    .Where(s => s.After == after && s.Operation == f.Operation && s.Agent == f.Agent && s.Ordinal == f.Start)
                    .Select(s => new Fault(f.Operation, f.Kind, f.Agent, Invocation: s.Invocation))));
            }
            return held;
        }

        bool Uncovered(HashSet<string> set, Candidate c) => c.Faults.Count > before.Depth || !before.Complete ||
            c.Faults.Any(f => unregistered.Contains(f.Kind)) || stalledBefore.Any(part => part.IsSubsetOf(set));

        List<SearchChange> fresh = [], persisting = [], masked = [], unsearched = [], repaired = [], unresolved = [];
        int n = 0, hidden = 0;
        foreach (var c in after.Candidates.Where(c => c.Verdict == "violation"))
        {
            ++n;
            var set = Set(c.Faults);
            var first = known.GetValueOrDefault(Key(c.Faults));
            string status = first?.Verdict ?? "not run";
            if (first is not null && status == "violation")
            {
                (Broken(c).IsSubsetOf(Broken(first)) ? persisting : fresh)
                    .Add(new(n, c.Faults, c.Issues, status, "violation"));
                continue;
            }
            var held = Covered(c);
            List<int> by = first is null ? [.. found.Where(f => f.Set.IsSubsetOf(held)).Select(f => f.Number)] : [];
            if (by.Count > 0)
            {
                var broken = found.Where(f => by.Contains(f.Number)).SelectMany(f => Broken(f.Candidate))
                    .ToHashSet(StringComparer.Ordinal);
                if (!Broken(c).IsSubsetOf(broken)) ++hidden;
                masked.Add(new(n, c.Faults, c.Issues, status, "violation", by.AsReadOnly()));
            }
            else if ((status is "not run" or "incomplete") && Uncovered(set, c))
                unsearched.Add(new(n, c.Faults, c.Issues, status, "violation"));
            else fresh.Add(new(n, c.Faults, c.Issues, status, "violation"));
        }
        foreach (var (number, _, c) in found)
        {
            string status = now.GetValueOrDefault(Key(c.Faults))?.Verdict ?? "not run";
            if (status == "passed") repaired.Add(new(number, c.Faults, c.Issues, "violation", status));
            else if (status != "violation") unresolved.Add(new(number, c.Faults, c.Issues, "violation", status));
        }

        var earlierPrefix = Prefixes(before);
        var laterPrefix = Prefixes(after);
        var varied = new Dictionary<string, int>(StringComparer.Ordinal);
        foreach (var v in after.Varied) varied[Site(laterPrefix[v.After], v.Operation, v.Agent, v.Invocation)] = v.Trials;
        List<LostCall> lost = [];
        foreach (var s in before.Boundary?.Calls ?? [])
        {
            if (varied.TryGetValue(Site(earlierPrefix[s.After], s.Operation, s.Agent, s.Invocation), out int trials))
                lost.Add(new(s.After == 0 ? [] : before.Candidates[s.After - 1].Faults, s.Operation, s.Agent,
                    s.Invocation, trials));
        }

        var reasons = new List<string>();
        if (after.Control != "passed")
            reasons.Add($"the later control is {after.Control}: the control must pass to explore");
        else
        {
            if (after.Candidates.Count == 0) reasons.Add("the later search ran no candidate");
            else if (after.Candidates.All(c => c.Verdict == "ineffective"))
                reasons.Add("every later candidate changed nothing");
            if (!after.Complete) reasons.Add("the budget or a stop ended the later search");
            int stalled = after.Candidates.Count(c => c.Verdict == "incomplete");
            if (stalled > 0)
                reasons.Add($"{stalled} later candidate{(stalled != 1 ? "s" : "")} did not finish with evidence");
        }
        if (hidden > 0)
            reasons.Add($"{Plural(hidden, "later finding breaks", "later findings break")} another check than the " +
                $"findings that hid {(hidden == 1 ? "it" : "them")}");
        if (unsearched.Count > 0)
            reasons.Add("the earlier search could not cover " +
                $"{Plural(unsearched.Count, "later finding", "later findings")}: explore the baseline again with the " +
                "same depth, budget and kinds");
        if (lost.Count > 0)
            reasons.Add($"{Plural(lost.Count, "call", "calls")} that the earlier search covered now " +
                (lost.Count == 1 ? "varies" : "vary"));
        string verdict = fresh.Count > 0 || after.Control == "violation" ? "violation"
            : reasons.Count > 0 ? "incomplete" : "passed";
        return new(after.Design.Name, after.Design.Target, Side(before), Side(after), verdict, fresh.AsReadOnly(),
            persisting.AsReadOnly(), masked.AsReadOnly(), unsearched.AsReadOnly(), repaired.AsReadOnly(),
            unresolved.AsReadOnly(), lost.AsReadOnly(), reasons.AsReadOnly())
        {
            Provenance = new(after.Design.ApiVersion),
            Registered = Perturb.Registered.Change(Stated(before), Stated(after)),
            // The perturb.* entries describe the SDK, not the system under test.
            Manifest = [.. before.Manifest.Keys.Union(after.Manifest.Keys, StringComparer.Ordinal)
                .Where(k => !k.StartsWith("perturb.", StringComparison.Ordinal))
                .Order(StringComparer.Ordinal)
                .Where(k => before.Manifest.GetValueOrDefault(k) != after.Manifest.GetValueOrDefault(k))
                .Select(k => new ManifestChange(k, before.Manifest.GetValueOrDefault(k), after.Manifest.GetValueOrDefault(k)))],
        };
    }

    private static Registered Stated(Exploration e) => e.Registered
        ?? new(new Dictionary<string, OperationKind>(), new Dictionary<string, FaultPhase>());

    private static SearchSide Side(Exploration e) => new(e.Variant, e.Depth, e.Budget, e.Control, e.Complete,
        e.Verdict, e.Candidates.Count, e.Candidates.Count(c => c.Verdict == "violation"));

    private static HashSet<string> Set(IEnumerable<Fault> faults) => faults
        .Select(f => $"{f.Operation}\u0000{f.Kind}\u0000{f.Agent}\u0000{f.Invocation}\u0000{f.Ms}\u0000{f.Value}" +
            $"\u0000{f.Start}\u0000{f.Limit}\u0000{f.Domain}\u0000{f.Until}\u0000{f.Calls}")
        .ToHashSet(StringComparer.Ordinal);

    private static string Key(IEnumerable<Fault> faults) => string.Join('\u0001', Set(faults).Order(StringComparer.Ordinal));

    private static string Site(string prefix, string operation, string agent, int invocation) =>
        $"{prefix}\u0002{operation}\u0000{agent}\u0000{invocation}";

    // The checks a finding broke: its check-N and unhandled issues.
    private static HashSet<string> Broken(Candidate c) => c.Issues
        .Where(i => i.StartsWith("check-", StringComparison.Ordinal) || i == "unhandled").ToHashSet(StringComparer.Ordinal);

    private static string Plural(int n, string one, string many) => $"{n} {(n == 1 ? one : many)}";

    private static List<string> Prefixes(Exploration e) => ["", .. e.Candidates.Select(c => Key(c.Faults))];

    private static Dictionary<string, Candidate> Firsts(Exploration e)
    {
        var seen = new Dictionary<string, Candidate>(StringComparer.Ordinal);
        foreach (var c in e.Candidates) seen.TryAdd(Key(c.Faults), c);
        return seen;
    }

    /// <summary>The <c>changes.json</c> document, in the canonical encoding for two <see cref="Experiment.V3"/> searches
    /// (ADR 0080).</summary>
    public string ToJson()
    {
        using var buffer = new MemoryStream();
        using (var w = new Utf8JsonWriter(buffer, Exploration.FileOptions))
        {
            w.WriteStartObject();
            w.WriteString("name", Name);
            w.WriteString("target", Target);
            foreach (var (name, side) in new[] { ("before", Before), ("after", After) })
            {
                w.WriteStartObject(name);
                w.WriteString("variant", side.Variant);
                w.WriteNumber("depth", side.Depth);
                w.WriteNumber("budget", side.Budget);
                w.WriteString("control", side.Control);
                w.WriteBoolean("complete", side.Complete);
                w.WriteString("verdict", side.Verdict);
                w.WriteNumber("candidates", side.Candidates);
                w.WriteNumber("findings", side.Findings);
                w.WriteEndObject();
            }
            w.WriteString("verdict", Verdict);
            foreach (var (name, changes) in new[] { ("new", New), ("persisting", Persisting), ("masked", Masked),
                ("unsearched", Unsearched), ("fixed", Fixed), ("unresolved", Unresolved) })
            {
                w.WriteStartArray(name);
                foreach (var c in changes)
                {
                    w.WriteStartObject();
                    w.WriteNumber("finding", c.Finding);
                    WriteFaults(w, c.Faults);
                    w.WriteStartArray("issues");
                    foreach (var issue in c.Issues) w.WriteStringValue(issue);
                    w.WriteEndArray();
                    w.WriteString("before", c.Before);
                    w.WriteString("after", c.After);
                    if (c.By is { } by)
                    {
                        w.WriteStartArray("by");
                        foreach (int number in by) w.WriteNumberValue(number);
                        w.WriteEndArray();
                    }
                    w.WriteEndObject();
                }
                w.WriteEndArray();
            }
            w.WriteStartArray("lost");
            foreach (var call in Lost)
            {
                w.WriteStartObject();
                WriteFaults(w, call.Faults);
                w.WriteString("operation", call.Operation);
                w.WriteString("agent", call.Agent);
                w.WriteNumber("invocation", call.Invocation);
                w.WriteNumber("trials", call.Trials);
                w.WriteEndObject();
            }
            w.WriteEndArray();
            w.WriteStartArray("reasons");
            foreach (var reason in Reasons) w.WriteStringValue(reason);
            w.WriteEndArray();
            Registered.Write(w);
            w.WriteStartArray("manifest");
            foreach (var m in Manifest)
            {
                w.WriteStartObject();
                w.WriteString("entry", m.Entry);
                w.WriteString("before", m.Before);
                w.WriteString("after", m.After);
                w.WriteEndObject();
            }
            w.WriteEndArray();
            w.WriteEndObject();
        }
        string json = Encoding.UTF8.GetString(buffer.ToArray());
        return Provenance.Canonical ? CanonicalJson.Write(json) : json;
    }

    private static void WriteFaults(Utf8JsonWriter w, IEnumerable<Fault> faults)
    {
        w.WriteStartArray("faults");
        foreach (var f in faults) Exploration.WriteFault(w, f);
        w.WriteEndArray();
    }

    /// <summary>The comparison in a few lines, as the command lines print it.</summary>
    public IReadOnlyList<string> Lines()
    {
        var lines = new List<string>
        {
            $"{Name} {Before.Variant} to {After.Variant}: {Verdict}; {New.Count} new, {Persisting.Count} persisting, " +
            $"{Masked.Count} masked, {Unsearched.Count} unsearched, {Fixed.Count} fixed, {Unresolved.Count} " +
            $"unresolved, {Lost.Count} lost"
        };
        lines.AddRange(Entries().Select(e => $"  {e.Text}"));
        lines.AddRange(Reasons.Select(reason => $"  {reason}"));
        lines.AddRange(Registered.Lines());
        lines.AddRange(Manifest.Select(m => $"  manifest {m.Entry}: {m.Before ?? "(none)"} to {m.After ?? "(none)"}"));
        return lines.AsReadOnly();
    }

    // Each finding and lost call: its class and the line the command lines print for it, in their order.
    private IEnumerable<(string Kind, string Text)> Entries() =>
        New.Select(c => ("new",
                $"new finding-{c.Finding}: {Trigger(c.Faults)} (before: {c.Before}): {string.Join(' ', c.Issues)}"))
            .Concat(Persisting.Select(c => ("persisting",
                $"persisting finding-{c.Finding}: {Trigger(c.Faults)}: {string.Join(' ', c.Issues)}")))
            .Concat(Masked.Select(c => ("masked",
                $"masked finding-{c.Finding}: {Trigger(c.Faults)} (by {By(c)} before): {string.Join(' ', c.Issues)}")))
            .Concat(Unsearched.Select(c => ("unsearched",
                $"unsearched finding-{c.Finding}: {Trigger(c.Faults)} (before: {c.Before}): {string.Join(' ', c.Issues)}")))
            .Concat(Fixed.Select(c => ("fixed", $"fixed: {Trigger(c.Faults)} (finding-{c.Finding} before)")))
            .Concat(Unresolved.Select(c => ("unresolved", $"unresolved: {Trigger(c.Faults)} (after: {c.After})")))
            .Concat(Lost.Select(call => ("lost",
                $"lost: {Place(call)} (made in only {Plural(call.Trials, "later trial", "later trials")})")));

    /// <summary>
    /// The comparison's SARIF results (ADR 0082): the later search as <see cref="JUnit"/> has it, then each finding
    /// and lost call but the fixed ones at its rule's level, with the line the command lines print for it.
    /// </summary>
    internal List<(string Rule, string Level, string Text)> SarifEntries()
    {
        string reasons = string.Join("; ", Reasons);
        var entries = new List<(string Rule, string Level, string Text)>();
        if (After.Control == "violation") entries.Add(("violation", "error", $"{Name}: {reasons}"));
        else if (reasons.Length > 0) entries.Add(("incomplete", "warning", $"{Name}: {reasons}"));
        entries.AddRange(Entries().Where(e => e.Kind != "fixed")
            .Select(e => (e.Kind, Sarif.Level(e.Kind), $"{Name}: {e.Text}")));
        return entries;
    }

    private static string By(SearchChange c) => string.Join(", ", (c.By ?? []).Select(n => $"finding-{n}"));

    // A lost call as the command lines name it.
    private static string Place(LostCall call) => $"{call.Operation} #{call.Invocation} by {call.Agent}" +
        (call.Faults.Count > 0 ? $" after {Trigger(call.Faults)}" : "");

    private static string Trigger(IEnumerable<Fault> faults) => string.Join(" then ", faults.Select(Exploration.Describe));

    /// <summary>
    /// The <c>changes.xml</c> JUnit report: one testcase for the later search, one per finding and one per lost call.
    /// A new finding fails, a persisting, masked or unresolved one is skipped, an unsearched finding and a lost call are
    /// errors, and a fixed finding passes.
    /// </summary>
    internal string JUnit()
    {
        var cases = new List<(string Name, (string Tag, string Message, string Text)? Outcome)>();
        string reasons = string.Join("; ", Reasons);
        cases.Add(("search", After.Control == "violation" ? ("failure", "violation", reasons)
            : reasons.Length > 0 ? ("error", "incomplete", reasons) : null));
        cases.AddRange(New.Select(c => (Trigger(c.Faults),
            ((string, string, string)?)("failure", "new", $"before: {c.Before}; {string.Join(' ', c.Issues)}"))));
        cases.AddRange(Persisting.Select(c => (Trigger(c.Faults),
            ((string, string, string)?)("skipped", "persisting", string.Join(' ', c.Issues)))));
        cases.AddRange(Masked.Select(c => (Trigger(c.Faults),
            ((string, string, string)?)("skipped", "masked", $"by {By(c)}; {string.Join(' ', c.Issues)}"))));
        cases.AddRange(Unsearched.Select(c => (Trigger(c.Faults),
            ((string, string, string)?)("error", "unsearched", $"before: {c.Before}; {string.Join(' ', c.Issues)}"))));
        cases.AddRange(Fixed.Select(c => (Trigger(c.Faults), ((string, string, string)?)null)));
        cases.AddRange(Unresolved.Select(c => (Trigger(c.Faults),
            ((string, string, string)?)("skipped", "unresolved", $"after: {c.After}"))));
        cases.AddRange(Lost.Select(call => (Place(call),
            ((string, string, string)?)("error", "lost",
                $"made in only {Plural(call.Trials, "later trial", "later trials")}"))));
        return Suite(Name, Target, cases);
    }

    /// <summary>
    /// Why one search cannot vouch for what it did not find: the reasons <see cref="Compute"/> states for a later
    /// search, and the size of explore.json where the command lines name it.
    /// </summary>
    internal static List<string> ExplorationReasons(Exploration e)
    {
        if (e.Control != "passed") return [$"the control is {e.Control}: the control must pass to explore"];
        var reasons = new List<string>();
        if (e.Candidates.Count == 0) reasons.Add("the search ran no candidate");
        else if (e.Candidates.All(c => c.Verdict == "ineffective")) reasons.Add("every candidate changed nothing");
        if (!e.Complete)
            reasons.Add(e.Boundary is { Size: > 0 } ? "the size of explore.json ended the search"
                : "the budget or a stop ended the search");
        int stalled = e.Candidates.Count(c => c.Verdict == "incomplete");
        if (stalled > 0) reasons.Add($"{stalled} candidate{(stalled != 1 ? "s" : "")} did not finish with evidence");
        return reasons;
    }

    /// <summary>
    /// An exploration's <c>junit.xml</c> (#72): one testcase for the search and one failing testcase per finding. The
    /// search fails when the control violated a check and is an error when it cannot vouch for what it did not find, so
    /// the report fails exactly when the command lines exit 1 and holds an error whenever they exit 3.
    /// </summary>
    internal static string ExplorationJUnit(Exploration e)
    {
        var reasons = ExplorationReasons(e);
        string text = string.Join("; ", reasons);
        var cases = new List<(string Name, (string Tag, string Message, string Text)? Outcome)>
        {
            ("search", e.Control == "violation" ? ("failure", "violation", text)
                : reasons.Count > 0 ? ("error", "incomplete", text) : null)
        };
        cases.AddRange(e.Candidates.Where(c => c.Verdict == "violation").Select((c, i) => (Trigger(c.Faults),
            ((string, string, string)?)("failure", $"finding-{i + 1}.json", string.Join(' ', c.Issues)))));
        return Suite(e.Design.Name, e.Design.Target, cases);
    }

    /// <summary>
    /// An exploration's SARIF results (ADR 0082): the search as an error when its control violated a check and as a
    /// warning when it cannot vouch for what it did not find, and an error for each finding, as its junit.xml has them.
    /// </summary>
    internal static List<(string Rule, string Level, string Text)> ExplorationSarif(Exploration e)
    {
        string name = e.Design.Name, reasons = string.Join("; ", ExplorationReasons(e));
        var entries = new List<(string Rule, string Level, string Text)>();
        if (e.Control == "violation") entries.Add(("violation", "error", $"{name}: {reasons}"));
        else if (reasons.Length > 0) entries.Add(("incomplete", "warning", $"{name}: {reasons}"));
        entries.AddRange(e.Candidates.Where(c => c.Verdict == "violation").Select((c, i) => ("finding", "error",
            $"{name}: finding-{i + 1}.json: {Trigger(c.Faults)}: {string.Join(' ', c.Issues)}")));
        return entries;
    }

    // A JUnit suite of named testcases, each passed or with its tag, message and text.
    private static string Suite(string name, string target,
        List<(string Name, (string Tag, string Message, string Text)? Outcome)> cases)
    {
        int Count(string tag) => cases.Count(c => c.Outcome?.Tag == tag);
        var xml = new StringBuilder("<?xml version='1.0' encoding='utf-8'?>").Append(Environment.NewLine)
            .Append($"<testsuite name=\"{Attribute(name)}\" tests=\"{cases.Count}\" failures=\"{Count("failure")}\" ")
            .Append($"errors=\"{Count("error")}\" skipped=\"{Count("skipped")}\">");
        foreach (var (caseName, outcome) in cases)
        {
            xml.Append($"<testcase classname=\"{Attribute(target)}\" name=\"{Attribute(caseName)}\"");
            if (outcome is not { } o)
            {
                xml.Append(" />");
                continue;
            }
            xml.Append($"><{o.Tag} message=\"{Attribute(o.Message)}\"");
            xml.Append(o.Text.Length == 0 ? " />" : $">{Text(o.Text)}</{o.Tag}>");
            xml.Append("</testcase>");
        }
        return xml.Append("</testsuite>").ToString();
    }

    // As Python's ElementTree escapes text and attribute values.
    private static string Text(string value) =>
        value.Replace("&", "&amp;", StringComparison.Ordinal).Replace("<", "&lt;", StringComparison.Ordinal)
            .Replace(">", "&gt;", StringComparison.Ordinal);

    private static string Attribute(string value) => Text(value).Replace("\"", "&quot;", StringComparison.Ordinal)
        .Replace("\r", "&#13;", StringComparison.Ordinal).Replace("\n", "&#10;", StringComparison.Ordinal)
        .Replace("\t", "&#09;", StringComparison.Ordinal);
}

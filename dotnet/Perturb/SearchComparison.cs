using System.Text;
using System.Text.Json;

namespace Perturb;

/// <summary>One exploration of a <see cref="SearchComparison"/>, in brief.</summary>
public sealed record SearchSide(string Variant, string Control, bool Complete, string Verdict, int Candidates,
    int Findings);

/// <summary>
/// A fault set that violated a check in one exploration, and how the other one judged it: <c>violation</c>,
/// <c>passed</c>, <c>incomplete</c>, <c>ineffective</c> or <c>not run</c>. <c>Finding</c> numbers it among the findings
/// (<c>finding-N.json</c>) of the later exploration for a new or persisting finding, else of the earlier one;
/// <c>Issues</c> are that candidate's.
/// </summary>
public sealed record SearchChange(int Finding, IReadOnlyList<Fault> Faults, IReadOnlyList<string> Issues, string Before,
    string After);

/// <summary>
/// The findings of a later exploration against those of an earlier one of the same executable definition, matched by
/// their exact fault sets (ADR 0039). A later finding is <c>New</c> unless the same fault set violated a check before,
/// whether the earlier search passed it, left it incomplete or ineffective or never ran it; then it is
/// <c>Persisting</c>. An earlier finding is <c>Fixed</c> when the later search ran its fault set and passed, and
/// <c>Unresolved</c> when it left it incomplete or ineffective or did not run it: a call the agent no longer makes, a
/// placement that no longer changes anything, or a superset of a later finding. <c>Verdict</c> is <c>violation</c> for
/// a new finding or a later control that failed, <c>incomplete</c> when the later search cannot vouch for what it did
/// not find (<c>Reasons</c> say why: every candidate changed nothing among them, while one placement that changed
/// nothing is no reason by itself), and <c>passed</c> otherwise: a persisting finding is known, so it does not fail
/// the comparison.
/// </summary>
public sealed record SearchComparison(string Name, string Target, SearchSide Before, SearchSide After, string Verdict,
    IReadOnlyList<SearchChange> New, IReadOnlyList<SearchChange> Persisting, IReadOnlyList<SearchChange> Fixed,
    IReadOnlyList<SearchChange> Unresolved, IReadOnlyList<string> Reasons)
{
    /// <summary>0 passed, 1 violation, 3 incomplete, as the command lines exit.</summary>
    public int ExitCode => Verdict switch { "passed" => 0, "violation" => 1, _ => 3 };

    /// <exception cref="ArgumentException">The explorations come from different executable definitions.</exception>
    public static SearchComparison Compute(Exploration before, Exploration after)
    {
        ArgumentNullException.ThrowIfNull(before);
        ArgumentNullException.ThrowIfNull(after);
        if (!JsonElement.DeepEquals(before.Design.Definition(redact: true), after.Design.Definition(redact: true)))
            throw new ArgumentException("Compare searches of the same executable experiment definition.", nameof(after));
        var known = Verdicts(before);
        var now = Verdicts(after);
        List<SearchChange> fresh = [], persisting = [], repaired = [], unresolved = [];
        int n = 0;
        foreach (var c in after.Candidates.Where(c => c.Verdict == "violation"))
        {
            string status = known.GetValueOrDefault(Key(c.Faults), "not run");
            (status == "violation" ? persisting : fresh).Add(new(++n, c.Faults, c.Issues, status, "violation"));
        }
        n = 0;
        foreach (var c in before.Candidates.Where(c => c.Verdict == "violation"))
        {
            string status = now.GetValueOrDefault(Key(c.Faults), "not run");
            ++n;
            if (status == "passed") repaired.Add(new(n, c.Faults, c.Issues, "violation", status));
            else if (status != "violation") unresolved.Add(new(n, c.Faults, c.Issues, "violation", status));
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
        string verdict = fresh.Count > 0 || after.Control == "violation" ? "violation"
            : reasons.Count > 0 ? "incomplete" : "passed";
        return new(after.Design.Name, after.Design.Target, Side(before), Side(after), verdict, fresh.AsReadOnly(),
            persisting.AsReadOnly(), repaired.AsReadOnly(), unresolved.AsReadOnly(), reasons.AsReadOnly());
    }

    private static SearchSide Side(Exploration e) => new(e.Variant, e.Control, e.Complete, e.Verdict,
        e.Candidates.Count, e.Candidates.Count(c => c.Verdict == "violation"));

    private static string Key(IEnumerable<Fault> faults) => string.Join('\u0001', faults
        .Select(f => $"{f.Operation}\u0000{f.Kind}\u0000{f.Agent}\u0000{f.Invocation}\u0000{f.Ms}\u0000{f.Value}")
        .Distinct().Order(StringComparer.Ordinal));

    private static Dictionary<string, string> Verdicts(Exploration e)
    {
        var seen = new Dictionary<string, string>(StringComparer.Ordinal);
        foreach (var c in e.Candidates) seen.TryAdd(Key(c.Faults), c.Verdict);
        return seen;
    }

    /// <summary>The <c>changes.json</c> document.</summary>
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
                w.WriteString("control", side.Control);
                w.WriteBoolean("complete", side.Complete);
                w.WriteString("verdict", side.Verdict);
                w.WriteNumber("candidates", side.Candidates);
                w.WriteNumber("findings", side.Findings);
                w.WriteEndObject();
            }
            w.WriteString("verdict", Verdict);
            foreach (var (name, changes) in new[] { ("new", New), ("persisting", Persisting), ("fixed", Fixed),
                ("unresolved", Unresolved) })
            {
                w.WriteStartArray(name);
                foreach (var c in changes)
                {
                    w.WriteStartObject();
                    w.WriteNumber("finding", c.Finding);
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
                    w.WriteStartArray("issues");
                    foreach (var issue in c.Issues) w.WriteStringValue(issue);
                    w.WriteEndArray();
                    w.WriteString("before", c.Before);
                    w.WriteString("after", c.After);
                    w.WriteEndObject();
                }
                w.WriteEndArray();
            }
            w.WriteStartArray("reasons");
            foreach (var reason in Reasons) w.WriteStringValue(reason);
            w.WriteEndArray();
            w.WriteEndObject();
        }
        return Encoding.UTF8.GetString(buffer.ToArray());
    }

    /// <summary>The comparison in a few lines, as the command lines print it.</summary>
    public IReadOnlyList<string> Lines()
    {
        var lines = new List<string>
        {
            $"{Name} {Before.Variant} to {After.Variant}: {Verdict}; {New.Count} new, {Persisting.Count} persisting, " +
            $"{Fixed.Count} fixed, {Unresolved.Count} unresolved"
        };
        lines.AddRange(New.Select(c =>
            $"  new finding-{c.Finding}: {Trigger(c.Faults)} (before: {c.Before}): {string.Join(' ', c.Issues)}"));
        lines.AddRange(Persisting.Select(c =>
            $"  persisting finding-{c.Finding}: {Trigger(c.Faults)}: {string.Join(' ', c.Issues)}"));
        lines.AddRange(Fixed.Select(c => $"  fixed: {Trigger(c.Faults)} (finding-{c.Finding} before)"));
        lines.AddRange(Unresolved.Select(c => $"  unresolved: {Trigger(c.Faults)} (after: {c.After})"));
        lines.AddRange(Reasons.Select(reason => $"  {reason}"));
        return lines.AsReadOnly();
    }

    private static string Trigger(IEnumerable<Fault> faults) => string.Join(" then ", faults.Select(f =>
        $"{f.Kind}{(f.Ms is { } ms ? $" {ms} ms" : f.Value is { } value ? $" {value}" : "")} " +
        $"on {f.Operation} #{f.Invocation ?? 0} by {f.Agent}"));

    /// <summary>
    /// The <c>changes.xml</c> JUnit report: one testcase for the later search and one per finding. A new finding
    /// fails, a persisting or unresolved one is skipped, a fixed one passes.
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
        cases.AddRange(Fixed.Select(c => (Trigger(c.Faults), ((string, string, string)?)null)));
        cases.AddRange(Unresolved.Select(c => (Trigger(c.Faults),
            ((string, string, string)?)("skipped", "unresolved", $"after: {c.After}"))));
        int Count(string tag) => cases.Count(c => c.Outcome?.Tag == tag);
        var xml = new StringBuilder("<?xml version='1.0' encoding='utf-8'?>").Append(Environment.NewLine)
            .Append($"<testsuite name=\"{Attribute(Name)}\" tests=\"{cases.Count}\" failures=\"{Count("failure")}\" ")
            .Append($"errors=\"{Count("error")}\" skipped=\"{Count("skipped")}\">");
        foreach (var (name, outcome) in cases)
        {
            xml.Append($"<testcase classname=\"{Attribute(Target)}\" name=\"{Attribute(name)}\"");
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

using System.Globalization;
using System.Text;
using System.Text.Json;

namespace Perturb;

/// <summary>
/// SARIF 2.1.0 logs beside junit.xml and changes.xml (ADR 0082): every log holds the same rules in the same order and
/// one result per testcase that did not pass, located at the first line of the file the command read. The bytes are
/// the ones the Python SDK writes.
/// </summary>
internal static class Sarif
{
    internal const string Schema = "https://json.schemastore.org/sarif-2.1.0.json";

    private const string Help = "https://github.com/yoichiozaki/perturb/blob/main/docs/guide/ci.md#sarif";

    /// <summary>The rules as id, default level, short and full description, in their order.</summary>
    internal static readonly (string Id, string Level, string Short, string Full)[] Rules =
    [
        ("violation", "error", "A check was violated",
            "An arm of the run, or the control of the search, violated a check of the definition: the agent broke an "
            + "obligation under the faults the definition injects."),
        ("finding", "error", "A set of faults makes the agent violate a check",
            "The search found a set of faults under which the agent violates a check while the control passes. "
            + "finding-N.json beside this file is a definition that reproduces it with perturb run."),
        ("new", "error", "A finding the earlier search did not have",
            "compare-search found a finding whose fault set the earlier search ran without breaking the same checks: "
            + "the change introduced it."),
        ("incomplete", "warning", "The evidence cannot decide",
            "An arm or a search ended without the evidence to pass or fail: a check left open, a fault that never "
            + "fired or never applied, a stop, a deadline, an error in the host, or a search that cannot vouch for what "
            + "it did not find."),
        ("unsearched", "warning", "A finding the earlier search could not cover",
            "compare-search found a finding whose fault set the earlier search could not cover: it has more faults "
            + "than its depth or a kind it did not register, or the budget, a stop or an incomplete candidate ended it "
            + "there."),
        ("lost", "warning", "A call the later search explored no more",
            "compare-search found a call the earlier search placed faults on that the later search made in only some "
            + "of its arms after the same faults, so it explored it no more."),
        ("unresolved", "warning", "An earlier finding the later search did not confirm fixed",
            "compare-search found an earlier finding whose fault set the later search left incomplete, changed "
            + "nothing with or did not run: the fix is not confirmed."),
        ("persisting", "note", "A finding the earlier search had too",
            "compare-search found a finding whose fault set broke the same checks in the earlier search: it is known "
            + "and does not fail the comparison."),
        ("masked", "note", "A finding the earlier search skipped as a superset of its findings",
            "compare-search found a finding whose fault set the earlier search skipped because it contains earlier "
            + "findings: it is known and does not fail the comparison."),
        ("assurance", "warning", "The treatments cannot bound the failure rate",
            "A run that declares independent sampling states whether its treatments rule out the failure rate the "
            + "definition tolerates. A warning means too few treatments or no tolerance; a note means the arms already "
            + "show the failure or the missing treatments."),
        ("moved", "note", "A finding shifted from an earlier invocation",
            "compare-search matched a finding to an earlier finding at shifted invocations: it is known and does not "
            + "fail the comparison."),
    ];

    /// <summary>The default level of a rule.</summary>
    internal static string Level(string rule) => Rules.First(r => r.Id == rule).Level;

    /// <summary>
    /// The artifact URI of a path as a command line was given it: its segments split at <c>/</c> and <c>\</c>, without
    /// empty and <c>.</c> segments, joined by <c>/</c> after a <c>/</c> when the path began with a separator, with
    /// every UTF-8 byte outside <c>A-Z a-z 0-9 - . _ ~ /</c> percent-encoded.
    /// </summary>
    internal static string ArtifactUri(string path)
    {
        var segments = path.Split('/', '\\').Where(s => s is not ("" or "."));
        string joined = (path.Length > 0 && path[0] is '/' or '\\' ? "/" : "") + string.Join('/', segments);
        var uri = new StringBuilder();
        foreach (byte b in Encoding.UTF8.GetBytes(joined))
        {
            if (b is >= (byte)'A' and <= (byte)'Z' or >= (byte)'a' and <= (byte)'z' or >= (byte)'0' and <= (byte)'9'
                or (byte)'-' or (byte)'.' or (byte)'_' or (byte)'~' or (byte)'/')
                uri.Append((char)b);
            else uri.Append('%').Append(b.ToString("X2", CultureInfo.InvariantCulture));
        }
        return uri.ToString();
    }

    /// <summary>A log with one result per entry, as rule, level and message, each located at the first line of
    /// <paramref name="path"/>, with <c>"\n"</c> line ends that a writer turns into the platform's.</summary>
    internal static string Write(IEnumerable<(string Rule, string Level, string Text)> entries, string path)
    {
        string uri = ArtifactUri(path);
        using var buffer = new MemoryStream();
        using (var w = new Utf8JsonWriter(buffer))
        {
            w.WriteStartObject();
            w.WriteString("$schema", Schema);
            w.WriteString("version", "2.1.0");
            w.WriteStartArray("runs");
            w.WriteStartObject();
            w.WriteStartObject("tool");
            w.WriteStartObject("driver");
            w.WriteString("name", "Perturb");
            w.WriteString("informationUri", "https://github.com/yoichiozaki/perturb");
            w.WriteStartArray("rules");
            foreach (var (id, level, brief, full) in Rules)
            {
                w.WriteStartObject();
                w.WriteString("id", id);
                Message(w, "shortDescription", brief);
                Message(w, "fullDescription", full);
                Message(w, "help", $"{full} See {Help}.");
                w.WriteStartObject("defaultConfiguration");
                w.WriteString("level", level);
                w.WriteEndObject();
                w.WriteEndObject();
            }
            w.WriteEndArray();
            w.WriteEndObject();
            w.WriteEndObject();
            w.WriteStartArray("results");
            foreach (var (rule, level, text) in entries)
            {
                w.WriteStartObject();
                w.WriteString("ruleId", rule);
                w.WriteNumber("ruleIndex", Array.FindIndex(Rules, r => r.Id == rule));
                w.WriteString("level", level);
                Message(w, "message", text);
                w.WriteStartArray("locations");
                w.WriteStartObject();
                w.WriteStartObject("physicalLocation");
                w.WriteStartObject("artifactLocation");
                w.WriteString("uri", uri);
                w.WriteEndObject();
                w.WriteStartObject("region");
                w.WriteNumber("startLine", 1);
                w.WriteEndObject();
                w.WriteEndObject();
                w.WriteEndObject();
                w.WriteEndArray();
                w.WriteEndObject();
            }
            w.WriteEndArray();
            w.WriteEndObject();
            w.WriteEndArray();
            w.WriteEndObject();
        }
        return PythonJson.Write(Encoding.UTF8.GetString(buffer.ToArray()), PythonJson.Layout.Indented);
    }

    private static void Message(Utf8JsonWriter w, string name, string text)
    {
        w.WriteStartObject(name);
        w.WriteString("text", text);
        w.WriteEndObject();
    }
}

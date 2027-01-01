using System.Text.Json;

namespace Perturb;

/// <summary>Writes the evidence a CI job publishes and explains arms that did not pass.</summary>
public static class Reports
{
    private const string Placeholder = "__PERTURB_DATA__";

    /// <summary>
    /// Writes report.html, junit.xml, stats.json, run.json and, with <paramref name="before"/>, comparison.json.
    /// Each file is replaced whole and run.json is replaced last; a comparison.json or pool.json left by an earlier
    /// invocation is removed, so a reused directory never mixes evidence from two invocations.
    /// </summary>
    /// <exception cref="ArgumentException">The records come from different executable definitions.</exception>
    public static void Write(Run after, string directory, Run? before = null) => Write(after, directory, before, null);

    /// <summary>
    /// As <see cref="Write(Run, string, Run?)"/>; with <paramref name="sarif"/>, the path of the definition or record
    /// the run came from, report.sarif also holds the junit.xml testcases that did not pass as SARIF 2.1.0 results
    /// located there (ADR 0082).
    /// </summary>
    /// <exception cref="ArgumentException">The records come from different executable definitions.</exception>
    public static void Write(Run after, string directory, Run? before, string? sarif)
    {
        ArgumentNullException.ThrowIfNull(after);
        ArgumentException.ThrowIfNullOrEmpty(directory);
        var comparison = before is null ? null : Comparison.Compute(before, after);
        Claim(directory, "report");
        string template = Template("report.html");
        string record = after.ToJson();
        bool v3 = after.ApiVersion == Experiment.V3;
        // The files are the bytes the Python SDK writes (ADR 0046), so the embedded data is its compact document.
        string data = $"{{\"before\":{before?.ToJson() ?? "null"},\"after\":{record},\"comparison\":"
            + $"{(comparison is null ? "null" : v3 ? comparison.ToJson() : PythonJson.Write(comparison.ToJson(), PythonJson.Layout.Compact))}}}";
        var outputs = new List<(string Name, string Content)>
        {
            ("report.html", Lines(template.Replace(Placeholder, data.Replace("<", "\\u003c")))),
            ("junit.xml", Lines(JUnit(after))),
            ("stats.json", Summary(Statistics.Compute(after).ToJson(), v3))
        };
        if (comparison is not null)
            outputs.Add(("comparison.json", Summary(comparison.ToJson(), v3)));
        if (sarif is not null) outputs.Add(("report.sarif", Lines(Sarif.Write(RunEntries(after), sarif))));
        // The record goes last: it is the evidence the other files are derived from.
        outputs.Add(("run.json", record));
        Publish(directory, outputs);
    }

    // A run's SARIF results: an error for each Failed arm, a warning for each other arm that did not pass, and the
    // assurance as a warning where it is a gate the arms cannot show and as a note where they already show it.
    private static List<(string Rule, string Level, string Text)> RunEntries(Run after)
    {
        var entries = after.Results.Where(r => r.Outcome != "Passed")
            .Select(row => row.Outcome == "Failed"
                ? ("violation", "error", $"{after.Name}: {Explain(row, after)}")
                : ("incomplete", "warning", $"{after.Name}: {Explain(row, after)}"))
            .ToList();
        if (after.Assurance is { Verdict: not "passed" } assurance)
            entries.Add(("assurance", assurance.Reason is "no_tolerance" or "too_few" ? "warning" : "note",
                $"{after.Name}: {assurance.Text()}"));
        return entries;
    }

    /// <summary>
    /// Writes pool.json for <paramref name="after"/> and, with <paramref name="before"/>, comparison.json for the two
    /// pools. Each file is replaced whole and a stale comparison.json is removed. A directory that holds run.json is
    /// refused rather than mixed with the pool.
    /// </summary>
    /// <exception cref="ArgumentException">
    /// A side is not a valid <see cref="Pool"/>, the pools come from different definitions, or the directory holds a
    /// run record.
    /// </exception>
    public static Pool WritePool(IReadOnlyList<Run> after, string directory, IReadOnlyList<Run>? before = null) =>
        WritePool(() => Pool.Compute(after), after, directory, before);

    /// <summary>
    /// As <see cref="WritePool(IReadOnlyList{Run}, string, IReadOnlyList{Run}?)"/>, with the pool's
    /// <see cref="Pool.Assurance"/> for <paramref name="bound"/> and <paramref name="confidence"/> in basis points.
    /// </summary>
    /// <exception cref="ArgumentException">As the overload without a bound, or the bound or confidence is out of range.</exception>
    public static Pool WritePool(IReadOnlyList<Run> after, string directory, IReadOnlyList<Run>? before, int bound,
        int confidence = 9500) => WritePool(() => Pool.Compute(after, bound, confidence), after, directory, before);

    private static Pool WritePool(Func<Pool> compute, IReadOnlyList<Run> after, string directory, IReadOnlyList<Run>? before)
    {
        ArgumentException.ThrowIfNullOrEmpty(directory);
        var pool = compute();
        var comparison = before is null ? null : Comparison.Compute(before, after);
        Claim(directory, "pool");
        bool v3 = after[0].ApiVersion == Experiment.V3;
        var outputs = new List<(string Name, string Content)>
        {
            ("pool.json", Summary(pool.ToJson(), v3))
        };
        if (comparison is not null)
            outputs.Add(("comparison.json", Summary(comparison.ToJson(), v3)));
        Publish(directory, outputs);
        return pool;
    }

    /// <summary>
    /// Writes explore.json, a standalone explore.html, junit.xml, a JUnit report in which each finding fails, and
    /// finding-N.json, one minimal definition that reproduces each finding. Each file is replaced whole and finding files
    /// of an earlier exploration are removed. A directory that holds a run record, a pool or a semantic search is refused
    /// rather than mixed, and a finding that <c>run</c> could not read is refused before anything is written. An
    /// <see cref="Experiment.V3"/> explore.json is compact (#62).
    /// </summary>
    /// <exception cref="ArgumentException">The directory holds run.json, pool.json or a semantic explore.json, or a
    /// finding takes more than 65,536 bytes even compact.</exception>
    public static void WriteExploration(Exploration exploration, string directory) =>
        WriteExploration(exploration, directory, null);

    /// <summary>
    /// As <see cref="WriteExploration(Exploration, string)"/>; with <paramref name="sarif"/>, the path of the
    /// definition, explore.sarif also holds the junit.xml testcases that did not pass as SARIF 2.1.0 results located
    /// there (ADR 0082).
    /// </summary>
    /// <exception cref="ArgumentException">The directory holds run.json, pool.json or a semantic explore.json, or a
    /// finding takes more than 65,536 bytes even compact.</exception>
    public static void WriteExploration(Exploration exploration, string directory, string? sarif)
    {
        ArgumentNullException.ThrowIfNull(exploration);
        ArgumentException.ThrowIfNullOrEmpty(directory);
        Claim(directory, "exploration");
        var outputs = exploration.Findings.Select((finding, i) => ($"finding-{i + 1}.json", Finding(finding, i + 1)))
            .ToList();
        bool v3 = exploration.Design.ApiVersion == Experiment.V3;
        string compact = v3 ? exploration.ToJson() : exploration.ToJson(indented: false);
        // Python writes text with the platform's line endings, so the page has them too and the files are identical.
        string page = Template("explore.html").ReplaceLineEndings()
            .Replace(Placeholder, compact.Replace("<", "\\u003c", StringComparison.Ordinal), StringComparison.Ordinal);
        outputs.Add(("explore.html", page));
        outputs.Add(("junit.xml", SearchComparison.ExplorationJUnit(exploration)));
        if (sarif is not null)
            outputs.Add(("explore.sarif", Lines(Sarif.Write(SearchComparison.ExplorationSarif(exploration), sarif))));
        outputs.Add(("explore.json", v3 ? compact : exploration.ToJson()));
        var staleFindings = new List<string>();
        if (Directory.Exists(directory))
            foreach (var stale in Directory.GetFiles(directory, "finding-*.json"))
            {
                string name = Path.GetFileName(stale);
                if (name.Length > 13 && name[8..^5].All(char.IsAsciiDigit) && !outputs.Any(o => o.Item1 == name))
                    staleFindings.Add(stale);
            }
        Publish(directory, outputs, staleFindings);
    }

    /// <summary>
    /// Writes changes.json, the <see cref="SearchComparison"/> of <paramref name="after"/> against
    /// <paramref name="before"/>, changes.xml, a JUnit report in which a new finding fails, and changes.html, a
    /// standalone page that states what the command lines print. A directory that holds a run record, a pool or an
    /// exploration is refused rather than mixed.
    /// </summary>
    /// <exception cref="ArgumentException">
    /// The explorations come from different executable definitions, or the directory holds run.json, pool.json or
    /// explore.json.
    /// </exception>
    public static SearchComparison WriteSearchComparison(Exploration before, Exploration after, string directory) =>
        WriteSearchComparison(before, after, directory, null);

    /// <summary>
    /// As <see cref="WriteSearchComparison(Exploration, Exploration, string)"/>; with <paramref name="sarif"/>, the
    /// path of the later exploration, changes.sarif also holds the comparison as SARIF 2.1.0 results located there
    /// (ADR 0082).
    /// </summary>
    /// <exception cref="ArgumentException">
    /// The explorations come from different executable definitions, or the directory holds run.json, pool.json or
    /// explore.json.
    /// </exception>
    public static SearchComparison WriteSearchComparison(Exploration before, Exploration after, string directory,
        string? sarif)
    {
        ArgumentException.ThrowIfNullOrEmpty(directory);
        var comparison = SearchComparison.Compute(before, after);
        Claim(directory, "comparison");
        string json = comparison.ToJson();
        string compact = comparison.Provenance.Canonical ? json : PythonJson.Write(json, PythonJson.Layout.Compact);
        // Python writes text with the platform's line endings, so the page has them too and the files are identical.
        string page = Template("changes.html").ReplaceLineEndings()
            .Replace(Placeholder, compact.Replace("<", "\\u003c", StringComparison.Ordinal), StringComparison.Ordinal);
        List<(string Name, string Content)> outputs =
            [("changes.json", json), ("changes.xml", comparison.JUnit()), ("changes.html", page)];
        if (sarif is not null) outputs.Add(("changes.sarif", Lines(Sarif.Write(comparison.SarifEntries(), sarif))));
        Publish(directory, outputs);
        return comparison;
    }

    /// <summary>
    /// Refuses <paramref name="directory"/> when it holds another command's evidence that writing
    /// <paramref name="output"/> there would mix with or remove. Each writer calls this first, and each command line
    /// calls it before it runs or reads anything, so a refused folder costs no work. <paramref name="output"/> is
    /// <c>report</c>, <c>exploration</c>, <c>pool</c>, <c>comparison</c>, <c>campaign</c> or <c>semantic</c>, a perturb.dev/v2 run or
    /// search, which refuses the other outputs and is refused by them in turn.
    /// </summary>
    /// <exception cref="ArgumentException">The directory holds such evidence, or the output is unknown.</exception>
    public static void Claim(string directory, string output)
    {
        ArgumentException.ThrowIfNullOrEmpty(directory);
        if (output is null || !Claims.TryGetValue(output, out var rules))
            throw new ArgumentException($"Unknown output {output}.", nameof(output));
        if (output != "campaign" && Path.Exists(Path.Combine(directory, "campaign.json")))
            throw new ArgumentException($"{directory} holds campaign.json; write the {output} to another folder.", nameof(directory));
        foreach (var (what, name, kind) in rules)
        {
            string path = Path.Combine(directory, name);
            if (Path.Exists(path) && (kind == "any" || (kind == "v2") == IsSemantic(path, name)))
                throw new ArgumentException(
                    $"{directory} holds {what}; write the {(output == "semantic" ? "semantic result" : output)} to another folder.",
                    nameof(directory));
        }
    }

    // What each output refuses: a file of any kind, only a perturb.dev/v2 one, or only one of another command.
    private static readonly Dictionary<string, (string What, string Name, string Kind)[]> Claims =
        new(StringComparer.Ordinal)
        {
            ["campaign"] =
            [
                ("run.json", "run.json", "any"), ("explore.json", "explore.json", "any"),
                ("pool.json", "pool.json", "any"), ("comparison.json", "comparison.json", "any"),
                ("changes.json", "changes.json", "any"), ("changes.xml", "changes.xml", "any"),
                ("changes.html", "changes.html", "any")
            ],
            ["report"] = [("explore.json", "explore.json", "any"), ("a semantic run.json", "run.json", "v2")],
            ["exploration"] =
            [
                ("run.json", "run.json", "any"), ("pool.json", "pool.json", "any"),
                ("a semantic explore.json", "explore.json", "v2")
            ],
            ["pool"] = [("a run record", "run.json", "any"), ("an exploration", "explore.json", "any")],
            ["comparison"] =
            [
                ("run.json", "run.json", "any"), ("pool.json", "pool.json", "any"),
                ("explore.json", "explore.json", "any")
            ],
            ["semantic"] =
            [
                ("run.json of another command", "run.json", "other"),
                ("explore.json of another command", "explore.json", "other"),
                ("pool.json", "pool.json", "any"), ("changes.json", "changes.json", "any")
            ],
        };

    // Whether the file is a perturb.dev/v2 document within the size limit of name, run.json or explore.json; a file that
    // cannot be read or parsed as a JSON object is not.
    internal static bool IsSemantic(string path, string name)
    {
        long limit = name == "run.json" ? SemanticRun.ByteLimit : SemanticSearch.ByteLimit;
        try
        {
            using var file = File.OpenRead(path);
            var buffer = new byte[Math.Min(file.Length, limit) + 1];
            int read = file.ReadAtLeast(buffer, buffer.Length, throwOnEndOfStream: false);
            if (read > limit) return false;
            var data = buffer.AsMemory(0, read);
            if (data.Span.StartsWith("\uFEFF"u8)) data = data[3..];
            // The reader checks the encoding only of the strings it decodes.
            if (!System.Text.Unicode.Utf8.IsValid(data.Span)) return false;
            using var document = JsonDocument.Parse(data, new JsonDocumentOptions { MaxDepth = 1000 });
            var root = document.RootElement;
            return root.ValueKind == JsonValueKind.Object && root.TryGetProperty("apiVersion", out var version)
                && version.ValueKind == JsonValueKind.String && version.ValueEquals("perturb.dev/v2");
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or JsonException)
        {
            return false;
        }
    }

    // Files a writer removes when its own set lacks them, so a folder reused for another kind of output keeps no stale
    // comparison.
    private static readonly string[] Derived =
        ["comparison.json", "pool.json", "changes.json", "changes.xml", "changes.html"];

    // The SARIF logs, which a writer writes only with --sarif and removes otherwise (ADR 0082).
    private static readonly string[] SarifLogs = ["report.sarif", "explore.sarif", "changes.sarif"];

    private static string Template(string name)
    {
        using var stream = typeof(Reports).Assembly.GetManifestResourceStream(name)
            ?? throw new InvalidOperationException("The report template is missing; reinstall Perturb.");
        using var reader = new StreamReader(stream);
        // Read as Python reads text, with `\n` line ends whatever the checkout wrote.
        string template = reader.ReadToEnd().Replace("\r\n", "\n").Replace('\r', '\n');
        int marker = template.IndexOf(Placeholder, StringComparison.Ordinal);
        if (marker < 0 || marker != template.LastIndexOf(Placeholder, StringComparison.Ordinal))
            throw new InvalidOperationException("The report template is incomplete; reinstall Perturb.");
        return template;
    }

    // stats.json, pool.json or comparison.json: canonical for v3 records (ADR 0080), else as Python indents it.
    private static string Summary(string json, bool v3) =>
        v3 ? json : Lines(PythonJson.Write(json, PythonJson.Layout.Indented));

    internal static string Indented(JsonElement element)
    {
        using var buffer = new MemoryStream();
        using (var writer = new Utf8JsonWriter(buffer, Exploration.FileOptions)) element.WriteTo(writer);
        return System.Text.Encoding.UTF8.GetString(buffer.ToArray());
    }

    /// <summary>
    /// finding-N.json as <c>run</c> reads it: indented when the file, with the platform's line ends, holds at most the
    /// 64 KiB a definition may take, else compact (#62). A <see cref="Experiment.V3"/> finding is canonical (ADR 0080).
    /// </summary>
    /// <exception cref="ArgumentException">The finding takes more than 65,536 bytes even compact.</exception>
    internal static string Finding(Experiment plan, int number)
    {
        var definition = plan.Definition();
        string compact;
        if (plan.ApiVersion == Experiment.V3) compact = CanonicalJson.Write(definition.GetRawText());
        else
        {
            string indented = Indented(definition);
            if (System.Text.Encoding.UTF8.GetByteCount(indented) <= Experiment.ByteLimit) return indented;
            using var buffer = new MemoryStream();
            using (var writer = new Utf8JsonWriter(buffer, Exploration.FileOptions with { Indented = false }))
                definition.WriteTo(writer);
            compact = System.Text.Encoding.UTF8.GetString(buffer.ToArray());
        }
        int bytes = System.Text.Encoding.UTF8.GetByteCount(compact);
        if (bytes > Experiment.ByteLimit)
            throw new ArgumentException($"Finding {number} takes {bytes} bytes even compact, and run reads a definition "
                + "of at most 65,536; nothing was written", nameof(plan));
        return compact;
    }

    // Stage every file with a unique suffix, replace each file whole, then remove stale derived files.
    internal static void Publish(string directory, List<(string Name, string Content)> outputs,
        IReadOnlyList<string>? remove = null)
    {
        Directory.CreateDirectory(directory);
        string token = $"{Environment.ProcessId}.{Guid.NewGuid():N}"[..Math.Min(24, $"{Environment.ProcessId}.".Length + 8)];
        var staged = new List<(string Temporary, string Final)>();
        try
        {
            foreach (var (name, content) in outputs)
            {
                string temporary = Path.Combine(directory, $".{name}.{token}.tmp");
                File.WriteAllText(temporary, content);
                staged.Add((temporary, Path.Combine(directory, name)));
            }
            foreach (var derived in Derived.Concat(SarifLogs))
                if (!outputs.Any(o => o.Name == derived)) File.Delete(Path.Combine(directory, derived));
            foreach (var (temporary, final) in staged) Replace(temporary, final);
            if (remove is not null)
                foreach (var stale in remove) File.Delete(stale);
        }
        catch
        {
            foreach (var (temporary, _) in staged)
                try { File.Delete(temporary); }
                catch (IOException) { }
            throw;
        }
    }

    // Windows refuses to replace a file while another process holds it open without delete sharing, as a virus
    // scanner or a search indexer may for a moment after it was written. Such a replace is tried again after each of
    // these waits, in milliseconds, 1,270 ms in all; elsewhere it fails at once.
    internal static readonly int[] ReplaceWaits = [10, 20, 40, 80, 160, 320, 640];

    // Replace final by temporary whole, waiting out a brief hold.
    internal static void Replace(string temporary, string final) =>
        Replace(temporary, final, (from, to) => File.Move(from, to, overwrite: true), Thread.Sleep,
            OperatingSystem.IsWindows());

    internal static void Replace(string temporary, string final, Action<string, string> move, Action<int> sleep,
        bool windows)
    {
        for (int attempt = 0; ; attempt++)
        {
            try
            {
                move(temporary, final);
                return;
            }
            catch (Exception error) when (windows && attempt < ReplaceWaits.Length && Held(error))
            {
                sleep(ReplaceWaits[attempt]);
            }
        }
    }

    // Access denied, or a sharing or lock violation (Windows errors 32 and 33), as Python's PermissionError.
    private static bool Held(Exception error) =>
        error is UnauthorizedAccessException || (error is IOException && (error.HResult & 0xFFFF) is 32 or 33);

    // A fact check or an attested check, and what the row's facts decided for it (ADR 0026, ADR 0028).
    private static string Obligation(Check c, int number, Result row, Experiment design)
    {
        string rule = c.Kind == "attested" ? $"{design.Profile?.Name ?? "profile"} {c.Name}"
            : c.Kind == "count"
            ? $"count {c.Role}" + (c.Per is { } per ? $" per {string.Join(", ", per)}" : "")
                + (c.Min is int min ? $" min {min}" : "") + (c.Max is int max ? $" max {max}" : "")
            : c.Kind == "reconciled" ? $"reconciled {c.Role} with {c.Operation}"
            : $"permits {string.Join(", ", c.Consume!)} by {string.Join(", ", c.Grant!)}"
                + (c.Revoke is { } revoke ? $", revoked by {string.Join(", ", revoke)}" : "")
                + (c.Scope is { } scope ? $" per {string.Join(", ", scope)}" : "");
        rule += c.Closed is { } closed ? $", closed by {closed}" : "";
        int order = design.Checks.Take(number - 1).Count(Obligations.Decided);
        if (order >= row.Decisions.Count) return rule;
        var decision = row.Decisions[order];
        string Fact(int n) => n > 0 && n <= row.Facts.Count ? $"fact {n} ({row.Facts[n - 1].Role})" : "";
        return $"{rule}: {decision.Reason}"
            + (Fact(decision.Fact) is { Length: > 0 } at ? $" at {at}" : "")
            + (Fact(decision.Reference) is { Length: > 0 } after ? $", after {after}" : "");
    }

    /// <summary>One line for an arm: its outcome and what each issue means.</summary>
    public static string Explain(Result row, Run run)
    {
        ArgumentNullException.ThrowIfNull(row);
        ArgumentNullException.ThrowIfNull(run);
        var design = run.Plan();
        var parts = new List<string> { $"trial {row.Trial} {row.Arm}: {row.Outcome}" };
        foreach (var issue in row.Issues)
        {
            int dash = issue.IndexOf('-');
            string kind = dash < 0 ? issue : issue[..dash];
            int n = dash < 0 || !int.TryParse(issue.AsSpan(dash + 1), out int value) ? 0 : value;
            if (kind is "check" or "missing" && n > design.Checks.Count)
                parts.Add($"{issue} (an unnamed 0.1.0 evaluator)");
            else if (kind is "check" or "missing" && n >= 1)
            {
                var c = design.Checks[n - 1];
                string Metric(string key) => row.Metrics.TryGetValue(key, out int v) ? v.ToString() : "unknown";
                string detail = c.Kind switch
                {
                    "max" or "min" => row.Metrics.TryGetValue(c.Metric!, out int seen)
                        ? $"{c.Kind} {c.Metric} {c.Limit}, observed {seen}" : $"{c.Kind} {c.Metric} {c.Limit}",
                    "agrees" or "changed" => $"{c.Kind} {c.Metric}={Metric(c.Metric!)}, reference {c.Reference}={Metric(c.Reference!)}",
                    "evaluator" => $"evaluator {c.Name}",
                    "calls" => $"calls {c.Operation}{(c.Agent is { } by ? $" by {by}" : "")} max {c.Max}, observed "
                        + Runner.Made(c, row.Events),
                    "committed" => $"committed {c.Operation} names call {c.Metric}={Metric(c.Metric!)}, committed by "
                        + (row.Events.Where(e => e.Kind == "commit" && e.Name == c.Operation).Select(e => e.Call.ToString())
                            .DefaultIfEmpty("none").Aggregate((a, b) => $"{a}, {b}"))
                        + string.Concat(row.Events.Where(e => e.Kind == "unknown" && e.Name == c.Operation)
                            .Select((e, i) => (i == 0 ? ", unknown " : ", ") + e.Call)),
                    "require" => $"require {c.Event}",
                    "before" => $"{c.Prior} before {c.Event}",
                    "count" or "permits" or "reconciled" or "attested" => Obligation(c, n, row, design),
                    _ => $"{c.Then} within {c.Steps} steps of {c.Event}"
                };
                if (c.Kind == "changed" && row.Arm == "treatment" && row.Metrics.TryGetValue(c.Metric!, out int actual)
                    && row.Metrics.TryGetValue(c.Reference!, out int reference) && actual == reference)
                    detail += ", no observed change";
                parts.Add($"{issue} ({detail})");
            }
            else if (kind == "miss" && n >= 1 && n <= design.Faults.Count)
            {
                var f = design.Faults[n - 1];
                parts.Add($"{issue} ({f.Kind} on {f.Domain ?? f.Operation} never fired)");
            }
            else if (kind == "unexposed" && n >= 1 && n <= design.Faults.Count)
            {
                var f = design.Faults[n - 1];
                var states = row.Events.Where(e => e.Kind == "inject" && e.Rule == n).Select(e => e.Exposure).ToList();
                string counts = string.Join(", ", new[] { "ineffective", "unknown" }
                    .Where(states.Contains).Select(state => $"{states.Count(s => s == state)} {state}"));
                // A late request that never completed is still a timeout.
                string hint = f.Kind == "late" ? "; call settle() before measuring" : "";
                parts.Add($"{issue} ({f.Kind} on {f.Operation} never applied: {counts}{hint})");
            }
            else parts.Add(issue);
        }
        return string.Join(' ', parts);
    }

    // The bytes Python's ElementTree writes (ADR 0046): its declaration, its escaping and a self-closed empty element.
    private static string JUnit(Run after)
    {
        var assurance = after.Assurance;
        // The arms already report violations and missing evidence; the assurance adds an error only for a gate they
        // cannot show (ADR 0027).
        bool gate = assurance?.Reason is "no_tolerance" or "too_few";
        var counts = new List<(string, string)>
        {
            ("name", after.Name),
            ("tests", Count(after.Results.Count + (assurance is null ? 0 : 1))),
            ("failures", Count(after.Results.Count(r => r.Outcome == "Failed"))),
            ("errors", Count(after.Results.Count(r => r.Outcome is not ("Passed" or "Failed")) + (gate ? 1 : 0)))
        };
        if (assurance is not null) counts.Add(("skipped", assurance.Verdict != "passed" && !gate ? "1" : "0"));
        var cases = new System.Text.StringBuilder();
        foreach (var row in after.Results)
            cases.Append(Element("testcase", [("classname", after.Target), ("name", $"{row.Trial}-{row.Arm}")],
                children: Verdict(row)));
        if (assurance is not null)
            cases.Append(Element("testcase", [("classname", after.Target), ("name", "assurance")],
                children: assurance.Verdict == "passed" ? ""
                    : Element(gate ? "error" : "skipped", [("message", assurance.Reason!)], assurance.Text())));
        return "<?xml version='1.0' encoding='utf-8'?>\n" + Element("testsuite", counts, children: cases.ToString());
    }

    private static string Count(int value) => value.ToString(System.Globalization.CultureInfo.InvariantCulture);

    // A violation is a failure; missing evidence or a stopped arm is an error.
    private static string Verdict(Result row) => row.Outcome == "Passed" ? ""
        : Element(row.Outcome == "Failed" ? "failure" : "error", [("message", row.Outcome)], string.Join(", ", row.Issues));

    private static string Element(string tag, IEnumerable<(string Name, string Value)> attributes, string text = "",
        string children = "")
    {
        string attrs = string.Concat(attributes.Select(a => $" {a.Name}=\"{Attribute(a.Value)}\""));
        if (text.Length == 0 && children.Length == 0) return $"<{tag}{attrs} />";
        return $"<{tag}{attrs}>{text.Replace("&", "&amp;").Replace("<", "&lt;").Replace(">", "&gt;")}{children}</{tag}>";
    }

    private static string Attribute(string value) => value.Replace("&", "&amp;").Replace("<", "&lt;").Replace(">", "&gt;")
        .Replace("\"", "&quot;").Replace("\r", "&#13;").Replace("\n", "&#10;").Replace("\t", "&#09;");

    // Python writes text files with the platform's line ends.
    private static string Lines(string text) => text.Replace("\n", Environment.NewLine);
}
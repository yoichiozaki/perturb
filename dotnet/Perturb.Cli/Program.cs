using System.Globalization;
using System.Text.Json;
using Perturb;
using Perturb.Cli;

using var cancellation = new CancellationTokenSource();
int presses = 0;
Console.CancelKeyPress += (_, e) =>
{
    // First Ctrl+C during a run: stop cooperatively and keep the evidence. Otherwise, or on the second press, cancel.
    e.Cancel = true;
    if (Interlocked.Increment(ref presses) == 1
        && (args is ["run", ..] && !args.Contains("--dry-run") || args is ["explore", ..] or ["semantic", "run" or "explore", ..]))
        Console.Error.WriteLine("perturb: stopping at the next operation; press Ctrl+C again to cancel");
    else cancellation.Cancel();
};
return await Commands.ExecuteAsync(args, cancellation.Token, () => Volatile.Read(ref presses) > 0);

namespace Perturb.Cli
{
    public static class Commands
    {
        private const string Usage = """
            Run Perturb experiments on the built-in simulations and read records.

            perturb init                       write experiments/refund.json to start from
            perturb validate <file-or-directory>
            perturb run <file> [--variant broken|fixed] [--dry-run] [--stop-file PATH]
                               [--manifest KEY=VALUE]... [--seed N] [--out directory]
            perturb replay <run.json>          verify a record and print its trace without re-running
            perturb report <run.json> [--out directory]
            perturb compare <before.json> <after.json> [--out directory]
            perturb pool <run.json>... [--before <run.json>...] [--out directory] [--bound BP [--confidence BP]]
            perturb explore <file> [--variant broken|fixed] [--depth N] [--budget N] [--out directory]
            perturb verify-search <explore.json>   verify a v3alpha1 exploration and print the space it searched
            perturb compare-search <before/explore.json> <after/explore.json> [--out directory]
                               compare the findings of two v3alpha1 explorations; exit 1 on a new finding
            perturb semantic run|explore <file> [--variant broken|fixed] [--out directory] [--stop-file PATH]
            perturb semantic verify|verify-search <record>   recompute v2 evidence; semantic explore accepts --budget 1|2

            --dry-run    validate and print the resolved injection plan without running
            --stop-file  stop at the next operation once this file exists (the record ends with an Aborted arm)
            --manifest   provenance label such as model=gpt-5.4-nano; never a secret
            --seed       use seed N (0 to 1000000) instead of the definition's, for example to pool several runs
            --before     records of the earlier variant to compare the pool with (pool writes to perturb-pool)
            --bound      state whether the pool rules out this failure rate in basis points (10 to 9999); exit by that verdict
            --confidence confidence for --bound in basis points (5000 to 9999, default 9500)
            --depth      explore at most N faults per candidate (1 to 16, default 2)
            --budget     run at most N candidates (1 to 10000, default 256); explore writes to perturb-explore
            compare-search writes changes.json and the JUnit report changes.xml to perturb-changes by default

            Exit codes: 0 passed, 1 a check was violated, 2 invalid input, 3 evidence incomplete.
            """;

        /// <param name="stopRequested">Checked before each operation, as the CLI's first Ctrl+C.</param>
        public static async Task<int> ExecuteAsync(string[] args, CancellationToken token = default,
            Func<bool>? stopRequested = null)
        {
            try
            {
                if (args is ["--help" or "-h"])
                {
                    Console.WriteLine(Usage);
                    return 0;
                }
                if (args is ["init"])
                {
                    var path = Path.Combine("experiments", "refund.json");
                    Directory.CreateDirectory("experiments");
                    using var resource = Resource("refund.json");
                    using var output = File.Open(path, FileMode.CreateNew, FileAccess.Write);
                    resource.CopyTo(output);
                    Console.WriteLine($"Created {path}");
                    return 0;
                }
                if (args is ["validate", var source])
                {
                    var runner = new Runner(ScenarioRegistry.BuiltIns());
                    var files = Directory.Exists(source)
                        ? Directory.GetFiles(source, "*.json").Order(StringComparer.Ordinal).ToArray()
                        : [source];
                    if (files.Length == 0) throw new FormatException("Provide at least one experiment JSON file.");
                    foreach (var file in files)
                    {
                        var bytes = Read(file, Experiment.ByteLimit);
                        runner.Validate(Experiment.Parse(bytes));
                        using var document = JsonDocument.Parse(bytes);
                        bool legacy = document.RootElement.GetProperty("apiVersion").GetString() == Experiment.LegacyVersion;
                        Console.WriteLine($"Valid: {file}{(legacy ? $" (legacy {Experiment.LegacyVersion}; runs use the current contract)" : "")}");
                    }
                    return 0;
                }
                if (args is ["replay", var record])
                {
                    var run = LoadRun(record);
                    foreach (var row in run.Results)
                    {
                        Console.WriteLine($"{row.Trial} {row.Arm} {row.Outcome} {string.Join(' ', row.Issues)}".TrimEnd());
                        foreach (var e in row.Events)
                            Console.WriteLine($"{e.Seq} {e.Agent} {e.Kind} {e.Name} {e.Rule}"
                                + (e.Call is int call ? $" call {call}" : "") + (e.Stop == true ? " stop" : "")
                                + (e.Exposure is { } exposure && exposure != "applied" ? $" {exposure}" : "")
                                + (e.Gather == true ? " gather" : "") + (e.Time is int time ? $" at {time}" : ""));
                        for (int n = 0; n < row.Facts.Count; n++)
                        {
                            var f = row.Facts[n];
                            var slots = new[] { ("subject", f.Subject), ("value", f.Value), ("revision", f.Revision),
                                ("actor", f.Actor), ("unit", f.Unit), ("source", f.Source) }
                                .Where(s => s.Item2 != 0).Select(s => $" {s.Item1} {s.Item2}");
                            Console.WriteLine($"fact {n + 1} {f.Role}{string.Concat(slots)}"
                                + (f.Complete ? "" : " incomplete") + $" anchor {f.Anchor}");
                        }
                        // A row without a decision, such as an aborted one, has none.
                        var numbers = run.Plan().Checks.Select((c, i) => (c, i))
                            .Where(x => x.c.Kind is "count" or "permits" or "attested").Select(x => x.i + 1).ToList();
                        foreach (var (n, d) in numbers.Zip(row.Decisions))
                            Console.WriteLine($"decision check-{n} "
                                + (d.Passed is null ? "unknown" : d.Passed.Value ? "passed" : "failed") + $" {d.Reason}"
                                + (d.Fact != 0 ? $" fact {d.Fact}" : "") + (d.Reference != 0 ? $" reference {d.Reference}" : ""));
                    }
                    if (run.Assurance is { } assurance) Console.WriteLine(assurance.Text());
                    return run.ExitCode;
                }
                if (args is ["verify-search", var searched])
                {
                    var found = Exploration.Parse(Read(searched, Exploration.ByteLimit));
                    foreach (var line in Findings(found)) Console.WriteLine(line);
                    return found.ExitCode;
                }
                if (args is ["compare-search", ..]) return CompareSearch(args);
                if (args is ["pool", ..]) return PoolRecords(args);
                if (args is ["semantic", ..]) return await SemanticAsync(args, token, stopRequested);
                if (args is ["explore", ..]) return await ExploreAsync(args, token, stopRequested);
                return await GenerateAsync(args, token, stopRequested);
            }
            catch (OperationCanceledException)
            {
                Console.Error.WriteLine("perturb: cancelled; no record written");
                return 3;
            }
            catch (UsageException)
            {
                Console.Error.WriteLine(Usage);
                return 2;
            }
            catch (ArgumentException ex)
            {
                Console.Error.WriteLine($"perturb: {Describe(ex)}");
                return 2;
            }
            catch (FormatException ex)
            {
                Console.Error.WriteLine($"perturb: {ex.Message} Check the experiment schema and target capabilities.");
                return 2;
            }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException
                or JsonException or InvalidOperationException or NotSupportedException)
            {
                Console.Error.WriteLine($"perturb: {ex.Message}");
                return 2;
            }
        }

        private static async Task<int> SemanticAsync(string[] args, CancellationToken token, Func<bool>? stopRequested)
        {
            if (args is not ["semantic", "run" or "explore" or "verify" or "verify-search", _, ..]) throw new UsageException();
            string action = args[1], directory = "perturb-out", variant = "fixed";
            bool writing = action is "run" or "explore";
            int budget = 2;
            string? stopFile = null;
            HashSet<string> seen = [];
            for (int i = 3; i < args.Length; i += 2)
            {
                if (!writing || !seen.Add(args[i]) || i + 1 == args.Length || args[i + 1].StartsWith("--", StringComparison.Ordinal))
                    throw new UsageException();
                string value = args[i + 1];
                switch (args[i])
                {
                    case "--out": directory = value; break;
                    case "--stop-file" when value.Length > 0: stopFile = Path.GetFullPath(value); break;
                    case "--variant" when value is "broken" or "fixed": variant = value; break;
                    case "--budget" when action == "explore" && value.All(char.IsAsciiDigit) &&
                        int.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out budget):
                        break;
                    default: throw new UsageException();
                }
            }
            bool Stop() => stopRequested?.Invoke() == true || (stopFile != null && Path.Exists(stopFile));
            if (writing) Reports.Claim(directory, "semantic");
            var data = Read(args[2], action switch
            {
                "verify" => SemanticRun.ByteLimit,
                "verify-search" => SemanticSearch.ByteLimit,
                _ => Experiment.ByteLimit
            });
            List<(string Name, string Content)> outputs = [];
            List<string> lines = [];
            IReadOnlyList<SemanticRun> runs;
            string verdict;
            if (action is "explore" or "verify-search")
            {
                var search = writing ? await SemanticSearch.ExploreAsync(data, variant, budget, Stop, token)
                    : SemanticSearch.Parse(data);
                var json = search.ToJson();
                var doc = JsonElement.Parse(json);
                runs = search.Runs;
                verdict = search.Verdict;
                lines.Add($"semantic {doc.GetProperty("variant")} {verdict}");
                string[] counts = ["eligible", "attempted", "observed", "passed", "violated", "unknown"];
                lines.Add(string.Join(' ', counts.Select(k => $"{k}={doc.GetProperty(k)}")));
                outputs.Add(("explore.json", json));
                for (int i = 0; i < search.Findings.Count; i++)
                    outputs.Add(($"finding-{i + 1}.json", search.Findings[i].ToJson()));
            }
            else
            {
                var run = writing ? await Semantic.RunAsync(SemanticPlan.Parse(data), variant, stop: Stop, cancellationToken: token)
                    : SemanticRun.Parse(data);
                runs = [run];
                verdict = run.Verdict;
                lines.Add($"semantic {run.Variant} {verdict}");
                outputs.Add(("run.json", run.ToJson()));
            }
            foreach (var run in runs)
            {
                var plan = run.Design;
                lines.Add($"{plan.Profile} {plan.Case} {run.Verdict}");
                var names = Semantic.Resolve(plan.Profile).Checks(plan.Case);
                if (names.Contains("pair"))
                    lines.Add(plan.Case == "preserve" ? "  reorder: meal to meal, same route" : "  conflicting revision: meal to abstain");
                for (int i = 0; i < run.Results.Count; i++)
                {
                    var row = run.Results[i];
                    lines.Add($"{row.Trial} {row.Arm} {row.Outcome} {string.Join(' ', row.Issues)}".TrimEnd());
                    if (names.Contains("pair"))
                        foreach (var (f, n) in run.Facts[i].Select((f, n) => (f, n + 1)))
                            if (f.Role is "meal" or "lodging" or "abstain" or "route" or "delivered")
                                lines.Add($"  fact={n} {f.Role} value={f.Value} unit={f.Unit} source={f.Source} revision={f.Revision}");
                    for (int j = 0; j < run.Decisions[i].Count; j++)
                    {
                        var d = run.Decisions[i][j];
                        if (d.Passed != true) lines.Add($"  {j + 1} {names[j]}: {d.Reason} fact={d.Fact} reference={d.Reference}");
                    }
                }
            }
            string summary = string.Join('\n', lines);
            if (writing)
            {
                using var reader = new StreamReader(typeof(Semantic).Assembly.GetManifestResourceStream("semantic.html")!);
                outputs.Add(("report.html", reader.ReadToEnd().Replace("__SUMMARY__", System.Net.WebUtility.HtmlEncode(summary)).ReplaceLineEndings()));
                Reports.Claim(directory, "semantic");
                List<string> obsolete = ["run.json", "explore.json", "stats.json", "junit.xml"];
                if (Directory.Exists(directory))
                    foreach (var stale in Directory.GetFiles(directory, "finding-*.json"))
                    {
                        string name = Path.GetFileName(stale);
                        if (name.Length > 13 && name[8..^5].All(char.IsAsciiDigit)) obsolete.Add(name);
                    }
                Reports.Publish(directory, outputs, obsolete.Except(outputs.Select(o => o.Name))
                    .Select(n => Path.Combine(directory, n)).ToArray());
            }
            Console.WriteLine(summary);
            return verdict switch { "passed" => 0, "violation" => 1, _ => 3 };
        }

        private static async Task<int> GenerateAsync(string[] args, CancellationToken token, Func<bool>? stopRequested)
        {
            if (args is not ["run" or "report" or "compare", _, ..]) throw new UsageException();
            int firstOption = args[0] == "compare" ? 3 : 2;
            if (args.Length < firstOption) throw new UsageException();
            string directory = "perturb-out", variant = "fixed";
            string? stopFile = null;
            int? seed = null;
            HashSet<string> options = [];
            Dictionary<string, string> manifest = new(StringComparer.Ordinal);
            for (int i = firstOption; i < args.Length; ++i)
            {
                string option = args[i];
                if (!options.Add(option) && option != "--manifest") throw new UsageException();
                if (option == "--dry-run" && args[0] == "run") continue;
                if (++i >= args.Length || args[i].StartsWith("--", StringComparison.Ordinal)) throw new UsageException();
                switch (option)
                {
                    case "--out": directory = args[i]; break;
                    case "--variant" when args[0] == "run" && args[i] is "broken" or "fixed": variant = args[i]; break;
                    case "--stop-file" when args[0] == "run" && args[i].Length > 0: stopFile = Path.GetFullPath(args[i]); break;
                    case "--seed" when args[0] == "run"
                        && int.TryParse(args[i], NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out int value):
                        seed = value;
                        break;
                    case "--manifest" when args[0] == "run":
                        int split = args[i].IndexOf('=');
                        if (split < 0) throw new ArgumentException("Use --manifest KEY=VALUE.", nameof(manifest));
                        manifest[args[i][..split]] = args[i][(split + 1)..];
                        break;
                    default: throw new UsageException();
                }
            }
            Run? before = null;
            Run after;
            if (args[0] != "run" || !options.Contains("--dry-run")) Reports.Claim(directory, "report");
            if (args[0] == "run")
            {
                var runner = new Runner(ScenarioRegistry.BuiltIns(),
                    stop: () => stopRequested?.Invoke() == true || (stopFile is not null && Path.Exists(stopFile)));
                var experiment = LoadExperiment(args[1], runner);
                if (seed is { } chosen)
                    experiment = experiment.Derive(experiment.Faults, null, seed: chosen);
                _ = Runner.Provenance(manifest);
                if (options.Contains("--dry-run"))
                {
                    foreach (var line in Plan(experiment)) Console.WriteLine(line);
                    return 0;
                }
                after = await runner.RunAsync(experiment, variant, token, manifest);
            }
            else
            {
                after = LoadRun(args[firstOption - 1]);
                if (args[0] == "compare")
                {
                    before = LoadRun(args[1]);
                    var change = Comparison.Compute(before, after);
                    Console.WriteLine($"Before: {Statistics.Compute(before).ToJson()}");
                    Console.WriteLine($"Change: {change.ToJson()}");
                }
            }
            Reports.Write(after, directory, before);
            Console.WriteLine($"{after.Name} {after.Variant} {(after.Passed ? "Passed" : "Not passed")} {Statistics.Compute(after).ToJson()}");
            foreach (var row in after.Results.Where(r => r.Outcome != "Passed"))
                Console.WriteLine($"  {Reports.Explain(row, after)}");
            if (after.Assurance is { } assurance) Console.WriteLine(assurance.Text());
            Console.WriteLine(Path.Combine(directory, "report.html"));
            return after.ExitCode;
        }

        private static async Task<int> ExploreAsync(string[] args, CancellationToken token, Func<bool>? stopRequested)
        {
            if (args is not ["explore", _, ..]) throw new UsageException();
            string directory = "perturb-explore", variant = "fixed";
            int depth = 2, budget = 256;
            HashSet<string> options = [];
            for (int i = 2; i < args.Length; ++i)
            {
                string option = args[i];
                if (!options.Add(option) || ++i >= args.Length || args[i].StartsWith("--", StringComparison.Ordinal))
                    throw new UsageException();
                switch (option)
                {
                    case "--out": directory = args[i]; break;
                    case "--variant" when args[i] is "broken" or "fixed": variant = args[i]; break;
                    case "--depth" when int.TryParse(args[i], NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out int d):
                        depth = d;
                        break;
                    case "--budget" when int.TryParse(args[i], NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out int b):
                        budget = b;
                        break;
                    default: throw new UsageException();
                }
            }
            Reports.Claim(directory, "exploration");
            var runner = new Runner(ScenarioRegistry.BuiltIns(), stop: () => stopRequested?.Invoke() == true);
            var exploration = await runner.ExploreAsync(LoadExperiment(args[1], runner), variant, depth, budget, token);
            Reports.WriteExploration(exploration, directory);
            foreach (var line in Findings(exploration)) Console.WriteLine(line);
            Console.WriteLine(Path.Combine(directory, "explore.html"));
            return exploration.ExitCode;
        }

        /// <summary>The exploration in a few lines: its verdict, then each finding's faults.</summary>
        internal static IEnumerable<string> Findings(Exploration found)
        {
            string head = $"{found.Design.Name} {found.Variant}";
            if (found.Control != "passed")
            {
                yield return $"{head} control {found.Control}: the control must pass to explore";
                yield break;
            }
            int count = found.Candidates.Count;
            int[] numbers = [.. Enumerable.Range(1, count).Where(n => found.Candidates[n - 1].Verdict == "violation")];
            yield return $"{head} explored {count} candidate{(count != 1 ? "s" : "")} of up to {found.Depth} " +
                $"fault{(found.Depth != 1 ? "s" : "")}: {found.Verdict}, {numbers.Length} finding{(numbers.Length != 1 ? "s" : "")}" +
                (found.Complete ? "" : "; the budget or a stop ended the search");
            int k = 0;
            foreach (int number in numbers)
            {
                var c = found.Candidates[number - 1];
                yield return $"  finding-{++k}.json: {string.Join(" then ", c.Faults.Select(FaultText))}: {string.Join(' ', c.Issues)}";
            }
            if (found.Boundary is { } b)
            {
                yield return $"  searched {b.Attempted} of {b.Eligible} eligible fault sets: {b.Passed} passed, " +
                    $"{b.Violation} violation, {b.Incomplete} incomplete, {b.Ineffective} " +
                    $"placement{(b.Ineffective != 1 ? "s" : "")} changed nothing; every fault applied in {b.Exposed}";
                yield return $"  omitted {b.Superset} superset, {b.Budget} over budget, {b.Stopped} stopped; " +
                    $"not eligible: {b.Incompatible} incompatible placements, {b.Varied} varied calls";
            }
        }

        private static string FaultText(Fault f) =>
            $"{f.Kind}{(f.Ms is { } ms ? $" {ms} ms" : f.Value is { } value ? $" {value}" : "")} on {f.Operation} #{f.Invocation} by {f.Agent}";

        private static int CompareSearch(string[] args)
        {
            if (args is not ["compare-search", var earlier, var later, ..]
                || earlier.StartsWith("--", StringComparison.Ordinal) || later.StartsWith("--", StringComparison.Ordinal))
                throw new UsageException();
            string directory = "perturb-changes";
            if (args.Length == 5 && args[3] == "--out" && !args[4].StartsWith("--", StringComparison.Ordinal))
                directory = args[4];
            else if (args.Length != 3) throw new UsageException();
            Reports.Claim(directory, "comparison");
            var comparison = Reports.WriteSearchComparison(Exploration.Parse(Read(earlier, Exploration.ByteLimit)),
                Exploration.Parse(Read(later, Exploration.ByteLimit)), directory);
            foreach (var line in comparison.Lines()) Console.WriteLine(line);
            Console.WriteLine(Path.Combine(directory, "changes.json"));
            return comparison.ExitCode;
        }

        private static int PoolRecords(string[] args)
        {
            List<string> after = [], before = [];
            List<string> target = after;
            string directory = "perturb-pool";
            int? bound = null, confidence = null;
            HashSet<string> options = [];
            for (int i = 1; i < args.Length; ++i)
            {
                string value = args[i];
                if (!value.StartsWith("--", StringComparison.Ordinal)) target.Add(value);
                else if (!options.Add(value)) throw new UsageException();
                else if (value == "--before") target = before;
                else if (value == "--out" && i + 1 < args.Length && !args[i + 1].StartsWith("--", StringComparison.Ordinal))
                {
                    directory = args[++i];
                    target = after;
                }
                else if (value is "--bound" or "--confidence" && i + 1 < args.Length
                    && int.TryParse(args[i + 1], NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out int points))
                {
                    if (value == "--bound") bound = points;
                    else confidence = points;
                    ++i;
                    target = after;
                }
                else throw new UsageException();
            }
            if (after.Count == 0 || options.Contains("--before") && before.Count == 0) throw new UsageException();
            if (after.Count > Pool.MaxRuns || before.Count > Pool.MaxRuns)
                throw new ArgumentException($"Pool 1 to {Pool.MaxRuns} records.", nameof(args));
            if (confidence is not null && bound is null)
                throw new ArgumentException("--confidence needs --bound.", nameof(args));
            if (bound is { } b) _ = Assurance.Evaluate(b, confidence ?? 9500, 0, 0, 0, 0, "passed");
            Reports.Claim(directory, "pool");
            var runs = after.Select(LoadRun).ToArray();
            var earlier = options.Contains("--before") ? before.Select(LoadRun).ToArray() : null;
            var pool = bound is { } limit
                ? Reports.WritePool(runs, directory, earlier, limit, confidence ?? 9500)
                : Reports.WritePool(runs, directory, earlier);
            if (earlier is not null)
            {
                Console.WriteLine($"Before: {Pool.Compute(earlier).Statistics.ToJson()}");
                Console.WriteLine($"Change: {Comparison.Compute(earlier, runs).ToJson()}");
            }
            Console.WriteLine($"{runs[0].Name} {runs[0].Variant} pool of {pool.Runs} runs {pool.Verdict} {pool.Statistics.ToJson()}");
            if (pool.Assurance is { } assurance) Console.WriteLine(assurance.Text());
            Console.WriteLine(Path.Combine(directory, "pool.json"));
            return pool.Assurance?.ExitCode ?? pool.ExitCode;
        }

        /// <summary>The resolved design, for a reviewer to approve before anything runs.</summary>
        internal static IEnumerable<string> Plan(Experiment plan)
        {
            yield return $"Dry run: {plan.Name} on {plan.Target}: {plan.Trials} control/treatment pairs, seed {plan.Seed}, " +
                $"at most {plan.MaxCalls} calls and {plan.DeadlineMs} ms per arm";
            int n = 0;
            foreach (var f in plan.Faults)
            {
                if (f.Kind == "outage")
                {
                    var members = plan.Domains.First(d => d.Name == f.Domain).Operations;
                    List<string> window = [$"calls {f.Start}..{f.End}", $"at most {f.Limit} failed calls"];
                    if (f.After is not null) window.Add($"after mark {f.After}");
                    if (f.Until is not null) window.Add($"until mark {f.Until}");
                    if (f.Ms is { } virtualMs) window.Add($"for {virtualMs} virtual ms");
                    yield return $"  fault {++n}: outage of {f.Domain} ({string.Join(", ", members)}); "
                        + string.Join(", ", window);
                    continue;
                }
                string where = f.Operation + (f.Agent is null ? "" : $" by {f.Agent}");
                List<string> when =
                [
                    f.Invocation is { } invocation ? $"invocation {invocation}" : "every invocation",
                    $"calls {f.Start}..{f.End}",
                    $"at most {f.Limit}",
                    $"chance {(f.Chance / 100.0).ToString(CultureInfo.InvariantCulture)}%"
                ];
                if (f.After is not null) when.Add($"after mark {f.After}");
                string effect = f.Ms is { } ms ? $" {ms} ms" : f.Value is { } value ? $" value {value}" : "";
                yield return $"  fault {++n}: {f.Kind}{effect} on {where}; {string.Join(", ", when)}";
            }
            n = 0;
            foreach (var c in plan.Checks)
            {
                // Every stated field, in Python's order and as its json.dumps writes it.
                static string Json(object value) => value switch
                {
                    string s => $"\"{s}\"",
                    IReadOnlyList<string> list => $"[{string.Join(", ", list.Select(s => $"\"{s}\""))}]",
                    _ => Convert.ToString(value, CultureInfo.InvariantCulture)!,
                };
                var detail = new (string Key, object? Value)[]
                {
                    ("metric", c.Metric), ("limit", c.Limit), ("event", c.Event), ("prior", c.Prior),
                    ("reset", c.Reset), ("then", c.Then), ("steps", c.Steps), ("name", c.Name),
                    ("reference", c.Reference), ("operation", c.Operation), ("role", c.Role), ("min", c.Min),
                    ("max", c.Max), ("per", c.Per), ("grant", c.Grant), ("consume", c.Consume),
                    ("revoke", c.Revoke), ("scope", c.Scope), ("closed", c.Closed)
                }.Where(p => p.Value is not null)
                    .Select(p => $"\"{p.Key}\": {Json(p.Value!)}");
                yield return $"  check {++n}: {c.Kind} {{{string.Join(", ", detail)}}}";
            }
            if (plan.Domains.Count != 0)
                yield return "  virtual time: delays and waits advance each arm's clock without waiting, and every "
                    + "event records it";
            foreach (var line in Sampling(plan)) yield return line;
        }

        // What the declared sampling lets a pass claim, before anything runs (ADR 0027).
        private static IEnumerable<string> Sampling(Experiment plan)
        {
            static string Percent(int points) => $"{points / 100}.{points % 100:D2}%";
            if (plan.Sampling == "scripted") yield return "  sampling: scripted; a pass rules out no failure rate";
            if (plan.Sampling != "independent") yield break;
            if (plan.Tolerance is not int tolerance || plan.Confidence is not int confidence)
            {
                yield return "  sampling: independent with no tolerance; every run is incomplete until the definition states one";
                yield break;
            }
            int need = Assurance.Trials(tolerance, confidence);
            yield return $"  sampling: independent; at most {Percent(tolerance)} failures at {Percent(confidence)} " +
                $"confidence needs {need} evaluable treatments, and this run plans {plan.Trials}";
            if (need <= plan.Trials) yield break;
            int runs = (need + plan.Trials - 1) / plan.Trials;
            string advice = runs <= Pool.MaxRuns
                ? $"pool at least {runs} complete runs with seeds distinct modulo 10,000, or plan more trials"
                : $"plan at least {(need + Pool.MaxRuns - 1) / Pool.MaxRuns} trials per run: a pool holds at most {Pool.MaxRuns} runs";
            yield return $"  a run alone is incomplete (too_few): {advice}";
        }

        internal static Stream Resource(string name) => typeof(Commands).Assembly.GetManifestResourceStream(name)
            ?? throw new InvalidOperationException("Missing embedded resource; reinstall Perturb.Cli.");

        private static Experiment LoadExperiment(string path, Runner runner)
        {
            var experiment = Experiment.Parse(Read(path, Experiment.ByteLimit));
            runner.Validate(experiment);
            return experiment;
        }

        private static Run LoadRun(string path) => Run.Parse(Read(path, Run.ByteLimit));

        private static string Describe(ArgumentException ex) => ex.ParamName is { } name
            ? ex.Message.Replace($" (Parameter '{name}')", "", StringComparison.Ordinal) : ex.Message;

        private static byte[] Read(string path, int limit)
        {
            using var file = File.OpenRead(path);
            long length = file.Length;
            if (length > limit) throw new FormatException($"{path} exceeds {limit / 1024} KiB.");
            var bytes = new byte[length];
            file.ReadExactly(bytes);
            if (file.ReadByte() != -1) throw new FormatException($"{path} changed while it was read.");
            return bytes;
        }

        private sealed class UsageException : Exception;
    }
}
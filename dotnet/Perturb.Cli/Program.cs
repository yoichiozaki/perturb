using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Perturb;
using Perturb.Cli;

// Text written to a pipe or a file is UTF-8 on every system, as the Python and TypeScript command lines write it
// (ADR 0046); a terminal keeps its own encoding.
if (Console.IsOutputRedirected)
    Console.SetOut(new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true });
if (Console.IsErrorRedirected)
    Console.SetError(new StreamWriter(Console.OpenStandardError(), new UTF8Encoding(false)) { AutoFlush = true });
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
        // The usage of the Python command line's parsers, as the TypeScript command line prints it (ADR 0046).
        private const string Usage = """
            usage: perturb [-h] [--version] {semantic,init,validate,run,replay,report,compare,compare-campaign,pool,explore,verify-search,compare-search,plan-campaign,verify-campaign,distill,migrate} ...

            Run Perturb experiments on the built-in simulations and read records. Options
            go before or after the paths, as --name value or --name=value; -h or --help
            after any command prints this text, and --version prints the version.

              semantic {run,explore,verify,verify-search} PATH
                                     run or verify bounded v2 evidence
                  run, explore: [--variant {broken,fixed}] [--out DIR] [--stop-file PATH]
                  explore: [--budget N]
              init                   write experiments/refund.json to start from
                  [--agent {plain,extensions-ai}]
                                     or a toy agent on this framework and the host that
                                     explores, accepts, gates and reproduces it (ADR 0057)
              validate PATH          check definitions in a file or directory
              run PATH               run a definition against a built-in simulation
                  [--variant {fixed,broken}] [--dry-run] [--stop-file PATH]
                  [--manifest KEY=VALUE] [--seed N] [--out DIR] [--sarif]
              replay PATH            verify a record and print its trace without re-running
              report PATH [--out DIR] [--sarif]
                                     write HTML, JUnit and statistics for a record
              compare BEFORE PATH [--out DIR] [--sarif]
                                     compare two records of the same definition
              compare-campaign BEFORE AFTER [--out DIR]
                                     pair predeclared campaign results by task, replicate and trial
              pool RECORD [RECORD ...] [--before RECORD [RECORD ...]] [--out DIR]
                  [--bound BP] [--confidence BP]
                                     pool records of one definition, optionally against a
                                     before pool; with --bound, exit by whether the pool
                                     rules out that failure rate (10 to 9999 basis points,
                                     at a confidence of 5000 to 9999, default 9500)
              explore PATH           search the faults a definition allows for minimal sets
                  [--variant {fixed,broken}] [--depth N] [--budget N] [--work N] [--parallel N] [--resume PATH] [--out DIR]
                  [--stop-file PATH] [--manifest KEY=VALUE] that violate it
                  [--alone OP]       try faults on OP only by themselves
                  [--sarif]
              verify-search PATH     verify a perturb.dev/v3 or v2 explore.json and print
                                     the space it searched
              compare-search BEFORE PATH [--out DIR] [--sarif]
                                     compare the findings of two explorations of one
                                     definition; exit 1 on a new finding
              plan-campaign DEFINITION --task ALIAS [--task ALIAS ...] --replicates N
                  --system ID --revision REV --dataset ID --version VER --out PLAN
                                     predeclare the tasks, samples and failure rate gate
              verify-campaign PLAN RECORD [RECORD ...] --out DIR
                                     verify all planned cells and write campaign.json
              distill PATH --trial N --out FILE [--model OP]
                                     write an offline definition from a failed treatment in a run record
              migrate PATH [--check] [--out PATH]
                                     write definitions in a file or directory as
                                     perturb.dev/v3 and print each change that can
                                     alter a verdict; --check writes nothing and exits 1
                                     when one would change

            --sarif also writes report.sarif, explore.sarif or changes.sarif beside the
            JUnit file: SARIF 2.1.0 for code scanning, with each result located at PATH.

            Exit codes: 0 passed, 1 a check was violated, 2 invalid input, 3 evidence incomplete.
            """;

        private static readonly string[] Names =
            ["semantic", "init", "validate", "run", "replay", "report", "compare", "compare-campaign", "pool", "explore", "verify-search",
                "compare-search", "plan-campaign", "verify-campaign", "distill", "migrate"];

        /// <param name="stopRequested">Checked before each operation, as the CLI's first Ctrl+C.</param>
        public static async Task<int> ExecuteAsync(string[] args, CancellationToken token = default,
            Func<bool>? stopRequested = null)
        {
            ArgumentNullException.ThrowIfNull(args);
            // The parser whose usage error argparse would report.
            string prog = args.Length == 0 ? "perturb" : $"perturb {args[0]}";
            try
            {
                if (args.Length == 0)
                {
                    prog = "perturb";
                    throw new UsageException("the following arguments are required: command");
                }
                string command = args[0];
                if (command is "-h" or "--help") throw new HelpException();
                if (command == "--version")
                {
                    Console.WriteLine($"perturb {Experiment.SdkVersion}");
                    return 0;
                }
                if (!Names.Contains(command, StringComparer.Ordinal))
                {
                    prog = "perturb";
                    throw new UsageException($"argument command: invalid choice: '{command}' (choose from {string.Join(", ", Names)})");
                }
                if (command == "semantic")
                {
                    if (args.Length > 1 && args[1] is "-h" or "--help") throw new HelpException();
                    if (args.Length == 1) throw new UsageException("the following arguments are required: action");
                    if (args[1] is not ("run" or "explore" or "verify" or "verify-search"))
                        throw new UsageException(
                            $"argument action: invalid choice: '{args[1]}' (choose from run, explore, verify, verify-search)");
                    prog = $"perturb semantic {args[1]}";
                    return await SemanticAsync(args[1], Arguments.Parse($"semantic {args[1]}", args[2..]), token,
                        stopRequested);
                }
                var options = Arguments.Parse(command, args[1..]);
                switch (command)
                {
                    case "init":
                        {
                            if (options.Agent is { } agent) return Scaffold(agent);
                            var path = Path.Combine("experiments", "refund.json");
                            Directory.CreateDirectory("experiments");
                            using var resource = Resource("refund.json");
                            using var output = File.Open(path, FileMode.CreateNew, FileAccess.Write);
                            resource.CopyTo(output);
                            Console.WriteLine($"Created {path}");
                            return 0;
                        }
                    case "validate":
                        {
                            string source = options.Path;
                            // The files whose names end in .json, in the order of the names' code points, as Python
                            // compares them.
                            var files = Directory.Exists(source)
                                ? Directory.GetFiles(source, "*.json").OrderBy(file => Path.GetFileName(file), CodePoints.Instance).ToArray()
                                : [source];
                            if (files.Length == 0) throw new FormatException("Provide at least one experiment JSON file.");
                            foreach (var file in files)
                            {
                                var (experiment, hosted, bytes) = Definition(file);
                                new Runner(ScenarioRegistry.BuiltIns(), hosted).Validate(experiment);
                                using var document = JsonDocument.Parse(bytes);
                                bool legacy = document.RootElement.GetProperty("apiVersion").GetString() == Experiment.LegacyVersion;
                                Console.WriteLine($"Valid: {file}{(legacy ? $" (legacy {Experiment.LegacyVersion}; runs record {Experiment.Version})" : "")}");
                            }
                            return 0;
                        }
                    case "replay":
                        return Reports.IsSemantic(options.Path, "run.json")
                            ? Semantics([SemanticRun.Parse(Read(options.Path, SemanticRun.ByteLimit))])
                            : Replay(LoadRun(options.Path));
                    case "distill":
                        {
                            var text = Run.Distill(Read(options.Path, Run.ByteLimit), options.Integer("--trial")!.Value,
                                options.Model ?? "model");
                            token.ThrowIfCancellationRequested();
                            using (var output = File.Open(options.Out!, FileMode.CreateNew, FileAccess.Write))
                                output.Write(Encoding.UTF8.GetBytes(text));
                            Console.WriteLine($"Created {options.Out}");
                            return 0;
                        }
                    case "verify-search":
                        {
                            if (Reports.IsSemantic(options.Path, "explore.json"))
                            {
                                var search = SemanticSearch.Parse(Read(options.Path, SemanticSearch.ByteLimit));
                                return Semantics(search.Runs, search);
                            }
                            var found = Exploration.Parse(Read(options.Path, Exploration.ByteLimit));
                            foreach (var line in Findings(found)) Console.WriteLine(line);
                            return found.ExitCode;
                        }
                    case "compare-search": return CompareSearch(options);
                    case "migrate": return Migrate(options);
                    case "pool": return PoolRecords(options);
                    case "plan-campaign": return PlanCampaign(options, token);
                    case "verify-campaign": return VerifyCampaign(options, token);
                    case "compare-campaign": return CompareCampaign(options);
                    case "explore": return await ExploreAsync(options, token, stopRequested);
                    default: return await GenerateAsync(command, options, token, stopRequested);
                }
            }
            catch (HelpException)
            {
                Console.WriteLine(Usage);
                return 0;
            }
            catch (UsageException ex)
            {
                // argparse reports arguments left over after every parser from the top-level one.
                string parser = ex.Message.StartsWith("unrecognized arguments:", StringComparison.Ordinal) ? "perturb" : prog;
                Console.Error.WriteLine(Usage);
                Console.Error.WriteLine($"{parser}: error: {ex.Message}");
                return 2;
            }
            catch (OperationCanceledException)
            {
                Console.Error.WriteLine("perturb: cancelled; no record written");
                return 3;
            }
            catch (ArgumentException ex)
            {
                return Refuse(Describe(ex));
            }
            catch (FormatException ex)
            {
                string hint = ex.Message is Exploration.WorkError or Exploration.HaltError or Experiment.PreviewEvidence
                    or Experiment.PreviewDefinition or Experiment.Unsampled
                    ? "" : " Check the experiment schema and target capabilities.";
                return Refuse(ex.Message + hint);
            }
            catch (Exception ex) when (ex is IOException or UnauthorizedAccessException
                or JsonException or InvalidOperationException or NotSupportedException)
            {
                return Refuse(ex.Message);
            }
        }

        // A refusal is one line: a JSON error quotes the member it did not expect, whose name can hold a line break.
        private static int Refuse(string message)
        {
            Console.Error.WriteLine("perturb: "
                + string.Concat(message.Select(c => char.IsControl(c) || c is '\u2028' or '\u2029' ? ' ' : c)));
            return 2;
        }

        private static int Replay(Run run)
        {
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
                        + (f.Complete ? "" : " incomplete") + $" anchor {f.Anchor}" + (f.Call != 0 ? $" call {f.Call}" : ""));
                }
                // A row without a decision, such as an aborted one, has none.
                var numbers = run.Plan().Checks.Select((c, i) => (c, i))
                    .Where(x => x.c.Kind is "count" or "permits" or "reconciled" or "attested").Select(x => x.i + 1).ToList();
                foreach (var (n, d) in numbers.Zip(row.Decisions))
                    Console.WriteLine($"decision check-{n} "
                        + (d.Passed is null ? "unknown" : d.Passed.Value ? "passed" : "failed") + $" {d.Reason}"
                        + (d.Fact != 0 ? $" fact {d.Fact}" : "") + (d.Reference != 0 ? $" reference {d.Reference}" : ""));
            }
            if (run.Assurance is { } assurance) Console.WriteLine(assurance.Text());
            return run.ExitCode;
        }

        private static async Task<int> SemanticAsync(string action, Options options, CancellationToken token,
            Func<bool>? stopRequested)
        {
            string directory = options.Out ?? "perturb-out", variant = options.Variant;
            bool writing = action is "run" or "explore";
            int budget = options.Integer("--budget") ?? 2;
            string? stopFile = options.StopFile is { } given ? Path.GetFullPath(given) : null;
            bool Stop() => stopRequested?.Invoke() == true || (stopFile != null && Path.Exists(stopFile));
            if (writing) Reports.Claim(directory, "semantic");
            var data = Read(options.Path, action switch
            {
                "verify" => SemanticRun.ByteLimit,
                "verify-search" => SemanticSearch.ByteLimit,
                _ => Experiment.ByteLimit
            });
            List<(string Name, string Content)> outputs = [];
            SemanticSearch? search = null;
            IReadOnlyList<SemanticRun> runs;
            if (action is "explore" or "verify-search")
            {
                search = writing ? await SemanticSearch.ExploreAsync(data, variant, budget, Stop, token)
                    : SemanticSearch.Parse(data);
                runs = search.Runs;
                outputs.Add(("explore.json", search.ToJson()));
                for (int i = 0; i < search.Findings.Count; i++)
                    outputs.Add(($"finding-{i + 1}.json", search.Findings[i].ToJson()));
            }
            else
            {
                var run = writing ? await Semantic.RunAsync(SemanticPlan.Parse(data), variant, stop: Stop, cancellationToken: token)
                    : SemanticRun.Parse(data);
                runs = [run];
                outputs.Add(("run.json", run.ToJson()));
            }
            if (writing)
            {
                string summary = string.Join('\n', SemanticLines(runs, search));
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
            return Semantics(runs, search);
        }

        // Print what each row of a verified perturb.dev/v2 run, or of a search's runs, decided.
        private static int Semantics(IReadOnlyList<SemanticRun> runs, SemanticSearch? search = null)
        {
            Console.WriteLine(string.Join('\n', SemanticLines(runs, search)));
            return (search?.Verdict ?? runs[0].Verdict) switch { "passed" => 0, "violation" => 1, _ => 3 };
        }

        private static List<string> SemanticLines(IReadOnlyList<SemanticRun> runs, SemanticSearch? search)
        {
            List<string> lines = [];
            if (search is null) lines.Add($"semantic {runs[0].Variant} {runs[0].Verdict}");
            else
            {
                var doc = JsonElement.Parse(search.ToJson());
                lines.Add($"semantic {doc.GetProperty("variant")} {search.Verdict}");
                string[] counts = ["eligible", "attempted", "observed", "passed", "violated", "unknown"];
                lines.Add(string.Join(' ', counts.Select(k => $"{k}={doc.GetProperty(k)}")));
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
            return lines;
        }

        private static async Task<int> GenerateAsync(string command, Options options, CancellationToken token,
            Func<bool>? stopRequested)
        {
            string directory = options.Out ?? "perturb-out", variant = options.Variant;
            string? stopFile = options.StopFile is { } given ? Path.GetFullPath(given) : null;
            int? seed = options.Integer("--seed");
            var manifest = Manifest(options);
            Run? before = null;
            Run after;
            if (command != "run" || !options.DryRun) Reports.Claim(directory, "report");
            if (command == "run")
            {
                var (experiment, hosted, _) = Definition(options.Path);
                var runner = new Runner(ScenarioRegistry.BuiltIns(), hosted,
                    stop: () => stopRequested?.Invoke() == true || (stopFile is not null && Path.Exists(stopFile)));
                runner.ValidateExecution(experiment);
                if (seed is { } chosen)
                    experiment = experiment.Derive(experiment.Faults, null, seed: chosen);
                _ = Runner.Provenance(manifest);
                if (options.DryRun)
                {
                    foreach (var line in Plan(experiment)) Console.WriteLine(line);
                    return 0;
                }
                after = await runner.RunAsync(experiment, variant, token, manifest);
            }
            else
            {
                after = LoadRun(options.Path);
                if (command == "compare")
                {
                    before = LoadRun(options.Positional[0]);
                    var change = Comparison.Compute(before, after);
                    Console.WriteLine($"Before: {Spaced(Statistics.Compute(before).ToJson())}");
                    Console.WriteLine($"Change: {Spaced(change.ToJson())}");
                }
            }
            Reports.Write(after, directory, before, options.Sarif ? options.Path : null);
            Console.WriteLine($"{after.Name} {after.Variant} {(after.Passed ? "Passed" : "Not passed")} {Spaced(Statistics.Compute(after).ToJson())}");
            foreach (var row in after.Results.Where(r => r.Outcome != "Passed"))
                Console.WriteLine($"  {Reports.Explain(row, after)}");
            if (after.Assurance is { } assurance) Console.WriteLine(assurance.Text());
            Console.WriteLine(Path.Combine(directory, "report.html"));
            return after.ExitCode;
        }

        // The --manifest KEY=VALUE entries; a later entry for a key replaces an earlier one.
        private static Dictionary<string, string> Manifest(Options options)
        {
            Dictionary<string, string> manifest = new(StringComparer.Ordinal);
            foreach (var item in options.Manifest)
            {
                int split = item.IndexOf('=', StringComparison.Ordinal);
                if (split < 0) throw new ArgumentException("Use --manifest KEY=VALUE.", nameof(options));
                manifest[item[..split]] = item[(split + 1)..];
            }
            return manifest;
        }

        private static async Task<int> ExploreAsync(Options options, CancellationToken token, Func<bool>? stopRequested)
        {
            string directory = options.Out ?? "perturb-explore", variant = options.Variant;
            Reports.Claim(directory, "exploration");
            int depth = options.Integer("--depth") ?? 2;
            var resume = options.Resume is { } path
                ? Exploration.Parse(Read(path, Exploration.ByteLimit))
                : null;
            int budget = options.Integer("--budget") ?? 256;
            int parallel = options.Integer("--parallel") ?? 1;
            string? stopFile = options.StopFile is { } given ? Path.GetFullPath(given) : null;
            var manifest = Manifest(options);
            _ = Runner.Provenance(manifest);
            var (experiment, hosted, _) = Definition(options.Path);
            var runner = new Runner(ScenarioRegistry.BuiltIns(), hosted,
                stop: () => stopRequested?.Invoke() == true || (stopFile is not null && Path.Exists(stopFile)));
            runner.Validate(experiment);
            var exploration = await runner.ExploreAsync(experiment, variant, depth, budget, token, manifest,
              options.Alone, parallel: parallel, resume: resume, work: options.Integer("--work"));
            Reports.WriteExploration(exploration, directory, options.Sarif ? options.Path : null);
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
                (found.Complete ? "" : found.Halt == "work" ? "; the proposal budget ended the search"
                    : found.StoppedAt is not null ? "; a stop interrupted the proposal count"
                    : found.Boundary is { Size: > 0 } ? "; the size of explore.json ended the search"
                    : "; the budget or a stop ended the search");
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
                yield return $"  omitted {b.Superset} superset, {b.Budget} over budget, {b.Stopped} stopped" +
                    (b.Size > 0 ? $", {b.Size} past the size limit" : "") + "; " +
                    $"not eligible: {b.Incompatible} incompatible placements, {b.Varied} varied calls" +
                    (b.Alone.Count > 0 ? $", {b.Combined} combining a fault on {string.Join(" or ", b.Alone)} with another" : "");
            }
        }

        private static string FaultText(Fault f) => Exploration.Describe(f);

        // The line Python's print of json.dumps writes, so that the three command lines print the same (ADR 0046).
        private static string Spaced(string json) => PythonJson.Write(json, PythonJson.Layout.Spaced);

        private static int CompareSearch(Options options)
        {
            string directory = options.Out ?? "perturb-changes";
            Reports.Claim(directory, "comparison");
            var comparison = Reports.WriteSearchComparison(
                Exploration.Parse(Read(options.Positional[0], Exploration.ByteLimit)),
                Exploration.Parse(Read(options.Path, Exploration.ByteLimit)), directory,
                options.Sarif ? options.Path : null);
            foreach (var line in comparison.Lines()) Console.WriteLine(line);
            Console.WriteLine(Path.Combine(directory, "changes.json"));
            return comparison.ExitCode;
        }

        private static int PlanCampaign(Options options, CancellationToken token)
        {
            var values = options.Values;
            var plan = Campaign.Create(Definition(options.Path).Experiment, options.Tasks, options.Integers["--replicates"],
                new(values["--system"], values["--revision"]), new(values["--dataset"], values["--version"]));
            string path = options.Out!;
            var bytes = plan.ToJson();
            token.ThrowIfCancellationRequested();
            Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(path))!);
            using (var output = File.Open(path, FileMode.CreateNew, FileAccess.Write)) output.Write(bytes);
            Console.WriteLine(path);
            return 0;
        }

        // Resolve every component: resolving only the file misses a link to its enclosing directory.
        private static string ResolvedFile(string path)
        {
            string full = Path.GetFullPath(path);
            string resolved = Path.GetPathRoot(full)!;
            string[] parts = full[resolved.Length..].Split(Path.DirectorySeparatorChar);
            for (int i = 0; i < parts.Length; i++)
            {
                string next = Path.Combine(resolved, parts[i]);
                FileSystemInfo entry = i == parts.Length - 1 ? new FileInfo(next) : new DirectoryInfo(next);
                resolved = entry.ResolveLinkTarget(returnFinalTarget: true)?.FullName ?? next;
            }
            return resolved;
        }

        private static void ClaimCampaign(string directory, IReadOnlyList<string> inputs)
        {
            Reports.Claim(directory, "campaign");
            string output = Path.Combine(directory, "campaign.json");
            if (!Path.Exists(output)) return;
            string target = ResolvedFile(output);
            var comparison = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
            // There is no portable file identity API. Refuse byte-identical copies as well as hard links
            // without relying on advisory file locks. Only hash files that could match a valid input.
            using var existing = File.OpenRead(output);
            byte[]? digest = null;
            foreach (var input in inputs)
            {
                if (string.Equals(ResolvedFile(input), target, comparison))
                    throw new ArgumentException("Write campaign.json to a folder where it replaces no input.");
                using var source = File.OpenRead(input);
                if (source.Length > Run.ByteLimit || source.Length != existing.Length) continue;
                digest ??= SHA256.HashData(existing);
                if (SHA256.HashData(source).AsSpan().SequenceEqual(digest))
                    throw new ArgumentException("Write campaign.json to a folder where it replaces no input.");
            }
        }

        private static int VerifyCampaign(Options options, CancellationToken token)
        {
            string directory = options.Out!;
            ClaimCampaign(directory, options.Positional);
            var plan = Campaign.Parse(Read(options.Positional[0], Campaign.ByteLimit));
            var report = plan.Verify(options.Positional.Skip(1).Select(LoadRun), token);
            string json = report.ToJson();
            token.ThrowIfCancellationRequested();
            ClaimCampaign(directory, options.Positional);
            Reports.Publish(directory, [("campaign.json", json)]);
            Console.WriteLine(report.Assurance.Text());
            if (report.Reasons.Count > 0) Console.WriteLine($"Reasons: {string.Join(", ", report.Reasons)}");
            Console.WriteLine(Path.Combine(directory, "campaign.json"));
            return report.Assurance.ExitCode;
        }

        private static int CompareCampaign(Options options)
        {
            string directory = options.Out ?? "perturb-campaign-comparison";
            Reports.Claim(directory, "comparison");
            string output = Path.Combine(directory, "comparison.json");
            string beforePath = Path.GetFullPath(options.Positional[0]);
            string afterPath = Path.GetFullPath(options.Path);
            if (Path.GetFullPath(output) == beforePath || Path.GetFullPath(output) == afterPath)
                throw new ArgumentException("comparison.json would replace a campaign input.");
            var before = Campaign.ParseReport(Read(options.Positional[0], Campaign.ByteLimit));
            var after = Campaign.ParseReport(Read(options.Path, Campaign.ByteLimit));
            var change = Campaign.Compare(before, after);
            Reports.Publish(directory,
                [("comparison.json", PythonJson.Write(change.ToJson(), PythonJson.Layout.Indented)
                    .Replace("\n", Environment.NewLine, StringComparison.Ordinal))]);
            Console.WriteLine($"{change.Name} campaign comparison {change.Paired.Verdict}");
            Console.WriteLine(output);
            return after.Assurance.ExitCode;
        }

        private static int PoolRecords(Options options)
        {
            var after = options.Positional;
            var before = options.Before ?? [];
            string directory = options.Out ?? "perturb-pool";
            int? bound = options.Integer("--bound"), confidence = options.Integer("--confidence");
            if (after.Count > Pool.MaxRuns || before.Count > Pool.MaxRuns)
                throw new ArgumentException($"Pool 1 to {Pool.MaxRuns} records.", nameof(options));
            if (confidence is not null && bound is null)
                throw new ArgumentException("--confidence needs --bound.", nameof(options));
            if (bound is { } b) _ = Assurance.Evaluate(b, confidence ?? 9500, 0, 0, 0, 0, "passed");
            Reports.Claim(directory, "pool");
            var runs = after.Select(LoadRun).ToArray();
            var earlier = options.Before is null ? null : before.Select(LoadRun).ToArray();
            var pool = bound is { } limit
                ? Reports.WritePool(runs, directory, earlier, limit, confidence ?? 9500)
                : Reports.WritePool(runs, directory, earlier);
            if (earlier is not null)
            {
                Console.WriteLine($"Before: {Spaced(Pool.Compute(earlier).Statistics.ToJson())}");
                Console.WriteLine($"Change: {Spaced(Comparison.Compute(earlier, runs).ToJson())}");
            }
            Console.WriteLine($"{runs[0].Name} {runs[0].Variant} pool of {pool.Runs} runs {pool.Verdict} {Spaced(pool.Statistics.ToJson())}");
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
                string effect = f.Ms is { } ms ? $" {ms} ms" : f.Value is { } value ? $" value {value}"
                    : f.Calls is { } calls ? $" after {calls} calls" : "";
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
                    ("revoke", c.Revoke), ("scope", c.Scope), ("closed", c.Closed), ("arm", c.Arm)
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

        // What init --agent writes into the current folder (ADR 0057).
        private static readonly string[] ScaffoldFiles = ["PerturbHost.csproj", "Program.cs", "ToyAgent.cs"];

        /// <summary>
        /// Write a toy agent on <paramref name="agent"/>'s framework, the console program that explores, accepts, gates
        /// and reproduces it, and its project, refusing before writing any if one exists or if the folder holds C#
        /// sources the project would compile.
        /// </summary>
        private static int Scaffold(string agent)
        {
            byte[] Template(string name)
            {
                using var stream = Resource($"scaffold/{name}");
                using var copy = new MemoryStream();
                stream.CopyTo(copy);
                return copy.ToArray();
            }

            var outputs = new Dictionary<string, byte[]>(StringComparer.Ordinal)
            {
                ["PerturbHost.csproj"] = Encoding.UTF8.GetBytes(Encoding.UTF8.GetString(Template($"{agent}.csproj.tmpl"))
                    .Replace("{version}", Experiment.SdkVersion, StringComparison.Ordinal)),
                ["Program.cs"] = Template("Program.cs.tmpl"),
                ["ToyAgent.cs"] = Template($"{agent}.cs.tmpl"),
            };
            foreach (string name in ScaffoldFiles)
                if (Path.Exists(name))
                    throw new ArgumentException($"{name} exists; run init --agent in another folder.");
            // A project compiles every C# file under its folder.
            var options = new EnumerationOptions { RecurseSubdirectories = true, IgnoreInaccessible = true };
            if (Directory.EnumerateFiles(".", "*.cs", options).Concat(Directory.EnumerateFiles(".", "*.csproj", options))
                .FirstOrDefault() is { } source)
                throw new ArgumentException($"The folder holds {Path.GetRelativePath(".", source)}, which the host " +
                    "project would compile; run init --agent in a new folder.");
            foreach (string name in ScaffoldFiles)
            {
                using (var output = File.Open(name, FileMode.CreateNew, FileAccess.Write)) output.Write(outputs[name]);
                Console.WriteLine($"Created {name}");
            }
            Console.WriteLine("Next: dotnet run -- explore");
            return 0;
        }

        // A definition of a built-in target, read with the custom kinds its host registers, and those kinds' handlers.
        private static (Experiment Experiment, IReadOnlyDictionary<string, FaultHandler> Hosted, byte[] Bytes)
            Definition(string path)
        {
            var bytes = Read(path, Experiment.ByteLimit);
            // Experiment.Parse gives the errors of a file this cannot read.
            string? target = null;
            try
            {
                using var raw = JsonDocument.Parse(bytes.AsMemory(0, Math.Min(bytes.Length, 65536)));
                if (raw.RootElement.ValueKind == JsonValueKind.Object
                    && raw.RootElement.TryGetProperty("target", out var named) && named.ValueKind == JsonValueKind.String)
                    target = named.GetString();
            }
            catch (Exception ex) when (ex is JsonException or InvalidOperationException or ArgumentException) { }
            var hosted = target is null ? new Dictionary<string, FaultHandler>() : ScenarioRegistry.Kinds(target);
            return (Experiment.Parse(bytes, hosted.Keys.ToHashSet(StringComparer.Ordinal)), hosted, bytes);
        }

        private static Run LoadRun(string path) => Run.Parse(Read(path, Run.ByteLimit));

        // perturb migrate (ADR 0083). Every definition is read and migrated before anything is written, so an invalid one
        // leaves every file as it was.
        private static int Migrate(Options options)
        {
            string? output = options.Out;
            if (options.Check && output != null)
                throw new InvalidOperationException("--check writes nothing; leave out --out");
            string source = options.Path;
            bool folder = Directory.Exists(source);
            // Ordinal order of the names, as validate reads a folder.
            var files = folder
                ? Directory.GetFiles(source, "*.json", SearchOption.TopDirectoryOnly)
                    .OrderBy(file => Path.GetFileName(file), CodePoints.Instance).ToArray()
                : [source];
            if (files.Length == 0) throw new FormatException("Provide at least one experiment JSON file.");
            var migrations = new List<(string File, Migration.Result Found, string Text)>();
            foreach (var file in files)
            {
                try
                {
                    var found = Migration.Migrate(Read(file, Experiment.ByteLimit));
                    migrations.Add((file, found, found.Text()));
                }
                catch (Exception ex) when (ex is FormatException or JsonException or ArgumentException)
                {
                    throw new FormatException($"{file}: {(ex is ArgumentException a ? Describe(a) : ex.Message)}", ex);
                }
            }
            bool outdated = false;
            foreach (var (file, found, text) in migrations)
            {
                outdated |= !found.Current;
                if (options.Check)
                    Console.WriteLine(found.Current ? $"Current: {file}" : $"Outdated: {file} ({found.Source})");
                else if (output is null && found.Current)
                    Console.WriteLine($"Current: {file}");
                else
                {
                    string target = output is null ? file
                        : folder || Directory.Exists(output) ? Path.Combine(output, Path.GetFileName(file)) : output;
                    string parent = Path.GetDirectoryName(Path.GetFullPath(target))!;
                    Directory.CreateDirectory(parent);
                    string temporary = Path.Combine(parent, $".{Path.GetFileName(target)}.{Environment.ProcessId}.tmp");
                    try
                    {
                        File.WriteAllText(temporary, text);
                        Reports.Replace(temporary, target);
                    }
                    catch
                    {
                        File.Delete(temporary);
                        throw;
                    }
                    string head = found.Current ? $"Current: {file}, copied" : $"Migrated: {file} ({found.Source})";
                    Console.WriteLine(output is null ? head : $"{head} to {target}");
                }
                foreach (var change in found.Changes) Console.WriteLine($"  {change}");
            }
            return options.Check && outdated ? 1 : 0;
        }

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

    }
}
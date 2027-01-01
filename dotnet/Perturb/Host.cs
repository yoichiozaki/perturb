using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using Perturb.Cli;

namespace Perturb;

/// <summary>
/// Runs an attached agent's harness from the team's own command line (ADR 0057). The team's program passes its
/// harness; nothing is loaded dynamically (ADR 0003):
/// <code>
/// // Program.cs of a console project in the team's repository
/// return await PerturbHost.RunAsync(args, Support.Build, "main");   // variant -> Harness
/// </code>
/// <c>capabilities</c> prints what the harness can fault. <c>explore</c> searches every case, or the <c>--case</c>
/// ones, and writes one folder per case. <c>accept</c> writes a complete search as the baseline. <c>gate</c> searches
/// again, compares each case with the baseline and exits by the comparison: 1 on a new finding. <c>reproduce</c> runs
/// a finding again with its case's prompt. The grammar is the command line's (ADR 0046), and so are the exit codes:
/// 0 passed, 1 violation, 2 invalid input, 3 incomplete.
/// </summary>
public static partial class PerturbHost
{
    /// <summary>The program name in usage and error lines.</summary>
    public const string Prog = "perturb-host";

    /// <summary>How many candidates a progress line reports at a time.</summary>
    public const int Progress = 10;

    // The most a finding's definition holds, as the command line reads one.
    private const int DefinitionLimit = 65536;

    private static readonly string[] Commands = ["capabilities", "explore", "accept", "gate", "reproduce"];

    private static readonly string[] Evidence = ["run.json", "pool.json", "explore.json", "campaign.json"];

    // A finding is named after its case: refund-finding-1 reproduces refund.
    [GeneratedRegex(@"\A(.+)-finding-[0-9]+\z", RegexOptions.CultureInvariant | RegexOptions.Singleline)]
    private static partial Regex FindingName();

    // A variant is a label, as Experiment.ValidateLabel reads one.
    [GeneratedRegex(@"\A[A-Za-z][A-Za-z0-9_.-]{0,63}\z", RegexOptions.CultureInvariant)]
    private static partial Regex Label();

    /// <summary>
    /// Read <paramref name="args"/>, build the harness of the chosen <c>--variant</c> with <paramref name="factory"/>
    /// and run the command; returns the exit code. <paramref name="variants"/> are labels, the first the default.
    /// Text written to a pipe or a file is UTF-8, and the first Ctrl+C during a search stops it at the next operation
    /// and keeps the evidence; the second cancels.
    /// </summary>
    public static async Task<int> RunAsync<TEnv, TAgent>(string[] args, Func<string, Harness<TEnv, TAgent>> factory,
        params string[] variants) where TEnv : notnull where TAgent : notnull
    {
        ArgumentNullException.ThrowIfNull(args);
        if (Console.IsOutputRedirected)
            Console.SetOut(new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true });
        if (Console.IsErrorRedirected)
            Console.SetError(new StreamWriter(Console.OpenStandardError(), new UTF8Encoding(false)) { AutoFlush = true });
        using var cancellation = new CancellationTokenSource();
        int presses = 0;
        bool searching = args is ["explore" or "accept" or "gate", ..];
        void Interrupt(object? sender, ConsoleCancelEventArgs e)
        {
            e.Cancel = true;
            if (Interlocked.Increment(ref presses) == 1 && searching)
                Console.Error.WriteLine($"{Prog}: stopping at the next operation; press Ctrl+C again to cancel");
            else cancellation.Cancel();
        }
        Console.CancelKeyPress += Interrupt;
        try
        {
            return await ExecuteAsync(args, factory, variants, Console.Out, Console.Error,
                () => Volatile.Read(ref presses) > 0, cancellation.Token).ConfigureAwait(false);
        }
        finally
        {
            Console.CancelKeyPress -= Interrupt;
        }
    }

    /// <summary>
    /// Run one command as <see cref="RunAsync"/> does, writing to <paramref name="output"/> and
    /// <paramref name="error"/>; a search also stops once <paramref name="stopRequested"/> returns true.
    /// </summary>
    public static async Task<int> ExecuteAsync<TEnv, TAgent>(IReadOnlyList<string> args,
        Func<string, Harness<TEnv, TAgent>> factory, IReadOnlyList<string> variants, TextWriter output,
        TextWriter error, Func<bool>? stopRequested = null, CancellationToken cancellationToken = default)
        where TEnv : notnull where TAgent : notnull
    {
        ArgumentNullException.ThrowIfNull(args);
        ArgumentNullException.ThrowIfNull(factory);
        ArgumentNullException.ThrowIfNull(variants);
        ArgumentNullException.ThrowIfNull(output);
        ArgumentNullException.ThrowIfNull(error);
        string[] chosen = [.. variants];
        if (chosen.Length == 0) throw new ArgumentException("Give the host's variants, such as \"main\".", nameof(variants));
        foreach (string variant in chosen)
            if (variant is null || !Label().IsMatch(variant))
                throw new ArgumentException($"The variant '{variant}' is not a label: a short ASCII name starting " +
                    "with a letter.", nameof(variants));
        if (chosen.Distinct(StringComparer.Ordinal).Count() != chosen.Length)
            throw new ArgumentException("A variant is named twice.", nameof(variants));
        string usage = Usage(chosen);
        // The parser whose usage error argparse would report.
        string prog = Prog;
        Options options;
        string command;
        try
        {
            if (args.Count == 0) throw new UsageException("the following arguments are required: command");
            command = args[0];
            if (command is "-h" or "--help") throw new HelpException();
            if (!Commands.Contains(command, StringComparer.Ordinal))
                throw new UsageException(
                    $"argument command: invalid choice: '{command}' (choose from {string.Join(", ", Commands)})");
            prog = $"{Prog} {command}";
            options = Arguments.Parse($"host {command}", [.. args.Skip(1)], chosen);
        }
        catch (HelpException)
        {
            output.WriteLine(usage);
            return 0;
        }
        catch (UsageException ex)
        {
            // argparse reports arguments left over after every parser from the top-level one.
            string parser = ex.Message.StartsWith("unrecognized arguments:", StringComparison.Ordinal) ? Prog : prog;
            error.WriteLine(usage);
            error.WriteLine($"{parser}: error: {ex.Message}");
            return 2;
        }
        try
        {
            var harness = factory(options.Variant)
                ?? throw new InvalidOperationException("The factory must return a harness.");
            if (command == "capabilities")
            {
                output.WriteLine(await harness.CapabilitiesAsync(cancellationToken).ConfigureAwait(false));
                return 0;
            }
            if (harness.Cases.Count == 0)
                throw new InvalidOperationException("The harness states no case; state one with Case(name, prompt).");
            return command == "reproduce"
                ? await ReproduceAsync(harness, options, output, cancellationToken).ConfigureAwait(false)
                : await SearchAsync(harness, command, options, output, error, stopRequested, cancellationToken)
                    .ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            error.WriteLine($"{Prog}: cancelled; no record written");
            return 3;
        }
        catch (ArgumentException ex)
        {
            error.WriteLine($"{Prog}: {Describe(ex)}");
            return 2;
        }
        catch (Exception ex) when (ex is FormatException or IOException or UnauthorizedAccessException
            or JsonException or InvalidOperationException or NotSupportedException or HarnessException)
        {
            error.WriteLine($"{Prog}: {ex.Message}");
            return 2;
        }
    }

    private static async Task<int> SearchAsync<TEnv, TAgent>(Harness<TEnv, TAgent> harness, string command,
        Options options, TextWriter output, TextWriter error, Func<bool>? stopRequested,
        CancellationToken cancellationToken) where TEnv : notnull where TAgent : notnull
    {
        Dictionary<string, string> manifest = new(StringComparer.Ordinal);
        foreach (var item in options.Manifest)
        {
            int split = item.IndexOf('=', StringComparison.Ordinal);
            if (split < 0) throw new ArgumentException("Use --manifest KEY=VALUE.", nameof(options));
            manifest[item[..split]] = item[(split + 1)..];
        }
        _ = Runner.Provenance(manifest);
        string[] cases = options.Cases.Count > 0 ? [.. options.Cases.Distinct(StringComparer.Ordinal)]
            : [.. harness.Cases.Keys];
        foreach (string name in cases)
            if (!harness.Cases.ContainsKey(name))
                throw new ArgumentException($"The harness states no case '{name}'; its cases are " +
                    $"{string.Join(", ", harness.Cases.Keys)}.", nameof(options));
        if (options.Resume is not null && cases.Length != 1)
            throw new ArgumentException("Resume needs exactly one selected case; pass one --case with --resume.",
                nameof(options));
        int? minutes = options.Integer("--minutes");
        if (minutes is < 1 or > Harness.MaxMinutes)
            throw new ArgumentException($"--minutes must be from 1 to {Harness.MaxMinutes}.", nameof(options));
        string? baseline = options.Baseline;
        Dictionary<string, Exploration> before = new(StringComparer.Ordinal);
        if (baseline is not null) CheckBaseline(harness, baseline);
        string? directory = null;
        if (command == "gate")
        {
            directory = options.Out ?? "perturb-gate";
            foreach (string name in cases)
            {
                string path = Path.Combine(baseline!, name, "explore.json");
                if (!File.Exists(path))
                    throw new ArgumentException($"The baseline {baseline} has no search of case '{name}'; run accept " +
                        "first.", nameof(options));
                before[name] = Exploration.Parse(Read(path, Exploration.ByteLimit));
            }
            foreach (string name in cases)
            {
                Reports.Claim(Path.Combine(directory, "search", name), "exploration");
                Reports.Claim(Path.Combine(directory, "changes", name), "comparison");
            }
        }
        else if (command == "explore")
        {
            directory = options.Out ?? "perturb-explore";
            foreach (string name in cases) Reports.Claim(Path.Combine(directory, name), "exploration");
        }
        string? stopFile = options.StopFile is { } given ? Path.GetFullPath(given) : null;
        var started = System.Diagnostics.Stopwatch.StartNew();
        void Report(string name, int ran)
        {
            if (ran % Progress != 0) return;
            string left = minutes is { } m
                ? $", {Math.Max(0.0, m - started.Elapsed.TotalMinutes).ToString("0.0", CultureInfo.InvariantCulture)} minutes left"
                : "";
            error.WriteLine($"{Prog}: {name}: {ran} candidates{left}");
            error.Flush();
        }
        var found = await harness.ExploreAsync(null, options.Integer("--budget") ?? 256,
            options.Integer("--depth") ?? 2, null, options.Variant, cases,
            () => stopRequested?.Invoke() == true || (stopFile is not null && Path.Exists(stopFile)), minutes,
            manifest, Report, cancellationToken, options.Integer("--parallel") ?? 1, options.Resume, options.Integer("--work"))
            .ConfigureAwait(false);
        if (command == "explore")
        {
            found.Write(directory!);
            output.WriteLine(found.Summary());
            output.WriteLine(directory);
            return Exit(found.Verdict);
        }
        if (command == "accept")
        {
            if (!found.Complete)
            {
                output.WriteLine(found.Summary());
                output.WriteLine($"Not accepted: the search is not complete, so nothing was written to {baseline}.");
                // A control that failed is a violation; anything else left it short.
                return Exit(found.Control == "violation" ? "violation" : "incomplete");
            }
            found.Write(baseline!);
            output.WriteLine(found.Summary());
            output.WriteLine($"Accepted: {baseline}");
            return 0;
        }
        found.Write(Path.Combine(directory!, "search"));
        List<string> verdicts = [], lines = [];
        foreach (string name in cases)
        {
            var after = found.Cases[name].Exploration!;
            var change = Reports.WriteSearchComparison(before[name], after, Path.Combine(directory!, "changes", name));
            verdicts.Add(change.Verdict);
            lines.AddRange(change.Lines());
        }
        string verdict = verdicts.Contains("violation") ? "violation"
            : verdicts.Contains("incomplete") ? "incomplete" : "passed";
        foreach (string line in lines) output.WriteLine(line);
        output.WriteLine(Path.Combine(directory!, "changes"));
        PublishSummary(harness.Name, options.Variant, verdict, lines);
        return Exit(verdict);
    }

    // A baseline holds one folder per case and no evidence of its own; a folder of a case the harness no longer
    // states is refused, not ignored.
    private static void CheckBaseline<TEnv, TAgent>(Harness<TEnv, TAgent> harness, string baseline)
        where TEnv : notnull where TAgent : notnull
    {
        foreach (string evidence in Evidence)
            if (Path.Exists(Path.Combine(baseline, evidence)))
                throw new ArgumentException($"{baseline} holds {evidence}; a baseline holds one folder per case.",
                    nameof(baseline));
        if (!Directory.Exists(baseline)) return;
        foreach (string folder in Directory.GetDirectories(baseline).Select(Path.GetFileName).OfType<string>()
            .Order(CodePoints.Instance))
            if (File.Exists(Path.Combine(baseline, folder, "explore.json")) && !harness.Cases.ContainsKey(folder))
                throw new ArgumentException($"The baseline holds case '{folder}', which the harness does not state; " +
                    "remove its folder.", nameof(baseline));
    }

    // Add the gate's lines to the job summary of a GitHub Actions step.
    private static void PublishSummary(string name, string variant, string verdict, List<string> lines)
    {
        if (Environment.GetEnvironmentVariable("GITHUB_STEP_SUMMARY") is not { Length: > 0 } target) return;
        string text = string.Join("\n",
            [$"## Perturb gate: {name} {variant}: {verdict}", "", "```text", .. lines, "```", ""]);
        File.AppendAllText(target, text + "\n", new UTF8Encoding(false));
    }

    private static async Task<int> ReproduceAsync<TEnv, TAgent>(Harness<TEnv, TAgent> harness, Options options,
        TextWriter output, CancellationToken cancellationToken) where TEnv : notnull where TAgent : notnull
    {
        string path = options.Path;
        byte[] data;
        using (var file = File.OpenRead(path))
        {
            data = new byte[DefinitionLimit + 1];
            int read = 0, n;
            while (read < data.Length && (n = file.Read(data, read, data.Length - read)) > 0) read += n;
            if (read > DefinitionLimit) throw new ArgumentException($"{path} exceeds {DefinitionLimit / 1024} KiB.",
                nameof(options));
            Array.Resize(ref data, read);
        }
        string? name = null;
        try
        {
            using var document = JsonDocument.Parse(data);
            if (document.RootElement.ValueKind == JsonValueKind.Object
                && document.RootElement.TryGetProperty("name", out var value) && value.ValueKind == JsonValueKind.String)
                name = value.GetString();
        }
        catch (JsonException)
        {
        }
        if (name is not null && !harness.Cases.ContainsKey(name))
            name = FindingName().Match(name) is { Success: true } match ? match.Groups[1].Value : null;
        if (name is null || !harness.Cases.TryGetValue(name, out var prompt))
            throw new ArgumentException($"{path} names no case of this harness; its cases are " +
                $"{string.Join(", ", harness.Cases.Keys)}.", nameof(options));
        string directory = options.Out ?? "perturb-out";
        Reports.Claim(directory, "report");
        var result = await harness.ReproduceAsync(path, prompt, options.Variant, cancellationToken: cancellationToken)
            .ConfigureAwait(false);
        result.Write(directory);
        output.WriteLine(result.Summary());
        output.WriteLine(directory);
        return Exit(result.Verdict);
    }

    private static int Exit(string verdict) => verdict switch { "passed" => 0, "violation" => 1, _ => 3 };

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

    // The commands and their options, as the Python host's parsers state them.
    private static string Usage(IReadOnlyList<string> variants)
    {
        string choice = "[--variant {" + string.Join(",", variants) + "}]";
        string commands = "{" + string.Join(",", Commands) + "}";
        return $"""
            usage: {Prog} [-h] {commands} ...

            Explore, accept, gate and reproduce the cases of an attached agent's harness.
            Options go before or after the path, as --name value or --name=value; -h or
            --help after any command prints this text.

              capabilities           print the tools and the faults that can reach them
              explore                search every case, or the --case ones, and write one
                  [--out DIR]        folder each (default perturb-explore)
              accept --baseline DIR  search and write the complete search as the baseline
              gate --baseline DIR    search, compare each case with the baseline, exit 1 on
                  [--out DIR]        a new finding (default perturb-gate)
              reproduce PATH         run a finding's definition again with its case's prompt
                  [--out DIR]        (default perturb-out)

              every command: {choice}
              explore, accept, gate: [--case NAME] (repeatable) [--depth N] [--budget N] [--work N]
                  [--parallel N] [--minutes M] [--stop-file PATH] [--manifest KEY=VALUE]
              explore, accept: [--resume PATH] with exactly one case

            Exit codes: 0 passed, 1 a rule was violated or the gate found a new finding, 2
            invalid input, 3 evidence incomplete.
            """;
    }
}

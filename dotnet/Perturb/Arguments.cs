using System.Text.RegularExpressions;

namespace Perturb.Cli
{
    /// <summary>A usage error, which the command line reports as argparse does and exits 2.</summary>
    internal sealed class UsageException(string message) : Exception(message);

    /// <summary>-h or --help, met where argparse meets it: the command prints its usage and exits 0.</summary>
    internal sealed class HelpException : Exception;

    /// <summary>
    /// The order of two strings' code points, as Python compares str; a lone surrogate is its own code point, so a name
    /// outside the Basic Multilingual Plane sorts after U+FFFF, not among the surrogates as an ordinal comparison puts it.
    /// </summary>
    internal sealed class CodePoints : IComparer<string>
    {
        public static readonly CodePoints Instance = new();

        public int Compare(string? x, string? y)
        {
            if (x is null || y is null) return x is null ? y is null ? 0 : -1 : 1;
            int i = 0, j = 0;
            while (i < x.Length && j < y.Length)
            {
                int a = char.IsSurrogatePair(x, i) ? char.ConvertToUtf32(x, i) : x[i];
                int b = char.IsSurrogatePair(y, j) ? char.ConvertToUtf32(y, j) : y[j];
                if (a != b) return a < b ? -1 : 1;
                i += a > 0xFFFF ? 2 : 1;
                j += b > 0xFFFF ? 2 : 1;
            }
            return (x.Length - i).CompareTo(y.Length - j);
        }
    }

    /// <summary>A command's arguments: its positional paths and the value of each option it was given.</summary>
    internal sealed record Options(IReadOnlyList<string> Positional, IReadOnlyList<string>? Before, string Variant,
        bool DryRun, string? StopFile, IReadOnlyList<string> Manifest, IReadOnlyDictionary<string, int> Integers,
        string? Out, IReadOnlyList<string> Alone)
    {
        /// <summary>The last positional argument: the definition, record or later exploration.</summary>
        public string Path => Positional.Count == 0 ? "" : Positional[^1];

        /// <summary>A host's <c>--case</c> names, in the order given.</summary>
        public IReadOnlyList<string> Cases { get; init; } = [];

        /// <summary>A host's <c>--baseline</c> folder.</summary>
        public string? Baseline { get; init; }

        /// <summary>The scaffold <c>init --agent</c> writes.</summary>
        public string? Agent { get; init; }

        /// <summary>The cut exploration <c>--resume</c> continues, in <c>explore</c> or a host's <c>explore</c> or <c>accept</c>.</summary>
        public string? Resume { get; init; }

        public IReadOnlyList<string> Tasks { get; init; } = [];

        public IReadOnlyDictionary<string, string> Values { get; init; } = new Dictionary<string, string>();

        public string? Model { get; init; }

        /// <summary>Whether <c>--sarif</c> asked for a SARIF log located at <see cref="Path"/>.</summary>
        public bool Sarif { get; init; }

        /// <summary>Whether <c>migrate --check</c> asked to write nothing and exit 1 when a definition would change.</summary>
        public bool Check { get; init; }

        public int? Integer(string name) => Integers.TryGetValue(name, out int value) ? value : null;
    }

    /// <summary>
    /// The grammar of the Python command line's argparse parsers, which the TypeScript command line reads too
    /// (ADR 0046): options before or after the paths, <c>--name value</c> or <c>--name=value</c>, a repeated option
    /// refused, <c>--</c> ending the options. Each option's value is checked when the option is read, so an invalid
    /// value before <c>-h</c> or <c>--help</c> is an error and one after it is not; arguments argparse does not know
    /// are reported at the end.
    /// </summary>
    internal static partial class Arguments
    {
        // What a host's explore, accept and gate read; declared before the table that uses it.
        private static readonly string[] Searching =
            ["--variant", "--case", "--depth", "--budget", "--work", "--parallel", "--minutes", "--stop-file", "--manifest"];

        private static readonly Dictionary<string, string[]> Allowed = new(StringComparer.Ordinal)
        {
            ["init"] = ["--agent"],
            ["validate"] = [],
            ["replay"] = [],
            ["distill"] = ["--trial", "--out", "--model"],
            ["verify-search"] = [],
            ["report"] = ["--out", "--sarif"],
            ["compare"] = ["--out", "--sarif"],
            ["compare-campaign"] = ["--out"],
            ["compare-search"] = ["--out", "--sarif"],
            ["pool"] = ["--before", "--out", "--bound", "--confidence"],
            ["plan-campaign"] = ["--task", "--replicates", "--system", "--revision", "--dataset", "--version", "--out"],
            ["verify-campaign"] = ["--out"],
            ["run"] = ["--variant", "--dry-run", "--stop-file", "--manifest", "--seed", "--out", "--sarif"],
            ["explore"] = ["--variant", "--depth", "--budget", "--work", "--parallel", "--resume", "--out", "--stop-file",
                "--manifest", "--alone", "--sarif"],
            ["semantic run"] = ["--variant", "--out", "--stop-file"],
            ["semantic explore"] = ["--variant", "--out", "--stop-file", "--budget"],
            ["semantic verify"] = [],
            ["semantic verify-search"] = [],
            ["migrate"] = ["--check", "--out"],
            // The commands of a team's own host (ADR 0057).
            ["host capabilities"] = ["--variant"],
            ["host explore"] = [.. Searching, "--resume", "--out"],
            ["host accept"] = [.. Searching, "--resume", "--baseline"],
            // A gate judges arms of the current agent, which a saved search cannot prove, so it takes no --resume.
            ["host gate"] = [.. Searching, "--baseline", "--out"],
            ["host reproduce"] = ["--variant", "--out"],
        };

        // The scaffolds the .NET command line writes.
        internal static readonly string[] Agents = ["plain", "extensions-ai"];

        private static readonly string[] IntegerOptions = ["--seed", "--depth", "--budget", "--work", "--parallel", "--bound",
            "--confidence", "--minutes", "--replicates", "--trial"];

        // A negative number, which argparse reads as a value rather than an option (Python 3.11 to 3.13).
        [GeneratedRegex(@"\A(?:-[0-9]+|-[0-9]*\.[0-9]+)\z", RegexOptions.CultureInvariant)]
        private static partial Regex Negative();

        // An optional minus sign and ASCII digits, as the Python command line's integer type accepts.
        [GeneratedRegex(@"\A-?[0-9]+\z", RegexOptions.CultureInvariant)]
        private static partial Regex Whole();

        // Space, tab, line feed, vertical tab, form feed and carriage return: what a blank --stop-file holds.
        [GeneratedRegex(@"\A[ \t\n\v\f\r]*\z", RegexOptions.CultureInvariant)]
        private static partial Regex Blank();

        /// <summary>Whether argparse reads <paramref name="arg"/> as a value rather than as an option.</summary>
        private static bool Value(string? arg) => arg is not null
            && (!arg.StartsWith('-') || arg == "-" || Negative().IsMatch(arg) || arg.Contains(' '));

        /// <summary>The commands and semantic actions this grammar reads.</summary>
        public static bool Knows(string command) => Allowed.ContainsKey(command);

        /// <param name="variants">A host's variants, the first the default, which its <c>--variant</c> chooses from.</param>
        /// <exception cref="UsageException">The arguments do not fit the command's grammar.</exception>
        /// <exception cref="HelpException">-h or --help came before any error argparse reports at once.</exception>
        public static Options Parse(string command, IReadOnlyList<string> args, IReadOnlyList<string>? variants = null)
        {
            var known = Allowed[command];
            var values = new Dictionary<string, string>(StringComparer.Ordinal);
            var integers = new Dictionary<string, int>(StringComparer.Ordinal);
            var manifest = new List<string>();
            var alone = new List<string>();
            var cases = new List<string>();
            var tasks = new List<string>();
            List<string>? before = null;
            // Options argparse does not know, with the place each had, for the message at the end.
            var unknown = new List<(int At, string Arg)>();
            // Each run of positional arguments between options, with the place of each.
            var chunks = new List<List<(int At, string Arg)>> { new() };
            // The run that the first `--` joins, and its place there: every later argument is positional.
            (List<(int At, string Arg)> Chunk, int At)? dashes = null;
            for (int i = 0; i < args.Count; i++)
            {
                string arg = args[i];
                if (arg == "--")
                {
                    var chunk = chunks[^1];
                    dashes = (chunk, chunk.Count);
                    for (int k = i; k < args.Count; k++) chunk.Add((k, args[k]));
                    break;
                }
                if (arg is "-h" or "--help") throw new HelpException();
                if (Value(arg))
                {
                    chunks[^1].Add((i, arg));
                    continue;
                }
                chunks.Add([]);
                int equals = arg.IndexOf('=', StringComparison.Ordinal);
                string name = equals < 0 ? arg : arg[..equals];
                if (!known.Contains(name, StringComparer.Ordinal))
                {
                    unknown.Add((i, arg));
                    continue;
                }
                if (name is "--dry-run" or "--sarif" or "--check")
                {
                    if (equals >= 0)
                        throw new UsageException($"argument {name}: ignored explicit argument '{arg[(equals + 1)..]}'");
                    if (!values.TryAdd(name, "")) throw new UsageException($"option {name} specified more than once");
                    continue;
                }
                if (name == "--before")
                {
                    // One or more records, up to the next option.
                    if (before is not null) throw new UsageException("option --before specified more than once");
                    before = equals >= 0 ? [arg[(equals + 1)..]] : [];
                    while (equals < 0 && i + 1 < args.Count && Value(args[i + 1])) before.Add(args[++i]);
                    if (before.Count == 0) throw new UsageException("argument --before: expected at least one argument");
                    continue;
                }
                string text;
                if (equals >= 0) text = arg[(equals + 1)..];
                else
                {
                    if (i + 1 >= args.Count || !Value(args[i + 1]))
                        throw new UsageException($"argument {name}: expected one argument");
                    text = args[++i];
                }
                if (IntegerOptions.Contains(name, StringComparer.Ordinal) && !Whole().IsMatch(text))
                    throw new UsageException($"argument {name}: invalid integer: '{text}'");
                if (name == "--variant" && variants is not null && !variants.Contains(text, StringComparer.Ordinal))
                    throw new UsageException(
                        $"argument --variant: invalid choice: '{text}' (choose from {string.Join(", ", variants)})");
                if (name == "--variant" && variants is null && text is not ("fixed" or "broken"))
                {
                    // Each parser lists its choices in the order it declares them.
                    string choices = command.StartsWith("semantic ", StringComparison.Ordinal) ? "broken, fixed" : "fixed, broken";
                    throw new UsageException($"argument --variant: invalid choice: '{text}' (choose from {choices})");
                }
                if (name == "--agent" && !Agents.Contains(text, StringComparer.Ordinal))
                    throw new UsageException(
                        $"argument --agent: invalid choice: '{text}' (choose from {string.Join(", ", Agents)})");
                if (name == "--stop-file" && Blank().IsMatch(text))
                    throw new UsageException("argument --stop-file: an empty path names no file");
                if (name is "--manifest" or "--alone" or "--case" or "--task")
                {
                    (name == "--manifest" ? manifest : name == "--alone" ? alone : name == "--task" ? tasks : cases).Add(text);
                    continue;
                }
                if (!values.TryAdd(name, text)) throw new UsageException($"option {name} specified more than once");
                if (IntegerOptions.Contains(name, StringComparer.Ordinal)) integers[name] = Number(text);
            }
            var separator = dashes;
            // A run without the first `--`; a later `--` is a value.
            IEnumerable<(int At, string Arg)> Strip(List<(int At, string Arg)> chunk) =>
                separator is not { } s || !ReferenceEquals(s.Chunk, chunk) ? chunk : chunk.Where((_, n) => n != s.At);
            var groups = chunks.Where(chunk => chunk.Count > 0).ToList();
            // What argparse leaves over, in the order of the arguments.
            void Left(IEnumerable<(int At, string Arg)> extra)
            {
                var all = unknown.Concat(extra).OrderBy(x => x.At).ToList();
                if (all.Count > 0)
                    throw new UsageException($"unrecognized arguments: {string.Join(' ', all.Select(x => x.Arg))}");
            }
            List<string> positional;
            if (command is "pool" or "verify-campaign")
            {
                // The records are the first run of positional arguments, which a `--` and everything after it join;
                // argparse leaves a later run unrecognized, its `--` included.
                var records = groups.Count == 0 ? [] : Strip(groups[0]).ToList();
                int consumed = 1;
                if (command == "verify-campaign" && records.Count == 1 && groups.Count > 1)
                {
                    records.AddRange(Strip(groups[1]));
                    consumed++;
                }
                string[] required = command == "pool" ? ["RECORD"] : ["PLAN", "RECORD"];
                string[] missing = [.. required[Math.Min(records.Count, required.Length)..],
                    .. command == "verify-campaign" && !values.ContainsKey("--out") ? ["--out"] : Array.Empty<string>()];
                if (missing.Length > 0)
                    throw new UsageException($"the following arguments are required: {string.Join(", ", missing)}");
                Left(groups.Skip(consumed).SelectMany(g => g));
                positional = [.. records.Select(x => x.Arg)];
            }
            else
            {
                string[] names = command is "init" or "host capabilities" or "host explore" or "host accept" or "host gate"
                    ? [] : command is "compare" or "compare-search" or "compare-campaign" ? ["before", "path"]
                    : command == "plan-campaign" ? ["DEFINITION"] : ["path"];
                var all = groups.SelectMany(Strip).ToList();
                // argparse names the missing positional arguments, then the required options, in one message.
                string[] missing = [.. names[Math.Min(all.Count, names.Length)..],
                    .. command == "plan-campaign" ? known.Where(k => k == "--task" ? tasks.Count == 0 : !values.ContainsKey(k)) : [],
                    .. command == "distill" ? new[] { "--trial", "--out" }.Where(n => !values.ContainsKey(n)) : [],
                    .. known.Contains("--baseline") && !values.ContainsKey("--baseline") ? ["--baseline"] : Array.Empty<string>()];
                if (missing.Length > 0)
                    throw new UsageException($"the following arguments are required: {string.Join(", ", missing)}");
                Left(all.Skip(names.Length));
                positional = [.. all.Select(x => x.Arg)];
            }
            return new Options(positional, before,
                values.GetValueOrDefault("--variant", variants is { Count: > 0 } ? variants[0] : "fixed"),
                values.ContainsKey("--dry-run"), values.GetValueOrDefault("--stop-file"), manifest, integers,
                values.GetValueOrDefault("--out"), alone)
            {
                Cases = cases,
                Tasks = tasks,
                Values = values,
                Baseline = values.GetValueOrDefault("--baseline"),
                Agent = values.GetValueOrDefault("--agent"),
                Resume = values.GetValueOrDefault("--resume"),
                Model = values.GetValueOrDefault("--model"),
                Sarif = values.ContainsKey("--sarif"),
                Check = values.ContainsKey("--check"),
            };
        }

        /// <summary>
        /// The value of an integer option; one beyond <see cref="int"/> becomes its nearest bound, which every range of
        /// the command line refuses, as Python refuses the larger integer it reads.
        /// </summary>
        private static int Number(string text) =>
            long.TryParse(text, System.Globalization.NumberStyles.AllowLeadingSign,
                System.Globalization.CultureInfo.InvariantCulture, out long value)
                ? (int)Math.Clamp(value, int.MinValue, int.MaxValue)
                : text.StartsWith('-') ? int.MinValue : int.MaxValue;
    }
}

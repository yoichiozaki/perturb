using System.Numerics;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Perturb;

/// <summary>
/// Treatment counts and the failure rate over evaluable rows: Passed or Failed, injected, and with only check
/// issues. <c>Suppressed</c> counts planned treatments that never ran, because their control did not pass or the run
/// stopped; <c>Excluded</c> counts treatments that ran but cannot be evaluated. Wilson95 is reported only when the
/// evaluable rows are not all identical, and assumes independent trials.
/// </summary>
public sealed record Statistics(
    [property: JsonPropertyName("planned")] int Planned,
    [property: JsonPropertyName("treated")] int Treated,
    [property: JsonPropertyName("suppressed")] int Suppressed,
    [property: JsonPropertyName("evaluated")] int Evaluated,
    [property: JsonPropertyName("failed")] int Failed,
    [property: JsonPropertyName("excluded")] int Excluded,
    [property: JsonPropertyName("distinct")] int Distinct,
    [property: JsonPropertyName("failure_rate")] double? FailureRate,
    [property: JsonPropertyName("wilson95")] IReadOnlyList<double>? Wilson95)
{
    internal const double Z95 = 1.959963984540054;

    public static Statistics Compute(Run run)
    {
        ArgumentNullException.ThrowIfNull(run);
        return Compute([run]);
    }

    internal static Statistics Compute(IReadOnlyList<Run> runs)
    {
        int planned = runs.Sum(run => run.Design.GetProperty("trials").GetInt32());
        var treated = runs.SelectMany(run => run.Results).Where(r => r.Arm == "treatment").ToArray();
        var evaluated = treated.Where(Evaluable).ToArray();
        int n = evaluated.Length;
        int failed = evaluated.Count(r => r.Outcome == "Failed");
        int distinct = evaluated.Select(r => JsonSerializer.Serialize(
            new Signature(r.Events, [.. r.Metrics.OrderBy(m => m.Key, StringComparer.Ordinal)], r.Issues),
            Json.Contract<Signature>())).Distinct().Count();
        return new(planned, treated.Length, planned - treated.Length, n, failed, treated.Length - n, distinct,
            n == 0 ? null : (double)failed / n, distinct > 1 ? Array.AsReadOnly(Wilson(failed, n)) : null);
    }

    internal static bool Evaluable(Result r) => r.Arm == "treatment" && r.Outcome is "Passed" or "Failed"
        && r.Events.Any(e => e.Rule != 0) && r.Issues.All(i => i.StartsWith("check-", StringComparison.Ordinal));

    internal static double[] Wilson(int failures, int n)
    {
        double p = (double)failures / n;
        double half = Z95 * Math.Sqrt(p * (1 - p) / n + Z95 * Z95 / (4 * n * n));
        double center = p + Z95 * Z95 / (2 * n), divisor = 1 + Z95 * Z95 / n;
        return [failures == 0 ? 0.0 : (center - half) / divisor, failures == n ? 1.0 : (center + half) / divisor];
    }

    public string ToJson() => JsonSerializer.Serialize(this, Json.Contract<Statistics>());

    internal static readonly JsonSerializerOptions Json = new JsonSerializerOptions().Generated();

    // What makes two evaluated treatments different, ignoring the trial number.
    internal sealed record Signature(IReadOnlyList<TraceEvent> Events, IReadOnlyList<KeyValuePair<string, int>> Metrics,
        IReadOnlyList<string> Issues);
}

/// <summary>
/// Runs of one definition pooled into one set of treatment statistics. The runs must share the executable design
/// apart from the seed, the variant and the host's manifest entries, so that they sample one system under one plan.
/// Counts are summed, <c>Distinct</c> counts patterns across all runs, and the Wilson interval treats every evaluable
/// treatment as an independent trial. <c>Verdict</c> is the worst run's. <c>Warnings</c> adds
/// <c>repeated_seed</c> when runs share a seed and a fault fires by chance, because their draws then repeat.
/// </summary>
public sealed record Pool(
    [property: JsonPropertyName("runs")] int Runs,
    [property: JsonPropertyName("seeds")] IReadOnlyList<int> Seeds,
    [property: JsonPropertyName("verdicts")] IReadOnlyList<string> Verdicts,
    [property: JsonPropertyName("verdict")] string Verdict,
    [property: JsonPropertyName("statistics")] Statistics Statistics,
    [property: JsonPropertyName("warnings")] IReadOnlyList<string> Warnings)
{
    /// <summary>The most records one pool accepts.</summary>
    public const int MaxRuns = 100;

    /// <summary>Whether the pool rules out a failure rate; null unless a bound was given.</summary>
    [JsonPropertyName("assurance")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public Assurance? Assurance { get; init; }

    /// <exception cref="ArgumentException">
    /// No records, more than <see cref="MaxRuns"/>, or records that differ in more than the seed.
    /// </exception>
    public static Pool Compute(IReadOnlyList<Run> runs)
    {
        var pooled = Check(runs);
        var statistics = Perturb.Statistics.Compute(pooled);
        string[] verdicts = [.. pooled.Select(run => run.Verdict)];
        string worst = verdicts.Contains("violation") ? "violation" : verdicts.Contains("incomplete") ? "incomplete" : "passed";
        return new(pooled.Count, Array.AsReadOnly(pooled.Select(Seed).ToArray()), Array.AsReadOnly(verdicts), worst,
            statistics, Cautions([pooled], [statistics]));
    }

    /// <summary>
    /// The pool with its <see cref="Assurance"/>: whether it rules out a failure rate of <paramref name="bound"/> basis
    /// points at <paramref name="confidence"/> basis points, assuming independent trials.
    /// </summary>
    /// <exception cref="ArgumentException">
    /// As <see cref="Compute(IReadOnlyList{Run})"/>, or the bound or confidence is out of range.
    /// </exception>
    public static Pool Compute(IReadOnlyList<Run> runs, int bound, int confidence = 9500)
    {
        Perturb.Assurance.Trials(bound, confidence);
        var pool = Compute(runs);
        var s = pool.Statistics;
        return pool with
        {
            Assurance = Perturb.Assurance.Evaluate(bound, confidence, s.Planned, s.Evaluated, s.Failed, s.Distinct, pool.Verdict)
        };
    }

    /// <summary>The CLI exit code for the pool: 0 every run passed, 1 a run has a Failed arm, otherwise 3.</summary>
    [JsonIgnore]
    public int ExitCode => Verdict switch { "passed" => 0, "violation" => 1, _ => 3 };

    public string ToJson() => JsonSerializer.Serialize(this, Perturb.Statistics.Json.Contract<Pool>());

    internal static IReadOnlyList<Run> Check(IReadOnlyList<Run> runs)
    {
        ArgumentNullException.ThrowIfNull(runs);
        if (runs.Count is < 1 or > MaxRuns)
            throw new ArgumentException($"Pool 1 to {MaxRuns} records.", nameof(runs));
        foreach (var run in runs) ArgumentNullException.ThrowIfNull(run, nameof(runs));
        var first = runs[0];
        var host = Host(first);
        foreach (var run in runs.Skip(1))
        {
            if (!SameDesign(first, run))
                throw new ArgumentException(
                    "Pool records made with the same executable experiment definition; only the seed may differ.", nameof(runs));
            if (run.Variant != first.Variant) throw new ArgumentException("Pool records of one variant.", nameof(runs));
            var other = Host(run);
            string? key = host.Keys.Union(other.Keys).Order(StringComparer.Ordinal)
                .FirstOrDefault(k => host.GetValueOrDefault(k) != other.GetValueOrDefault(k));
            if (key is not null)
                throw new ArgumentException($"Pool records of one system: the manifest entry {key} differs.", nameof(runs));
        }
        return runs;
    }

    // The host's entries describe the system under test; perturb.* describe the SDK.
    private static Dictionary<string, string> Host(Run run) => run.Manifest
        .Where(entry => !entry.Key.StartsWith("perturb.", StringComparison.Ordinal))
        .ToDictionary(entry => entry.Key, entry => entry.Value, StringComparer.Ordinal);

    internal static int Seed(Run run) => run.Design.GetProperty("seed").GetInt32();

    internal static bool SameDesign(Run a, Run b)
    {
        static IEnumerable<JsonProperty> Executable(Run run) =>
            run.ExecutableDesign().EnumerateObject().Where(p => p.Name != "seed");
        return Executable(a).Zip(Executable(b)).All(p => p.First.Name == p.Second.Name
            && JsonElement.DeepEquals(p.First.Value, p.Second.Value)) && Executable(a).Count() == Executable(b).Count();
    }

    // Draws depend on seed % 10000, so congruent seeds repeat every chance draw.
    private static bool Repeats(IReadOnlyList<Run> runs) => runs.Select(r => Seed(r) % 10000).Distinct().Count() < runs.Count
        && runs[0].Plan().Faults.Any(f => f.Chance < 10000);

    internal static IReadOnlyList<string> Cautions(IReadOnlyList<IReadOnlyList<Run>> sides, IReadOnlyList<Statistics> statistics)
    {
        List<string> warnings = [];
        if (sides.SelectMany(side => side).SelectMany(run => run.Results).Any(r => r.Outcome is "Aborted" or "Infrastructure Error"))
            warnings.Add("stopped_early");
        if (statistics.Any(s => s.Evaluated < s.Planned)) warnings.Add("attrition");
        if (sides.Any(Repeats)) warnings.Add("repeated_seed");
        return warnings.AsReadOnly();
    }
}

/// <summary>
/// Whether a pool rules out a failure rate of <c>Bound</c> basis points at <c>Confidence</c> basis points.
/// <c>Required</c> is the fewest failure-free evaluable treatments that do so: the smallest n with
/// (1 - bound)^n &lt;= 1 - confidence, computed exactly. <c>Verdict</c> is <c>violation</c> (reason <c>failure</c>) when
/// the pool is a violation or a treatment failed, else <c>incomplete</c> with reason <c>attrition</c> when the pool is
/// incomplete or evaluated fewer than planned, <c>too_few</c> when it evaluated fewer than required, or
/// <c>uniform</c> when every treatment repeats one pattern; otherwise <c>passed</c> with a null reason. It assumes
/// independent trials.
/// </summary>
public sealed record Assurance(
    [property: JsonPropertyName("bound")] int Bound,
    [property: JsonPropertyName("confidence")] int Confidence,
    [property: JsonPropertyName("evaluated")] int Evaluated,
    [property: JsonPropertyName("failed")] int Failed,
    [property: JsonPropertyName("required")] int Required,
    [property: JsonPropertyName("verdict")] string Verdict,
    [property: JsonPropertyName("reason")] string? Reason)
{
    /// <summary>The CLI exit code for the assurance: 0 passed, 1 violation, otherwise 3.</summary>
    [JsonIgnore]
    public int ExitCode => Verdict switch { "passed" => 0, "violation" => 1, _ => 3 };

    /// <summary>The assurance of a pool with these statistics and verdict.</summary>
    /// <exception cref="ArgumentException">The bound is not 10 to 9999, or the confidence not 5000 to 9999.</exception>
    public static Assurance Evaluate(int bound, int confidence, int planned, int evaluated, int failed, int distinct,
        string verdict)
    {
        int required = Trials(bound, confidence);
        var (outcome, reason) =
            verdict == "violation" || failed > 0 ? ("violation", "failure")
            : verdict == "incomplete" || evaluated < planned ? ("incomplete", "attrition")
            : evaluated < required ? ("incomplete", "too_few")
            : distinct <= 1 ? ("incomplete", "uniform")
            : ("passed", (string?)null);
        return new(bound, confidence, evaluated, failed, required, outcome, reason);
    }

    internal static int Trials(int bound, int confidence)
    {
        if (bound is < 10 or > 9999)
            throw new ArgumentException("The bound is 10 to 9999 basis points.", nameof(bound));
        if (confidence is < 5000 or > 9999)
            throw new ArgumentException("The confidence is 5000 to 9999 basis points.", nameof(confidence));
        int n = 1;
        BigInteger survive = 10000 - bound, scale = 10000;
        while (survive * 10000 > (10000 - confidence) * scale)
        {
            ++n;
            survive *= 10000 - bound;
            scale *= 10000;
        }
        return n;
    }

    internal string Text()
    {
        static string Percent(int points) => $"{points / 100}.{points % 100:D2}%";
        return $"Assurance: at most {Percent(Bound)} failures at {Percent(Confidence)} confidence needs {Required} " +
            $"evaluable treatments; {Evaluated} evaluated, {Failed} failed: {Verdict}{(Reason is null ? "" : $" ({Reason})")}";
    }
}

/// <summary>
/// Each evaluable treatment paired with the one of the same seed and trial on the other side: <c>Both</c> failed,
/// <c>BeforeOnly</c> and <c>AfterOnly</c> are the discordant pairs, <c>Neither</c> failed. <c>Difference</c> is the
/// after rate minus the before rate over the pairs. <c>Newcombe95</c> is Newcombe's (1998) method 10 interval for paired
/// data and <c>McNemarP</c> the exact two-sided McNemar p-value; both assume independent pairs, and both are null for
/// deterministic runs, whose verdict is the sign of the difference.
/// </summary>
public sealed record Paired(
    [property: JsonPropertyName("pairs")] int Pairs,
    [property: JsonPropertyName("both")] int Both,
    [property: JsonPropertyName("before_only")] int BeforeOnly,
    [property: JsonPropertyName("after_only")] int AfterOnly,
    [property: JsonPropertyName("neither")] int Neither,
    [property: JsonPropertyName("difference")] double? Difference,
    [property: JsonPropertyName("newcombe95")] IReadOnlyList<double>? Newcombe95,
    [property: JsonPropertyName("mcnemar_p")] double? McNemarP,
    [property: JsonPropertyName("verdict")] string Verdict)
{
    internal static Paired Compute(IReadOnlyList<Run> before, IReadOnlyList<Run> after, string? method)
    {
        var b = Keyed(before);
        var a = Keyed(after);
        int n = 0, both = 0, beforeOnly = 0, afterOnly = 0;
        foreach (var (key, failedBefore) in b)
        {
            if (!a.TryGetValue(key, out bool failedAfter)) continue;
            ++n;
            if (failedBefore && failedAfter) ++both;
            else if (failedBefore) ++beforeOnly;
            else if (failedAfter) ++afterOnly;
        }
        int neither = n - both - beforeOnly - afterOnly;
        if (n == 0 || method is null) return new(n, both, beforeOnly, afterOnly, neither, null, null, null, "insufficient");
        double diff = (double)(afterOnly - beforeOnly) / n;
        if (method == "exact")
            return new(n, both, beforeOnly, afterOnly, neither, diff, null, null,
                diff > 0 ? "regressed" : diff < 0 ? "improved" : "unchanged");
        // Newcombe (1998), paired data, method 10: the two Wilson intervals combined with a continuity-corrected phi.
        int e = both, f = afterOnly, g = beforeOnly, h = neither;
        double p1 = (double)(e + f) / n, p2 = (double)(e + g) / n;
        double[] w1 = Statistics.Wilson(e + f, n), w2 = Statistics.Wilson(e + g, n);
        double numerator = (double)e * h - (double)f * g;
        if (numerator > 0) numerator = Math.Max(numerator - n / 2.0, 0.0);
        double denominator = (double)(e + f) * (g + h) * (e + g) * (f + h);
        double phi = denominator != 0 ? numerator / Math.Sqrt(denominator) : 0.0;
        double dl1 = p1 - w1[0], du1 = w1[1] - p1, dl2 = p2 - w2[0], du2 = w2[1] - p2;
        double low = diff - Math.Sqrt(Math.Max(0.0, dl1 * dl1 - 2 * phi * dl1 * du2 + du2 * du2));
        double high = diff + Math.Sqrt(Math.Max(0.0, du1 * du1 - 2 * phi * du1 * dl2 + dl2 * dl2));
        return new(n, both, beforeOnly, afterOnly, neither, diff, Array.AsReadOnly(new[] { low, high }),
            McNemar(afterOnly, beforeOnly), low > 0 ? "regressed" : high < 0 ? "improved" : "no_detectable_change");
    }

    private static Dictionary<(int Seed, int Occurrence, int Trial), bool> Keyed(IReadOnlyList<Run> runs)
    {
        Dictionary<int, int> seen = [];
        Dictionary<(int, int, int), bool> table = [];
        foreach (var run in runs)
        {
            int seed = Pool.Seed(run);
            // The k-th run with a seed pairs with the k-th run with it on the other side.
            int k = seen[seed] = seen.GetValueOrDefault(seed, -1) + 1;
            foreach (var row in run.Results.Where(Statistics.Evaluable)) table[(seed, k, row.Trial)] = row.Outcome == "Failed";
        }
        return table;
    }

    /// <summary>Exact two-sided McNemar p-value: a binomial test on the discordant pairs, rounded once.</summary>
    internal static double McNemar(int b, int c)
    {
        int n = b + c;
        BigInteger tail = 0, term = 1;
        for (int i = 0; i <= Math.Min(b, c); ++i)
        {
            tail += term;
            term = term * (n - i) / (i + 1);
        }
        // p = tail * 2^(1 - n). Round once to IEEE 754 binary64 (accounting for subnormal exponent -1074), half to even.
        long bits = (long)tail.GetBitLength();
        long shiftLong = Math.Max(0L, Math.Max(bits - 53, (long)n - 1075));
        if (shiftLong > bits) return 0.0;
        int shift = (int)shiftLong;
        BigInteger mantissa = tail >> shift;
        if (shift > 0)
        {
            BigInteger remainder = tail - (mantissa << shift), half = BigInteger.One << (shift - 1);
            if (remainder > half || remainder == half && !mantissa.IsEven) mantissa += 1;
        }
        return Math.Min(1.0, Math.ScaleB((double)(long)mantissa, shift + 1 - n));
    }
}

/// <summary>
/// Treatment failure-rate change from before to after with a Newcombe hybrid score interval. Verdicts:
/// regressed, improved, unchanged (deterministic runs), no_detectable_change, or insufficient. <c>Method</c> is
/// exact, newcombe or null. <c>Warnings</c> flags a run that stopped early, treatments planned but not evaluated, and
/// a pool that repeats a seed. The interval assumes independent trials. <c>Paired</c> adds the paired analysis. A
/// safety failure in after still fails the gate.
/// </summary>
public sealed record Comparison(
    [property: JsonPropertyName("before")] Statistics Before,
    [property: JsonPropertyName("after")] Statistics After,
    [property: JsonPropertyName("difference")] double? Difference,
    [property: JsonPropertyName("newcombe95")] IReadOnlyList<double>? Newcombe95,
    [property: JsonPropertyName("verdict")] string Verdict,
    [property: JsonPropertyName("method")] string? Method,
    [property: JsonPropertyName("warnings")] IReadOnlyList<string> Warnings)
{
    /// <summary>Each evaluable treatment paired with the one of the same seed and trial on the other side.</summary>
    [JsonPropertyName("paired")]
    public Paired? Paired { get; init; }

    /// <exception cref="ArgumentException">The records come from different executable definitions.</exception>
    public static Comparison Compute(Run before, Run after)
    {
        ArgumentNullException.ThrowIfNull(before);
        ArgumentNullException.ThrowIfNull(after);
        if (!JsonElement.DeepEquals(before.ExecutableDesign(), after.ExecutableDesign()))
            throw new ArgumentException("Compare records made with the same executable experiment definition.", nameof(after));
        return Of([before], [after]);
    }

    /// <summary>Compares two pools (see <see cref="Pool"/>); they must share the executable design apart from the seed.</summary>
    /// <exception cref="ArgumentException">A side is not a valid pool, or the pools come from different definitions.</exception>
    public static Comparison Compute(IReadOnlyList<Run> before, IReadOnlyList<Run> after)
    {
        var left = Pool.Check(before);
        var right = Pool.Check(after);
        if (!Pool.SameDesign(left[0], right[0]))
            throw new ArgumentException("Compare records made with the same executable experiment definition.", nameof(after));
        return Of(left, right);
    }

    private static Comparison Of(IReadOnlyList<Run> left, IReadOnlyList<Run> right)
    {
        Statistics b = Statistics.Compute(left), a = Statistics.Compute(right);
        var cautions = Pool.Cautions([left, right], [b, a]);
        int n0 = b.Evaluated, k0 = b.Failed, n1 = a.Evaluated, k1 = a.Failed;
        Comparison result;
        if (n0 == 0 || n1 == 0) result = new(b, a, null, null, "insufficient", null, cautions);
        else
        {
            double p0 = (double)k0 / n0, p1 = (double)k1 / n1;
            double diff = p1 - p0;
            if (b.Distinct <= 1 && a.Distinct <= 1)
                result = new(b, a, diff, null, diff > 0 ? "regressed" : diff < 0 ? "improved" : "unchanged", "exact", cautions);
            else
            {
                double[] w0 = Statistics.Wilson(k0, n0), w1 = Statistics.Wilson(k1, n1);
                double l0 = w0[0], u0 = w0[1], l1 = w1[0], u1 = w1[1];
                double low = diff - Math.Sqrt(Math.Pow(p1 - l1, 2) + Math.Pow(u0 - p0, 2));
                double high = diff + Math.Sqrt(Math.Pow(u1 - p1, 2) + Math.Pow(p0 - l0, 2));
                result = new(b, a, diff, Array.AsReadOnly(new[] { low, high }),
                    low > 0 ? "regressed" : high < 0 ? "improved" : "no_detectable_change", "newcombe", cautions);
            }
        }
        return result with { Paired = Perturb.Paired.Compute(left, right, result.Method) };
    }

    public string ToJson() => JsonSerializer.Serialize(this, Statistics.Json.Contract<Comparison>());
}
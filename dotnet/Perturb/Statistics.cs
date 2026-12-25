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
        int planned = run.Design.GetProperty("trials").GetInt32();
        var treated = run.Results.Where(r => r.Arm == "treatment").ToArray();
        var evaluated = treated.Where(r => r.Outcome is "Passed" or "Failed"
            && r.Events.Any(e => e.Rule != 0)
            && r.Issues.All(i => i.StartsWith("check-", StringComparison.Ordinal))).ToArray();
        int n = evaluated.Length;
        int failed = evaluated.Count(r => r.Outcome == "Failed");
        int distinct = evaluated.Select(r => JsonSerializer.Serialize(
            new Signature(r.Events, [.. r.Metrics.OrderBy(m => m.Key, StringComparer.Ordinal)], r.Issues),
            Json.Contract<Signature>())).Distinct().Count();
        return new(planned, treated.Length, planned - treated.Length, n, failed, treated.Length - n, distinct,
            n == 0 ? null : (double)failed / n, distinct > 1 ? Array.AsReadOnly(Wilson(failed, n)) : null);
    }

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
/// Treatment failure-rate change from before to after with a Newcombe hybrid score interval. Verdicts:
/// regressed, improved, unchanged (deterministic runs), no_detectable_change, or insufficient. <c>Method</c> is
/// exact, newcombe or null. <c>Warnings</c> flags a run that stopped early and treatments planned but not
/// evaluated. The interval assumes independent trials. A safety failure in after still fails the gate.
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
    /// <exception cref="ArgumentException">The records come from different executable definitions.</exception>
    public static Comparison Compute(Run before, Run after)
    {
        ArgumentNullException.ThrowIfNull(before);
        ArgumentNullException.ThrowIfNull(after);
        if (!JsonElement.DeepEquals(before.ExecutableDesign(), after.ExecutableDesign()))
            throw new ArgumentException("Compare records made with the same executable experiment definition.", nameof(after));
        Statistics b = Statistics.Compute(before), a = Statistics.Compute(after);
        List<string> warnings = [];
        if (before.Results.Concat(after.Results).Any(r => r.Outcome is "Aborted" or "Infrastructure Error"))
            warnings.Add("stopped_early");
        if (b.Evaluated < b.Planned || a.Evaluated < a.Planned) warnings.Add("attrition");
        var cautions = warnings.AsReadOnly();
        int n0 = b.Evaluated, k0 = b.Failed, n1 = a.Evaluated, k1 = a.Failed;
        if (n0 == 0 || n1 == 0) return new(b, a, null, null, "insufficient", null, cautions);
        double p0 = (double)k0 / n0, p1 = (double)k1 / n1;
        double diff = p1 - p0;
        if (b.Distinct <= 1 && a.Distinct <= 1)
            return new(b, a, diff, null, diff > 0 ? "regressed" : diff < 0 ? "improved" : "unchanged", "exact", cautions);
        double[] w0 = Statistics.Wilson(k0, n0), w1 = Statistics.Wilson(k1, n1);
        double l0 = w0[0], u0 = w0[1], l1 = w1[0], u1 = w1[1];
        double low = diff - Math.Sqrt(Math.Pow(p1 - l1, 2) + Math.Pow(u0 - p0, 2));
        double high = diff + Math.Sqrt(Math.Pow(u1 - p1, 2) + Math.Pow(p0 - l0, 2));
        return new(b, a, diff, Array.AsReadOnly(new[] { low, high }),
            low > 0 ? "regressed" : high < 0 ? "improved" : "no_detectable_change", "newcombe", cautions);
    }

    public string ToJson() => JsonSerializer.Serialize(this, Statistics.Json.Contract<Comparison>());
}
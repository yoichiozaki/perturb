using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Perturb;

public sealed class SemanticSearch
{
    public const int ByteLimit = 2 * SemanticRun.ByteLimit + Experiment.ByteLimit;
    private static readonly string[] Order = ["preserve", "change"];
    internal sealed record Catalog(string ApiVersion, string Profile, string[] Cases, int Trials, int Seed,
        [property: JsonPropertyName("deadline_ms")] int DeadlineMs)
    {
        internal SemanticPlan[] Expand()
        {
            if (ApiVersion != Semantic.Version || Profile != "policy.v1" || Cases.Length > 2 ||
                Cases.Distinct().Count() != Cases.Length || Cases.Except(Order).Any())
                throw new FormatException("Expected distinct policy.v1 transformations.");
            var template = new SemanticPlan(Profile, Order[0], Trials, Seed, DeadlineMs);
            template.Compile();
            return Order.Where(Cases.Contains).Select(c => template with { Case = c }).ToArray();
        }
    }

    internal sealed record Omitted(string Case, string Reason);
    internal sealed record SearchDocument(string ApiVersion, string Variant, int Budget, SemanticPlan[] Plans,
        JsonElement[] Runs, int Eligible, int Attempted, int Observed, int Passed, int Violated, int Unknown,
        Omitted[] Omitted, string Verdict);
    public IReadOnlyList<SemanticRun> Runs { get; }
    public IReadOnlyList<SemanticPlan> Findings { get; }
    public string Verdict { get; }
    private readonly SemanticPlan[] plans;
    private readonly string variant;
    private readonly int budget;
    private readonly int passed;

    private static bool Ended(SemanticRun run) => run.Results[^1].Outcome is "Infrastructure Error" or "Aborted";

    private static bool Observed(SemanticRun run) =>
        run.Results.Count == run.Design.Trials * 2 &&
        Enumerable.Range(0, run.Design.Trials).Select(n => n * 2 + 1)
            .All(i => run.Decisions[i] is [{ Passed: true }, ..] && run.Results[i].Events.Any(e => e.Rule != 0));

    private static void Validate(string variant, int budget)
    {
        if (variant is not ("broken" or "fixed") || budget is < 1 or > 2)
            throw new FormatException("Invalid semantic variant or budget.");
    }

    private SemanticSearch(SemanticPlan[] plans, string variant, int budget, SemanticRun[] runs)
    {
        this.plans = plans;
        this.variant = variant;
        this.budget = budget;
        Runs = Array.AsReadOnly(runs);
        Findings = Array.AsReadOnly(runs.Where(r => Observed(r) && r.Verdict == "violation").Select(r => r.Design).ToArray());
        passed = runs.Count(r => Observed(r) && r.Verdict == "passed");
        Verdict = Findings.Count != 0 ? "violation" : passed > 0 && passed == plans.Length ? "passed" : "incomplete";
    }

    public static async Task<SemanticSearch> ExploreAsync(ReadOnlyMemory<byte> data, string variant = "fixed",
        int budget = 2, Func<bool>? stop = null, CancellationToken cancellationToken = default)
    {
        Validate(variant, budget);
        if (data.Length > Experiment.ByteLimit) throw new FormatException("Semantic catalog exceeds 64 KiB.");
        var plans = Semantic.Decode<Catalog>(data.Span).Expand();
        List<SemanticRun> runs = [];
        foreach (var plan in plans.Take(budget))
        {
            var result = await Semantic.RunAsync(plan, variant, stop: stop, cancellationToken: cancellationToken)
                .ConfigureAwait(false);
            runs.Add(result);
            if (Ended(result)) break;
        }
        return new SemanticSearch(plans, variant, budget, runs.ToArray());
    }

    public string ToJson()
    {
        string reason = Runs.Count > 0 && Ended(Runs[^1]) ? "stopped" : "budget";
        var doc = new SearchDocument(Semantic.Version, variant, budget, plans,
            Runs.Select(r => JsonElement.Parse(r.ToJson())).ToArray(), plans.Length, Runs.Count,
            Runs.Count(Observed), passed, Findings.Count, Runs.Count - passed - Findings.Count,
            plans.Skip(Runs.Count).Select(p => new Omitted(p.Case, reason)).ToArray(), Verdict);
        return JsonSerializer.Serialize(doc, Semantic.Json.Contract<SearchDocument>());
    }

    public static SemanticSearch Parse(ReadOnlySpan<byte> data)
    {
        if (data.Length > ByteLimit || data.Count((byte)'{') > 36100 || data.Count((byte)'[') > 140 ||
            data.Count((byte)',') > 201000) throw new FormatException("Semantic search exceeds structural budget.");
        var doc = Semantic.Decode<SearchDocument>(data);
        Validate(doc.Variant, doc.Budget);
        if (doc.Plans.Length > 2 || doc.Plans.Any(p => p == null) || doc.Runs.Length > Math.Min(doc.Budget, doc.Plans.Length))
            throw new FormatException("Invalid semantic search size.");
        if (doc.Plans is [var first, ..])
        {
            var catalog = new Catalog(Semantic.Version, first.Profile, doc.Plans.Select(p => p.Case).ToArray(),
                first.Trials, first.Seed, first.DeadlineMs);
            if (!catalog.Expand().SequenceEqual(doc.Plans)) throw new FormatException("Inconsistent case catalog.");
        }
        var runs = doc.Runs.Select(r => SemanticRun.Parse(CompactRun(r))).ToArray();
        for (int i = 0; i < runs.Length; i++)
            if (runs[i].Design != doc.Plans[i] || runs[i].Variant != doc.Variant || (i != 0 && Ended(runs[i - 1])))
                throw new FormatException("Search evidence belongs to another case.");
        if (runs.Length < Math.Min(doc.Budget, doc.Plans.Length) && (runs.Length == 0 || !Ended(runs[^1])))
            throw new FormatException("Missing candidate.");
        var result = new SemanticSearch(doc.Plans, doc.Variant, doc.Budget, runs);
        if (!JsonElement.DeepEquals(JsonElement.Parse(data), JsonElement.Parse(result.ToJson())))
            throw new FormatException("Invalid semantic search report.");
        return result;
    }

    private static byte[] CompactRun(JsonElement run)
    {
        using var buffer = new MemoryStream();
        using (var writer = new Utf8JsonWriter(buffer, new JsonWriterOptions { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping }))
            run.WriteTo(writer);
        var text = Encoding.UTF8.GetString(buffer.ToArray());
        var ascii = new StringBuilder(text.Length);
        foreach (char c in text)
            if (c > '~') ascii.Append("\\u").Append(((int)c).ToString("x4", System.Globalization.CultureInfo.InvariantCulture));
            else ascii.Append(c);
        return Encoding.UTF8.GetBytes(ascii.ToString());
    }
}

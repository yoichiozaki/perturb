using System.Text.Json;
using Xunit;

namespace Perturb.Tests;

/// <summary>Pooled runs and paired comparisons (roadmap 1.2).</summary>
public sealed class StatisticsTests : IDisposable
{
    private readonly string root = Directory.CreateTempSubdirectory("perturb-stats-").FullName;

    public void Dispose() => Directory.Delete(root, recursive: true);

    private static JsonElement Design(int trials, int seed = 0, int limit = 1, int chance = 10000) => Experiment.Create(
        "demo", "demo", "redacted", [new Fault("post", "response_loss", Chance: chance)], [new Check("max", "count", limit)],
        trials, seed).Definition();

    /// <summary>A run whose treatment in trial n fails when n is in <paramref name="failures"/>.</summary>
    private static Run Record(IEnumerable<int> failures, int trials, int seed = 0, string variant = "x",
        bool varied = true, JsonElement? design = null)
    {
        var failed = failures.ToHashSet();
        var rows = Enumerable.Range(1, trials).SelectMany(n => new[]
        {
            new Result(n, "control", "Passed", [], new Dictionary<string, int> { ["count"] = 0 }, []),
            new Result(n, "treatment", failed.Contains(n) ? "Failed" : "Passed", failed.Contains(n) ? ["check-1"] : [],
                new Dictionary<string, int> { ["count"] = varied ? n % 7 : 0 },
                [new TraceEvent(1, "inject", "response_loss", "agent", 1)])
        }).ToArray();
        return new(Experiment.Version, "demo", "demo", variant, rows, design ?? Design(trials, seed));
    }

    // Pairs in Newcombe's 2x2 cells: e fail on both sides, f only after, g only before, h on neither.
    private static (Run Before, Run After) Cells(int e, int f, int g, int h)
    {
        int n = e + f + g + h;
        var before = Enumerable.Range(1, e).Concat(Enumerable.Range(e + f + 1, g));
        return (Record(before, n), Record(Enumerable.Range(1, e + f), n));
    }

    // Newcombe (1998), paired data, Table III, method 10. The python suite explains the one row left out.
    [Theory]
    [InlineData(36, 12, 2, 0, 0.0569, 0.3404)]
    [InlineData(20, 12, 2, 16, 0.0562, 0.3292)]
    [InlineData(18, 14, 0, 18, 0.1441, 0.3963)]
    [InlineData(0, 29, 1, 0, 0.6666, 0.9882)]
    [InlineData(0, 30, 0, 0, 0.8395, 1.0)]
    [InlineData(54, 0, 0, 0, -0.0664, 0.0664)]
    [InlineData(53, 0, 0, 1, -0.0729, 0.0729)]
    [InlineData(27, 0, 0, 27, -0.0351, 0.0351)]
    public void PairedIntervalMatchesNewcombeMethod10(int e, int f, int g, int h, double low, double high)
    {
        var (before, after) = Cells(e, f, g, h);
        var paired = Comparison.Compute(before, after).Paired!;
        Assert.Equal((e + f + g + h, e, f, g, h), (paired.Pairs, paired.Both, paired.AfterOnly, paired.BeforeOnly, paired.Neither));
        Assert.Equal((double)(f - g) / (e + f + g + h), paired.Difference!.Value, 1e-12);
        Assert.Equal((low, high), (Math.Round(paired.Newcombe95![0], 4), Math.Round(paired.Newcombe95[1], 4)));
    }

    // The first failures of evaluated treatments fail; a failed control suppresses each later one, so the design stays.
    private static Run Suppressed(int failures, int evaluated, int total) => new(Experiment.Version, "demo", "demo", "x",
        Enumerable.Range(1, total).SelectMany(n => n > evaluated
            ? new[] { new Result(n, "control", "Failed", ["check-1"], new Dictionary<string, int> { ["count"] = 2 }, []) }
            : new[]
            {
                new Result(n, "control", "Passed", [], new Dictionary<string, int> { ["count"] = 0 }, []),
                new Result(n, "treatment", n <= failures ? "Failed" : "Passed", n <= failures ? ["check-1"] : [],
                    new Dictionary<string, int> { ["count"] = n % 7 }, [new TraceEvent(1, "inject", "response_loss", "agent", 1)])
            }).ToArray(), Design(total));

    // The Windows C runtime's pow(x, 2) is not correctly rounded for some of the squares here; with it these limits
    // moved by up to 16 units in the last place.
    [Theory]
    [InlineData(1, 3, 8, 20, 20, -0.42680932993743326, 0.4122751104001815)]
    [InlineData(3, 7, 4, 38, 38, -0.6505112987949018, -0.020657622066037384)]
    public void NewcombeSquaresAreProductsRoundedOnce(int k0, int n0, int k1, int n1, int total, double low, double high)
    {
        var change = Comparison.Compute(Suppressed(k0, n0, total), Suppressed(k1, n1, total));
        Assert.Equal("newcombe", change.Method);
        Assert.Equal([low, high], change.Newcombe95!);
    }

    [Fact]
    public void PairingDetectsAChangeTheUnpairedIntervalCannot()
    {
        var change = Comparison.Compute(Cells(40, 0, 8, 52).Before, Cells(40, 0, 8, 52).After);
        Assert.Equal("no_detectable_change", change.Verdict);
        Assert.Equal("improved", change.Paired!.Verdict);
        Assert.True(change.Paired.Newcombe95![1] < 0);
        Assert.Equal(0.0078125, change.Paired.McNemarP);
        var (before, after) = Cells(36, 12, 2, 0);
        Assert.Equal(212d / 16384, Comparison.Compute(before, after).Paired!.McNemarP);
        (before, after) = Cells(27, 0, 0, 27);
        Assert.Equal(1d, Comparison.Compute(before, after).Paired!.McNemarP);
    }

    [Fact]
    public void DeterministicPairsGiveTheSignWithoutInference()
    {
        var change = Comparison.Compute(Record(Enumerable.Range(1, 10), 10, varied: false), Record([], 10, varied: false));
        Assert.Equal(new Paired(10, 0, 10, 0, 0, -1.0, null, null, "improved"), change.Paired);
        using var json = JsonDocument.Parse(change.ToJson());
        Assert.Equal(JsonValueKind.Null, json.RootElement.GetProperty("paired").GetProperty("mcnemar_p").ValueKind);
        // A failed control suppresses its treatment, so nothing can be paired.
        var suppressed = Record([], 1) with
        {
            Results = [new Result(1, "control", "Failed", ["check-1"], new Dictionary<string, int> { ["count"] = 2 }, [])]
        };
        Assert.Equal("insufficient", Comparison.Compute(suppressed, Record([], 1)).Paired!.Verdict);
    }

    [Fact]
    public void TreatmentsThatDifferOnlyInTheirFactsOrDecisionsAreDistinctPatterns()
    {
        Result Row(int n, Fact[] facts, Decision[] decisions) => new(n, "treatment", "Passed", [],
            new Dictionary<string, int>(), [new TraceEvent(1, "inject", "response_loss", "agent", 1)])
        { Facts = facts, Decisions = decisions };
        Run Of(params Result[] rows) => new(Experiment.V3, "demo", "demo", "x",
            [.. rows.SelectMany(r => new[] { new Result(r.Trial, "control", "Passed", [], new Dictionary<string, int>(), []), r })],
            Design(rows.Length));
        var ok = new Decision(true, "ok");
        Assert.Equal(3, Statistics.Compute(Of(
            Row(1, [new Fact("hold", Subject: 1)], [ok]),
            Row(2, [new Fact("hold", Subject: 2)], [ok]),
            Row(3, [new Fact("hold", Subject: 2)], [new Decision(true, "ok", 1)]))).Distinct);
        // Negative control: the same facts and decisions are one pattern, which states no interval.
        var same = Statistics.Compute(Of(Row(1, [new Fact("hold")], [ok]), Row(2, [new Fact("hold")], [ok])));
        Assert.Equal(1, same.Distinct);
        Assert.Null(same.Wilson95);
    }

    [Fact]
    public void PoolSumsRunsAndBoundsARareFailure()
    {
        var runs = Enumerable.Range(1, 5).Select(seed => Record([], 100, seed)).ToArray();
        var pool = Pool.Compute(runs);
        Assert.Equal((5, "passed", 0), (pool.Runs, pool.Verdict, pool.ExitCode));
        Assert.Equal([1, 2, 3, 4, 5], pool.Seeds);
        Assert.Equal((500, 500, 0), (pool.Statistics.Planned, pool.Statistics.Evaluated, pool.Statistics.Failed));
        // No failure in 500 independent trials bounds the rate below 0.77%.
        double z2 = 1.959963984540054 * 1.959963984540054;
        Assert.Equal(0d, pool.Statistics.Wilson95![0]);
        Assert.Equal(z2 / (500 + z2), pool.Statistics.Wilson95[1], 1e-12);
        Assert.Empty(pool.Warnings);
        runs[2] = Record([7], 100, 3);
        pool = Pool.Compute(runs);
        Assert.Equal(("violation", "violation", 1, 1), (pool.Verdicts[2], pool.Verdict, pool.ExitCode, pool.Statistics.Failed));
    }

    [Fact]
    public void PoolAcceptsOnlySamplesOfOneSystem()
    {
        Run one = Record([], 3, 1), two = Record([], 3, 2);
        Assert.Contains("definition", Assert.Throws<ArgumentException>(
            () => Pool.Compute([one, two with { Design = Design(3, 2, limit: 2) }])).Message);
        Assert.Contains("variant", Assert.Throws<ArgumentException>(() => Pool.Compute([one, two with { Variant = "y" }])).Message);
        Assert.Contains("model", Assert.Throws<ArgumentException>(() => Pool.Compute(
        [
            one with { Manifest = new Dictionary<string, string> { ["model"] = "a" } },
            two with { Manifest = new Dictionary<string, string> { ["model"] = "b" } }
        ])).Message);
        Pool.Compute([one with { Manifest = new Dictionary<string, string> { ["perturb.os"] = "linux" } }, two]);
        Assert.Throws<ArgumentException>(() => Pool.Compute([]));
        Assert.Throws<ArgumentException>(() => Pool.Compute([.. Enumerable.Range(0, 101).Select(s => Record([], 1, s))]));
    }

    [Fact]
    public void ARepeatedSeedIsFlaggedOnlyWhenDrawsRepeat()
    {
        Assert.Empty(Pool.Compute([Record([], 3, 1), Record([], 3, 1)]).Warnings);
        var drawn = Design(3, 1, chance: 5000);
        Assert.Equal(["repeated_seed"], Pool.Compute([Record([], 3, design: drawn), Record([], 3, design: drawn)]).Warnings);
    }

    [Fact]
    public void PooledComparisonPairsBySeed()
    {
        Run[] before = [Record(Enumerable.Range(1, 10), 10, 1), Record(Enumerable.Range(1, 10), 10, 2)];
        Run[] after = [Record([], 10, 2), Record([], 10, 3)];
        var change = Comparison.Compute(before, after);
        Assert.Equal((20, 20, "improved", "newcombe"), (change.Before.Evaluated, change.After.Evaluated, change.Verdict, change.Method));
        Assert.Equal((10, 10, 0), (change.Paired!.Pairs, change.Paired.BeforeOnly, change.Paired.AfterOnly));
        Assert.Throws<ArgumentException>(() => Comparison.Compute(before, [after[0] with { Design = Design(10, 2, limit: 2) }]));
    }

    [Fact]
    public void PoolReportReplacesItsOutputsAndNeverMixesWithARun()
    {
        Run[] runs = [Record([1], 4, 1), Record([1], 4, 2)];
        Reports.WritePool(runs, root, [Record([1, 2], 4, 1), Record([1, 2], 4, 2)]);
        using (var pool = JsonDocument.Parse(File.ReadAllText(Path.Combine(root, "pool.json"))))
            Assert.Equal(2, pool.RootElement.GetProperty("runs").GetInt32());
        using (var change = JsonDocument.Parse(File.ReadAllText(Path.Combine(root, "comparison.json"))))
            Assert.Equal(8, change.RootElement.GetProperty("paired").GetProperty("pairs").GetInt32());
        Reports.WritePool(runs, root);
        Assert.False(File.Exists(Path.Combine(root, "comparison.json")));
        Reports.Write(runs[0], root);
        Assert.False(File.Exists(Path.Combine(root, "pool.json")));
        Assert.Contains("run record", Assert.Throws<ArgumentException>(() => Reports.WritePool(runs, root)).Message);
    }

    [Fact]
    public void SeedModulo10000CollisionWarnsAndSubnormalMcNemarRoundsOnce()
    {
        Run WithChance(int seed)
        {
            var plan = Experiment.Create("stats", "stats", "Seed collision.", [new Fault("op", "fail", Chance: 5000)],
                [new Check("max", "count", 0)], trials: 2, seed: seed);
            var rows = Record([1], 2, seed).Results;
            return new Run(Experiment.Version, plan.Name, plan.Target, "custom", rows, plan.Definition(redact: true));
        }
        Assert.Contains("repeated_seed", Pool.Compute([WithChance(7), WithChance(10007)]).Warnings);
        Assert.DoesNotContain("repeated_seed", Pool.Compute([WithChance(7), WithChance(8)]).Warnings);
        // Nothing coarser than the residue modulo 10,000 repeats the draws.
        Assert.DoesNotContain("repeated_seed", Pool.Compute([WithChance(7), WithChance(1007)]).Warnings);
        // Exact single rounding into binary64 subnormal range for (7, 1078), matching Python Fraction.
        Run[] beforeLarge = [.. Enumerable.Range(0, 11).Select(k =>
            Record(k < 10 ? Enumerable.Range(1, 100) : Enumerable.Range(1, 78), 100, k + 1))];
        Run[] afterLarge = [.. Enumerable.Range(0, 11).Select(k =>
            Record(k == 10 ? Enumerable.Range(79, 7) : Array.Empty<int>(), 100, k + 1))];
        var paired = Comparison.Compute(beforeLarge, afterLarge).Paired!;
        Assert.Equal((1078, 7), (paired.BeforeOnly, paired.AfterOnly));
        long bits = BitConverter.DoubleToInt64Bits(paired.McNemarP!.Value);
        Assert.Equal(0x000133F309C0CE73L, bits);
    }

    private static JsonElement Vectors()
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine(directory.FullName, "conformance", "assurance.json");
            if (File.Exists(path)) return JsonDocument.Parse(File.ReadAllBytes(path)).RootElement.Clone();
        }
        throw new FileNotFoundException("conformance/assurance.json");
    }

    public static TheoryData<string> AssuranceCases() => [.. Vectors().EnumerateArray().Select(c => c.GetProperty("name").GetString()!)];

    [Theory]
    [MemberData(nameof(AssuranceCases))]
    public void AssuranceMatchesTheConformanceVectors(string name)
    {
        var c = Vectors().EnumerateArray().Single(v => v.GetProperty("name").GetString() == name);
        int? Get(string key) => c.GetProperty(key).ValueKind == JsonValueKind.Null ? null : c.GetProperty(key).GetInt32();
        bool repeated = c.TryGetProperty("repeated", out var r) && r.GetBoolean();
        var got = Assurance.Evaluate(Get("bound"), Get("confidence"), Get("planned")!.Value, Get("evaluated")!.Value,
            Get("failed")!.Value, Get("distinct"), c.GetProperty("pool_verdict").GetString()!, repeated);
        Assert.Equal(new Assurance(Get("bound"), Get("confidence"), Get("evaluated")!.Value, Get("failed")!.Value,
            Get("required"), c.GetProperty("verdict").GetString()!, c.GetProperty("reason").GetString()), got);
    }

    [Theory]
    [InlineData(0.0, "0.0")]
    [InlineData(-0.0, "-0.0")]
    [InlineData(1.0, "1.0")]
    [InlineData(123.0, "123.0")]
    [InlineData(0.5, "0.5")]
    [InlineData(0.1, "0.1")]
    [InlineData(0.0001, "0.0001")]
    [InlineData(1e-5, "1e-05")]
    [InlineData(-2.5e-5, "-2.5e-05")]
    [InlineData(1.5e-7, "1.5e-07")]
    [InlineData(1e-300, "1e-300")]
    [InlineData(0.06779661016949153, "0.06779661016949153")]
    [InlineData(1.7652673601122275e-5, "1.7652673601122275e-05")]
    [InlineData(1234567890123456.8, "1234567890123456.8")]
    [InlineData(9999999999999998.0, "9999999999999998.0")]
    [InlineData(1e16, "1e+16")]
    [InlineData(1e22, "1e+22")]
    public void JsonWritesEachFloatAsPythonsRepr(double value, string text)
    {
        // ADR 0046: the three SDKs write the same bytes, so a float is the shortest digits in Python's layout.
        Assert.EndsWith($"\"failure_rate\":{text},\"wilson95\":[{text},1.0]}}",
            new Statistics(1, 1, 0, 1, 0, 0, 1, value, [value, 1.0]).ToJson(), StringComparison.Ordinal);
    }

    [Fact]
    public void APassedPoolTooSmallForTheBoundIsIncomplete()
    {
        Run[] runs = [Record([], 20)];
        Assert.Equal("passed", Pool.Compute(runs).Verdict);
        Assert.DoesNotContain("assurance", Pool.Compute(runs).ToJson(), StringComparison.Ordinal);
        var pool = Reports.WritePool(runs, root, null, 500);
        Assert.Equal(new Assurance(500, 9500, 20, 0, 59, "incomplete", "too_few"), pool.Assurance);
        Assert.Equal(3, pool.Assurance!.ExitCode);
        // pool.json holds Python's indented JSON with the platform's line ends (ADR 0046).
        Assert.EndsWith("""
              "warnings": [],
              "assurance": {
                "bound": 500,
                "confidence": 9500,
                "evaluated": 20,
                "failed": 0,
                "required": 59,
                "verdict": "incomplete",
                "reason": "too_few"
              }
            }
            """.ReplaceLineEndings(), File.ReadAllText(Path.Combine(root, "pool.json")), StringComparison.Ordinal);
        Assert.Equal("passed", Pool.Compute([Record([], 30, 1), Record([], 30, 2)], 500).Assurance!.Verdict);
        Assert.Equal("uniform", Pool.Compute([Record([], 30, 1, varied: false), Record([], 30, 2, varied: false)], 500)
            .Assurance!.Reason);
    }

    [Theory]
    [InlineData(9, 9500)]
    [InlineData(10000, 9500)]
    [InlineData(500, 4999)]
    [InlineData(500, 10000)]
    public void AssuranceRejectsOutOfRangeBasisPoints(int bound, int confidence) =>
        Assert.ThrowsAny<ArgumentException>(() => Pool.Compute([Record([], 3)], bound, confidence));
}

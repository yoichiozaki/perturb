using System.Text;
using System.Text.Json;
using System.Xml.Linq;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

public sealed class CliTests : IDisposable
{
    private readonly string root = Directory.CreateTempSubdirectory("perturb-test-").FullName;

    private string Input()
    {
        var file = Path.Combine(root, "refund.json");
        using var json = typeof(CliTests).Assembly.GetManifestResourceStream("refund.json")!;
        using var target = File.Create(file);
        json.CopyTo(target);
        return file;
    }

    public void Dispose() => Directory.Delete(root, recursive: true);

    [Fact]
    public async Task ValidateAndDryRunHaveNoSideEffects()
    {
        var output = Path.Combine(root, "dry");
        Assert.Equal(2, await Commands.ExecuteAsync(["validate", root]));
        var input = Input();
        Assert.Equal(0, await Commands.ExecuteAsync(["validate", root]));
        Assert.Equal(0, await Commands.ExecuteAsync(["run", input, "--out", output, "--dry-run"]));
        Assert.Equal(2, await Commands.ExecuteAsync(["run", input, "--variant", "custom", "--out", output]));
        Assert.False(Directory.Exists(output));
    }

    [Fact]
    public async Task ComparisonIncludesBothRecordsAndPublishesTheAfterVerdict()
    {
        var input = Input();
        var broken = Path.Combine(root, "broken");
        var fixedRun = Path.Combine(root, "fixed");
        var comparison = Path.Combine(root, "comparison");
        Assert.Equal(1, await Commands.ExecuteAsync(["run", input, "--out", broken, "--variant", "broken"]));
        Assert.Equal(0, await Commands.ExecuteAsync(["run", input, "--out", fixedRun]));
        var before = Path.Combine(broken, "run.json");
        var after = Path.Combine(fixedRun, "run.json");
        Assert.Equal(1, await Commands.ExecuteAsync(["replay", before]));
        Assert.Equal(0, await Commands.ExecuteAsync(["compare", before, after, "--out", comparison]));
        var html = File.ReadAllText(Path.Combine(comparison, "report.html"));
        Assert.DoesNotContain("__PERTURB_DATA__", html);
        Assert.Contains($"\"before\":{File.ReadAllText(before)}", html);
        Assert.Contains($"\"after\":{File.ReadAllText(after)}", html);
        var suite = XDocument.Load(Path.Combine(broken, "junit.xml"));
        Assert.Equal(3, suite.Descendants("failure").Count());
        Assert.Equal("0", XDocument.Load(Path.Combine(comparison, "junit.xml")).Root!.Attribute("failures")!.Value);
        using var stats = JsonDocument.Parse(File.ReadAllText(Path.Combine(broken, "stats.json")));
        Assert.Equal(1d, stats.RootElement.GetProperty("failure_rate").GetDouble());
    }

    [Theory]
    [InlineData("\"seq\":1,", "\"seq\":2,")]
    [InlineData("\"apiVersion\":", "\"passed\":false,\"apiVersion\":")]
    [InlineData("\"agent\":\"agent\"", "\"agent\":\"</script>\"")]
    [InlineData("\"kind\":\"inject\"", "\"kind\":\"mark\"")]
    [InlineData("\"metrics\":{", "\"metrics\":{\"raw\":true,")]
    [InlineData("\"rule\":0", "\"rule\":0,\"rule\":0")]
    [InlineData("\"arm\":\"control\"", "\"arm\":\"treatment\"")]
    [InlineData("\"issues\":[]", "\"issues\":[\"aborted\"]")]
    [InlineData("\"issues\":[]", "\"issues\":[\"deadline\"]")]
    [InlineData(",\"deadline_ms\":300000", "")]
    [InlineData("\"apiVersion\":\"perturb.dev/v1\"", "\"apiVersion\":\"perturb.dev/v1alpha1\"")]
    [InlineData("\"perturb.sdk\":\"dotnet\"", "\"perturb.sdk\":\"dot\\nnet\"")]
    [InlineData("\"manifest\":{", "\"manifest\":{\"bad key\":\"x\",")]
    [InlineData("\"manifest\":{", "\"manifest\":{\"perturb.sdk\":\"x\",")]
    public async Task MalformedRecordsAreNotRenderedOrReplayed(string original, string replacement)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var run = await runner.RunAsync(runner.Parse(File.ReadAllText(Input())));
        var invalid = run.ToJson().Replace(original, replacement);
        Assert.NotEqual(run.ToJson(), invalid);
        var input = Path.Combine(root, "invalid.json");
        File.WriteAllBytes(input, Encoding.UTF8.GetBytes(invalid));
        Assert.Equal(2, await Commands.ExecuteAsync(["report", input, "--out", root]));
        Assert.Equal(2, await Commands.ExecuteAsync(["replay", input]));
        Assert.False(File.Exists(Path.Combine(root, "report.html")));
    }

    [Fact]
    public async Task ManifestIsRecordedAndComparisonIsPublished()
    {
        var input = Input();
        var broken = Path.Combine(root, "broken");
        var fixedRun = Path.Combine(root, "fixed");
        var comparison = Path.Combine(root, "comparison");
        Assert.Equal(1, await Commands.ExecuteAsync(["run", input, "--out", broken, "--variant", "broken",
            "--manifest", "model=gpt-5.4-nano", "--manifest", "prompt=sha256:0123456789abcdef", "--manifest", "model=a=b"]));
        Assert.Equal(0, await Commands.ExecuteAsync(["run", input, "--out", fixedRun]));
        using (var record = JsonDocument.Parse(File.ReadAllText(Path.Combine(broken, "run.json"))))
        {
            var manifest = record.RootElement.GetProperty("manifest");
            Assert.Equal("dotnet", manifest.GetProperty("perturb.sdk").GetString());
            Assert.Equal("a=b", manifest.GetProperty("model").GetString());
            Assert.Equal("sha256:0123456789abcdef", manifest.GetProperty("prompt").GetString());
            Assert.Equal(Experiment.Version, record.RootElement.GetProperty("apiVersion").GetString());
            Assert.Equal(300_000, record.RootElement.GetProperty("design").GetProperty("deadline_ms").GetInt32());
        }
        Assert.Equal(0, await Commands.ExecuteAsync(["compare", Path.Combine(broken, "run.json"),
            Path.Combine(fixedRun, "run.json"), "--out", comparison]));
        using (var change = JsonDocument.Parse(File.ReadAllText(Path.Combine(comparison, "comparison.json"))))
        {
            Assert.Equal("improved", change.RootElement.GetProperty("verdict").GetString());
            Assert.Equal(-1d, change.RootElement.GetProperty("difference").GetDouble());
            Assert.Equal(JsonValueKind.Null, change.RootElement.GetProperty("newcombe95").ValueKind);
            // The report embeds the compact form of the indented comparison.json, as the Python SDK does (ADR 0046).
            using var compact = new MemoryStream();
            using (var writer = new Utf8JsonWriter(compact)) change.RootElement.WriteTo(writer);
            Assert.Contains($"\"comparison\":{Encoding.UTF8.GetString(compact.ToArray())}",
                File.ReadAllText(Path.Combine(comparison, "report.html")));
        }
        Assert.Contains("\"comparison\":null", File.ReadAllText(Path.Combine(fixedRun, "report.html")));
        Assert.False(File.Exists(Path.Combine(fixedRun, "comparison.json")));
        foreach (var bad in new[] { "perturb.sdk=x", "bad key=x", "model=", "model" })
            Assert.Equal(2, await Commands.ExecuteAsync(["run", input, "--out", Path.Combine(root, "bad"), "--manifest", bad]));
        Assert.Equal(2, await Commands.ExecuteAsync(["report", Path.Combine(broken, "run.json"), "--manifest", "model=x"]));
        Assert.False(Directory.Exists(Path.Combine(root, "bad")));
    }

    [Fact]
    public async Task PoolCommandPoolsRecordsAndComparesPools()
    {
        var input = Input();
        Dictionary<string, string> records = [];
        foreach (int seed in new[] { 1, 2 })
        {
            foreach (var variant in new[] { "broken", "fixed" })
            {
                var output = Path.Combine(root, $"{variant}{seed}");
                await Commands.ExecuteAsync(["run", input, "--seed", $"{seed}", "--variant", variant, "--out", output]);
                records[$"{variant}{seed}"] = Path.Combine(output, "run.json");
            }
        }
        foreach (var bad in new[] { "-1", "1000001", "x" })
            Assert.Equal(2, await Commands.ExecuteAsync(["run", input, "--seed", bad, "--out", Path.Combine(root, "bad")]));
        // An empty stop path names nothing; a folder exists, as in the Python and TypeScript CLIs.
        Assert.Equal(2, await Commands.ExecuteAsync(["run", input, "--stop-file", "", "--out", Path.Combine(root, "bad")]));
        Assert.False(Directory.Exists(Path.Combine(root, "bad")));
        var halted = Path.Combine(root, "halted");
        Assert.Equal(3, await Commands.ExecuteAsync(["run", input, "--stop-file", root, "--out", halted]));
        using (var stopped = JsonDocument.Parse(File.ReadAllText(Path.Combine(halted, "run.json"))))
            Assert.Equal("Aborted", stopped.RootElement.GetProperty("results")[0].GetProperty("outcome").GetString());
        var pooled = Path.Combine(root, "pooled");
        Assert.Equal(0, await Commands.ExecuteAsync(["pool", records["fixed1"], records["fixed2"], "--before",
            records["broken1"], records["broken2"], "--out", pooled]));
        using (var pool = JsonDocument.Parse(File.ReadAllText(Path.Combine(pooled, "pool.json"))))
        {
            Assert.Equal([1, 2], pool.RootElement.GetProperty("seeds").EnumerateArray().Select(seed => seed.GetInt32()));
            Assert.Equal(6, pool.RootElement.GetProperty("statistics").GetProperty("evaluated").GetInt32());
        }
        using (var change = JsonDocument.Parse(File.ReadAllText(Path.Combine(pooled, "comparison.json"))))
        {
            Assert.Equal("improved", change.RootElement.GetProperty("verdict").GetString());
            var paired = change.RootElement.GetProperty("paired");
            Assert.Equal((6, 6), (paired.GetProperty("pairs").GetInt32(), paired.GetProperty("before_only").GetInt32()));
        }
        Assert.Equal(1, await Commands.ExecuteAsync(["pool", records["broken1"], records["broken2"], "--out", pooled]));
        Assert.False(File.Exists(Path.Combine(pooled, "comparison.json")));
        // A folder holding a run record, mixed variants and malformed usage are refused.
        Assert.Equal(2, await Commands.ExecuteAsync(["pool", records["fixed1"], "--out", Path.Combine(root, "fixed1")]));
        Assert.Equal(2, await Commands.ExecuteAsync(["pool", records["fixed1"], records["broken2"], "--out", pooled]));
        Assert.Equal(2, await Commands.ExecuteAsync(["pool"]));
        Assert.Equal(2, await Commands.ExecuteAsync(["pool", records["fixed1"], "--before"]));
        Assert.Equal(2, await Commands.ExecuteAsync(["pool", records["fixed1"], "--out"]));
    }

    [Fact]
    public async Task LegacyRecordsAndDefinitionsRemainUsable()
    {
        var legacyDefinition = Path.Combine(root, "legacy.json");
        File.Copy(Path.Combine(ContractTests.Corpus("definitions"), "refund.json"), legacyDefinition);
        var output = new StringWriter();
        var console = Console.Out;
        Console.SetOut(output);
        try { Assert.Equal(0, await Commands.ExecuteAsync(["validate", legacyDefinition])); }
        finally { Console.SetOut(console); }
        Assert.Equal($"Valid: {legacyDefinition} (legacy perturb.dev/v1alpha1; runs use the current contract)",
            output.ToString().Trim());
        var current = Path.Combine(root, "current");
        Assert.Equal(0, await Commands.ExecuteAsync(["run", legacyDefinition, "--out", current]));
        var legacyRecord = Path.Combine(ContractTests.Corpus("records"), "python-refund-broken.json");
        var comparison = Path.Combine(root, "comparison");
        Assert.Equal(0, await Commands.ExecuteAsync(["compare", legacyRecord, Path.Combine(current, "run.json"),
            "--out", comparison]));
        Assert.Contains("\"apiVersion\":\"perturb.dev/v1alpha1\"", File.ReadAllText(Path.Combine(comparison, "report.html")));
        Assert.True(File.Exists(Path.Combine(comparison, "comparison.json")));
        Assert.Equal(1, await Commands.ExecuteAsync(["report", legacyRecord, "--out", Path.Combine(root, "legacy")]));
        using var rewritten = JsonDocument.Parse(File.ReadAllText(Path.Combine(root, "legacy", "run.json")));
        Assert.Equal(Experiment.LegacyVersion, rewritten.RootElement.GetProperty("apiVersion").GetString());
        Assert.False(rewritten.RootElement.TryGetProperty("manifest", out _));
    }

    [Fact]
    public async Task StrictDryRunPoolCardinalityAndExploreDirectoryGuardsMatchPython()
    {
        var input = Input();
        // --dry-run validates manifest labels/secrets before returning 0.
        Assert.Equal(2, await Commands.ExecuteAsync(["run", input, "--dry-run", "--manifest", "invalid label=yes"]));
        Assert.Equal(2, await Commands.ExecuteAsync(["run", input, "--dry-run", "--manifest", "api_key=abc"]));
        // pool rejects >100 paths before reading any file.
        string[] tooMany = ["pool", .. Enumerable.Range(0, 101).Select(i => Path.Combine(root, $"missing-{i}.json"))];
        Assert.Equal(2, await Commands.ExecuteAsync(tooMany));
        // Reports.Write and Reports.WritePool refuse a folder holding explore.json.
        var exploreDir = Path.Combine(root, "explored");
        Directory.CreateDirectory(exploreDir);
        await File.WriteAllTextAsync(Path.Combine(exploreDir, "explore.json"), "{}");
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var run = await runner.RunAsync(Experiment.Parse(await File.ReadAllTextAsync(input)), "fixed");
        Assert.Throws<ArgumentException>(() => { Reports.Write(run, exploreDir); });
        Assert.Throws<ArgumentException>(() => { Reports.WritePool([run], exploreDir); });
    }
}

using System.Text.Json;
using Xunit;

namespace Perturb.Tests;

public sealed class ContractTests
{
    private static string Refund()
    {
        using var reader = new StreamReader(typeof(ContractTests).Assembly.GetManifestResourceStream("refund.json")!);
        return reader.ReadToEnd();
    }

    [Theory]
    [InlineData("broken", 2, 1, "Failed")]
    [InlineData("fixed", 1, 0, "Passed")]
    public async Task RefundReconcilesAnActualLostAcknowledgement(string variant, int refunds, int retries, string outcome)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var experiment = runner.Parse(Refund());
        var run = await runner.RunAsync(experiment, variant);
        Assert.Equal(6, run.Results.Count);
        Assert.Equal(variant == "fixed", run.Passed);
        Assert.Equal(run.ToJson(), (await runner.RunAsync(experiment, variant)).ToJson());
        Assert.DoesNotContain(experiment.Hypothesis, run.ToJson());
        foreach (var pair in run.Results.Chunk(2))
        {
            Assert.Equal("Passed", pair[0].Outcome);
            Assert.Equal(1, pair[0].Metrics["refunds"]);
            Assert.Equal(outcome, pair[1].Outcome);
            Assert.Equal(refunds, pair[1].Metrics["refunds"]);
            Assert.Equal(retries, pair[1].Metrics["retries"]);
            Assert.Equal(new TraceEvent(5, "commit", "issue_refund", "agent", 0), pair[1].Events[4]);
            Assert.Equal(new TraceEvent(6, "inject", "response_loss", "agent", 1), pair[1].Events[5]);
            Assert.Equal(variant == "fixed" ? "status" : "issue_refund", pair[1].Events[7].Name);
            Assert.Equal("resolved", pair[1].Events[^1].Name);
        }

    }

    [Fact]
    public async Task MistypedVariantCannotSelectTheBrokenAgent()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        await Assert.ThrowsAsync<ArgumentException>(() => runner.RunAsync(runner.Parse(Refund()), "fxied"));
    }

    [Fact]
    public async Task TypedPlanRoundTripsAndRecoversBeforeCommit()
    {
        var plan = Experiment.Create("timeout", "refund", "Reconcile then retry once.",
            [new Fault("issue_refund", "timeout", Invocation: 1)],
            [new Check("min", "refunds", 1), new Check("max", "refunds", 1)]);
        var parsed = Experiment.Parse(plan.Definition().GetRawText());
        var run = await new Runner(ScenarioRegistry.BuiltIns()).RunAsync(parsed);
        run.AssertPassed();
        Assert.Equal(1, run.Results[1].Metrics["retries"]);
        Assert.Equal(["lookup", "issue_refund", "status", "issue_refund"],
            run.Results[1].Events.Where(e => e.Kind == "call").Select(e => e.Name));
    }

    [Theory]
    [InlineData("\"seed\": 42", "\"seed\": 1.0")]
    [InlineData("\"seed\": 42", "\"seed\": 1e0")]
    [InlineData("\"seed\": 42", "\"seed\": null")]
    [InlineData("\"seed\": 42", "\"seed\": 1, \"seed\": 2")]
    [InlineData("\"seed\": 42", "\"seed\": 1, \"extra\": true")]
    [InlineData("\"invocation\":1", "\"invocation\":true")]
    [InlineData("\"invocation\":1", "\"start\":2,\"end\":1")]
    [InlineData("\"invocation\":1", "\"ms\":10")]
    [InlineData("issue_refund", "lookup")]
    [InlineData("issue_refund", "other")]
    [InlineData("eligible", "eligible\\n")]
    public void InvalidDefinitionsAreRejectedBeforeExecution(string original, string replacement)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var error = Record.Exception(() => runner.Parse(Refund().Replace(original, replacement)));
        Assert.True(error is FormatException or System.Text.Json.JsonException);
    }

    internal static string Corpus(string kind, string version = "v1alpha1")
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var corpus = Path.Combine(directory.FullName, "conformance", "corpus", version, kind);
            if (Directory.Exists(corpus)) return corpus;
        }
        throw new DirectoryNotFoundException($"conformance/corpus/{version}");
    }

    public static TheoryData<string> LegacyRecords() =>
        new(Directory.GetFiles(Corpus("records"), "*.json").Select(Path.GetFileName).Order()!);

    [Theory]
    [MemberData(nameof(LegacyRecords))]
    public void PreviousContractRecordsRemainReadableAndUnchanged(string name)
    {
        var bytes = File.ReadAllBytes(Path.Combine(Corpus("records"), name));
        var run = Run.Parse(bytes);
        Assert.Equal(Experiment.LegacyVersion, run.ApiVersion);
        Assert.Empty(run.Manifest);
        using var original = JsonDocument.Parse(bytes);
        using var emitted = JsonDocument.Parse(run.ToJson());
        Assert.True(JsonElement.DeepEquals(original.RootElement, emitted.RootElement));
        Assert.False(emitted.RootElement.TryGetProperty("manifest", out _));
        // The legacy contract has no verdict field.
        var json = System.Text.Encoding.UTF8.GetString(bytes).TrimEnd();
        var forged = json[..^1] + $",\"verdict\":\"{run.Verdict}\"}}";
        Assert.Throws<FormatException>(() => Run.Parse(System.Text.Encoding.UTF8.GetBytes(forged)));
    }

    public static TheoryData<string> FirstReleaseRecords() =>
        new(Directory.GetFiles(Corpus("records", "v1"), "*.json").Select(Path.GetFileName).Order()!);

    [Theory]
    [MemberData(nameof(FirstReleaseRecords))]
    public void RecordsWrittenByTheFirstReleaseGainOnlyTheDerivedVerdict(string name)
    {
        var bytes = File.ReadAllBytes(Path.Combine(Corpus("records", "v1"), name));
        var run = Run.Parse(bytes);
        Assert.Equal(Experiment.Version, run.ApiVersion);
        using var original = JsonDocument.Parse(bytes);
        Assert.False(original.RootElement.TryGetProperty("verdict", out _));
        var emitted = System.Text.Json.Nodes.JsonNode.Parse(run.ToJson())!.AsObject();
        string verdict = emitted["verdict"]!.GetValue<string>();
        emitted.Remove("verdict");
        using var rest = JsonDocument.Parse(emitted.ToJsonString());
        Assert.True(JsonElement.DeepEquals(original.RootElement, rest.RootElement));
        // File names are language-scenario-variant; these scenarios end without a verdict on the agent.
        string expected = name.Split('-')[1] is "limit" or "miss" or "missing" or "window" ? "incomplete"
            : name.EndsWith("broken.json", StringComparison.Ordinal) ? "violation" : "passed";
        Assert.Equal(expected, verdict);
        Assert.Equal(expected, run.Verdict);
        Assert.Equal(run, Run.Parse(System.Text.Encoding.UTF8.GetBytes(run.ToJson())));
    }

    public static TheoryData<string> FrozenRecords() =>
        new(Directory.GetFiles(Corpus("records", "v3"), "*.json").Select(Path.GetFileName).Order()!);

    public static TheoryData<string> FrozenSearches() =>
        new(Directory.GetFiles(Corpus("searches", "v3"), "*.json").Select(Path.GetFileName).Order()!);

    // The kinds that the delivery target and the distilled agent's host register.
    private static readonly HashSet<string> Registered = ["lost_key", "rate_limit"];

    // Each file is named <runtime>-<definition>-<variant>.json; a record keeps its design without the hypothesis.
    private static void Frozen(string name, string variant, IReadOnlyDictionary<string, string> manifest, JsonElement design)
    {
        string[] parts = Path.GetFileNameWithoutExtension(name).Split('-');
        Assert.Equal((parts[0], parts[^1]), (manifest["perturb.sdk"], variant));
        var definition = Experiment.Parse(File.ReadAllBytes(
            Path.Combine(Corpus("definitions", "v3"), string.Join('-', parts[1..^1]) + ".json")), Registered);
        Assert.Equal(Experiment.V3, definition.ApiVersion);
        Assert.True(JsonElement.DeepEquals(definition.Definition(redact: true), design));
    }

    [Theory]
    [MemberData(nameof(FrozenRecords))]
    public void V3RecordsStayReadableAndKeepTheirBytes(string name)
    {
        var bytes = File.ReadAllBytes(Path.Combine(Corpus("records", "v3"), name));
        var run = Run.Parse(bytes);
        Frozen(name, run.Variant, run.Manifest, run.Design);
        Assert.Equal(bytes, System.Text.Encoding.UTF8.GetBytes(run.ToJson()));
    }

    [Theory]
    [MemberData(nameof(FrozenSearches))]
    public void V3SearchesStayReadableAndKeepTheirBytes(string name)
    {
        var bytes = File.ReadAllBytes(Path.Combine(Corpus("searches", "v3"), name));
        var found = Exploration.Parse(bytes);
        Frozen(name, found.Variant, found.Manifest, found.Design.Definition());
        Assert.Equal(bytes, System.Text.Encoding.UTF8.GetBytes(found.ToJson()));
    }

    [Fact]
    public void TheV3CorpusIsWholeAndItsDefinitionsKeepTheirDesign()
    {
        // 15 definitions in two variants and 6 searches of them, by three runtimes.
        int Count(string kind) => Directory.GetFiles(Corpus(kind, "v3"), "*.json").Length;
        Assert.Equal((18, 90, 36), (Count("definitions"), Count("records"), Count("searches")));
        foreach (var file in Directory.GetFiles(Corpus("definitions", "v3"), "*.json"))
        {
            var definition = Experiment.Parse(File.ReadAllBytes(file), Registered).Definition();
            Assert.Equal(Experiment.V3, definition.GetProperty("apiVersion").GetString());
            Assert.True(JsonElement.DeepEquals(definition, Experiment.Parse(definition.GetRawText(), Registered).Definition()));
        }
    }

    [Fact]
    public void FirstReleaseDefinitionsStillParseToTheSameDesign()
    {
        var files = Directory.GetFiles(Corpus("definitions", "v1"), "*.json");
        Assert.Equal(8, files.Length);
        var custom = new HashSet<string> { "rate_limit" };
        foreach (var file in files)
        {
            var plan = Experiment.Parse(File.ReadAllBytes(file), custom);
            var definition = plan.Definition();
            Assert.Equal(Experiment.Version, definition.GetProperty("apiVersion").GetString());
            Assert.True(JsonElement.DeepEquals(definition, Experiment.Parse(definition.GetRawText(), custom).Definition()));
        }
    }

    [Theory]
    [InlineData("fixed", "passed")]
    [InlineData("broken", "violation")]
    public async Task RecordStatesAVerdictThatReadersVerify(string variant, string verdict)
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var run = await runner.RunAsync(runner.Parse(Refund()), variant);
        Assert.Equal(verdict, run.Verdict);
        var document = System.Text.Json.Nodes.JsonNode.Parse(run.ToJson())!.AsObject();
        Assert.Equal(verdict, document["verdict"]!.GetValue<string>());
        foreach (var forged in new[] { "\"incomplete\"", "\"Passed\"", "null", "0", variant == "fixed" ? "\"violation\"" : "\"passed\"" })
        {
            document["verdict"] = System.Text.Json.Nodes.JsonNode.Parse(forged);
            Assert.Throws<FormatException>(() => Run.Parse(System.Text.Encoding.UTF8.GetBytes(document.ToJsonString())));
        }
        // Records written by 1.0.0 have no verdict; readers derive it.
        document.Remove("verdict");
        Assert.Equal(verdict, Run.Parse(System.Text.Encoding.UTF8.GetBytes(document.ToJsonString())).Verdict);
    }

    [Fact]
    public void PreviousContractDefinitionsMigrateWithAnExplicitDeadline()
    {
        var files = Directory.GetFiles(Corpus("definitions"), "*.json");
        Assert.Equal(6, files.Length);
        foreach (var file in files)
        {
            var plan = Experiment.Parse(File.ReadAllBytes(file), new HashSet<string> { "rate_limit" });
            var definition = plan.Definition();
            Assert.Equal(Experiment.Version, definition.GetProperty("apiVersion").GetString());
            Assert.Equal(300_000, definition.GetProperty("deadline_ms").GetInt32());
            var legacy = plan.Definition(version: Experiment.LegacyVersion);
            Assert.Equal(Experiment.LegacyVersion, legacy.GetProperty("apiVersion").GetString());
            Assert.False(legacy.TryGetProperty("deadline_ms", out _));
        }
        var refund = File.ReadAllText(Path.Combine(Corpus("definitions"), "refund.json"));
        Assert.Throws<FormatException>(() => Experiment.Parse(refund.Replace("\"seed\": 42", "\"seed\": 42, \"deadline_ms\": 1000")));
        var current = Experiment.Parse(refund.Replace(Experiment.LegacyVersion, Experiment.Version)
            .Replace("\"seed\": 42", "\"seed\": 42, \"deadline_ms\": 1000"));
        Assert.Equal(1000, current.DeadlineMs);
        // The legacy contract cannot express a non-default deadline; emitting it would change the design.
        Assert.Throws<ArgumentException>(() => current.Definition(version: Experiment.LegacyVersion));
        foreach (var deadline in new[] { "99", "3600001", "1000.0", "true" })
            Assert.Throws<FormatException>(() => Experiment.Parse(refund.Replace(Experiment.LegacyVersion, Experiment.Version)
                .Replace("\"seed\": 42", $"\"seed\": 42, \"deadline_ms\": {deadline}")));
        Assert.Throws<ArgumentException>(() => current.Definition(version: "perturb.dev/v2"));
    }
}

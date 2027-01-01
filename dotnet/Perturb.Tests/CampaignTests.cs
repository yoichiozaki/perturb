using System.Text.Json.Nodes;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

[Collection(nameof(ProcessEnvironment))]
public sealed class CampaignTests : IDisposable
{
    private readonly string root = Directory.CreateDirectory(
        Path.Combine(AppContext.BaseDirectory, Guid.NewGuid().ToString("N"))).FullName;
    private string Plan => Path.Combine(root, "plan.json");
    private string Output => Path.Combine(root, "result");
    private JsonNode Report => JsonNode.Parse(File.ReadAllBytes(Path.Combine(Output, "campaign.json")))!;

    public void Dispose() => Directory.Delete(root, recursive: true);

    private static JsonNode Read(string path)
    {
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir != null; dir = dir.Parent)
        {
            string file = Path.Combine(dir.FullName, path);
            if (File.Exists(file)) return JsonNode.Parse(File.ReadAllBytes(file))!;
        }
        throw new FileNotFoundException(path);
    }

    private static JsonNode Outage(int trials = 59, int seed = 1)
    {
        var definition = Read("experiments/outage/outage.json");
        definition["trials"] = trials;
        definition["seed"] = seed;
        return definition;
    }

    private Task<int> PlanAsync(JsonNode definition, int replicates = 1, params string[] tasks)
    {
        string source = Path.Combine(root, "definition.json");
        File.WriteAllText(source, definition.ToJsonString());
        if (tasks.Length == 0) tasks = ["retail"];
        return Commands.ExecuteAsync(["plan-campaign", source, .. tasks.Select(task => $"--task={task}"),
            "--system", "refund", "--revision", "123", "--dataset", "orders", "--version", "v1",
            "--replicates", replicates.ToString(), "--out", Plan]);
    }

    private static Task<Run> ReceiptAsync(JsonNode definition, string variant = "fixed", bool stop = false,
        string key = "task", string value = "retail")
    {
        Dictionary<string, string> manifest = new()
        {
            ["campaign"] = "model-outage-tolerance",
            ["task"] = "retail",
            ["replicate"] = "1",
            ["system"] = "refund",
            ["revision"] = "123",
            ["dataset"] = "orders@v1",
            [key] = value
        };
        var runner = new Runner(ScenarioRegistry.BuiltIns(), stop: () => stop);
        return runner.RunAsync(runner.Parse(definition.ToJsonString()), variant, manifest: manifest);
    }

    private Task<int> VerifyAsync(params Run[] runs)
    {
        List<string> paths = [];
        foreach (var run in runs)
        {
            string path = Path.Combine(root, $"run-{paths.Count}.json");
            File.WriteAllText(path, run.ToJson());
            paths.Add(path);
        }
        return Commands.ExecuteAsync(["verify-campaign", Plan, .. paths, "--out", Output]);
    }

    private void Reasons(params string[] expected) =>
        Assert.Equal(expected, Report["reasons"]!.AsArray().Select(r => r!.GetValue<string>()));

    [Theory]
    [InlineData("broken", 59, 4, 1)]
    [InlineData("fixed", 59, 0, 0)]
    [InlineData("fixed", 58, 0, 3)]
    [InlineData("fixed", 20, 0, 3)]
    public async Task OutageGate(string variant, int trials, int failed, int exit)
    {
        var design = Outage(trials);
        Assert.Equal(0, await PlanAsync(design));
        var run = await ReceiptAsync(design, variant);
        Assert.Equal(failed, run.Results.Count(r => r.Metrics["refunds"] == 2));
        Assert.Equal(exit, await VerifyAsync(run));
        Assert.Equal(run.Verdict, Report["verdict"]!.GetValue<string>());
        Assert.Equal(failed, Report["counts"]!["failed"]!.GetValue<int>());
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(run.ToJson())!["assurance"], Report["assurance"]));
        Reasons(exit == 0 ? [] : [exit == 1 ? "failure" : "too_few"]);
    }

    [Fact]
    public async Task SeedOrderDigestAndOverflow()
    {
        Assert.Equal(0, await PlanAsync(Outage(1, 999997), 2, "z", "1"));
        string text = File.ReadAllText(Plan);
        Assert.DoesNotContain("hypothesis", text);
        Assert.Contains("sha256:ec8e42d9d9e832d9169b441f98a04176ffc54bdc6264b47237f816beba4dc385", text);
        Assert.Equal([("z", 1, 999997), ("z", 2, 999998), ("1", 1, 999999), ("1", 2, 1000000)],
            JsonNode.Parse(text)!["cells"]!.AsArray().Select(c =>
                (c!["task"]!.GetValue<string>(), c["replicate"]!.GetValue<int>(), c["seed"]!.GetValue<int>())));
        Assert.Equal(2, await PlanAsync(Outage()));
        Assert.Equal(text, File.ReadAllText(Plan));
        File.Delete(Plan);
        Assert.Equal(2, await PlanAsync(Outage(1, 999998), 2, "z", "1"));
        Assert.False(File.Exists(Plan));
    }

    [Fact]
    public async Task DroppingARunCanPassAPoolButNotTheCampaign()
    {
        var first = await ReceiptAsync(Outage(seed: 884), "broken");
        var second = await ReceiptAsync(Outage(seed: 885), "broken", value: "business");
        Assert.Equal(0, Pool.Compute([first]).ExitCode);
        Assert.Equal(5, second.Results.Count(r => r.Metrics["refunds"] == 2));
        Assert.Equal(0, await PlanAsync(Outage(seed: 884), 1, "retail", "business"));
        Assert.Equal(3, await VerifyAsync(first));
        Reasons("absent");
        Assert.Equal(1, await VerifyAsync(first, second));
        Reasons("failure");
    }

    [Fact]
    public async Task CampaignComparisonPairsTaskCellsRatherThanSeeds()
    {
        Assert.Equal(0, await PlanAsync(Outage(seed: 1)));
        Assert.Equal(1, await VerifyAsync(await ReceiptAsync(Outage(seed: 1), "broken")));
        string before = Path.Combine(root, "before.json");
        File.Copy(Path.Combine(Output, "campaign.json"), before);

        File.Delete(Plan);
        Assert.Equal(0, await PlanAsync(Outage(seed: 2)));
        Assert.Equal(0, await VerifyAsync(await ReceiptAsync(Outage(seed: 2), "fixed")));
        string after = Path.Combine(root, "after.json");
        File.Copy(Path.Combine(Output, "campaign.json"), after);
        string comparison = Path.Combine(root, "comparison");

        Assert.Equal(0, await Commands.ExecuteAsync(
            ["compare-campaign", before, after, "--out", comparison]));
        var paired = JsonNode.Parse(File.ReadAllBytes(Path.Combine(comparison, "comparison.json")))!["paired"]!;
        Assert.Equal(59, paired["pairs"]!.GetValue<int>());
        Assert.Equal(4, paired["before_only"]!.GetValue<int>());
        Assert.Equal(0, paired["after_only"]!.GetValue<int>());
        Assert.Equal(0.125, paired["mcnemar_p"]!.GetValue<double>());

        var changed = JsonNode.Parse(File.ReadAllBytes(after))!;
        changed["cells"]![0]!["task"] = "other";
        File.WriteAllText(after, changed.ToJsonString());
        Assert.Equal(2, await Commands.ExecuteAsync(
            ["compare-campaign", before, after, "--out", comparison]));
    }

    [Fact]
    public async Task ExactlyOneReceiptPerPlannedPairInAnyRecordOrder()
    {
        Assert.Equal(0, await PlanAsync(Outage(), 1, "retail", "business"));
        var first = await ReceiptAsync(Outage());
        var second = await ReceiptAsync(Outage(seed: 2), value: "business");
        Assert.Equal(3, await VerifyAsync(first, first, second));
        Reasons("duplicated");
        Assert.Equal("duplicated", Report["cells"]![0]!["outcome"]!.GetValue<string>());
        Assert.Equal(59, Report["counts"]!["evaluated"]!.GetValue<int>());
        Assert.Equal(3, await VerifyAsync(first, await ReceiptAsync(Outage(20)), second));
        Reasons("duplicated");
        Assert.Equal(98, Report["counts"]!["evaluated"]!.GetValue<int>());
        var unexpected = await ReceiptAsync(Outage(), value: "other");
        Assert.Equal(3, await VerifyAsync(unexpected, unexpected));
        Reasons("absent", "duplicated", "task");
        Assert.Equal(3, await VerifyAsync(first, await ReceiptAsync(Outage(seed: 2))));
        Reasons("absent", "task");
        Assert.Equal(0, await VerifyAsync(second, first));
        Assert.Equal("retail", Report["cells"]![0]!["task"]!.GetValue<string>());
        Assert.Equal(118, Report["counts"]!["evaluated"]!.GetValue<int>());
        Assert.Equal(3, await VerifyAsync(await ReceiptAsync(Outage(20)), second));
        Reasons("absent");
        Assert.Equal(3, await VerifyAsync(await ReceiptAsync(Outage(), key: "model", value: "other"), second));
        Reasons("system");
        Assert.Equal(0, Report["counts"]!["evaluated"]!.GetValue<int>());
    }

    [Theory]
    [InlineData("task", "wholesale", "task")]
    [InlineData("replicate", "01", "task")]
    [InlineData("campaign", "other", "task")]
    [InlineData("revision", "124", "revision")]
    [InlineData("dataset", "orders@v2", "dataset")]
    [InlineData("system", "inventory", "system")]
    [InlineData("excluded", "yes", "excluded")]
    public async Task RejectsMismatchedBindings(string key, string value, string reason)
    {
        Assert.Equal(0, await PlanAsync(Outage()));
        Assert.Equal(3, await VerifyAsync(await ReceiptAsync(Outage(), key: key, value: value)));
        Assert.Contains(reason, Report["reasons"]!.AsArray().Select(r => r!.GetValue<string>()));
        Assert.Equal(0, Report["counts"]!["evaluated"]!.GetValue<int>());
    }

    [Fact]
    public async Task PrintedReasonsFollowTheReportOrder()
    {
        Assert.Equal(0, await PlanAsync(Outage()));
        var interrupted = await ReceiptAsync(Outage(), stop: true);
        var stdout = Console.Out;
        using var captured = new StringWriter();
        Console.SetOut(captured);
        try { Assert.Equal(3, await VerifyAsync(interrupted, interrupted)); }
        finally { Console.SetOut(stdout); }
        Assert.Equal("Reasons: absent, duplicated, control, excluded", captured.ToString().Split(Environment.NewLine)[1]);
    }

    [Fact]
    public async Task MissingEvidenceNeverPassesAndAFailureAlwaysWins()
    {
        Assert.Equal(0, await PlanAsync(Outage()));
        var interrupted = await ReceiptAsync(Outage(), stop: true);
        Assert.Equal(3, await VerifyAsync(interrupted));
        Reasons("absent", "control", "excluded");
        Assert.Equal("absent", Report["cells"]![0]!["outcome"]!.GetValue<string>());
        Assert.Equal(3, await VerifyAsync(interrupted, interrupted));
        Reasons("absent", "duplicated", "control", "excluded");
        var changed = Outage();
        changed["max_calls"] = 99;
        Assert.Equal(3, await VerifyAsync(await ReceiptAsync(changed)));
        Reasons("definition");
        var failed = await ReceiptAsync(Outage(), "broken", key: "revision", value: "124");
        Assert.Equal(1, await VerifyAsync(failed, failed));
        Reasons("duplicated", "revision");
        var missed = Outage(1);
        missed["faults"]![0]!["after"] = "never";
        File.Delete(Plan);
        Assert.Equal(0, await PlanAsync(missed));
        Assert.Equal(3, await VerifyAsync(await ReceiptAsync(missed)));
        Reasons("exposure");
        var control = Outage(1);
        control["checks"]![1]!["limit"] = 0;
        File.Delete(Plan);
        Assert.Equal(0, await PlanAsync(control));
        Assert.Equal(1, await VerifyAsync(await ReceiptAsync(control)));
        Reasons("absent", "control");
    }

    [Fact]
    public async Task ArbitraryCellOrderPreservedAndCongruentSeedsAreIncomplete()
    {
        Assert.Equal(0, await PlanAsync(Outage(30), 1, "retail", "business"));
        var plan = JsonNode.Parse(File.ReadAllBytes(Plan))!;
        var cells = plan["cells"]!.AsArray();
        foreach (var cell in cells.Skip(30)) cell!["seed"] = 10001;
        plan["cells"] = new JsonArray([.. cells.Reverse().Select(c => c!.DeepClone())]);
        File.WriteAllText(Plan, plan.ToJsonString());
        Assert.Equal(3, await VerifyAsync(await ReceiptAsync(Outage(30)),
            await ReceiptAsync(Outage(30, 10001), value: "business")));
        Reasons("repeated_seed");
        Assert.Equal(30, Report["cells"]![0]!["trial"]!.GetValue<int>());
        Assert.Equal(60, Report["counts"]!["evaluated"]!.GetValue<int>());
    }

    [Fact]
    public async Task VerificationCannotReplaceItsPlanOrAnyReceipt()
    {
        Assert.Equal(0, await PlanAsync(Outage()));
        string receipt = Path.Combine(root, "receipt.json");
        File.WriteAllText(receipt, (await ReceiptAsync(Outage())).ToJson());
        Directory.CreateDirectory(Output);
        string output = Path.Combine(Output, "campaign.json");
        foreach (string source in new[] { Plan, receipt })
        {
            var original = File.ReadAllBytes(source);
            File.Move(source, output);
            string input = Path.Combine(Output, ".", "campaign.json");
            string[] args = source == Plan ? [input, receipt] : [Plan, input];
            Assert.Equal(2, await Commands.ExecuteAsync(["verify-campaign", .. args, "--out", Output]));
            Assert.Equal(original, File.ReadAllBytes(output));
            File.Move(output, source);
            File.Copy(source, output);
            Assert.Equal(2, await Commands.ExecuteAsync(["verify-campaign", Plan, receipt, "--out", Output]));
            Assert.Equal(original, File.ReadAllBytes(output));
            File.Delete(output);
        }
        var planBytes = File.ReadAllBytes(Plan);
        File.WriteAllText(output, File.ReadAllText(Plan).Replace("retail", "online"));
        Assert.Equal(0, await Commands.ExecuteAsync(["verify-campaign", Plan, receipt, "--out", Output]));
        Assert.Equal(planBytes, File.ReadAllBytes(Plan));
        Assert.Equal("passed", Report["verdict"]!.GetValue<string>());
        File.Delete(output);
        if (OperatingSystem.IsWindows()) return; // Creating symbolic links may require administrator rights.
        File.CreateSymbolicLink(output, Plan);
        Assert.Equal(2, await Commands.ExecuteAsync(["verify-campaign", Plan, receipt, "--out", Output]));
        Assert.Equal(Plan, new FileInfo(output).LinkTarget);
        File.Delete(output);
        File.Move(receipt, output);
        string alias = Path.Combine(root, "alias");
        Directory.CreateSymbolicLink(alias, Output);
        var originalReceipt = File.ReadAllBytes(output);
        Assert.Equal(2, await Commands.ExecuteAsync(["verify-campaign", Plan, output, "--out", alias]));
        Assert.Equal(originalReceipt, File.ReadAllBytes(output));
    }

    [Fact]
    public async Task LegacyRecordsAndMalformedInputsNeverReplaceAnExistingReport()
    {
        Assert.Equal(0, await PlanAsync(Outage()));
        var fixedReceipt = await ReceiptAsync(Outage());
        Assert.Equal(0, await VerifyAsync(fixedReceipt));
        var report = Report;
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var legacy = await runner.RunAsync(runner.Parse(Read("experiments/refund.json").ToJsonString()));
        Assert.Equal(2, await VerifyAsync(legacy));
        Assert.True(JsonNode.DeepEquals(report, Report));
        File.WriteAllText(Plan, "{}");
        Assert.Equal(2, await VerifyAsync(fixedReceipt));
        Assert.True(JsonNode.DeepEquals(report, Report));
        Assert.Throws<ArgumentException>(() => Reports.Claim(Output, "pool"));
    }

    [Fact]
    public async Task SharedPlanVectorsAndStrictObjectReaders()
    {
        var cases = Read("conformance/campaign.json");
        var record = await ReceiptAsync(Outage(1));
        foreach (var item in cases["valid"]!.AsArray())
        {
            File.WriteAllText(Plan, item!["plan"]!.ToJsonString());
            Assert.Equal(3, await VerifyAsync(record));
        }
        Directory.Delete(Output, recursive: true);
        foreach (var item in cases["invalid"]!.AsArray())
        {
            File.WriteAllText(Plan, item!["plan"]!.ToJsonString());
            Assert.Equal(2, await VerifyAsync(record));
        }
        string valid = cases["valid"]![0]!["plan"]!.ToJsonString();
        foreach (string malformed in new[]
        {
            valid.Replace("\"task\":", "\"task\":\"a\",\"task\":"),
            valid.Replace("\"revision\":", "\"unknown\":0,\"revision\":"),
            valid.Replace("\"system\":{", "\"system\":null,\"other\":{"),
            valid.Replace("\"cells\":[", "\"cells\":[null,"),
            valid.Replace("\"trial\":1", "\"trial\":1.0")
        })
        {
            File.WriteAllText(Plan, malformed);
            Assert.Equal(2, await VerifyAsync(record));
        }
        Assert.False(Directory.Exists(Output));
    }
}

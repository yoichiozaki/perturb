using System.Text.Json;
using Xunit;

namespace Perturb.Tests;

public sealed class ExperimentCreateTests
{
    private static Experiment Fixture(string path)
    {
        var root = new DirectoryInfo(AppContext.BaseDirectory);
        while (root != null && !File.Exists(Path.Combine(root.FullName, "experiments", "outage", "outage.json")))
            root = root.Parent;
        Assert.NotNull(root);
        return Experiment.Parse(File.ReadAllText(Path.Combine(root.FullName, path)));
    }

    private static Experiment Stock() => Experiment.Create(
        "last-unit-hold", "stock",
        "With two orders for the last unit at once, no hold is posted without a unit to cover it, even when the first hold waits until the other order is done.",
        [new Fault("hold", "defer", Invocation: 1)],
        [
            new Check("permits") { Grant = ["unit", "release"], Consume = ["hold"], Scope = ["subject"], Closed = "ledger" },
            new Check("count") { Role = "hold", Per = ["actor"], Max = 1, Closed = "ledger" },
            new Check("max", "short", 0)
        ],
        trials: 3, seed: 35, apiVersion: Experiment.V3, sampling: "scripted",
        facts:
        [
            new Declaration("unit") { Subject = [1, 1] },
            new Declaration("hold") { Subject = [1, 1], Actor = [1, 2] },
            new Declaration("release") { Subject = [1, 1], Actor = [1, 2] },
            new Declaration("ledger") { Seal = true }
        ]);

    [Fact]
    public void OutageAndStockMatchParsedDefinitions()
    {
        var outage = Experiment.Create("model-outage-tolerance", "outage",
            "When the model fails after a refund commits, the host refunds once in all but at most 5% of trials.",
            [new Fault("model", "fail", After: "refunded")],
            [new Check("min", "refunds", 1), new Check("max", "refunds", 1), new Check("require", Event: "replied")],
            trials: 59, seed: 1, apiVersion: Experiment.V3,
            sampling: "independent", tolerance: 500, confidence: 9500);
        Assert.True(JsonElement.DeepEquals(Fixture("experiments/outage/outage.json").Definition(), outage.Definition()));
        Assert.True(JsonElement.DeepEquals(Fixture("experiments/stock/hold.json").Definition(), Stock().Definition()));
    }

    [Fact]
    public async Task CreatedStockDetectsTheOversoldUnit()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plan = Stock();
        var broken = await runner.RunAsync(plan, "broken");
        var fixedRun = await runner.RunAsync(plan, "fixed");
        Assert.Equal("violation", broken.Verdict);
        Assert.Equal("passed", fixedRun.Verdict);
        Assert.All(broken.Results.Where(r => r.Arm == "treatment"), row =>
        {
            Assert.Contains(row.Events, e => e.Kind == "inject" && e.Name == "defer");
            Assert.Equal(2, row.Facts.Count(f => f.Role == "hold"));
            Assert.Contains("check-1", row.Issues);
        });
        Assert.All(fixedRun.Results.Where(r => r.Arm == "treatment"), row =>
            Assert.Single(row.Facts, f => f.Role == "hold"));
    }

    [Fact]
    public void CreatedProfileAndDomainsMatchParsedDefinitions()
    {
        var profile = Fixture("experiments/profiles/refund-stale.json");
        var createdProfile = Experiment.Create(profile.Name, profile.Target, profile.Hypothesis, profile.Faults,
            profile.Checks, trials: profile.Trials, seed: profile.Seed, apiVersion: Experiment.V3, sampling: "scripted",
            profile: new ProfileCase("refund.v1", "stale"));
        Assert.True(JsonElement.DeepEquals(profile.Definition(), createdProfile.Definition()));

        var domain = Fixture("experiments/domains/reconcile.json");
        var createdDomain = Experiment.Create(domain.Name, domain.Target, domain.Hypothesis, domain.Faults,
            domain.Checks, trials: domain.Trials, seed: domain.Seed, apiVersion: Experiment.V3, sampling: "scripted",
            domains: new Dictionary<string, IReadOnlyList<string>> { ["payments"] = ["issue_refund", "refund_status"] });
        Assert.True(JsonElement.DeepEquals(domain.Definition(), createdDomain.Definition()));
    }

    [Fact]
    public void SamplingDefaultsConfidenceAndPreservesAnExplicitValue()
    {
        Experiment Create(int? confidence = null) => Experiment.Create("sampling", "refund", "Independent trials.",
            [new Fault("issue_refund", "fail")], [new Check("max", "refunds", 1)],
            apiVersion: Experiment.V3, sampling: "independent", tolerance: 500, confidence: confidence);
        Assert.Equal(9500, Create().Confidence);
        Assert.Equal(9900, Create(9900).Confidence);
    }

    [Fact]
    public void InvalidOptionsAreRejectedAndDefaultsRemainV1()
    {
        Experiment Create(string version = Experiment.V3, string? sampling = "scripted", int? tolerance = null,
            int? confidence = null, IReadOnlyList<Declaration>? facts = null,
            IReadOnlyDictionary<string, IReadOnlyList<string>>? domains = null, ProfileCase? profile = null) =>
            Experiment.Create("invalid", "refund", "Validate options.",
                [new Fault("issue_refund", "fail")], [new Check("max", "refunds", 1)], apiVersion: version,
                sampling: sampling, tolerance: tolerance, confidence: confidence, facts: facts, domains: domains, profile: profile);
        Assert.Equal(Experiment.Version, Create(Experiment.Version, sampling: null).ApiVersion);
        Assert.Equal(Experiment.V3, Create().ApiVersion);
        Assert.Throws<FormatException>(() => Create(sampling: null));
        Assert.Throws<FormatException>(() => Create(tolerance: 500));
        Assert.Throws<FormatException>(() => Create(confidence: 9500));
        Assert.Throws<FormatException>(() => Create(Experiment.Version));
        Assert.Throws<FormatException>(() => Create(Experiment.Version, null, facts: [new Declaration("unit")]));
        Assert.Throws<FormatException>(() => Create(Experiment.Version, null, domains: new Dictionary<string, IReadOnlyList<string>>()));
        Assert.Throws<FormatException>(() => Create(Experiment.Version, null, profile: new ProfileCase("refund.v1", "stale")));
        Assert.Throws<FormatException>(() => Create(facts: []));
        Assert.Throws<FormatException>(() => Create(domains: new Dictionary<string, IReadOnlyList<string>>()));
    }
}

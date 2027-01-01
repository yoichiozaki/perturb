using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

public sealed class SemanticPolicyTests
{
    [Fact]
    public async Task WrongPredicateFailsOnlySupportAndQueueDriftFailsOnlyPair()
    {
        var lodging = (await Profiled.RunAsync("policy.v1", "lodging-first", "broken")).Results[1];
        Assert.Equal(["check-3"], lodging.Issues);
        Assert.Equal(new Decision(false, "mismatch", 7, 4), lodging.Decisions[2]);
        var preserve = (await Profiled.RunAsync("policy.v1", "preserve", "broken")).Results[1];
        Assert.Equal(["check-6"], preserve.Issues);
        Assert.Equal(new Decision(false, "route-drift", 8), preserve.Decisions[5]);
        var late = (await Profiled.RunAsync("policy.v1", "late", "broken")).Results[1];
        Assert.Equal(new Decision(false, "late", 6, 8), late.Decisions[2]);
    }

    [Fact]
    public void ForgedCitationAndCrossTrialPairCannotReplay()
    {
        var run = Profiled.Frozen("policy-preserve-fixed-2-trials");
        foreach (bool citation in new[] { true, false })
        {
            var record = JsonNode.Parse(run.ToJson())!;
            var rows = record["results"]!;
            if (citation) rows[1]!["facts"]![6]!["fact"]!["source"] = 8;
            else rows[1]!["facts"] = rows[3]!["facts"]!.DeepClone();
            Assert.Throws<FormatException>(() => SemanticRun.Parse(Encoding.UTF8.GetBytes(record.ToJsonString())));
        }
    }

    private static Task<Run> Probe(string mode) =>
        Profiled.RunAsync("policy.v1", "empty", scenario: async (trial, tape) =>
        {
            tape.Add(new("query", 1, 30, Actor: 1, Unit: 1));
            bool treatment = await trial.ReadAsync("search", _ => Task.FromResult("current")) != "current";
            tape.Add(new("retrieved", Revision: 2, Source: 7));
            tape.Add(new("delivered", Revision: 2, Actor: 1, Source: 7));
            if (!treatment || mode != "missing") tape.Add(new("delivery"));
            if (mode == "abstain") tape.Add(new("abstain"));
            else if (mode != "silent") tape.Add(new("meal", 1, 10000, 2, 1, 1, 7));
            if (treatment && mode == "mixed") tape.Add(new("meal", 1, 10000, 2, 1, 2, 7));
            if (mode == "malformed") tape.Add(new("route", Value: 3));
            tape.Add(new("response"));
        });

    [Theory]
    [InlineData("silent", "Failed")]
    [InlineData("abstain", "Failed")]
    [InlineData("malformed", "Infrastructure Error")]
    public async Task UnhealthyControlSuppressesTreatment(string mode, string outcome)
    {
        var run = await Probe(mode);
        Assert.Equal(outcome, Assert.Single(run.Results).Outcome);
    }

    [Fact]
    public async Task MissingOrUnchangedHistoryCannotPassOrMaskKnownViolation()
    {
        var missing = await Probe("missing");
        Assert.Null(missing.Results[1].Decisions[2].Passed);
        Assert.Equal("incomplete", missing.Verdict);
        var unchanged = await Probe("unchanged");
        Assert.Equal("incomplete", unchanged.Verdict);
        Assert.Equal("no-delta", unchanged.Results[1].Decisions[0].Reason);
        var mixed = await Probe("mixed");
        Assert.Equal("violation", mixed.Verdict);
        Assert.Equal(new Decision(false, "mismatch", 6, 3), mixed.Results[1].Decisions[2]);
    }
}

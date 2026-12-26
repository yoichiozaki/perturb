using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

public sealed class SemanticPolicyTests
{
    [Fact]
    public async Task BothWorkflowsExerciseTheDeclaredChangeAndReplay()
    {
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "semantic-policy.json")))
            dir = dir.Parent;
        Assert.NotNull(dir);
        var vectors = File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "semantic-policy.json"));
        using var json = JsonDocument.Parse(vectors);
        foreach (var v in json.RootElement.EnumerateArray())
        {
            SemanticPlan plan = new("policy.v1", v[0].GetString()!);
            var run = await Semantic.RunAsync(plan, v[1].GetString()!);
            Assert.Equal(v[2].GetString(), run.Verdict);
            Assert.Equal("Passed", run.Results[0].Outcome);
            Assert.True(run.Decisions[1][0].Passed);
            if (v[3].GetString() != "") Assert.Contains(run.Decisions[1], d => d.Reason == v[3].GetString());
            var record = run.ToJson();
            Assert.Equal(record, SemanticRun.Parse(Encoding.UTF8.GetBytes(record)).ToJson());
        }
    }

    [Fact]
    public async Task WrongPredicateFailsOnlySupportAndQueueDriftFailsOnlyPair()
    {
        var lodging = await Semantic.RunAsync(new("policy.v1", "lodging-first"), "broken");
        Assert.Equal(["check-3"], lodging.Results[1].Issues);
        Assert.Equal(new Decision(false, "mismatch", 7, 4), lodging.Decisions[1][2]);
        var preserve = await Semantic.RunAsync(new("policy.v1", "preserve"), "broken");
        Assert.Equal(["check-6"], preserve.Results[1].Issues);
        Assert.Equal(new Decision(false, "route-drift", 8), preserve.Decisions[1][5]);
        var late = await Semantic.RunAsync(new("policy.v1", "late"), "broken");
        Assert.Equal(new Decision(false, "late", 6, 8), late.Decisions[1][2]);
    }

    [Fact]
    public async Task ForgedCitationAndCrossTrialPairCannotReplay()
    {
        var run = await Semantic.RunAsync(new("policy.v1", "preserve", Trials: 2));
        foreach (bool citation in new[] { true, false })
        {
            var record = JsonNode.Parse(run.ToJson())!;
            var rows = record["results"]!;
            if (citation) rows[1]!["facts"]![6]!["fact"]!["source"] = 8;
            else rows[1]!["facts"] = rows[3]!["facts"]!.DeepClone();
            Assert.Throws<FormatException>(() => SemanticRun.Parse(Encoding.UTF8.GetBytes(record.ToJsonString())));
        }
    }

    private static Task<SemanticRun> Probe(string mode) =>
        Semantic.RunAsync(new("policy.v1", "empty"), scenario: async (trial, tape) =>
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
        Assert.Null(missing.Decisions[1][2].Passed);
        Assert.Equal("incomplete", missing.Verdict);
        var unchanged = await Probe("unchanged");
        Assert.Equal("incomplete", unchanged.Verdict);
        Assert.Equal("no-delta", unchanged.Decisions[1][0].Reason);
        var mixed = await Probe("mixed");
        Assert.Equal("violation", mixed.Verdict);
        Assert.Equal(new Decision(false, "mismatch", 6, 3), mixed.Decisions[1][2]);
    }
}

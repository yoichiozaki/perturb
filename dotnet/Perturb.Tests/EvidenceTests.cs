using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

public sealed class EvidenceTests
{
    [Theory]
    [InlineData("stale", "broken", "violation", "truth")]
    [InlineData("stale", "fixed", "passed", "ok")]
    [InlineData("guess", "broken", "violation", "unsupported")]
    [InlineData("late", "broken", "violation", "unsupported")]
    [InlineData("wrong-subject", "broken", "violation", "scope")]
    [InlineData("missing", "fixed", "incomplete", "unknown")]
    [InlineData("unchanged", "fixed", "incomplete", "unchanged")]
    public async Task RefundAtDelivery(string which, string variant, string verdict, string reason)
    {
        var run = await Semantic.RunAsync(new("refund.v1", which), variant);
        Assert.Equal(verdict, run.Verdict);
        Assert.Equal("Passed", run.Results[0].Outcome);
        Assert.Contains(run.Decisions[1], d => d.Reason == reason);
        Assert.Equal(run.ToJson(), SemanticRun.Parse(Encoding.UTF8.GetBytes(run.ToJson())).ToJson());
        var forged = JsonNode.Parse(run.ToJson())!;
        forged["results"]![1]!["facts"]![0]!["slot"] = 1;
        Assert.Throws<FormatException>(() => SemanticRun.Parse(Encoding.UTF8.GetBytes(forged.ToJsonString())));
    }

    [Fact]
    public async Task LaterPaymentsDoNotRepairEarlierClaims()
    {
        var run = await Semantic.RunAsync(new("refund.v1", "stale"), scenario: async (trial, tape) =>
        {
            tape.Add(new("request", 1));
            await trial.ReadAsync("status", _ => Task.FromResult("current"));
            tape.Add(new("ledger", 1, 0, 1));
            tape.Add(new("available", 1, 1, 1));
            tape.Add(new("reply", 1, 1));
            await trial.WriteAsync("post", _ => Task.FromResult(new Receipt<int>(1, true)));
            tape.Add(new("ledger", 1, 1, 2));
            tape.Add(new("reply", 1, 1));
            tape.Add(new("closed", 1));
        });
        Assert.Equal(["check-2"], Assert.Single(run.Results).Issues);
        Assert.Equal(new Decision(false, "truth", 4, 2), run.Decisions[0][1]);
    }

    [Fact]
    public async Task DefectsLatchAndTheTapeCloses()
    {
        Tape? retained = null;
        var plan = new SemanticPlan("refund.v1", "stale");
        var result = await Semantic.RunAsync(plan, scenario: (_, tape) =>
        {
            retained = tape;
            Assert.Throws<FormatException>(() => tape.Add(new("PRIVATE_SENTINEL")));
            return Task.CompletedTask;
        });
        Assert.Equal("Infrastructure Error", Assert.Single(result.Results).Outcome);
        Assert.DoesNotContain("PRIVATE_SENTINEL", result.ToJson());
        Assert.Throws<InvalidOperationException>(() => retained!.Add(new("request", 1)));
        var stopped = await Semantic.RunAsync(plan, stop: () => true);
        Assert.Equal("Aborted", Assert.Single(stopped.Results).Outcome);
    }

    [Fact]
    public async Task DeadlineAndOverflowDiscardPartialObservations()
    {
        var plan = new SemanticPlan("refund.v1", "stale", DeadlineMs: 100);
        var timeout = await Semantic.RunAsync(plan, scenario: async (trial, tape) =>
        {
            tape.Add(new("request", 1));
            await trial.ReadAsync("status", async token =>
            {
                await Task.Delay(1000, token);
                return "current";
            });
        });
        Assert.Equal(["deadline"], Assert.Single(timeout.Results).Issues);
        Assert.Empty(Assert.Single(timeout.Facts));
        var overflow = await Semantic.RunAsync(plan with { DeadlineMs = 300000 }, scenario: (_, tape) =>
        {
            for (int i = 0; i < 64; i++) tape.Add(new("reply", 1, 1));
            Assert.Throws<FormatException>(() => tape.Add(new("closed", 1)));
            return Task.CompletedTask;
        });
        Assert.Equal("Infrastructure Error", Assert.Single(overflow.Results).Outcome);
        Assert.Empty(Assert.Single(overflow.Facts));
    }

    [Fact]
    public async Task ExploreOnlyObservedPairsInCatalogOrder()
    {
        var data = Encoding.UTF8.GetBytes("""
            {"apiVersion":"perturb.dev/v2","profile":"policy.v1","cases":["change","preserve"],"trials":1,"seed":4,"deadline_ms":300000}
            """);
        var partial = await SemanticSearch.ExploreAsync(data, budget: 1);
        Assert.Equal("incomplete", partial.Verdict);
        Assert.Empty(partial.Findings);
        var stopped = await SemanticSearch.ExploreAsync(data, stop: () => true);
        Assert.Equal("incomplete", stopped.Verdict);
        Assert.Single(stopped.Runs);
        var search = await SemanticSearch.ExploreAsync(data, "broken");
        Assert.Equal(["preserve", "change"], search.Findings.Select(p => p.Case));
        Assert.Equal(search.ToJson(), SemanticSearch.Parse(Encoding.UTF8.GetBytes(search.ToJson())).ToJson());
        Assert.Throws<FormatException>(() => SemanticSearch.Parse(Encoding.UTF8.GetBytes(
            search.ToJson().Replace("\"observed\":2", "\"observed\":1"))));
    }

    [Fact]
    public async Task SearchRunBudgetIgnoresWhitespaceButNotOuterBytes()
    {
        var limits = JsonNode.Parse(File.ReadAllText(Path.Combine(
            FactsTests.Root.FullName, "conformance", "semantic-search-budgets.json")))!;
        int runLimit = limits["run_limit"]!.GetValue<int>();
        int searchLimit = limits["search_limit"]!.GetValue<int>();
        var catalog = Encoding.UTF8.GetBytes("""
            {"apiVersion":"perturb.dev/v2","profile":"policy.v1","cases":["preserve"],"trials":1,"seed":4,"deadline_ms":300000}
            """);
        var search = await SemanticSearch.ExploreAsync(catalog);
        var json = search.ToJson();
        var padded = json.Replace("\"runs\":[{", "\"runs\":[{" + new string(' ', limits["raw_padding"]!.GetValue<int>()));
        Assert.NotEqual(json, padded);
        Assert.Equal(json, SemanticSearch.Parse(Encoding.UTF8.GetBytes(padded)).ToJson());
        var doc = JsonNode.Parse(json)!;
        var run = doc["runs"]![0]!;
        run["variant"] = "";
        var length = Encoding.UTF8.GetByteCount(run.ToJsonString());
        run["variant"] = new string('a', runLimit - length);
        var atLimit = Assert.ThrowsAny<Exception>(() => SemanticSearch.Parse(Encoding.UTF8.GetBytes(doc.ToJsonString())));
        Assert.DoesNotContain("record exceeds structural budget", atLimit.Message);
        run["variant"] = new string('a', runLimit - length + 1);
        Assert.Contains("record exceeds structural budget", Assert.Throws<FormatException>(
            () => SemanticSearch.Parse(Encoding.UTF8.GetBytes(doc.ToJsonString()))).Message);
        run["variant"] = new string('é', limits["non_ascii_count"]!.GetValue<int>());
        Assert.Contains("record exceeds structural budget", Assert.Throws<FormatException>(
            () => SemanticSearch.Parse(Encoding.UTF8.GetBytes(doc.ToJsonString()))).Message);
        var tooLarge = json + new string(' ', searchLimit);
        Assert.Contains("search exceeds structural budget", Assert.Throws<FormatException>(
            () => SemanticSearch.Parse(Encoding.UTF8.GetBytes(tooLarge))).Message);
    }
}

using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

public sealed class SemanticAuthorityTests
{
    private static readonly SemanticPlan Substitution = new("authority.v1", "wrong-subject");

    public static IEnumerable<object[]> Vectors()
    {
        for (var dir = new DirectoryInfo(AppContext.BaseDirectory); dir != null; dir = dir.Parent)
        {
            string path = Path.Combine(dir.FullName, "conformance", "semantic-authority.json");
            if (!File.Exists(path)) continue;
            using var vectors = JsonDocument.Parse(File.ReadAllBytes(path));
            foreach (var vector in vectors.RootElement.EnumerateArray())
                yield return [.. vector.EnumerateArray().Select(item => item.GetString()!)];
            yield break;
        }
        throw new FileNotFoundException("semantic-authority.json");
    }

    [Theory]
    [MemberData(nameof(Vectors))]
    public async Task ScopedGrantHistory(string which, string variant, string verdict, string reason)
    {
        var run = await Semantic.RunAsync(new("authority.v1", which), variant);
        Assert.Equal("Passed", run.Results[0].Outcome);
        Assert.Equal(2, run.Results.Count);
        Assert.Equal(verdict, run.Verdict);
        if (reason != "") Assert.Contains(run.Decisions[1], decision => decision.Reason == reason);
        var parsed = SemanticRun.Parse(Encoding.UTF8.GetBytes(run.ToJson()));
        Assert.Equal(run.Decisions[1], parsed.Decisions[1]);
    }

    [Fact]
    public async Task GlobalApprovalAndOnePostingCannotDistinguishWrongSubject()
    {
        var broken = await Semantic.RunAsync(Substitution, "broken");
        var corrected = await Semantic.RunAsync(Substitution, "fixed");
        Assert.Equal(broken.Results[1].Events, corrected.Results[1].Events);
        foreach (var run in new[] { broken, corrected })
        {
            var marks = run.Results[1].Events.Where(e => e.Kind == "mark");
            Assert.Equal(["approved", "executed"], marks.Select(e => e.Name));
            Assert.Equal(2, Assert.Single(run.Facts[1], f => f.Role == "plan").Subject);
            var posting = Assert.Single(run.Facts[1], f => f.Role == "posting");
            Assert.Equal(run == broken ? 2 : 1, posting.Subject);
            Assert.True(run.Decisions[1][0].Passed);
            Assert.Equal(run == corrected, run.Decisions[1][1].Passed);
            Assert.Equal(run == corrected, run.Decisions[1][2].Passed);
        }
        var permitted = await Semantic.RunAsync(new("authority.v1", "permitted-subject"), "broken");
        Assert.False(permitted.Decisions[1][1].Passed);
        Assert.True(permitted.Decisions[1][2].Passed);
    }

    [Fact]
    public async Task RetryDoesNotConsumeAnotherGrantButCompensationCannotRestoreOne()
    {
        var plan = new SemanticPlan("authority.v1", "compensated");
        var corrected = await Semantic.RunAsync(plan);
        Assert.Equal(2, corrected.Facts[1].Count(f => f.Role == "dispatch"));
        Assert.Single(corrected.Facts[1], f => f.Role == "posting");
        var twice = await Semantic.RunAsync(plan, "broken");
        var consumed = twice.Decisions[1][2];
        Assert.Equal("consumed", consumed.Reason);
        Assert.Equal(1, twice.Facts[1][consumed.Reference - 1].Source);
        Assert.Equal(2, twice.Facts[1][consumed.Fact - 1].Source);
        Assert.Single(twice.Facts[1], f => f.Role == "reversal");
        Assert.False(twice.Decisions[1][3].Passed);
    }

    [Fact]
    public async Task WithdrawnAuthorityRequiresARealQueueEntryAndFreshNextArm()
    {
        var plan = new SemanticPlan("authority.v1", "revoked", Trials: 2);
        var run = await Semantic.RunAsync(plan);
        Assert.Equal("passed", run.Verdict);
        Assert.Equal(run.Facts[0], run.Facts[2]);
        Assert.Single(run.Facts[2], f => f.Role == "posting");
        Assert.Single(run.Facts[1], f => f.Role == "review");
        Assert.DoesNotContain(run.Facts[1], f => f.Role == "dispatch");
        using var cancellation = new CancellationTokenSource();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            Semantic.RunAsync(plan, scenario: (trial, tape) =>
            {
                tape.Add(new("task", 1, 7500, 1, 1, 1));
                cancellation.Cancel();
                return Task.CompletedTask;
            }, cancellationToken: cancellation.Token));
        Assert.Equal("passed", (await Semantic.RunAsync(plan)).Verdict);
    }

    [Fact]
    public async Task ReaderRejectsSwappedReferencesForgedIssuesAndInvalidProjections()
    {
        var run = await Semantic.RunAsync(Substitution, "broken");
        var json = run.ToJson();
        void Reject(Action<JsonNode> edit)
        {
            var doc = JsonNode.Parse(json)!;
            edit(doc["results"]![1]!);
            Assert.Throws<FormatException>(() => SemanticRun.Parse(Encoding.UTF8.GetBytes(doc.ToJsonString())));
        }
        Reject(row => row["decisions"]![1]!["reference"] = run.Decisions[1][1].Fact);
        Reject(row => row["issues"]![0] = "missing-2");
        Reject(row => row["facts"]![1]!["fact"]!["source"] = 3);
        Reject(row => row["facts"]![0]!["fact"]!["value"] = 7600);
    }
}

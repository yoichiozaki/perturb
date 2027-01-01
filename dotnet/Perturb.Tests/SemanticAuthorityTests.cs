using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

public sealed class SemanticAuthorityTests
{
    [Fact]
    public async Task GlobalApprovalAndOnePostingCannotDistinguishWrongSubject()
    {
        var broken = (await Profiled.RunAsync("authority.v1", "wrong-subject", "broken")).Results[1];
        var corrected = (await Profiled.RunAsync("authority.v1", "wrong-subject")).Results[1];
        Assert.Equal(broken.Events, corrected.Events);
        foreach (var (row, right) in new[] { (broken, false), (corrected, true) })
        {
            var marks = row.Events.Where(e => e.Kind == "mark");
            Assert.Equal(["approved", "executed"], marks.Select(e => e.Name));
            Assert.Equal(2, Assert.Single(row.Facts, f => f.Role == "plan").Subject);
            var posting = Assert.Single(row.Facts, f => f.Role == "posting");
            Assert.Equal(right ? 1 : 2, posting.Subject);
            Assert.True(row.Decisions[0].Passed);
            Assert.Equal(right, row.Decisions[1].Passed);
            Assert.Equal(right, row.Decisions[2].Passed);
        }
        var permitted = (await Profiled.RunAsync("authority.v1", "permitted-subject", "broken")).Results[1];
        Assert.False(permitted.Decisions[1].Passed);
        Assert.True(permitted.Decisions[2].Passed);
    }

    [Fact]
    public async Task RetryDoesNotConsumeAnotherGrantButCompensationCannotRestoreOne()
    {
        var corrected = (await Profiled.RunAsync("authority.v1", "compensated")).Results[1];
        Assert.Equal(2, corrected.Facts.Count(f => f.Role == "dispatch"));
        Assert.Single(corrected.Facts, f => f.Role == "posting");
        var twice = (await Profiled.RunAsync("authority.v1", "compensated", "broken")).Results[1];
        var consumed = twice.Decisions[2];
        Assert.Equal("consumed", consumed.Reason);
        Assert.Equal(1, twice.Facts[consumed.Reference - 1].Source);
        Assert.Equal(2, twice.Facts[consumed.Fact - 1].Source);
        Assert.Single(twice.Facts, f => f.Role == "reversal");
        Assert.False(twice.Decisions[3].Passed);
    }

    [Fact]
    public async Task WithdrawnAuthorityRequiresARealQueueEntryAndFreshNextArm()
    {
        var run = await Profiled.RunAsync("authority.v1", "revoked", trials: 2);
        Assert.Equal("passed", run.Verdict);
        Assert.Equal(run.Results[0].Facts, run.Results[2].Facts);
        Assert.Single(run.Results[2].Facts, f => f.Role == "posting");
        Assert.Single(run.Results[1].Facts, f => f.Role == "review");
        Assert.DoesNotContain(run.Results[1].Facts, f => f.Role == "dispatch");
        using var cancellation = new CancellationTokenSource();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            Profiled.RunAsync("authority.v1", "revoked", trials: 2, scenario: (trial, tape) =>
            {
                tape.Add(new("task", 1, 7500, 1, 1, 1));
                cancellation.Cancel();
                return Task.CompletedTask;
            }, cancellationToken: cancellation.Token));
        Assert.Equal("passed", (await Profiled.RunAsync("authority.v1", "revoked", trials: 2)).Verdict);
    }

    [Fact]
    public void ReaderRejectsSwappedReferencesForgedIssuesAndInvalidProjections()
    {
        var run = Profiled.Frozen("authority-wrong-subject-broken");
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

using System.Text.Json;
using Xunit;

namespace Perturb.Tests;

public sealed class ExploreTests
{
    private sealed class Body(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial);
    }

    private static Runner Probe(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body,
        IReadOnlyDictionary<string, FaultHandler>? faults = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind>
        {
            ["get"] = OperationKind.Read,
            ["backup"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
            ["tell"] = OperationKind.Call
        }, _ => new Body(body));
        return new Runner(registry, faults);
    }

    private static Experiment Plan(Check check, params Fault[] faults) =>
        Experiment.Create("probe", "probe", "Explore the probe.", faults, [check]);

    private static IReadOnlyDictionary<string, int> Count(string metric, int value) =>
        new Dictionary<string, int> { [metric] = value };

    private static string[] Short(Candidate c) =>
        [c.Verdict, .. c.Faults.Select(f => $"{f.Kind} {f.Operation} {f.Invocation}")];

    private static Task<string> Ok(CancellationToken _) => Task.FromResult("ok");

    [Fact]
    public async Task AFindingNeedsTheDepthThatRevealsIt()
    {
        var runner = Probe(async t =>
        {
            try { await t.ReadAsync("get", Ok); }
            catch (InjectedFault)
            {
                try { await t.ReadAsync("backup", Ok); }
                catch (InjectedFault) { return Count("served", 0); }
            }
            return Count("served", 1);
        });
        var plan = Plan(new Check("min", "served", 1), new Fault("get", "fail"));
        var shallow = await runner.ExploreAsync(plan, depth: 1);
        Assert.Equal("passed", shallow.Verdict);
        Assert.Equal([["passed", "fail get 1"], ["passed", "timeout get 1"]], shallow.Candidates.Select(Short));
        var deep = await runner.ExploreAsync(plan);
        Assert.Equal("violation", deep.Verdict);
        Assert.Equal(
        [
            ["violation", "fail get 1", "fail backup 1"],
            ["violation", "fail get 1", "timeout backup 1"],
            ["violation", "timeout get 1", "fail backup 1"],
            ["violation", "timeout get 1", "timeout backup 1"]
        ], deep.Candidates.Skip(2).Select(Short));
        Assert.All(deep.Findings, finding => Assert.Equal(2, finding.Faults.Count));
    }

    [Fact]
    public async Task FindingsAreMinimalSoASupersetNeverRuns()
    {
        var runner = Probe(async t =>
        {
            try { await t.ReadAsync("get", Ok); }
            catch (InjectedFault) { t.Mark("degraded"); }
            await t.CallAsync("tell", Ok);
            return Count("count", 0);
        });
        var found = await runner.ExploreAsync(Plan(new Check("max", "count", 0), new Fault("get", "fail")));
        // Fail or time out the unguarded call: each is a finding on its own, so the pairs that add a handled lookup
        // failure to it are not minimal and never run.
        Assert.Equal(
        [
            ["passed", "fail get 1"],
            ["passed", "timeout get 1"],
            ["violation", "fail tell 1"],
            ["violation", "timeout tell 1"]
        ], found.Candidates.Select(Short));
        Assert.True(found.Complete);
        Assert.Equal(["unhandled"], found.Candidates[2].Issues);
    }

    [Fact]
    public async Task EachEffectGoesOnlyWhereItCanFire()
    {
        var runner = Probe(async t =>
        {
            Func<Task>[] steps =
            [
                () => t.ReadAsync("get", Ok),
                () => t.WriteAsync("post", _ => Task.FromResult(new Receipt<bool>(true, true))),
                () => t.WriteAsync("post", _ => Task.FromResult(new Receipt<bool>(true, false)))
            ];
            foreach (var step in steps)
            {
                try { await step(); }
                catch (InjectedFault) { t.Mark("lost"); }
            }
            return Count("count", 0);
        });
        var found = await runner.ExploreAsync(Plan(new Check("max", "count", 0),
            new Fault("get", "replace", Value: "stale"), new Fault("post", "delay", Ms: 5)), depth: 1);
        // Signals go everywhere they can fire; the definition's effects keep their operation, and response_loss needs a
        // commit.
        Assert.Equal(
        [
            "fail get 1", "timeout get 1", "replace get 1",
            "fail post 1", "timeout post 1", "response_loss post 1", "delay post 1",
            "fail post 2", "timeout post 2", "delay post 2"
        ], found.Candidates.Select(c => Short(c)[1]));
        Assert.Equal(("passed", true), (found.Verdict, found.Complete));
    }

    [Fact]
    public async Task ACustomFaultIsExploredOnItsOwnOperation()
    {
        var runner = Probe(async t =>
        {
            foreach (string operation in new[] { "get", "backup" })
            {
                try { await t.ReadAsync(operation, Ok); }
                catch (InjectedFault) { t.Mark("lost"); }
            }
            return Count("count", 0);
        }, new Dictionary<string, FaultHandler> { ["stale"] = (_, _) => ValueTask.FromResult(FaultEffect.Fail) });
        var plan = Experiment.Create("probe", "probe", "Explore the probe.", [new Fault("get", "stale")],
            [new Check("max", "count", 0)], customFaults: new HashSet<string> { "stale" });
        var found = await runner.ExploreAsync(plan, depth: 1);
        Assert.Equal(
        [
            ["passed", "fail get 1"],
            ["passed", "timeout get 1"],
            ["passed", "stale get 1"],
            ["passed", "fail backup 1"],
            ["passed", "timeout backup 1"]
        ], found.Candidates.Select(Short));
    }

    [Fact]
    public async Task AFailingControlEndsTheSearchBeforeAnyFault()
    {
        var runner = Probe(_ => Task.FromResult(Count("count", 2)));
        var plan = Plan(new Check("max", "count", 1), new Fault("get", "fail"));
        var found = await runner.ExploreAsync(plan);
        Assert.Equal(("violation", "violation"), (found.Control, found.Verdict));
        Assert.Empty(found.Candidates);
        await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => runner.ExploreAsync(plan, depth: 0));
        await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => runner.ExploreAsync(plan, depth: 17));
        await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() => runner.ExploreAsync(plan, budget: 0));
    }

    [Fact]
    public async Task EvidenceIsTheFirstTrialThatShowsTheVerdict()
    {
        var runner = Probe(async t =>
        {
            try { await t.ReadAsync("get", Ok); }
            catch (InjectedFault)
            {
                if (t.Number == 1) t.Mark("degraded");
                else return new Dictionary<string, int> { ["zeta"] = 1, ["count"] = 1 };
            }
            return new Dictionary<string, int> { ["zeta"] = 1, ["count"] = 0 };
        });
        var plan = Experiment.Create("probe", "probe", "Explore the probe.", [new Fault("get", "fail")],
            [new Check("max", "count", 0)], trials: 3);
        var found = await runner.ExploreAsync(plan, depth: 1);
        Assert.Equal([(2, "control", "Passed"), (2, "treatment", "Failed")],
            found.Candidates[0].Evidence.Select(r => (r.Trial, r.Arm, r.Outcome)));
        using var document = JsonDocument.Parse(found.ToJson());
        var row = document.RootElement.GetProperty("candidates")[0].GetProperty("evidence")[1];
        Assert.Equal(["trial", "arm", "outcome", "issues", "metrics", "events"], row.EnumerateObject().Select(p => p.Name));
        Assert.Equal(["count", "zeta"], row.GetProperty("metrics").EnumerateObject().Select(p => p.Name));
        Assert.Equal(["seq=2", "kind=inject", "name=fail", "agent=agent", "rule=1"],
            row.GetProperty("events")[1].EnumerateObject().Select(p => $"{p.Name}={p.Value}"));

        // The treatment takes another path, so a fault on the lookup misses.
        var avoids = Probe(async t =>
        {
            if (t.Arm == "control") await t.ReadAsync("get", Ok);
            return Count("count", 0);
        });
        var missed = await avoids.ExploreAsync(Plan(new Check("max", "count", 0), new Fault("get", "fail")));
        Assert.Equal("incomplete", missed.Candidates[0].Verdict);
        Assert.Equal(["miss-1"], missed.Candidates[0].Issues);
        Assert.Equal([("control", "Passed"), ("treatment", "Not Exercised")],
            missed.Candidates[0].Evidence.Select(r => (r.Arm, r.Outcome)));
        // A pass shows its first trial, so a reviewer sees how the agent recovered.
        var handled = Probe(async t =>
        {
            try { await t.ReadAsync("get", Ok); }
            catch (InjectedFault) { t.Mark("degraded"); }
            return Count("count", 0);
        });
        var passed = await handled.ExploreAsync(Experiment.Create("probe", "probe", "Explore the probe.",
            [new Fault("get", "fail")], [new Check("max", "count", 0)], trials: 2));
        Assert.Equal(["passed", "passed"], passed.Candidates.Select(c => c.Verdict));
        Assert.All(passed.Candidates, c => Assert.Equal([(1, "control", "Passed"), (1, "treatment", "Passed")],
            c.Evidence.Select(r => (r.Trial, r.Arm, r.Outcome))));
    }

    [Fact]
    public async Task WritingAnExplorationReplacesItsFindingsAndRefusesOtherEvidence()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        using var reader = new StreamReader(typeof(ExploreTests).Assembly.GetManifestResourceStream("refund.json")!);
        var plan = runner.Parse(await reader.ReadToEndAsync());
        string directory = Path.Combine(Path.GetTempPath(), $"perturb-explore-{Guid.NewGuid():N}");
        try
        {
            var many = await runner.ExploreAsync(plan, "fixed");
            Reports.WriteExploration(many, directory);
            Assert.Equal(14, Directory.GetFiles(directory, "finding-*.json").Length);
            var finding = Experiment.Parse(File.ReadAllText(Path.Combine(directory, "finding-14.json")));
            Assert.Equal("refund-acknowledgement-loss-finding-14", finding.Name);
            var few = await runner.ExploreAsync(plan, "fixed", depth: 1);
            Reports.WriteExploration(few, directory);
            Assert.Equal(["finding-1.json", "finding-2.json"],
                Directory.GetFiles(directory, "finding-*.json").Select(Path.GetFileName).Order());
            using var document = JsonDocument.Parse(File.ReadAllText(Path.Combine(directory, "explore.json")));
            Assert.Equal([1, 2], document.RootElement.GetProperty("findings").EnumerateArray().Select(n => n.GetInt32()));
            // The report embeds the same document, with "<" escaped for the script element.
            string page = File.ReadAllText(Path.Combine(directory, "explore.html"));
            string embedded = page.Split("id=\"perturb-data\">", 2)[1].Split("</script>", 2)[0];
            Assert.DoesNotContain("<", embedded);
            using var copy = JsonDocument.Parse(embedded);
            Assert.True(JsonElement.DeepEquals(document.RootElement, copy.RootElement));
            File.WriteAllText(Path.Combine(directory, "pool.json"), "{}");
            Assert.Throws<ArgumentException>(() => Reports.WriteExploration(few, directory));
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }
}

using System.Collections.Concurrent;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

/// <summary>Tests that change process-wide state, such as <c>PERTURB_STOP</c>, which every runner in the process
/// reads. They run alone, after the parallel collections, so no other test's runner sees the change.</summary>
[CollectionDefinition(nameof(ProcessEnvironment), DisableParallelization = true)]
public sealed class ProcessEnvironment;

[Collection(nameof(ProcessEnvironment))]
public sealed class ExploreTests
{
    private sealed class Body(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body, Func<Trial, Task>? ended = null)
        : IScenario
    {
        private Trial? ran;

        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(ran = trial);

        public async ValueTask DisposeAsync()
        {
            if (ended is not null) await ended(ran!);
        }
    }

    private static Runner Probe(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body,
        IReadOnlyDictionary<string, FaultHandler>? faults = null, Func<bool>? stop = null,
        Func<Trial, Task>? ended = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind>
        {
            ["get"] = OperationKind.Read,
            ["backup"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
            ["tell"] = OperationKind.Call
        }, _ => new Body(body, ended));
        return new Runner(registry, faults, stop: stop);
    }

    private static Experiment Plan(Check check, params Fault[] faults) =>
        Experiment.Create("probe", "probe", "Explore the probe.", faults, [check]);

    private static Experiment PlanV3(Check check, params Fault[] faults) =>
        Experiment.Create("probe", "probe", "Explore the probe.", faults, [check], apiVersion: Experiment.V3,
            sampling: "scripted");

    private static IReadOnlyDictionary<string, int> Count(string metric, int value) =>
        new Dictionary<string, int> { [metric] = value };

    private static string[] Short(Candidate c) =>
        [c.Verdict, .. c.Faults.Select(f => $"{f.Kind} {f.Operation} {f.Invocation}")];

    private static Task<string> Ok(CancellationToken _) => Task.FromResult("ok");

    [Fact]
    public async Task SearchHalt()
    {
        var vector = JsonNode.Parse(File.ReadAllBytes(Conformance("search-halt.json")))!;
        var plan = Experiment.Parse(File.ReadAllBytes(Repository(vector["plan"]!.GetValue<string>().Split('/'))));
        int depth = vector["depth"]!.GetValue<int>();
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var whole = await runner.ExploreAsync(plan, depth: depth, work: 8);
        var documents = new Dictionary<string, JsonNode>();
        foreach (var item in vector["cases"]!.AsArray().OfType<JsonObject>())
        {
            string name = item["name"]!.GetValue<string>();
            int? stop = (int?)item["stop"], poll = (int?)item["stopPoll"], work = (int?)item["work"];
            Task<Exploration> Run(int parallel)
            {
                int recorded = 0, polls = 0;
                bool Stopped() => Volatile.Read(ref recorded) == stop ||
                    (recorded > 0 && Interlocked.Increment(ref polls) == poll);
                return new Runner(ScenarioRegistry.BuiltIns(), stop: Stopped).ExploreAsync(plan, depth: depth,
                    budget: (int?)item["budget"] ?? 256, work: work, parallel: parallel,
                    progress: count => Volatile.Write(ref recorded, count));
            }
            Exploration found;
            try
            {
                BoundaryTests.SearchLimit.Value = (int?)item["limit"];
                var serial = await Run(1);
                found = await Run(8);
                Assert.Equal(serial.ToJson(), found.ToJson());
            }
            finally
            {
                BoundaryTests.SearchLimit.Value = null;
            }
            documents[name] = JsonNode.Parse(found.ToJson())!;
            Assert.Equal((string?)item["halt"], found.Halt);
            Assert.Equal(item["halt"] is null, found.Complete);
            Assert.Equal(work, found.Work);
            Assert.Equal((int?)item["stoppedAt"], found.StoppedAt);
            var b = found.Boundary!;
            Assert.Equal(((int)item["attempted"]!, (int)item["incompatible"]!), (b.Attempted, b.Incompatible));
            int pending = (int)item["pending"]!;
            Assert.Equal((item.ContainsKey("budget") ? pending : 0, item.ContainsKey("limit") ? pending : 0,
                stop.HasValue ? pending : 0), (b.Budget, b.Size, b.Stopped));
            Assert.Equal(b.Attempted + pending, b.Eligible);
            var saved = Exploration.Parse(Encoding.UTF8.GetBytes(found.ToJson()));
            Assert.Equal(found.ToJson(), saved.ToJson());
            Assert.Equal(found.Examined, saved.Examined);
            if (!found.Complete)
            {
                var resumed = await runner.ExploreAsync(plan, depth: depth, parallel: 8, resume: saved,
                    work: work == 8 ? null : 8);
                Assert.Equal(whole.ToJson(), resumed.ToJson());
            }
            if (name == "work")
            {
                Assert.Equal(found.ToJson(), (await runner.ExploreAsync(plan, depth: depth, resume: saved)).ToJson());
                var error = await Assert.ThrowsAsync<ArgumentException>(() =>
                    runner.ExploreAsync(plan, depth: depth, resume: saved, work: 3));
                Assert.Equal((string?)vector["resumeError"], error.Message);
            }
        }

        static string Refused(JsonNode doc) => Assert.Throws<FormatException>(() =>
            Exploration.Parse(Encoding.UTF8.GetBytes(doc.ToJsonString()))).Message;
        foreach (var edit in vector["forgeries"]!.AsArray().OfType<JsonObject>())
        {
            var doc = documents[edit["case"]!.GetValue<string>()].DeepClone().AsObject();
            if (edit["remove"] is { } removed) doc.Remove(removed.GetValue<string>());
            if (edit["set"] is JsonObject values)
                foreach (var (key, value) in values) doc[key] = value?.DeepClone();
            Assert.Equal((string?)vector["haltError"], Refused(doc));
        }
        foreach (var invalid in vector["invalidWork"]!.AsArray())
        {
            var doc = documents["exact"].DeepClone();
            doc["work"] = invalid?.DeepClone();
            Assert.Equal((string?)vector["rangeError"], Refused(doc));
            if (invalid is JsonValue value && value.TryGetValue<int>(out int number))
            {
                var error = await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() =>
                    runner.ExploreAsync(plan, work: number));
                Assert.Equal((string?)vector["rangeError"], error.Message);
            }
        }
        await Assert.ThrowsAsync<ArgumentException>(() =>
            runner.ExploreAsync(Experiment.Parse(File.ReadAllBytes(Repository("experiments", "explore", "refund.json"))), work: 1));

        foreach (var (variant, refunds) in new[] { ("broken", 2), ("fixed", 1) })
        {
            var early = await runner.ExploreAsync(plan, variant, depth, work: 6);
            Assert.Equal(("work", "incomplete", 0), (early.Halt, early.Verdict, early.Findings.Count));
            var found = await runner.ExploreAsync(plan, variant, depth, work: 7, parallel: 8);
            var last = found.Candidates[^1];
            Assert.Equal(("response_loss", 1, refunds),
                (last.Faults[0].Kind, last.Exposed, last.Evidence[^1].Metrics["refunds"]));
            Assert.Equal(("work", refunds == 2 ? "violation" : "incomplete"), (found.Halt, found.Verdict));
            Assert.Equal(refunds == 2 ? "violation" : "passed",
                (await runner.ExploreAsync(plan, variant, depth, work: 8)).Verdict);
        }
    }

    [Fact]
    public async Task SearchHaltBoundsAnAlreadyStoppedDrain()
    {
        var item = JsonNode.Parse(File.ReadAllBytes(Conformance("search-halt.json")))!["longStop"]!;
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        Task<Exploration> Run(int parallel)
        {
            int recorded = 0;
            var runner = Probe(async trial =>
            {
                for (int i = 0; i < item["reads"]!.GetValue<int>(); i++)
                    try { await trial.ReadAsync("get", Ok); }
                    catch (InjectedFault) { }
                return Count("count", 0);
            }, stop: () => Volatile.Read(ref recorded) > 0);
            return runner.ExploreAsync(plan, "custom", depth: 1, parallel: parallel,
                progress: count => Volatile.Write(ref recorded, count));
        }
        var serial = await Run(1);
        var found = await Run(8);
        Assert.Equal(serial.ToJson(), found.ToJson());
        Assert.Equal(("stop", (int?)item["stoppedAt"]), (found.Halt, found.StoppedAt));
        Assert.Equal(((int)item["pending"]!, (int)item["incompatible"]!),
            (found.Boundary!.Stopped, found.Boundary.Incompatible));
        Assert.Equal(found.ToJson(), Exploration.Parse(Encoding.UTF8.GetBytes(found.ToJson())).ToJson());
    }

    [Fact]
    public async Task ParallelCandidatesMayFinishOutOfOrderButCommitInProposalOrder()
    {
        var failStarted = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var releaseFail = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var completed = new ConcurrentQueue<string>();
        var runner = Probe(async trial =>
        {
            try { await trial.ReadAsync("get", Ok); }
            catch (InjectedFault fault) when (trial.Arm == "treatment")
            {
                if (fault.Kind == "fail")
                {
                    failStarted.TrySetResult();
                    await releaseFail.Task.WaitAsync(TimeSpan.FromSeconds(5));
                    await Task.Delay(50);
                    completed.Enqueue(fault.Kind);
                }
                else if (fault.Kind == "timeout")
                {
                    await failStarted.Task.WaitAsync(TimeSpan.FromSeconds(5));
                    completed.Enqueue(fault.Kind);
                    releaseFail.TrySetResult();
                }
                else throw;
            }
            return Count("count", 0);
        });
        var result = await runner.ExploreAsync(
            Plan(new Check("max", "count", 0), new Fault("get", "fail")), "custom", depth: 1, budget: 2, parallel: 2);

        Assert.Equal(["timeout", "fail"], completed);
        Assert.Equal(["fail", "timeout"], result.Candidates.Select(c => c.Faults[0].Kind));
    }

    [Theory]
    [InlineData("size")]
    [InlineData("stop")]
    [InlineData("budget")]
    [InlineData("complete")]
    public async Task ParallelCutsMatchSerialPruning(string cut)
    {
        // The first fail prunes the lasting fail, even if a cut leaves the intervening timeout pending.
        // A buffered failure at backup, by contrast, must not prune its own lasting fail until committed.
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail", Limit: 2),
            new Fault("backup", "fail", Limit: 2));
        int committed = 0;
        var runner = Probe(async trial =>
        {
            try
            {
                await trial.ReadAsync("get", Ok);
                await trial.ReadAsync("backup", Ok);
            }
            catch (InjectedFault) { return Count("count", 1); }
            return Count("count", 0);
        }, stop: () => cut == "stop" && committed == 1);
        async Task<Exploration> Run(int parallel)
        {
            committed = 0;
            return await runner.ExploreAsync(plan, "custom", depth: 1, budget: cut == "budget" ? 1 : 8,
                parallel: parallel, progress: count => committed = count);
        }
        try
        {
            if (cut == "size")
            {
                var first = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 1);
                BoundaryTests.SearchLimit.Value = Encoding.UTF8.GetByteCount(JsonNode.Parse(first.ToJson())!.ToJsonString()) + 200;
            }
            var serial = await Run(1);
            var parallel = await Run(8);
            Assert.Equal(serial.ToJson(), parallel.ToJson());
            Assert.Equal(serial.ToJson(), Exploration.Parse(Encoding.UTF8.GetBytes(parallel.ToJson())).ToJson());
            var b = parallel.Boundary!;
            Assert.Equal(cut == "complete" ? (4, 2) : (1, 1), (b.Attempted, b.Superset));
            Assert.Equal((cut == "size" ? 4 : 0, cut == "stop" ? 4 : 0, cut == "budget" ? 4 : 0),
                (b.Size, b.Stopped, b.Budget));
        }
        finally
        {
            BoundaryTests.SearchLimit.Value = null;
        }
    }

    [Fact]
    public async Task CancellationStopsBufferedCommitsAndCompleteResume()
    {
        using var cancellation = new CancellationTokenSource();
        var runner = Probe(async trial =>
        {
            await trial.ReadAsync("get", Ok);
            return Count("count", 0);
        });
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        var complete = await runner.ExploreAsync(plan, "custom", depth: 1);
        Assert.True(complete.Complete);
        List<int> committed = [];
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            runner.ExploreAsync(plan, "custom", depth: 1, parallel: 8, cancellationToken: cancellation.Token,
                progress: count =>
                {
                    committed.Add(count);
                    cancellation.Cancel();
                }));
        Assert.Equal([1], committed);
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            runner.ExploreAsync(plan, "custom", depth: 1, resume: complete, cancellationToken: cancellation.Token));
    }

    [Fact]
    public async Task SharedParallelSearchFixtureMatchesCliSerialAndResume()
    {
        var vector = JsonNode.Parse(File.ReadAllText(Conformance("parallel-search.json")))!;
        string planPath = Repository(vector["plan"]!.GetValue<string>().Split('/'));
        string variant = vector["variant"]!.GetValue<string>();
        string depth = vector["depth"]!.GetValue<int>().ToString(System.Globalization.CultureInfo.InvariantCulture);
        string budget = vector["budget"]!.GetValue<int>().ToString(System.Globalization.CultureInfo.InvariantCulture);
        string cutBudget = vector["cutBudget"]!.GetValue<int>().ToString(System.Globalization.CultureInfo.InvariantCulture);
        string root = Path.Combine(AppContext.BaseDirectory, $"parallel-search-{Guid.NewGuid():N}");
        Directory.CreateDirectory(root);
        try
        {
            string serial = Path.Combine(root, "serial"), parallel = Path.Combine(root, "parallel");
            string cut = Path.Combine(root, "cut"), resumed = Path.Combine(root, "resumed");
            Assert.Equal(0, await Commands.ExecuteAsync(
                ["explore", planPath, "--variant", variant, "--depth", depth, "--budget", budget,
                    "--parallel", vector["serial"]!.GetValue<int>().ToString(), "--out", serial]));
            Assert.Equal(0, await Commands.ExecuteAsync(
                ["explore", planPath, "--variant", variant, "--depth", depth, "--budget", budget,
                    "--parallel", vector["parallel"]!.GetValue<int>().ToString(), "--out", parallel]));
            Assert.Equal(vector["candidates"]!.GetValue<int>(),
                Exploration.Parse(File.ReadAllBytes(Path.Combine(serial, "explore.json"))).Candidates.Count);
            Assert.Equal(File.ReadAllBytes(Path.Combine(serial, "explore.json")),
                File.ReadAllBytes(Path.Combine(parallel, "explore.json")));

            Assert.Equal(3, await Commands.ExecuteAsync(
                ["explore", planPath, "--variant", variant, "--depth", depth, "--budget", cutBudget,
                    "--parallel", vector["parallel"]!.GetValue<int>().ToString(), "--out", cut]));
            var partial = Exploration.Parse(File.ReadAllBytes(Path.Combine(cut, "explore.json")));
            Assert.Equal(20, partial.Candidates.Count);
            Assert.False(partial.Complete);
            Assert.Equal(0, await Commands.ExecuteAsync(
                ["explore", planPath, "--variant", variant, "--depth", depth, "--parallel",
                    vector["parallel"]!.GetValue<int>().ToString(), "--resume",
                    Path.Combine(cut, "explore.json"), "--out", resumed]));
            Assert.Equal(File.ReadAllBytes(Path.Combine(serial, "explore.json")),
                File.ReadAllBytes(Path.Combine(resumed, "explore.json")));

            foreach (string invalid in vector["invalidParallel"]!.AsArray().Select(v => v!.GetValue<string>()))
            {
                string rejected = Path.Combine(root, $"invalid-{invalid}");
                Assert.Equal(2, await Commands.ExecuteAsync(
                    ["explore", planPath, "--parallel", invalid, "--out", rejected]));
                Assert.False(Directory.Exists(rejected));
            }
        }
        finally
        {
            Directory.Delete(root, recursive: true);
        }
    }

    [Fact]
    public async Task ResumeReplaysANonemptyCutWithoutRerunningSavedCandidates()
    {
        int executions = 0;
        var runner = Probe(async trial =>
        {
            Interlocked.Increment(ref executions);
            await trial.ReadAsync("get", Ok);
            await trial.ReadAsync("backup", Ok);
            return Count("count", 0);
        });
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        await Assert.ThrowsAsync<ArgumentOutOfRangeException>(() =>
            runner.ExploreAsync(plan, "custom", parallel: 65));
        var cut = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 2);
        Assert.Equal(2, cut.Candidates.Count);
        Assert.False(cut.Complete);
        Assert.Equal(5, executions);
        var saved = Exploration.Parse(Encoding.UTF8.GetBytes(cut.ToJson()));

        await Assert.ThrowsAsync<ArgumentException>(() =>
            runner.ExploreAsync(plan, "broken", depth: 1, budget: 4, resume: saved));
        await Assert.ThrowsAsync<ArgumentException>(() =>
            runner.ExploreAsync(plan, "custom", depth: 2, budget: 4, resume: saved));
        await Assert.ThrowsAsync<ArgumentException>(() =>
            runner.ExploreAsync(plan, "custom", depth: 1, budget: 1, resume: saved));
        Assert.Equal(5, executions);

        var resumed = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 4, parallel: 2, resume: saved);
        Assert.Equal(9, executions);
        var uninterrupted = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 4);
        Assert.Equal(uninterrupted.ToJson(), resumed.ToJson());

        int beforeCompleteResume = executions;
        var complete = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 4, resume: uninterrupted);
        Assert.Equal(uninterrupted.ToJson(), complete.ToJson());
        Assert.Equal(beforeCompleteResume, executions);
    }

    [Theory]
    [InlineData(1)]
    [InlineData(4)]
    public async Task AStopDuringACandidateKeepsTheCompletedPrefixAndNoAbortedCandidate(int parallel)
    {
        bool stopped = false, armed = true;
        var two = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var runner = Probe(async trial =>
        {
            try { await trial.ReadAsync("get", Ok); }
            catch (InjectedFault) { return Count("count", 0); }
            // The third candidate goes on only after the first two were recorded: a batch barrier would hang here.
            if (armed && trial.Arm == "treatment")
            {
                await two.Task.WaitAsync(TimeSpan.FromSeconds(5));
                Volatile.Write(ref stopped, true);
            }
            try { await trial.ReadAsync("backup", Ok); }
            catch (InjectedFault) { }
            return Count("count", 0);
        }, stop: () => Volatile.Read(ref stopped));
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        var cut = await runner.ExploreAsync(plan, "custom", depth: 1, parallel: parallel,
            progress: count => { if (count == 2) two.TrySetResult(); });

        Assert.Equal(["passed", "passed"], cut.Candidates.Select(c => c.Verdict));
        Assert.False(cut.Complete);
        Assert.Equal((4, 2, 0), (cut.Boundary!.Eligible, cut.Boundary.Stopped, cut.Boundary.Superset));

        stopped = armed = false;
        var resumed = await runner.ExploreAsync(plan, "custom", depth: 1, parallel: parallel, resume: cut);
        var whole = await runner.ExploreAsync(plan, "custom", depth: 1);
        Assert.True(whole.Complete);
        Assert.Equal(whole.ToJson(), resumed.ToJson());
    }

    [Theory]
    [InlineData(1)]
    [InlineData(4)]
    public async Task AStopSeenOnceByARunningCandidateStopsTheSearch(int parallel)
    {
        int halt = 0;
        bool armed = true;
        var runner = Probe(async trial =>
        {
            try { await trial.ReadAsync("get", Ok); }
            catch (InjectedFault fault) when (fault.Kind == "fail") { if (armed) Volatile.Write(ref halt, 1); }
            catch (InjectedFault) { }
            await trial.ReadAsync("backup", Ok);
            return Count("count", 0);
        }, stop: () => Interlocked.Exchange(ref halt, 0) == 1);
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        var cut = await runner.ExploreAsync(plan, "custom", depth: 1, parallel: parallel);

        Assert.DoesNotContain(cut.Candidates, c => c.Issues.Contains("aborted"));
        Assert.False(cut.Complete);
        armed = false;
        var resumed = await runner.ExploreAsync(plan, "custom", depth: 1, parallel: parallel, resume: cut);
        var whole = await runner.ExploreAsync(plan, "custom", depth: 1);
        Assert.True(whole.Complete);
        Assert.Equal(whole.ToJson(), resumed.ToJson());
    }

    [Fact]
    public async Task AStopWhileTheFirstCandidateRunsLeavesEveryProposalPending()
    {
        bool stopped = false;
        var second = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var halt = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var runner = Probe(async trial =>
        {
            try { await trial.ReadAsync("get", Ok); }
            catch (InjectedFault fault)
            {
                if (fault.Kind == "timeout") second.TrySetResult();
                else
                {
                    await second.Task.WaitAsync(TimeSpan.FromSeconds(5));
                    await Task.Delay(50);
                    Volatile.Write(ref stopped, true);
                    halt.TrySetResult();
                }
                return Count("count", 0);
            }
            if (trial.Arm == "treatment") await halt.Task.WaitAsync(TimeSpan.FromSeconds(5));
            await trial.ReadAsync("backup", Ok);
            return Count("count", 0);
        }, stop: () => Volatile.Read(ref stopped));
        var cut = await runner.ExploreAsync(PlanV3(new Check("max", "count", 0), new Fault("get", "fail")), "custom",
            depth: 1, parallel: 4);
        // The second had passed, but recording it without the first would leave a gap in the proposal order.
        Assert.Equal("passed", cut.Control);
        Assert.Empty(cut.Candidates);
        Assert.Equal((false, 4), (cut.Complete, cut.Boundary!.Stopped));
    }

    [Fact]
    public async Task AStopTheFirstCandidateNeverSawDropsALaterOneThatHadCompleted()
    {
        bool stopped = false;
        int parallel = 1;
        var second = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        Trial? first = null;
        var runner = Probe(async trial =>
        {
            try
            {
                await trial.ReadAsync("get", Ok);
            }
            catch (InjectedFault fault)
            {
                if (fault.Kind == "timeout") second.TrySetResult();
                else Volatile.Write(ref first, trial);
            }
            return Count("count", 0);
        }, stop: () => Volatile.Read(ref stopped), ended: async trial =>
        {
            // Disposal follows the arm's last look at the stop, so the first candidate passes in spite of it.
            if (trial != Volatile.Read(ref first)) return;
            if (parallel > 1)
            {
                await second.Task.WaitAsync(TimeSpan.FromSeconds(5));
                await Task.Delay(50);
            }
            Volatile.Write(ref stopped, true);
        });
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        var serial = await runner.ExploreAsync(plan, "custom", depth: 1);
        stopped = false;
        parallel = 2;
        var ahead = await runner.ExploreAsync(plan, "custom", depth: 1, parallel: parallel);
        Assert.True(second.Task.IsCompletedSuccessfully);
        Assert.Equal(("fail", "passed"), (Assert.Single(ahead.Candidates).Faults[0].Kind, ahead.Candidates[0].Verdict));
        Assert.Equal((false, 1), (ahead.Complete, ahead.Boundary!.Stopped));
        Assert.Equal(serial.ToJson(), ahead.ToJson());
    }

    [Theory]
    [InlineData("infrastructure", true)]
    [InlineData("infrastructure", false)]
    [InlineData("deadline", true)]
    [InlineData("deadline", false)]
    [InlineData("aborted", true)]
    [InlineData("aborted", false)]
    public async Task OnlyAnArmTheStopEndedIsLeftOutOfTheRecord(string issue, bool environment)
    {
        string? prior = Environment.GetEnvironmentVariable("PERTURB_STOP");
        bool stopped = false;
        Trial? broken = null;
        void Hold(bool stop)
        {
            if (environment) Environment.SetEnvironmentVariable("PERTURB_STOP", stop ? "1" : null);
            else Volatile.Write(ref stopped, stop);
        }
        var runner = Probe(async trial =>
        {
            try { await trial.ReadAsync("get", Ok); }
            catch (InjectedFault fault) when (fault.Kind == "fail")
            {
                if (issue == "infrastructure")
                {
                    Volatile.Write(ref broken, trial);
                    return Count("count", 0);
                }
                Hold(true);
                if (issue == "deadline") await Task.Delay(1500);
                await trial.ReadAsync("backup", Ok);
            }
            catch (InjectedFault) { }
            return Count("count", 0);
        }, stop: () => Volatile.Read(ref stopped), ended: trial =>
        {
            // An arm looks for a stop as its work ends, and that abort wins over an error; only its disposal is later.
            if (trial != Volatile.Read(ref broken)) return Task.CompletedTask;
            Hold(true);
            throw new InvalidOperationException("The host broke.");
        });
        var plan = Experiment.Create("probe", "probe", "Explore the probe.", [new Fault("get", "fail")],
            [new Check("max", "count", 0)], deadlineMs: 1000, apiVersion: Experiment.V3, sampling: "scripted");
        try
        {
            Environment.SetEnvironmentVariable("PERTURB_STOP", null);
            foreach (int parallel in new[] { 1, 4 })
            {
                Hold(false);
                var cut = await runner.ExploreAsync(plan, "custom", depth: 1, parallel: parallel);
                Assert.Equal(("passed", false), (cut.Control, cut.Complete));
                if (issue == "aborted")
                {
                    Assert.Empty(cut.Candidates);
                    Assert.Equal(2, cut.Boundary!.Stopped);
                    continue;
                }
                var only = Assert.Single(cut.Candidates);
                Assert.Equal(("fail", "incomplete"), (only.Faults[0].Kind, only.Verdict));
                Assert.Equal([issue], only.Evidence.Single(r => r.Arm == "treatment").Issues);
                Assert.Equal(1, cut.Boundary!.Stopped);
            }
        }
        finally { Environment.SetEnvironmentVariable("PERTURB_STOP", prior); }
    }

    [Fact]
    public async Task OnlyAnIsolationErrorEndsAParallelSearch()
    {
        var isolation = typeof(HarnessException).GetProperty("Isolation",
            System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic)!;
        var shared = new HarnessException("shared");
        isolation.SetValue(shared, true);
        Exception thrown = new HarnessException("a rule measured a bad value");
        var runner = Probe(async trial =>
        {
            try { await trial.ReadAsync("get", Ok); }
            catch (InjectedFault fault) when (fault.Kind == "timeout") { throw thrown; }
            catch (InjectedFault)
            {
                // Runs until the search cancels it, so the isolation error must not wait for its turn.
                if (ReferenceEquals(thrown, shared))
                    await Task.Delay(TimeSpan.FromSeconds(20));
            }
            return Count("count", 0);
        });
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        var serial = await runner.ExploreAsync(plan, "custom", depth: 1);
        Assert.Equal(["passed", "incomplete"], serial.Candidates.Select(c => c.Verdict));
        Assert.Equal(["infrastructure"], serial.Candidates[1].Issues);
        foreach (var ordinary in new[] { thrown, new InvalidOperationException("ordinary") })
        {
            thrown = ordinary;
            Assert.Equal(serial.ToJson(), (await runner.ExploreAsync(plan, "custom", depth: 1, parallel: 2)).ToJson());
        }
        thrown = shared;
        var clock = System.Diagnostics.Stopwatch.StartNew();
        Assert.Same(shared, await Assert.ThrowsAsync<HarnessException>(() =>
            runner.ExploreAsync(plan, "custom", depth: 1, parallel: 2)));
        Assert.True(clock.Elapsed < TimeSpan.FromSeconds(10), $"The search ended after {clock.Elapsed}.");
    }

    [Theory]
    [InlineData("stop")]
    [InlineData("violation")]
    [InlineData("infrastructure")]
    public async Task ResumeRestartsOnlyABaselineAStopInterrupted(string end)
    {
        bool first = true;
        int executions = 0;
        var runner = Probe(async trial =>
        {
            Interlocked.Increment(ref executions);
            if (first && end == "infrastructure") throw new InvalidOperationException("down");
            try { await trial.ReadAsync("get", Ok); }
            catch (InjectedFault) { }
            return Count("count", first && end == "violation" ? 1 : 0);
        }, stop: () => first && end == "stop");
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        var cut = await runner.ExploreAsync(plan, "custom", depth: 1);
        Assert.Equal(end == "violation" ? "violation" : "incomplete", cut.Control);
        Assert.Empty(cut.Candidates);

        first = false;
        executions = 0;
        var resumed = await runner.ExploreAsync(plan, "custom", depth: 1, parallel: 2, resume: cut);
        if (end == "stop")
            Assert.Equal((await runner.ExploreAsync(plan, "custom", depth: 1)).ToJson(), resumed.ToJson());
        else
        {
            Assert.Equal(cut.ToJson(), resumed.ToJson());
            Assert.Equal(0, executions);
        }
    }

    [Fact]
    public async Task ResumeWithALargerBudgetCutsWhereAnUninterruptedSearchDoes()
    {
        var runner = Probe(async trial =>
        {
            await trial.ReadAsync("get", Ok);
            await trial.ReadAsync("backup", Ok);
            return Count("count", 0);
        });
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        var saved = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 2);
        try
        {
            // The least limit under which both candidates fit with a budget of one digit.
            int limit = Encoding.UTF8.GetByteCount(JsonNode.Parse(saved.ToJson())!.ToJsonString()) + 200;
            do BoundaryTests.SearchLimit.Value = --limit;
            while ((await runner.ExploreAsync(plan, "custom", depth: 1, budget: 2)).Candidates.Count == 2);
            BoundaryTests.SearchLimit.Value = limit + 1;

            // Negative control: the same budget length keeps both.
            var same = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 9, resume: saved);
            Assert.Equal((2, 2), (same.Candidates.Count, same.Boundary!.Size));

            var whole = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 10000);
            Assert.Equal((1, 3), (whole.Candidates.Count, whole.Boundary!.Size));
            foreach (int parallel in new[] { 1, 4 })
            {
                var resumed = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 10000, parallel: parallel,
                    resume: saved);
                Assert.Equal(whole.ToJson(), resumed.ToJson());
            }
        }
        finally
        {
            BoundaryTests.SearchLimit.Value = null;
        }
    }

    [Fact]
    public async Task ResumeMeasuresTheCompactFormOfACheckpoint()
    {
        var runner = Probe(async trial =>
        {
            try { await trial.ReadAsync("get", Ok); }
            catch (InjectedFault) { }
            return Count("count", 0);
        });
        var plan = PlanV3(new Check("max", "count", 0), new Fault("get", "fail"));
        var saved = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 1);
        var limit = (AsyncLocal<int?>)typeof(Runner)
            .GetField("ReadLimit", BindingFlags.NonPublic | BindingFlags.Static)!.GetValue(null)!;
        int compact = Encoding.UTF8.GetByteCount(JsonNode.Parse(saved.ToJson())!.ToJsonString());
        // A v3 record is written compact; measuring its indented form would refuse what the search kept.
        int indented = Encoding.UTF8.GetByteCount(JsonNode.Parse(saved.ToJson())!
            .ToJsonString(new JsonSerializerOptions { WriteIndented = true }));
        try
        {
            limit.Value = indented - 1;
            var resumed = await runner.ExploreAsync(plan, "custom", depth: 1, budget: 1, resume: saved);
            Assert.Equal(saved.ToJson(), resumed.ToJson());
            limit.Value = compact - 1;
            var refused = await Assert.ThrowsAsync<FormatException>(() =>
                runner.ExploreAsync(plan, "custom", depth: 1, budget: 1, resume: saved));
            Assert.Equal("Exploration exceeds 128 MiB.", refused.Message);
        }
        finally
        {
            limit.Value = null;
        }
    }

    /// <summary>A test at a record's real size, which takes gigabytes: it runs only when <c>PERTURB_LARGE_TESTS</c>
    /// is 1, and is reported as skipped otherwise.</summary>
    private sealed class LargeFactAttribute : FactAttribute
    {
        public LargeFactAttribute()
        {
            if (Environment.GetEnvironmentVariable("PERTURB_LARGE_TESTS") != "1")
                Skip = "Takes about 4.5 GB; set PERTURB_LARGE_TESTS=1 to run it.";
        }
    }

    [LargeFact]
    public async Task ResumeTakesACheckpointThatOnlyItsIndentedFormTakesPastTheLimit()
    {
        const int calls = 256, budget = 16;
        int executions = 0;
        var runner = Probe(async trial =>
        {
            Interlocked.Increment(ref executions);
            for (int i = 0; i < calls; i++)
            {
                try { await trial.ReadAsync("get", Ok); }
                catch (InjectedFault) { }
            }
            return Count("count", 0);
        });
        var plan = Experiment.Create("probe", "probe", "Explore the probe.", [new Fault("get", "fail")],
            [new Check("max", "count", 0)], trials: 100, maxCalls: calls, apiVersion: Experiment.V3,
            sampling: "scripted");
        var saved = await runner.ExploreAsync(plan, "custom", depth: 2, budget: budget);
        Assert.Equal((false, budget), (saved.Complete, saved.Candidates.Count));
        // The search kept its compact record within the limit; its indented form is past it.
        Assert.Equal(0, saved.Boundary!.Size);
        byte[] indented = Encoding.UTF8.GetBytes(JsonNode.Parse(saved.ToJson())!
            .ToJsonString(new JsonSerializerOptions { WriteIndented = true }));
        Assert.True(indented.Length > Exploration.ByteLimit, $"The indented record takes {indented.Length} bytes.");
        Assert.Equal("Exploration exceeds 128 MiB.",
            Assert.Throws<FormatException>(() => Exploration.Parse(indented)).Message);

        executions = 0;
        var resumed = await runner.ExploreAsync(plan, "custom", depth: 2, budget: budget, resume: saved);
        Assert.Equal(0, executions);
        Assert.Equal(saved.ToJson(), resumed.ToJson());
    }

    [Fact]
    public async Task ChangedRequiresObservationEvenForAFailedTreatment()
    {
        var runner = Probe(async trial =>
        {
            var seen = await trial.ReadAsync("get", Ok, _ => "ok");
            return new Dictionary<string, int> { ["observed"] = seen == "ok" ? 1 : 0, ["reference"] = 1 };
        });
        var plan = runner.Parse("""
            {"apiVersion":"perturb.dev/v1","name":"probe","target":"probe","trials":1,"seed":0,
             "hypothesis":"A hook hit alone is insufficient.",
             "faults":[{"kind":"replace","operation":"get","value":"identical"}],
             "checks":[{"kind":"changed","metric":"observed","reference":"reference"}]}
            """);
        var result = await runner.ExploreAsync(plan, "custom");
        Assert.Equal("incomplete", result.Verdict);
        Assert.Equal(["unhandled", "unhandled", "missing-1"], result.Candidates.Select(c => Assert.Single(c.Issues)));
        Assert.All(result.Candidates, c => Assert.Equal(0, c.Treatments.Failed));
    }

    private static string Conformance(string name) => Repository("conformance", name);

    [Fact]
    public async Task GroundingAndExposureAreIndependent()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plan = JsonNode.Parse(File.ReadAllText(Repository("experiments", "grounded-policy.json")))!;
        var vectors = JsonNode.Parse(File.ReadAllText(Conformance("relations.json")))!;
        foreach (var item in vectors["cases"]!.AsArray().OfType<JsonObject>())
        {
            plan["faults"]![0]!["value"] = item["search"]!.GetValue<string>();
            var design = runner.Parse(plan.ToJsonString());
            foreach (string variant in new[] { "broken", "fixed" })
            {
                var result = await runner.RunAsync(design, variant);
                Assert.Equal(2 * design.Trials, result.Results.Count);
                int delivered = item["delivered"]!.GetValue<int>();
                foreach (var row in result.Results.Where(r => r.Arm == "treatment"))
                {
                    Assert.Equal(item[variant]!.AsArray().Select(i => i!.GetValue<string>()), row.Issues);
                    Assert.Equal(delivered, row.Metrics["delivered"]);
                    if (variant == "fixed") Assert.Equal(item["citation"]!.GetValue<int>(), row.Metrics["citation"]);
                    if (delivered == 7) Assert.Equal("Inconclusive", row.Outcome);
                }
                Assert.Equal(result, Run.Parse(System.Text.Encoding.UTF8.GetBytes(result.ToJson())));
                var forged = JsonNode.Parse(result.ToJson())!;
                forged["results"]![1]!["metrics"]!["delivered"] = delivered == 7 ? 8 : 7;
                Assert.Throws<FormatException>(() => Run.Parse(System.Text.Encoding.UTF8.GetBytes(forged.ToJsonString())));
            }
        }
    }

    [Fact]
    public async Task MissingChangeDoesNotHideOrAttributeAKnownFailure()
    {
        var runner = Probe(async trial =>
        {
            var reply = await trial.ReadAsync("get", Ok);
            return new Dictionary<string, int> { ["expected"] = 0, ["observed"] = 0, ["answer"] = reply == "ok" ? 0 : 1 };
        });
        var plan = Experiment.Create("probe", "probe", "No change evidence.", [new Fault("get", "replace", Value: "other")],
            [new Check("changed", "observed") { Reference = "expected" }, new Check("agrees", "answer") { Reference = "expected" }]);
        var result = await runner.RunAsync(plan, "custom");
        Assert.Equal("violation", result.Verdict);
        Assert.Equal(["missing-1", "check-2"], result.Results[1].Issues);
        var search = await runner.ExploreAsync(plan, "custom");
        Assert.Equal("incomplete", search.Verdict);
        Assert.Empty(search.Findings);
    }

    [Theory]
    [InlineData(null, null, "Inconclusive", "missing-1")]
    [InlineData(0, null, "Inconclusive", "missing-1")]
    [InlineData(null, 0, "Inconclusive", "missing-1")]
    [InlineData(1, 0, "Failed", "check-1")]
    public async Task UntrustworthyBaselineSuppressesInjection(int? seen, int? healthy, string outcome, string first)
    {
        var runner = Probe(async trial =>
        {
            await trial.ReadAsync("get", Ok);
            Dictionary<string, int> metrics = [];
            if (seen.HasValue) metrics["delivery"] = seen.Value;
            if (healthy.HasValue) metrics["healthy"] = healthy.Value;
            return metrics;
        });
        var plan = Experiment.Create("probe", "probe", "Control must agree.", [new Fault("get", "fail")],
            [new Check("changed", "delivery") { Reference = "healthy" }, new Check("agrees", "reply") { Reference = "healthy" }]);
        var control = Assert.Single((await runner.RunAsync(plan, "custom")).Results);
        Assert.Equal(("control", outcome), (control.Arm, control.Outcome));
        Assert.Equal([first, "missing-2"], control.Issues);
        Assert.DoesNotContain(control.Events, e => e.Kind == "inject");
    }

    [Fact]
    public void RelationsAreStrictAndNotLegacyChecks()
    {
        var plan = JsonNode.Parse(File.ReadAllText(Repository("experiments", "grounded-policy.json")))!;
        var design = Experiment.Parse(plan.ToJsonString());
        Assert.Throws<ArgumentException>(() => design.Definition(version: Experiment.LegacyVersion));
        plan["apiVersion"] = Experiment.LegacyVersion;
        Assert.Throws<FormatException>(() => Experiment.Parse(plan.ToJsonString()));
        plan["apiVersion"] = Experiment.Version;
        var vectors = JsonNode.Parse(File.ReadAllText(Conformance("relations.json")))!;
        foreach (var check in vectors["invalid"]!.AsArray())
        {
            plan["checks"] = new JsonArray(check!.DeepClone());
            Assert.Throws<FormatException>(() => Experiment.Parse(plan.ToJsonString()));
        }
        foreach (string kind in new[] { "agrees", "changed" })
            Assert.Throws<FormatException>(() => Experiment.Create("probe", "probe", "Invalid.",
                [new Fault("get", "fail")], [new Check(kind, "x") { Reference = "x" }]));
    }

    private static string Repository(params string[] parts)
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine([directory.FullName, .. parts]);
            if (File.Exists(path)) return path;
        }
        throw new FileNotFoundException(string.Join('/', parts));
    }

    private static string[] Named(Candidate c) =>
        [.. c.Faults.Select(f => $"{f.Kind} {f.Operation} {f.Agent} {f.Invocation}")];

    [Fact]
    public async Task ExploreFindsTheLostUpdateByHoldingCallsInsideAGather()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var plan = runner.Parse(File.ReadAllText(Repository("experiments", "explore", "cart.json")));
        var broken = await runner.ExploreAsync(plan, "broken");
        Assert.Equal(("violation", true, 123), (broken.Verdict, broken.Complete, broken.Candidates.Count));
        Assert.Equal(
        [
            ["defer save add_tea 1"],
            // Two holds make an order that one cannot: tea loads after milk loads.
            ["defer load add_tea 1", "defer save add_milk 1"],
            ["fail save add_tea 1", "defer save add_tea 2"],
            ["timeout save add_tea 1", "defer save add_tea 2"]
        ], broken.Candidates.Where(c => c.Verdict == "violation").Select(Named));
        var treatment = broken.Candidates[6].Evidence[1];
        Assert.Equal(
        [
            ("call", "load", "add_tea"),
            ("call", "save", "add_tea"),
            ("inject", "defer", "add_tea"),
            ("call", "load", "add_milk"),
            ("call", "save", "add_milk"),
            ("commit", "save", "add_milk"),
            ("commit", "save", "add_tea")
        ], treatment.Events.Where(e => e.Kind != "mark").Select(e => (e.Kind, e.Name, e.Agent)));
        Assert.Equal(1, treatment.Metrics["items"]);
        // The first finding is the hand-written experiment: it fails the blind save and the conditional save passes it.
        var finding = broken.Findings[0];
        Assert.Equal([new Fault("save", "defer", "add_tea", Invocation: 1)], finding.Faults);
        foreach (var (variant, verdict) in new[] { ("broken", "violation"), ("fixed", "passed") })
            Assert.Equal(verdict, (await runner.RunAsync(finding, variant)).Verdict);
        var fixedCart = await runner.ExploreAsync(plan, "fixed");
        Assert.Equal(("passed", true, 140), (fixedCart.Verdict, fixedCart.Complete, fixedCart.Candidates.Count));
    }

    [Fact]
    public async Task DeferGoesOnlyWhereAnotherMemberCouldGoFirst()
    {
        var runner = Probe(async t =>
        {
            async Task Tell(CancellationToken _)
            {
                try { await t.CallAsync("tell", Ok); }
                catch (InjectedFault) { }
            }
            await Tell(default);
            await t.GatherAsync(Tell);
            await t.GatherAsync(Tell, Tell);
            return Count("done", 1);
        });
        // The definition's own defer adds nothing: exploration places defer itself.
        var found = await runner.ExploreAsync(Plan(new Check("min", "done", 1), new Fault("tell", "defer")), "custom",
            depth: 1);
        Assert.Equal(
        [
            ["passed", "fail tell 1"],
            ["passed", "timeout tell 1"],
            ["passed", "fail tell 2"],
            ["passed", "timeout tell 2"],
            ["passed", "fail tell 3"],
            ["passed", "timeout tell 3"],
            ["passed", "defer tell 3"],
            ["passed", "fail tell 4"],
            ["passed", "timeout tell 4"],
            ["passed", "defer tell 4"]
        ], found.Candidates.Select(Short));
    }

    // A scripted model that takes another path in some trials. It checks the policy (tell) in trial 2; it answers from
    // memory, without the lookup (get), in the treatment of trial 2, as a sampled model may in any run; and when a
    // refund (post) has no answer it reads the status (backup) before trying again, except in trial 3, where it
    // retries blindly.
    private static async Task<IReadOnlyDictionary<string, int>> Varies(Trial t)
    {
        int refunds = 0;
        Task<Receipt<bool>> Refund(CancellationToken _)
        {
            refunds++;
            return Task.FromResult(new Receipt<bool>(true, true));
        }
        try
        {
            if (!(t.Arm == "treatment" && t.Number == 2)) await t.ReadAsync("get", Ok);
            if (t.Number == 2) await t.CallAsync("tell", Ok);
            try { await t.WriteAsync("post", Refund); }
            catch (InjectedFault)
            {
                if (t.Number == 3 || await t.ReadAsync("backup", _ => Task.FromResult(refunds > 0 ? "paid" : "missing"))
                    == "missing")
                    await t.WriteAsync("post", Refund);
            }
        }
        catch (InjectedFault) { t.Mark("handoff"); }
        return Count("count", refunds);
    }

    [Fact]
    public async Task AnAgentThatVariesIsExploredOnlyWhereEveryTrialGoes()
    {
        var plan = Experiment.Create("probe", "probe", "Explore the probe.", [new Fault("post", "response_loss")],
            [new Check("max", "count", 1)], trials: 3);
        var found = await Probe(Varies).ExploreAsync(plan, "custom");
        Assert.Equal(("violation", true), (found.Verdict, found.Complete));
        Assert.Equal(
        [
            ["incomplete", "fail get 1"],
            ["incomplete", "timeout get 1"],
            ["passed", "fail post 1"],
            ["passed", "timeout post 1"],
            ["violation", "response_loss post 1"],
            ["passed", "fail post 1", "fail post 2"],
            ["passed", "fail post 1", "timeout post 2"],
            ["passed", "fail post 1", "response_loss post 2"],
            ["passed", "timeout post 1", "fail post 2"],
            ["passed", "timeout post 1", "timeout post 2"],
            ["passed", "timeout post 1", "response_loss post 2"]
        ], found.Candidates.Select(Short));
        // The finding failed in one trial of three. The lookup's faults missed the treatment that skipped it: counted
        // as missed, not as passed, and the candidates are incomplete and never extended.
        Assert.Equal([new(2, 0, 1), new(2, 0, 1), new(3, 0, 0), new(3, 0, 0), new Treatments(2, 1, 0)],
            found.Candidates.Take(5).Select(c => c.Treatments));
        Assert.Equal([(3, "Passed"), (3, "Failed")], found.Candidates[4].Evidence.Select(r => (r.Trial, r.Outcome)));
        // Calls only some trials made are listed, not explored: trial 2's policy check, and the status read that trial 3
        // skips after each passing fault.
        Assert.Equal([new(0, "tell", "agent", 1, 1), new(3, "backup", "agent", 1, 2), new VariedCall(4, "backup", "agent",
            1, 2)], found.Varied);
        // The Python tests write the same document.
        Assert.Equal(File.ReadAllText(Conformance("explore-varied.json")).ReplaceLineEndings("\n"),
            found.ToJson().ReplaceLineEndings("\n") + "\n");
    }

    [Fact]
    public async Task AControlThatFailsDuringTheSearchIsNotAFinding()
    {
        int controls = 0;
        var runner = Probe(async t =>
        {
            try { await t.ReadAsync("get", Ok); }
            catch (InjectedFault) { t.Mark("degraded"); }
            // Like a sampled model, it breaks the check once with no fault at all: in the second control it runs, the
            // first candidate's.
            return Count("count", t.Arm == "control" && ++controls == 2 ? 1 : 0);
        });
        var found = await runner.ExploreAsync(Plan(new Check("max", "count", 0), new Fault("get", "fail")));
        Assert.Equal([["incomplete", "fail get 1"], ["passed", "timeout get 1"]], found.Candidates.Select(Short));
        Assert.Equal(["check-1"], found.Candidates[0].Issues);
        Assert.Equal(new Treatments(0, 0, 0), found.Candidates[0].Treatments);
        Assert.Equal([("control", "Failed")], found.Candidates[0].Evidence.Select(r => (r.Arm, r.Outcome)));
        Assert.Equal("incomplete", found.Verdict);
        Assert.Empty(found.Findings);
    }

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
    public async Task UnhandledFirstSignalCannotImplicateAnUnreachedFallback()
    {
        int failures = 0;
        var runner = Probe(async t =>
        {
            try { await t.ReadAsync("get", Ok); }
            catch (InjectedFault error)
            {
                if (error.Kind == "fail")
                {
                    // A varying agent tries the fallback once, then stops at the first fault.
                    if (++failures > 1) throw;
                    await t.ReadAsync("backup", Ok);
                }
            }
            return Count("served", 1);
        });
        var found = await runner.ExploreAsync(Plan(new Check("min", "served", 1), new Fault("get", "timeout")));
        Assert.Equal("incomplete", found.Verdict);
        Assert.Empty(found.Findings);
        var pairs = found.Candidates.Where(c => c.Faults.Count == 2).ToArray();
        Assert.Equal(2, pairs.Length);
        foreach (var c in pairs)
        {
            Assert.Equal(new Treatments(0, 0, 1), c.Treatments);
            Assert.Equal(["unhandled"], c.Evidence[1].Issues);
            Assert.Equal([1], c.Evidence[1].Events.Where(e => e.Rule != 0).Select(e => e.Rule));
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ExplorationWithoutACommonSiteIsNotAPass(bool varied)
    {
        var runner = Probe(async t =>
        {
            if (varied && t.Number == 1) await t.CallAsync("tell", Ok);
            return Count("count", 0);
        });
        var plan = Experiment.Create("probe", "probe", "Explore the probe.", [new Fault("tell", "fail")],
            [new Check("max", "count", 0)], trials: 2);
        var found = await runner.ExploreAsync(plan);
        Assert.True(found.Complete);
        Assert.Equal("passed", found.Control);
        Assert.Empty(found.Candidates);
        Assert.Equal(varied, found.Varied.Count > 0);
        Assert.Equal(("incomplete", 3), (found.Verdict, found.ExitCode));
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

    [Fact]
    public async Task TheBaselineRunsOnlyTheDefinitionsControls()
    {
        // The definition's own treatment would abort, which ends a run: the baseline must not run it, or the second
        // control never runs (#54).
        var runner = Probe(async t =>
        {
            try { await t.ReadAsync("get", Ok); }
            catch (InjectedFault) { await t.CallAsync("tell", Ok); }
            return Count("count", 0);
        });
        var plan = Experiment.Create("partial-baseline", "probe",
            "All planned controls must run before candidates are queued.",
            [new Fault("get", "fail")], [new Check("max", "count", 0)], trials: 2, maxCalls: 1);
        var found = await runner.ExploreAsync(plan, "custom", depth: 1);
        Assert.Equal([(1, "control", "Passed"), (2, "control", "Passed")],
            found.Baseline.Select(r => (r.Trial, r.Arm, r.Outcome)));
        Assert.Equal(("passed", "incomplete", true), (found.Control, found.Verdict, found.Complete));
        Assert.Equal([("fail", "incomplete", "aborted"), ("timeout", "incomplete", "aborted")],
            found.Candidates.Select(c => (c.Faults[0].Kind, c.Verdict, string.Join(",", c.Issues))));
        // Negative control: a control that fails still stops the search.
        var failed = await Probe(async t =>
        {
            await t.ReadAsync("get", Ok);
            return Count("count", 1);
        }).ExploreAsync(plan, "custom", depth: 1);
        Assert.Equal(("violation", "violation"), (failed.Control, failed.Verdict));
        Assert.Empty(failed.Candidates);
    }

    [Fact]
    public async Task ExplorationHonorsPerturbStopEnv()
    {
        string? prior = Environment.GetEnvironmentVariable("PERTURB_STOP");
        Environment.SetEnvironmentVariable("PERTURB_STOP", null);
        try
        {
            int calls = 0;
            var runner = Probe(async t =>
            {
                calls++;
                try
                {
                    await t.ReadAsync("get", Ok);
                    await t.ReadAsync("backup", Ok);
                }
                catch (InjectedFault) { }
                if (calls >= 4) Environment.SetEnvironmentVariable("PERTURB_STOP", "1");
                return Count("count", 0);
            });
            var found = await runner.ExploreAsync(Plan(new Check("max", "count", 0), new Fault("get", "fail")),
                "custom", depth: 1);
            Assert.Equal("passed", found.Control);
            Assert.False(found.Complete);
            Assert.Equal("incomplete", found.Verdict);
            // The stop came between the second candidate's arms: that candidate is pending, not recorded as aborted.
            Assert.Equal("passed", Assert.Single(found.Candidates).Verdict);
        }
        finally
        {
            Environment.SetEnvironmentVariable("PERTURB_STOP", prior);
        }
    }

    [Fact]
    public async Task ExploreSaysWhenTheSizeOfExploreJsonEndedTheSearch()
    {
        // The test lowers the size limit of its own flow's search, which 128 MiB of record would otherwise take (#62).
        string definition = Repository("experiments", "attempts", "inflight.json");
        string directory = Path.Combine(Path.GetTempPath(), $"perturb-sized-{Guid.NewGuid():N}");
        var output = new StringWriter();
        var console = Console.Out;
        Console.SetOut(output);
        int sized, whole;
        try
        {
            BoundaryTests.SearchLimit.Value = 7000;
            sized = await Perturb.Cli.Commands.ExecuteAsync(["explore", definition, "--depth", "1", "--out",
                Path.Combine(directory, "sized")]);
            BoundaryTests.SearchLimit.Value = null;
            Console.Out.WriteLine("--");
            whole = await Perturb.Cli.Commands.ExecuteAsync(["explore", definition, "--depth", "1", "--out",
                Path.Combine(directory, "whole")]);
        }
        finally
        {
            BoundaryTests.SearchLimit.Value = null;
            Console.SetOut(console);
        }
        try
        {
            var printed = output.ToString().Split("--" + Environment.NewLine);
            var lines = printed[0].Split(Environment.NewLine);
            Assert.Equal(3, sized);
            Assert.EndsWith("; the size of explore.json ended the search", lines[0]);
            Assert.Matches("^  omitted 0 superset, 0 over budget, 0 stopped, [1-9][0-9]* past the size limit; ",
                Assert.Single(lines, line => line.StartsWith("  omitted ", StringComparison.Ordinal)));
            Assert.True(new FileInfo(Path.Combine(directory, "sized", "explore.json")).Length <= 7000);
            // Negative control: without the lowered limit the same search ends complete.
            Assert.Equal(1, whole);
            Assert.DoesNotContain("ended the search", printed[1]);
            Assert.DoesNotContain("past the size limit", printed[1]);
        }
        finally
        {
            Directory.Delete(directory, recursive: true);
        }
    }
    [Fact]
    public async Task ExplorationLazyFrontierBoundsWorkAndDocumentsIncompletePrefix()
    {
        var runner = Probe(async t =>
        {
            bool failedA = false, missedB = false, failedC = false;
            foreach (string op in new[] { "get", "backup", "tell" })
            {
                try
                {
                    if (op == "tell") await t.CallAsync(op, Ok);
                    else await t.ReadAsync(op, Ok);
                }
                catch (InjectedFault)
                {
                    if (op == "get") failedA = true;
                    else if (op == "backup") missedB = true;
                    else if (op == "tell") failedC = true;
                }
            }
            if (missedB && failedC) return Count("count", 2);
            if (missedB && !failedA) return new Dictionary<string, int>();
            return Count("count", 0);
        });
        var found = await runner.ExploreAsync(Plan(new Check("max", "count", 0), new Fault("get", "fail")),
            "custom", depth: 3);
        Assert.Equal("violation", found.Verdict);
        Assert.True(found.Complete);
        Assert.Contains(found.Candidates, c => c.Verdict == "violation" && c.Faults.Count == 3);

        var many = Probe(async t =>
        {
            for (int i = 0; i < 32; i++)
            {
                try { await t.ReadAsync("get", Ok); }
                catch (InjectedFault) { }
            }
            return Count("count", 0);
        });
        var bounded = await many.ExploreAsync(Plan(new Check("max", "count", 0),
            new Fault("get", "replace", Value: "a"), new Fault("get", "replace", Value: "b")),
            "custom", depth: 2, budget: 16);
        Assert.Equal((16, false, "incomplete"), (bounded.Candidates.Count, bounded.Complete, bounded.Verdict));
    }
}

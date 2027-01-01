using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Xml.Linq;
using Xunit;

namespace Perturb.Tests;

public sealed class EngineTests
{
    private const string Replace = """{"kind":"replace","operation":"read","value":"alternate"}""";
    private const string Check = """{"kind":"min","metric":"count","limit":1}""";

    private static string Plan(string faults = Replace, string checks = Check, int trials = 1, int maxCalls = 64,
        int deadlineMs = 300_000) => $$"""
        {"apiVersion":"perturb.dev/v1","name":"probe","target":"probe","trials":{{trials}},"seed":42,"deadline_ms":{{deadlineMs}},
         "hypothesis":"Measure independent state.","max_calls":{{maxCalls}},"faults":[{{faults}}],"checks":[{{checks}}]}
        """;

    private sealed class Probe(Func<Trial, CancellationToken, Task> execute, Action? dispose) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await execute(trial, cancellationToken);
            return new Dictionary<string, int> { ["count"] = 1 };
        }

        public ValueTask DisposeAsync()
        {
            dispose?.Invoke();
            return ValueTask.CompletedTask;
        }
    }

    private static ScenarioRegistry Registry(Func<Trial, Task> execute, Action? dispose = null) =>
        Registry((trial, _) => execute(trial), dispose);

    private static ScenarioRegistry Registry(Func<Trial, CancellationToken, Task> execute, Action? dispose = null)
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind>
        {
            ["read"] = OperationKind.Read,
            ["write"] = OperationKind.Write,
            ["call"] = OperationKind.Call
        }, _ => new Probe(execute, dispose));
        return registry;
    }

    [Fact]
    public async Task UnjoinedRegisteredWorkCannotPass()
    {
        var runner = new Runner(Registry(t =>
        {
            _ = t.Fork(async ct =>
            {
                await Task.Delay(20, ct);
                t.Mark("late");
            });
            return Task.CompletedTask;
        }));
        var result = await runner.RunAsync(runner.Parse(Plan()));
        Assert.Equal("Infrastructure Error", Assert.Single(result.Results).Outcome);
    }

    [Fact]
    public async Task EligibilityUsesEntrySnapshotAndCountsOnlyMatchingInvocationsBeforeWindows()
    {
        const string faults = """
            {"kind":"timeout","operation":"read","agent":"worker","after":"ok","invocation":1},
            {"kind":"delay","operation":"read","agent":"worker","after":"ok","invocation":2,"start":4,"end":4,"ms":1},
            {"kind":"replace","operation":"read","agent":"worker","after":"ok","invocation":2,"value":"alternate"},
            {"kind":"fail","operation":"read","invocation":4}
            """;
        var values = new List<string>();
        var runner = new Runner(Registry(async trial =>
        {
            Task<string> Read(string agent) => trial.ReadAsync("read", _ => Task.FromResult("ordinary"), agent);
            await Read("worker");
            trial.Mark("ok");
            await Read("other");
            try { await Read("worker"); }
            catch (InjectedFault ex) { values.Add(ex.Kind); }
            values.Add(await Read("worker"));
        }));
        var result = (await runner.RunAsync(runner.Parse(Plan(faults)))).Results[1];
        Assert.Equal(["ordinary", "timeout", "alternate"], values);
        Assert.Equal([1, 2, 3], result.Events.Where(e => e.Kind == "inject").Select(e => e.Rule));
        Assert.Equal("Not Exercised", result.Outcome);
        Assert.Equal(["miss-4"], result.Issues);
    }

    [Fact]
    public async Task ChanceUsesTrialRuleAndCallNumbersAndStrictInequality()
    {
        var runner = new Runner(Registry(t => t.ReadAsync("read", _ => Task.FromResult("ordinary"))));
        var plan = runner.Parse(Plan("""{"kind":"replace","operation":"read","value":"other","chance":8146}""", trials: 3));
        var run = await runner.RunAsync(plan);
        Assert.Equal(["Not Exercised", "Not Exercised", "Passed"],
            run.Results.Where(r => r.Arm == "treatment").Select(r => r.Outcome));
    }

    [Fact]
    public async Task LossNeedsFreshReceiptAndOnlyOneRuleFiresPerCommit()
    {
        const string faults = """
            {"kind":"response_loss","operation":"write"},
            {"kind":"response_loss","operation":"write"},
            {"kind":"response_loss","operation":"write","after":"during","invocation":2}
            """;
        var runner = new Runner(Registry(async t =>
        {
            foreach (bool fresh in new[] { false, true, true })
            {
                try
                {
                    await t.WriteAsync("write", _ =>
                    {
                        if (fresh) t.Mark("during");
                        return Task.FromResult(new Receipt<int>(1, fresh));
                    });
                }
                catch (InjectedFault) { }
            }
        }));
        var row = (await runner.RunAsync(runner.Parse(Plan(faults)))).Results[1];
        Assert.Equal(["call", "call", "mark", "commit", "inject", "call", "mark", "commit", "inject"],
            row.Events.Select(e => e.Kind));
        Assert.Equal([1, 2], row.Events.Where(e => e.Kind == "inject").Select(e => e.Rule));
        Assert.Equal(["miss-3"], row.Issues);
    }

    [Fact]
    public async Task EveryAntecedentIsCheckedWithResetAndTraceDistance()
    {
        const string checks = """
            {"kind":"before","event":"paid","prior":"ok","reset":"reset"},
            {"kind":"within","event":"paid","then":"receipt","steps":2},
            {"kind":"require","event":"read"},
            {"kind":"evaluator","name":"probe"}
            """;
        var runner = new Runner(Registry(async t =>
        {
            t.Mark("ok");
            t.Mark("paid");
            t.Mark("receipt");
            t.Mark("reset");
            if (await t.ReadAsync("read", _ => Task.FromResult("ordinary")) == "ordinary")
            {
                t.Mark("read");
                t.Mark("ok");
            }
            t.Mark("paid");
            await t.CallAsync("call", _ => Task.FromResult(true));
            if (t.Arm == "treatment") t.Mark("slow");
            t.Mark("receipt");
        }), evaluators: new Dictionary<string, Evaluator>
        {
            ["probe"] = (obs, _) => ValueTask.FromResult<bool?>(obs.Arm == "control" ? true : null)
        });
        var row = (await runner.RunAsync(runner.Parse(Plan(checks: checks)))).Results[1];
        Assert.Equal("Failed", row.Outcome);
        Assert.Equal(["check-1", "check-2", "check-3", "missing-4"], row.Issues);
    }

    [Fact]
    public async Task MissingControlMetricSuppressesTreatmentAndDisposesEachArm()
    {
        int disposed = 0;
        var runner = new Runner(Registry(_ => Task.CompletedTask, () => disposed++));
        var run = await runner.RunAsync(runner.Parse(Plan(checks: Check.Replace("count", "missing"), trials: 3)));
        Assert.Equal(3, disposed);
        Assert.False(run.Passed);
        Assert.All(run.Results, r =>
        {
            Assert.Equal("control", r.Arm);
            Assert.Equal("Inconclusive", r.Outcome);
            Assert.Equal(["missing-1"], r.Issues);
        });
    }

    [Theory]
    [InlineData(0, 1)]
    [InlineData(2029, 2029)]
    [InlineData(2049, 2048)]
    public async Task CallOrTraceCapAbortsBeforeDispatchEvenWhenCaught(int marks, int traceLength)
    {
        int calls = 0;
        var runner = new Runner(Registry(async t =>
        {
            try
            {
                for (int i = 0; i < marks; i++) t.Mark("marker");
                await t.CallAsync("call", _ => Task.FromResult(++calls));
                await t.CallAsync("call", _ => Task.FromResult(++calls));
            }
            catch (Exception) { }
        }));
        var row = Assert.Single((await runner.RunAsync(runner.Parse(Plan(trials: 3, maxCalls: 1)))).Results);
        Assert.Equal("Aborted", row.Outcome);
        Assert.Empty(row.Metrics);
        Assert.Equal(traceLength, row.Events.Count);
        Assert.Equal(marks == 0 ? 1 : 0, calls);
    }

    [Fact]
    public async Task ReplacementBuildsTheResultAndAThrowingOneFailsClosed()
    {
        List<int> seen = [];
        var runner = new Runner(Registry(async t =>
            seen.Add(await t.ReadAsync("read", _ => Task.FromResult(1), label => label.Length))));
        Assert.True((await runner.RunAsync(runner.Parse(Plan()))).Passed);
        Assert.Equal([1, 9], seen);

        var swallowing = new Runner(Registry(async t =>
        {
            try { await t.ReadAsync<int>("read", _ => Task.FromResult(1), label => throw new KeyNotFoundException(label)); }
            catch (KeyNotFoundException) { }
        }));
        var rows = (await swallowing.RunAsync(swallowing.Parse(Plan()))).Results;
        Assert.Equal([("control", "Passed"), ("treatment", "Infrastructure Error")], rows.Select(r => (r.Arm, r.Outcome)));
        Assert.IsType<KeyNotFoundException>(rows[1].Error);
    }

    [Fact]
    public async Task DelayRechecksStopBeforeCallingHost()
    {
        int calls = 0;
        int checks = 0;
        var runner = new Runner(Registry(t => t.ReadAsync("read", _ =>
        {
            calls++;
            return Task.FromResult("ordinary");
        })), stop: () => ++checks == 6);
        var plan = runner.Parse(Plan("""{"kind":"delay","operation":"read","ms":1}"""));
        var row = (await runner.RunAsync(plan)).Results[1];
        Assert.Equal("Aborted", row.Outcome);
        Assert.Equal(1, calls);
        Assert.Equal("inject", row.Events[^1].Kind);
    }

    [Fact]
    public async Task RealCancellationInterruptsDelayAndDisposesScenario()
    {
        int disposed = 0;
        using var cts = new CancellationTokenSource();
        var runner = new Runner(Registry(async t =>
        {
            if (t.Arm == "treatment") cts.CancelAfter(5);
            await t.ReadAsync("read", _ => Task.FromResult("ordinary"));
        }, () => disposed++));
        var experiment = runner.Parse(Plan("""{"kind":"delay","operation":"read","ms":1000}"""));
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => runner.RunAsync(experiment, cancellationToken: cts.Token));
        Assert.Equal(2, disposed);
    }

    [Fact]
    public async Task ConcurrentOperationsAreSerializedAndRecursionFailsClosed()
    {
        int active = 0, peak = 0;
        var runner = new Runner(Registry(async t =>
        {
            Task<bool> Call() => t.CallAsync("call", async _ =>
            {
                peak = Math.Max(peak, Interlocked.Increment(ref active));
                await Task.Yield();
                Interlocked.Decrement(ref active);
                return true;
            });
            await Task.WhenAll(Call(), Call());
            await t.CallAsync("call", _ => Call());
        }));
        var row = Assert.Single((await runner.RunAsync(runner.Parse(Plan()))).Results);
        Assert.Equal(1, peak);
        Assert.Equal("Infrastructure Error", row.Outcome);
        Assert.Equal(3, row.Events.Count);
    }

    [Fact]
    public async Task CustomHandlersRemainHostBoundAndEvaluatorErrorsDoNotLeak()
    {
        const string custom = """{"kind":"custom","operation":"read"}""";
        var registry = Registry(t => t.ReadAsync("read", _ => Task.FromResult("sensitive-data")));
        var runner = new Runner(registry, new Dictionary<string, FaultHandler>
        {
            ["custom"] = (_, _) => ValueTask.FromResult(FaultEffect.Continue)
        }, new Dictionary<string, Evaluator>
        {
            ["judge"] = (obs, _) => obs.Arm == "treatment" ? throw new Exception("sensitive-data") : ValueTask.FromResult<bool?>(true)
        });
        var plan = runner.Parse(Plan(custom, Check + """,{"kind":"evaluator","name":"judge"}""", trials: 3));
        Assert.Throws<FormatException>(() => new Runner(registry).Validate(plan));
        var run = await runner.RunAsync(plan, "custom-variant");
        Assert.Equal(2, run.Results.Count);
        Assert.Equal("Infrastructure Error", run.Results[1].Outcome);
        Assert.Equal("custom", run.Results[1].Events[^1].Name);
        Assert.Empty(run.Results[1].Metrics);
        Assert.Equal("sensitive-data", run.Results[1].Error?.Message);
        Assert.DoesNotContain("sensitive-data", run.ToJson());
        Assert.Equal(run.ToJson(), Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())).ToJson());
    }

    [Fact]
    public async Task UnhandledSyntheticSignalFailsWithoutClaimingFinalMeasurements()
    {
        var runner = new Runner(Registry(t => t.ReadAsync("read", _ => Task.FromResult("ordinary"))));
        var run = await runner.RunAsync(runner.Parse(Plan("""{"kind":"fail","operation":"read"}""")));
        Assert.Equal("Failed", run.Results[1].Outcome);
        Assert.Equal(["unhandled"], run.Results[1].Issues);
        Assert.Empty(run.Results[1].Metrics);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task DeadlineAbortsAHungArmAndClosesItForAbandonedWork(bool cooperative)
    {
        var release = new TaskCompletionSource();
        var late = new TaskCompletionSource<Exception?>(TaskCreationOptions.RunContinuationsAsynchronously);
        var runner = new Runner(Registry(async (t, ct) =>
        {
            try { await t.WriteAsync("write", _ => Task.FromResult(new Receipt<int>(1, true))); }
            catch (InjectedFault)
            {
                if (cooperative) await Task.Delay(Timeout.Infinite, ct);
                await release.Task;
                try
                {
                    await t.CallAsync("call", _ => Task.FromResult(true));
                    late.SetResult(null);
                }
                catch (Exception ex) { late.SetResult(ex); }
            }
        }));
        // The deadline also binds the control arm in real time, so it leaves a busy machine room.
        var run = await runner.RunAsync(runner.Parse(Plan("""{"kind":"response_loss","operation":"write"}""",
            checks: """{"kind":"max","metric":"count","limit":1}""", trials: 3, deadlineMs: 1000)));
        Assert.Equal([("control", "Passed", ""), ("treatment", "Aborted", "deadline")],
            run.Results.Select(r => (r.Arm, r.Outcome, string.Join(',', r.Issues))));
        Assert.Equal(["call", "commit", "inject"], run.Results[1].Events.Select(e => e.Kind));
        Assert.Empty(run.Results[1].Metrics);
        Assert.False(run.Passed);
        Assert.Equal(run.ToJson(), Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())).ToJson());
        if (cooperative) return;
        release.SetResult();
        Assert.IsType<InvalidOperationException>(await late.Task.WaitAsync(TimeSpan.FromSeconds(10)));
        Assert.Equal(3, run.Results[1].Events.Count);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task SwallowedStopSignalStillAbortsTheArm(bool mark)
    {
        var runner = new Runner(Registry(t =>
        {
            try { t.Stop(); }
            catch (ExperimentStoppedException) when (!mark) { }
            catch (Exception) { t.Mark("swallowed"); }
            return Task.CompletedTask;
        }));
        var row = Assert.Single((await runner.RunAsync(runner.Parse(Plan()))).Results);
        Assert.Equal(("Aborted", "aborted"), (row.Outcome, Assert.Single(row.Issues)));
        Assert.Empty(row.Metrics);
        Assert.Empty(row.Events);
    }

    [Fact]
    public async Task ChildFailureAfterAbortIsAnAbortNotAnInfrastructureError()
    {
        var runner = new Runner(Registry(async t =>
        {
            var child = t.Fork(_ => Task.FromException(new InvalidOperationException("child")));
            try { t.Stop(); }
            catch (ExperimentStoppedException) { }
            try { await child; }
            catch (InvalidOperationException) { }
        }));
        var row = Assert.Single((await runner.RunAsync(runner.Parse(Plan()))).Results);
        Assert.Equal(("Aborted", "aborted"), (row.Outcome, Assert.Single(row.Issues)));
    }

    [Fact]
    public async Task AGathersMembersCountBeforeTheyStartSoForksStayWithin256()
    {
        async Task<string> Outcome(int count)
        {
            var runner = new Runner(Registry(async t =>
            {
                await t.GatherAsync(
                    async ct => await Task.WhenAll(Enumerable.Range(0, count).Select(_ => t.Fork(_ => Task.CompletedTask))),
                    _ => Task.CompletedTask);
            }));
            return (await runner.RunAsync(runner.Parse(Plan()))).Results[0].Outcome;
        }
        Assert.NotEqual("Aborted", await Outcome(254));
        Assert.Equal("Aborted", await Outcome(255));
    }

    [Fact]
    public async Task AnArmHasAtMost256MetricsSoEveryRecordStaysReadable()
    {
        int count = 256;
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind> { ["read"] = OperationKind.Read },
            _ => new Metrics(() => count));
        var runner = new Runner(registry);
        var plan = runner.Parse(Plan());
        var row = Assert.Single((await runner.RunAsync(plan)).Results);
        Assert.Equal(("Infrastructure Error", "infrastructure"), (row.Outcome, Assert.Single(row.Issues)));
        Assert.Contains("at most 256 metrics", row.Error!.Message);
        count = 255;
        var run = await runner.RunAsync(plan);
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
        var document = JsonNode.Parse(run.ToJson())!;
        document["results"]![0]!["metrics"]!["extra"] = 0;
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString())));
    }

    private sealed class Metrics(Func<int> count) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            Task.FromResult<IReadOnlyDictionary<string, int>>(
                Enumerable.Range(0, count()).ToDictionary(i => $"m{i}", _ => 0).Append(new("count", 1)).ToDictionary());
    }

    [Fact]
    public async Task ManifestIsRecordedButIsNeitherDesignNorEvidence()
    {
        var runner = new Runner(Registry(async t =>
        {
            try { await t.WriteAsync("write", _ => Task.FromResult(new Receipt<int>(1, true))); }
            catch (InjectedFault) { }
        }));
        var plan = runner.Parse(Plan("""{"kind":"response_loss","operation":"write"}""",
            checks: """{"kind":"max","metric":"count","limit":1}"""));
        var first = await runner.RunAsync(plan, manifest: new Dictionary<string, string> { ["model"] = "gpt-5.4-nano" });
        var second = await runner.RunAsync(plan, manifest: new Dictionary<string, string> { ["model"] = "gpt-6-luna" });
        Assert.Equal("gpt-5.4-nano", first.Manifest["model"]);
        Assert.Equal(["perturb.sdk", "perturb.version", "perturb.runtime", "perturb.os", "model"], first.Manifest.Keys);
        Assert.Equal(("dotnet", Experiment.SdkVersion), (first.Manifest["perturb.sdk"], first.Manifest["perturb.version"]));
        Assert.True(JsonElement.DeepEquals(first.Design, second.Design));
        Assert.Equal(first, second);
        Assert.Equal(first.GetHashCode(), second.GetHashCode());
        Assert.NotEqual(first, first with { Variant = "other" });
        var change = Comparison.Compute(first, second);
        Assert.Equal("unchanged", change.Verdict);
        Assert.Equal(0d, change.Difference);
        Assert.Null(change.Newcombe95);
        var parsed = Run.Parse(Encoding.UTF8.GetBytes(second.ToJson()));
        Assert.Equal(second.Manifest, parsed.Manifest);
        Assert.Equal(second, parsed);
        Assert.Equal("sha256:e3b0c44298fc1c14", Experiment.Fingerprint(""));
        Assert.Equal("sha256:ba7816bf8f01cfea", Experiment.Fingerprint("abc"));
        Dictionary<string, string>[] invalid =
        [
            new() { ["perturb.sdk"] = "x" },
            new() { ["model"] = "two\nlines" },
            new() { ["bad key"] = "x" },
            new() { ["model"] = "" },
            new() { ["model"] = new string('x', 129) },
            Enumerable.Range(0, 33).ToDictionary(i => $"k{i}", _ => "x"),
            new() { ["api_key"] = "x" },
            new() { ["sessionToken"] = "x" },
            new() { ["endpoint"] = "https://x.invalid/?sig=abc" },
            new() { ["model"] = "sk-" + new string('a', 24) }
        ];
        foreach (var manifest in invalid)
            await Assert.ThrowsAsync<ArgumentException>(() => runner.RunAsync(plan, manifest: manifest));
    }

    [Fact]
    public void NewcombeIntervalMatchesPublishedExample()
    {
        // Newcombe (1998), method 10, example (a): 56/70 versus 48/80.
        var design = Experiment.Create("demo", "demo", "redacted", [new Fault("post", "response_loss")],
            [new Check("max", "count", 1)], trials: 80).Definition();
        // A failed control suppresses its treatment: the same design gives a smaller n.
        Run Runs(int failures, int evaluated) => new(Experiment.Version, "demo", "demo", "x", Enumerable.Range(1, 80)
            .SelectMany(n => n > evaluated
                ? new[] { new Result(n, "control", "Failed", ["check-1"], new Dictionary<string, int> { ["count"] = 2 }, []) }
                : new[]
                {
                    new Result(n, "control", "Passed", [], new Dictionary<string, int> { ["count"] = 0 }, []),
                    new Result(n, "treatment", n <= failures ? "Failed" : "Passed", n <= failures ? ["check-1"] : [],
                        new Dictionary<string, int> { ["count"] = n % 7 }, [new TraceEvent(1, "inject", "fail", "agent", 1)])
                }).ToArray(), design);
        var change = Comparison.Compute(Runs(48, 80), Runs(56, 70));
        Assert.Equal(0.2, change.Difference!.Value, 1e-12);
        Assert.Equal((0.0524, 0.3339), (Math.Round(change.Newcombe95![0], 4), Math.Round(change.Newcombe95[1], 4)));
        Assert.Equal(("regressed", "newcombe"), (change.Verdict, change.Method));
        Assert.Equal(["attrition"], change.Warnings);
        Assert.Equal((80, 70, 10, 0), (change.After.Planned, change.After.Treated, change.After.Suppressed, change.After.Excluded));
        Assert.Equal("insufficient", Comparison.Compute(Runs(0, 0), Runs(1, 2)).Verdict);
        var other = Experiment.Create("demo", "demo", "redacted", [new Fault("post", "response_loss")],
            [new Check("max", "count", 2)], trials: 80).Definition();
        Assert.Throws<ArgumentException>(() => Comparison.Compute(Runs(1, 2), Runs(1, 2) with { Design = other }));
    }

    private sealed class Lambda(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);
    }

    private static ScenarioRegistry Measured(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body)
    {
        var registry = new ScenarioRegistry();
        registry.Register("probe", new Dictionary<string, OperationKind>
        {
            ["read"] = OperationKind.Read,
            ["write"] = OperationKind.Write,
            ["call"] = OperationKind.Call
        }, _ => new Lambda(body));
        return registry;
    }

    private static IReadOnlyDictionary<string, int> Count(int count) => new Dictionary<string, int> { ["count"] = count };

    [Fact]
    public async Task SwallowedDefectsStillEndTheArmAsInfrastructureError()
    {
        var runner = new Runner(Registry(async t =>
        {
            try { await t.ReadAsync("lookup", _ => Task.FromResult("ok")); }
            catch (Exception) { t.Mark("swallowed"); }
        }));
        var run = await runner.RunAsync(runner.Parse(Plan()));
        var row = Assert.Single(run.Results);
        Assert.Equal(("Infrastructure Error", "infrastructure"), (row.Outcome, Assert.Single(row.Issues)));
        Assert.Contains("'lookup'", Assert.IsType<InvalidOperationException>(row.Error).Message);
        Assert.Contains("'lookup'", Assert.Throws<InvalidOperationException>(run.AssertPassed).Message);
        Assert.DoesNotContain("lookup", run.ToJson());
        Assert.Equal(3, run.ExitCode);

        var custom = new Runner(Registry(async t =>
        {
            try { await t.ReadAsync("read", _ => Task.FromResult("ok")); }
            catch (Exception) { t.Mark("swallowed"); }
        }), new Dictionary<string, FaultHandler> { ["stale"] = (_, _) => throw new InvalidOperationException("handler bug") });
        var rows = (await custom.RunAsync(custom.Parse(Plan("""{"kind":"stale","operation":"read"}""")))).Results;
        Assert.Equal([("control", "Passed"), ("treatment", "Infrastructure Error")], rows.Select(r => (r.Arm, r.Outcome)));
        Assert.Equal("handler bug", rows[1].Error?.Message);
    }

    [Fact]
    public async Task NotesNeverChangeAVerdict()
    {
        const string checks = """
            {"kind":"within","event":"lost","then":"review","steps":1},
            {"kind":"require","event":"provider_error"}
            """;
        var noted = new Runner(Registry(t =>
        {
            t.Mark("lost");
            t.Note("provider_error");
            t.Mark("review");
            return Task.CompletedTask;
        }));
        var control = (await noted.RunAsync(noted.Parse(Plan(checks: checks)))).Results[0];
        Assert.Equal(("Failed", "check-2"), (control.Outcome, Assert.Single(control.Issues)));

        var runner = new Runner(Registry(async t =>
        {
            t.Note("provider_error");
            try { await t.WriteAsync("write", _ => Task.FromResult(new Receipt<int>(1, true))); }
            catch (InjectedFault) { t.Note("lost"); }
        }));
        var run = await runner.RunAsync(runner.Parse(Plan("""{"kind":"response_loss","operation":"write"}""",
            """{"kind":"max","metric":"count","limit":1}""")));
        Assert.True(run.Passed);
        Assert.Equal(["note", "call", "commit", "inject", "note"], run.Results[1].Events.Select(e => e.Kind));
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));

        // Notes are a v1 event: a legacy record that contains one is rejected.
        var legacy = JsonNode.Parse(File.ReadAllText(Path.Combine(ContractTests.Corpus("records"), "python-refund-broken.json")))!;
        Assert.Equal(Experiment.LegacyVersion, Run.Parse(Encoding.UTF8.GetBytes(legacy.ToJsonString())).ApiVersion);
        var events = legacy["results"]![0]!["events"]!.AsArray();
        events.Insert(0, new JsonObject { ["seq"] = 0, ["kind"] = "note", ["name"] = "provider_error", ["agent"] = "agent", ["rule"] = 0 });
        for (int i = 0; i < events.Count; i++) events[i]!["seq"] = i + 1;
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(legacy.ToJsonString())));
    }

    [Fact]
    public async Task EvaluatorChecksAreDeclaredRegisteredAndAttested()
    {
        var registry = Registry(async t =>
        {
            try { await t.WriteAsync("write", _ => Task.FromResult(new Receipt<int>(1, true))); }
            catch (InjectedFault) { t.Mark("lost"); }
        });
        const string loss = """{"kind":"response_loss","operation":"write"}""";
        string checks = Check + """,{"kind":"evaluator","name":"calm"}""";
        Assert.Contains("register it", Assert.Throws<FormatException>(() => new Runner(registry).Parse(Plan(loss, checks))).Message);
        var calm = new Dictionary<string, Evaluator> { ["calm"] = (obs, _) => ValueTask.FromResult<bool?>(obs.Arm == "control") };
        Assert.Contains("no check uses it",
            Assert.Throws<FormatException>(() => new Runner(registry, evaluators: calm).Parse(Plan(loss))).Message);
        var runner = new Runner(registry, evaluators: calm);
        var plan = runner.Parse(Plan(loss, checks));
        var run = await runner.RunAsync(plan);
        Assert.Equal([("Passed", ""), ("Failed", "check-2")], run.Results.Select(r => (r.Outcome, string.Join(',', r.Issues))));
        Assert.Equal(1, run.ExitCode);
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
        Assert.Throws<ArgumentException>(() => plan.Definition(version: Experiment.LegacyVersion));
        var legacy = Plan(loss, checks).Replace("\"perturb.dev/v1\"", "\"perturb.dev/v1alpha1\"").Replace("\"deadline_ms\":300000,", "");
        Assert.Contains("Evaluator checks need", Assert.Throws<FormatException>(() => Experiment.Parse(legacy)).Message);
    }

    [Fact]
    public async Task ReplayRequiresEverySelectedPostCommitLoss()
    {
        var runner = new Runner(Registry(async t =>
        {
            for (int i = 0; i < 3; i++)
            {
                try { await t.WriteAsync("write", _ => Task.FromResult(new Receipt<int>(1, true))); }
                catch (InjectedFault) { t.Mark("lost"); }
            }
        }));
        var run = await runner.RunAsync(runner.Parse(Plan("""{"kind":"response_loss","operation":"write","limit":2}""")));
        Assert.True(run.Passed);
        var record = JsonNode.Parse(run.ToJson())!;
        var events = record["results"]![1]!["events"]!.AsArray();
        var second = events.Select((e, i) => (e, i)).Where(p => (string?)p.e!["kind"] == "inject").ElementAt(1).i;
        events.RemoveAt(second);
        for (int i = 0; i < events.Count; i++) events[i]!["seq"] = i + 1;
        Assert.Contains("response_loss",
            Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(record.ToJsonString()))).Message);
    }

    [Fact]
    public void LegacyDefinitionsHaveBuiltInKindsAndShortDelays()
    {
        var legacy = JsonNode.Parse(File.ReadAllText(Path.Combine(ContractTests.Corpus("definitions"), "refund.json")))!;
        var custom = legacy.DeepClone();
        custom["faults"] = new JsonArray(new JsonObject { ["kind"] = "rate_limit", ["operation"] = "issue_refund" });
        Assert.Contains("built-in kinds only", Assert.Throws<FormatException>(
            () => Experiment.Parse(custom.ToJsonString(), new HashSet<string> { "rate_limit" })).Message);
        var slow = legacy.DeepClone();
        slow["faults"] = new JsonArray(new JsonObject { ["kind"] = "delay", ["operation"] = "issue_refund", ["ms"] = 2000 });
        Assert.Throws<FormatException>(() => Experiment.Parse(slow.ToJsonString()));
        slow["apiVersion"] = Experiment.Version;
        slow["deadline_ms"] = 300_000;
        var current = Experiment.Parse(slow.ToJsonString());
        Assert.Equal(2000, current.Faults[0].Ms);
        Assert.Throws<ArgumentException>(() => current.Definition(version: Experiment.LegacyVersion));
    }

    [Fact]
    public async Task ExitCodesAndJUnitSeparateViolationsFromMissingEvidence()
    {
        string max = """{"kind":"max","metric":"count","limit":1}""";
        var violating = new Runner(Measured((_, _) => Task.FromResult(Count(2))));
        Assert.Equal(1, (await violating.RunAsync(violating.Parse(Plan(checks: max)))).ExitCode);
        var unexercised = new Runner(Measured((_, _) => Task.FromResult(Count(0))));
        var missing = await unexercised.RunAsync(unexercised.Parse(Plan(checks: max)));
        Assert.Equal(3, missing.ExitCode);
        var directory = Directory.CreateTempSubdirectory("perturb-junit-").FullName;
        try
        {
            Reports.Write(missing, directory);
            var suite = XDocument.Load(Path.Combine(directory, "junit.xml")).Root!;
            Assert.Equal(("0", "1"), (suite.Attribute("failures")!.Value, suite.Attribute("errors")!.Value));
            Assert.Equal("Not Exercised", suite.Descendants("error").Single().Attribute("message")!.Value);
            Assert.Empty(Directory.GetFiles(directory, "*.tmp"));
        }
        finally { Directory.Delete(directory, recursive: true); }
    }

    [Fact]
    public async Task ReportReplacesAStaleComparison()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        using var reader = new StreamReader(typeof(EngineTests).Assembly.GetManifestResourceStream("refund.json")!);
        var plan = runner.Parse(reader.ReadToEnd());
        var fixedRun = await runner.RunAsync(plan);
        var before = await runner.RunAsync(plan, "broken");
        var directory = Directory.CreateTempSubdirectory("perturb-report-").FullName;
        try
        {
            Reports.Write(fixedRun, directory, before);
            Assert.True(File.Exists(Path.Combine(directory, "comparison.json")));
            Reports.Write(before, directory);
            Assert.False(File.Exists(Path.Combine(directory, "comparison.json")));
            Assert.Equal(before, Run.Parse(File.ReadAllBytes(Path.Combine(directory, "run.json"))));
            Assert.Contains("check-1 (max refunds 1, observed 2)",
                Reports.Explain(before.Results[1], before));
        }
        finally { Directory.Delete(directory, recursive: true); }
    }

    [Fact]
    public async Task StopAndCallerCancellationCancelManagedChildren()
    {
        var stopped = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var running = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var runner = new Runner(Registry(async t =>
        {
            _ = t.Fork(async ct =>
            {
                running.SetResult();
                try { await Task.Delay(30_000, ct); }
                catch (OperationCanceledException) { stopped.SetResult(); throw; }
            });
            await running.Task;
            t.Stop();
        }));
        var row = Assert.Single((await runner.RunAsync(runner.Parse(Plan()))).Results);
        Assert.Equal(("Aborted", "aborted"), (row.Outcome, Assert.Single(row.Issues)));
        await stopped.Task.WaitAsync(TimeSpan.FromSeconds(10));

        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var cancelled = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var cts = new CancellationTokenSource();
        var waiting = new Runner(Registry(async t => await t.Fork(async ct =>
        {
            started.SetResult();
            try { await Task.Delay(30_000, ct); }
            catch (OperationCanceledException) { cancelled.SetResult(); throw; }
        })));
        var execution = waiting.RunAsync(waiting.Parse(Plan()), cancellationToken: cts.Token);
        await started.Task.WaitAsync(TimeSpan.FromSeconds(10));
        cts.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => execution);
        await cancelled.Task.WaitAsync(TimeSpan.FromSeconds(10));
    }

    [Fact]
    public async Task EscapedCancellationIsAnArmErrorUnlessTheCallerCancelled()
    {
        // An HttpClient timeout surfaces as TaskCanceledException without the caller cancelling anything.
        var runner = new Runner(Registry(async t =>
        {
            await t.ReadAsync("read", _ => Task.FromResult("value"));
            throw new TaskCanceledException("The request was canceled due to the configured HttpClient.Timeout.");
        }));
        var run = await runner.RunAsync(runner.Parse(Plan(trials: 2)));
        Assert.Equal(("Infrastructure Error", "infrastructure"),
            (run.Results[0].Outcome, Assert.Single(run.Results[0].Issues)));
        Assert.IsType<TaskCanceledException>(run.Results[0].Error);
        Assert.Equal(3, run.ExitCode);
    }

    [Fact]
    public async Task AnUnregisteredFaultHandlerKindOrALongDelayIsRejectedBeforeRunning()
    {
        var runner = new Runner(Registry(_ => Task.CompletedTask));
        Assert.Contains("shorter than deadline_ms", Assert.Throws<FormatException>(
            () => runner.Parse(Plan("""{"kind":"delay","operation":"read","ms":1000}""", deadlineMs: 1000))).Message);
        Assert.Contains("register a handler", Assert.Throws<FormatException>(
            () => runner.Validate(Experiment.Parse(Plan("""{"kind":"stale","operation":"read"}"""), new HashSet<string> { "stale" }))).Message);
        Assert.Contains("register that operation", Assert.Throws<FormatException>(
            () => runner.Parse(Plan("""{"kind":"fail","operation":"missing"}"""))).Message);
        await Task.CompletedTask;
    }

    private const string CartPlan = """
        {"apiVersion":"perturb.dev/v1","name":"cart","target":"cart","trials":1,"seed":0,
         "hypothesis":"Two items added at once both stay in the cart.","faults":[FAULT],
         "checks":[{"kind":"min","metric":"items","limit":2}]}
        """;

    private sealed class Items(Func<Trial, CancellationToken, Task<int>> body) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            new Dictionary<string, int> { ["items"] = await body(trial, cancellationToken) };

        public ValueTask DisposeAsync() => default;
    }

    private static Task<Run> RunItems(Func<Trial, CancellationToken, Task<int>> body,
        string fault = """{"kind":"defer","operation":"post","invocation":1}""")
    {
        var registry = new ScenarioRegistry();
        registry.Register("cart", new Dictionary<string, OperationKind>
        {
            ["get"] = OperationKind.Read,
            ["post"] = OperationKind.Write,
        }, _ => new Items(body));
        var runner = new Runner(registry);
        return runner.RunAsync(runner.Parse(CartPlan.Replace("FAULT", fault)));
    }

    // Two members add an item each by reading the cart and writing it back.
    private static async Task<int> Cart(Trial trial, CancellationToken cancellationToken)
    {
        var stored = new List<string>();
        async Task<string> Add(string item, string agent, int pause, CancellationToken ct)
        {
            // Member 1 waits longer before its first call: the schedule, not timing, decides the order.
            await Task.Delay(pause, ct);
            var seen = await trial.ReadAsync("get", _ => Task.FromResult(string.Join(',', stored)), agent);
            await trial.WriteAsync("post", _ =>
            {
                stored.Clear();
                stored.AddRange(seen.Split(',', StringSplitOptions.RemoveEmptyEntries));
                stored.Add(item);
                return Task.FromResult(new Receipt<bool>(true, true));
            }, agent);
            return item;
        }

        var added = await trial.GatherAsync(ct => Add("tea", "first", 20, ct), ct => Add("milk", "second", 0, ct));
        return added.SequenceEqual(["tea", "milk"]) ? stored.Count : -1;
    }

    private static (string, string, string)[] Trace(Result row) => [.. row.Events.Select(e => (e.Kind, e.Name, e.Agent))];

    [Fact]
    public async Task ConcurrentMembersRunInScheduleOrderAndDeferReordersThem()
    {
        var run = await RunItems(Cart);
        var (control, treatment) = (run.Results[0], run.Results[1]);
        // Without a fault the first member's calls go first, whatever the timing.
        Assert.Equal([
            ("call", "get", "first"),
            ("call", "post", "first"),
            ("commit", "post", "first"),
            ("call", "get", "second"),
            ("call", "post", "second"),
            ("commit", "post", "second"),
        ], Trace(control));
        // Deferring the first write lets the second member read and write in between: the first write then commits a
        // cart without the second item.
        Assert.Equal([
            ("call", "get", "first"),
            ("call", "post", "first"),
            ("inject", "defer", "first"),
            ("call", "get", "second"),
            ("call", "post", "second"),
            ("commit", "post", "second"),
            ("commit", "post", "first"),
        ], Trace(treatment));
        Assert.Equal(("Passed", "Failed"), (control.Outcome, treatment.Outcome));
        Assert.Equal((2, 1), (control.Metrics["items"], treatment.Metrics["items"]));
        Assert.Equal("violation", run.Verdict);
        Assert.Equal(run.ToJson(), Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())).ToJson());
        // Deferring the first read instead lets it see the second item: no loss.
        var reads = await RunItems(Cart, """{"kind":"defer","operation":"get","invocation":1}""");
        Assert.Equal("passed", reads.Verdict);
    }

    [Fact]
    public async Task ACommitOutOfCallOrderNeedsADeferredCall()
    {
        var document = JsonNode.Parse((await RunItems(Cart)).ToJson())!;
        // The control has no fault, so its first commit cannot wait for the second member's calls.
        var events = document["results"]![0]!["events"]!.AsArray();
        var commit = events[2]!;
        events.RemoveAt(2);
        events.Add(commit);
        for (int i = 0; i < events.Count; i++) events[i]!["seq"] = i + 1;
        Assert.Contains("Commit", Assert.Throws<FormatException>(
            () => Run.Parse(Encoding.UTF8.GetBytes(document.ToJsonString()))).Message);
    }

    [Fact]
    public async Task GatherFailsClosedWhenNestedOrWhenAMemberOverlapsItself()
    {
        static Task<string> Get(Trial trial) => trial.ReadAsync("get", async _ =>
        {
            await Task.Yield();
            return "";
        });

        var nested = await RunItems(async (trial, _) =>
        {
            await trial.GatherAsync(_ => trial.GatherAsync(_ => Task.FromResult(1)));
            return 2;
        });
        var overlapping = await RunItems(async (trial, _) =>
        {
            // The first read waits until the second has started, so the two are in flight at once on any machine.
            var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            Task<string> Held() => trial.ReadAsync("get", async _ =>
            {
                await started.Task;
                return "";
            });
            await trial.GatherAsync(async _ =>
            {
                var first = Held();
                var second = Held();
                started.SetResult();
                await Task.WhenAll(first, second);
            });
            return 2;
        });
        // A failing member does not stop the others; the gather throws its exception after.
        var failing = await RunItems(async (trial, _) =>
        {
            try { await trial.GatherAsync(_ => Get(trial), _ => Task.FromException<string>(new KeyNotFoundException())); }
            catch (KeyNotFoundException) { return 2; }
            return 0;
        });
        Assert.Equal("Infrastructure Error", nested.Results[0].Outcome);
        Assert.Equal("Infrastructure Error", overlapping.Results[0].Outcome);
        Assert.Equal("Passed", failing.Results[0].Outcome);
    }

    private sealed class ThrowingDisposeScenario(Func<Trial, CancellationToken, Task<IReadOnlyDictionary<string, int>>> body)
        : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);

        public ValueTask DisposeAsync() => ValueTask.FromException(new InvalidOperationException("dispose failed"));
    }

    [Fact]
    public async Task SynchronousOverrunAndCancellationCallbacksPreserveDeadlineAndAbortPrecedence()
    {
        var registry = new ScenarioRegistry();
        registry.Register("sync", new Dictionary<string, OperationKind> { ["get"] = OperationKind.Read },
            _ => new Lambda(async (t, _) =>
            {
                try { await t.ReadAsync("get", _ => Task.FromResult("ok")); }
                catch (InjectedFault) { }
                if (t.Arm == "treatment") Thread.Sleep(160);
                return new Dictionary<string, int> { ["ok"] = 1 };
            }));
        var plan = Experiment.Create("sync-deadline", "sync", "Synchronous overruns cannot pass a deadline.",
            [new Fault("get", "fail")], [new Check("min", "ok", 1)], trials: 1, deadlineMs: 100);
        var overrun = await new Runner(registry).RunAsync(plan);
        Assert.Equal("Aborted", overrun.Results[1].Outcome);
        Assert.Equal(["deadline"], overrun.Results[1].Issues);

        // Throwing cancellation callback during deadline expiration still yields deadline, not Infrastructure Error.
        var cbRegistry = new ScenarioRegistry();
        cbRegistry.Register("cb", new Dictionary<string, OperationKind> { ["get"] = OperationKind.Read },
            _ => new Lambda(async (t, ct) =>
            {
                t.Mark("started");
                using var _ = ct.Register(() => throw new InvalidOperationException("callback boom"));
                await Task.Delay(5000, ct);
                return new Dictionary<string, int> { ["ok"] = 1 };
            }));
        var cbRun = await new Runner(cbRegistry).RunAsync(Experiment.Create("cb-deadline", "cb",
            "Throwing cancellation callback cannot hide deadline.",
            [new Fault("get", "fail")], [new Check("min", "ok", 1)], trials: 1, deadlineMs: 100));
        Assert.Equal("Aborted", cbRun.Results[0].Outcome);
        Assert.Equal(["deadline"], cbRun.Results[0].Issues);
        Assert.Contains(cbRun.Results[0].Events, e => e.Kind == "mark" && e.Name == "started");

        // Explicit Stop followed by throwing DisposeAsync preserves Aborted over Infrastructure Error.
        var disposeRegistry = new ScenarioRegistry();
        disposeRegistry.Register("disp", new Dictionary<string, OperationKind> { ["get"] = OperationKind.Read },
            _ => new ThrowingDisposeScenario((t, _) => { t.Stop(); return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int>()); }));
        var dispRun = await new Runner(disposeRegistry).RunAsync(Experiment.Create("disp-abort", "disp",
            "Stop wins over dispose failures.",
            [new Fault("get", "fail")], [new Check("min", "ok", 1)], trials: 1));
        Assert.Equal("Aborted", dispRun.Results[0].Outcome);
        Assert.Equal(["aborted"], dispRun.Results[0].Issues);
    }

    [Fact]
    public async Task UnjoinedGatherForkInjectedAndDeferredWriteLimitMatchPython()
    {
        // Unjoined GatherAsync member fails the arm as Infrastructure Error.
        var unjoinedReg = new ScenarioRegistry();
        unjoinedReg.Register("probe", new Dictionary<string, OperationKind> { ["get"] = OperationKind.Read },
            _ => new Lambda(async (t, ct) =>
            {
                var bg = t.GatherAsync(
                    async c => { await Task.Delay(250, c); return "late"; },
                    _ => Task.FromResult("fast"));
                await Task.Delay(10, ct);
                try { await t.ReadAsync("get", _ => Task.FromResult("ok")); }
                catch (InjectedFault) { }
                GC.KeepAlive(bg);
                return new Dictionary<string, int> { ["ok"] = 1 };
            }));
        var plan = Experiment.Create("probe", "probe", "Concurrency lifecycle.",
            [new Fault("get", "fail")], [new Check("min", "ok", 1)], trials: 1);
        var leaked = await new Runner(unjoinedReg).RunAsync(plan);
        Assert.Equal("Infrastructure Error", leaked.Results[0].Outcome);

        // Fork child raising InjectedFault handled by scenario passes.
        var caughtReg = new ScenarioRegistry();
        caughtReg.Register("probe", new Dictionary<string, OperationKind> { ["get"] = OperationKind.Read },
            _ => new Lambda(async (t, ct) =>
            {
                var child = t.Fork(async inner => { _ = await t.ReadAsync("get", _ => Task.FromResult("ok")); });
                try { await child; }
                catch (InjectedFault) { return new Dictionary<string, int> { ["ok"] = 1 }; }
                return new Dictionary<string, int> { ["ok"] = 1 };
            }));
        var handled = await new Runner(caughtReg).RunAsync(plan);
        Assert.Equal(["Passed", "Passed"], handled.Results.Select(r => r.Outcome));

        // Unhandled InjectedFault with a pending Fork child stays Failed ["unhandled"].
        var unhandledReg = new ScenarioRegistry();
        unhandledReg.Register("probe", new Dictionary<string, OperationKind> { ["get"] = OperationKind.Read },
            variant => new Lambda(async (t, ct) =>
            {
                if (t.Arm == "treatment") _ = t.Fork(inner => Task.Delay(1000, inner));
                _ = await t.ReadAsync("get", inner => Task.FromResult("ok"));
                return new Dictionary<string, int> { ["ok"] = 1 };
            }));
        var unhandled = await new Runner(unhandledReg).RunAsync(plan);
        Assert.Equal("Failed", unhandled.Results[1].Outcome);
        Assert.Equal(["unhandled"], unhandled.Results[1].Issues);

        // Documents v1 entry-snapshotting parity with Python (issue #11 / ASTRA-01).
        var cartPlan = Experiment.Create("deferred-limit", "cart",
            "Deferred writes retain entry-snapshotted response_loss eligibility in v1.",
            [new Fault("save", "defer", "add_tea"), new Fault("save", "response_loss", Limit: 1)],
            [new Check("min", "items", 2)], trials: 1);
        var cartRun = await new Runner(ScenarioRegistry.BuiltIns()).RunAsync(cartPlan, "broken");
        var losses = cartRun.Results[1].Events.Where(e => e.Kind == "inject" && e.Name == "response_loss").ToArray();
        Assert.Equal(2, losses.Length);
        Assert.Equal(["add_milk", "add_tea"], losses.Select(e => e.Agent));
    }

    [Fact]
    public async Task CommitBindsToTheAttemptWhoseSelectionFollowsIt()
    {
        // Two deferred writes of one operation and agent: the record does not name the committing attempt, so the
        // reader must not assume the older one.
        var dir = new DirectoryInfo(AppContext.BaseDirectory);
        while (dir != null && !File.Exists(Path.Combine(dir.FullName, "conformance", "commit-binding.json")))
            dir = dir.Parent;
        Assert.NotNull(dir);
        var vector = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.FullName, "conformance", "commit-binding.json")))!;
        var cases = vector["cases"]!.AsArray();
        Assert.Equal(4, cases.Count(c => c!["valid"]!.GetValue<bool>()));
        foreach (var c in cases)
        {
            byte[] record = Encoding.UTF8.GetBytes(c!["record"]!.ToJsonString());
            if (!c["valid"]!.GetValue<bool>())
            {
                Assert.Throws<FormatException>(() => Run.Parse(record));
                continue;
            }
            Run.Parse(record);
            var commits = c["commits"]!.AsArray().Select(n => n!.GetValue<int>()).ToHashSet();
            var registry = new ScenarioRegistry();
            registry.Register("ledger", new Dictionary<string, OperationKind> { ["post"] = OperationKind.Write },
                _ => new Lambda(async (t, ct) =>
                {
                    int postings = 0;
                    async Task Attempt(int n, CancellationToken token)
                    {
                        try
                        {
                            await t.WriteAsync("post", _ =>
                            {
                                if (!commits.Contains(n)) return Task.FromResult(new Receipt<bool>(false, false));
                                Interlocked.Increment(ref postings);
                                return Task.FromResult(new Receipt<bool>(true, true));
                            }, "worker");
                        }
                        catch (InjectedFault) { }
                    }
                    await t.GatherAsync(token => Attempt(1, token), token => Attempt(2, token));
                    return new Dictionary<string, int> { ["postings"] = postings };
                }));
            var plan = Experiment.Create("commit-binding", "ledger", "A commit binds to the attempt that made it.",
                [new Fault("post", "defer", "worker", Limit: c["defer_limit"]!.GetValue<int>()),
                 new Fault("post", "response_loss", Invocation: c["loss_invocation"]!.GetValue<int>())],
                [new Check("max", "postings", 2)], trials: 1);
            var run = await new Runner(registry).RunAsync(plan);
            Assert.True(JsonNode.DeepEquals(c["record"]!["results"], JsonNode.Parse(run.ToJson())!["results"]),
                c["name"]!.GetValue<string>());
        }
    }

    [Fact]
    public async Task ReadersEnforceStructuralCapStrictDtoDelayDeadlineAndTraceInvariants()
    {
        // Pre-decode structural amplification cap (NEON-02).
        byte[] bomb = Encoding.UTF8.GetBytes("[" + string.Join(",", Enumerable.Repeat("{}", 440_000)) + "]");
        Assert.Throws<FormatException>(() => Run.Parse(bomb));

        // Delay >= deadline_ms and replace + response_loss conflict rejected at parse.
        Assert.Throws<FormatException>(() => Experiment.Create("bad", "probe", "Delay vs deadline.",
            [new Fault("op", "delay", Ms: 100)], [new Check("require", Event: "ok")], deadlineMs: 100));
        var conflict = Assert.Throws<FormatException>(() => Experiment.Create("bad", "probe", "Read/write conflict.",
            [new Fault("op", "replace", Value: "v"), new Fault("op", "response_loss")],
            [new Check("require", Event: "ok")]));
        Assert.Contains("both a read", conflict.Message, StringComparison.Ordinal);
        // A committed check makes its operation a write as well (#61).
        conflict = Assert.Throws<FormatException>(() => Experiment.Create("bad", "probe", "Read/write conflict.",
            [new Fault("op", "replace", Value: "v")], [new Check("committed", Metric: "ok") { Operation = "op" }],
            apiVersion: Experiment.V3, sampling: "scripted"));
        Assert.Contains("both a read", conflict.Message, StringComparison.Ordinal);

        var reg = new ScenarioRegistry();
        reg.Register("probe", new Dictionary<string, OperationKind> { ["op"] = OperationKind.Read },
            variant => new Lambda(async (t, ct) =>
            {
                try { _ = await t.ReadAsync("op", inner => Task.FromResult("ok")); }
                catch (InjectedFault) { }
                t.Mark("ok");
                return new Dictionary<string, int> { ["m"] = 1 };
            }));
        var plan = Experiment.Create("reader-check", "probe", "Verify strict record reading.",
            [new Fault("op", "replace", Value: "v")],
            [new Check("evaluator", Name: "ev"), new Check("max", "m", 1)], trials: 1);
        var runner = new Runner(reg, evaluators: new Dictionary<string, Evaluator>
        {
            ["ev"] = (_, _) => ValueTask.FromResult<bool?>(true)
        });
        string json = (await runner.RunAsync(plan)).ToJson();

        // Embedded design whitespace > 64 KiB still parses cleanly (ASTRA-19).
        string padded = json.Replace("\"hypothesis\":\"redacted\"", "\"hypothesis\":\"redacted\"" + new string(' ', 66_000));
        Assert.Equal("passed", Run.Parse(Encoding.UTF8.GetBytes(padded)).Verdict);

        // Undeclared Result.error property is rejected by strict wire DTO (ASTRA-18).
        string withError = json.Replace("\"outcome\":\"Passed\"", "\"error\":\"secret\",\"outcome\":\"Passed\"");
        Assert.Throws<JsonException>(() => Run.Parse(Encoding.UTF8.GetBytes(withError)));

        // Commit on operation proven to be read by replace is rejected (ASTRA-14).
        var node = JsonNode.Parse(json)!.AsObject();
        var readCommit = JsonNode.Parse(json)!.AsObject();
        readCommit["results"]![0]!["events"] = JsonNode.Parse(
            """[{"seq":1,"kind":"call","name":"op","agent":"agent","rule":0},{"seq":2,"kind":"commit","name":"op","agent":"agent","rule":0},{"seq":3,"kind":"mark","name":"ok","agent":"agent","rule":0}]""");
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(readCommit.ToJsonString())));

        // Duplicate, conflicting, and out-of-order evaluator issues are rejected (ASTRA-16 / NEON-03).
        foreach (string issues in new[] { """["check-1","check-1"]""", """["check-1","missing-1"]""", """["miss-1","check-1"]""" })
        {
            var badEv = JsonNode.Parse(json)!.AsObject();
            badEv["verdict"] = "violation";
            badEv["results"]![1]!["outcome"] = "Failed";
            badEv["results"]![1]!["issues"] = JsonNode.Parse(issues);
            Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(badEv.ToJsonString())));
        }

        // Control unhandled and uninjected treatment unhandled are rejected (ASTRA-17 / NEON-04).
        foreach (int idx in new[] { 0, 1 })
        {
            var badUnh = JsonNode.Parse(json)!.AsObject();
            badUnh["verdict"] = "violation";
            var targetRow = badUnh["results"]![idx]!.AsObject();
            targetRow["outcome"] = "Failed";
            targetRow["issues"] = JsonNode.Parse("""["unhandled"]""");
            targetRow["metrics"] = new JsonObject();
            targetRow["events"] = new JsonArray();
            if (idx == 0) badUnh["results"] = new JsonArray(targetRow.DeepClone());
            Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(badUnh.ToJsonString())));
        }

        // Impossible reordered commit across distinct actors is rejected (ASTRA-08).
        var deferPlan = Experiment.Create("order", "probe", "redacted",
            [new Fault("w", "defer", "a")], [new Check("max", "m", 1)], trials: 1);
        string reordered = $$"""
            {
              "apiVersion":"perturb.dev/v1","verdict":"passed","name":"order","target":"probe","variant":"custom",
              "manifest":{"perturb.sdk":"dotnet"},
              "design":{{deferPlan.Definition(redact: true).GetRawText()}},
              "results":[
                {"trial":1,"arm":"control","outcome":"Passed","issues":[],"metrics":{"m":1},"events":[]},
                {"trial":1,"arm":"treatment","outcome":"Passed","issues":[],"metrics":{"m":1},"events":[
                  {"seq":1,"kind":"call","name":"w","agent":"a","rule":0},
                  {"seq":2,"kind":"inject","name":"defer","agent":"a","rule":1},
                  {"seq":3,"kind":"call","name":"w","agent":"b","rule":0},
                  {"seq":4,"kind":"commit","name":"w","agent":"a","rule":0},
                  {"seq":5,"kind":"commit","name":"w","agent":"b","rule":0}
                ]}
              ]
            }
            """;
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(reordered)));
        _ = node;
    }
}
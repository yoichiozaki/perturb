using System.Collections.Concurrent;
using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace Perturb.Tests;

/// <summary>Parallel tool calls run as a gather (ADR 0067, #83): the shared vectors of conformance/parallel.json.</summary>
public sealed class ParallelTests
{
    private static readonly string Root = FactsTests.Root.FullName;
    private static readonly JsonObject Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, "conformance", "parallel.json")))!.AsObject();
    private static readonly ConcurrentDictionary<string, Lazy<Task<Run>>> Runs = new();

    /// <summary>
    /// A framework's tool loop: each answer of the model in turn, its calls started in the order listed, each invoked at
    /// once, through one port. A serial answer runs each call after the one before has finished; an answer in a gather
    /// runs as the one member of <see cref="Trial.GatherAsync(Func{CancellationToken, Task}[])"/>. Each action yields
    /// and finishes only once every call of its answer has started, as on Python's event loop, so calls that run at once
    /// overlap.
    /// </summary>
    private sealed class Host(JsonArray answers) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            var port = new Port(trial);
            int calls = 0;
            Task launched = Task.CompletedTask;

            async Task<string> Answer(CancellationToken _)
            {
                await Task.Yield();
                await launched;
                return "ok";
            }

            async Task<Receipt<bool>> Commit(CancellationToken _)
            {
                await Task.Yield();
                await launched;
                return new Receipt<bool>(true, true);
            }

            Func<CancellationToken, Task> Tool(JsonArray steps) => async _ =>
            {
                foreach (var step in steps)
                {
                    string kind = step![0]!.GetValue<string>();
                    if (kind == "sleep")
                    {
                        await trial.Clock.SleepAsync(step[1]!.GetValue<int>());
                        continue;
                    }
                    string operation = step[1]!.GetValue<string>();
                    Interlocked.Increment(ref calls);
                    try
                    {
                        if (kind == "call") await trial.CallAsync(operation, Answer);
                        else await trial.WriteAsync(operation, Commit);
                    }
                    catch (InjectedFault) { }
                }
            };

            async Task RunAnswer(JsonObject spec)
            {
                Task Member(JsonNode? call) => port.MemberAsync(spec["turn"]!.GetValue<int>(),
                    call!["index"]!.GetValue<int>(), (call["count"] ?? spec["count"])!.GetValue<int>(),
                    Tool(call["steps"]!.AsArray()));

                if (spec["serial"]?.GetValue<bool>() == true)
                {
                    foreach (var call in spec["calls"]!.AsArray()) await Member(call);
                    return;
                }
                var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
                launched = started.Task;
                var tasks = spec["calls"]!.AsArray().Select(Member).ToArray();
                started.SetResult();
                try { await Task.WhenAll(tasks); }
                catch (Exception) { }
                foreach (var task in tasks) await task;
            }

            foreach (var spec in answers)
            {
                if (spec!["gather"]?.GetValue<bool>() == true) await trial.GatherAsync(_ => RunAnswer(spec.AsObject()));
                else await RunAnswer(spec.AsObject());
            }
            return new Dictionary<string, int> { ["calls"] = calls };
        }
    }

    private sealed class Body(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial);
    }

    public static TheoryData<string> RunCases() =>
        [.. Vectors["runs"]!.AsArray().Select(c => c!["name"]!.GetValue<string>())];

    private static JsonObject Case(string name) =>
        Vectors["runs"]!.AsArray().Single(c => c!["name"]!.GetValue<string>() == name)!.AsObject();

    // The definition with the changes applied; a null value removes the field.
    private static string Definition(JsonNode? changes)
    {
        var definition = Vectors["definition"]!.DeepClone().AsObject();
        foreach (var (key, value) in changes?.AsObject() ?? [])
        {
            if (value is null) definition.Remove(key);
            else definition[key] = value.DeepClone();
        }
        return definition.ToJsonString();
    }

    // A gather whose member never finishes hangs its run, and every later test of this class behind it. A run gets 30 s;
    // once one has not finished in time the gather is broken, and the others get half a second, so the class fails in
    // seconds instead of hanging the suite past the mutation runner's limit.
    private static int expired;

    private static async Task<T> Bounded<T>(Task<T> work)
    {
        try
        {
            return await work.WaitAsync(Volatile.Read(ref expired) == 0
                ? TimeSpan.FromSeconds(30)
                : TimeSpan.FromMilliseconds(500));
        }
        catch (TimeoutException)
        {
            Interlocked.Exchange(ref expired, 1);
            throw;
        }
    }

    private static Runner Registered(string target, IScenario scenario, IReadOnlyDictionary<string, OperationKind> operations)
    {
        var registry = new ScenarioRegistry();
        registry.Register(target, operations, _ => scenario);
        return new Runner(registry);
    }

    private static Task<Run> Recorded(string name) => Runs.GetOrAdd(name, _ => new(() =>
    {
        var c = Case(name);
        var answers = c["answers"] is JsonArray list ? list : new JsonArray(c["answers"]!.DeepClone());
        var operations = Vectors["operations"]!.AsObject().ToDictionary(p => p.Key, p => p.Value!.GetValue<string>() switch
        {
            "write" => OperationKind.Write,
            "read" => OperationKind.Read,
            _ => OperationKind.Call,
        });
        var plan = Experiment.Parse(Definition(c["changes"]));
        return Bounded(Registered(plan.Target, new Host(answers), operations).RunAsync(plan, "any"));
    })).Value;

    [Theory]
    [MemberData(nameof(RunCases))]
    public async Task TheCallsOfOneAnswerRunAsAGather(string name)
    {
        var c = Case(name);
        var run = await Recorded(name);
        var document = JsonNode.Parse(run.ToJson())!;
        Assert.True(JsonNode.DeepEquals(c["results"], document["results"]), document["results"]!.ToJsonString());
        Assert.Equal(c["verdict"]!.GetValue<string>(), run.Verdict);
        Assert.Equal(c["verdict"]!.GetValue<string>(), Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())).Verdict);
    }

    private static JsonNode Hold() =>
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(Root, "experiments", "parallel", "hold.json")))!;

    [Fact]
    public async Task ADeferredHoldOversellsThroughTheBrokenLedger()
    {
        foreach (var (variant, outcome, held, @short) in new[] { ("broken", "Failed", 2, 1), ("fixed", "Passed", 1, 0) })
        {
            var run = await Bounded(new Runner(ScenarioRegistry.BuiltIns()).RunAsync(Experiment.Parse(Hold().ToJsonString()), variant));
            var (control, treatment) = (run.Results[0], run.Results[1]);
            Assert.Equal("Passed", control.Outcome);
            Assert.All(control.Events.Where(e => e.Kind == "call"), e => Assert.True(e.Gather));
            Assert.Equal((outcome, held, @short), (treatment.Outcome, treatment.Metrics["held"], treatment.Metrics["short"]));
            Assert.Equal(["call", "call", "inject"], treatment.Events.Where(e => e.Kind != "mark").Take(3).Select(e => e.Kind));
        }
    }

    private static (string, string, int?)[][] Violations(Exploration found) =>
        [.. found.Candidates.Where(c => c.Verdict == "violation")
            .Select(c => c.Faults.Select(f => (f.Kind, f.Operation, f.Invocation)).ToArray())];

    [Fact]
    public async Task ASearchFindsTheDeferredHoldOnlyInTheBrokenLedger()
    {
        var runner = new Runner(ScenarioRegistry.BuiltIns());
        var broken = await Bounded(runner.ExploreAsync(runner.Parse(Hold().ToJsonString()), "broken", 1));
        var found = Assert.Single(Violations(broken));
        Assert.Equal([("defer", "hold", (int?)1)], found);
        var fixedSearch = await Bounded(runner.ExploreAsync(runner.Parse(Hold().ToJsonString()), "fixed", 1));
        Assert.Equal("passed", fixedSearch.Verdict);
    }

    /// <summary>
    /// The parallel target with the framework's way to run an answer as a parameter: the built-in target runs the calls
    /// of its answer at once, each through <see cref="Port.MemberAsync(int, int, int, Func{CancellationToken, Task},
    /// CancellationToken)"/> with the answer's count.
    /// </summary>
    private static IScenario Ledger(Func<Port, Func<CancellationToken, Task>[], Task> answer) => new Body(async trial =>
    {
        var port = new Port(trial);
        int stock = 1;
        List<int> holds = [];
        trial.Observe(new Fact("unit", Subject: 1));

        Func<CancellationToken, Task> Call(int actor) => async _ =>
        {
            try
            {
                int? available = await trial.ReadAsync<int?>("stock", _ => Task.FromResult<int?>(stock), _ => null);
                if (available is > 0 && await trial.WriteAsync("hold", _ =>
                    {
                        stock--;
                        holds.Add(actor);
                        trial.Observe(new Fact("hold", Subject: 1, Actor: actor));
                        return Task.FromResult(new Receipt<bool>(true, true));
                    }))
                {
                    trial.Mark("held");
                    return;
                }
            }
            catch (InjectedFault) { }
            trial.Mark("backorder");
        };

        await answer(port, [Call(1), Call(2)]);
        trial.Observe(new Fact("ledger"));
        return new Dictionary<string, int> { ["held"] = holds.Count, ["short"] = Math.Max(0, -stock) };
    });

    [Fact]
    public async Task WithoutTheAnswerASearchOffersNoDeferAndPassesTheBrokenLedger()
    {
        // The negative control: a framework that runs the calls of an answer one after another gives each a count of
        // 1; the calls are no gather, so nothing reorders them and the broken ledger never oversells.
        var operations = new Dictionary<string, OperationKind> { ["stock"] = OperationKind.Read, ["hold"] = OperationKind.Write };

        Task<Exploration> Explore(Func<Port, Func<CancellationToken, Task>[], Task> answer)
        {
            var runner = Registered("parallel", Ledger(answer), operations);
            return Bounded(runner.ExploreAsync(runner.Parse(Hold().ToJsonString()), "broken", 1));
        }

        var serial = await Explore(async (port, calls) =>
        {
            foreach (var call in calls) await port.MemberAsync(0, 0, 1, call);
        });
        Assert.Equal("passed", serial.Verdict);
        Assert.DoesNotContain(serial.Candidates, c => c.Faults.Any(f => f.Kind == "defer"));
        // The same ledger with the calls of the answer at once oversells under the deferred hold.
        var gathered = await Explore(async (port, calls) =>
        {
            var tasks = calls.Select((call, index) => port.MemberAsync(0, index, calls.Length, call)).ToArray();
            await Task.WhenAll(tasks);
        });
        Assert.Equal([[("defer", "hold", (int?)1)]], Violations(gathered));
    }

    private static Task<Run> Go(Func<Trial, Task<IReadOnlyDictionary<string, int>>> body)
    {
        var plan = Experiment.Parse("""
            {"apiVersion": "perturb.dev/v3", "sampling": "scripted", "name": "member", "target": "member", "hypothesis": "h",
             "trials": 1, "seed": 0, "faults": [{"operation": "never", "kind": "fail"}],
             "checks": [{"kind": "max", "metric": "calls", "limit": 64}]}
            """);
        var operations = new Dictionary<string, OperationKind> { ["a"] = OperationKind.Call, ["never"] = OperationKind.Call };
        return Bounded(Registered("member", new Body(body), operations).RunAsync(plan, "any"));
    }

    [Theory]
    [InlineData(0, 0, 0, "A tool call's count is 1 to 256, not 0")]
    [InlineData(0, 0, 257, "A tool call's count is 1 to 256, not 257")]
    [InlineData(-1, 0, 2, "A tool call's turn is 0 to 2147483647, not -1")]
    [InlineData(0, -1, 2, "A tool call's index is 0 to 1, not -1")]
    [InlineData(0, 2, 2, "A tool call's index is 0 to 1, not 2")]
    public async Task ATurnIndexOrCountOutOfRangeIsAnAdapterDefect(int turn, int index, int count, string message)
    {
        List<string> seen = [];
        var run = await Go(async trial =>
        {
            try { await new Port(trial).MemberAsync(turn, index, count, _ => Task.CompletedTask); }
            catch (ArgumentException error) { seen.Add(error.Message); }
            return new Dictionary<string, int> { ["calls"] = 0 };
        });
        Assert.Equal([message], seen);
        Assert.Equal("Infrastructure Error", run.Results[0].Outcome);
    }

    private static Task<string> Ok(CancellationToken _) => Task.FromResult("ok");

    [Fact]
    public async Task ACallCancelledWhileItsAnswerWaitsLeavesTheAnswer()
    {
        int calls = 0;
        var run = await Go(async trial =>
        {
            var port = new Port(trial);

            async Task Call(CancellationToken _)
            {
                calls++;
                await trial.CallAsync("a", Ok);
            }

            // Call 1 of 3 arrives and is cancelled while it waits for the others; call 0 arrives later, call 2 never:
            // call 0 then runs alone. MemberAsync returns once call 1 waits, so it is cancelled at once: a yield here
            // could let a loaded runner pass the 100 ms after which the answer starts without its other calls, and
            // call 1 would run instead of leaving.
            using var cancel = new CancellationTokenSource();
            var waiting = port.MemberAsync(0, 1, 3, Call, cancel.Token);
            await cancel.CancelAsync();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => waiting);
            // Bounded, so that a call left waiting for the cancelled one fails the test instead of hanging it.
            await port.MemberAsync(0, 0, 3, Call).WaitAsync(TimeSpan.FromSeconds(10));
            return new Dictionary<string, int> { ["calls"] = calls };
        });
        var control = run.Results[0];
        Assert.Equal("Passed", control.Outcome);
        Assert.Equal([("a", false)], control.Events.Select(e => (e.Name, e.Gather == true)));
    }

    [Fact]
    public async Task AMemberCancelledAfterItsAnswerStartedLetsTheOtherGo()
    {
        var run = await Go(async trial =>
        {
            var port = new Port(trial);
            var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            using var cancel = new CancellationTokenSource();

            async Task First(CancellationToken cancellationToken)
            {
                started.SetResult();
                await Task.Delay(Timeout.Infinite, cancellationToken);
            }

            Task[] tasks =
            [
                port.MemberAsync(0, 0, 2, First, cancel.Token),
                port.MemberAsync(0, 1, 2, ct => trial.CallAsync("a", Ok)),
            ];
            await started.Task.WaitAsync(TimeSpan.FromSeconds(10));
            await cancel.CancelAsync();
            try { await Task.WhenAll(tasks); }
            catch (OperationCanceledException) { }
            Assert.True(tasks[0].IsCanceled);
            Assert.True(tasks[1].IsCompletedSuccessfully);
            return new Dictionary<string, int> { ["calls"] = 1 };
        });
        var control = run.Results[0];
        Assert.Equal("Passed", control.Outcome);
        Assert.Equal([("a", true)], control.Events.Select(e => (e.Name, e.Gather == true)));
    }

    [Fact]
    public async Task ACallCancelledOnceItsAnswerStartedLetsTheOtherGo()
    {
        var run = await Go(async trial =>
        {
            var port = new Port(trial);
            using var cancel = new CancellationTokenSource();

            async Task First(CancellationToken cancellationToken)
            {
                await cancel.CancelAsync();
                cancellationToken.ThrowIfCancellationRequested();
                await trial.CallAsync("never", Ok);
            }

            // Call 1 arrives last and starts the answer, whose turn goes to call 0 first. Call 0 is cancelled once it
            // runs, before its first operation, so call 1 goes on, still as a member of the gather.
            var first = port.MemberAsync(0, 0, 2, First, cancel.Token);
            var second = port.MemberAsync(0, 1, 2, _ => trial.CallAsync("a", Ok));
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => first);
            await second.WaitAsync(TimeSpan.FromSeconds(10));
            return new Dictionary<string, int> { ["calls"] = 1 };
        });
        var control = run.Results[0];
        Assert.True(control.Outcome == "Passed", control.Error?.ToString());
        Assert.Equal([("a", true)], control.Events.Select(e => (e.Name, e.Gather == true)));
    }

    [Fact]
    public async Task ACallCancelledAsItsAnswerStartsLetsTheOtherGo()
    {
        var run = await Go(async trial =>
        {
            var port = new Port(trial);
            using var cancel = new CancellationTokenSource();
            var cancelled = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);

            async Task First(CancellationToken cancellationToken)
            {
                await cancelled.Task;
                cancellationToken.ThrowIfCancellationRequested();
                await trial.CallAsync("never", Ok);
            }

            // Call 1 arrives last and starts the answer, and call 0 is cancelled before it wakes to run, so it leaves
            // its place in the gather and call 1 goes on.
            var first = port.MemberAsync(0, 0, 2, First, cancel.Token);
            var second = port.MemberAsync(0, 1, 2, _ => trial.CallAsync("a", Ok));
            cancel.Cancel();
            cancelled.SetResult();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => first);
            await second.WaitAsync(TimeSpan.FromSeconds(10));
            return new Dictionary<string, int> { ["calls"] = 1 };
        });
        var control = run.Results[0];
        Assert.True(control.Outcome == "Passed", control.Error?.ToString());
        Assert.Equal([("a", true)], control.Events.Select(e => (e.Name, e.Gather == true)));
    }

    [Fact]
    public async Task ACallThatArrivesAfterItsAnswerStartedRunsAlone()
    {
        var run = await Go(async trial =>
        {
            var port = new Port(trial);
            var running = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);

            async Task First(CancellationToken _)
            {
                await trial.CallAsync("a", Ok);
                running.SetResult();
                await release.Task;
            }

            // Call 0 waits out the quiet period and runs alone; call 1 arrives while it runs.
            var first = port.MemberAsync(0, 0, 2, First);
            await running.Task.WaitAsync(TimeSpan.FromSeconds(10));
            await port.MemberAsync(0, 1, 2, _ => trial.CallAsync("never", Ok)).WaitAsync(TimeSpan.FromSeconds(10));
            release.SetResult();
            await first;
            return new Dictionary<string, int> { ["calls"] = 2 };
        });
        var control = run.Results[0];
        Assert.Equal("Passed", control.Outcome);
        Assert.Equal([("a", false), ("never", false)], control.Events.Select(e => (e.Name, e.Gather == true)));
    }

    private static async Task<JsonObject> Ask(Func<Perturb.Adapters.Turn, Perturb.Adapters.ScriptStep> script, string path, JsonObject body)
    {
        using var http = new HttpClient(new Perturb.Adapters.ScriptedModel(script));
        using var response = await http.PostAsync($"https://scripted.invalid/v1/{path}",
            new StringContent(body.ToJsonString()));
        Assert.True(response.IsSuccessStatusCode);
        return JsonNode.Parse(await response.Content.ReadAsStringAsync())!.AsObject();
    }

    [Fact]
    public async Task TheScriptedModelAnswersWithSeveralToolCallsAtOnce()
    {
        Perturb.Adapters.ScriptStep Both(Perturb.Adapters.Turn _) => new Perturb.Adapters.ToolCall[]
        {
            new("release", new() { ["order"] = 2 }),
            new("hold", new() { ["order"] = 1 }),
        };
        var user = new JsonObject { ["role"] = "user", ["content"] = "x" };
        var completion = await Ask(Both, "chat/completions", new() { ["messages"] = new JsonArray(user) });
        var calls = completion["choices"]![0]!["message"]!["tool_calls"]!.AsArray();
        Assert.Equal([("call_1", "release", "{\"order\":2}"), ("call_2", "hold", "{\"order\":1}")],
            calls.Select(c => ((string)c!["id"]!, (string)c["function"]!["name"]!,
                ((string)c["function"]!["arguments"]!).Replace(" ", "", StringComparison.Ordinal))));
        var response = await Ask(Both, "responses", new() { ["input"] = "x" });
        Assert.True((bool)response["parallel_tool_calls"]!);
        Assert.Equal([("fc_1", "call_1", "release"), ("fc_1_2", "call_2", "hold")],
            response["output"]!.AsArray().Select(o => ((string)o!["id"]!, (string)o["call_id"]!, (string)o["name"]!)));
        var one = await Ask(_ => new Perturb.Adapters.ToolCall("hold"), "responses", new() { ["input"] = "x" });
        Assert.False((bool)one["parallel_tool_calls"]!);
        var empty = await Assert.ThrowsAsync<InvalidOperationException>(() =>
            Ask(_ => Array.Empty<Perturb.Adapters.ToolCall>(), "chat/completions",
                new() { ["messages"] = new JsonArray(user.DeepClone()) }));
        Assert.Equal("A script returns a ToolCall, a non-empty list of ToolCalls or a string", empty.Message);
    }
}

using System.Text;
using System.Text.Json.Nodes;
using Perturb.Adapters;
using Perturb.Cli;
using Xunit;

namespace Perturb.Tests;

public sealed class DistillTests
{
    private static readonly JsonNode Vectors =
        JsonNode.Parse(File.ReadAllBytes(Path.Combine(FactsTests.Root.FullName, "conformance", "distill.json")))!;
    private static readonly string Record = Path.Combine(FactsTests.Root.FullName, (string)Vectors["record"]!);

    [Fact]
    public async Task TheCommandVerifiesAndDistillsTheArchivedFailureOnly()
    {
        string output = Path.Combine(AppContext.BaseDirectory, $"{Guid.NewGuid()}.json");
        try
        {
            foreach (int trial in Vectors["outOfRangeTrials"]!.AsArray().Select(n => (int)n!)
                .Append((int)Vectors["passingTrial"]!))
                Assert.Equal(2, await Commands.ExecuteAsync(["distill", Record, $"--trial={trial}", "--out", output]));
            Assert.Equal(2, await Commands.ExecuteAsync(["distill", Record, "--out", output]));
            Assert.Equal(2, await Commands.ExecuteAsync(["distill", Record, "--trial", "3"]));
            Assert.Equal(2, await Commands.ExecuteAsync(["distill", Record, "--trial", "3", "--model", "unknown",
                "--out", output]));
            Assert.False(File.Exists(output));
            Assert.Equal(0, await Commands.ExecuteAsync(["distill", Record, "--trial", Vectors["trial"]!.ToString(),
                "--out", output, "--model=model"]));
            string text = File.ReadAllText(output);
            Assert.StartsWith("{\n  \"apiVersion\": ", text);
            Assert.EndsWith("}\n", text);
            var definition = JsonNode.Parse(text)!;
            Assert.True(JsonNode.DeepEquals(Vectors["script"], definition["script"]));
            Assert.True(JsonNode.DeepEquals(Vectors["faults"], definition["faults"]));
            Assert.Equal(1, (int)definition["trials"]!);
            Assert.Equal(Experiment.V3, (string)definition["apiVersion"]!);
            Assert.Null(definition["manifest"]);
            Assert.Equal("redacted", (string)definition["hypothesis"]!);
            Assert.Equal(2, await Commands.ExecuteAsync(["distill", Record, "--trial", "3", "--out", output]));
            Assert.Equal(text, File.ReadAllText(output));
        }
        finally
        {
            File.Delete(output);
        }
    }

    private static JsonObject Definition(string? turns = null, string? control = null)
    {
        var result = JsonNode.Parse("""
            {"apiVersion":"perturb.dev/v3","sampling":"scripted","name":"offline","target":"agent","hypothesis":"PRIVATE_PROMPT",
             "trials":1,"seed":13,"faults":[{"kind":"delay","operation":"setup","ms":1}],
             "checks":[{"kind":"max","metric":"refunds","limit":1}]}
            """)!.AsObject();
        if (turns is not null)
            result["script"] = new JsonObject
            {
                ["operation"] = "model",
                ["control"] = JsonNode.Parse(control ?? turns),
                ["treatment"] = JsonNode.Parse(turns)
            };
        return result;
    }

    [Fact]
    public void TheSharedScriptsAndTheirLimitsAreStrict()
    {
        var definition = Definition();
        foreach (var item in Vectors["scripts"]!.AsArray())
        {
            definition["script"] = item!["value"]!.DeepClone();
            if ((bool)item["accepted"]!)
            {
                var parsed = Experiment.Parse(definition.ToJsonString());
                Assert.True(JsonNode.DeepEquals(item["value"], JsonNode.Parse(parsed.Definition().GetRawText())!["script"]));
            }
            else Assert.Throws<FormatException>(() => Experiment.Parse(definition.ToJsonString()));
        }
        foreach (string bad in new[] { "[{\"unordered\":[]}]", "[[null]]", """[{"error":"other"}]""",
            """[{"error":"provider","unordered":["a"]}]""", """[{"error":"provider","message":"PRIVATE"}]""",
            $"[{string.Join(',', Enumerable.Repeat("[\"a\"]", 257))}]",
            $"[[{string.Join(',', Enumerable.Repeat("\"a\"", 17))}]]" })
        {
            Assert.Throws<FormatException>(() => Experiment.Parse(Definition(bad, "[]").ToJsonString()));
            Assert.Throws<FormatException>(() => Experiment.Parse(Definition("[]", bad).ToJsonString()));
        }
        string v1 = Contracts.Under(Experiment.Version, Definition("[[]]").ToJsonString());
        Assert.Throws<FormatException>(() => Experiment.Parse(v1));
        var runner = Hosting(_ => Task.FromResult<int?>(0));
        foreach (string unknown in new[] { "model", "a" })
            Assert.Throws<FormatException>(() => runner.Parse(Definition("[[\"a\"]]").ToJsonString()
                .Replace($"\"{unknown}\"", "\"unknown\"")));
        Assert.Throws<FormatException>(() => runner.Parse(Definition("[[]]", """[["unknown"]]""").ToJsonString()));
        Assert.Throws<FormatException>(() => runner.Parse(Definition("""[["unknown"]]""", "[[]]").ToJsonString()));
    }

    [Fact]
    public void AProviderErrorAndIntermediateTextKeepTheirPositionsInTheOriginalTrial()
    {
        string path = Path.Combine(FactsTests.Root.FullName, (string)Vectors["providerErrorRecord"]!);
        var definition = JsonNode.Parse(Run.Distill(File.ReadAllBytes(path), (int)Vectors["providerErrorTrial"]!))!;
        Assert.True(JsonNode.DeepEquals(Vectors["providerErrorScript"], definition["script"]));
        Assert.True(JsonNode.DeepEquals(Vectors["providerErrorFaults"], definition["faults"]));
    }

    private sealed class Scenario(Func<Trial, Task<int?>> body) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await Call(trial, "setup");
            var metrics = new Dictionary<string, int>();
            if (await body(trial) is int refunds) metrics["refunds"] = refunds;
            return metrics;
        }
    }

    private static Task Call(Trial trial, string name, string agent = "agent") =>
        trial.CallAsync(name, _ => Task.FromResult(true), agent);

    private static Runner Hosting(Func<Trial, Task<int?>> body)
    {
        var registry = new ScenarioRegistry();
        registry.RegisterRecorded("agent", new Dictionary<string, OperationKind>
        {
            ["setup"] = OperationKind.Call,
            ["model"] = OperationKind.Call,
            ["a"] = OperationKind.Call,
            ["b"] = OperationKind.Call,
            ["refund"] = OperationKind.Write,
        }, (_, _) => new Scenario(body));
        return new Runner(registry);
    }

    private static byte[] Bytes(Run run) => Encoding.UTF8.GetBytes(run.ToJson());

    [Fact]
    public async Task AnOrdinaryRegistrationCannotIgnoreEvenAnUnconsumedScript()
    {
        var registry = new ScenarioRegistry();
        bool started = false;
        registry.Register("agent", new Dictionary<string, OperationKind>
        {
            ["setup"] = OperationKind.Call,
            ["model"] = OperationKind.Call
        }, _ =>
        {
            started = true;
            return new Scenario(_ => Task.FromResult<int?>(1));
        });
        var runner = new Runner(registry);
        var plan = Experiment.Parse(Definition("[[]]").ToJsonString());
        runner.Validate(plan);
        await Assert.ThrowsAsync<FormatException>(() => runner.RunAsync(plan));
        await Assert.ThrowsAsync<FormatException>(() => runner.ExploreAsync(plan));
        Assert.False(started);
    }

    [Fact]
    public async Task BuiltInsAndHarnessRefuseScriptsBeforeCreatingClients()
    {
        var registered = Definition("[[]]");
        registered["target"] = "refund";
        registered["script"]!["operation"] = "lookup";
        registered["faults"]![0]!["operation"] = "lookup";
        var plan = Experiment.Parse(registered.ToJsonString());
        string path = Path.Combine(AppContext.BaseDirectory, $"{Guid.NewGuid()}.json");
        bool started = false;
        var harness = Harness.Attach<object, object>((_, _) =>
        {
            started = true;
            return new object();
        }, () => new object(), (_, _, _) => Task.CompletedTask, new HarnessOptions<object> { Name = "refund" });
        try
        {
            File.WriteAllText(path, registered.ToJsonString());
            Assert.Equal(0, await Commands.ExecuteAsync(["validate", path]));
            Assert.Equal(2, await Commands.ExecuteAsync(["run", path, "--dry-run"]));
            Assert.Equal(2, await Commands.ExecuteAsync(["run", path, "--out", path + ".out"]));
            Assert.False(File.Exists(Path.Combine(path + ".out", "run.json")));
            await Assert.ThrowsAsync<FormatException>(() => harness.ReproduceAsync(plan, "request", historical: true));
            await Assert.ThrowsAsync<FormatException>(() => harness.ReproduceAsync(path, "request", historical: true));
            Assert.False(started);
        }
        finally
        {
            File.Delete(path);
            if (Directory.Exists(path + ".out")) Directory.Delete(path + ".out", recursive: true);
        }
    }

    [Fact]
    public async Task ExactSitesCountTheSameOperationAndAgentBeforeTheMark()
    {
        var definition = Definition();
        definition["sampling"] = "independent";
        definition["tolerance"] = 100;
        definition["faults"] = JsonNode.Parse("""
            [{"operation":"a","kind":"fail","agent":"alice","after":"ready","invocation":1},
             {"operation":"a","kind":"delay","agent":"bob","ms":1}]
            """);
        var runner = Hosting(async trial =>
        {
            await Call(trial, "a", "alice");
            await Call(trial, "a", "bob");
            trial.Mark("ready");
            try { await Call(trial, "a", "alice"); }
            catch (InjectedFault) { }
            await Call(trial, "a", "alice");
            await Call(trial, "b");
            return trial.Arm == "control" ? 1 : 2;
        });
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()));
        var plan = runner.Parse(Run.Distill(Bytes(run), 1, "a"));
        Assert.Equal("scripted", plan.Sampling);
        Assert.Null(plan.Tolerance);
        Assert.Null(plan.Confidence);
        Assert.Equal([new Fault("a", "delay", "bob", Invocation: 1, Ms: 1),
            new Fault("a", "fail", "alice", Invocation: 2)], plan.Faults);
        Assert.Equal(["", "", "", "b"], plan.Script!.Control.Select(t => string.Join(',', t.Tools)));
        Assert.Equal(["", "", "b"], plan.Script.Treatment.Select(t => string.Join(',', t.Tools)));
        var forged = JsonNode.Parse(run.ToJson())!;
        forged["results"]![1]!["metrics"]!["refunds"] = 0;
        Assert.Throws<FormatException>(() => Run.Distill(Encoding.UTF8.GetBytes(forged.ToJsonString()), 1, "a"));
    }

    [Fact]
    public async Task AProviderErrorAloneDoesNotSupplyADecision()
    {
        var runner = Hosting(async trial =>
        {
            await Call(trial, "model");
            if (trial.Arm == "control") return 1;
            trial.Note("provider_error");
            return 2;
        });
        var run = await runner.RunAsync(runner.Parse(Definition().ToJsonString()));
        Assert.Equal(["check-1"], run.Results[1].Issues);
        Assert.Throws<FormatException>(() => Run.Distill(Bytes(run), 1));
    }

    [Theory]
    [InlineData("miss-1", "fail", "a")]
    [InlineData("unexposed-1", "defer", "setup")]
    [InlineData("unhandled", "fail", "a")]
    [InlineData("check-1", "delay", "a")]
    public async Task AnIncompleteOrOversizedFaultHistoryIsNotDistilled(string issue, string kind, string operation)
    {
        var definition = Definition();
        var fault = definition["faults"]![0]!.AsObject();
        fault["operation"] = operation;
        fault["kind"] = kind;
        if (kind != "delay") fault.Remove("ms");
        else fault["limit"] = 17;
        if (issue is "miss-1" or "unexposed-1")
            definition["faults"]!.AsArray().Add(JsonNode.Parse("""{"operation":"model","kind":"delay","ms":1}"""));
        var runner = Hosting(async trial =>
        {
            await Call(trial, "model");
            if (issue == "unhandled") await Call(trial, "a");
            if (kind == "delay")
                for (int n = 0; n < 17; n++)
                {
                    await Call(trial, "a");
                    await Call(trial, "model");
                }
            return trial.Arm == "control" ? 1 : 2;
        });
        var run = await runner.RunAsync(runner.Parse(definition.ToJsonString()));
        Assert.Contains(issue, run.Results[1].Issues);
        Assert.Equal(run, Run.Parse(Bytes(run)));
        Assert.Throws<FormatException>(() => Run.Distill(Bytes(run), 1));
    }

    [Theory]
    [InlineData("""[["a","b"],[]]""", "b,a", true)]
    [InlineData("""[["a","b"],[]]""", "a,a,b", false)]
    [InlineData("""[{"unordered":["a","a","b"]},[]]""", "b,a,a", false)]
    [InlineData("""[{"unordered":["a","a","b"]},[]]""", "b,a", true)]
    [InlineData("""[["a"]]""", "a", true)]
    public async Task DivergenceIsJudgedOnlyOnTheNextRequestAndRecomputed(string turns, string tools, bool diverged)
    {
        var runner = Hosting(async trial =>
        {
            await Call(trial, "model");
            if (trial.Arm == "control") return 1; // No second request: the pending turn is not a failure.
            foreach (string name in tools.Split(',')) await Call(trial, name);
            await Call(trial, "model");
            return 1;
        });
        var run = await runner.RunAsync(runner.Parse(Definition(turns).ToJsonString()));
        Assert.Equal(diverged ? 3 : 0, run.ExitCode);
        Assert.Equal(diverged ? "Inconclusive" : "Passed", run.Results[1].Outcome);
        Assert.Equal(diverged ? ["diverged"] : Array.Empty<string>(), run.Results[1].Issues);
        Assert.Equal(run, Run.Parse(Bytes(run)));
        var forged = JsonNode.Parse(run.ToJson())!;
        forged["results"]![1]!["issues"] = diverged ? new JsonArray() : new JsonArray("diverged");
        forged["results"]![1]!["outcome"] = diverged ? "Passed" : "Inconclusive";
        forged["verdict"] = diverged ? "passed" : "incomplete";
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(forged.ToJsonString())));
        var unknown = JsonNode.Parse(run.ToJson())!;
        unknown["design"]!["script"]!["control"]!.AsArray().Add(new JsonArray("not_registered"));
        Assert.Throws<FormatException>(() => Run.Parse(Encoding.UTF8.GetBytes(unknown.ToJsonString())));
    }

    [Fact]
    public async Task AFailedCheckWinsAndAProviderErrorConsumesATurn()
    {
        var runner = Hosting(async trial =>
        {
            await Call(trial, "model");
            trial.Note("provider_error");
            await Call(trial, "model");
            if (trial.Arm == "control") return 0;
            await Call(trial, "b");
            await Call(trial, "model");
            return 2;
        });
        var run = await runner.RunAsync(runner.Parse(Definition("""[{"error":"provider"},["a"],[]]""").ToJsonString()));
        Assert.Equal(1, run.ExitCode);
        Assert.Equal(["check-1", "diverged"], run.Results[1].Issues);
        Assert.Equal(run, Run.Parse(Bytes(run)));
    }

    [Theory]
    [InlineData("""[{"error":"provider"}]""", false)]
    [InlineData("[[]]", true)]
    public async Task AProviderErrorMismatchDivergesEvenOnTheLastRequest(string treatment, bool error)
    {
        var runner = Hosting(async trial =>
        {
            await Call(trial, "model");
            if (error && trial.Arm == "treatment") trial.Note("provider_error");
            return 1;
        });
        var run = await runner.RunAsync(runner.Parse(Definition(treatment, "[[]]").ToJsonString()));
        Assert.Equal(3, run.ExitCode);
        Assert.Equal(["diverged"], run.Results[1].Issues);
        Assert.Equal(run, Run.Parse(Bytes(run)));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task GatheredCallsAreUnorderedEvenForASingleRecordedTool(bool both)
    {
        var runner = Hosting(async trial =>
        {
            await Call(trial, "model");
            await trial.GatherAsync(_ => Call(trial, "b"), _ => both ? Call(trial, "a") : Task.CompletedTask);
            await Call(trial, "model");
            return trial.Arm == "control" ? 1 : both ? 2 : null;
        });
        var run = await runner.RunAsync(runner.Parse(Definition().ToJsonString()));
        Assert.Equal(both ? "Failed" : "Inconclusive", run.Results[1].Outcome);
        var script = runner.Parse(Run.Distill(Bytes(run), 1)).Script!;
        Assert.True(script.Treatment[0].Unordered);
        Assert.Equal(both ? ["a", "b"] : new[] { "b" }, script.Treatment[0].Tools);
    }

    [Fact]
    public async Task RecordedResponsesNeedNoConversationAndUseDistinctCallIds()
    {
        var plan = Experiment.Parse(Definition("""[["a","b"],[],["a"],[]]""").ToJsonString());
        Assert.Throws<ArgumentOutOfRangeException>(() => ScriptedModel.Recorded(plan.Script!, _ => null, "unknown"));
        using var http = new HttpClient(ScriptedModel.Recorded(plan.Script!, name => new() { ["synthetic"] = name }, "control"));
        async Task<JsonArray> Ask()
        {
            // A normal conversation model would have to read the body. A recorded one never needs it.
            using var answer = await http.PostAsync("https://scripted.invalid/v1/responses", new StringContent("PRIVATE_BODY"));
            var text = await answer.Content.ReadAsStringAsync();
            Assert.DoesNotContain("PRIVATE_BODY", text);
            return JsonNode.Parse(text)!["output"]!.AsArray();
        }
        var first = await Ask();
        Assert.Equal(["call_1", "call_2"], first.Select(item => (string)item!["call_id"]!));
        Assert.Equal("""{"synthetic":"b"}""", (string)first[1]!["arguments"]!);
        var intermediate = (await Ask())[0]!;
        Assert.Equal("message", (string)intermediate["type"]!);
        Assert.Equal("", (string)intermediate["content"]![0]!["text"]!);
        Assert.Equal("call_3", (string)(await Ask())[0]!["call_id"]!);
        var final = (await Ask())[0]!;
        Assert.Equal("message", (string)final["type"]!);
        Assert.False(string.IsNullOrWhiteSpace((string)final["content"]![0]!["text"]!));
        Assert.Equal("message", (string)(await Ask())[0]!["type"]!);
    }

    [Theory]
    [InlineData("chat/completions")]
    [InlineData("responses")]
    public async Task RecordedProviderErrorsReachTheTransportAndOnlyConsumeTheirOwnArm(string route)
    {
        var definition = Definition("""[{"error":"provider"},[]]""", "[[]]");
        var plan = Experiment.Parse(definition.ToJsonString());
        var runner = Hosting(async trial =>
        {
            var model = ScriptedModel.Recorded(plan.Script!, _ => throw new InvalidOperationException(), trial.Arm);
            using var http = new HttpClient(new FaultHttpHandler(trial, model, errorNote: "provider_error"));
            Task<HttpResponseMessage> Ask() =>
                http.PostAsync($"https://scripted.invalid/v1/{route}", new StringContent("PRIVATE_REQUEST"));
            using var first = await Ask();
            if (first.IsSuccessStatusCode) return 1;
            Assert.Equal(System.Net.HttpStatusCode.ServiceUnavailable, first.StatusCode);
            Assert.Equal(TimeSpan.Zero, first.Headers.RetryAfter!.Delta);
            Assert.Equal("1", Assert.Single(first.Headers.GetValues("retry-after-ms")));
            var text = await first.Content.ReadAsStringAsync();
            Assert.DoesNotContain("PRIVATE_REQUEST", text);
            Assert.NotNull(JsonNode.Parse(text)!["error"]!["message"]);
            using var retry = await Ask();
            Assert.True(retry.IsSuccessStatusCode);
            return 1;
        });
        var run = await runner.RunAsync(plan);
        Assert.Equal(0, run.ExitCode);
        Assert.DoesNotContain(run.Results[0].Events, e => e.Kind == "note");
        Assert.Single(run.Results[1].Events, e => e.Kind == "note" && e.Name == "provider_error");
        Assert.Equal(2, run.Results[1].Events.Count(e => e is { Kind: "call", Name: "model" }));
        Assert.Equal(run, Run.Parse(Bytes(run)));
    }

    [Fact]
    public async Task TheRecordedModelReproducesTheDuplicateButNotAnIdempotentRetry()
    {
        var definition = Definition("""[["refund"],["refund"],[]]""", """[["refund"],[]]""");
        definition["faults"] = JsonNode.Parse("""[{"operation":"refund","kind":"response_loss"}]""");
        var plan = Experiment.Parse(definition.ToJsonString());
        foreach (bool fixedLedger in new[] { false, true })
        {
            var runner = Hosting(async trial =>
            {
                using var http = new HttpClient(ScriptedModel.Recorded(plan.Script!,
                    _ => new() { ["id"] = "PRIVATE_ARGUMENT" }, trial.Arm));
                int refunds = 0;
                for (int i = 0; i < 3; i++)
                {
                    using var answer = await trial.CallAsync("model", ct => http.PostAsync("https://scripted.invalid/v1/chat/completions",
                        new StringContent("""{"messages":[{"role":"user","content":"PRIVATE_PROMPT"}]}"""), ct));
                    var message = JsonNode.Parse(await answer.Content.ReadAsStringAsync())!["choices"]![0]!["message"]!;
                    if (message["tool_calls"] is null) break;
                    var call = message["tool_calls"]![0]!["function"]!;
                    Assert.Contains("PRIVATE_ARGUMENT", (string)call["arguments"]!);
                    try
                    {
                        await trial.WriteAsync((string)call["name"]!, _ =>
                        {
                            bool commit = refunds == 0 || !fixedLedger;
                            if (commit) refunds++;
                            return Task.FromResult(new Receipt<string>("PRIVATE_REPLY", commit));
                        });
                    }
                    catch (InjectedFault) { }
                }
                return refunds;
            });
            var run = await runner.RunAsync(plan, manifest: new Dictionary<string, string> { ["model"] = "PRIVATE_MODEL" });
            Assert.Equal(fixedLedger ? 0 : 1, run.ExitCode);
            Assert.Single(run.Results[0].Events, e => e.Kind == "commit");
            Assert.Equal(fixedLedger ? 1 : 2, run.Results[1].Events.Count(e => e.Kind == "commit"));
            Assert.Single(run.Results[1].Events, e => e.Kind == "inject" && e.Exposure == "applied");
            if (!fixedLedger)
            {
                string distilled = Run.Distill(Bytes(run), 1);
                Assert.DoesNotContain("PRIVATE_", distilled);
                Assert.True(JsonNode.DeepEquals(definition["script"], JsonNode.Parse(distilled)!["script"]));
            }
        }
    }
}

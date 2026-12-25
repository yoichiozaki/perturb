using System.ClientModel;
using System.ClientModel.Primitives;
using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using System.Text.Json.Serialization.Metadata;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Chat;
using Perturb.Adapters;
using Xunit;

namespace Perturb.Extensions.AI.Tests;

[JsonSerializable(typeof(Dictionary<string, string>))]
internal sealed partial class TestJson : JsonSerializerContext;

/// <summary>Offline adapter tests through the real OpenAI .NET SDK and Microsoft Agent Framework.</summary>
public sealed class AdapterTests
{
    private delegate Task<IReadOnlyDictionary<string, int>> Body(Trial trial, CancellationToken cancellationToken);

    private sealed class Lambda(Body body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);

        public ValueTask DisposeAsync() => default;
    }

    private static Experiment Plan(params Fault[] faults) => Experiment.Create("adapters", "adapters",
        "Adapters surface faults natively.", faults.Length > 0 ? faults : [new Fault("model", "rate_limit", Limit: 3)],
        [new Check("min", "done", 1)], customFaults: FaultHttpHandler.Faults.Keys.ToHashSet());

    private static Task<Run> Execute(Experiment plan, Dictionary<string, OperationKind> operations, Body body)
    {
        var registry = new ScenarioRegistry();
        registry.Register("adapters", operations, _ => new Lambda(body));
        return new Runner(registry, FaultHttpHandler.Faults).RunAsync(plan);
    }

    private sealed class Scripted(Func<JsonNode, JsonObject> reply) : HttpMessageHandler
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            var body = JsonNode.Parse(await request.Content!.ReadAsStringAsync(cancellationToken))!;
            var message = reply(body);
            var completion = new JsonObject
            {
                ["id"] = "c",
                ["object"] = "chat.completion",
                ["created"] = 0,
                ["model"] = "m",
                ["choices"] = new JsonArray(new JsonObject
                {
                    ["index"] = 0,
                    ["finish_reason"] = message.ContainsKey("tool_calls") ? "tool_calls" : "stop",
                    ["message"] = message,
                }),
            };
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(completion.ToJsonString(), Encoding.UTF8, "application/json"),
            };
        }
    }

    private static JsonObject Text(JsonNode _) => new() { ["role"] = "assistant", ["content"] = "ok" };

    private static ChatClient Sdk(Trial trial, HttpMessageHandler handler) => new("m",
        new ApiKeyCredential("offline"), new OpenAIClientOptions
        {
            Endpoint = new Uri("https://offline.invalid/v1/"),
            Transport = new HttpClientPipelineTransport(new HttpClient(new FaultHttpHandler(trial, handler))),
        });

    [Theory]
    [InlineData("rate_limit", 4, 429)]
    [InlineData("overloaded", 4, 503)]
    [InlineData("timeout", 4, -1)]
    [InlineData("rate_limit", 1, 0)]
    [InlineData("cut", 4, -2)]
    [InlineData("cut", 1, 0)]
    public async Task TransportFaultsDriveNativeSdkErrorsAndRetries(string kind, int limit, int status)
    {
        Exception? seen = null;
        var run = await Execute(Plan(new Fault("model", kind, Limit: limit)),
            new() { ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                try { await Sdk(trial, new Scripted(Text)).CompleteChatAsync([new UserChatMessage("x")], cancellationToken: ct); }
                catch (Exception e) when (e is ClientResultException or AggregateException) { seen = e; }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        var treated = run.Results[1];
        Assert.Equal(limit, treated.Events.Count(e => e.Kind == "inject"));
        // The SDK's default policy retries three times: four attempts, each one invocation.
        Assert.Equal(status == 0 ? limit + 1 : 4, treated.Events.Count(e => e.Kind == "call"));
        switch (status)
        {
            case 0: Assert.Null(seen); break;
            case -1:
                // System.ClientModel retries timeouts too and reports every attempt.
                Assert.All(Assert.IsType<AggregateException>(seen).InnerExceptions,
                    e => Assert.IsType<TaskCanceledException>(e));
                break;
            case -2:
                // A cut body fails the SDK's read of a whole response: a lost connection, retried like one.
                Assert.All(Assert.IsType<AggregateException>(seen).InnerExceptions,
                    e => Assert.IsType<HttpIOException>(e));
                break;
            default: Assert.Equal(status, Assert.IsType<ClientResultException>(seen).Status); break;
        }
    }

    private sealed class Streamed : HttpMessageHandler
    {
        public static readonly string[] Words = ["one ", "two ", "three ", "four"];

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            var events = Words.Select(word => new JsonObject
            {
                ["id"] = "c",
                ["object"] = "chat.completion.chunk",
                ["created"] = 0,
                ["model"] = "m",
                ["choices"] = new JsonArray(new JsonObject
                {
                    ["index"] = 0,
                    ["delta"] = new JsonObject { ["content"] = word },
                    ["finish_reason"] = null,
                }),
            });
            var body = string.Concat(events.Select(e => $"data: {e.ToJsonString()}\n\n")) + "data: [DONE]\n\n";
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(body, Encoding.UTF8, "text/event-stream"),
            });
        }
    }

    [Fact]
    public async Task ACutStreamYieldsItsFirstChunksThenTheTransportError()
    {
        var received = new Dictionary<string, List<string>>();
        var errors = new Dictionary<string, Type>();
        var run = await Execute(Plan(new Fault("model", "cut")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                var arm = trial.Arm;
                var words = received[arm] = [];
                try
                {
                    await foreach (var update in Sdk(trial, new Streamed())
                        .CompleteChatStreamingAsync([new UserChatMessage("x")], cancellationToken: ct))
                        words.AddRange(update.ContentUpdate.Select(part => part.Text));
                }
                catch (Exception e) { errors[arm] = e.GetType(); }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal(Streamed.Words, received["control"]);
        // The cut arrives mid-stream, after the SDK returned the stream, so nothing retries it: the agent has the
        // first words and then the transport's own error.
        var partial = received["treatment"];
        Assert.InRange(partial.Count, 1, 3);
        Assert.Equal(Streamed.Words.Take(partial.Count), partial);
        Assert.Equal(new Dictionary<string, Type> { ["treatment"] = typeof(HttpIOException) }, errors);
        Assert.Equal([("call", "model"), ("inject", "cut")], run.Results[1].Events.Select(e => (e.Kind, e.Name)));
        Assert.All(run.Results, result => Assert.Equal("Passed", result.Outcome));
    }

    // An agent that streams its answer. On an error the broken one answers with the words it has; the fixed one asks
    // again, up to three times.
    private static Body Answering(bool fixedAgent) => async (trial, ct) =>
    {
        var client = Sdk(trial, new Streamed());
        List<string> words = [];
        for (int attempt = 0; attempt < (fixedAgent ? 3 : 1); attempt++)
        {
            if (attempt > 0) trial.Mark("retry");
            words = [];
            try
            {
                await foreach (var update in client.CompleteChatStreamingAsync([new UserChatMessage("x")],
                    cancellationToken: ct))
                    words.AddRange(update.ContentUpdate.Select(part => part.Text));
                break;
            }
            catch (Exception e) when (e is not ExperimentStoppedException && !ct.IsCancellationRequested) { }
        }
        return new Dictionary<string, int> { ["complete"] = string.Concat(words) == "one two three four" ? 1 : 0 };
    };

    private static string Conformance(string name)
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine(directory.FullName, "conformance", name);
            if (File.Exists(path)) return path;
        }
        throw new FileNotFoundException($"conformance/{name}");
    }

    [Fact]
    public async Task ExplorationCutsEveryModelCallWithoutAHandWrittenCut()
    {
        var registry = new ScenarioRegistry();
        registry.Register("streamed", new Dictionary<string, OperationKind> { ["model"] = OperationKind.Call },
            variant => new Lambda(Answering(variant == "fixed")));
        var runner = new Runner(registry, FaultHttpHandler.Faults);
        var plan = Experiment.Create("streamed-answer", "streamed",
            "Whatever happens to a model call, the agent answers with the whole text.", [new Fault("model", "fail")],
            [new Check("min", "complete", 1)]);
        var broken = await runner.ExploreAsync(plan, "broken");
        // The SDK retries a failed or timed-out request before the stream starts, so only the cut, which the handler
        // offers, reaches the agent.
        Assert.Equal(
        [
            ["passed", "fail 1"],
            ["passed", "timeout 1"],
            ["violation", "cut 1"],
            ["passed", "fail 1", "fail 2"],
            ["passed", "fail 1", "timeout 2"],
            ["violation", "fail 1", "cut 2"],
            ["passed", "timeout 1", "fail 2"],
            ["passed", "timeout 1", "timeout 2"],
            ["violation", "timeout 1", "cut 2"]
        ], broken.Candidates.Select(c => (string[])[c.Verdict, .. c.Faults.Select(f => $"{f.Kind} {f.Invocation}")]));
        Assert.Equal([new Fault("model", "cut", "agent", Invocation: 1)], broken.Findings[0].Faults);
        Assert.Equal(0, broken.Candidates[2].Evidence[1].Metrics["complete"]);
        var fixedAgent = await runner.ExploreAsync(plan, "fixed");
        Assert.Equal(("passed", 12), (fixedAgent.Verdict, fixedAgent.Candidates.Count));
        // The Python adapter tests write the same document.
        Assert.Equal(File.ReadAllText(Conformance("explore-cut.json")).ReplaceLineEndings("\n"),
            broken.ToJson().ReplaceLineEndings("\n") + "\n");
    }

    private static Func<JsonNode, JsonObject> ToolCall(string name, string arguments) => body =>
    {
        var results = body["messages"]!.AsArray().Where(m => (string?)m!["role"] == "tool").ToArray();
        if (results.Length > 0)
            return new() { ["role"] = "assistant", ["content"] = (string?)results[^1]!["content"] };
        var call = new JsonObject
        {
            ["id"] = "call_1",
            ["type"] = "function",
            ["function"] = new JsonObject { ["name"] = name, ["arguments"] = arguments },
        };
        return new() { ["role"] = "assistant", ["content"] = null, ["tool_calls"] = new JsonArray(call) };
    };

    private static async Task<string> AgentRun(Trial trial, IEnumerable<AIFunction> tools,
        Func<JsonNode, JsonObject> reply, IReadOnlyDictionary<string, CommitProbe>? commits = null,
        IReadOnlyDictionary<string, ToolFixture>? fixtures = null)
    {
        var instrumented = fixtures is null ? trial.Instrument(tools, commits) : trial.Instrument(tools, commits, fixtures);
        AIAgent agent = new ChatClientAgent(Sdk(trial, new Scripted(reply)).AsIChatClient(), "Use tools.",
            tools: [.. instrumented]);
        return (await agent.RunAsync("go")).Text;
    }

    [Fact]
    public async Task FixtureAnswersAReplacedReadInTheToolsOwnShape()
    {
        List<string> answers = [];
        // Without reflection, as in an AOT app, the tool brings its own serializer options; the fixture's payload
        // is serialized with them too.
        var options = new JsonSerializerOptions
        {
            TypeInfoResolver = JsonTypeInfoResolver.Combine(TestJson.Default, AIJsonUtilities.DefaultOptions.TypeInfoResolver),
        };
        var search = AIFunctionFactory.Create((string query) => new Dictionary<string, string> { ["title"] = "policy-7" },
            "search", "Search documents.", options);
        var fixtures = new Dictionary<string, ToolFixture>
        {
            ["search"] = (label, arguments) => new Dictionary<string, string> { ["title"] = $"{label}-{arguments["query"]}" },
        };
        var run = await Execute(Plan(new Fault("search", "replace", Value: "empty")),
            new() { ["search"] = OperationKind.Read, ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                answers.Add(await AgentRun(trial, [search], ToolCall("search", """{"query":"x"}"""), fixtures: fixtures));
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        // The tool's serializer shapes both results.
        Assert.Equal(["""{"title":"policy-7"}""", """{"title":"empty-x"}"""],
            answers.Select(a => JsonNode.Parse(a)!.ToJsonString()));
        Assert.True(run.Passed);
    }

    [Fact]
    public async Task FixturesNeedReadsAndAThrowingFixtureFailsClosed()
    {
        var search = AIFunctionFactory.Create((string query) => "policy-7", "search", "Search documents.");
        var broken = new Dictionary<string, ToolFixture> { ["search"] = (label, _) => throw new KeyNotFoundException(label) };
        var run = await Execute(Plan(new Fault("search", "replace", Value: "empty")),
            new() { ["search"] = OperationKind.Read, ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                await AgentRun(trial, [search], ToolCall("search", """{"query":"x"}"""), fixtures: broken);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        // The function loop turns the exception into a tool error; the latch still fails the arm.
        Assert.Equal([("control", "Passed"), ("treatment", "Infrastructure Error")],
            run.Results.Select(r => (r.Arm, r.Outcome)));
        Assert.IsType<KeyNotFoundException>(run.Results[1].Error);

        foreach (var operations in new Dictionary<string, OperationKind>[]
            {
                new() { ["model"] = OperationKind.Call },
                new() { ["model"] = OperationKind.Call, ["search"] = OperationKind.Call },
            })
        {
            var misplaced = await Execute(Plan(), operations, (trial, ct) =>
            {
                trial.Instrument([], null, broken);
                return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["done"] = 1 });
            });
            Assert.Equal("Infrastructure Error", misplaced.Results[0].Outcome);
            Assert.Contains("A fixture needs a Read operation", misplaced.Results[0].Error!.Message);
        }
    }

    [Fact]
    public async Task ReplacedReadReachesTheModel()
    {
        List<string> answers = [];
        var search = AIFunctionFactory.Create((string query) => "policy-7", "search", "Search documents.");
        var run = await Execute(Plan(new Fault("search", "replace", Value: "empty")),
            new() { ["search"] = OperationKind.Read, ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                answers.Add(await AgentRun(trial, [search], ToolCall("search", """{"query":"x"}""")));
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        // AIFunctionFactory serializes results to JSON; the replacement has the same shape.
        Assert.Equal(["\"policy-7\"", "\"empty\""], answers);
        Assert.True(run.Passed);
    }

    [Fact]
    public async Task WriteCommitIsObservedThenTheReplyIsLost()
    {
        List<string> ledger = [];
        var pay = AIFunctionFactory.Create((int amount) =>
        {
            ledger.Add("paid");
            return "receipt-1";
        }, "pay", "Pay an amount.");
        var run = await Execute(Plan(new Fault("pay", "response_loss")),
            new() { ["pay"] = OperationKind.Write, ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                ledger.Clear();
                var text = await AgentRun(trial, [pay], ToolCall("pay", """{"amount":5}"""),
                    new Dictionary<string, CommitProbe> { ["pay"] = _ => new(ledger.Count) });
                return new Dictionary<string, int> { ["done"] = text.Contains("Error") ? 2 : 1, ["paid"] = ledger.Count };
            });
        var treated = run.Results[1];
        var kinds = treated.Events.Select(e => (e.Kind, e.Name)).ToList();
        Assert.Contains(("commit", "pay"), kinds);
        Assert.Contains(("inject", "response_loss"), kinds);
        Assert.Equal(new Dictionary<string, int> { ["done"] = 2, ["paid"] = 1 }, treated.Metrics);
    }

    [Fact]
    public async Task UnregisteredToolsAndMissingProbesFailClosed()
    {
        var other = AIFunctionFactory.Create((string x) => x, "other", "Unregistered tool.");
        var unregistered = await Execute(Plan(), new() { ["model"] = OperationKind.Call }, async (trial, ct) =>
        {
            await AgentRun(trial, [other], ToolCall("other", """{"x":"y"}"""));
            return new Dictionary<string, int> { ["done"] = 1 };
        });
        Assert.Equal("Infrastructure Error", unregistered.Results[0].Outcome);

        var probeless = await Execute(Plan(), new() { ["model"] = OperationKind.Call, ["pay"] = OperationKind.Write },
            (trial, ct) =>
            {
                trial.Instrument([]);
                return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["done"] = 1 });
            });
        Assert.Equal("Infrastructure Error", probeless.Results[0].Outcome);
    }

    [Fact]
    public async Task StopInsideAToolTerminatesTheLoopAndAbortsTheArm()
    {
        var run = await Execute(Plan(), new() { ["halt"] = OperationKind.Call, ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                var halt = AIFunctionFactory.Create((string reason) =>
                {
                    trial.Stop();
                    return reason;
                }, "halt", "Stop.");
                await AgentRun(trial, [halt], ToolCall("halt", """{"reason":"x"}"""));
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        var control = run.Results[0];
        Assert.Equal("Aborted", control.Outcome);
        Assert.Equal(["aborted"], control.Issues);
        // Terminate ends the function loop: the model is not asked again after the stop.
        Assert.Equal(1, control.Events.Count(e => e is { Kind: "call", Name: "model" }));
    }

    private sealed class Failing : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            var response = new HttpResponseMessage(HttpStatusCode.InternalServerError)
            {
                Content = new StringContent("""{"error":{"message":"real","type":"server_error"}}""", Encoding.UTF8,
                    "application/json"),
            };
            response.Headers.RetryAfter = new System.Net.Http.Headers.RetryConditionHeaderValue(TimeSpan.Zero);
            return Task.FromResult(response);
        }
    }

    [Fact]
    public async Task ErrorNoteRecordsRealProviderErrorsButNotInjectedOnes()
    {
        var run = await Execute(Plan(new Fault("model", "rate_limit")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                var client = new ChatClient("m", new ApiKeyCredential("offline"), new OpenAIClientOptions
                {
                    Endpoint = new Uri("https://offline.invalid/v1/"),
                    Transport = new HttpClientPipelineTransport(new HttpClient(
                        new FaultHttpHandler(trial, new Failing(), errorNote: "provider_error"))),
                });
                try { await client.CompleteChatAsync([new UserChatMessage("x")], cancellationToken: ct); }
                catch (ClientResultException) { }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.True(run.Passed);
        // Four attempts each: every real 500 is noted; the injected 429 is not.
        Assert.Equal(4, run.Results[0].Events.Count(e => e.Kind == "note"));
        Assert.Equal(3, run.Results[1].Events.Count(e => e.Kind == "note"));
        Assert.All(run.Results.SelectMany(r => r.Events).Where(e => e.Kind == "note"),
            e => Assert.Equal("provider_error", e.Name));
    }

    [Fact]
    public async Task HttpFaultKindsOutsideTheHandlerFailClosed()
    {
        var run = await Execute(Plan(new Fault("lookup", "rate_limit")),
            new() { ["lookup"] = OperationKind.Call, ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                try { await trial.CallAsync("lookup", _ => Task.FromResult(1)); }
                catch (Exception) { trial.Mark("swallowed"); }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal([("control", "Passed"), ("treatment", "Infrastructure Error")],
            run.Results.Select(r => (r.Arm, r.Outcome)));
        Assert.Contains("FaultHttpHandler", Assert.IsType<InvalidOperationException>(run.Results[1].Error).Message);
    }
}
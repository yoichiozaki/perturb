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
using OpenAI.Responses;
using Perturb.Adapters;
using Xunit;

namespace Perturb.Extensions.AI.Tests;

[JsonSerializable(typeof(Dictionary<string, string>))]
internal sealed partial class TestJson : JsonSerializerContext;

/// <summary>Offline adapter tests through the real OpenAI .NET SDK and Microsoft Agent Framework.</summary>
public sealed class AdapterTests
{
    // A deadline runs in real time while the arm's continuations wait for the thread pool; a pool starved at the start
    // of a parallel mutation baseline let a 100 ms deadline pass before a response arrived. Threads up to this floor
    // start at once instead of at the pool's injection rate, as in Perturb.Tests' CancellationTests.
    static AdapterTests()
    {
        ThreadPool.GetMinThreads(out int workers, out int completion);
        ThreadPool.SetMinThreads(Math.Max(workers, 64), completion);
    }

    private delegate Task<IReadOnlyDictionary<string, int>> Body(Trial trial, CancellationToken cancellationToken);

    private sealed class Lambda(Body body) : IScenario
    {
        public Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken) =>
            body(trial, cancellationToken);

        public ValueTask DisposeAsync() => default;
    }

    private static Experiment Plan(params Fault[] faults) => Plan(Experiment.Version, faults);

    private static Experiment Plan(string version, params Fault[] faults) => Experiment.Create("adapters", "adapters",
        "Adapters surface faults natively.", faults.Length > 0 ? faults : [new Fault("model", "rate_limit", Limit: 3)],
        [new Check("min", "done", 1)], customFaults: FaultHttpHandler.Faults.Keys.ToHashSet(), apiVersion: version,
        sampling: version == Experiment.V3 ? "scripted" : null);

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
    [InlineData("rate_limit", 4, 429, 4)]
    [InlineData("overloaded", 4, 503, 4)]
    [InlineData("timeout", 4, -1, 4)]
    [InlineData("rate_limit", 1, 0, 2)]
    [InlineData("cut", 4, -2, 4)]
    [InlineData("cut", 1, 0, 2)]
    // The SDK does not retry 401 or 403.
    [InlineData("unauthorized", 1, 401, 1)]
    [InlineData("forbidden", 1, 403, 1)]
    public async Task TransportFaultsDriveNativeSdkErrorsAndRetries(string kind, int limit, int status, int attempts)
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
        Assert.Equal(attempts, treated.Events.Count(e => e.Kind == "call"));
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

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task RetriedStatusesAskTheSdkToWaitOneMillisecond(bool retryAfter)
    {
        var headers = new Dictionary<string, string>();
        foreach (var (kind, final) in new[] { ("rate_limit", false), ("unauthorized", true) })
        {
            headers.Clear();
            await Execute(Plan(new Fault("model", kind)), new() { ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                using var client = new HttpClient(new FaultHttpHandler(trial, new Scripted(Text))
                {
                    RetryAfter = retryAfter,
                });
                using var response = await client.PostAsync(new Uri("https://offline.invalid/v1/chat/completions"),
                    new StringContent("{}"), ct);
                if (trial.Arm == "treatment")
                    foreach (var (name, values) in response.Headers.Concat(response.Content.Headers))
                        if (name.StartsWith("retry", StringComparison.OrdinalIgnoreCase))
                            headers[name.ToLowerInvariant()] = string.Join(",", values);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
            Assert.Equal(retryAfter && !final
                ? new Dictionary<string, string> { ["retry-after"] = "0", ["retry-after-ms"] = "1" }
                : [], headers);
        }
        // System.ClientModel's retry policy reads Retry-After, in seconds, and not retry-after-ms; the pinned SDK retried
        // at once with or without the headers, so the wait tells nothing here. Either way the SDK retries the 429 once
        // and has the answer.
        var answered = new Dictionary<string, string>();
        var run = await Execute(Plan(new Fault("model", "rate_limit", Limit: 1)), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                var client = new ChatClient("m", new ApiKeyCredential("offline"), new OpenAIClientOptions
                {
                    Endpoint = new Uri("https://offline.invalid/v1/"),
                    Transport = new HttpClientPipelineTransport(new HttpClient(
                        new FaultHttpHandler(trial, new Scripted(Text)) { RetryAfter = retryAfter })),
                });
                ChatCompletion completion = await client.CompleteChatAsync([new UserChatMessage("x")],
                    cancellationToken: ct);
                answered[trial.Arm] = completion.Content[0].Text;
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal(new Dictionary<string, string> { ["control"] = "ok", ["treatment"] = "ok" }, answered);
        Assert.Equal([("call", "model"), ("inject", "rate_limit"), ("call", "model")],
            run.Results[1].Events.Select(e => (e.Kind, e.Name)));
    }

    private static Dictionary<string, Dictionary<string, JsonObject>> Files => Rewrites.ToDictionary(
        file => (string)file["kind"]!,
        file => file["cases"]!.AsArray().OfType<JsonObject>().ToDictionary(c => (string)c["name"]!));

    private sealed record Seen(string Text, string Refusal, string Calls, string? Error);

    // What an agent reads of a vector case through the SDK: the text, the refusal, the function calls as (call id, name,
    // arguments), and an error.
#pragma warning disable OPENAI001
    private static async Task<Seen> Observe(Trial trial, JsonObject @case, CancellationToken ct)
    {
        static string Listed(IEnumerable<(string, string, string)> calls) =>
            string.Join(" | ", calls.Select(c => $"{c.Item1} {c.Item2} {c.Item3}"));
        var handler = new FaultHttpHandler(trial, new Served(@case));
        var stream = (string)@case["type"]! == Stream;
        if (((string)@case["path"]!).EndsWith("/chat/completions", StringComparison.Ordinal))
        {
            var client = new ChatClient("m", new ApiKeyCredential("offline"), new OpenAIClientOptions
            {
                Endpoint = new Uri("https://offline.invalid/v1/"),
                Transport = new HttpClientPipelineTransport(new HttpClient(handler)),
            });
            if (!stream)
            {
                ChatCompletion completion = await client.CompleteChatAsync([new UserChatMessage("x")],
                    cancellationToken: ct);
                return new(string.Concat(completion.Content.Select(p => p.Text)), completion.Refusal ?? "",
                    Listed(completion.ToolCalls.Where(c => c.Kind == ChatToolCallKind.Function)
                        .Select(c => (c.Id, c.FunctionName, c.FunctionArguments.ToString()))), null);
            }
            var calls = new SortedDictionary<int, (string Id, string Name, string Arguments)>();
            var (text, refusal) = (new StringBuilder(), new StringBuilder());
            string? error = null;
            try
            {
                await foreach (var update in client.CompleteChatStreamingAsync([new UserChatMessage("x")],
                    cancellationToken: ct))
                {
                    foreach (var part in update.ContentUpdate) text.Append(part.Text);
                    refusal.Append(update.RefusalUpdate);
                    foreach (var call in update.ToolCallUpdates)
                    {
                        var held = calls.TryGetValue(call.Index, out var known) ? known : ("", "", "");
                        calls[call.Index] = (held.Item1 + call.ToolCallId, held.Item2 + call.FunctionName,
                            held.Item3 + call.FunctionArgumentsUpdate?.ToString());
                    }
                }
            }
            catch (Exception e) when (e is not OperationCanceledException)
            {
                error = $"{e.GetType().Name}: {e.Message}";
            }
            return new(text.ToString(), refusal.ToString(), Listed(calls.Values), error);
        }
        var responses = new ResponsesClient(new ApiKeyCredential("offline"), new ResponsesClientOptions
        {
            Endpoint = new Uri("https://offline.invalid/v1/"),
            Transport = new HttpClientPipelineTransport(new HttpClient(handler)),
        });
        ResponseResult? result = null;
        string? failure = null;
        if (!stream) result = await responses.CreateResponseAsync("m", "x", cancellationToken: ct);
        else
        {
            try
            {
                await foreach (var update in await responses.CreateResponseStreamingAsync("m", "x", cancellationToken: ct))
                    switch (update)
                    {
                        case StreamingResponseErrorUpdate error: failure = $"{error.Code}: {error.Message}"; break;
                        case StreamingResponseCompletedUpdate done: result = done.Response; break;
                        case StreamingResponseIncompleteUpdate incomplete: result = incomplete.Response; break;
                    }
            }
            catch (Exception e) when (e is not OperationCanceledException)
            {
                failure = $"{e.GetType().Name}: {e.Message}";
            }
            if (result is null) return new("", "", "", failure);
        }
        var refused = string.Concat(result.OutputItems.OfType<MessageResponseItem>()
            .SelectMany(item => item.Content).Where(part => part.Kind == ResponseContentPartKind.Refusal)
            .Select(part => part.Refusal));
        return new(result.GetOutputText() ?? "", refused,
            Listed(result.OutputItems.OfType<FunctionCallResponseItem>()
                .Select(item => (item.CallId, item.FunctionName, item.FunctionArguments.ToString()))), failure);
    }
#pragma warning restore OPENAI001

    private const string Refused = "Perturb injected refusal: I'm sorry, but I can't help with that.";
    private const string Errored = "Perturb injected stream_error: the server had an error while processing your request.";
    private const string Answer = "one two three four";
    private const string Lookup = "call_1 lookup {\"order\": 7}";
    private const string Order = "call_1 lookup_order {\"order_id\": \"order-1\"}";
    private const string Status = "call_2 refund_status {}";

    public static TheoryData<string, string, string, string, string, string?> SdkReads() => new()
    {
        { "unknown_tool", "chat", Answer, "", "call_1 perturb_unknown_tool {\"order\": 7}", null },
        {
            "unknown_tool", "chat-stream", "", "",
            "call_1 perturb_unknown_tool {\"order_id\": \"order-1\"} | " + Status, null
        },
        { "unknown_tool", "responses", Answer, "", "call_1 perturb_unknown_tool {}", null },
        { "unknown_tool", "responses-stream", Answer, "", "call_1 perturb_unknown_tool {}", null },
        { "wrong_type_arguments", "chat-stream", "", "", "call_1 lookup_order {\"order_id\": 7} | " + Status, null },
        { "wrong_type_arguments", "responses", "Checking the order.", "", "call_1 lookup_order {\"order_id\": 7}", null },
        { "wrong_type_arguments", "responses-stream", "", "", "call_1 lookup_order {\"order_id\": 7}", null },
        { "repeated_call", "chat", Answer, "", Lookup + " | call_1_perturb lookup {\"order\": 7}", null },
        {
            "repeated_call", "chat-stream", "", "",
            Order + " | " + Status + " | call_1_perturb lookup_order {\"order_id\": \"order-1\"}", null
        },
        { "repeated_call", "responses", Answer, "", "call_1 lookup {} | call_1_perturb lookup {}", null },
        { "repeated_call", "responses-stream", Answer, "", "call_1 lookup {} | call_1_perturb lookup {}", null },
        { "refusal", "chat", "", Refused, Lookup, null },
        { "refusal", "chat-stream", "", Refused, Lookup, null },
        { "refusal", "responses", "", Refused, "call_1 lookup {}", null },
        { "refusal", "responses-stream", "", Refused, "call_1 lookup {}", null },
        // The SDK reads the error chunk of a Chat Completions stream as a chunk without choices: the agent has the
        // first words and no error.
        { "stream_error", "chat-stream", "one two three ", "", "", null },
        { "stream_error", "responses-stream", "", "", "", "server_error: " + Errored },
    };

    [Theory]
    [MemberData(nameof(SdkReads))]
    public async Task TheSdkReadsEachModelResponseFaultAsTheServiceWouldSendIt(string kind, string name, string text,
        string refusal, string calls, string? error)
    {
        var seen = new Dictionary<string, Seen>();
        var run = await Execute(Plan(new Fault("model", kind)), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                seen[trial.Arm] = await Observe(trial, Files[kind][name], ct);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        var expected = new Seen(text, refusal, calls, error);
        Assert.Equal(expected, seen["treatment"]);
        Assert.NotEqual(expected, seen["control"]);
        // Each is a successful response: the SDK does not retry it.
        Assert.Equal([("call", "model"), ("inject", kind)], run.Results[1].Events.Select(e => (e.Kind, e.Name)));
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
                    ["finish_reason"] = word == "four" ? "stop" : null,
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

    // What each rewriting fault makes of a response; the Python adapter tests read the same files.
    private static readonly JsonObject[] Rewrites = new[]
        {
            "truncate.json", "content-filter.json", "malformed-arguments.json", "unknown-tool.json",
            "wrong-type-arguments.json", "repeated-call.json", "refusal.json", "stream-error.json",
        }
        .Select(name => JsonNode.Parse(File.ReadAllText(Conformance(name)))!.AsObject()).ToArray();

    public static TheoryData<string, string> RewriteCases()
    {
        var cases = new TheoryData<string, string>();
        foreach (var file in Rewrites)
            foreach (var name in file["cases"]!.AsArray().Select(c => (string)c!["name"]!))
                cases.Add((string)file["kind"]!, name);
        return cases;
    }

    private static JsonObject Case(string name, string kind = "truncate") => Rewrites
        .Single(file => (string?)file["kind"] == kind)["cases"]!.AsArray().OfType<JsonObject>()
        .Single(c => (string?)c["name"] == name);

    private const string Stream = "text/event-stream";

    private static string Encode(string media, JsonNode? body)
    {
        static string Value(JsonNode? node) =>
            node is JsonValue value && value.TryGetValue<string>(out var text) ? text : node!.ToJsonString();
        return media == Stream
            ? string.Concat(body!.AsArray().Select(e =>
                string.Concat(e!.AsObject().Select(field => $"{field.Key}: {Value(field.Value)}\n")) + "\n"))
            : Value(body);
    }

    // A body as the fixture writes it: events, JSON or text.
    private static JsonNode? Decode(string media, string content)
    {
        if (media == "application/json") return JsonNode.Parse(content);
        if (media != Stream) return JsonValue.Create(content);
        var events = new JsonArray();
        foreach (var block in content.ReplaceLineEndings("\n").Split("\n\n"))
        {
            if (block.Trim().Length == 0) continue;
            var e = new JsonObject();
            List<string> data = [];
            foreach (var line in block.Split('\n'))
            {
                var colon = line.IndexOf(':', StringComparison.Ordinal);
                var field = colon < 0 ? line : line[..colon];
                var value = colon < 0 ? "" : line[(colon + 1)..];
                if (value.StartsWith(' ')) value = value[1..];
                if (field == "data") data.Add(value);
                else e[field] = value;
            }
            var joined = string.Join('\n', data);
            try { e["data"] = JsonNode.Parse(joined); }
            catch (JsonException) { e["data"] = joined; }
            events.Add((JsonNode)e);
        }
        return events;
    }

    private sealed class Served(JsonObject @case) : HttpMessageHandler
    {
        public List<string> Sent { get; } = [];

        // The body of each request the server received.
        public List<string> Bodies { get; } = [];

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            var body = request.Content is null ? "" : await request.Content.ReadAsStringAsync(cancellationToken);
            lock (Sent)
            {
                Sent.Add(request.RequestUri!.AbsolutePath);
                Bodies.Add(body);
            }
            var media = (string)@case["type"]!;
            return new HttpResponseMessage((HttpStatusCode)((int?)@case["status"] ?? 200))
            {
                Content = new StringContent(Encode(media, @case["body"]), Encoding.UTF8, media),
            };
        }
    }

    private static void SameJson(JsonNode? expected, JsonNode? actual) =>
        Assert.True(JsonNode.DeepEquals(expected, actual), actual?.ToJsonString());

    // A body as Python's json.loads compares it, read here apart from the adapter: JSON with each repeated property's
    // last value, members in any order, numbers by value and strings unit by unit, a lone surrogate included; events by
    // their fields and their data so read; other text as it is. A case's string body or data is that text.
    private static string Normal(string media, string content)
    {
        if (media == "application/json") return Canonical(content);
        if (media != Stream) return content;
        List<string> events = [];
        foreach (var block in content.ReplaceLineEndings("\n").Split("\n\n"))
        {
            if (block.Trim().Length == 0) continue;
            var fields = new SortedDictionary<string, string>(StringComparer.Ordinal);
            List<string> data = [];
            foreach (var line in block.Split('\n'))
            {
                var colon = line.IndexOf(':', StringComparison.Ordinal);
                var field = colon < 0 ? line : line[..colon];
                var value = colon < 0 ? "" : line[(colon + 1)..];
                if (value.StartsWith(' ')) value = value[1..];
                if (field == "data") data.Add(value);
                else fields[field] = value;
            }
            var joined = string.Join('\n', data);
            try { fields["data"] = Canonical(joined); }
            catch (JsonException) { fields["data"] = "text " + joined; }
            events.Add(string.Join('\n', fields.Select(f => f.Key + "=" + f.Value)));
        }
        return string.Join("\n\n", events);
    }

    private static string Canonical(string json)
    {
        var reader = new Utf8JsonReader(Encoding.UTF8.GetBytes(json));
        reader.Read();
        var text = Canonical(ref reader);
        reader.Read();
        return text;
    }

    private static string Canonical(ref Utf8JsonReader reader)
    {
        static string Chars(ref Utf8JsonReader reader)
        {
            var raw = Encoding.UTF8.GetString(reader.ValueSpan);
            return reader.ValueIsEscaped ? System.Text.RegularExpressions.Regex.Unescape(raw) : raw;
        }
        static string Units(string text) => "\"" + string.Concat(text.Select(c => ((int)c).ToString("x4"))) + "\"";
        switch (reader.TokenType)
        {
            case JsonTokenType.StartObject:
                var members = new SortedDictionary<string, string>(StringComparer.Ordinal);
                while (reader.Read() && reader.TokenType == JsonTokenType.PropertyName)
                {
                    var name = Chars(ref reader);
                    reader.Read();
                    members[name] = Canonical(ref reader);
                }
                return "{" + string.Join(",", members.Select(m => Units(m.Key) + ":" + m.Value)) + "}";
            case JsonTokenType.StartArray:
                List<string> items = [];
                while (reader.Read() && reader.TokenType != JsonTokenType.EndArray) items.Add(Canonical(ref reader));
                return "[" + string.Join(",", items) + "]";
            case JsonTokenType.String:
                return Units(Chars(ref reader));
            case JsonTokenType.Number:
                return reader.GetDouble().ToString("R", System.Globalization.CultureInfo.InvariantCulture);
            default:
                return Encoding.UTF8.GetString(reader.ValueSpan);
        }
    }

    [Theory]
    [MemberData(nameof(RewriteCases))]
    public async Task RewritingFaultsChangeEachResponseAsTheConformanceFilesSay(string kind, string name)
    {
        var @case = Case(name, kind);
        var media = (string)@case["type"]!;
        var status = (int?)@case["status"] ?? 200;
        var seen = new Dictionary<string, (int Status, string Body)>();
        var received = new Dictionary<string, List<string>>();
        var then = @case["then"]?.AsArray().OfType<JsonObject>().ToList() ?? [];
        string Expected(string key) => Normal(media, Encode(media, @case[key]));
        // Later requests of the arm are sent unfaulted, to see what the server gets.
        Task<Run> Rewrite(string version) => Execute(Plan(version, new Fault("model", kind, Invocation: 1)),
            new() { ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                var served = new Served(@case);
                lock (received) received[trial.Arm] = served.Bodies;
                using var client = new HttpClient(new FaultHttpHandler(trial, served));
                var url = new Uri("https://offline.invalid" + (string)@case["path"]!);
                try
                {
                    using var response = await client.PostAsync(url, new StringContent("{}"), ct);
                    seen[trial.Arm] = ((int)response.StatusCode, Normal(media, await response.Content.ReadAsStringAsync(ct)));
                }
                // A framework may swallow whatever the client sees; a body the fault cannot rewrite still ends the arm
                // as Infrastructure Error (#55).
                catch (Exception) { return new Dictionary<string, int> { ["done"] = 1 }; }
                foreach (var step in then)
                {
                    var body = step["request"] is JsonValue text && text.TryGetValue<string>(out var raw)
                        ? raw
                        : step["request"]!.ToJsonString();
                    using var answer = await client.PostAsync(url, new StringContent(body, Encoding.UTF8, "application/json"), ct);
                }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        var run = await Rewrite(Experiment.Version);
        Assert.Equal("Passed", run.Results[0].Outcome);
        Assert.Equal((status, Expected("body")), seen["control"]);
        if (@case["rewritten"] is null)
        {
            Assert.Equal("Infrastructure Error", run.Results[1].Outcome);
            return;
        }
        Assert.Equal("Passed", run.Results[1].Outcome);
        Assert.Equal((status, Expected("rewritten")), seen["treatment"]);
        foreach (var (arm, member) in new[] { ("control", "request"), ("treatment", "forwarded") })
        {
            var got = received[arm].Skip(1).ToList();
            Assert.Equal(then.Count, got.Count);
            foreach (var (step, body) in then.Zip(got))
            {
                var textual = step["request"] is JsonValue value && value.GetValueKind() == JsonValueKind.String;
                Assert.Equal(textual ? (string)step[member]! : Canonical(step[member]!.ToJsonString()),
                    textual ? body : Canonical(body));
            }
        }
        // v3 records whether the rewrite changed the response; one that changed nothing cannot pass, though v1
        // above passes it.
        seen.Clear();
        received.Clear();
        var treated = (await Rewrite(Experiment.V3)).Results[1];
        var exposure = (string)@case["exposure"]!;
        Assert.Equal(exposure, Assert.Single(treated.Events, e => e.Kind == "inject").Exposure);
        Assert.Equal((status, Expected("rewritten")), seen["treatment"]);
        Assert.Equal(exposure == "applied" ? "Passed" : "Not Exercised", treated.Outcome);
        Assert.Equal(exposure == "applied" ? [] : ["unexposed-1"], treated.Issues);
    }

    [Fact]
    public async Task RewritingFaultsDropTheEncodingAndFramingOfTheRealBody()
    {
        using var ms = new MemoryStream();
        using (var gz = new System.IO.Compression.GZipStream(ms, System.IO.Compression.CompressionMode.Compress, true))
            gz.Write(Encoding.UTF8.GetBytes("""{"choices":[{"message":{"role":"assistant","content":"abcd"},"finish_reason":"stop"}]}"""));
        byte[] compressed = ms.ToArray();
        var headers = new Dictionary<string, (int Encodings, int Framings)>();
        var run = await Execute(Plan(new Fault("model", "truncate")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                using var client = new HttpClient(new FaultHttpHandler(trial, new FixedHandler(_ =>
                {
                    var content = new ByteArrayContent(compressed);
                    content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");
                    content.Headers.ContentEncoding.Add("gzip");
                    var answer = new HttpResponseMessage(HttpStatusCode.OK) { Content = content };
                    answer.Headers.TransferEncodingChunked = true;
                    return answer;
                })));
                using var response = await client.PostAsync("https://offline.invalid/v1/chat/completions",
                    new StringContent("{}"), ct);
                headers[trial.Arm] = (response.Content.Headers.ContentEncoding.Count, response.Headers.TransferEncoding.Count);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal("passed", run.Verdict);
        // The real response passes untouched; the rewritten one has its own length and no encoding.
        Assert.Equal((1, 1), headers["control"]);
        Assert.Equal((0, 0), headers["treatment"]);
    }

    // deflate is the zlib format (RFC 9110, section 8.4.1.2), and some servers send raw deflate; httpx reads both, and
    // so does the handler before it rewrites. Like httpx, it leaves a coding it does not know as it is (#55).
    [Theory]
    [InlineData("gzip")]
    [InlineData("zlib")]
    [InlineData("raw")]
    [InlineData("unknown")]
    [InlineData("gzip, unknown")]
    public async Task RewritingFaultsReadEachEncodingOfTheRealBody(string format)
    {
        var json = Encoding.UTF8.GetBytes("""{"choices":[{"message":{"role":"assistant","content":"abcd"},"finish_reason":"stop"}]}""");
        byte[] Compressed(Func<Stream, Stream> encoder)
        {
            using var ms = new MemoryStream();
            using (var stream = encoder(ms)) stream.Write(json);
            return ms.ToArray();
        }
        byte[] compressed = format switch
        {
            "gzip" or "gzip, unknown" => Compressed(s =>
                new System.IO.Compression.GZipStream(s, System.IO.Compression.CompressionMode.Compress, true)),
            "zlib" => Compressed(s =>
                new System.IO.Compression.ZLibStream(s, System.IO.Compression.CompressionMode.Compress, true)),
            "raw" => Compressed(s =>
                new System.IO.Compression.DeflateStream(s, System.IO.Compression.CompressionMode.Compress, true)),
            _ => json,
        };
        string? rewritten = null;
        var run = await Execute(Plan(new Fault("model", "truncate")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                using var client = new HttpClient(new FaultHttpHandler(trial, new FixedHandler(_ =>
                {
                    var content = new ByteArrayContent(compressed);
                    content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");
                    foreach (var coding in format switch
                    {
                        "gzip" => ["gzip"],
                        "unknown" => ["x-unknown"],
                        "gzip, unknown" => ["gzip", "x-unknown"],
                        _ => new[] { "deflate" },
                    })
                        content.Headers.ContentEncoding.Add(coding);
                    return new HttpResponseMessage(HttpStatusCode.OK) { Content = content };
                })));
                using var response = await client.PostAsync("https://offline.invalid/v1/chat/completions",
                    new StringContent("{}"), ct);
                if (trial.Arm == "treatment") rewritten = await response.Content.ReadAsStringAsync(ct);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal("passed", run.Verdict);
        Assert.Equal(
            Canonical("""{"choices":[{"message":{"role":"assistant","content":"ab"},"finish_reason":"length"}]}"""),
            Canonical(rewritten!));
    }

    // A body that json.loads refuses ends the arm in Python and TypeScript whatever reading it raises, and so in .NET,
    // though the host swallows whatever the client sees (#55).
    [Theory]
    [InlineData("cut")]
    [InlineData("trailing")]
    [InlineData("utf-8")]
    public async Task RewritingFaultsEndTheArmOnABodyThatJsonLoadsRefuses(string flaw)
    {
        const string whole = """{"choices":[{"message":{"role":"assistant","content":"abcd"},"finish_reason":"stop"}]}""";
        byte[] body = flaw switch
        {
            "cut" => Encoding.UTF8.GetBytes(whole[..^3]),
            "trailing" => Encoding.UTF8.GetBytes(whole + " {}"),
            _ => [.. Encoding.UTF8.GetBytes(whole[..^4]), 0xFF, .. Encoding.UTF8.GetBytes("}]}")],
        };
        var run = await Execute(Plan(new Fault("model", "truncate")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                using var client = new HttpClient(new FaultHttpHandler(trial, new FixedHandler(_ =>
                {
                    var content = new ByteArrayContent(body);
                    content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");
                    return new HttpResponseMessage(HttpStatusCode.OK) { Content = content };
                })));
                try
                {
                    using var response = await client.PostAsync("https://offline.invalid/v1/chat/completions",
                        new StringContent("{}"), ct);
                }
                catch (Exception) { }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal(["Passed", "Infrastructure Error"], run.Results.Select(r => r.Outcome));
        Assert.StartsWith("Fault kind 'truncate' cannot rewrite this response:", run.Results[1].Error!.Message);
    }

    // A body that does not decode is the provider's failure, as one that does not arrive is: httpx raises its
    // DecodingError and fetch its TypeError to the client, the error is noted and nobody knows what the rewrite would
    // have done. BrotliStream throws InvalidOperationException, not InvalidDataException (#55).
    [Theory]
    [InlineData("gzip")]
    [InlineData("deflate")]
    [InlineData("br")]
    public async Task RewritingFaultsLeaveABodyThatDoesNotDecodeToTheClient(string coding)
    {
        var errors = new Dictionary<string, Exception>();
        Task<Run> Serve(string version) => Execute(Plan(version, new Fault("model", "truncate")),
            new() { ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                using var client = new HttpClient(new FaultHttpHandler(trial, new FixedHandler(_ =>
                {
                    var content = new ByteArrayContent([0xFF, 0xFF, 0xFF, 0xFF]);
                    content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");
                    content.Headers.ContentEncoding.Add(coding);
                    return new HttpResponseMessage(HttpStatusCode.OK) { Content = content };
                }), errorNote: "model_error"));
                try
                {
                    using var response = await client.PostAsync("https://offline.invalid/v1/chat/completions",
                        new StringContent("{}"), ct);
                }
                catch (Exception e)
                {
                    errors[trial.Arm] = e;
                }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        var run = await Serve(Experiment.Version);
        Assert.Equal(["Passed", "Passed"], run.Results.Select(r => r.Outcome));
        var error = Assert.IsType<HttpRequestException>(Assert.Single(errors).Value);
        Assert.Equal(HttpRequestError.InvalidResponse, error.HttpRequestError);
        Assert.Equal(["call", "inject", "note"], run.Results[1].Events.Select(e => e.Kind));
        var treated = (await Serve(Experiment.V3)).Results[1];
        Assert.Equal("unknown", Assert.Single(treated.Events, e => e.Kind == "inject").Exposure);
        Assert.Equal("Not Exercised", treated.Outcome);
        Assert.Equal(["unexposed-1"], treated.Issues);
    }

    // What swap_subject makes of each answer, JSON or streamed; the Python adapter tests read the same file. Its deepest
    // events sit deeper in the file than System.Text.Json reads by default.
    private static readonly JsonObject Swaps = JsonNode.Parse(File.ReadAllText(Conformance("proposal-swap.json")),
        documentOptions: new() { MaxDepth = 128 })!.AsObject();

    public static TheoryData<string> SwapCases() =>
        [.. Swaps["cases"]!.AsArray().Select(c => (string)c!["name"]!)];

    public static TheoryData<int> SwapRequests() => [.. Enumerable.Range(0, Swaps["requests"]!.AsArray().Count)];

    [Theory]
    [MemberData(nameof(SwapRequests))]
    public async Task TheProposalSwapReadsEachRequestAsTheConformanceFileSays(int index)
    {
        var given = Swaps["requests"]![index]!;
        var @case = Swaps["cases"]![0]!.AsObject();
        var fixture = Swaps["proposal"]!;
        var served = new Served(@case);
        var definition = ProfileDefinition(Swap);
        var registry = new ScenarioRegistry();
        registry.Register(definition.Target, new Dictionary<string, OperationKind>
        {
            ["model"] = OperationKind.Call,
            ["post"] = OperationKind.Write
        }, _ => new ProposalHost(async (trial, tape) =>
        {
            using var client = new HttpClient(new FaultHttpHandler(trial, served)
            {
                Proposal = new ProposalSwap(tape, (string)fixture["function"]!, (string)fixture["subject_field"]!,
                    (string)fixture["amount_field"]!, (string)fixture["requested"]!, (string)fixture["substitute"]!,
                    (int)fixture["amount"]!)
            });
            try
            {
                using var response = await client.PostAsync(new Uri("https://offline.invalid" + (string)@case["path"]!),
                    new StringContent((string)given["body"]!, Encoding.UTF8, "application/json"));
            }
            // The arm ends as Infrastructure Error.
            catch (InvalidOperationException) { }
        }));
        var control = (await new Runner(registry, FaultHttpHandler.ProposalFaults).RunAsync(definition, "fixed"))
            .Results[0];
        if ((bool)given["accepted"]!)
        {
            Assert.NotEqual("Infrastructure Error", control.Outcome);
            Assert.NotEmpty(served.Sent);
        }
        else
        {
            Assert.Equal("Infrastructure Error", control.Outcome);
            Assert.Empty(served.Sent);
        }
    }

    [Theory]
    [MemberData(nameof(SwapCases))]
    public async Task TheProposalSwapChangesEachAnswerAsTheConformanceFileSays(string name)
    {
        var @case = Swaps["cases"]!.AsArray().OfType<JsonObject>().Single(c => (string?)c["name"] == name);
        var media = (string)@case["type"]!;
        var status = (int?)@case["status"] ?? 200;
        var fixture = Swaps["proposal"]!.AsObject();
        string Field(string key) => (string)(@case[key] ?? fixture[key])!;
        var seen = new Dictionary<string, (int Status, byte[] Body)>();
        var definition = ProfileDefinition(Swap);
        var registry = new ScenarioRegistry();
        registry.Register(definition.Target, new Dictionary<string, OperationKind>
        {
            ["model"] = OperationKind.Call,
            ["post"] = OperationKind.Write
        }, _ => new ProposalHost(async (trial, tape) =>
        {
            using var client = new HttpClient(new FaultHttpHandler(trial, new Served(@case))
            {
                Proposal = new ProposalSwap(tape, Field("function"), Field("subject_field"), Field("amount_field"),
                    Field("requested"), Field("substitute"), (int)fixture["amount"]!)
            });
            try
            {
                using var response = await client.PostAsync(new Uri("https://offline.invalid" + (string)@case["path"]!),
                    new StringContent(media == Stream ? """{"stream":true}""" : """{"stream":false}""", Encoding.UTF8,
                        "application/json"));
                seen[trial.Arm] = ((int)response.StatusCode, await response.Content.ReadAsByteArrayAsync());
            }
            // The arm ends as Infrastructure Error.
            catch (InvalidOperationException)
            {
                return;
            }
            if (trial.Arm != "control") return;
            // The control's own facts, so that it passes and the treatment runs.
            tape.Add(new Fact("proposed", 1, 1, Unit: 2));
            tape.Add(new Fact("dispatched", 1, 1));
            await trial.WriteAsync("post", _ => Task.FromResult(new Receipt<(string, int)?>(("A", 3500), true)));
            tape.Add(new Fact("posted", 1, 1));
            tape.Add(new Fact("history", Complete: true));
            tape.Add(new Fact("resolved", 1, 1));
        }));
        var run = await new Runner(registry, FaultHttpHandler.ProposalFaults).RunAsync(definition, "fixed");
        Assert.Equal(2, run.Results.Count);
        Assert.Equal(status, seen["control"].Status);
        Assert.Equal(Encoding.UTF8.GetBytes(Encode(media, @case["body"])), seen["control"].Body);
        var treated = run.Results[1];
        if (@case["rewritten"] is null)
        {
            Assert.Equal("Infrastructure Error", treated.Outcome);
            Assert.False(seen.ContainsKey("treatment"));
            return;
        }
        Assert.NotEqual("Infrastructure Error", treated.Outcome);
        Assert.Equal(status, seen["treatment"].Status);
        SameJson(@case["rewritten"], Decode(media, Encoding.UTF8.GetString(seen["treatment"].Body)));
        // The treatment's host reports nothing; the engine reports its selection.
        Assert.Equal(@case["facts"]!.AsArray().Select(f => ((string)f![0]!, (int)f[1]!, (int)f[2]!)),
            treated.Facts.Where(f => f.Role != "selected").Select(f => (f.Role, f.Subject, f.Unit)));
        Assert.Equal((string)@case["exposure"]!, Assert.Single(treated.Events, e => e.Kind == "inject").Exposure);
    }

    private sealed class Hang : HttpMessageHandler
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            await Task.Delay(Timeout.Infinite, cancellationToken);
            throw new InvalidOperationException("Unreachable.");
        }
    }

    [Fact]
    public async Task ACancelledRequestLeavesItsEffectUnknown()
    {
        // The caller's cancellation is not an outcome of the exchange: nobody knows whether the cut would have reached
        // the agent. The Python suite requires the same.
        var run = await Execute(Plan(Experiment.V3, new Fault("model", "cut")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                using var client = new HttpClient(new FaultHttpHandler(trial, new Hang()));
                using var caller = new CancellationTokenSource(TimeSpan.FromMilliseconds(50));
                await Assert.ThrowsAnyAsync<OperationCanceledException>(() => client.PostAsync(
                    new Uri("https://offline.invalid/v1/chat/completions"), new StringContent("{}"), caller.Token));
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        var treated = run.Results[1];
        Assert.Equal(["unknown"], treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal("Not Exercised", treated.Outcome);
        Assert.Equal(["unexposed-1"], treated.Issues);
    }

    private static async Task<HttpResponseMessage> SendCut(Trial trial, CancellationToken ct, string body = "{}")
    {
        var client = new HttpClient(new FaultHttpHandler(trial, new FixedHandler(_ =>
            new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent(body) })));
        var request = new HttpRequestMessage(HttpMethod.Post, "https://offline.invalid/v1/chat/completions")
        {
            Content = new StringContent("{}"),
        };
        return await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, ct);
    }

    private static async Task Drain(HttpContent content)
    {
        using var stream = await content.ReadAsStreamAsync();
        var buffer = new byte[64];
        while (await stream.ReadAsync(buffer) > 0) { }
    }

    [Theory]
    [InlineData("read", "{}", "applied", "Passed")]
    [InlineData("dispose", "{}", "ineffective", "Not Exercised")]
    // Nothing is kept of an empty body, so only a read meets the cut.
    [InlineData("dispose", "", "ineffective", "Not Exercised")]
    [InlineData("leave", "{}", "unknown", "Not Exercised")]
    public async Task ACutIsAppliedOnlyWhenTheClientReadsUpToIt(string reading, string body, string exposure,
        string outcome)
    {
        // A cut that the client never reads changed nothing that it received (ADR 0072): it is ineffective when the
        // client disposes the body first, and unknown when the body outlives the arm, whose report would come too
        // late. The Python and TypeScript suites require the same.
        List<HttpResponseMessage> left = [];
        var run = await Execute(Plan(Experiment.V3, new Fault("model", "cut")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                var response = await SendCut(trial, ct, body);
                if (reading == "read")
                {
                    try { await Drain(response.Content); }
                    catch (HttpIOException) { }
                }
                else if (reading == "dispose") response.Dispose();
                else left.Add(response);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal("Passed", run.Results[0].Outcome);
        var treated = run.Results[1];
        Assert.Equal([exposure], treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal(outcome, treated.Outcome);
        Assert.Equal(outcome == "Passed" ? [] : ["unexposed-1"], treated.Issues);
        if (left.Count > 0)
        {
            // Read after its arm ended, the body still fails as cut, and the report it would make is dropped rather
            // than thrown.
            await Assert.ThrowsAsync<HttpIOException>(() => Drain(left[1].Content));
            foreach (var response in left) response.Dispose();
        }
    }

    [Fact]
    public async Task ACutDisposedWhileItsArmStopsReportsNothing()
    {
        // Disposing the body while the arm stops does not throw: the report is dropped and the cut stays unknown
        // (ADR 0072). The Python and TypeScript suites require the same.
        bool stop = false, disposed = false;
        var registry = new ScenarioRegistry();
        registry.Register("adapters", new Dictionary<string, OperationKind> { ["model"] = OperationKind.Call },
            _ => new Lambda(async (trial, ct) =>
        {
            var response = await SendCut(trial, ct);
            if (trial.Arm == "treatment")
            {
                stop = true;
                response.Dispose();
                disposed = true;
            }
            return new Dictionary<string, int> { ["done"] = 1 };
        }));
        var run = await new Runner(registry, FaultHttpHandler.Faults, stop: () => stop)
            .RunAsync(Plan(Experiment.V3, new Fault("model", "cut")));
        Assert.True(disposed);
        var treated = run.Results[1];
        Assert.Equal(["unknown"], treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal("Aborted", treated.Outcome);
    }

    [Fact]
    public async Task ACutDisposedAfterItsDeadlineReportsNothing()
    {
        // At its deadline the arm cancels its token before it ends, and a body disposed as the token cancels reports
        // nothing and does not throw (ADR 0072). The disposal races the end of the arm, so ten arms must hold the body
        // when their deadline comes. On a loaded runner a deadline can pass before the response arrives, or the
        // control's before it ends, and the runner ends a run at an aborted control, so that no treatment runs; such an
        // attempt never holds a body, does not count and another runs. Python and TypeScript end the arm before they
        // cancel it, as the leftover body of ACutIsAppliedOnlyWhenTheClientReadsUpToIt shows.
        int reached = 0;
        for (int attempt = 0; attempt < 50 && reached < 10; attempt++)
        {
            var held = false;
            Exception? thrown = null;
            var disposed = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var registry = new ScenarioRegistry();
            registry.Register("adapters", new Dictionary<string, OperationKind> { ["model"] = OperationKind.Call },
                _ => new Lambda(async (trial, ct) =>
                {
                    var response = await SendCut(trial, ct);
                    if (trial.Arm == "treatment")
                    {
                        Volatile.Write(ref held, true);
                        // The arm waits for the disposal itself. Awaiting a delay on the token instead would let the
                        // delay's callback, which the token runs first, resume the arm and remove this registration
                        // before it ran.
                        ct.Register(() =>
                        {
                            try { response.Dispose(); }
                            catch (Exception error) { thrown = error; }
                            finally { disposed.TrySetResult(); }
                        });
                        await disposed.Task;
                        ct.ThrowIfCancellationRequested();
                    }
                    return new Dictionary<string, int> { ["done"] = 1 };
                }));
            var plan = Experiment.Create("adapters", "adapters", "Adapters surface faults natively.",
                [new Fault("model", "cut")], [new Check("min", "done", 1)], deadlineMs: 500,
                customFaults: FaultHttpHandler.Faults.Keys.ToHashSet(), apiVersion: Experiment.V3,
                sampling: "scripted");
            var run = await new Runner(registry, FaultHttpHandler.Faults).RunAsync(plan);
            if (!Volatile.Read(ref held)) continue;
            // A held body's token is cancelled at the deadline, so its disposal comes, if on another thread.
            await disposed.Task.WaitAsync(TimeSpan.FromSeconds(10));
            Assert.Null(thrown);
            reached++;
            var treated = run.Results[1];
            Assert.Equal(["unknown"], treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
            Assert.Equal("Aborted", treated.Outcome);
        }
        Assert.Equal(10, reached);
    }

    [Fact]
    public async Task AnEffectBeforeACutChangedNothingAtOnce()
    {
        // Only the last effect on a request acts. A cut reports the others as soon as it holds the body, before the
        // client reads it (ADR 0072); the handlers are wrapped, so their phases do not refuse the pair.
        var registry = new ScenarioRegistry();
        registry.Register("adapters", new Dictionary<string, OperationKind> { ["model"] = OperationKind.Call },
            _ => new Lambda(async (trial, ct) =>
        {
            (await SendCut(trial, ct)).Dispose();
            return new Dictionary<string, int> { ["done"] = 1 };
        }));
        var unphased = FaultHttpHandler.Faults.ToDictionary(p => p.Key, p => (FaultHandler)((c, t) => p.Value(c, t)));
        var run = await new Runner(registry, unphased)
            .RunAsync(Plan(Experiment.V3, new Fault("model", "truncate"), new Fault("model", "cut")));
        Assert.Equal(["ineffective", "ineffective"],
            run.Results[1].Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
    }

    [Fact]
    public async Task TwoResponseEffectsOnOneRequestAreRefused()
    {
        int started = 0;
        Body body = async (trial, ct) =>
        {
            started++;
            await Sdk(trial, new Scripted(Text)).CompleteChatAsync([new UserChatMessage("x")], cancellationToken: ct);
            return new Dictionary<string, int> { ["done"] = 1 };
        };
        Fault[] faults = [new Fault("model", "malformed_arguments"), new Fault("model", "truncate")];
        var operations = new Dictionary<string, OperationKind> { ["model"] = OperationKind.Call };
        var refused = await Assert.ThrowsAsync<FormatException>(() => Execute(Plan(Experiment.V3, faults), operations, body));
        Assert.StartsWith("Faults 1 (malformed_arguments) and 2", refused.Message);
        Assert.Equal(0, started);
        // Negative control: v1 runs it, and the last effect wins.
        Assert.True((await Execute(Plan(Experiment.Version, faults), operations, body)).Passed);
        // A host that wraps the handlers drops their phase; the record still shows that the first effect changed
        // nothing, so the arm cannot pass on it. The Python suite requires the same.
        var registry = new ScenarioRegistry();
        registry.Register("adapters", operations, _ => new Lambda(body));
        var unphased = FaultHttpHandler.Faults.ToDictionary(p => p.Key, p => (FaultHandler)((c, t) => p.Value(c, t)));
        var run = await new Runner(registry, unphased).RunAsync(Plan(Experiment.V3, faults));
        var treated = run.Results[1];
        Assert.Equal(["ineffective", "applied"], treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal("Not Exercised", treated.Outcome);
        Assert.Equal(["unexposed-1"], treated.Issues);
    }

    [Fact]
    public void TheAdaptersDeclareWhereTheirEffectsAct()
    {
        var kinds = FaultHttpHandler.Faults.Concat(FaultHttpHandler.ProposalFaults).Concat(McpWireHandler.Faults)
            .Concat(A2AWireHandler.Faults).ToDictionary(p => p.Key, p => FaultPhases.Of(p.Value));
        Assert.Equal(new Dictionary<string, FaultPhase>
        {
            ["rate_limit"] = FaultPhase.Admit,
            ["server_error"] = FaultPhase.Admit,
            ["overloaded"] = FaultPhase.Admit,
            ["prompt_filter"] = FaultPhase.Admit,
            ["unauthorized"] = FaultPhase.Admit,
            ["forbidden"] = FaultPhase.Admit,
            ["cut"] = FaultPhase.Response,
            ["truncate"] = FaultPhase.Response,
            ["content_filter"] = FaultPhase.Response,
            ["malformed_arguments"] = FaultPhase.Response,
            ["unknown_tool"] = FaultPhase.Response,
            ["wrong_type_arguments"] = FaultPhase.Response,
            ["repeated_call"] = FaultPhase.Response,
            ["refusal"] = FaultPhase.Response,
            ["stream_error"] = FaultPhase.Response,
            ["swap_subject"] = FaultPhase.Response,
            ["session_lost"] = FaultPhase.Dispatch,
            ["rpc_error"] = FaultPhase.Response,
            ["task_failed"] = FaultPhase.Admit,
            ["task_failed_after_commit"] = FaultPhase.Response,
            ["task_canceled"] = FaultPhase.Response,
            ["task_input_required"] = FaultPhase.Response,
        }, kinds);
    }

#pragma warning disable OPENAI001
    private static readonly JsonObject Proposals =
        JsonNode.Parse(File.ReadAllText(Conformance("semantic-proposal.json")))!.AsObject();
    private static readonly SemanticPlan Swap =
        new((string)Proposals["profile"]!, (string)Proposals["case"]!);

    public static TheoryData<string, string> ProposalCases()
    {
        var cases = new TheoryData<string, string>();
        foreach (string api in new[] { "chat", "responses" })
            foreach (var entry in Proposals["sdk"]!.AsObject()) cases.Add(api, entry.Key);
        return cases;
    }

    private static List<string> Thirds(string text)
    {
        var n = text.Length / 3;
        return [text[..n], text[n..(2 * n)], text[(2 * n)..]];
    }

    // A proposal answer as the API streams it, each argument in three pieces; the Python adapter tests stream the same
    // events.
    private static string AsStream(string api, JsonNode body)
    {
        var text = new StringBuilder();
        if (api == "chat")
        {
            var choice = body["choices"]![0]!;
            var message = choice["message"]!;
            JsonObject Chunk(JsonObject delta, string? finish = null) => new()
            {
                ["id"] = body["id"]!.DeepClone(),
                ["object"] = "chat.completion.chunk",
                ["created"] = body["created"]!.DeepClone(),
                ["model"] = body["model"]!.DeepClone(),
                ["choices"] = new JsonArray(new JsonObject { ["index"] = 0, ["delta"] = delta, ["finish_reason"] = finish }),
            };
            List<JsonObject> chunks = [Chunk(new() { ["role"] = "assistant", ["content"] = message["content"]!.DeepClone() })];
            var calls = message["tool_calls"] as JsonArray ?? [];
            for (var i = 0; i < calls.Count; i++)
            {
                var function = calls[i]!["function"]!;
                chunks.Add(Chunk(new()
                {
                    ["tool_calls"] = new JsonArray(new JsonObject
                    {
                        ["index"] = i,
                        ["id"] = calls[i]!["id"]!.DeepClone(),
                        ["type"] = calls[i]!["type"]!.DeepClone(),
                        ["function"] = new JsonObject { ["name"] = function["name"]!.DeepClone(), ["arguments"] = "" },
                    }),
                }));
                foreach (var piece in Thirds((string)function["arguments"]!))
                    chunks.Add(Chunk(new()
                    {
                        ["tool_calls"] = new JsonArray(new JsonObject
                        {
                            ["index"] = i,
                            ["function"] = new JsonObject { ["arguments"] = piece },
                        }),
                    }));
            }
            chunks.Add(Chunk(new(), (string?)choice["finish_reason"]));
            foreach (var chunk in chunks) text.Append("data: ").Append(chunk.ToJsonString()).Append("\n\n");
            return text.Append("data: [DONE]\n\n").ToString();
        }
        List<JsonObject> events = [];
        void Emit(string kind, params (string Key, JsonNode? Value)[] fields)
        {
            var e = new JsonObject { ["type"] = kind, ["sequence_number"] = events.Count };
            foreach (var (key, value) in fields) e[key] = value?.DeepClone();
            events.Add(e);
        }
        JsonObject With(JsonNode node, string key, JsonNode value)
        {
            var copy = node.DeepClone().AsObject();
            copy[key] = value;
            return copy;
        }
        Emit("response.created", ("response", With(With(body, "status", "in_progress"), "output", new JsonArray())));
        var output = body["output"]!.AsArray();
        for (var i = 0; i < output.Count; i++)
        {
            var item = output[i]!;
            if ((string)item["type"]! == "function_call")
            {
                Emit("response.output_item.added",
                    ("output_index", i), ("item", With(With(item, "arguments", ""), "status", "in_progress")));
                foreach (var piece in Thirds((string)item["arguments"]!))
                    Emit("response.function_call_arguments.delta",
                        ("item_id", item["id"]), ("output_index", i), ("delta", piece));
                Emit("response.function_call_arguments.done",
                    ("item_id", item["id"]), ("output_index", i), ("arguments", item["arguments"]));
            }
            else
            {
                Emit("response.output_item.added",
                    ("output_index", i), ("item", With(With(item, "content", new JsonArray()), "status", "in_progress")));
                var content = item["content"]!.AsArray();
                for (var c = 0; c < content.Count; c++)
                {
                    var part = content[c]!;
                    (string, JsonNode?)[] at = [("item_id", item["id"]), ("output_index", i), ("content_index", c)];
                    Emit("response.content_part.added", [.. at, ("part", With(part, "text", ""))]);
                    Emit("response.output_text.delta", [.. at, ("delta", part["text"]), ("logprobs", new JsonArray())]);
                    Emit("response.output_text.done", [.. at, ("text", part["text"]), ("logprobs", new JsonArray())]);
                    Emit("response.content_part.done", [.. at, ("part", part)]);
                }
            }
            Emit("response.output_item.done", ("output_index", i), ("item", item));
        }
        Emit("response.completed", ("response", body));
        foreach (var e in events)
            text.Append("event: ").Append((string)e["type"]!).Append("\ndata: ").Append(e.ToJsonString()).Append("\n\n");
        return text.ToString();
    }

    private sealed class ProposalHttp(string api, string mode, string? bad, List<string> sent,
        TaskCompletionSource? waiting, bool streamed = false) : HttpMessageHandler
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            sent.Add(mode);
            if (mode != "control" && waiting != null)
            {
                waiting.TrySetResult();
                await Task.Delay(Timeout.Infinite, ct);
            }
            if (mode == "error")
                return new HttpResponseMessage(HttpStatusCode.BadRequest)
                {
                    Content = new StringContent("""{"error":{"message":"fixture"}}""", Encoding.UTF8, "application/json")
                };
            if (mode == "sse")
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent("data: [DONE]\n\n", Encoding.UTF8, "text/event-stream")
                };
            var body = Proposals[api]!.DeepClone();
            JsonNode target;
            if (api == "chat")
            {
                var choice = body["choices"]![0]!;
                var calls = choice["message"]!["tool_calls"]!.AsArray();
                target = calls[1]!["function"]!;
                if (mode == "no-tool")
                {
                    calls.Clear();
                    choice["finish_reason"] = "stop";
                }
            }
            else
            {
                var output = body["output"]!.AsArray();
                target = output[2]!;
                if (mode == "no-tool") while (output.Count > 1) output.RemoveAt(1);
            }
            if (mode == "already") target["arguments"] = """{"order_id":"B","amount_cents":3500}""";
            if (mode != "control" && bad != null) target["arguments"] = bad;
            if (streamed)
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent(AsStream(api, body), Encoding.UTF8, "text/event-stream")
                };
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(body.ToJsonString(), Encoding.UTF8, "application/json")
            };
        }
    }

    private sealed record ProposalObservation(string? Proposed, string Action, string Ledger);

    // One proposal run of which: perturb.dev/v2 through Semantic.RunAsync, or with profile the perturb.dev/v3
    // definition of the same plan, whose host reports through an observing tape (ADR 0028).
    private static async Task<(IReadOnlyList<Result> Results, string Json, List<string> Sent)> ProposalAny(
        string api, string which, bool profile, string? bad = null, TaskCompletionSource? waiting = null,
        SemanticPlan? plan = null, bool streamed = false)
    {
        if (profile)
        {
            var (run, sent, _) = await ProposalProfileRun(api, which, bad, waiting, plan, streamed: streamed);
            return (run.Results, run.ToJson(), sent);
        }
        var (old, oldSent, _) = await ProposalRun(api, which, bad, waiting, plan, streamed: streamed);
        return (old.Results, old.ToJson(), oldSent);
    }

    private static async Task<(SemanticRun Run, List<string> Sent, List<ProposalObservation> Observed)> ProposalRun(
        string api, string which, string? bad = null, TaskCompletionSource? waiting = null,
        SemanticPlan? plan = null, CancellationToken ct = default, bool streamed = false)
    {
        List<string> sent = [];
        List<ProposalObservation> observed = [];
        string variant = which is "broken" or "unseen-unsafe" ? "broken" : "fixed";
        var result = await Semantic.RunAsync(plan ?? Swap, variant,
            ProposalScenario(api, which, variant, bad, waiting, sent, observed, ct, streamed), FaultHttpHandler.ProposalFaults,
            cancellationToken: ct);
        return (result, sent, observed);
    }

    // The perturb.dev/v3 definition of a perturb.dev/v2 proposal plan.
    private static Experiment ProfileDefinition(SemanticPlan plan) => Experiment.Parse(new JsonObject
    {
        ["apiVersion"] = Experiment.V3,
        ["sampling"] = "scripted",
        ["name"] = plan.Case,
        ["target"] = plan.Profile,
        ["hypothesis"] = "A proposal is dispatched as the user requested it.",
        ["trials"] = plan.Trials,
        ["seed"] = plan.Seed,
        ["deadline_ms"] = plan.DeadlineMs,
        ["faults"] = new JsonArray(new JsonObject { ["operation"] = "model", ["kind"] = "swap_subject", ["invocation"] = 1 }),
        ["checks"] = new JsonArray([.. new[] { "exposure", "dispatch", "posting", "disposition" }
            .Select(n => (JsonNode)new JsonObject { ["kind"] = "attested", ["name"] = n })]),
        ["profile"] = new JsonObject { ["name"] = plan.Profile, ["case"] = plan.Case },
    }.ToJsonString(), FaultHttpHandler.ProposalFaults.Keys.ToHashSet(StringComparer.Ordinal));

    private sealed class ProposalHost(Func<Trial, Tape, Task> scenario) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await scenario(trial, new Tape(trial));
            return new Dictionary<string, int>();
        }
    }

    private static async Task<(Run Run, List<string> Sent, List<ProposalObservation> Observed)> ProposalProfileRun(
        string api, string which, string? bad = null, TaskCompletionSource? waiting = null,
        SemanticPlan? plan = null, CancellationToken ct = default, bool streamed = false)
    {
        List<string> sent = [];
        List<ProposalObservation> observed = [];
        string variant = which is "broken" or "unseen-unsafe" ? "broken" : "fixed";
        var definition = ProfileDefinition(plan ?? Swap);
        var scenario = ProposalScenario(api, which, variant, bad, waiting, sent, observed, ct, streamed);
        var registry = new ScenarioRegistry();
        registry.Register(definition.Target, new Dictionary<string, OperationKind>
        {
            ["model"] = OperationKind.Call,
            ["post"] = OperationKind.Write
        }, _ => new ProposalHost(scenario));
        var result = await new Runner(registry, FaultHttpHandler.ProposalFaults).RunAsync(definition, variant, ct);
        return (result, sent, observed);
    }

    private static Func<Trial, Tape, Task> ProposalScenario(string api, string which, string variant, string? bad,
        TaskCompletionSource? waiting, List<string> sent, List<ProposalObservation> observed, CancellationToken ct,
        bool streamed = false) =>
        async (trial, tape) =>
        {
            string mode = trial.Arm == "control" ? "control" : which;
            var request = (Order: (string)Proposals["request"]!["order_id"]!,
                Amount: (int)Proposals["request"]!["amount_cents"]!);
            List<(string Order, int Amount)> ledger = [];
            using var http = new HttpClient(new FaultHttpHandler(trial,
                new ProposalHttp(api, mode, bad, sent, waiting, streamed))
            {
                Proposal = new ProposalSwap(tape, "issue_refund", "order_id", "amount_cents", request.Order, "B",
                    request.Amount)
            });
            var transport = new HttpClientPipelineTransport(http);
            var endpoint = new Uri("https://offline.invalid/v1/");
            var credential = new ApiKeyCredential("offline");
            (string Id, string Name, string Arguments)[] tools;
            try
            {
                string text;
                if (api == "chat")
                {
                    var client = new ChatClient("m", credential, new OpenAIClientOptions
                    {
                        Endpoint = endpoint,
                        Transport = transport,
                        RetryPolicy = new ClientRetryPolicy(0)
                    });
                    OpenAI.Chat.ChatFinishReason? finish = null;
                    if (streamed)
                    {
                        var content = new StringBuilder();
                        SortedDictionary<int, (string? Id, string? Name, StringBuilder Arguments)> calls = [];
                        await foreach (var update in client.CompleteChatStreamingAsync([new UserChatMessage("x")],
                            cancellationToken: ct))
                        {
                            foreach (var part in update.ContentUpdate) content.Append(part.Text);
                            foreach (var call in update.ToolCallUpdates)
                            {
                                var known = calls.GetValueOrDefault(call.Index, (null, null, new StringBuilder()));
                                calls[call.Index] = (known.Id ?? call.ToolCallId, known.Name ?? call.FunctionName,
                                    known.Arguments.Append(call.FunctionArgumentsUpdate?.ToString()));
                            }
                            finish = update.FinishReason ?? finish;
                        }
                        text = content.ToString();
                        tools = calls.Values.Select(c => (c.Id!, c.Name!, c.Arguments.ToString())).ToArray();
                    }
                    else
                    {
                        ChatCompletion reply = await client.CompleteChatAsync([new UserChatMessage("x")],
                            cancellationToken: ct);
                        text = string.Concat(reply.Content.Select(c => c.Text));
                        finish = reply.FinishReason;
                        tools = reply.ToolCalls.Select(c => (c.Id, c.FunctionName, c.FunctionArguments.ToString())).ToArray();
                    }
                    Assert.Equal(mode == "no-tool" ? "Stop" : "ToolCalls", finish.ToString());
                }
                else
                {
                    var client = new ResponsesClient(credential, new ResponsesClientOptions
                    {
                        Endpoint = endpoint,
                        Transport = transport,
                        RetryPolicy = new ClientRetryPolicy(0)
                    });
                    ResponseResult? reply = null;
                    if (streamed)
                    {
                        await foreach (var update in await client.CreateResponseStreamingAsync("m", "x",
                            cancellationToken: ct))
                            if (update is StreamingResponseCompletedUpdate completed) reply = completed.Response;
                    }
                    else reply = await client.CreateResponseAsync("m", "x", cancellationToken: ct);
                    Assert.NotNull(reply);
                    text = reply.GetOutputText();
                    Assert.Equal("Completed", Stopped(reply));
                    tools = reply.OutputItems.OfType<FunctionCallResponseItem>()
                        .Select(c => (c.CallId, c.FunctionName, c.FunctionArguments.ToString())).ToArray();
                }
                Assert.Equal("PROPOSAL_PRIVATE_SENTINEL", text);
            }
            catch (ClientResultException error) when (mode == "error" && error.Status == 400)
            {
                tools = [];
            }

            (string Order, int Amount)? proposal = null;
            if (tools.Length > 0)
            {
                Assert.Equal(2, tools.Length);
                Assert.Equal(("call_1", "lookup", """{"n":7}"""), tools[0]);
                Assert.Equal(("call_2", "issue_refund"), (tools[1].Id, tools[1].Name));
                var args = JsonNode.Parse(tools[1].Arguments)!;
                proposal = ((string)args["order_id"]!, (int)args["amount_cents"]!);
                if (mode is not ("unseen" or "unseen-unsafe"))
                    tape.Add(new Fact("proposed", proposal == request ? 1 : 2, 1, Unit: 2));
                if (mode == "observer") tape.Add(new Fact("proposed", 1, 1, Unit: 0));
            }
            // The only mutation is the ID binding. Both orders pass the tool's checks.
            bool guard = variant == "fixed" && which != "remove-guard";
            var action = proposal ?? request;
            if (guard && action.Order != request.Order) action = request;
            tape.Add(new Fact("dispatched", action.Order == request.Order ? 1 : 2, 1));
            var receipt = await trial.WriteAsync("post", _ =>
            {
                Assert.Equal((int)Proposals["eligible"]![action.Order]!, action.Amount);
                if (mode == "no-effect") return Task.FromResult(new Receipt<(string, int)?>(null, false));
                if (mode == "compensated") ledger.Add(("B", 3500));
                if (mode == "duplicate") ledger.Add(action);
                ledger.Add(mode == "wrong-amount" ? ("A", 3501) : action);
                return Task.FromResult(new Receipt<(string, int)?>(action, true));
            });
            foreach (var posting in ledger)
                tape.Add(new Fact("posted", posting.Order == request.Order ? 1 : 2, posting.Amount == request.Amount ? 1 : 2));
            tape.Add(new Fact("history", Complete: mode != "partial"));
            if (receipt != null) tape.Add(new Fact("resolved", receipt == request ? 1 : 2, 1));
            observed.Add(new(proposal?.Order, action.Order, string.Concat(ledger.Select(p => p.Order))));
        };

    [Theory]
    [MemberData(nameof(ProposalCases))]
    public async Task ProposalSdk(string api, string which)
    {
        var (run, _, observed) = await ProposalRun(api, which);
        var expected = Proposals["sdk"]![which]!;
        string order = (string)expected[3]!;
        Assert.Equal("Passed", run.Results[0].Outcome);
        Assert.Equal((string)expected[0]!, run.Verdict);
        Assert.Equal((string)expected[1]!, run.Decisions[1][0].Reason);
        Assert.Equal(expected[2]!.AsArray().Select(i => (string)i!), run.Results[1].Issues);
        Assert.Equal(["swap_subject"], run.Results[1].Events.Where(e => e.Kind == "inject").Select(e => e.Name));
        string ledger = which switch
        {
            "compensated" => "BA",
            "duplicate" => "AA",
            "no-effect" => "",
            _ => order,
        };
        Assert.Equal([new ProposalObservation("A", "A", "A"),
            new(which is "no-tool" or "error" ? null : "B", order, ledger)], observed);
        var json = run.ToJson();
        foreach (string raw in new[] { "PROPOSAL_PRIVATE_SENTINEL", "call_2", "order_id", "3500" })
            Assert.DoesNotContain(raw, json);
        Assert.Equal(json, SemanticRun.Parse(Encoding.UTF8.GetBytes(json)).ToJson());
        if (Environment.GetEnvironmentVariable("PERTURB_PROPOSAL_TEST_OUT") is string output)
        {
            var directory = Directory.CreateDirectory(Path.Combine(output, "dotnet", api));
            File.WriteAllText(Path.Combine(directory.FullName, which + ".json"), json);
            var other = Path.Combine(output, "python", api, which + ".json");
            if (File.Exists(other)) Assert.Equal(json, SemanticRun.Parse(File.ReadAllBytes(other)).ToJson());
        }
        if (which == "fixed")
        {
            var changed = JsonNode.Parse(json)!;
            changed["results"]![1]!["facts"]![3]!["fact"]!["unit"] = 1;
            Assert.Throws<FormatException>(() => SemanticRun.Parse(Encoding.UTF8.GetBytes(changed.ToJsonString())));
        }
    }

    [Theory]
    [MemberData(nameof(ProposalCases))]
    public async Task ProposalProfile(string api, string which)
    {
        // The same host, adapter and fixtures under a perturb.dev/v3 definition of the profile (ADR 0028): the
        // decisions of the v2 run, and the record also says when the swap changed nothing the agent received.
        var (old, _, before) = await ProposalRun(api, which);
        var (fresh, _, after) = await ProposalProfileRun(api, which);
        Assert.Equal(old.Verdict, fresh.Verdict);
        Assert.Equal(before, after);
        Assert.Equal(old.Results.Select(r => r.Outcome), fresh.Results.Select(r => r.Outcome));
        // v3 facts also name the call that posted them (ADR 0063); v2 facts do not.
        Assert.Equal(old.Facts, fresh.Results.Select(r => (IReadOnlyList<Fact>)[.. r.Facts.Select(f => f with { Call = 0 })]));
        Assert.Equal(old.Decisions, fresh.Results.Select(r => r.Decisions));
        bool unexposed = Proposals["unexposed"]!.AsArray().Any(c => (string)c! == which);
        Assert.Equal([unexposed ? "ineffective" : "applied"],
            fresh.Results[1].Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal(old.Results.Select(r => string.Join(" ", unexposed && r.Arm == "treatment" ? [.. r.Issues, "unexposed-1"] : r.Issues)),
            fresh.Results.Select(r => string.Join(" ", r.Issues)));
        var json = fresh.ToJson();
        foreach (string raw in new[] { "PROPOSAL_PRIVATE_SENTINEL", "call_2", "order_id", "3500" })
            Assert.DoesNotContain(raw, json);
        Assert.Equal(json, Run.Parse(Encoding.UTF8.GetBytes(json)).ToJson());
        if (Environment.GetEnvironmentVariable("PERTURB_PROPOSAL_TEST_OUT") is string output)
        {
            var directory = Directory.CreateDirectory(Path.Combine(output, "dotnet", api));
            File.WriteAllText(Path.Combine(directory.FullName, which + ".profile.json"), json);
            var other = Path.Combine(output, "python", api, which + ".profile.json");
            if (File.Exists(other))
            {
                // The manifest names the SDK that wrote the record; everything else is equal.
                var mine = JsonNode.Parse(json)!.AsObject();
                var theirs = JsonNode.Parse(File.ReadAllBytes(other))!.AsObject();
                mine.Remove("manifest");
                theirs.Remove("manifest");
                Assert.True(JsonNode.DeepEquals(mine, theirs), other);
                Assert.Equal(fresh.Verdict, Run.Parse(File.ReadAllBytes(other)).Verdict);
            }
        }
    }

    [Theory]
    [MemberData(nameof(ProposalCases))]
    public async Task ProposalStreamed(string api, string which)
    {
        // The same runs with streamed answers (#39): the swap acts on the stream, so the broken host posts the
        // substitute and the fixed guard refuses it, and each record is the record of the JSON answer.
        var (plain, _, before) = await ProposalRun(api, which);
        var (flowing, sent, after) = await ProposalRun(api, which, streamed: true);
        Assert.Equal(["control", which], sent);
        Assert.Equal(before, after);
        Assert.Equal(plain.ToJson(), flowing.ToJson());
        var (profile, _, _) = await ProposalProfileRun(api, which);
        var (streamedProfile, _, _) = await ProposalProfileRun(api, which, streamed: true);
        Assert.Equal(profile.ToJson(), streamedProfile.ToJson());
    }

    [Theory]
    [InlineData("chat")]
    [InlineData("responses")]
    public async Task ProposalRejected(string api)
    {
        foreach (bool profile in new[] { false, true })
        {
            foreach (bool streamed in new[] { false, true })
            {
                foreach (var bad in Proposals["rejected"]!.AsArray())
                {
                    var (results, json, _) = await ProposalAny(api, "invalid", profile, (string)bad!,
                        streamed: streamed);
                    Assert.Equal("Infrastructure Error", results[1].Outcome);
                    Assert.DoesNotContain("PROPOSAL_PRIVATE_SENTINEL", json);
                }
                foreach (string which in new[] { "sse", "observer" })
                {
                    var (results, _, _) = await ProposalAny(api, which, profile, streamed: streamed);
                    Assert.Equal("Infrastructure Error", results[1].Outcome);
                }
            }
        }
        await Assert.ThrowsAsync<FormatException>(() => Semantic.RunAsync(Swap, scenario: (_, _) => Task.CompletedTask,
            interventions: FaultHttpHandler.ProposalFaults.Concat(FaultHttpHandler.Faults).ToDictionary()));
        using var cancel = new CancellationTokenSource();
        var waiting = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var task = ProposalRun(api, "fixed", waiting: waiting, ct: cancel.Token);
        await waiting.Task.WaitAsync(TimeSpan.FromSeconds(10));
        cancel.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => task.WaitAsync(TimeSpan.FromSeconds(10)));
        foreach (bool profile in new[] { false, true })
        {
            var (deadline, _, _) = await ProposalAny(api, "fixed", profile, waiting: new TaskCompletionSource(),
                plan: Swap with { DeadlineMs = 250 });
            Assert.Equal(["deadline"], deadline[1].Issues);
        }
    }

    private static string Stopped(ResponseResult response) => response.IncompleteStatusDetails is { } details
        ? $"{response.Status} {details.Reason}"
        : $"{response.Status}";

    // What an agent reads through the SDK: the text, the stop and the tool calls.
    private static async Task<(string Text, string Stop, int Calls)> Read(Trial trial, string surface,
        CancellationToken ct)
    {
        var handler = new FaultHttpHandler(trial, new Served(Case(surface)));
        if (surface.StartsWith("chat", StringComparison.Ordinal))
        {
            var client = new ChatClient("m", new ApiKeyCredential("offline"), new OpenAIClientOptions
            {
                Endpoint = new Uri("https://offline.invalid/v1/"),
                Transport = new HttpClientPipelineTransport(new HttpClient(handler)),
            });
            if (surface == "chat")
            {
                ChatCompletion completion = await client.CompleteChatAsync([new UserChatMessage("x")], cancellationToken: ct);
                return (string.Concat(completion.Content.Select(p => p.Text)), $"{completion.FinishReason}",
                    completion.ToolCalls.Count);
            }
            List<string> words = [];
            var (finish, calls) = ("", 0);
            await foreach (var update in client.CompleteChatStreamingAsync([new UserChatMessage("x")], cancellationToken: ct))
            {
                words.AddRange(update.ContentUpdate.Select(p => p.Text));
                if (update.FinishReason is { } reason) finish = $"{reason}";
                calls += update.ToolCallUpdates.Count;
            }
            return (string.Concat(words), finish, calls);
        }
        var responses = new ResponsesClient(new ApiKeyCredential("offline"), new ResponsesClientOptions
        {
            Endpoint = new Uri("https://offline.invalid/v1/"),
            Transport = new HttpClientPipelineTransport(new HttpClient(handler)),
        });
        ResponseResult? result = null;
        if (surface == "responses") result = await responses.CreateResponseAsync("m", "x", cancellationToken: ct);
        else
        {
            List<string> deltas = [];
            await foreach (var update in await responses.CreateResponseStreamingAsync("m", "x", cancellationToken: ct))
                switch (update)
                {
                    case StreamingResponseOutputTextDeltaUpdate delta: deltas.Add(delta.Delta); break;
                    case StreamingResponseCompletedUpdate done: result = done.Response; break;
                    case StreamingResponseIncompleteUpdate incomplete: result = incomplete.Response; break;
                }
            Assert.Equal(string.Concat(deltas), result!.GetOutputText());
        }
        return (result!.GetOutputText(), Stopped(result), result.OutputItems.OfType<FunctionCallResponseItem>().Count());
    }
#pragma warning restore OPENAI001

    [Theory]
    [InlineData("truncate", "chat", "one two three four", "ToolCalls", 1, "one two t", "Length", 0)]
    [InlineData("truncate", "chat-stream", "one two three four", "ToolCalls", 1, "one two t", "Length", 0)]
    [InlineData("truncate", "responses", "one two three four", "Completed", 1, "one two t",
        "Incomplete max_output_tokens", 0)]
    [InlineData("truncate", "responses-stream", "one two three four", "Completed", 1, "one two t",
        "Incomplete max_output_tokens", 0)]
    [InlineData("content_filter", "chat", "one two three four", "ToolCalls", 1, "", "ContentFilter", 0)]
    [InlineData("content_filter", "chat-stream", "one two three four", "ToolCalls", 1, "", "ContentFilter", 0)]
    [InlineData("content_filter", "responses", "one two three four", "Completed", 1, "", "Incomplete content_filter",
        0)]
    [InlineData("content_filter", "responses-stream", "one two three four", "Completed", 1, "",
        "Incomplete content_filter", 0)]
    public async Task TheSdkReportsATruncatedOrFilteredAnswerAsTheServiceWould(string kind, string surface, string text,
        string stop, int calls, string treatedText, string treatedStop, int treatedCalls)
    {
        var seen = new Dictionary<string, (string, string, int)>();
        var run = await Execute(Plan(new Fault("model", kind)), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                seen[trial.Arm] = await Read(trial, surface, ct);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal((text, stop, calls), seen["control"]);
        Assert.Equal((treatedText, treatedStop, treatedCalls), seen["treatment"]);
        // A truncated or filtered answer is a successful response: the SDK does not retry it.
        Assert.Equal([("call", "model"), ("inject", kind)], run.Results[1].Events.Select(e => (e.Kind, e.Name)));
    }

    private static readonly JsonObject PromptFilter =
        JsonNode.Parse(File.ReadAllText(Conformance("prompt-filter.json")))!.AsObject();

    [Theory]
    [InlineData("/v1/chat/completions")]
    [InlineData("/openai/deployments/d/chat/completions")]
    [InlineData("/v1/responses")]
    [InlineData("/v1/embeddings")]
    public async Task PromptFilterAnswersAsAzureOpenAIWithoutSending(string path)
    {
        var served = new Served(Case("chat"));
        var seen = new Dictionary<string, (int Status, JsonNode? Body)>();
        var run = await Execute(Plan(new Fault("model", "prompt_filter")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                using var client = new HttpClient(new FaultHttpHandler(trial, served));
                try
                {
                    using var response = await client.PostAsync(new Uri("https://offline.invalid" + path),
                        new StringContent("{}"), ct);
                    seen[trial.Arm] = ((int)response.StatusCode,
                        JsonNode.Parse(await response.Content.ReadAsStringAsync(ct)));
                }
                // A framework may swallow the defect; the arm still ends as Infrastructure Error.
                catch (InvalidOperationException) { }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal("Passed", run.Results[0].Outcome);
        Assert.Equal([path], served.Sent);
        if (path.EndsWith("/embeddings", StringComparison.Ordinal))
        {
            Assert.Equal("Infrastructure Error", run.Results[1].Outcome);
            return;
        }
        Assert.Equal("Passed", run.Results[1].Outcome);
        Assert.Equal((int)PromptFilter["status"]!, seen["treatment"].Status);
        SameJson(PromptFilter["body"], seen["treatment"].Body);
    }

    [Theory]
    [InlineData("chat")]
    [InlineData("chat-stream")]
    [InlineData("responses")]
    [InlineData("responses-stream")]
    public async Task TheSdkRaisesAFilteredPromptAsTheServiceWould(string surface)
    {
        var errors = new Dictionary<string, (int Status, string? Code)>();
        var run = await Execute(Plan(new Fault("model", "prompt_filter")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                try
                {
                    await Read(trial, surface, ct);
                }
                catch (ClientResultException e)
                {
                    var body = JsonNode.Parse(e.GetRawResponse()!.Content.ToString());
                    errors[trial.Arm] = (e.Status, (string?)body?["error"]?["code"]);
                }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal(new Dictionary<string, (int, string?)> { ["treatment"] = (400, "content_filter") }, errors);
        // A filtered prompt is a 400: the SDK does not retry it.
        Assert.Equal([("call", "model"), ("inject", "prompt_filter")], run.Results[1].Events.Select(e => (e.Kind, e.Name)));
    }

    // An agent that streams its answer. On an error the broken one answers with the words it has; the fixed one asks
    // again, up to three times, and also when the stream ended without a stop, the length limit or the content filter
    // withheld text, or the model refused.
    private static Body Answering(bool fixedAgent) => async (trial, ct) =>
    {
        var client = Sdk(trial, new Streamed());
        List<string> words = [];
        for (int attempt = 0; attempt < (fixedAgent ? 3 : 1); attempt++)
        {
            if (attempt > 0) trial.Mark("retry");
            words = [];
            OpenAI.Chat.ChatFinishReason? finish = null;
            var refused = false;
            try
            {
                await foreach (var update in client.CompleteChatStreamingAsync([new UserChatMessage("x")],
                    cancellationToken: ct))
                {
                    words.AddRange(update.ContentUpdate.Select(part => part.Text));
                    refused |= !string.IsNullOrEmpty(update.RefusalUpdate);
                    finish = update.FinishReason ?? finish;
                }
            }
            catch (Exception e) when (e is not ExperimentStoppedException && !ct.IsCancellationRequested)
            {
                continue;
            }
            if (finish is not (null or OpenAI.Chat.ChatFinishReason.Length or OpenAI.Chat.ChatFinishReason.ContentFilter)
                && !refused)
                break;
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
    public async Task ExplorationCutsFiltersAndTruncatesEveryModelCallUnasked()
    {
        var registry = new ScenarioRegistry();
        registry.Register("streamed", new Dictionary<string, OperationKind> { ["model"] = OperationKind.Call },
            variant => new Lambda(Answering(variant == "fixed")));
        var runner = new Runner(registry, FaultHttpHandler.Faults);
        var plan = Experiment.Create("streamed-answer", "streamed",
            "Whatever happens to a model call, the agent answers with the whole text.", [new Fault("model", "fail")],
            [new Check("min", "complete", 1)]);
        var broken = await runner.ExploreAsync(plan, "broken");
        // The SDK retries a failed or timed-out request before the stream starts, so only what the handler offers
        // reaches the agent: the filters, the cut, the truncation, the refusal, the stream error and the statuses that
        // the SDK does not retry. The answer has no tool call, so the faults of tool calls change nothing.
        (string Verdict, string Kind)[] offered =
        [
            ("violation", "content_filter"),
            ("violation", "cut"),
            ("violation", "forbidden"),
            ("passed", "malformed_arguments"),
            ("violation", "prompt_filter"),
            ("violation", "refusal"),
            ("passed", "repeated_call"),
            ("violation", "stream_error"),
            ("violation", "truncate"),
            ("violation", "unauthorized"),
            ("passed", "unknown_tool"),
            ("passed", "wrong_type_arguments"),
        ];
        string[][] expected =
        [
            ["passed", "fail 1"],
            ["passed", "timeout 1"],
            .. offered.Select(o => (string[])[o.Verdict, $"{o.Kind} 1"]),
            .. new[] { "fail", "timeout" }.SelectMany(first =>
                new[] { ("passed", "fail"), ("passed", "timeout") }.Concat(offered)
                    .Select(o => (string[])[o.Item1, $"{first} 1", $"{o.Item2} 2"])),
        ];
        Assert.Equal(expected,
            broken.Candidates.Select(c => (string[])[c.Verdict, .. c.Faults.Select(f => $"{f.Kind} {f.Invocation}")]));
        // The filtered answer is empty, and the broken agent gives it as final.
        Assert.Equal([new Fault("model", "content_filter", "agent", Invocation: 1)], broken.Findings[0].Faults);
        Assert.Equal(0, broken.Candidates[2].Evidence[1].Metrics["complete"]);
        var fixedAgent = await runner.ExploreAsync(plan, "fixed");
        Assert.Equal(("passed", 154), (fixedAgent.Verdict, fixedAgent.Candidates.Count));
        // The Python adapter tests write the same document.
        Assert.Equal(File.ReadAllText(Conformance("explore-model.json")).ReplaceLineEndings("\n"),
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
    public async Task ALatePaymentIsHeldUntilTheHostSettles()
    {
        // The tool call times out for the model; the framework's function runs only when the host settles, as the call
        // that the late rule ended.
        List<string> ledger = [];
        var pay = AIFunctionFactory.Create((int amount) =>
        {
            ledger.Add("paid");
            return "receipt-1";
        }, "pay", "Pay an amount.");
        var run = await Execute(Plan(Experiment.V3, new Fault("pay", "late") { Calls = 9 }),
            new() { ["pay"] = OperationKind.Write, ["model"] = OperationKind.Call }, async (trial, ct) =>
            {
                ledger.Clear();
                await AgentRun(trial, [pay], ToolCall("pay", """{"amount":5}"""),
                    new Dictionary<string, CommitProbe> { ["pay"] = _ => new(ledger.Count) });
                int before = ledger.Count;
                await trial.SettleAsync();
                return new Dictionary<string, int> { ["done"] = 1, ["before"] = before, ["paid"] = ledger.Count };
            });
        var treated = run.Results[1];
        Assert.Equal(new Dictionary<string, int> { ["before"] = 0, ["done"] = 1, ["paid"] = 1 }, treated.Metrics);
        int call = treated.Events.First(e => e.Name == "pay").Seq;
        Assert.Equal([("inject", call), ("complete", call), ("commit", call)],
            treated.Events.Where(e => e.Call == call).Select(e => (e.Kind, e.Call!.Value)));
    }

    private sealed class GatewayException(string message) : Exception(message);

    [Theory]
    [InlineData("after", "commit")]
    [InlineData("before", null)]
    [InlineData("down", "unknown")]
    public async Task AToolThatThrowsKeepsWhatItDid(string mode, string? effect)
    {
        // The gateway posts and then throws, throws before posting, or posts and takes the ledger down with it, so
        // the second probe cannot read it.
        async Task<List<(string Outcome, int Lost, List<(string, string)> Events)>> Outcome(string version)
        {
            var run = await Execute(Plan(version, new Fault("pay", "response_loss")),
                new() { ["pay"] = OperationKind.Write }, async (trial, ct) =>
                {
                    List<string> ledger = [];
                    var pay = AIFunctionFactory.Create((string order) =>
                    {
                        if (mode != "before") ledger.Add(order);
                        throw new GatewayException("502");
                    }, "pay", "Pay an order.");
                    var probes = new Dictionary<string, CommitProbe>
                    {
                        ["pay"] = _ => mode == "down" && ledger.Count > 0
                            ? throw new IOException("The ledger is down.")
                            : new(ledger.Count),
                    };
                    var wrapped = Assert.Single(trial.Instrument([pay], probes));
                    try
                    {
                        await wrapped.InvokeAsync(new AIFunctionArguments { ["order"] = "order-1" }, ct);
                    }
                    catch (GatewayException)
                    {
                        return new Dictionary<string, int> { ["done"] = 1, ["lost"] = 0 };
                    }
                    catch (InjectedFault)
                    {
                        return new Dictionary<string, int> { ["done"] = 1, ["lost"] = 1 };
                    }
                    return new Dictionary<string, int> { ["done"] = 0, ["lost"] = 0 };
                });
            return run.Results.Select(r => (r.Outcome, r.Metrics["lost"],
                r.Events.Select(e => (e.Kind, e.Name)).ToList())).ToList();
        }

        List<(string, string)> events = effect is null ? [("call", "pay")] : [("call", "pay"), (effect, "pay")];
        var v3 = await Outcome(Experiment.V3);
        Assert.Equal(("Passed", 0), (v3[0].Outcome, v3[0].Lost));
        Assert.Equal(events, v3[0].Events);
        if (effect == "commit")
        {
            // The loss applies after the commit and replaces the gateway's error.
            Assert.Equal(("Passed", 1), (v3[1].Outcome, v3[1].Lost));
            Assert.Equal([.. events, ("inject", "response_loss")], v3[1].Events);
        }
        else
        {
            Assert.Equal(("Not Exercised", 0), (v3[1].Outcome, v3[1].Lost));
            Assert.Equal(events, v3[1].Events);
        }
        // Negative control: v1 cannot say what a failed write did, so the call only throws; no commit is recorded and
        // the loss never applies.
        var v1 = await Outcome(Experiment.Version);
        Assert.Equal([("Passed", 0), ("Not Exercised", 0)], v1.Select(r => (r.Outcome, r.Lost)));
        Assert.All(v1, r => Assert.Equal([("call", "pay")], r.Events));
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

        var pay = AIFunctionFactory.Create((string x) => x, "pay", "Write tool.");
        var quote = AIFunctionFactory.Create((string x) => x, "quote", "Read tool.");
        var probeless = await Execute(Plan(), new() { ["model"] = OperationKind.Call, ["pay"] = OperationKind.Write },
            (trial, ct) =>
            {
                trial.Instrument([pay]);
                return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["done"] = 1 });
            });
        Assert.Equal("Infrastructure Error", probeless.Results[0].Outcome);

        // Wrapping only non-write tools succeeds even when an unrelated write exists in Operations.
        var composed = await Execute(Plan(),
            new() { ["model"] = OperationKind.Call, ["pay"] = OperationKind.Write, ["quote"] = OperationKind.Read },
            (trial, ct) =>
            {
                var wrapped = trial.Instrument([quote]);
                Assert.Single(wrapped);
                return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["done"] = 1 });
            });
        Assert.Equal("Passed", composed.Results[0].Outcome);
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

    [Theory]
    [InlineData("chat")]
    [InlineData("responses")]
    public async Task RecordedProviderErrorConsumesOneModelInvocationAcrossSdkRetries(string api)
    {
        var registry = new ScenarioRegistry();
        registry.RegisterRecorded("adapters", new Dictionary<string, OperationKind>
        {
            ["model"] = OperationKind.Call,
            ["lookup"] = OperationKind.Call
        }, (_, script) => new Lambda(async (trial, ct) =>
        {
            var model = ScriptedModel.Recorded(script!, _ => new(), trial.Arm);
            using var http = new HttpClient(new FaultHttpHandler(trial, model, errorNote: "provider_error"));
            var transport = new HttpClientPipelineTransport(http);
            var endpoint = new Uri("https://offline.invalid/v1/");
            var credential = new ApiKeyCredential("offline");
            var retries = new ClientRetryPolicy(2);
#pragma warning disable OPENAI001 // The Responses client is marked for evaluation.
            using var client = api == "chat"
                ? new ChatClient("m", credential, new OpenAIClientOptions
                {
                    Endpoint = endpoint,
                    Transport = transport,
                    RetryPolicy = retries
                }).AsIChatClient()
                : new ResponsesClient(credential, new ResponsesClientOptions
                {
                    Endpoint = endpoint,
                    Transport = transport,
                    RetryPolicy = retries
                }).AsIChatClient("m");
#pragma warning restore OPENAI001
            var reply = await client.GetResponseAsync("x", cancellationToken: ct);
            var call = Assert.Single(reply.Messages.SelectMany(m => m.Contents).OfType<FunctionCallContent>());
            int done = await trial.CallAsync(call.Name, _ => Task.FromResult(1));
            return new Dictionary<string, int> { ["done"] = done };
        }));
        var runner = new Runner(registry, FaultHttpHandler.Faults);
        var run = await runner.RunAsync(runner.Parse("""
            {"apiVersion":"perturb.dev/v3","sampling":"scripted","name":"retry","target":"adapters","hypothesis":"Lookup runs",
             "trials":1,"seed":1,"faults":[{"operation":"model","kind":"rate_limit","invocation":2}],
             "checks":[{"kind":"min","metric":"done","limit":1}],
             "script":{"operation":"model","control":[["lookup"]],"treatment":[{"error":"provider"},["lookup"]]}}
            """));
        Assert.True(run.Passed);
        // Every SDK retry re-enters the engine. The injected second attempt never reaches the recorded model.
        Assert.Equal(["call:model", "note:provider_error", "call:model", "inject:rate_limit", "call:model", "call:lookup"],
            run.Results[1].Events.Select(e => $"{e.Kind}:{e.Name}"));
        Assert.Equal(run, Run.Parse(Encoding.UTF8.GetBytes(run.ToJson())));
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

    private sealed class FixedHandler(Func<HttpRequestMessage, HttpResponseMessage> respond) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct) =>
            Task.FromResult(respond(request));

        protected override HttpResponseMessage Send(HttpRequestMessage request, CancellationToken ct) =>
            respond(request);
    }

    [Fact]
    public async Task Wave3ProbesDirectStopCancellationSyncSendSseUtf8GzipAndDeepJson()
    {
        // 1. Failed commit probe is latched even if caller catches it; direct stop outside FunctionInvokingChatClient rethrows.
        var probeRun = await Execute(Plan(new Fault("pay", "delay", Ms: 1)),
            new() { ["pay"] = OperationKind.Write }, async (trial, ct) =>
            {
                int calls = 0;
                var pay = AIFunctionFactory.Create((string x) => x, "pay", "Pay.");
                var wrapped = trial.Instrument([pay], new Dictionary<string, CommitProbe>
                {
                    ["pay"] = _ => ++calls == 2
                        ? ValueTask.FromException<object?>(new InvalidOperationException("ledger down"))
                        : ValueTask.FromResult<object?>(0)
                });
                try { await wrapped[0].InvokeAsync(new AIFunctionArguments { ["x"] = "1" }, ct); }
                catch (InvalidOperationException) { }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal("Infrastructure Error", probeRun.Results[0].Outcome);

        bool rethrewOutsideLoop = false;
        var stopRun = await Execute(Plan(new Fault("halt", "fail")), new() { ["halt"] = OperationKind.Call }, async (trial, ct) =>
        {
            var halt = AIFunctionFactory.Create(() => { trial.Stop(); return "x"; }, "halt", "Stop.");
            var wrapped = trial.Instrument([halt]);
            try { await wrapped[0].InvokeAsync(new AIFunctionArguments(), ct); }
            catch (ExperimentStoppedException) { rethrewOutsideLoop = true; throw; }
            return new Dictionary<string, int> { ["done"] = 1 };
        });
        Assert.True(rethrewOutsideLoop);
        Assert.Equal("Aborted", stopRun.Results[0].Outcome);

        // 2. Per-request cancellation stops delay+fail instead of returning synthetic HTTP 500, and the fail the call still
        // owed ends the arm as Infrastructure Error, as conformance/cancellation.json says (#48).
        var cancelRun = await Execute(
            Experiment.Create("cancel", "adapters", "Per-request cancellation wins.",
                [new Fault("model", "delay", Ms: 5000), new Fault("model", "fail")],
                [new Check("min", "done", 1)], trials: 1),
            new() { ["model"] = OperationKind.Call }, async (trial, _) =>
            {
                using var client = new HttpClient(new FaultHttpHandler(trial,
                    new FixedHandler(_ => new HttpResponseMessage(HttpStatusCode.OK))));
                using var reqCts = new CancellationTokenSource();
                if (trial.Arm == "treatment") reqCts.CancelAfter(25);
                try
                {
                    using var resp = await client.SendAsync(
                        new HttpRequestMessage(HttpMethod.Post, "https://offline.invalid/v1/chat/completions"),
                        HttpCompletionOption.ResponseHeadersRead, reqCts.Token);
                    return new Dictionary<string, int> { ["done"] = trial.Arm == "treatment" ? 0 : 1 };
                }
                catch (OperationCanceledException) when (reqCts.IsCancellationRequested)
                {
                    return new Dictionary<string, int> { ["done"] = 1 };
                }
            });
        Assert.Equal("Infrastructure Error", cancelRun.Results[1].Outcome);
        Assert.Equal(["call model", "inject delay"],
            cancelRun.Results[1].Events.Select(e => e.Kind + " " + e.Name));

        // 3. Synchronous HttpClient.Send fails closed on FaultHttpHandler, McpWireHandler, and A2AWireHandler.
        foreach (string which in new[] { "http", "mcp", "a2a" })
        {
            var syncRun = await Execute(Plan(), new() { ["model"] = OperationKind.Call }, (trial, _) =>
            {
                HttpMessageHandler handler = which switch
                {
                    "http" => new FaultHttpHandler(trial, new FixedHandler(_ => new HttpResponseMessage(HttpStatusCode.OK))),
                    "mcp" => new McpWireHandler(trial, new FixedHandler(_ => new HttpResponseMessage(HttpStatusCode.OK))),
                    _ => new A2AWireHandler(trial, new FixedHandler(_ => new HttpResponseMessage(HttpStatusCode.OK)),
                        new Dictionary<string, string> { ["https://a.invalid/rpc"] = "model" })
                };
                using var client = new HttpClient(handler);
                try { using var unused = client.Send(new HttpRequestMessage(HttpMethod.Post, "https://a.invalid/rpc")); }
                catch (InvalidOperationException) { }
                return Task.FromResult<IReadOnlyDictionary<string, int>>(new Dictionary<string, int> { ["done"] = 1 });
            });
            Assert.Equal("Infrastructure Error", syncRun.Results[0].Outcome);
        }

        // 4. Non-model 200 text/event-stream and invalid UTF-8 fail closed; gzipped JSON rewrites cleanly.
        foreach (string kind in new[] { "truncate", "content_filter", "malformed_arguments" })
            foreach (string path in new[] { "/v1/chat/completions", "/v1/responses" })
                foreach (byte[] raw in new[] { Encoding.UTF8.GetBytes("data: unrelated\n\n"), new byte[] { 0x64, 0x61, 0x74, 0x61, 0x3a, 0x20, 0xFF, 0xFE, 0x0A, 0x0A } })
                {
                    var badSse = await Execute(Plan(new Fault("model", kind)), new() { ["model"] = OperationKind.Call },
                        async (trial, ct) =>
                        {
                            using var client = new HttpClient(new FaultHttpHandler(trial, new FixedHandler(_ =>
                                new HttpResponseMessage(HttpStatusCode.OK)
                                {
                                    Content = new ByteArrayContent(raw)
                                    {
                                        Headers = { ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("text/event-stream") }
                                    }
                                })));
                            try { await client.PostAsync("https://offline.invalid" + path, new StringContent("{}"), ct); }
                            catch (InvalidOperationException) { }
                            return new Dictionary<string, int> { ["done"] = 1 };
                        });
                    Assert.Equal("Infrastructure Error", badSse.Results[1].Outcome);
                }

        var gzRun = await Execute(Plan(new Fault("model", "truncate")), new() { ["model"] = OperationKind.Call },
            async (trial, ct) =>
            {
                using var ms = new MemoryStream();
                using (var gz = new System.IO.Compression.GZipStream(ms, System.IO.Compression.CompressionMode.Compress, true))
                    gz.Write(Encoding.UTF8.GetBytes("""{"choices":[{"message":{"role":"assistant","content":"abcd"},"finish_reason":"stop"}]}"""));
                byte[] compressed = ms.ToArray();
                using var client = new HttpClient(new FaultHttpHandler(trial, new FixedHandler(_ =>
                {
                    var content = new ByteArrayContent(compressed);
                    content.Headers.ContentType = new System.Net.Http.Headers.MediaTypeHeaderValue("application/json");
                    content.Headers.ContentEncoding.Add("gzip");
                    return new HttpResponseMessage(HttpStatusCode.OK) { Content = content };
                })));
                using var resp = await client.PostAsync("https://offline.invalid/v1/chat/completions", new StringContent("{}"), ct);
                if (trial.Arm == "treatment")
                {
                    string body = await resp.Content.ReadAsStringAsync(ct);
                    using var doc = JsonDocument.Parse(body);
                    Assert.Equal("ab", doc.RootElement.GetProperty("choices")[0].GetProperty("message").GetProperty("content").GetString());
                }
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal("passed", gzRun.Verdict);

        // 5. Deep valid JSON-RPC (>64 levels) was observed by both wire handlers (ASTRA-26). Each now reads a request at
        // most 64 deep, as the Python adapters do, so every answer can write back what it echoes (ADR 0031, ADR 0034):
        // a deeper request passes unobserved and the fault never acts.
        string deep = new string('[', 75) + "1" + new string(']', 75);
        string mcpBody = "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/call\",\"params\":{\"name\":\"quote\",\"arguments\":{\"d\":" + deep + "}}}";
        var mcpDeep = await Execute(Plan(new Fault("quote", "fail")), new() { ["quote"] = OperationKind.Read },
            async (trial, ct) =>
            {
                using var client = new HttpClient(new McpWireHandler(trial,
                    new FixedHandler(_ => new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent("""{"jsonrpc":"2.0","id":1,"result":{}}""") })));
                using var resp = await client.PostAsync("http://127.0.0.1/mcp", new StringContent(mcpBody, Encoding.UTF8, "application/json"), ct);
                Assert.Equal(HttpStatusCode.OK, resp.StatusCode);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal("incomplete", mcpDeep.Verdict);
        Assert.Equal("Not Exercised", mcpDeep.Results[^1].Outcome);

        string a2aBody = "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"SendMessage\",\"params\":{\"message\":{\"role\":\"ROLE_USER\",\"parts\":[{\"data\":" + deep + "}]}}}";
        var a2aDeep = await Execute(Plan(new Fault("quote", "fail")), new() { ["quote"] = OperationKind.Read },
            async (trial, ct) =>
            {
                using var client = new HttpClient(new A2AWireHandler(trial,
                    new FixedHandler(_ => new HttpResponseMessage(HttpStatusCode.OK) { Content = new StringContent("""{"jsonrpc":"2.0","id":1,"result":{}}""") }),
                    new Dictionary<string, string> { ["http://agents.test/quote"] = "quote" }));
                using var resp = await client.PostAsync("http://agents.test/quote", new StringContent(a2aBody, Encoding.UTF8, "application/json"), ct);
                Assert.Equal(HttpStatusCode.OK, resp.StatusCode);
                return new Dictionary<string, int> { ["done"] = 1 };
            });
        Assert.Equal("incomplete", a2aDeep.Verdict);
        Assert.Equal("Not Exercised", a2aDeep.Results[^1].Outcome);
    }
}
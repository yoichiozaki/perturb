using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb.Adapters;
using Xunit;

namespace Perturb.Tests;

public sealed class A2AWireTests
{
    // The conformance file and the adapter's answers nest deeper than System.Text.Json's default of 64.
    private static readonly JsonDocumentOptions Deep = new() { MaxDepth = 2048 };

    private static readonly JsonElement Fixture = Load();

    private static JsonElement Load()
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine(directory.FullName, "conformance", "a2a-wire.json");
            if (File.Exists(path)) return JsonDocument.Parse(File.ReadAllBytes(path), Deep).RootElement.Clone();
        }
        throw new FileNotFoundException("conformance/a2a-wire.json");
    }

    public static TheoryData<int> Cases() => new(Enumerable.Range(0, Fixture.GetProperty("cases").GetArrayLength()));

    private static OperationKind Kind(string word) =>
        word switch { "read" => OperationKind.Read, "write" => OperationKind.Write, _ => OperationKind.Call };

    private static readonly IReadOnlyDictionary<string, string> Agents =
        Fixture.GetProperty("agents").EnumerateObject().ToDictionary(p => p.Name, p => p.Value.GetString()!);

    private delegate Task Body(Trial trial, CancellationToken cancellationToken);

    private sealed class Lambda(Body body) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            await body(trial, cancellationToken);
            return new Dictionary<string, int> { ["done"] = 1 };
        }

        public ValueTask DisposeAsync() => default;
    }

    private static Task<Run> Execute(Fault fault, IReadOnlyDictionary<string, OperationKind> operations, Body body,
        string? version = null) => Execute([fault], operations, body, version ?? Experiment.Version);

    private static Task<Run> Execute(Fault[] faults, IReadOnlyDictionary<string, OperationKind> operations, Body body,
        string version)
    {
        var plan = Experiment.Create("adapters", "adapters", "Adapters surface faults natively.", faults,
            [new Check("min", "done", 1)], customFaults: A2AWireHandler.Faults.Keys.ToHashSet(), apiVersion: version,
            sampling: Contracts.Sampling(version));
        var registry = new ScenarioRegistry();
        registry.Register("adapters", operations, _ => new Lambda(body));
        return new Runner(registry, A2AWireHandler.Faults).RunAsync(plan);
    }

    // The conformance file's agents: a served task, a stream of the streamed results, or an empty result, with each
    // message to the refunds agent counted. With remote "error", every message gets the file's JSON-RPC failure, and
    // with an answer, every message gets that text, as an event stream for a streaming message. With drop, the
    // connection ends early before or after the server handles the message.
    private sealed class Server(List<string> ledger, List<JsonElement?> sent, string? remote = null,
        string? answer = null, string? drop = null, List<(JsonElement? Message, HashSet<string> Fields)>? heard = null)
        : HttpMessageHandler
    {
        private static HttpRequestException Dropped() =>
            new(HttpRequestError.ResponseEnded, "The response ended prematurely.");

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            if (drop == "before") throw Dropped();
            JsonElement? message;
            try
            {
                using var document = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken),
                    new JsonDocumentOptions { MaxDepth = 2048 });
                message = document.RootElement.Clone();
            }
            catch (JsonException)
            {
                message = null;
            }
            sent.Add(message);
            heard?.Add((message, McpWireTests.Received(request)));
            // A method that is not Unicode text names nothing, and a property whose name is not is none.
            var method = Text(Member(message, "method"));
            if (method is "SendMessage" or "SendStreamingMessage" &&
                request.RequestUri!.AbsolutePath.TrimEnd('/') == "/refunds")
                ledger.Add("refunded");
            if (drop is not null) throw Dropped();
            var id = Member(message, "id") is { } stated ? JsonNode.Parse(stated.GetRawText()) : null;
            if (method is "SendMessage" or "SendStreamingMessage" && answer is not null)
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent(answer, Encoding.UTF8,
                        method == "SendStreamingMessage" ? "text/event-stream" : "application/json"),
                };
            if (method is "SendMessage" or "SendStreamingMessage" && remote == "error")
            {
                var failure = new JsonObject
                {
                    ["jsonrpc"] = "2.0",
                    ["id"] = id?.DeepClone(),
                    ["error"] = JsonNode.Parse(Fixture.GetProperty("failure").GetRawText()),
                };
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent(failure.ToJsonString(), Encoding.UTF8, "application/json"),
                };
            }
            if (method == "SendStreamingMessage")
            {
                var events = string.Concat(Fixture.GetProperty("streamed").EnumerateArray().Select(r => "data: " +
                    new JsonObject { ["jsonrpc"] = "2.0", ["id"] = id?.DeepClone(), ["result"] = JsonNode.Parse(r.GetRawText()) }
                        .ToJsonString() + "\n\n"));
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent(events, Encoding.UTF8, "text/event-stream"),
                };
            }
            var reply = new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = id?.DeepClone(),
                ["result"] = method == "SendMessage"
                    ? JsonNode.Parse(Fixture.GetProperty("served").GetRawText())
                    : new JsonObject(),
            };
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent(reply.ToJsonString(), Encoding.UTF8, "application/json"),
            };
        }

        // The last value of the object's property of that name.
        private static JsonElement? Member(JsonElement? item, string name)
        {
            if (item is not { ValueKind: JsonValueKind.Object } found) return null;
            JsonElement? value = null;
            foreach (var property in found.EnumerateObject())
            {
                try
                {
                    if (property.Name == name) value = property.Value;
                }
                catch (InvalidOperationException)
                {
                }
            }
            return value;
        }

        // A string that is Unicode text, or null.
        private static string? Text(JsonElement? value)
        {
            try
            {
                return value is { ValueKind: JsonValueKind.String } text ? text.GetString() : null;
            }
            catch (InvalidOperationException)
            {
                return null;
            }
        }
    }

    // Whether the actual JSON is the expected, where a string in angle brackets is a made-up id: a non-empty string,
    // the same wherever the same name appears.
    private static bool Bound(JsonNode? expected, JsonNode? actual, Dictionary<string, string> names)
    {
        if (expected is JsonValue value && value.TryGetValue<string>(out var text) && text.StartsWith('<') && text.EndsWith('>'))
        {
            if (actual is not JsonValue other || !other.TryGetValue<string>(out var made) || made.Length == 0) return false;
            return names.TryAdd(text, made) || names[text] == made;
        }
        return expected switch
        {
            JsonObject e => actual is JsonObject a && e.Count == a.Count &&
                e.All(p => a.ContainsKey(p.Key) && Bound(p.Value, a[p.Key], names)),
            JsonArray e => actual is JsonArray a && e.Count == a.Count && e.Zip(a).All(p => Bound(p.First, p.Second, names)),
            _ => JsonNode.DeepEquals(expected, actual),
        };
    }

    // A text the conformance file states in pieces: a string as it is, and a string with a count repeated that many
    // times.
    private static string Pieces(JsonElement pieces) => string.Concat(pieces.EnumerateArray().Select(p =>
        p.ValueKind == JsonValueKind.String
            ? p.GetString()!
            : string.Concat(Enumerable.Repeat(p[0].GetString()!, p[1].GetInt32()))));

    // The value with each string in angle brackets replaced by the id bound to that name.
    private static JsonNode? Named(JsonNode? value, Dictionary<string, string> names) => value switch
    {
        JsonValue v when v.TryGetValue<string>(out var text) && names.TryGetValue(text, out var made) => JsonValue.Create(made),
        JsonObject o => new JsonObject(o.Select(p => KeyValuePair.Create(p.Key, Named(p.Value, names)))),
        JsonArray a => new JsonArray(a.Select(i => Named(i, names)).ToArray()),
        _ => value?.DeepClone(),
    };

    // A request's absolute URL, or the URL of its agent at agents.test.
    private static string Url(JsonElement request) => request.TryGetProperty("url", out var url)
        ? url.GetString()!
        : $"http://agents.test/{request.GetProperty("agent").GetString()}";

    // What happened to each of the case's later requests: whether the server received it and, when it did not, what
    // the adapter answered.
    private static async Task<List<(bool Sent, int? Status, JsonNode? Result, JsonNode? Error, JsonNode? Stream)>> Then(HttpClient http,
        JsonElement @case, List<JsonElement?> sent, Dictionary<string, string> names, CancellationToken ct)
    {
        var seen = new List<(bool, int?, JsonNode?, JsonNode?, JsonNode?)>();
        if (!@case.TryGetProperty("then", out var steps)) return seen;
        foreach (var step in steps.EnumerateArray())
        {
            var before = sent.Count;
            using var request = new HttpRequestMessage(HttpMethod.Post, Url(step))
            {
                Content = step.TryGetProperty("body", out var raw)
                    ? new ByteArrayContent(Encoding.Latin1.GetBytes(Pieces(raw)))
                    {
                        Headers = { ContentType = new("application/json") },
                    }
                    : new StringContent(Named(JsonNode.Parse(step.GetProperty("request").GetRawText()), names)!
                        .ToJsonString(), Encoding.UTF8, "application/json"),
            };
            HttpResponseMessage? response;
            try
            {
                response = await http.SendAsync(request, ct);
            }
            catch (Exception)
            {
                // The server's answer is not stated.
                response = null;
            }
            using (response)
            {
                var received = sent.Count > before;
                if (received || response is null)
                {
                    seen.Add((received, null, null, null, null));
                    continue;
                }
                var id = JsonNode.Parse(step.GetProperty("request").GetProperty("id").GetRawText());
                var body = await response.Content.ReadAsStringAsync(ct);
                if (response.Content.Headers.ContentType?.MediaType == "text/event-stream")
                {
                    seen.Add((false, (int)response.StatusCode, null, null, StreamResults(body, id)));
                    continue;
                }
                var reply = JsonNode.Parse(body, documentOptions: Deep)!;
                Assert.True(JsonNode.DeepEquals(reply["id"], id));
                seen.Add((false, (int)response.StatusCode, reply["result"]?.DeepClone(), reply["error"]?.DeepClone(),
                    null));
            }
        }
        return seen;
    }

    private static JsonArray StreamResults(string body, JsonNode? id)
    {
        var results = new JsonArray();
        foreach (var line in body.Split('\n'))
        {
            if (!line.StartsWith("data:", StringComparison.Ordinal)) continue;
            var reply = JsonNode.Parse(line[5..], documentOptions: Deep)!;
            Assert.True(JsonNode.DeepEquals(reply["id"], id));
            results.Add(reply["result"]!.DeepClone());
        }
        return results;
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task A2AWireFaultsMeetAgentMessagesAsTheConformanceFileSays(int index)
    {
        var @case = Fixture.GetProperty("cases")[index];
        var operations = Fixture.GetProperty("operations").EnumerateObject()
            .ToDictionary(p => p.Name, p => Kind(p.Value.GetString()!));
        var fault = @case.GetProperty("fault");
        var ledger = new List<string>();
        var sent = new List<JsonElement?>();
        var heard = new List<(JsonElement? Message, HashSet<string> Fields)>();
        var seen = new Dictionary<string, object?>();
        var then = new List<(bool Sent, int? Status, JsonNode? Result, JsonNode? Error, JsonNode? Stream)>();
        var run = await Execute(new Fault(fault.GetProperty("operation").GetString()!,
            fault.GetProperty("kind").GetString()!,
            Value: fault.TryGetProperty("value", out var value) ? value.GetString() : null)
        {
            Calls = fault.TryGetProperty("calls", out var calls) ? calls.GetInt32() : null,
        }, operations,
            async (trial, ct) =>
            {
                ledger.Clear();
                sent.Clear();
                heard.Clear();
                seen.Clear();
                then.Clear();
                var fixtures = @case.TryGetProperty("unchanged", out var unchanged) && unchanged.GetBoolean()
                    ? new Dictionary<string, Func<string, JsonElement, JsonNode?>>
                    {
                        ["lookup_order"] = (_, _) => throw new UnchangedException(),
                    }
                    : @case.TryGetProperty("fixture", out var answer)
                    ? new Dictionary<string, Func<string, JsonElement, JsonNode?>>
                    {
                        ["lookup_order"] = (_, _) => JsonNode.Parse(answer.GetRawText()),
                    }
                    : @case.TryGetProperty("echo", out var echo) && echo.GetBoolean()
                        ? new Dictionary<string, Func<string, JsonElement, JsonNode?>>
                        {
                            ["lookup_order"] = (_, given) => JsonNode.Parse(given.GetRawText()),
                        }
                        : null;
                var remote = @case.TryGetProperty("remote", out var mode) ? mode.GetString() : null;
                var text = @case.TryGetProperty("answer", out var pieces) ? Pieces(pieces) : null;
                var agents = @case.TryGetProperty("agents", out var own)
                    ? own.EnumerateObject().ToDictionary(p => p.Name, p => p.Value.GetString()!)
                    : Agents;
                string? drop = @case.TryGetProperty("drop", out var dropped) ? dropped.GetString() : null;
                using var http = new HttpClient(new A2AWireHandler(trial,
                    new Server(ledger, sent, remote, text, drop, heard),
                    agents, new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                    {
                        ["issue_refund"] = _ => drop == "down" && ledger.Count > 0
                            ? throw new IOException("The ledger is down.")
                            : ValueTask.FromResult<object?>(ledger.Count),
                    }, fixtures));
                using var request = new HttpRequestMessage(HttpMethod.Post, Url(@case))
                {
                    Content = @case.TryGetProperty("body", out var raw)
                        ? new ByteArrayContent(Encoding.Latin1.GetBytes(Pieces(raw)))
                        {
                            Headers = { ContentType = new("application/json") },
                        }
                        : new StringContent(@case.GetProperty("request").GetRawText(), Encoding.UTF8,
                            "application/json"),
                };
                if (@case.TryGetProperty("headers", out var headers))
                    foreach (var pair in headers.EnumerateArray())
                        Assert.True(request.Headers.TryAddWithoutValidation(pair[0].GetString()!, pair[1].GetString()));
                try
                {
                    using var response = await http.SendAsync(request, ct);
                    seen["status"] = (int)response.StatusCode;
                    var id = JsonNode.Parse(@case.GetProperty("request").GetProperty("id").GetRawText());
                    var body = await response.Content.ReadAsStringAsync(ct);
                    if (@case.TryGetProperty("verbatim", out var verbatim) && verbatim.GetBoolean())
                    {
                        seen["body"] = body;
                    }
                    else if (response.Content.Headers.ContentType?.MediaType == "text/event-stream")
                    {
                        seen["stream"] = StreamResults(body, id);
                    }
                    else if (response.StatusCode == HttpStatusCode.OK)
                    {
                        var reply = JsonNode.Parse(body, documentOptions: Deep)!;
                        Assert.True(JsonNode.DeepEquals(reply["id"], id));
                        if (reply.AsObject().ContainsKey("error")) seen["rpcError"] = reply["error"];
                        else seen["result"] = reply["result"];
                    }
                }
                catch (TaskCanceledException error) when (error.InnerException is TimeoutException)
                {
                    seen["error"] = "timeout";
                }
                catch (HttpRequestException error) when (error.HttpRequestError == HttpRequestError.ResponseEnded)
                {
                    seen["error"] = "response_ended";
                }
                catch (Exception)
                {
                    seen["error"] = "infrastructure";
                }
                // As the A2A client does: a request is disposed once its exchange ended.
                request.Dispose();
                seen["sent"] = sent.Count > 0;
                if (@case.TryGetProperty("then", out _))
                {
                    var names = new Dictionary<string, string>();
                    foreach (var key in new[] { "result", "rpcError", "stream" })
                        Bound(@case.TryGetProperty(key, out var given) ? JsonNode.Parse(given.GetRawText(), documentOptions: Deep) : null,
                            seen.GetValueOrDefault(key) as JsonNode, names);
                    then.AddRange(await Then(http, @case, sent, names, ct));
                }
                seen["refunds"] = ledger.Count;
                if (@case.TryGetProperty("fields", out _)) seen["fields"] = McpWireTests.ReceivedFields(@case, heard);
            }, @case.TryGetProperty("apiVersion", out var version) ? version.GetString() : null);
        // The last arm that ran: the treatment, or a control that failed closed.
        var row = run.Results[^1];
        Assert.Equal(@case.GetProperty("outcome").GetString(), row.Outcome);
        Assert.Equal(@case.GetProperty("events").EnumerateArray().Select(e => (e[0].GetString(), e[1].GetString())),
            row.Events.Select(e => ((string?)e.Kind, (string?)e.Name)));
        if (@case.TryGetProperty("exposures", out var exposures))
            Assert.Equal(exposures.EnumerateArray().Select(e => e.GetString()),
                row.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        if (@case.TryGetProperty("issues", out var issues))
            Assert.Equal(issues.EnumerateArray().Select(e => e.GetString()!), row.Issues);
        Assert.Equal(@case.GetProperty("sent").GetBoolean(), seen["sent"]);
        if (row.Outcome == "Infrastructure Error") return;
        Assert.Equal(@case.TryGetProperty("status", out var status) ? status.GetInt32() : null,
            seen.GetValueOrDefault("status") as int?);
        Assert.Equal(@case.TryGetProperty("error", out var error) ? error.GetString() : null,
            seen.GetValueOrDefault("error") as string);
        Assert.Equal(@case.TryGetProperty("verbatim", out var whole) && whole.GetBoolean()
            ? Pieces(@case.GetProperty("answer"))
            : null, seen.GetValueOrDefault("body") as string);
        var bound = new Dictionary<string, string>();
        foreach (var key in new[] { "result", "rpcError", "stream" })
        {
            var expected = @case.TryGetProperty(key, out var given) ? JsonNode.Parse(given.GetRawText(), documentOptions: Deep) : null;
            var actual = seen.GetValueOrDefault(key) as JsonNode;
            Assert.True(Bound(expected, actual, bound), $"{key}: {actual?.ToJsonString()}");
        }
        var steps = @case.TryGetProperty("then", out var later) ? later.EnumerateArray().ToList() : [];
        Assert.Equal(steps.Count, then.Count);
        foreach (var (step, record) in steps.Zip(then))
        {
            Assert.True(step.GetProperty("sent").GetBoolean() == record.Sent, step.GetRawText());
            Assert.Equal(step.TryGetProperty("status", out var code) ? code.GetInt32() : null, record.Status);
            JsonNode? Stated(string key) => step.TryGetProperty(key, out var given) ? JsonNode.Parse(given.GetRawText()) : null;
            Assert.True(Bound(Stated("result"), record.Result, bound), $"{step.GetRawText()}: {record.Result?.ToJsonString()}");
            Assert.True(Bound(Stated("rpcError"), record.Error, bound), $"{step.GetRawText()}: {record.Error?.ToJsonString()}");
            Assert.True(Bound(Stated("stream"), record.Stream, bound), $"{step.GetRawText()}: {record.Stream?.ToJsonString()}");
        }
        if (@case.TryGetProperty("refunds", out var refunds))
            Assert.Equal(refunds.GetInt32(), seen["refunds"]);
        if (@case.TryGetProperty("fields", out var fields))
            Assert.Equal(fields.EnumerateArray().Select(f => f.GetString()), (string[]?)seen["fields"]);
    }

    [Fact]
    public async Task A2AWireHandlerChecksItsAgentsProbesAndFixtures()
    {
        var operations = new Dictionary<string, OperationKind>
        {
            ["pay"] = OperationKind.Write,
            ["quote"] = OperationKind.Read,
            ["other"] = OperationKind.Write,
        };
        var payments = new Dictionary<string, string> { ["http://agents.test/pay"] = "pay" };
        var probe = new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
        {
            ["pay"] = _ => ValueTask.FromResult<object?>(0),
        };
        (Dictionary<string, string> Agents, Dictionary<string, Func<CancellationToken, ValueTask<object?>>>? Commits,
            Dictionary<string, Func<string, JsonElement, JsonNode?>>? Fixtures, string Message)[] cases =
        [
            ([], null, null, "Name at least one A2A agent"),
            (new() { ["/pay"] = "pay" }, null, null, "absolute http or https URL"),
            (new() { ["http://agents.test/pay"] = "pay", ["HTTP://Agents.test:80/pay/"] = "pay" }, probe, null, "is named twice"),
            // The endpoint's steps apply to an agent's URL too, and its host must be written in ASCII without a zone.
            (new() { ["http://127.0.0.1/pay"] = "pay", ["http://0x7f.1/%70ay"] = "pay" }, probe, null, "is named twice"),
            (new() { ["http://\u4f8b\u3048.jp/pay"] = "pay" }, probe, null, "absolute http or https URL"),
            (new() { ["http://\uff21\uff22\uff23.test/pay"] = "pay" }, probe, null, "absolute http or https URL"),
            (new() { ["http://[fe80::1%251]/pay"] = "pay" }, probe, null, "absolute http or https URL"),
            (new() { ["http://agents.test:99999/pay"] = "pay" }, probe, null, "absolute http or https URL"),
            // Uri trims a trailing space and escapes a tab, which Python's urlsplit keeps or strips.
            (new() { ["http://agents.test/pay "] = "pay" }, probe, null, "absolute http or https URL"),
            (new() { ["http://agents.test/p\tay"] = "pay" }, probe, null, "absolute http or https URL"),
            (new() { ["http://agents.test/x"] = "drop" }, null, null, "'drop', which is not registered"),
            // Only the writes of observed agents need a probe.
            (payments, null, null, "Provide a commit probe for pay"),
            (payments, probe, new() { ["pay"] = (label, _) => label }, "A fixture needs a Read operation; 'pay' is a Write"),
        ];
        foreach (var (agents, commits, fixtures, message) in cases)
        {
            var row = (await Execute(new Fault("pay", "fail"), operations, (trial, _) =>
            {
                using var handler = new A2AWireHandler(trial, new HttpClientHandler(), agents, commits, fixtures);
                return Task.CompletedTask;
            })).Results[0];
            Assert.Equal("Infrastructure Error", row.Outcome);
            Assert.Contains(message, Assert.IsType<ArgumentException>(row.Error).Message);
        }
        var fine = (await Execute(new Fault("pay", "fail"), operations, (trial, _) =>
        {
            using var handler = new A2AWireHandler(trial, new HttpClientHandler(),
                new Dictionary<string, string> { ["http://agents.test/quote"] = "quote" });
            return Task.CompletedTask;
        })).Results[0];
        Assert.Equal("Passed", fine.Outcome);
        foreach (var kind in new[] { "task_failed", "task_failed_after_commit", "task_canceled", "task_input_required" })
        {
            var outside = await Execute(new Fault("pay", kind),
                new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Call }, async (trial, _) =>
                {
                    try { await trial.CallAsync("pay", _ => Task.FromResult("receipt")); }
                    catch (Exception) { trial.Mark("swallowed"); }
                });
            Assert.Equal("Infrastructure Error", outside.Results[1].Outcome);
            var refusal = Assert.IsType<InvalidOperationException>(outside.Results[1].Error).Message;
            Assert.Contains($"Fault kind '{kind}'", refusal);
            Assert.Contains("A2AWireHandler", refusal);
        }
    }

    public static TheoryData<string, Fault[], string[], string, string[], bool> Masked() => new()
    {
        // A later rule fails the message before it is sent.
        {
            "issue_refund",
            [new Fault("issue_refund", "task_failed_after_commit"), new Fault("issue_refund", "fail")],
            ["ineffective", "applied"], "Not Exercised", ["unexposed-1"], false
        },
        // The reply is lost after the write commits, so no failed task arrives.
        {
            "issue_refund",
            [new Fault("issue_refund", "task_failed_after_commit"), new Fault("issue_refund", "response_loss")],
            ["ineffective", "applied"], "Not Exercised", ["unexposed-1"], true
        },
        // replace answers the read without sending it: the agent never ran it.
        {
            "lookup_order",
            [new Fault("lookup_order", "task_failed_after_commit"), new Fault("lookup_order", "replace", Value: "cached")],
            ["ineffective", "applied"], "Not Exercised", ["unexposed-1"], false
        },
    };

    [Theory]
    [MemberData(nameof(Masked))]
    public async Task ATaskFailedAfterCommitRecordsWhetherTheClientSawIt(string operation, Fault[] faults,
        string[] exposures, string outcome, string[] issues, bool sent)
    {
        var operations = Fixture.GetProperty("operations").EnumerateObject()
            .ToDictionary(p => p.Name, p => Kind(p.Value.GetString()!));
        var ledger = new List<string>();
        var messages = new List<JsonElement?>();
        var replies = new List<string>();
        var run = await Execute(faults, operations, async (trial, ct) =>
        {
            ledger.Clear();
            messages.Clear();
            using var http = new HttpClient(new A2AWireHandler(trial, new Server(ledger, messages), Agents,
                new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                {
                    ["issue_refund"] = _ => ValueTask.FromResult<object?>(ledger.Count),
                }));
            var agent = operation == "issue_refund" ? "refunds" : "orders";
            try
            {
                using var response = await http.PostAsync($"http://agents.test/{agent}", new StringContent(
                    """{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"m-1","role":"ROLE_USER"}}}""",
                    Encoding.UTF8, "application/json"), ct);
                replies.Add($"{(int)response.StatusCode} {await response.Content.ReadAsStringAsync(ct)}");
            }
            catch (HttpRequestException error) when (error.HttpRequestError == HttpRequestError.ResponseEnded)
            {
                replies.Add("response_ended");
            }
        }, Experiment.V3);
        var treated = run.Results[1];
        Assert.Equal(exposures, treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal(outcome, treated.Outcome);
        Assert.Equal(issues, treated.Issues);
        Assert.Equal(sent, messages.Count > 0);
        // Nothing the client received says that the agent failed the task.
        Assert.DoesNotContain(replies, r => r.Contains("TASK_STATE_FAILED", StringComparison.Ordinal));
    }

    [Theory]
    [InlineData("task_failed_after_commit", "task_failed_after_commit")]
    [InlineData("task_canceled", "task_input_required")]
    public async Task TwoResponsePhaseA2ARulesCannotMeetOnOneCall(string first, string second)
    {
        var operations = Fixture.GetProperty("operations").EnumerateObject()
            .ToDictionary(p => p.Name, p => Kind(p.Value.GetString()!));
        var started = 0;
        var refused = await Assert.ThrowsAsync<FormatException>(() => Execute(
            [new Fault("issue_refund", first), new Fault("issue_refund", second)],
            operations, (_, _) =>
            {
                started++;
                return Task.CompletedTask;
            }, Experiment.V3));
        Assert.StartsWith($"Faults 1 ({first}) and 2 ({second}) can act in the " +
            "response phase of one call of 'issue_refund'", refused.Message);
        Assert.Equal(0, started);
    }
}

using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb.Adapters;
using Xunit;

namespace Perturb.Tests;

public sealed class McpWireTests
{
    private static readonly JsonElement Fixture = Load();

    private static JsonElement Load()
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine(directory.FullName, "conformance", "mcp-wire.json");
            if (File.Exists(path)) return JsonDocument.Parse(File.ReadAllBytes(path)).RootElement.Clone();
        }
        throw new FileNotFoundException("conformance/mcp-wire.json");
    }

    public static TheoryData<int> Cases() => new(Enumerable.Range(0, Fixture.GetProperty("cases").GetArrayLength()));

    private static OperationKind Kind(string word) =>
        word switch { "read" => OperationKind.Read, "write" => OperationKind.Write, _ => OperationKind.Call };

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

    private static Task<Run> Execute(Fault fault, IReadOnlyDictionary<string, OperationKind> operations, Body body) =>
        Execute([fault], operations, body, Experiment.Version);

    private static Task<Run> Execute(Fault[] faults, IReadOnlyDictionary<string, OperationKind> operations, Body body,
        string version)
    {
        var plan = Experiment.Create("adapters", "adapters", "Adapters surface faults natively.", faults,
            [new Check("min", "done", 1)], customFaults: McpWireHandler.Faults.Keys.ToHashSet(), apiVersion: version,
            sampling: Contracts.Sampling(version));
        var registry = new ScenarioRegistry();
        registry.Register("adapters", operations, _ => new Lambda(body));
        return new Runner(registry, McpWireHandler.Faults).RunAsync(plan);
    }

    // Answers every tools/call with the fixture's served result and anything else with an empty result. A body that it
    // cannot read, such as one with NaN or nested beyond its limit, has no method and no id, and a property whose name
    // is not Unicode text is none. With drop, the connection ends early before or after the server handles the request.
    // With media, it answers each tools/call with the body 'served' of that type; with serves 'error', with the
    // JSON-RPC error 'refused'; with depth, with a result whose response nests that deep; and with stream, it answers
    // every request as an event stream: a notification, then the response.
    private sealed class Server(List<string> ledger, List<JsonElement?> sent, string? drop = null,
        JsonElement @case = default, List<(JsonElement? Message, HashSet<string> Fields)>? heard = null)
        : HttpMessageHandler
    {
        private bool Has(string name, out JsonElement value)
        {
            value = default;
            return @case.ValueKind == JsonValueKind.Object && @case.TryGetProperty(name, out value);
        }

        private static HttpRequestException Dropped() =>
            new(HttpRequestError.ResponseEnded, "The response ended prematurely.");

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            if (drop == "before") throw Dropped();
            JsonElement? message;
            try
            {
                using var document = JsonDocument.Parse(
                    request.Content is null ? "" : await request.Content.ReadAsStringAsync(cancellationToken),
                    new JsonDocumentOptions { MaxDepth = 2048 });
                message = document.RootElement.Clone();
            }
            catch (JsonException)
            {
                message = null;
            }
            sent.Add(message);
            heard?.Add((message, Received(request)));
            JsonNode result = new JsonObject();
            var calls = Text(Member(message, "method")) == "tools/call";
            if (calls)
            {
                if (Text(Member(Member(message, "params"), "name")) == "issue_refund") ledger.Add("refunded");
                result = JsonNode.Parse(Fixture.GetProperty("served").GetRawText())!;
            }
            if (drop is not null) throw Dropped();
            if (calls && Has("media", out var media))
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new ByteArrayContent("served"u8.ToArray())
                    {
                        Headers = { { "Content-Type", media.GetString() } },
                    },
                };
            var reply = new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = Member(message, "id") is { } id ? JsonNode.Parse(id.GetRawText()) : null,
            };
            if (calls && Has("depth", out var depth))
            {
                // Written by hand: a JsonNode refuses to write deeper than 64 levels.
                var nested = string.Concat(Enumerable.Repeat("[", depth.GetInt32() - 2)) +
                    string.Concat(Enumerable.Repeat("]", depth.GetInt32() - 2));
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent(
                        $"{{\"jsonrpc\":\"2.0\",\"id\":{reply["id"]?.ToJsonString() ?? "null"},\"result\":{{\"nested\":{nested}}}}}",
                        Encoding.UTF8, "application/json"),
                };
            }
            if (calls && Has("serves", out var serves) && serves.GetString() == "error")
                reply["error"] = JsonNode.Parse(Fixture.GetProperty("refused").GetRawText());
            else reply["result"] = result;
            if (Has("stream", out var stream) && stream.GetBoolean())
            {
                var note = new JsonObject
                {
                    ["jsonrpc"] = "2.0",
                    ["method"] = "notifications/message",
                    ["params"] = new JsonObject { ["level"] = "info", ["data"] = "working" },
                };
                return new HttpResponseMessage(HttpStatusCode.OK)
                {
                    Content = new StringContent($"event: message\ndata: {note.ToJsonString()}\n\n" +
                        $"event: message\nid: 1\ndata: {reply.ToJsonString()}\n\n", Encoding.UTF8,
                        "text/event-stream"),
                };
            }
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

    // A text the conformance file states in pieces: a string as it is, and a string with a count repeated that many
    // times.
    private static string Pieces(JsonElement pieces) => string.Concat(pieces.EnumerateArray().Select(p =>
        p.ValueKind == JsonValueKind.String
            ? p.GetString()!
            : string.Concat(Enumerable.Repeat(p[0].GetString()!, p[1].GetInt32()))));

    // Each [name, value] pair is one field, so a name may repeat.
    private static void AddHeaders(HttpRequestMessage request, JsonElement item)
    {
        if (!item.TryGetProperty("headers", out var headers)) return;
        foreach (var pair in headers.EnumerateArray())
            Assert.True(request.Headers.TryAddWithoutValidation(pair[0].GetString()!, pair[1].GetString()));
    }

    // The names of the fields a server received with a request, in lower case.
    internal static HashSet<string> Received(HttpRequestMessage request) =>
    [
        .. request.Headers.NonValidated.Select(f => f.Key.ToLowerInvariant()),
        .. request.Content?.Headers.NonValidated.Select(f => f.Key.ToLowerInvariant()) ?? [],
    ];

    // The names of the case's header fields that the server received with the case's own request, sorted, or null
    // when the server never received it. Only a case that states them calls it: a message may hold a property name
    // that is not Unicode text, which no lookup can compare.
    internal static string[]? ReceivedFields(JsonElement @case, List<(JsonElement? Message, HashSet<string> Fields)> heard)
    {
        var id = @case.GetProperty("request").GetProperty("id");
        foreach (var (message, fields) in heard)
        {
            if (message is not { ValueKind: JsonValueKind.Object } found || !found.TryGetProperty("id", out var named) ||
                !JsonElement.DeepEquals(named, id))
                continue;
            var names = @case.TryGetProperty("headers", out var headers)
                ? headers.EnumerateArray().Select(p => p[0].GetString()!.ToLowerInvariant()).Distinct()
                : [];
            return [.. names.Where(fields.Contains).Order(StringComparer.Ordinal)];
        }
        return null;
    }

    private static Fault FaultOf(JsonElement fault) => new(fault.GetProperty("operation").GetString()!,
        fault.GetProperty("kind").GetString()!,
        Start: fault.TryGetProperty("start", out var start) ? start.GetInt32() : 1,
        Value: fault.TryGetProperty("value", out var value) ? value.GetString() : null)
    {
        Calls = fault.TryGetProperty("calls", out var calls) ? calls.GetInt32() : null,
    };

    // Whether the server received one of a case's later requests, and the status the client got.
    private static async Task<(bool Sent, int Status)> Step(HttpClient http, JsonElement step,
        List<JsonElement?> sent, CancellationToken ct)
    {
        var before = sent.Count;
        using var request = new HttpRequestMessage(
            new HttpMethod(step.TryGetProperty("method", out var method) ? method.GetString()! : "POST"),
            step.TryGetProperty("url", out var url)
                ? url.GetString()!
                : "http://127.0.0.1" + (step.TryGetProperty("path", out var path) ? path.GetString() : "/mcp"));
        if (step.TryGetProperty("request", out var body))
            request.Content = new StringContent(body.GetRawText(), Encoding.UTF8, "application/json");
        AddHeaders(request, step);
        using var response = await http.SendAsync(request, ct);
        return (sent.Count > before, (int)response.StatusCode);
    }

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task WireFaultsMeetMcpHttpRequestsAsTheConformanceFileSays(int index)
    {
        var @case = Fixture.GetProperty("cases")[index];
        var operations = Fixture.GetProperty("operations").EnumerateObject()
            .ToDictionary(p => p.Name, p => Kind(p.Value.GetString()!));
        var faults = @case.TryGetProperty("faults", out var listed)
            ? listed.EnumerateArray().Select(FaultOf).ToArray()
            : [FaultOf(@case.GetProperty("fault"))];
        var ledger = new List<string>();
        var sent = new List<JsonElement?>();
        var heard = new List<(JsonElement? Message, HashSet<string> Fields)>();
        var seen = new Dictionary<string, object?>();
        var then = new List<(bool Sent, int Status)>();
        var run = await Execute(faults, operations,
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
                string? drop = @case.TryGetProperty("drop", out var dropped) ? dropped.GetString() : null;
                using var http = new HttpClient(new McpWireHandler(trial,
                    new Server(ledger, sent, drop, @case, heard),
                    new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                    {
                        ["issue_refund"] = _ => drop == "down" && ledger.Count > 0
                            ? throw new IOException("The ledger is down.")
                            : ValueTask.FromResult<object?>(ledger.Count),
                    }, fixtures));
                using var request = new HttpRequestMessage(HttpMethod.Post,
                    @case.TryGetProperty("url", out var url) ? url.GetString()! : "http://127.0.0.1/mcp")
                {
                    Content = @case.TryGetProperty("body", out var raw)
                        ? new ByteArrayContent(Encoding.Latin1.GetBytes(Pieces(raw)))
                        {
                            Headers = { ContentType = new("application/json") },
                        }
                        : new StringContent(@case.GetProperty("request").GetRawText(), Encoding.UTF8,
                            "application/json"),
                };
                if (@case.TryGetProperty("version", out var version))
                    request.Headers.Add("MCP-Protocol-Version", version.GetString());
                AddHeaders(request, @case);
                try
                {
                    using var response = await http.SendAsync(request, ct);
                    seen["status"] = (int)response.StatusCode;
                    var media = response.Content.Headers.ContentType?.MediaType ?? "";
                    JsonNode? reply = null;
                    if (response.StatusCode == HttpStatusCode.OK && media == "text/event-stream")
                    {
                        var messages = (await response.Content.ReadAsStringAsync(ct)).Split('\n')
                            .Where(l => l.StartsWith("data: ", StringComparison.Ordinal))
                            .Select(l => JsonNode.Parse(l["data: ".Length..])!.AsObject()).ToList();
                        seen["notices"] = messages.Count(m => m.ContainsKey("method"));
                        reply = messages.First(m => !m.ContainsKey("method"));
                    }
                    else if (response.StatusCode == HttpStatusCode.OK && media == "application/json")
                    {
                        try { reply = JsonNode.Parse(await response.Content.ReadAsStringAsync(ct)); }
                        catch (JsonException) { reply = null; }
                    }
                    if (reply is not null)
                    {
                        Assert.True(JsonNode.DeepEquals(reply["id"],
                            JsonNode.Parse(@case.GetProperty("request").GetProperty("id").GetRawText())));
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
                // As the MCP client does: a request is disposed once its exchange ended.
                request.Dispose();
                seen["sent"] = sent.Count > 0;
                if (@case.TryGetProperty("then", out var steps))
                    foreach (var step in steps.EnumerateArray())
                        then.Add(await Step(http, step, sent, ct));
                seen["refunds"] = ledger.Count;
                if (@case.TryGetProperty("fields", out _)) seen["fields"] = ReceivedFields(@case, heard);
            }, @case.TryGetProperty("apiVersion", out var apiVersion) ? apiVersion.GetString()! : Experiment.Version);
        // The last arm that ran: the treatment, or a control that failed closed.
        var row = run.Results[^1];
        Assert.Equal(@case.GetProperty("outcome").GetString(), row.Outcome);
        Assert.Equal(@case.GetProperty("events").EnumerateArray().Select(e => (e[0].GetString(), e[1].GetString())),
            row.Events.Select(e => ((string?)e.Kind, (string?)e.Name)));
        if (@case.TryGetProperty("exposures", out var exposures))
            Assert.Equal(exposures.EnumerateArray().Select(e => e.GetString()),
                row.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal(@case.GetProperty("sent").GetBoolean(), seen.GetValueOrDefault("sent") as bool? ?? false);
        if (row.Outcome == "Infrastructure Error") return;
        Assert.Equal(@case.TryGetProperty("status", out var status) ? status.GetInt32() : null,
            seen.GetValueOrDefault("status") as int?);
        Assert.Equal(@case.TryGetProperty("error", out var error) ? error.GetString() : null,
            seen.GetValueOrDefault("error") as string);
        var expected = @case.TryGetProperty("result", out var result) ? JsonNode.Parse(result.GetRawText()) : null;
        Assert.True(JsonNode.DeepEquals(expected, seen.GetValueOrDefault("result") as JsonNode),
            (seen.GetValueOrDefault("result") as JsonNode)?.ToJsonString());
        var refused = @case.TryGetProperty("rpcError", out var rpcError) ? JsonNode.Parse(rpcError.GetRawText()) : null;
        Assert.True(JsonNode.DeepEquals(refused, seen.GetValueOrDefault("rpcError") as JsonNode),
            (seen.GetValueOrDefault("rpcError") as JsonNode)?.ToJsonString());
        Assert.Equal(@case.TryGetProperty("notices", out var notices) ? notices.GetInt32() : null,
            seen.GetValueOrDefault("notices") as int?);
        Assert.Equal(@case.TryGetProperty("then", out var later)
            ? later.EnumerateArray().Select(s => (s.GetProperty("sent").GetBoolean(), s.GetProperty("status").GetInt32()))
            : [], then);
        if (@case.TryGetProperty("refunds", out var refunds))
            Assert.Equal(refunds.GetInt32(), seen["refunds"]);
        if (@case.TryGetProperty("fields", out var fields))
            Assert.Equal(fields.EnumerateArray().Select(f => f.GetString()), (string[]?)seen["fields"]);
    }

    [Fact]
    public async Task WireHandlerNeedsProbesAndReadFixturesAndSessionLostNeedsIt()
    {
        var write = new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Write };
        var unprobed = await Execute(new Fault("pay", "fail"), write, (trial, ct) =>
        {
            using var handler = new McpWireHandler(trial, new HttpClientHandler());
            return Task.CompletedTask;
        });
        Assert.Contains("Provide a commit probe for pay", Assert.IsType<ArgumentException>(unprobed.Results[0].Error).Message);
        var misplaced = await Execute(new Fault("pay", "fail"), write, (trial, ct) =>
        {
            using var handler = new McpWireHandler(trial, new HttpClientHandler(),
                new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                {
                    ["pay"] = _ => ValueTask.FromResult<object?>(0),
                },
                new Dictionary<string, Func<string, JsonElement, JsonNode?>> { ["pay"] = (label, _) => label });
            return Task.CompletedTask;
        });
        Assert.Contains("A fixture needs a Read operation; 'pay' is a Write",
            Assert.IsType<ArgumentException>(misplaced.Results[0].Error).Message);
        var outside = await Execute(new Fault("pay", "session_lost"),
            new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Call }, async (trial, _) =>
            {
                try { await trial.CallAsync("pay", _ => Task.FromResult("receipt")); }
                catch (Exception) { trial.Mark("swallowed"); }
            });
        Assert.Equal("Infrastructure Error", outside.Results[1].Outcome);
        Assert.Contains("McpWireHandler", Assert.IsType<InvalidOperationException>(outside.Results[1].Error).Message);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ALostSessionRecordsWhetherTheClientSawIt(bool failToo)
    {
        Fault[] faults = failToo
            ? [new Fault("pay", "session_lost"), new Fault("pay", "fail")]
            : [new Fault("pay", "session_lost")];
        var statuses = new List<int>();
        var run = await Execute(faults, new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Call },
            async (trial, ct) =>
            {
                using var http = new HttpClient(new McpWireHandler(trial, new Server([], [])));
                using var response = await http.PostAsync("http://127.0.0.1/mcp", new StringContent(
                    """{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pay","arguments":{}}}""",
                    Encoding.UTF8, "application/json"), ct);
                statuses.Add((int)response.StatusCode);
            }, Experiment.V3);
        var treated = run.Results[1];
        // A later rule fails the call before the 404, so the lost session never reaches the client.
        Assert.Equal(failToo ? ["ineffective", "applied"] : ["applied"],
            treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal(failToo ? 500 : 404, statuses[^1]);
        Assert.Equal(failToo ? "Not Exercised" : "Passed", treated.Outcome);
        Assert.Equal(failToo ? ["unexposed-1"] : [], treated.Issues);
    }

    // Answers a GET, such as an event stream, only once released.
    private sealed class Holding : HttpMessageHandler
    {
        public TaskCompletionSource Opened { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

        public TaskCompletionSource Release { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            if (request.Method == HttpMethod.Get)
            {
                Opened.TrySetResult();
                await Release.Task.WaitAsync(cancellationToken);
            }
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("""{"jsonrpc":"2.0","id":1,"result":{}}""", Encoding.UTF8,
                    "application/json"),
            };
        }
    }

    // A request in the lost session that would fail closed if it were read is answered 404 all the same, and a
    // request that the handler admitted before the loss, such as an event stream, still finishes.
    [Fact]
    public async Task ALostSessionAnswersLaterRequestsUnreadAndLetsEarlierOnesFinish()
    {
        const string url = "http://127.0.0.1/mcp";
        const string call = """{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pay","arguments":{}}}""";
        string[] later =
        [
            "[" + call + "]",
            """{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"unregistered"}}""",
            """{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pay","arguments":{"note":"\ud800"}}}""",
        ];
        var seen = new List<int>();
        var run = await Execute([new Fault("pay", "session_lost")],
            new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Call }, async (trial, ct) =>
            {
                seen.Clear();
                var server = new Holding();
                using var http = new HttpClient(new McpWireHandler(trial, server));
                HttpRequestMessage Named(HttpMethod method, string? body)
                {
                    var request = new HttpRequestMessage(method, url)
                    {
                        Content = body is null ? null : new StringContent(body, Encoding.UTF8, "application/json"),
                    };
                    request.Headers.Add("Mcp-Session-Id", "s-1");
                    return request;
                }
                using var open = Named(HttpMethod.Get, null);
                var stream = http.SendAsync(open, ct);
                await server.Opened.Task.WaitAsync(ct);
                using var post = Named(HttpMethod.Post, call);
                using var lost = await http.SendAsync(post, ct);
                if (trial.Arm == "treatment")
                    foreach (var body in later)
                    {
                        using var request = Named(HttpMethod.Post, body);
                        using var response = await http.SendAsync(request, ct);
                        seen.Add((int)response.StatusCode);
                    }
                server.Release.SetResult();
                using var streamed = await stream;
                seen.Add((int)streamed.StatusCode);
                seen.Add((int)lost.StatusCode);
            }, Experiment.V3);
        var treated = run.Results[1];
        Assert.Equal("Passed", treated.Outcome);
        Assert.Null(treated.Error);
        Assert.Equal(["applied"], treated.Events.Where(e => e.Kind == "inject").Select(e => e.Exposure));
        Assert.Equal([404, 404, 404, 200, 404], seen);
    }

    // Answers every request with an empty result, counting what it receives.
    private sealed class Counting : HttpMessageHandler
    {
        public int Received { get; private set; }

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            Received++;
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("""{"jsonrpc":"2.0","id":1,"result":{}}""", Encoding.UTF8,
                    "application/json"),
            });
        }
    }

    // HttpClient sends the content's headers with the request's, so a session id among them names the session, and
    // one in each is two fields, which name none, as two fields do in Python.
    [Fact]
    public async Task ASessionIdAmongTheContentHeadersCounts()
    {
        const string call = """{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"pay","arguments":{}}}""";
        const string list = """{"jsonrpc":"2.0","id":2,"method":"tools/list"}""";
        var seen = new List<(bool Sent, int Status)>();
        var run = await Execute([new Fault("pay", "session_lost")],
            new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Call }, async (trial, ct) =>
            {
                seen.Clear();
                var server = new Counting();
                using var http = new HttpClient(new McpWireHandler(trial, server));
                foreach (var (body, inRequest, inContent) in new[]
                         {
                             (call, false, true), (list, true, false), (list, false, true), (list, true, true),
                         })
                {
                    using var request = new HttpRequestMessage(HttpMethod.Post, "http://127.0.0.1/mcp")
                    {
                        Content = new StringContent(body, Encoding.UTF8, "application/json"),
                    };
                    if (inRequest) Assert.True(request.Headers.TryAddWithoutValidation("Mcp-Session-Id", "s-1"));
                    if (inContent) Assert.True(request.Content.Headers.TryAddWithoutValidation("Mcp-Session-Id", "s-1"));
                    var before = server.Received;
                    using var response = await http.SendAsync(request, ct);
                    seen.Add((server.Received > before, (int)response.StatusCode));
                }
            }, Experiment.V3);
        Assert.Equal("Passed", run.Results[1].Outcome);
        Assert.Equal([(true, 404), (false, 404), (false, 404), (true, 200)], seen);
    }
}

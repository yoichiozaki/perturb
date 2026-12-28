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
            [new Check("min", "done", 1)], customFaults: McpWireHandler.Faults.Keys.ToHashSet(), apiVersion: version);
        var registry = new ScenarioRegistry();
        registry.Register("adapters", operations, _ => new Lambda(body));
        return new Runner(registry, McpWireHandler.Faults).RunAsync(plan);
    }

    // Answers every tools/call with the fixture's served result and anything else with an empty result. A body that it
    // cannot read, such as one with NaN or nested beyond its limit, has no method and no id, and a property whose name
    // is not Unicode text is none.
    private sealed class Server(List<string> ledger, List<JsonElement?> sent) : HttpMessageHandler
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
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
            JsonNode result = new JsonObject();
            if (Text(Member(message, "method")) == "tools/call")
            {
                if (Text(Member(Member(message, "params"), "name")) == "issue_refund") ledger.Add("refunded");
                result = JsonNode.Parse(Fixture.GetProperty("served").GetRawText())!;
            }
            var reply = new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = Member(message, "id") is { } id ? JsonNode.Parse(id.GetRawText()) : null,
                ["result"] = result,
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

    // A text the conformance file states in pieces: a string as it is, and a string with a count repeated that many
    // times.
    private static string Pieces(JsonElement pieces) => string.Concat(pieces.EnumerateArray().Select(p =>
        p.ValueKind == JsonValueKind.String
            ? p.GetString()!
            : string.Concat(Enumerable.Repeat(p[0].GetString()!, p[1].GetInt32()))));

    [Theory]
    [MemberData(nameof(Cases))]
    public async Task WireFaultsMeetMcpHttpRequestsAsTheConformanceFileSays(int index)
    {
        var @case = Fixture.GetProperty("cases")[index];
        var operations = Fixture.GetProperty("operations").EnumerateObject()
            .ToDictionary(p => p.Name, p => Kind(p.Value.GetString()!));
        var fault = @case.GetProperty("fault");
        var ledger = new List<string>();
        var sent = new List<JsonElement?>();
        var seen = new Dictionary<string, object?>();
        var run = await Execute(new Fault(fault.GetProperty("operation").GetString()!,
            fault.GetProperty("kind").GetString()!,
            Value: fault.TryGetProperty("value", out var value) ? value.GetString() : null), operations,
            async (trial, ct) =>
            {
                ledger.Clear();
                sent.Clear();
                seen.Clear();
                var fixtures = @case.TryGetProperty("fixture", out var answer)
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
                using var http = new HttpClient(new McpWireHandler(trial, new Server(ledger, sent),
                    new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                    {
                        ["issue_refund"] = _ => ValueTask.FromResult<object?>(ledger.Count),
                    }, fixtures));
                using var request = new HttpRequestMessage(HttpMethod.Post, "http://127.0.0.1/mcp")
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
                try
                {
                    using var response = await http.SendAsync(request, ct);
                    seen["status"] = (int)response.StatusCode;
                    if (response.StatusCode == HttpStatusCode.OK)
                    {
                        var reply = JsonNode.Parse(await response.Content.ReadAsStringAsync(ct))!;
                        Assert.True(JsonNode.DeepEquals(reply["id"],
                            JsonNode.Parse(@case.GetProperty("request").GetProperty("id").GetRawText())));
                        seen["result"] = reply["result"];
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
            });
        // The last arm that ran: the treatment, or a control that failed closed.
        var row = run.Results[^1];
        Assert.Equal(@case.GetProperty("outcome").GetString(), row.Outcome);
        Assert.Equal(@case.GetProperty("events").EnumerateArray().Select(e => (e[0].GetString(), e[1].GetString())),
            row.Events.Select(e => ((string?)e.Kind, (string?)e.Name)));
        Assert.Equal(@case.GetProperty("sent").GetBoolean(), sent.Count > 0);
        if (row.Outcome == "Infrastructure Error") return;
        Assert.Equal(@case.TryGetProperty("status", out var status) ? status.GetInt32() : null,
            seen.GetValueOrDefault("status") as int?);
        Assert.Equal(@case.TryGetProperty("error", out var error) ? error.GetString() : null,
            seen.GetValueOrDefault("error") as string);
        var expected = @case.TryGetProperty("result", out var result) ? JsonNode.Parse(result.GetRawText()) : null;
        Assert.True(JsonNode.DeepEquals(expected, seen.GetValueOrDefault("result") as JsonNode),
            (seen.GetValueOrDefault("result") as JsonNode)?.ToJsonString());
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
}

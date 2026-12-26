using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Perturb.Adapters;
using Xunit;

namespace Perturb.Tests;

public sealed class A2AWireTests
{
    private static readonly JsonElement Fixture = Load();

    private static JsonElement Load()
    {
        for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory != null; directory = directory.Parent)
        {
            var path = Path.Combine(directory.FullName, "conformance", "a2a-wire.json");
            if (File.Exists(path)) return JsonDocument.Parse(File.ReadAllBytes(path)).RootElement.Clone();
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

    private static Task<Run> Execute(Fault fault, IReadOnlyDictionary<string, OperationKind> operations, Body body)
    {
        var plan = Experiment.Create("adapters", "adapters", "Adapters surface faults natively.", [fault],
            [new Check("min", "done", 1)], customFaults: A2AWireHandler.Faults.Keys.ToHashSet());
        var registry = new ScenarioRegistry();
        registry.Register("adapters", operations, _ => new Lambda(body));
        return new Runner(registry, A2AWireHandler.Faults).RunAsync(plan);
    }

    // The conformance file's agents: a served task, a stream of the streamed results, or an empty result, with each
    // message to the refunds agent counted.
    private sealed class Server(List<string> ledger, List<JsonNode?> sent) : HttpMessageHandler
    {
        protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
            CancellationToken cancellationToken)
        {
            var message = JsonNode.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
            sent.Add(message);
            var method = (message as JsonObject)?["method"]?.GetValue<string>();
            if (method is "SendMessage" or "SendStreamingMessage" &&
                request.RequestUri!.AbsolutePath.TrimEnd('/') == "/refunds")
                ledger.Add("refunded");
            var id = (message as JsonObject)?["id"];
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

    private static JsonArray StreamResults(string body, JsonNode? id)
    {
        var results = new JsonArray();
        foreach (var line in body.Split('\n'))
        {
            if (!line.StartsWith("data:", StringComparison.Ordinal)) continue;
            var reply = JsonNode.Parse(line[5..])!;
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
        var sent = new List<JsonNode?>();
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
                    : null;
                using var http = new HttpClient(new A2AWireHandler(trial, new Server(ledger, sent), Agents,
                    new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                    {
                        ["issue_refund"] = _ => ValueTask.FromResult<object?>(ledger.Count),
                    }, fixtures));
                using var request = new HttpRequestMessage(HttpMethod.Post,
                    $"http://agents.test/{@case.GetProperty("agent").GetString()}")
                {
                    Content = new StringContent(@case.GetProperty("request").GetRawText(), Encoding.UTF8,
                        "application/json"),
                };
                try
                {
                    using var response = await http.SendAsync(request, ct);
                    seen["status"] = (int)response.StatusCode;
                    var id = JsonNode.Parse(@case.GetProperty("request").GetProperty("id").GetRawText());
                    var body = await response.Content.ReadAsStringAsync(ct);
                    if (response.Content.Headers.ContentType?.MediaType == "text/event-stream")
                    {
                        seen["stream"] = StreamResults(body, id);
                    }
                    else if (response.StatusCode == HttpStatusCode.OK)
                    {
                        var reply = JsonNode.Parse(body)!;
                        Assert.True(JsonNode.DeepEquals(reply["id"], id));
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
        foreach (var key in new[] { "result", "stream" })
        {
            var expected = @case.TryGetProperty(key, out var given) ? JsonNode.Parse(given.GetRawText()) : null;
            var actual = seen.GetValueOrDefault(key) as JsonNode;
            Assert.True(Bound(expected, actual, []), $"{key}: {actual?.ToJsonString()}");
        }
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
        var outside = await Execute(new Fault("pay", "task_failed"),
            new Dictionary<string, OperationKind> { ["pay"] = OperationKind.Call }, async (trial, _) =>
            {
                try { await trial.CallAsync("pay", _ => Task.FromResult("receipt")); }
                catch (Exception) { trial.Mark("swallowed"); }
            });
        Assert.Equal("Infrastructure Error", outside.Results[1].Outcome);
        Assert.Contains("A2AWireHandler", Assert.IsType<InvalidOperationException>(outside.Results[1].Error).Message);
    }
}

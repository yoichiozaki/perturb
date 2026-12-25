// Adapter overhead on a real Microsoft Agent Framework turn, offline; the C# twin of agent_overhead.py.
//
//     dotnet run --project benchmarks/AgentOverhead -c Release -- [turns]
//
// Each turn is one ChatClientAgent.RunAsync: two scripted Chat Completions through the real OpenAI SDK and one
// tool call. Modes:
// - bare: no Perturb at all;
// - observe: Instrument + FaultHttpHandler inside a trial, no fault scheduled (a zero-chance rule, so the arm is
//   Not Exercised);
// - inject: the same with the tool read replaced on every turn.
// The scripted model answers in-process, so the numbers show framework plus Perturb cost, not network latency.
// Perturb's share is observe minus bare.
using System.ClientModel;
using System.ClientModel.Primitives;
using System.Diagnostics;
using System.Globalization;
using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Chat;
using Perturb;
using Perturb.Adapters;
using Perturb.Extensions.AI;

var turns = args.Length > 0 ? int.Parse(args[0], CultureInfo.InvariantCulture) : 500;
Console.WriteLine(JsonSerializer.Serialize(new { runtime = Environment.Version.ToString(), turns }));
var samples = new List<long>();
var registry = new ScenarioRegistry();
registry.Register("bench",
    new Dictionary<string, OperationKind> { ["lookup"] = OperationKind.Read, ["model"] = OperationKind.Call },
    _ => new Turn(samples));
var runner = new Runner(registry);
foreach (var mode in new[] { "bare", "observe", "inject" })
{
    var plan = Experiment.Create("overhead", "bench", "Turns complete.",
        [new Fault("lookup", "replace", Value: "other", Chance: mode == "inject" ? 10000 : 0)],
        [new Check("min", "turns", 1)]);

    async Task Once()
    {
        if (mode == "bare")
        {
            var tick = Stopwatch.GetTimestamp();
            await Turn.Agent(null).RunAsync("go");
            samples.Add(Stopwatch.GetTimestamp() - tick);
        }
        else
        {
            await runner.RunAsync(plan, mode);
        }
    }

    for (var i = 0; i < 50; i++) await Once();
    samples.Clear();
    GC.Collect();
    var start = Stopwatch.GetTimestamp();
    for (var i = 0; i < turns; i++) await Once();
    var elapsed = Stopwatch.GetElapsedTime(start).TotalSeconds;
    samples.Sort();
    var n = samples.Count;
    double Ms(int p) => Math.Round(samples[(n * p - 1) / 100] * 1000.0 / Stopwatch.Frequency, 3);
    Console.WriteLine(JsonSerializer.Serialize(new Dictionary<string, object>
    {
        ["mode"] = mode,
        ["turns"] = n,
        ["p50_ms"] = Ms(50),
        ["p95_ms"] = Ms(95),
        ["p99_ms"] = Ms(99),
        ["elapsed_s"] = Math.Round(elapsed, 2),
    }));
}

sealed class Turn(List<long> samples) : IScenario
{
    private static readonly AIFunction Lookup = AIFunctionFactory.Create((string key) => "value", "lookup", "Look up a key.");

    public static AIAgent Agent(Trial? trial)
    {
        HttpMessageHandler handler = new Scripted();
        IList<AITool> tools = [Lookup];
        if (trial is not null)
        {
            handler = new FaultHttpHandler(trial, handler);
            tools = [.. trial.Instrument([Lookup])];
        }
        var options = new OpenAIClientOptions
        {
            Endpoint = new Uri("https://offline.invalid/v1/"),
            Transport = new HttpClientPipelineTransport(new HttpClient(handler)),
        };
        var chat = new ChatClient("m", new ApiKeyCredential("offline"), options).AsIChatClient();
        return new ChatClientAgent(chat, "Use tools.", tools: tools);
    }

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var tick = Stopwatch.GetTimestamp();
        await Agent(trial).RunAsync("go", cancellationToken: cancellationToken);
        if (trial.Arm == "treatment") samples.Add(Stopwatch.GetTimestamp() - tick);
        return new Dictionary<string, int> { ["turns"] = 1 };
    }
}

/// <summary>A model that calls the tool once, then answers.</summary>
sealed class Scripted : HttpMessageHandler
{
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var messages = JsonNode.Parse(await request.Content!.ReadAsStringAsync(cancellationToken))!["messages"]!.AsArray();
        JsonObject message = messages.Any(m => (string?)m!["role"] == "tool")
            ? new JsonObject { ["role"] = "assistant", ["content"] = "done" }
            : new JsonObject
            {
                ["role"] = "assistant",
                ["content"] = null,
                ["tool_calls"] = new JsonArray(new JsonObject
                {
                    ["id"] = "call_1",
                    ["type"] = "function",
                    ["function"] = new JsonObject { ["name"] = "lookup", ["arguments"] = """{"key": "a"}""" },
                }),
            };
        var body = new JsonObject
        {
            ["id"] = "c",
            ["object"] = "chat.completion",
            ["created"] = 0,
            ["model"] = "m",
            ["choices"] = new JsonArray(new JsonObject { ["index"] = 0, ["finish_reason"] = "stop", ["message"] = message }),
        };
        return new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(body.ToJsonString(), Encoding.UTF8, "application/json"),
        };
    }
}

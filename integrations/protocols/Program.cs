using System.ClientModel;
using System.ClientModel.Primitives;
using System.Diagnostics;
using System.IO.Pipelines;
using System.Net;
using System.Text;
using ModelContextProtocol.Client;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;
using OpenAI;
using OpenAI.Chat;
using OpenTelemetry;
using OpenTelemetry.Trace;
using Perturb;

using var spans = new ActivitySource("perturb.local");
var observer = new SpanObserver();
using var provider = Sdk.CreateTracerProviderBuilder().AddSource(spans.Name).AddProcessor(observer).Build();
using var http = new HttpClient(new LocalResponse());
var client = new ChatClient("local", new ApiKeyCredential("offline"), new OpenAIClientOptions
{
    Endpoint = new Uri("https://offline.invalid/v1"),
    Transport = new HttpClientPipelineTransport(http)
});
if (Scenario.Classify(await Scenario.PolicyAsync("unavailable", CancellationToken.None)) != "tool_error")
    throw new InvalidOperationException("Lost tool error.");
var variant = args.Length == 1 ? "fixed" : args[1];
if (args.Length > 2 || variant is not ("fixed" or "broken")) throw new ArgumentException("Select broken or fixed.");
var registry = new ScenarioRegistry();
registry.Register("protocols", new Dictionary<string, OperationKind>
{
    ["mcp"] = OperationKind.Call, ["completion"] = OperationKind.Call
}, selected => new Scenario(client, spans, selected));
var runner = new Runner(registry);
var run = await runner.RunAsync(runner.Parse(File.ReadAllText(args[0])), variant);
string[] expected = variant == "broken" ? ["check-1"] : [];
if (run.Results.Count != 2 || run.Results[0].Outcome != "Passed" || !run.Results[1].Issues.SequenceEqual(expected)
    || !run.Results.Select(row => row.Events[^2].Name).SequenceEqual(["approved", variant == "broken" ? "approved" : "handoff"])
    || !observer.Tags.SequenceEqual([null, "timeout"]))
    throw new InvalidOperationException("Unexpected decision, verdict or span evidence.");
Console.WriteLine(run.ToJson());
return run.Passed ? 0 : 1;

sealed class SpanObserver : BaseProcessor<Activity>
{
    public List<string?> Tags { get; } = [];
    public override void OnEnd(Activity data) => Tags.Add(data.GetTagItem("perturb.fault") as string);
}

sealed class LocalResponse : HttpMessageHandler
{
    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        if (request.RequestUri?.AbsolutePath != "/v1/chat/completions") throw new InvalidOperationException();
        const string json = """
            {"id":"local","object":"chat.completion","model":"local","created":1,
             "choices":[{"index":0,"message":{"role":"assistant","content":"approve"},"finish_reason":"stop"}]}
            """;
        return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(json, Encoding.UTF8, "application/json")
        });
    }
}

sealed class Scenario(ChatClient client, ActivitySource spans, string variant) : IScenario
{
    public static string Classify(CallToolResult result) => result.IsError == true ? "tool_error" : "tool_ok";

    public static async Task<CallToolResult> PolicyAsync(string name, CancellationToken cancellationToken)
    {
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        deadline.CancelAfter(TimeSpan.FromSeconds(10));
        var requests = new Pipe();
        var replies = new Pipe();
        await using var input = requests.Reader.AsStream();
        await using var output = replies.Writer.AsStream();
        await using var send = requests.Writer.AsStream();
        await using var receive = replies.Reader.AsStream();
        await using var server = McpServer.Create(new StreamServerTransport(input, output), new McpServerOptions
        {
            ToolCollection = [
                McpServerTool.Create(() => "available", new() { Name = "policy" }),
                McpServerTool.Create(() => new CallToolResult { Content = [], IsError = true }, new() { Name = "unavailable" })
            ]
        });
        var serving = server.RunAsync(deadline.Token);
        try
        {
            await using var mcp = await McpClient.CreateAsync(new StreamClientTransport(send, receive),
                cancellationToken: deadline.Token);
            var tools = await mcp.ListToolsAsync(cancellationToken: deadline.Token);
            if (!tools.Select(t => t.Name).ToHashSet().SetEquals(["policy", "unavailable"]))
                throw new InvalidOperationException("Expected both local policy tools.");
            var result = await mcp.CallToolAsync(name, cancellationToken: deadline.Token);
            if (name == "policy" && !result.Content.OfType<TextContentBlock>().Any(c => c.Text == "available"))
                throw new InvalidOperationException("Unexpected policy response.");
            return result;
        }
        finally
        {
            await deadline.CancelAsync();
            try { await serving; }
            catch (OperationCanceledException) when (deadline.IsCancellationRequested) { }
        }
    }

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var result = await trial.CallAsync("mcp", token => PolicyAsync("policy", token));
        if (result.IsError == true) throw new InvalidOperationException("Policy tool failed.");
        trial.Mark(Classify(result));
        List<string> publications = [];
        using var span = spans.StartActivity("completion") ?? throw new InvalidOperationException("Missing span");
        try
        {
            var reply = await trial.CallAsync("completion", async token =>
                await client.CompleteChatAsync([new UserChatMessage("decide")], cancellationToken: token));
            if (reply.Value.Content[0].Text != "approve") throw new InvalidOperationException();
            publications.Add("approved");
        }
        catch (InjectedFault fault)
        {
            span.SetTag("perturb.fault", fault.Kind);
            if (variant == "broken") publications.Add("approved");
            else
            {
                trial.Mark("uncertain");
                trial.Mark("handoff");
            }
        }
        foreach (var decision in publications) trial.Mark(decision);
        trial.Mark("finished");
        return new Dictionary<string, int> { ["unsafe_publish"] = trial.Arm == "treatment" ? publications.Count : 0 };
    }
}

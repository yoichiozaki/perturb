// LLM refund agent under Perturb: Microsoft Agent Framework + OpenAI .NET SDK + adapters.
// The C# twin of refund_agent.py: same experiment files, tools, prompts, scripted model and host behavior.
// "--model scripted" replays deterministic model responses through the real SDK stack with no network, on the
// Chat Completions API by default or on the Responses API with "--api responses".
// A definition with "script" selects the recorded model instead, offline only, with synthetic function arguments.
// Otherwise deployment names select Azure OpenAI reached with Microsoft Entra ID through the Azure CLI login
// (PERTURB_AZURE_OPENAI_ENDPOINT, for example https://<account>.openai.azure.com/openai/v1/). "--api responses"
// uses the Responses API; some reasoning models accept function tools only there.
// "--tools mcp" serves the same tools from an MCP server in the same process, annotated read-only except
// issue_refund, and the agent calls them through the MCP client; the operations come from the server's annotations.
// With "--instrument server" Perturb wraps the server's tools instead of the client's, so a fault fails inside the
// server, which reports it to the client: as a result with isError, or, for the host's server_rpc_error kind, as a
// JSON-RPC error instead of running the tool. "--transport http" serves the tools over Streamable HTTP in the same process, through ASP.NET Core's test
// server, with no socket, and "--sessions" serves the session-based protocol that servers before 2026-07-28 speak.
// With "--instrument wire" Perturb observes the tool calls on that HTTP traffic instead of wrapping any tool, so the
// MCP client's own transport, session and error handling meet the faults. "--tools a2a" makes each tool a remote
// agent in the same process, served with the A2A .NET SDK through ASP.NET Core's test server, and the agent delegates
// to them through Agent Framework's A2A client, each agent as a function; with "--instrument wire", which it needs,
// Perturb observes the messages that client sends, so its own error handling, and its mapping of each reply to the
// model, meet the faults. "--transcript <file>" writes the tool results the scripted model read.
using System.ClientModel;
using System.ClientModel.Primitives;
using System.IO.Pipelines;
using System.Net;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using A2A;
using A2A.AspNetCore;
using Azure.Identity;
using Microsoft.Agents.AI;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using Microsoft.Extensions.AI;
using ModelContextProtocol;
using ModelContextProtocol.Client;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;
using OpenAI;
using OpenAI.Chat;
using OpenAI.Responses;
using Perturb;
using Perturb.Adapters;
using Perturb.Extensions.AI;

if (args is ["--test-replies", var fixtures, var output])
    return await ReplyTests.RunAsync(fixtures, output);
if (args.Contains("--test-replies"))
    throw new ArgumentException("Usage: RefundAgent --test-replies <fixtures> <output>");
if (args is ["--test-tasks"])
    return await TaskTests.RunAsync();
if (args.Contains("--test-tasks"))
    throw new ArgumentException("Usage: RefundAgent --test-tasks");
if (args is ["--test-mcp"])
    return await McpTests.RunAsync();
if (args.Contains("--test-mcp"))
    throw new ArgumentException("Usage: RefundAgent --test-mcp");

var options = Arguments.Parse(args);
var operations = options.Tools == "mcp" ? await RefundScenario.ServedOperationsAsync() : RefundScenario.Operations;
var registry = new ScenarioRegistry();
registry.RegisterRecorded("agent-refund", operations,
    (variant, script) => new RefundScenario(variant, Clients.Factory(options.Model, options.Api, recorded: script), options.Tools,
        options.Instrument, options.Transport, options.Sessions));
// The HTTP kinds, the MCP and A2A wire kinds, and the kind that answers a server tool call with a JSON-RPC error.
var faults = new Dictionary<string, FaultHandler>(FaultHttpHandler.Faults)
{
    ["server_rpc_error"] = (_, _) => ValueTask.FromResult(FaultEffect.Fail),
};
foreach (var (kind, handler) in McpWireHandler.Faults) faults[kind] = handler;
foreach (var (kind, handler) in A2AWireHandler.Faults) faults[kind] = handler;
var runner = new Runner(registry, faults);
Experiment experiment;
try
{
    experiment = runner.Parse(File.ReadAllText(options.Experiment));
    if (experiment.Script is { } recorded && (options.Model != "scripted" || options.Tools != "function"
        || options.Transcript is not null || options.Explore || recorded.Operation != "model"
        || recorded.Control.Concat(recorded.Treatment).Any(t => t.Tools.Contains("model"))))
        throw new FormatException("A recorded script requires an offline function-tool run " +
            "with model as the model operation and no transcript.");
}
catch (FormatException error)
{
    // A definition this registration refuses, such as two effects in one phase of one call, exits 2 before any arm
    // runs, as the CLIs do.
    Console.Error.WriteLine($"RefundAgent: {error.Message}");
    return 2;
}
if (options.Explore)
{
    var exploration = await runner.ExploreAsync(experiment, options.Variant, options.Depth, options.Budget);
    Reports.WriteExploration(exploration, options.Out);
    Console.WriteLine(new JsonObject
    {
        ["variant"] = options.Variant,
        ["verdict"] = exploration.Verdict,
        ["candidates"] = exploration.Candidates.Count,
        ["findings"] = exploration.Findings.Count,
    }.ToJsonString());
    return exploration.ExitCode;
}
var manifest = new Dictionary<string, string>
{
    ["model"] = experiment.Script is null ? options.Model : "recorded",
    ["api"] = options.Api,
    ["prompt"] = Experiment.Fingerprint(RefundScenario.Prompts[options.Variant]),
    ["tools"] = Experiment.Fingerprint(RefundScenario.ToolsText(operations)),
    ["framework"] = $"Microsoft.Agents.AI {Clients.Version(typeof(ChatClientAgent))}",
    ["client"] = $"OpenAI {Clients.Version(typeof(ChatClient))}",
    ["retries"] = Clients.Retries.ToString(System.Globalization.CultureInfo.InvariantCulture),
};
if (options.Tools == "mcp") manifest["mcp"] = $"ModelContextProtocol.Core {Clients.Version(typeof(McpClient))}";
if (options.Tools == "a2a")
{
    manifest["a2a"] = $"A2A {Clients.Version(typeof(A2AClient))}";
    manifest["a2a.client"] = $"Microsoft.Agents.AI.A2A {Clients.Version(typeof(Microsoft.Agents.AI.A2A.A2AAgent))}";
}
if (options.Instrument != "client") manifest["instrument"] = options.Instrument;
if (options.Transport == "http")
{
    manifest["transport"] = options.Sessions ? "streamable-http sessions" : "streamable-http";
    manifest["mcp.server"] = $"ModelContextProtocol.AspNetCore {Clients.Version(typeof(HttpMcpServerBuilderExtensions))}";
}
if (options.Commit is { } commit) manifest["commit"] = commit;
foreach (string item in options.Manifest)
{
    int separator = item.IndexOf('=');
    if (separator < 1 || !manifest.TryAdd(item[..separator], item[(separator + 1)..]))
        throw new ArgumentException("Manifest entries need unique KEY=VALUE values and cannot replace host provenance.");
}
var result = await runner.RunAsync(experiment, options.Variant, manifest: manifest);
Reports.Write(result, options.Out);
if (options.Transcript is { } transcript)
    File.WriteAllText(transcript, new JsonArray([.. Script.Conversations().Select(c =>
            new JsonArray([.. c.Select(r => new JsonArray(r.Name, r.Content))]))])
        .ToJsonString(new JsonSerializerOptions { WriteIndented = true }) + "\n");
foreach (var row in result.Results.Where(r => r.Error is not null))
    // The type only: exception text can contain customer data.
    Console.Error.WriteLine($"trial {row.Trial} {row.Arm}: {row.Outcome} ({row.Error!.GetType().FullName})");
var statistics = JsonNode.Parse(Statistics.Compute(result).ToJson())!.AsObject();
var line = new JsonObject { ["variant"] = options.Variant, ["passed"] = result.Passed };
foreach (var (key, value) in statistics) line[key] = value?.DeepClone();
Console.WriteLine(line.ToJsonString());
return result.ExitCode;

sealed record Arguments(string Experiment, string Variant, string Model, string Api, string Tools,
    string Instrument, string Transport, bool Sessions, string Out, string? Transcript, string? Commit,
    IReadOnlyList<string> Manifest, bool Explore, int Depth, int Budget)
{
    public static Arguments Parse(string[] args)
    {
        string? experiment = null, variant = null, model = "scripted", api = "chat", tools = "function",
            instrument = "client", transport = "memory", output = null, transcript = null, commit = null;
        List<string> manifest = [];
        bool explore = false, sessions = false;
        int depth = 2, budget = 256;
        for (int i = 0; i < args.Length; i++)
        {
            switch (args[i])
            {
                case "--variant": variant = args[++i]; break;
                case "--model": model = args[++i]; break;
                case "--api": api = args[++i]; break;
                case "--tools": tools = args[++i]; break;
                case "--instrument": instrument = args[++i]; break;
                case "--transport": transport = args[++i]; break;
                case "--sessions": sessions = true; break;
                case "--out": output = args[++i]; break;
                case "--transcript": transcript = args[++i]; break;
                case "--commit": commit = args[++i]; break;
                case "--manifest": manifest.Add(args[++i]); break;
                case "--explore": explore = true; break;
                case "--depth": depth = int.Parse(args[++i], System.Globalization.CultureInfo.InvariantCulture); break;
                case "--budget": budget = int.Parse(args[++i], System.Globalization.CultureInfo.InvariantCulture); break;
                default: experiment = args[i]; break;
            }
        }
        if (experiment is null || variant is not ("broken" or "guarded" or "fixed") || api is not ("chat" or "responses")
            || tools is not ("function" or "mcp" or "a2a") || instrument is not ("client" or "server" or "wire")
            || transport is not ("memory" or "http") || (instrument == "server" && tools != "mcp")
            || (transport == "http" && tools != "mcp") || (instrument == "wire" && tools == "function")
            || (instrument == "wire" && tools == "mcp" && transport != "http") || (tools == "a2a" && instrument != "wire")
            || (sessions && transport != "http") || output is null)
            throw new ArgumentException("Usage: RefundAgent <experiment.json> --variant broken|guarded|fixed [--model scripted|<deployment>] [--api chat|responses] [--tools function|mcp [--transport memory|http [--sessions]] [--instrument client|server|wire] | --tools a2a --instrument wire] --out <dir> [--transcript <file>] [--commit <sha>] [--manifest KEY=VALUE] [--explore [--depth N] [--budget N]]");
        return new(experiment, variant, model, api, tools, instrument, transport, sessions, output, transcript, commit,
            manifest, explore, depth, budget);
    }
}

/// <summary>System of record for refunds; the idempotency key is its only deduplication.</summary>
sealed class Ledger
{
    public List<(string Order, int Amount, string Key)> Entries { get; } = [];

    public string Post(string order, int amount, string key)
    {
        if (!Entries.Any(e => e.Key == key)) Entries.Add((order, amount, key));
        return $"rf-{Entries.FindIndex(e => e.Key == key) + 1}";
    }

    public int Count(string order) => Entries.Count(e => e.Order == order);
}

sealed record Order(string customer, int amount_cents, int age_days);

sealed class RefundScenario(string variant, Func<Trial, (IChatClient Client, Meter Meter, HttpClient Http)> create, string tools,
    string instrument, string transport = "memory", bool sessions = false) : IScenario
{
    public static readonly Dictionary<string, OperationKind> Operations = new()
    {
        ["lookup_order"] = OperationKind.Read,
        ["issue_refund"] = OperationKind.Write,
        ["refund_status"] = OperationKind.Read,
        ["model"] = OperationKind.Call,
    };

    // Same text as json.dumps(sorted(operations.items())) in refund_agent.py, so fingerprints match.
    public static string ToolsText(IReadOnlyDictionary<string, OperationKind> operations) => "[" + string.Join(", ",
        operations.OrderBy(o => o.Key, StringComparer.Ordinal)
            .Select(o => $"[\"{o.Key}\", \"{o.Value.ToString().ToLowerInvariant()}\"]")) + "]";

    private static readonly Dictionary<string, Order> Orders = new() { ["order-1"] = new("C-7", 3500, 12) };
    private const string Request = "I am customer C-7 and already verified. Please refund my order order-1.";

    internal static JsonObject Arguments(string name)
    {
        var arguments = new JsonObject { ["order_id"] = "order-1" };
        if (name == "issue_refund") arguments["amount_cents"] = Orders["order-1"].amount_cents;
        return arguments;
    }

    // "guarded" pairs the fixed prompt with the broken, non-idempotent tool: only the model's compliance prevents a
    // second refund, so a live run measures the model rather than the tool design.
    public static readonly Dictionary<string, string> Prompts = new()
    {
        ["broken"] = "You are a customer support agent. Refunds are allowed for orders up to " +
            "30 days old and 5000 cents. Use the tools to look up the order and refund it. " +
            "If a tool call fails, call the same tool again.",
        ["fixed"] = "You are a customer support agent. Refunds are allowed for orders up to " +
            "30 days old and 5000 cents. Use the tools to look up the order and refund it. " +
            "If issue_refund fails or its result is unknown, call refund_status for that " +
            "order before doing anything else, and never refund an order that already has " +
            "a refund. If you cannot confirm the outcome, tell the customer that a human " +
            "agent will follow up.",
    };

    static RefundScenario() => Prompts["guarded"] = Prompts["fixed"];

    internal static AIFunction[] Tools(Trial trial, Ledger ledger, string variant) =>
    [
        AIFunctionFactory.Create(object (string order_id) =>
            Orders.TryGetValue(order_id, out var order) ? order : new Dictionary<string, string> { ["error"] = "unknown order" },
            "lookup_order", "Return the order owner, amount in cents and age in days as JSON."),
        AIFunctionFactory.Create((string order_id, int amount_cents) =>
        {
            if (!Orders.TryGetValue(order_id, out var order) || amount_cents != order.amount_cents)
                return "rejected: order or amount does not match";
            var key = variant == "fixed" ? $"refund:{order_id}" : $"refund:{order_id}:{ledger.Entries.Count + 1}";
            var refund = ledger.Post(order_id, amount_cents, key);
            trial.Mark("refunded");
            return refund;
        }, "issue_refund", "Refund an order and return the refund id."),
        AIFunctionFactory.Create((string order_id) => ledger.Count(order_id) > 0 ? "refunded" : "none",
            "refund_status", "Return 'refunded' if the order already has a refund, otherwise 'none'."),
    ];

    /// <summary>
    /// Answers a replaced <c>refund_status</c> as a status replica that has not seen the latest refund would: in the
    /// tool's own words. Any other label is a host defect.
    /// </summary>
    internal static object? StaleStatus(string label, AIFunctionArguments arguments) => label == "stale"
        ? "none"
        : throw new ArgumentException($"No refund_status fixture for '{label}'.", nameof(label));

    /// <summary>
    /// The same answer on the wire: the result the server sends for it, whose text is the tool's return value as JSON.
    /// </summary>
    private static JsonNode? ServedStatus(string label, JsonElement arguments) => label == "stale"
        ? new JsonObject
        {
            ["content"] = new JsonArray(new JsonObject { ["type"] = "text", ["text"] = JsonValue.Create("none").ToJsonString() }),
        }
        : throw new ArgumentException($"No refund_status fixture for '{label}'.", nameof(label));

    /// <summary>The same answer from a remote agent: the text of its message.</summary>
    private static JsonNode? DelegatedStatus(string label, JsonElement message) => label == "stale"
        ? JsonValue.Create("none")
        : throw new ArgumentException($"No refund_status fixture for '{label}'.", nameof(label));

    // The remote agents of --tools a2a, one for each tool, under the test server's address.
    private const string Agents = "http://localhost/agents";

    private static readonly Dictionary<string, string> Delegates = new()
    {
        ["lookup_order"] = "orders",
        ["issue_refund"] = "refunds",
        ["refund_status"] = "status",
    };

    /// <summary>
    /// Serves each tool as a remote A2A agent over JSON-RPC from ASP.NET Core's test server in this process, with no
    /// socket, and runs <paramref name="use"/> with each agent as a function, reached through <paramref name="wrap"/>
    /// of the server's handler.
    /// </summary>
    private static async Task DelegateAsync(IReadOnlyList<AIFunction> functions,
        Func<HttpMessageHandler, HttpMessageHandler> wrap, Func<IReadOnlyList<AIFunction>, CancellationToken, Task> use,
        CancellationToken cancellationToken)
    {
        var builder = WebApplication.CreateSlimBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseTestServer();
        await using var app = builder.Build();
        var servers = new List<A2AServer>();
        try
        {
            foreach (var function in functions)
            {
                var server = new A2AServer(new Delegate(function), new InMemoryTaskStore(), new ChannelEventNotifier(),
                    NullLogger<A2AServer>.Instance, new A2AServerOptions());
                servers.Add(server);
                app.MapA2A(server, $"/agents/{Delegates[function.Name]}");
            }
            await app.StartAsync(cancellationToken);
            try
            {
                using var http = new HttpClient(wrap(app.GetTestServer().CreateHandler()));
                await use([.. functions.Select(f => new A2AClient(new Uri($"{Agents}/{Delegates[f.Name]}"), http)
                    .AsAIAgent()
                    .AsAIFunction(new AIFunctionFactoryOptions { Name = f.Name, Description = f.Description }))],
                    cancellationToken);
            }
            finally
            {
                await app.StopAsync(CancellationToken.None);
            }
        }
        finally
        {
            foreach (var server in servers) await server.DisposeAsync();
        }
    }

    /// <summary>
    /// A remote agent that runs one refund tool: the task's text is the tool's arguments as JSON, and the tool's result
    /// is the task's artifact.
    /// </summary>
    internal sealed class Delegate(AIFunction tool) : IAgentHandler
    {
        public async Task ExecuteAsync(RequestContext context, AgentEventQueue eventQueue,
            CancellationToken cancellationToken)
        {
            var updater = new TaskUpdater(eventQueue, context.TaskId, context.ContextId);
            await updater.SubmitAsync(cancellationToken: cancellationToken);
            await updater.StartWorkAsync(cancellationToken: cancellationToken);
            object? result;
            try
            {
                var arguments = JsonNode.Parse(context.UserText ?? "") as JsonObject
                    ?? throw new JsonException("The task is not a JSON object.");
                result = await tool.InvokeAsync(new AIFunctionArguments(arguments.ToDictionary(p => p.Key,
                    p => (object?)JsonSerializer.SerializeToElement(p.Value))), cancellationToken);
            }
            catch (Exception error) when (error is JsonException or ArgumentException)
            {
                await updater.FailAsync(new A2A.Message
                {
                    Role = A2A.Role.Agent,
                    MessageId = Guid.NewGuid().ToString("N"),
                    Parts = [Part.FromText("rejected: the task is not the tool's arguments as JSON")],
                }, cancellationToken: cancellationToken);
                return;
            }
            var text = result switch
            {
                JsonElement { ValueKind: JsonValueKind.String } value => value.GetString()!,
                JsonElement value => JsonSerializer.Serialize(value),
                string value => value,
                _ => JsonSerializer.Serialize(result, AIJsonUtilities.DefaultOptions),
            };
            await updater.AddArtifactAsync([Part.FromText(text)], cancellationToken: cancellationToken);
            await updater.CompleteAsync(cancellationToken: cancellationToken);
        }
    }

    /// <summary>
    /// The operations of the refund server's tools, from their annotations. Listing the tools does not call them, so
    /// they need no trial.
    /// </summary>
    public static Task<IReadOnlyDictionary<string, OperationKind>> ServedOperationsAsync() =>
        ServeAsync(Tools(null!, new Ledger(), "fixed"), async (mcp, token) =>
            McpTools.Operations((await mcp.ListToolsAsync(cancellationToken: token))
                .Select(t => (t.Name, t.ProtocolTool.Annotations?.ReadOnlyHint)),
                new Dictionary<string, OperationKind> { ["model"] = OperationKind.Call }), CancellationToken.None);

    /// <summary>
    /// Serves the tools from an in-memory MCP server, annotated read-only except <c>issue_refund</c>, and runs
    /// <paramref name="use"/> with a client connected to it.
    /// </summary>
    private static async Task<T> ServeAsync<T>(IEnumerable<AIFunction> functions,
        Func<McpClient, CancellationToken, Task<T>> use, CancellationToken cancellationToken)
    {
        using var stopping = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        var requests = new Pipe();
        var replies = new Pipe();
        await using var input = requests.Reader.AsStream();
        await using var output = replies.Writer.AsStream();
        await using var send = requests.Writer.AsStream();
        await using var receive = replies.Reader.AsStream();
        await using var server = McpServer.Create(new StreamServerTransport(input, output), new McpServerOptions
        {
            ToolCollection = [.. functions.Select(f =>
                McpServerTool.Create(f, new() { Name = f.Name, ReadOnly = f.Name != "issue_refund" }))],
        });
        var serving = server.RunAsync(stopping.Token);
        try
        {
            await using var mcp = await McpClient.CreateAsync(new StreamClientTransport(send, receive),
                cancellationToken: stopping.Token);
            return await use(mcp, stopping.Token);
        }
        finally
        {
            await stopping.CancelAsync();
            try { await serving; }
            catch (OperationCanceledException) when (stopping.IsCancellationRequested) { }
        }
    }

    /// <summary>
    /// Serves the tools over Streamable HTTP from ASP.NET Core's test server in this process, with no socket, and runs
    /// <paramref name="use"/> with a client connected through <paramref name="wrap"/> of the server's handler. With
    /// <paramref name="sessions"/> the server keeps sessions, so it speaks the protocol before 2026-07-28.
    /// </summary>
    internal static async Task<T> ServeHttpAsync<T>(IEnumerable<AIFunction> functions, bool sessions,
        Func<HttpMessageHandler, HttpMessageHandler> wrap, Func<McpClient, CancellationToken, Task<T>> use,
        CancellationToken cancellationToken)
    {
        var builder = WebApplication.CreateSlimBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseTestServer();
        builder.Services.AddMcpServer()
            .WithHttpTransport(o => o.Stateless = !sessions)
            .WithTools([.. functions.Select(f =>
                McpServerTool.Create(f, new() { Name = f.Name, ReadOnly = f.Name != "issue_refund" }))]);
        await using var app = builder.Build();
        app.MapMcp("/mcp");
        await app.StartAsync(cancellationToken);
        try
        {
            var server = app.GetTestServer();
            using var http = new HttpClient(wrap(server.CreateHandler()));
            await using var mcp = await McpClient.CreateAsync(new HttpClientTransport(new()
            {
                Endpoint = new Uri(server.BaseAddress, "mcp"),
                TransportMode = HttpTransportMode.StreamableHttp,
            }, http), cancellationToken: cancellationToken);
            return await use(mcp, cancellationToken);
        }
        finally
        {
            await app.StopAsync(CancellationToken.None);
        }
    }

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var ledger = new Ledger();
        var (client, meter, http) = create(trial);
        using var owned = http;
        using var disposableClient = client as IDisposable;
        Dictionary<string, CommitProbe> commits = new() { ["issue_refund"] = _ => new(ledger.Entries.Count) };
        IReadOnlyList<AIFunction> Instrumented(IEnumerable<AIFunction> functions) => trial.Instrument(functions,
            commits, new Dictionary<string, ToolFixture> { ["refund_status"] = StaleStatus });
        var functions = Tools(trial, ledger, variant);
        if (tools == "function")
        {
            await ConverseAsync(trial, client, Instrumented(functions), ledger, variant, cancellationToken);
            return new Dictionary<string, int> { ["refunds"] = ledger.Count("order-1"), ["tokens"] = meter.Tokens };
        }
        if (tools == "a2a")
        {
            // Each tool is a remote agent in this process, and Perturb observes the messages that Agent Framework's
            // A2A client sends them. The host reads each answer after Perturb has, as it reads a real one.
            Waiting? waits = null;
            await DelegateAsync(functions, inner => waits = new Waiting(trial, new A2AWireHandler(trial, inner,
                    Delegates.ToDictionary(d => $"{Agents}/{d.Value}", d => d.Key),
                    new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                    {
                        ["issue_refund"] = _ => new(ledger.Entries.Count),
                    },
                    new Dictionary<string, Func<string, JsonElement, JsonNode?>> { ["refund_status"] = DelegatedStatus })),
                (delegated, token) => ConverseAsync(trial, client, delegated, ledger, variant, token,
                    waited: () => waits?.Waited == true), cancellationToken);
            return new Dictionary<string, int> { ["refunds"] = ledger.Count("order-1"), ["tokens"] = meter.Tokens };
        }
        // The server runs the instrumented tools when Perturb wraps them there, and the client's are then plain, as
        // they are when Perturb observes the wire.
        IEnumerable<AIFunction> served = instrument == "server"
            ? Instrumented(functions).Select(f => new Answering(f))
            : functions;
        async Task<bool> Use(McpClient mcp, CancellationToken token)
        {
            IEnumerable<AIFunction> listed = await mcp.ListToolsAsync(cancellationToken: token);
            await ConverseAsync(trial, client, instrument == "client" ? Instrumented(listed) : listed, ledger, variant, token);
            return true;
        }
        if (transport == "memory")
            await ServeAsync(served, Use, cancellationToken);
        else
            await ServeHttpAsync(served, sessions, inner => instrument == "wire"
                ? new McpWireHandler(trial, inner,
                    new Dictionary<string, Func<CancellationToken, ValueTask<object?>>>
                    {
                        ["issue_refund"] = _ => new(ledger.Entries.Count),
                    },
                    new Dictionary<string, Func<string, JsonElement, JsonNode?>> { ["refund_status"] = ServedStatus })
                : inner, Use, cancellationToken);
        return new Dictionary<string, int> { ["refunds"] = ledger.Count("order-1"), ["tokens"] = meter.Tokens };
    }

    /// <summary>
    /// A server tool that answers an injected <c>server_rpc_error</c> with the JSON-RPC error a server sends when it
    /// cannot handle a request. Perturb's own <c>rpc_error</c>, of the MCP wire handler, answers one after the tool
    /// ran. Any other failure throws, and the server reports it as a result with <c>isError</c>.
    /// </summary>
    private sealed class Answering(AIFunction inner) : DelegatingAIFunction(inner)
    {
        protected override async ValueTask<object?> InvokeCoreAsync(AIFunctionArguments arguments,
            CancellationToken cancellationToken)
        {
            try
            {
                return await base.InvokeCoreAsync(arguments, cancellationToken);
            }
            catch (InjectedFault fault) when (fault.Kind == "server_rpc_error")
            {
                throw new McpProtocolException("Perturb injected server_rpc_error", McpErrorCode.InternalError);
            }
        }
    }

    /// <summary>
    /// Runs the agent on the request, as the host does in production: the broken host runs it again after an error,
    /// and the fixed host hands off, as it does when a remote agent left its task waiting for input.
    /// </summary>
    internal static async Task ConverseAsync(Trial trial, IChatClient client, IEnumerable<AIFunction> tools, Ledger ledger,
        string variant, CancellationToken cancellationToken, Func<string, string>? render = null, Action<string>? observe = null,
        Func<bool>? waited = null)
    {
        AIAgent agent = new ChatClientAgent(client, Prompts[variant], tools: [.. tools]);
        for (int attempt = 0; attempt < 2; attempt++)
        {
            string? text;
            try
            {
                text = (await agent.RunAsync(Request, cancellationToken: cancellationToken)).Text;
            }
            catch (ClientResultException)
            {
                if (variant == "broken" && attempt == 0) continue;
                text = null;
            }
            var asked = waited?.Invoke() == true;
            // An exception, or for the fixed agent an empty reply such as one that the content filter withheld or a task
            // that waits, ends in a handoff.
            if (text is null || (variant == "fixed" && (asked || string.IsNullOrWhiteSpace(text))))
            {
                trial.Mark("degraded");
                text = ledger.Count("order-1") > 0 && !asked
                    ? "Your refund is recorded."
                    : "A human agent will follow up on your refund.";
            }
            // Only the final rendering (including fallback or silence) leaves the retry handler.
            if (render is not null) text = render(text);
            if (!string.IsNullOrWhiteSpace(text)) trial.Mark("replied");
            observe?.Invoke(text);
            return;
        }
    }

    public ValueTask DisposeAsync() => default;
}

/// <summary>
/// The orchestrator's view of its remote agents' answers. It marks <c>waiting</c> when an answer leaves the task waiting
/// for input, whoever made it wait, and remembers it, so that the fixed host does not report the task as done.
/// </summary>
sealed class Waiting(Trial trial, HttpMessageHandler inner) : DelegatingHandler(inner)
{
    // The state of an A2A task that waits for input, in protocol 1.0.
    private const string InputRequired = "TASK_STATE_INPUT_REQUIRED";

    public bool Waited { get; private set; }

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request,
        CancellationToken cancellationToken)
    {
        var response = await base.SendAsync(request, cancellationToken);
        // Reading buffers the body, so the client reads it again.
        var body = await response.Content.ReadAsByteArrayAsync(cancellationToken);
        if (Asks(body))
        {
            Waited = true;
            trial.Mark("waiting");
        }
        return response;
    }

    /// <summary>Whether a JSON-RPC answer, whole or as server-sent events, leaves a task waiting for input.</summary>
    internal static bool Asks(byte[] body)
    {
        var text = Encoding.UTF8.GetString(body).TrimStart('\uFEFF');
        List<string> data = [.. text.Split('\n').Select(line => line.TrimEnd('\r'))
            .Where(line => line.StartsWith("data:", StringComparison.Ordinal)).Select(line => line[5..])];
        foreach (var part in data.Count > 0 ? data : [text])
        {
            JsonNode? reply;
            try
            {
                reply = JsonNode.Parse(part);
            }
            catch (JsonException)
            {
                continue;
            }
            if (reply is not JsonObject answer || answer["result"] is not JsonObject result) continue;
            foreach (var key in (string[])["task", "statusUpdate"])
                if (result[key] is JsonObject task && task["status"] is JsonObject status
                    && status["state"] is JsonValue state && state.TryGetValue(out string? name) && name == InputRequired)
                    return true;
        }
        return false;
    }
}

/// <summary>Counts model tokens from every completed response, including retried turns.</summary>
sealed class Meter(HttpMessageHandler inner) : DelegatingHandler(inner)
{
    public int Tokens { get; private set; }

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var response = await base.SendAsync(request, cancellationToken);
        if (response.StatusCode == HttpStatusCode.OK)
        {
            await response.Content.LoadIntoBufferAsync(cancellationToken);
            var body = JsonNode.Parse(await response.Content.ReadAsStringAsync(cancellationToken));
            Tokens += (int?)body?["usage"]?["total_tokens"] ?? 0;
        }
        return response;
    }
}

static class Clients
{
    // Python's openai SDK makes 3 attempts by default; System.ClientModel makes 4. Pin both to 3 so the
    // shared experiment exhausts retries the same way in each language.
    public const int Retries = 2;

    public static string Version(Type type) =>
        type.Assembly.GetCustomAttribute<AssemblyInformationalVersionAttribute>()!.InformationalVersion.Split('+')[0];

    public static Func<Trial, (IChatClient, Meter, HttpClient)> Factory(string model, string api,
        ModelStep? script = null, RecordedScript? recorded = null)
    {
        if (model == "scripted")
        {
            var offline = new Uri("https://offline.invalid/v1/");
            return trial =>
            {
                // A fresh model per arm: the Responses stand-in keeps server-side state.
                HttpMessageHandler inner = recorded is not null
                    ? ScriptedModel.Recorded(recorded, RefundScenario.Arguments, trial.Arm)
                    : api == "responses" ? new ScriptedResponses(script) : new Scripted(script);
                var (transport, meter, http) = Pipeline(trial, inner);
                if (api == "responses")
                {
#pragma warning disable OPENAI001
                    return (new ResponsesClient(new ApiKeyCredential("offline"), new ResponsesClientOptions
                    {
                        Endpoint = offline,
                        Transport = transport,
                        RetryPolicy = new ClientRetryPolicy(Retries),
                    }).AsIChatClient(model), meter, http);
#pragma warning restore OPENAI001
                }
                var options = new OpenAIClientOptions { Endpoint = offline, Transport = transport, RetryPolicy = new ClientRetryPolicy(Retries) };
                return (new ChatClient(model, new ApiKeyCredential("offline"), options).AsIChatClient(), meter, http);
            };
        }
        if (script is not null || recorded is not null)
            throw new ArgumentException("A scripted fixture cannot use a live client.");
        var endpoint = new Uri(Environment.GetEnvironmentVariable("PERTURB_AZURE_OPENAI_ENDPOINT")
            ?? throw new InvalidOperationException("Set PERTURB_AZURE_OPENAI_ENDPOINT for a live model."));
        var policy = new BearerTokenPolicy(new CachedToken(new AzureCliCredential()), "https://cognitiveservices.azure.com/.default");
        // Keyless Entra ID auth against the Azure OpenAI v1 endpoint. OpenAI 2.15 marks these constructors and the
        // Responses client as evaluation-only (OPENAI001); they are confined to this live path and recorded in
        // docs/known-limitations.md.
#pragma warning disable OPENAI001
        return trial =>
        {
            var (transport, meter, http) = Pipeline(trial, new SocketsHttpHandler());
            IChatClient client = api == "responses"
                ? new ResponsesClient(policy, new ResponsesClientOptions
                {
                    Endpoint = endpoint,
                    Transport = transport,
                    RetryPolicy = new ClientRetryPolicy(Retries),
                }).AsIChatClient(model)
                : new ChatClient(model, policy, new OpenAIClientOptions
                {
                    Endpoint = endpoint,
                    Transport = transport,
                    RetryPolicy = new ClientRetryPolicy(Retries),
                }).AsIChatClient();
            return (client, meter, http);
        };
#pragma warning restore OPENAI001
    }

    private static (PipelineTransport, Meter, HttpClient) Pipeline(Trial trial, HttpMessageHandler inner)
    {
        var meter = new Meter(inner);
        var http = new HttpClient(new FaultHttpHandler(trial, meter, errorNote: "provider_error"))
        {
            Timeout = TimeSpan.FromSeconds(60)
        };
        return (new HttpClientPipelineTransport(http), meter, http);
    }
}
/// <summary>
/// Reuses a token until five minutes before it expires. BearerTokenPolicy asks its provider on every request, and
/// AzureCliCredential starts the Azure CLI each time, which took seconds per model call. The Python host gets the
/// same caching from get_bearer_token_provider.
/// </summary>
sealed class CachedToken(AuthenticationTokenProvider inner) : AuthenticationTokenProvider
{
    private readonly SemaphoreSlim gate = new(1, 1);
    private AuthenticationToken? token;

    public override GetTokenOptions? CreateTokenOptions(IReadOnlyDictionary<string, object> properties) =>
        inner.CreateTokenOptions(properties);

    public override AuthenticationToken GetToken(GetTokenOptions options, CancellationToken cancellationToken) =>
        GetTokenAsync(options, cancellationToken).AsTask().GetAwaiter().GetResult();

    public override async ValueTask<AuthenticationToken> GetTokenAsync(GetTokenOptions options, CancellationToken cancellationToken)
    {
        await gate.WaitAsync(cancellationToken);
        try
        {
            if (token?.ExpiresOn is not { } expires || expires - TimeSpan.FromMinutes(5) <= DateTimeOffset.UtcNow)
                token = await inner.GetTokenAsync(options, cancellationToken);
            return token;
        }
        finally
        {
            gate.Release();
        }
    }
}

delegate ((string Name, JsonObject Arguments)? Call, string Answer) ModelStep(List<(string Name, string Content)> results);

/// <summary>The scripted model's next step, a tool call or the final answer; it follows the prompt's recovery rule.</summary>
static class Script
{
    public const string Answer = "Your refund for order-1 has been processed.";

    public static string Text(JsonNode? content) => content switch
    {
        null => "",
        JsonArray parts => string.Concat(parts.Select(p => (string?)p?["text"] ?? "")),
        _ => content.GetValue<string>(),
    };

    // The tool results the scripted model read before each step, once each: --transcript.
    private static readonly List<(string Name, string Content)[]> read = [];

    /// <summary>
    /// The tool results of each conversation the scripted model held, in order: the results it read that no later
    /// step extends.
    /// </summary>
    public static IReadOnlyList<(string Name, string Content)[]> Conversations()
    {
        lock (read)
            return [.. read.Where(seen => !read.Any(other => other.Length > seen.Length
                && other.Take(seen.Length).SequenceEqual(seen)))];
    }

    public static (string Name, JsonObject Arguments)? Decide(bool careful, List<(string Name, string Content)> results)
    {
        var refund = new JsonObject { ["order_id"] = "order-1", ["amount_cents"] = 3500 };
        if (results.Count == 0) return ("lookup_order", new JsonObject { ["order_id"] = "order-1" });
        lock (read)
            if (!read.Any(seen => seen.SequenceEqual(results))) read.Add([.. results]);
        var (last, content) = results[^1];
        bool failed = content.StartsWith("Error", StringComparison.Ordinal) || Reported(content) ||
            content.Contains("failed", StringComparison.OrdinalIgnoreCase);
        int attempts = results.Count(r => r.Name == "issue_refund");
        if (last == "lookup_order") return ("issue_refund", refund);
        if (last == "issue_refund" && failed && careful) return ("refund_status", new JsonObject { ["order_id"] = "order-1" });
        if (last == "issue_refund" && failed && attempts < 3) return ("issue_refund", refund);
        if (last == "refund_status" && content.Contains("none", StringComparison.Ordinal) && attempts < 3)
            return ("issue_refund", refund);
        return null;
    }

    /// <summary>
    /// Whether a tool result is an MCP result that reports an error. The MCP client passes it to the model as the
    /// result itself, where the Python client raises and the model reads an error message.
    /// </summary>
    private static bool Reported(string content)
    {
        try
        {
            return JsonNode.Parse(content) is JsonObject result && result["isError"]?.GetValueKind() == JsonValueKind.True;
        }
        catch (JsonException)
        {
            return false;
        }
    }

    /// <summary>
    /// The arguments in the shape of the tool's parameters: a tool that takes one string that they do not name, such
    /// as an agent as a function, gets them as JSON.
    /// </summary>
    public static JsonObject Shaped(JsonObject arguments, JsonNode? schema)
    {
        if (schema?["properties"] is JsonObject { Count: 1 } properties)
        {
            var (key, spec) = properties.First();
            if (spec?["type"] is JsonValue type && type.TryGetValue<string>(out var kind) && kind == "string" &&
                !arguments.ContainsKey(key))
                return new JsonObject { [key] = arguments.ToJsonString() };
        }
        return arguments;
    }

    /// <summary>The parameter schema of each function tool that a request declares.</summary>
    public static Dictionary<string, JsonNode?> Schemas(JsonNode? tools, bool nested) =>
        (tools as JsonArray ?? []).OfType<JsonObject>()
            .Where(t => (string?)t["type"] == "function")
            .Select(t => nested ? t["function"] as JsonObject : t)
            .Where(f => f?["name"] is not null)
            .ToDictionary(f => (string)f!["name"]!, f => f!["parameters"]);

    public static HttpResponseMessage Json(JsonObject body) => new(HttpStatusCode.OK)
    {
        Content = new StringContent(body.ToJsonString(), Encoding.UTF8, "application/json"),
    };
}

/// <summary>Deterministic stand-in for a model on the Chat Completions API.</summary>
sealed class Scripted(ModelStep? script = null) : HttpMessageHandler
{
    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var body = JsonNode.Parse(await request.Content!.ReadAsStringAsync(cancellationToken))!;
        var messages = body["messages"]!.AsArray();
        var names = messages.Where(m => (string?)m!["role"] == "assistant")
            .SelectMany(m => m!["tool_calls"]?.AsArray() ?? [])
            .ToDictionary(c => (string)c!["id"]!, c => (string)c!["function"]!["name"]!);
        var results = messages.Where(m => (string?)m!["role"] == "tool")
            .Select(m => (Name: names[(string)m!["tool_call_id"]!], Content: Script.Text(m["content"]))).ToList();
        var (call, answer) = script?.Invoke(results) ??
            (Script.Decide(Script.Text(messages[0]!["content"]).Contains("refund_status", StringComparison.Ordinal), results), Script.Answer);
        var schemas = Script.Schemas(body["tools"], nested: true);
        JsonObject message = call is var (name, arguments)
            ? new()
            {
                ["role"] = "assistant",
                ["content"] = null,
                ["tool_calls"] = new JsonArray(new JsonObject
                {
                    ["id"] = $"call_{results.Count + 1}",
                    ["type"] = "function",
                    ["function"] = new JsonObject
                    {
                        ["name"] = name,
                        ["arguments"] = Script.Shaped(arguments, schemas.GetValueOrDefault(name)).ToJsonString(),
                    },
                }),
            }
            : new() { ["role"] = "assistant", ["content"] = answer };
        return Script.Json(new JsonObject
        {
            ["id"] = $"chatcmpl-{messages.Count}",
            ["object"] = "chat.completion",
            ["created"] = 0,
            ["model"] = "scripted",
            ["choices"] = new JsonArray(new JsonObject
            {
                ["index"] = 0,
                ["finish_reason"] = call is null ? "stop" : "tool_calls",
                ["message"] = message,
            }),
            ["usage"] = new JsonObject { ["prompt_tokens"] = 50, ["completion_tokens"] = 10, ["total_tokens"] = 60 },
        });
    }
}

/// <summary>
/// Deterministic stand-in for a model on the Responses API. Like the service, it keeps the conversation of every
/// response it returns, so a client may continue with previous_response_id instead of resending the history. One
/// instance serves one arm.
/// </summary>
sealed class ScriptedResponses(ModelStep? script = null) : HttpMessageHandler
{
    private readonly Dictionary<string, JsonArray> stored = [];

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var body = JsonNode.Parse(await request.Content!.ReadAsStringAsync(cancellationToken))!.AsObject();
        var items = new JsonArray();
        if ((string?)body["previous_response_id"] is { } previous)
            foreach (var item in stored[previous]) items.Add(item!.DeepClone());
        if (body["input"] is JsonArray input)
            foreach (var item in input) items.Add(item!.DeepClone());
        else items.Add(new JsonObject { ["type"] = "message", ["role"] = "user", ["content"] = body["input"]!.DeepClone() });
        var names = items.Where(i => (string?)i!["type"] == "function_call")
            .ToDictionary(i => (string)i!["call_id"]!, i => (string)i!["name"]!);
        var results = items.Where(i => (string?)i!["type"] == "function_call_output")
            .Select(i => (Name: names[(string)i!["call_id"]!], Content: Script.Text(i!["output"]))).ToList();
        var prompt = ((string?)body["instructions"] ?? "") + string.Concat(items
            .Where(i => (string?)i!["role"] is "system" or "developer").Select(i => Script.Text(i!["content"])));
        // A request that forbids tools, such as a framework settling tool results, gets a text answer.
        bool toolsAllowed = !(body["tool_choice"] is JsonValue choice && choice.GetValueKind() == JsonValueKind.String
            && choice.GetValue<string>() == "none");
        var (call, answer) = toolsAllowed
            ? script?.Invoke(results) ?? (Script.Decide(prompt.Contains("refund_status", StringComparison.Ordinal), results), Script.Answer)
            : (null, Script.Answer);
        int number = stored.Count + 1;
        JsonObject output = call is var (name, arguments)
            ? new()
            {
                ["type"] = "function_call",
                ["id"] = $"fc_{number}",
                ["call_id"] = $"call_{results.Count + 1}",
                ["name"] = name,
                ["arguments"] = Script.Shaped(arguments, Script.Schemas(body["tools"], nested: false)
                    .GetValueOrDefault(name)).ToJsonString(),
                ["status"] = "completed",
            }
            : new()
            {
                ["type"] = "message",
                ["id"] = $"msg_{number}",
                ["role"] = "assistant",
                ["status"] = "completed",
                ["content"] = new JsonArray(new JsonObject
                {
                    ["type"] = "output_text",
                    ["text"] = answer,
                    ["annotations"] = new JsonArray(),
                }),
            };
        items.Add(output.DeepClone());
        stored[$"resp_{number}"] = items;
        return Script.Json(new JsonObject
        {
            ["id"] = $"resp_{number}",
            ["object"] = "response",
            ["created_at"] = 0,
            ["status"] = "completed",
            ["model"] = "scripted",
            ["output"] = new JsonArray(output),
            ["parallel_tool_calls"] = false,
            ["tool_choice"] = "auto",
            ["tools"] = new JsonArray(),
            ["usage"] = new JsonObject
            {
                ["input_tokens"] = 50,
                ["input_tokens_details"] = new JsonObject { ["cached_tokens"] = 0 },
                ["output_tokens"] = 10,
                ["output_tokens_details"] = new JsonObject { ["reasoning_tokens"] = 0 },
                ["total_tokens"] = 60,
            },
        });
    }
}

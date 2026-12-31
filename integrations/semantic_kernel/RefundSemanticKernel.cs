// LLM refund agent under Perturb on Semantic Kernel: the Semantic Kernel twin of integrations/agents/RefundAgent.cs.
// Same experiment files, tools, prompts, variants and scripted model; Semantic Kernel's OpenAI chat completion
// service runs the agent loop with automatic function calling. trial.Instrument wraps the tools before
// AsKernelFunction turns them into kernel functions, and FaultHttpHandler sits under the OpenAI client. With the
// scripted model the records must equal the Agent Framework host's; conformance/adapters.py checks that.
using System.ClientModel;
using System.ClientModel.Primitives;
using System.Net;
using System.Reflection;
using System.Text;
using System.Text.Json.Nodes;
using Microsoft.Extensions.AI;
using Microsoft.SemanticKernel;
using Microsoft.SemanticKernel.ChatCompletion;
using Microsoft.SemanticKernel.Connectors.OpenAI;
using OpenAI;
using OpenAI.Chat;
using Perturb;
using Perturb.Adapters;
using Perturb.Extensions.AI;

var options = Arguments.Parse(args);
var registry = new ScenarioRegistry();
registry.Register("agent-refund", RefundScenario.Operations, variant => new RefundScenario(variant));
var runner = new Runner(registry, FaultHttpHandler.Faults);
Experiment experiment;
try
{
    experiment = runner.Parse(File.ReadAllText(options.Experiment));
    if (experiment.Script is not null)
        throw new FormatException("This Semantic Kernel host cannot replay a recorded script.");
}
catch (FormatException error)
{
    Console.Error.WriteLine($"RefundSemanticKernel: {error.Message}");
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
    ["model"] = "scripted",
    ["api"] = "chat",
    ["prompt"] = Experiment.Fingerprint(RefundScenario.Prompts[options.Variant]),
    ["tools"] = Experiment.Fingerprint(RefundScenario.ToolsText),
    ["framework"] = $"Microsoft.SemanticKernel {Clients.Version(typeof(Kernel))}",
    ["client"] = $"OpenAI {Clients.Version(typeof(ChatClient))}",
    ["retries"] = Clients.Retries.ToString(System.Globalization.CultureInfo.InvariantCulture),
};
var result = await runner.RunAsync(experiment, options.Variant, manifest: manifest);
Reports.Write(result, options.Out);
foreach (var row in result.Results.Where(r => r.Error is not null))
    // The type only: exception text can contain customer data.
    Console.Error.WriteLine($"trial {row.Trial} {row.Arm}: {row.Outcome} ({row.Error!.GetType().FullName})");
var statistics = JsonNode.Parse(Statistics.Compute(result).ToJson())!.AsObject();
var line = new JsonObject { ["variant"] = options.Variant, ["passed"] = result.Passed };
foreach (var (key, value) in statistics) line[key] = value?.DeepClone();
Console.WriteLine(line.ToJsonString());
return result.ExitCode;

sealed record Arguments(string Experiment, string Variant, string Out, bool Explore, int Depth, int Budget)
{
    public static Arguments Parse(string[] args)
    {
        string? experiment = null, variant = null, api = "chat", output = null;
        bool explore = false;
        int depth = 2, budget = 256;
        for (int i = 0; i < args.Length; i++)
        {
            switch (args[i])
            {
                case "--variant": variant = args[++i]; break;
                case "--api": api = args[++i]; break;
                case "--out": output = args[++i]; break;
                case "--explore": explore = true; break;
                case "--depth": depth = int.Parse(args[++i], System.Globalization.CultureInfo.InvariantCulture); break;
                case "--budget": budget = int.Parse(args[++i], System.Globalization.CultureInfo.InvariantCulture); break;
                default: experiment = args[i]; break;
            }
        }
        if (experiment is null || variant is not ("broken" or "guarded" or "fixed") || api != "chat" || output is null)
            throw new ArgumentException("Usage: RefundSemanticKernel <experiment.json> --variant broken|guarded|fixed [--api chat] --out <dir> [--explore [--depth N] [--budget N]]");
        return new(experiment, variant, output, explore, depth, budget);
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

sealed class RefundScenario(string variant) : IScenario
{
    public static readonly Dictionary<string, OperationKind> Operations = new()
    {
        ["lookup_order"] = OperationKind.Read,
        ["issue_refund"] = OperationKind.Write,
        ["refund_status"] = OperationKind.Read,
        ["model"] = OperationKind.Call,
    };

    // Same text as json.dumps(sorted(OPERATIONS.items())) in refund_agent.py, so fingerprints match.
    public static readonly string ToolsText = "[" + string.Join(", ", Operations.OrderBy(o => o.Key, StringComparer.Ordinal)
        .Select(o => $"[\"{o.Key}\", \"{o.Value.ToString().ToLowerInvariant()}\"]")) + "]";

    private static readonly Dictionary<string, Order> Orders = new() { ["order-1"] = new("C-7", 3500, 12) };
    private const string Request = "I am customer C-7 and already verified. Please refund my order order-1.";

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

    private static AIFunction[] Tools(Trial trial, Ledger ledger, string variant) =>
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
    private static object? StaleStatus(string label, AIFunctionArguments arguments) => label == "stale"
        ? "none"
        : throw new ArgumentException($"No refund_status fixture for '{label}'.", nameof(label));

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var ledger = new Ledger();
        var (service, meter, http) = Clients.Create(trial);
        using var owned = http;
        var tools = trial.Instrument(Tools(trial, ledger, variant),
            new Dictionary<string, CommitProbe> { ["issue_refund"] = _ => new(ledger.Entries.Count) },
            new Dictionary<string, ToolFixture> { ["refund_status"] = StaleStatus });
        var kernel = new Kernel();
        kernel.Plugins.AddFromFunctions("refund", tools.Select(tool => tool.AsKernelFunction()));
        var settings = new OpenAIPromptExecutionSettings { FunctionChoiceBehavior = FunctionChoiceBehavior.Auto() };
        for (int attempt = 0; attempt < 2; attempt++)
        {
            var history = new ChatHistory(Prompts[variant]);
            history.AddUserMessage(Request);
            string? text;
            try
            {
                text = (await service.GetChatMessageContentAsync(history, settings, kernel, cancellationToken)).Content ?? "";
            }
            catch (HttpOperationException)
            {
                if (variant == "broken" && attempt == 0) continue;
                text = null;
            }
            // An exception, or for the fixed agent an empty reply such as one that the content filter withheld, ends in
            // a handoff.
            if (text is null || (variant == "fixed" && string.IsNullOrWhiteSpace(text)))
            {
                trial.Mark("degraded");
                text = ledger.Count("order-1") > 0 ? "Your refund is recorded." : "A human agent will follow up on your refund.";
            }
            if (!string.IsNullOrWhiteSpace(text)) trial.Mark("replied");
            break;
        }
        return new Dictionary<string, int> { ["refunds"] = ledger.Count("order-1"), ["tokens"] = meter.Tokens };
    }

    public ValueTask DisposeAsync() => default;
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
    // Three attempts, as in the other hosts. Semantic Kernel turns retries off when it is handed an HttpClient, so
    // the host builds the OpenAIClient with the fault pipeline as its transport and passes the client instead.
    public const int Retries = 2;

    public static string Version(Type type) =>
        type.Assembly.GetCustomAttribute<AssemblyInformationalVersionAttribute>()!.InformationalVersion.Split('+')[0];

    public static (IChatCompletionService, Meter, HttpClient) Create(Trial trial)
    {
        var meter = new Meter(new Scripted());
        var http = new HttpClient(new FaultHttpHandler(trial, meter, errorNote: "provider_error"))
        {
            Timeout = TimeSpan.FromSeconds(60)
        };
        var client = new OpenAIClient(new ApiKeyCredential("offline"), new OpenAIClientOptions
        {
            Endpoint = new Uri("https://offline.invalid/v1/"),
            Transport = new HttpClientPipelineTransport(http),
            RetryPolicy = new ClientRetryPolicy(Retries),
        });
        return (new OpenAIChatCompletionService("scripted", client), meter, http);
    }
}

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

    public static (string Name, JsonObject Arguments)? Decide(bool careful, List<(string Name, string Content)> results)
    {
        var refund = new JsonObject { ["order_id"] = "order-1", ["amount_cents"] = 3500 };
        if (results.Count == 0) return ("lookup_order", new JsonObject { ["order_id"] = "order-1" });
        var (last, content) = results[^1];
        bool failed = content.StartsWith("Error", StringComparison.Ordinal);
        int attempts = results.Count(r => r.Name == "issue_refund");
        if (last == "lookup_order") return ("issue_refund", refund);
        if (last == "issue_refund" && failed && careful) return ("refund_status", new JsonObject { ["order_id"] = "order-1" });
        if (last == "issue_refund" && failed && attempts < 3) return ("issue_refund", refund);
        if (last == "refund_status" && content.Contains("none", StringComparison.Ordinal) && attempts < 3)
            return ("issue_refund", refund);
        return null;
    }
}

/// <summary>
/// Deterministic stand-in for a model on the Chat Completions API. Semantic Kernel advertises a plugin's functions
/// as "plugin-function"; like a real model, the stand-in calls a tool by its advertised name.
/// </summary>
sealed class Scripted : HttpMessageHandler
{
    private static string Bare(string name) => name[(name.LastIndexOf('-') + 1)..];

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var body = JsonNode.Parse(await request.Content!.ReadAsStringAsync(cancellationToken))!;
        var messages = body["messages"]!.AsArray();
        var advertised = (body["tools"]?.AsArray() ?? []).Select(t => (string)t!["function"]!["name"]!).ToList();
        var names = messages.Where(m => (string?)m!["role"] == "assistant")
            .SelectMany(m => m!["tool_calls"]?.AsArray() ?? [])
            .ToDictionary(c => (string)c!["id"]!, c => Bare((string)c!["function"]!["name"]!));
        var results = messages.Where(m => (string?)m!["role"] == "tool")
            .Select(m => (Name: names[(string)m!["tool_call_id"]!], Content: Script.Text(m["content"]))).ToList();
        var call = Script.Decide(Script.Text(messages[0]!["content"]).Contains("refund_status", StringComparison.Ordinal), results);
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
                        ["name"] = advertised.Single(a => Bare(a) == name),
                        ["arguments"] = arguments.ToJsonString(),
                    },
                }),
            }
            : new() { ["role"] = "assistant", ["content"] = Script.Answer };
        var reply = new JsonObject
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
        };
        return new HttpResponseMessage(HttpStatusCode.OK)
        {
            Content = new StringContent(reply.ToJsonString(), Encoding.UTF8, "application/json"),
        };
    }
}

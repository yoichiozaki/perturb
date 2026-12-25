// LLM refund agent under Perturb: Microsoft Agent Framework + OpenAI .NET SDK + adapters.
// The C# twin of refund_agent.py: same experiment files, tools, prompts, scripted model and host behavior.
// "--model scripted" replays deterministic chat-completion responses through the real SDK stack with no network.
// Any other value is an Azure OpenAI deployment reached with Microsoft Entra ID through the Azure CLI login
// (PERTURB_AZURE_OPENAI_ENDPOINT, for example https://<account>.openai.azure.com/openai/v1/). "--api responses"
// uses the Responses API; some reasoning models accept function tools only there.
using System.ClientModel;
using System.ClientModel.Primitives;
using System.Net;
using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Azure.Identity;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Chat;
using OpenAI.Responses;
using Perturb;
using Perturb.Adapters;
using Perturb.Extensions.AI;

var options = Arguments.Parse(args);
var registry = new ScenarioRegistry();
registry.Register("agent-refund", RefundScenario.Operations,
    variant => new RefundScenario(variant, Clients.Factory(options.Model, options.Api)));
var runner = new Runner(registry, FaultHttpHandler.Faults);
var experiment = runner.Parse(File.ReadAllText(options.Experiment));
var manifest = new Dictionary<string, string>
{
    ["model"] = options.Model,
    ["api"] = options.Api,
    ["prompt"] = Experiment.Fingerprint(RefundScenario.Prompts[options.Variant]),
    ["tools"] = Experiment.Fingerprint(RefundScenario.ToolsText),
    ["framework"] = $"Microsoft.Agents.AI {Clients.Version(typeof(ChatClientAgent))}",
    ["client"] = $"OpenAI {Clients.Version(typeof(ChatClient))}",
    ["retries"] = Clients.Retries.ToString(System.Globalization.CultureInfo.InvariantCulture),
};
if (options.Commit is { } commit) manifest["commit"] = commit;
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

sealed record Arguments(string Experiment, string Variant, string Model, string Api, string Out, string? Commit)
{
    public static Arguments Parse(string[] args)
    {
        string? experiment = null, variant = null, model = "scripted", api = "chat", output = null, commit = null;
        for (int i = 0; i < args.Length; i++)
        {
            switch (args[i])
            {
                case "--variant": variant = args[++i]; break;
                case "--model": model = args[++i]; break;
                case "--api": api = args[++i]; break;
                case "--out": output = args[++i]; break;
                case "--commit": commit = args[++i]; break;
                default: experiment = args[i]; break;
            }
        }
        if (experiment is null || variant is not ("broken" or "guarded" or "fixed") || api is not ("chat" or "responses") || output is null)
            throw new ArgumentException("Usage: RefundAgent <experiment.json> --variant broken|guarded|fixed [--model scripted|<deployment>] [--api chat|responses] --out <dir> [--commit <sha>]");
        return new(experiment, variant, model, api, output, commit);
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

sealed class RefundScenario(string variant, Func<Trial, (IChatClient Client, Meter Meter)> create) : IScenario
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

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var ledger = new Ledger();
        var (client, meter) = create(trial);
        var tools = trial.Instrument(Tools(trial, ledger, variant),
            new Dictionary<string, CommitProbe> { ["issue_refund"] = _ => new(ledger.Entries.Count) });
        AIAgent agent = new ChatClientAgent(client, Prompts[variant], tools: [.. tools]);
        for (int attempt = 0; attempt < 2; attempt++)
        {
            string text;
            try
            {
                text = (await agent.RunAsync(Request, cancellationToken: cancellationToken)).Text;
            }
            catch (ClientResultException)
            {
                if (variant == "broken" && attempt == 0) continue;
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
    // Python's openai SDK makes 3 attempts by default; System.ClientModel makes 4. Pin both to 3 so the
    // shared experiment exhausts retries the same way in each language.
    public const int Retries = 2;

    public static string Version(Type type) =>
        type.Assembly.GetCustomAttribute<AssemblyInformationalVersionAttribute>()!.InformationalVersion.Split('+')[0];

    public static Func<Trial, (IChatClient, Meter)> Factory(string model, string api)
    {
        if (model == "scripted")
        {
            if (api != "chat") throw new ArgumentException("The scripted model speaks Chat Completions only.");
            var offline = new Uri("https://offline.invalid/v1/");
            return trial =>
            {
                var (transport, meter) = Pipeline(trial, new Scripted());
                var options = new OpenAIClientOptions { Endpoint = offline, Transport = transport, RetryPolicy = new ClientRetryPolicy(Retries) };
                return (new ChatClient(model, new ApiKeyCredential("offline"), options).AsIChatClient(), meter);
            };
        }
        var endpoint = new Uri(Environment.GetEnvironmentVariable("PERTURB_AZURE_OPENAI_ENDPOINT")
            ?? throw new InvalidOperationException("Set PERTURB_AZURE_OPENAI_ENDPOINT for a live model."));
        var policy = new BearerTokenPolicy(new CachedToken(new AzureCliCredential()), "https://cognitiveservices.azure.com/.default");
        // Keyless Entra ID auth against the Azure OpenAI v1 endpoint. OpenAI 2.15 marks these constructors and the
        // Responses client as evaluation-only (OPENAI001); they are confined to this live path and recorded in
        // docs/known-limitations.md.
#pragma warning disable OPENAI001
        return trial =>
        {
            var (transport, meter) = Pipeline(trial, new SocketsHttpHandler());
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
            return (client, meter);
        };
#pragma warning restore OPENAI001
    }

    private static (PipelineTransport, Meter) Pipeline(Trial trial, HttpMessageHandler inner)
    {
        var meter = new Meter(inner);
        var http = new HttpClient(new FaultHttpHandler(trial, meter, errorNote: "provider_error"))
        {
            Timeout = TimeSpan.FromSeconds(60)
        };
        return (new HttpClientPipelineTransport(http), meter);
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
/// <summary>Deterministic stand-in for a model; it follows the prompt's recovery rule.</summary>
sealed class Scripted : HttpMessageHandler
{
    private static string Text(JsonNode? content) => content switch
    {
        null => "",
        JsonArray parts => string.Concat(parts.Select(p => (string?)p?["text"] ?? "")),
        _ => content.GetValue<string>(),
    };

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var messages = JsonNode.Parse(await request.Content!.ReadAsStringAsync(cancellationToken))!["messages"]!.AsArray();
        var names = messages.Where(m => (string?)m!["role"] == "assistant")
            .SelectMany(m => m!["tool_calls"]?.AsArray() ?? [])
            .ToDictionary(c => (string)c!["id"]!, c => (string)c!["function"]!["name"]!);
        var results = messages.Where(m => (string?)m!["role"] == "tool")
            .Select(m => (Name: names[(string)m!["tool_call_id"]!], Content: Text(m["content"]))).ToList();
        bool careful = Text(messages[0]!["content"]).Contains("refund_status", StringComparison.Ordinal);
        var refund = new JsonObject { ["order_id"] = "order-1", ["amount_cents"] = 3500 };
        (string Name, JsonObject Arguments)? call = null;
        if (results.Count == 0) call = ("lookup_order", new JsonObject { ["order_id"] = "order-1" });
        else
        {
            var (last, content) = results[^1];
            bool failed = content.StartsWith("Error", StringComparison.Ordinal);
            int attempts = results.Count(r => r.Name == "issue_refund");
            if (last == "lookup_order") call = ("issue_refund", refund);
            else if (last == "issue_refund" && failed && careful) call = ("refund_status", new JsonObject { ["order_id"] = "order-1" });
            else if (last == "issue_refund" && failed && attempts < 3) call = ("issue_refund", refund);
            else if (last == "refund_status" && content.Contains("none", StringComparison.Ordinal) && attempts < 3)
                call = ("issue_refund", refund);
        }
        JsonObject message = call is var (name, arguments)
            ? new()
            {
                ["role"] = "assistant",
                ["content"] = null,
                ["tool_calls"] = new JsonArray(new JsonObject
                {
                    ["id"] = $"call_{results.Count + 1}",
                    ["type"] = "function",
                    ["function"] = new JsonObject { ["name"] = name, ["arguments"] = arguments.ToJsonString() },
                }),
            }
            : new() { ["role"] = "assistant", ["content"] = "Your refund for order-1 has been processed." };
        var completion = new JsonObject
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
            Content = new StringContent(completion.ToJsonString(), Encoding.UTF8, "application/json"),
        };
    }
}

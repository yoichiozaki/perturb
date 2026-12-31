using System.ClientModel;
using System.ClientModel.Primitives;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Chat;
using OpenAI.Responses;
using Perturb.Adapters;
using Xunit;

namespace Perturb.Extensions.AI.Tests;

/// <summary>
/// Parallel tool calls (ADR 0067): the model asks in one answer to release the unit that order 2 holds and to hold one
/// for order 1, and the framework runs both calls at once. The adapter runs them as one gather in the model's order,
/// so a search can make the release wait until the hold is done. The same cases as the parallel harness tests in
/// integrations/agents/test_adapters.py.
/// </summary>
public sealed class ParallelHarnessTests
{
    private const string Oversold = "No unit is held without stock";
    private const string Prompt = "Hold a unit for order 1";

    public sealed class Stock
    {
        public int Units { get; set; }

        public HashSet<int> Held { get; } = [2];

        public int Releases { get; set; }

        public int Holds { get; set; }

        public int Oversold { get; set; }
    }

    private static ScriptStep ReleaseAndHold(Turn turn) => turn.Results.Count == 0
        ? new ToolCall[]
        {
            new("release", new() { ["order"] = 2 }),
            new("hold", new() { ["order"] = 1 }),
        }
        : "Order 1 is held.";

    private static IChatClient Client(string api, HttpMessageHandler handler)
    {
        var transport = new HttpClientPipelineTransport(new HttpClient(handler));
        var endpoint = new Uri("https://scripted.invalid/v1/");
        var credential = new ApiKeyCredential("offline");
#pragma warning disable OPENAI001 // The Responses client is marked for evaluation.
        return api == "chat"
            ? new ChatClient("m", credential, new OpenAIClientOptions
            {
                Endpoint = endpoint,
                Transport = transport,
                RetryPolicy = new ClientRetryPolicy(0),
            }).AsIChatClient()
            : new ResponsesClient(credential, new ResponsesClientOptions
            {
                Endpoint = endpoint,
                Transport = transport,
                RetryPolicy = new ClientRetryPolicy(0),
            }).AsIChatClient("m");
#pragma warning restore OPENAI001
    }

    private static Harness<Stock, AIAgent> Build(string api = "chat", bool fixedHold = false, bool concurrent = true)
    {
        AIAgent Agent(Stock env, Wiring<Stock> wiring)
        {
            List<AITool> tools =
            [
                AIFunctionFactory.Create((int order) =>
                {
                    if (!env.Held.Remove(order)) return "not held";
                    env.Units += 1;
                    env.Releases += 1;
                    return "released";
                }, "release", "Release the unit an order holds."),
                AIFunctionFactory.Create((int order) =>
                {
                    // The broken ledger trusts the model to release before it holds.
                    if (fixedHold && env.Units < 1) return "backorder";
                    env.Units -= 1;
                    if (env.Units < 0) env.Oversold += 1;
                    env.Held.Add(order);
                    env.Holds += 1;
                    return "held";
                }, "hold", "Hold a unit for an order."),
            ];
            var model = new ScriptedModel(ReleaseAndHold);
            return new ChatClientAgent(
                wiring.Chat(Client(api, wiring.Model(model)), client => client.AllowConcurrentInvocation = concurrent),
                "You hold stock for orders.", tools: tools);
        }

        var harness = Harness.Attach<Stock, AIAgent>(Agent, () => new Stock(),
            (agent, prompt, ct) => agent.RunAsync(prompt, cancellationToken: ct),
            new HarnessOptions<Stock>
            {
                Name = "stock",
                Framework = "Microsoft Agent Framework",
                Commits = new Dictionary<string, Func<Stock, object?>>
                {
                    ["release"] = env => env.Releases,
                    ["hold"] = env => env.Holds,
                },
            });
        harness.Invariant(Oversold, env => env.Oversold, atMost: 0);
        harness.Goal("Order 1 is held", env => env.Held.Contains(1));
        return harness;
    }

    [Theory]
    [InlineData("chat")]
    [InlineData("responses")]
    public async Task ParallelCallsRunAsAGatherThatASearchReorders(string api)
    {
        var found = await Build(api).ExploreAsync(Prompt);
        Assert.Equal("violation", found.Verdict);
        var e = found.Exploration!;
        var control = Assert.Single(e.Baseline, t => t.Arm == "control");
        var calls = control.Events.Where(ev => ev.Kind == "call").Select(ev => (ev.Name, ev.Gather == true)).ToArray();
        Assert.Contains(("release", true), calls);
        Assert.Contains(("hold", true), calls);
        var group = found.Groups.ToDictionary(g => g.Title)[$"{Oversold}, after a fault on release"];
        Assert.Contains("defer on release #1", group.Findings.Select(f => f.Trigger));
        // Deferring the hold changes nothing: the release has gone first.
        var violated = e.Candidates.Where(c => c.Verdict == "violation").SelectMany(c => c.Faults)
            .Select(f => (f.Kind, f.Operation)).ToHashSet();
        Assert.Contains(("defer", "release"), violated);
        Assert.DoesNotContain(("defer", "hold"), violated);
        // A failed model call still leaves the request without an answer.
        var fixedFound = await Build(api, fixedHold: true).ExploreAsync(Prompt);
        Assert.Equal(["The request gets an answer, after a fault on model"], fixedFound.Groups.Select(g => g.Title));
        var faults = (await Build(api).CapabilitiesAsync()).Faults;
        Assert.Contains(("Reordered parallel tool calls (defer)",
            "supported when the framework runs an answer's tool calls at once"), faults);
    }

    [Fact]
    public async Task ParallelCallsRunOneAfterAnotherOfferNoDefer()
    {
        // The negative control: a client that runs an answer's calls one after another gives the search nothing to
        // reorder.
        var found = await Build(concurrent: false).ExploreAsync(Prompt);
        var e = found.Exploration!;
        var control = Assert.Single(e.Baseline, t => t.Arm == "control");
        Assert.DoesNotContain(control.Events, ev => ev.Gather == true);
        Assert.DoesNotContain(e.Candidates.SelectMany(c => c.Faults), f => f.Kind == "defer");
    }
}

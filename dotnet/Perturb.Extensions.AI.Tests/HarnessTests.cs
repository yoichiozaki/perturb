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
/// The harness attached to an agent built on Microsoft Agent Framework, as production builds it (ADR 0037): the model
/// client on <c>wiring.Model</c>, the tool loop on <c>wiring.Chat</c>, and the scripted model behind the real OpenAI
/// SDK.
/// </summary>
public sealed class HarnessTests
{
    private const string Once = "A plan is changed at most once";

    public sealed class Plans
    {
        public List<string> Changes { get; } = [];
    }

    // Read the plan, change it, and try the change once more if the tool reported an error: the agent cannot tell a
    // lost reply from a failure.
    private static ScriptStep Naive(Turn turn)
    {
        if (turn.Tools.Contains("refund") && turn.Called("refund") == 0) return new ToolCall("refund");
        if (turn.Called("get_plan") == 0) return new ToolCall("get_plan", new() { ["customer"] = "c-1" });
        int changes = turn.Called("change_plan");
        if (changes == 0 || (changes == 1 && turn.Last?.Text.StartsWith("Error", StringComparison.Ordinal) == true))
            return new ToolCall("change_plan", new() { ["customer"] = "c-1", ["plan"] = "max" });
        return "Your plan is changed.";
    }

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

    private static Harness<Plans, AIAgent> Build(string api, List<ScriptedModel>? models = null, bool refund = false)
    {
        AIAgent Agent(Plans env, Wiring<Plans> wiring)
        {
            var model = new ScriptedModel(Naive);
            models?.Add(model);
            List<AITool> tools =
            [
                AIFunctionFactory.Create((string customer) => "basic", "get_plan", "Read the customer's plan."),
                AIFunctionFactory.Create((string customer, string plan) =>
                {
                    env.Changes.Add(plan);
                    return "changed";
                }, "change_plan", "Change the customer's plan."),
            ];
            // A tool the agent adds after discovery would run unobserved.
            if (refund && !wiring.Discovering)
                tools.Add(AIFunctionFactory.Create(() => "refunded", "refund", "Refund the customer."));
            return new ChatClientAgent(wiring.Chat(Client(api, wiring.Model(model))), "You change plans.",
                tools: tools);
        }

        var harness = Harness.Attach<Plans, AIAgent>(Agent, () => new Plans(),
            (agent, prompt, ct) => agent.RunAsync(prompt, cancellationToken: ct),
            new HarnessOptions<Plans>
            {
                Name = "plans",
                Framework = "Microsoft Agent Framework",
                Reads = ["get_plan"],
                Commits = new Dictionary<string, Func<Plans, object?>> { ["change_plan"] = env => env.Changes.Count },
            });
        harness.Invariant(Once, env => env.Changes.Count, atMost: 1);
        harness.Goal("The plan is changed", env => env.Changes.Count >= 1);
        return harness;
    }

    [Fact]
    public async Task DiscoveryReadsTheToolsOfTheFirstRequestWithoutReachingTheModel()
    {
        List<ScriptedModel> models = [];
        var found = await Build("chat", models).CapabilitiesAsync();
        Assert.Equal([("get_plan", OperationKind.Read), ("change_plan", OperationKind.Write)],
            found.Tools.Select(c => (c.Tool.Name, c.Capability)));
        var read = found.Tools[0].Tool;
        Assert.Equal("Read the customer's plan.", read.Description);
        Assert.True(read.Parameters!.Value.GetProperty("properties").TryGetProperty("customer", out _));
        Assert.Equal(["model"], found.Seams);
        Assert.DoesNotContain(found.Gaps, g => g.Contains("model", StringComparison.Ordinal));
        Assert.Equal(0, Assert.Single(models).Requests);
    }

    [Theory]
    [InlineData("chat")]
    [InlineData("responses")]
    public async Task ExplorationThroughTheFrameworkFindsTheLostReply(string api)
    {
        var found = await Build(api).ExploreAsync("Move c-1 to max");
        Assert.Equal("violation", found.Verdict);
        Assert.Equal(["Every fault, alone", "Tool faults, combined"], found.Stages.Select(s => s.Title));
        var groups = found.Groups.ToDictionary(g => g.Title);
        var group = groups[$"{Once}, after a fault on change_plan"];
        Assert.Equal("response_loss on change_plan #1", group.Findings[0].Trigger);
        Assert.Contains("change_plan committed", group.Findings[0].Steps);
        // Without retries, a failed model call ends the request in the framework's exception: the request gets no
        // answer.
        var crash = groups["The request gets an answer, after a fault on model"].Findings[0];
        Assert.StartsWith("the request handler raised ", crash.Violations[0].Actual, StringComparison.Ordinal);
        // The model's own faults run alone; when tool faults are combined the model passes through unobserved.
        var (first, second) = (found.Stages[0].Exploration, found.Stages[1].Exploration);
        Assert.Contains("malformed_arguments", first.Candidates.SelectMany(c => c.Faults).Select(f => f.Kind));
        Assert.DoesNotContain(second.Candidates.SelectMany(c => c.Evidence).SelectMany(r => r.Events),
            e => e.Name == "model");
        Assert.Contains(second.Candidates, c => c.Faults.Count == 2);
        Assert.True(second.Complete);
        Assert.DoesNotContain(second.Candidates, c => c.Verdict == "incomplete");
    }

    [Fact]
    public async Task AToolTheAgentDidNotOfferWhenDiscoveredEndsTheArmAsInfrastructureError()
    {
        var result = await Build("chat", refund: true).RunAsync("Move c-1 to max", [new Fault("get_plan", "fail")]);
        Assert.Equal(["Infrastructure Error"], result.Run.Results.Select(r => r.Outcome).Distinct());
    }
}

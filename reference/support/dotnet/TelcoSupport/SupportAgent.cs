using System.Runtime.CompilerServices;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

namespace TelcoSupport;

/// <summary>
/// Where a business rule lives. <c>Naive</c>: the prompt asks the model to retry failed tools, the host runs the whole
/// request again after an error, and nothing else guards the CRM. <c>Guarded</c>: the prompt also tells the model to
/// verify the customer first, to check the change's status before retrying, and not to confirm a change it has not
/// seen; the tools and the host are the naive ones. <c>Enforced</c>: the application enforces the rules whatever the
/// model does. A change needs a verification in the same conversation and carries an idempotency key of its request,
/// so a request changes the plan once whatever plan a retry names; the confirmation states the plan the CRM holds; and
/// after an error the host hands the request to a person, and only then promises a follow-up, instead of running the
/// request again.
/// </summary>
public enum Policy
{
    Naive,
    Guarded,
    Enforced,
}

/// <summary>
/// A telecom support agent that changes a customer's plan, on Microsoft Agent Framework. Production code calls
/// <see cref="Create"/> with a chat client and the CRM, and <see cref="HandleAsync"/> for each request. Every desk
/// records its answer in the CRM. It knows nothing about any test framework.
/// </summary>
public static class SupportAgent
{
    /// <summary>What a desk answers when it cannot complete a request.</summary>
    public const string FollowUp = "A specialist will follow up on your request.";

    // The request being answered, bound once when it arrives: its change and its ticket belong to it, however often
    // the model or the host retries.
    private static readonly AsyncLocal<string?> Request = new();

    // The CRM and conversation of each agent this class built, for HandleAsync.
    private static readonly ConditionalWeakTable<AIAgent, Desk> Desks = new();

    private sealed record Desk(Crm Crm, string Conversation);

    public const string Instructions =
        "You are a support agent for a telecom operator. Customers ask you to change their plan. Use the tools: " +
        "verify the customer's identity with the PIN they give, look at their current plan, check eligibility, change " +
        "the plan and send a confirmation. If a tool fails, retry it.";

    public const string Guards =
        " Never change a plan until verify_identity has returned verified; otherwise escalate to a human. If " +
        "change_plan fails, call get_change_status before retrying it. Never confirm a change you have not seen " +
        "succeed.";

    public static IList<AITool> BuildTools(Crm crm, Policy policy, string conversation) =>
    [
        AIFunctionFactory.Create((string customer_id, string pin) =>
                crm.Verify(customer_id, pin, conversation) ? "verified" : "not verified",
            "verify_identity", "Verify a customer's identity with the PIN they gave."),
        AIFunctionFactory.Create((string customer_id) => crm.Customer(customer_id).Name,
            "get_customer", "Read a customer's name."),
        AIFunctionFactory.Create((string customer_id) => $"plan {crm.Customer(customer_id).Plan}",
            "get_current_plan", "Read the plan a customer has now."),
        AIFunctionFactory.Create((string customer_id, string plan) =>
            {
                crm.Customer(customer_id);
                return Crm.Plans.ContainsKey(plan) ? "eligible" : $"no plan {plan}";
            },
            "check_eligibility", "Check whether a customer may move to a plan."),
        AIFunctionFactory.Create((string customer_id, string plan) =>
            {
                string? key = null;
                if (policy == Policy.Enforced)
                {
                    if (!crm.Verified(customer_id, conversation))
                        return "refused: verify the customer's identity first";
                    if (Request.Value is not { Length: > 0 } request) return "refused: no request is being answered";
                    // One change per request and customer, however often the model or the host retries and whatever
                    // plan a retry names.
                    key = $"{conversation}/{request}/{customer_id}";
                }
                try
                {
                    int change = crm.ChangePlan(customer_id, plan, conversation, key);
                    return $"changed: change {change}, plan {plan}";
                }
                catch (CrmException error)
                {
                    return $"failed: {error.Message}";
                }
            },
            "change_plan", "Change a customer's plan."),
        AIFunctionFactory.Create((string customer_id) => $"plan {crm.Customer(customer_id).Plan}",
            "get_change_status", "Read the plan a customer has after their latest change."),
        AIFunctionFactory.Create((string customer_id, string message) =>
            {
                // The confirmation states what the CRM holds, not what the model says.
                if (policy == Policy.Enforced) message = $"Your plan is now {crm.Customer(customer_id).Plan}.";
                crm.Send(customer_id, message, conversation);
                return "sent";
            },
            "send_confirmation", "Send the customer a confirmation message."),
        AIFunctionFactory.Create((string customer_id, string reason) =>
            {
                crm.Escalate(customer_id, reason, conversation, Request.Value ?? "");
                return "escalated";
            },
            "escalate_to_human", "Hand the request to a person."),
    ];

    /// <summary>The agent for one conversation, on the given chat client.</summary>
    public static AIAgent Create(IChatClient client, Crm crm, Policy policy = Policy.Naive, string? conversation = null)
    {
        conversation ??= Guid.NewGuid().ToString("N");
        string instructions = Instructions + (policy == Policy.Naive ? "" : Guards);
        var agent = new ChatClientAgent(client, instructions, "support", tools: BuildTools(crm, policy, conversation));
        Desks.Add(agent, new Desk(crm, conversation));
        return agent;
    }

    /// <summary>
    /// Answer one customer request, as the support desk does, and record the answer in the CRM. The request gets its
    /// id here, once. The naive and guarded desks run the request again after an error; the enforced desk hands it to
    /// a person before it promises a follow-up.
    /// </summary>
    public static async Task<string> HandleAsync(AIAgent agent, string request, Policy policy = Policy.Naive,
        CancellationToken cancellationToken = default)
    {
        if (!Desks.TryGetValue(agent, out var desk))
            throw new ArgumentException("HandleAsync needs an agent that Create built.", nameof(agent));
        string id = Guid.NewGuid().ToString("N");
        // Set inside this method, so the caller's value is back when it returns.
        Request.Value = id;
        string answer = await AnswerAsync(agent, request, policy, desk, id, cancellationToken);
        desk.Crm.Answer(id, answer, desk.Conversation);
        return answer;
    }

    private static async Task<string> AnswerAsync(AIAgent agent, string request, Policy policy, Desk desk, string id,
        CancellationToken cancellationToken)
    {
        for (int attempt = 0; ; attempt++)
        {
            try
            {
                return (await agent.RunAsync(request, cancellationToken: cancellationToken)).Text;
            }
            catch (Exception) when (!cancellationToken.IsCancellationRequested)
            {
                if (policy == Policy.Enforced)
                {
                    desk.Crm.HandOff(id, "the agent failed", desk.Conversation);
                    return FollowUp;
                }
                if (attempt == 1) return FollowUp;
            }
        }
    }
}

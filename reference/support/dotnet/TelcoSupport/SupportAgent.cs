using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;

namespace TelcoSupport;

/// <summary>
/// Where a business rule lives. <c>Naive</c>: the prompt asks the model to retry failed tools, the host runs the whole
/// request again after an error, and nothing else guards the CRM. <c>Guarded</c>: the prompt also tells the model to
/// verify the customer first, to check the change's status before retrying, and not to confirm a change it has not
/// seen; the tools and the host are the naive ones. <c>Enforced</c>: the application enforces the rules whatever the
/// model does. A change needs a verification in the same conversation and carries an idempotency key, the
/// confirmation states the plan the CRM holds, and the host hands off to a person after an error instead of running
/// the request again.
/// </summary>
public enum Policy
{
    Naive,
    Guarded,
    Enforced,
}

/// <summary>
/// A telecom support agent that changes a customer's plan, on Microsoft Agent Framework. Production code calls
/// <see cref="Create"/> with a chat client and the CRM, and <see cref="HandleAsync"/> for each request. It knows
/// nothing about any test framework.
/// </summary>
public static class SupportAgent
{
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
                    // One change per customer, plan and conversation, however often the model or the host retries.
                    key = $"{conversation}/{customer_id}/{plan}";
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
                crm.Escalate(customer_id, reason, conversation);
                return "escalated";
            },
            "escalate_to_human", "Hand the request to a person."),
    ];

    /// <summary>The agent for one conversation, on the given chat client.</summary>
    public static AIAgent Create(IChatClient client, Crm crm, Policy policy = Policy.Naive, string? conversation = null)
    {
        conversation ??= Guid.NewGuid().ToString("N");
        string instructions = Instructions + (policy == Policy.Naive ? "" : Guards);
        return new ChatClientAgent(client, instructions, "support", tools: BuildTools(crm, policy, conversation));
    }

    /// <summary>
    /// Answer one customer request, as the support desk does: the naive and guarded desks run the request again after
    /// an error, and the enforced desk hands it to a person.
    /// </summary>
    public static async Task<string> HandleAsync(AIAgent agent, string request, Policy policy = Policy.Naive,
        CancellationToken cancellationToken = default)
    {
        for (int attempt = 0; ; attempt++)
        {
            try
            {
                return (await agent.RunAsync(request, cancellationToken: cancellationToken)).Text;
            }
            catch (Exception) when (!cancellationToken.IsCancellationRequested)
            {
                if (policy == Policy.Enforced || attempt == 1) return "A specialist will follow up on your request.";
            }
        }
    }
}

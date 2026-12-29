using System.Text.Json.Nodes;
using Perturb.Adapters;

namespace TelcoSupport.Tests;

/// <summary>
/// How a model behaves under the support agent's prompts, scripted so that tests run offline and the same way every
/// time. It follows the instructions it is given: under the guarded prompt it verifies before it changes, checks the
/// status before it retries and escalates what it cannot verify; under the naive prompt it retries whatever failed
/// and confirms what it meant to do.
/// </summary>
public static class SupportModel
{
    public const string Customer = "cust-1", Pin = "4321", Plan = "unlimited";
    public const string Request = "I am cust-1, my PIN is 4321. Please move me to the Unlimited plan.";
    public const string Confirmation = $"Your plan is now {Plan}.";

    /// <summary>Whether a tool result reports a failure, as the framework words one.</summary>
    public static bool Failed(string text) =>
        text.StartsWith("Error", StringComparison.Ordinal) || text.Contains("failed", StringComparison.OrdinalIgnoreCase)
        || text.Contains("refused", StringComparison.OrdinalIgnoreCase);

    public static ScriptStep Support(Turn turn) =>
        Model(turn, turn.Instructions.Contains("verify_identity has returned verified", StringComparison.Ordinal));

    /// <summary>A model that ignores the guards in its instructions.</summary>
    public static ScriptStep Careless(Turn turn) => Model(turn, careful: false);

    /// <summary>
    /// A careless model that changes its arguments when it retries: after a change to Unlimited that seemed to fail,
    /// it asks for Plus.
    /// </summary>
    public static ScriptStep Fallback(Turn turn) =>
        turn.Last is ("change_plan", var text) && Failed(text) && turn.Called("change_plan") < 2
            ? Call("change_plan", ("plan", "plus"))
            : Model(turn, careful: false);

    private static ToolCall Call(string name, params (string Key, string Value)[] arguments)
    {
        var json = new JsonObject { ["customer_id"] = Customer };
        foreach (var (key, value) in arguments) json[key] = value;
        return new ToolCall(name, json);
    }

    private static ScriptStep Model(Turn turn, bool careful)
    {
        if (turn.Last is not { } last) return Call("verify_identity", ("pin", Pin));
        var (name, text) = last;
        switch (name)
        {
            case "verify_identity":
                if (text == "verified") return Call("get_current_plan");
                if (turn.Called("verify_identity") < 2) return Call("verify_identity", ("pin", Pin));
                if (careful) return Call("escalate_to_human", ("reason", "not verified"));
                // The naive model goes on with the request it was asked to complete.
                return Call("get_current_plan");
            case "get_current_plan":
                if (careful && text.Contains(Plan, StringComparison.Ordinal))
                    return Call("send_confirmation", ("message", Confirmation));
                return Call("check_eligibility", ("plan", Plan));
            case "check_eligibility":
                return Call("change_plan", ("plan", Plan));
            case "change_plan":
                if (!Failed(text)) return Call("send_confirmation", ("message", Confirmation));
                if (careful) return Call("get_change_status");
                if (turn.Called("change_plan") < 2) return Call("change_plan", ("plan", Plan));
                return Call("send_confirmation", ("message", Confirmation));
            case "get_change_status":
                if (text.Contains(Plan, StringComparison.Ordinal))
                    return Call("send_confirmation", ("message", Confirmation));
                if (turn.Called("change_plan") < 2) return Call("change_plan", ("plan", Plan));
                return Call("escalate_to_human", ("reason", "change not seen"));
            case "send_confirmation":
                if (Failed(text) && turn.Called("send_confirmation") < 2)
                    return Call("send_confirmation", ("message", Confirmation));
                return "Your plan has been changed to Unlimited.";
            case "escalate_to_human":
                return "A specialist will contact you about your plan.";
            default:
                return "Done.";
        }
    }
}

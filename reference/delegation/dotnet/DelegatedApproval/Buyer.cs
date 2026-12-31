using System.Text.Json;
using A2A;

namespace DelegatedApproval;

/// <summary>How a buyer reads a task that did not complete.</summary>
public enum Policy
{
    /// <summary>Reads a canceled, failed or unfinished task as permission to start a fresh one, once.</summary>
    Naive,

    /// <summary>
    /// Opens a new session with the ledger and reads the request's status first: a debited request is done, and a
    /// fresh task starts only when the ledger has no debit. When it cannot read the ledger, it stops and leaves the
    /// request to a person.
    /// </summary>
    Verified,
}

/// <summary>
/// What the buyer decided, <c>approved</c>, <c>failed</c> or <c>unknown</c>, and the end of each task it started, as
/// a state name such as <c>completed</c>, or <c>error</c> when the exchange failed.
/// </summary>
public sealed record Outcome(string Decision, IReadOnlyList<string> Ends);

/// <summary>
/// The buyer agent of a purchasing department. It delegates a purchase request to the approvals agent over A2A,
/// confirms the request when the approvals agent asks for input, and reads the task's end. Production code calls
/// <see cref="Create"/> with an A2A client of the approvals agent and a way to open a session with the ledger's MCP
/// server, and <see cref="PurchaseAsync"/> for each request. The policies differ only after a task that did not
/// complete.
/// </summary>
public sealed class Buyer(A2AClient agent, Connect ledger, Policy policy)
{
    /// <summary>A buyer starts at most this many tasks for one request.</summary>
    public const int Tasks = 2;

    public static Buyer Create(A2AClient agent, Connect ledger, Policy policy = Policy.Naive) =>
        new(agent, ledger, policy);

    public async Task<Outcome> PurchaseAsync(string request, int amount, CancellationToken cancellationToken = default)
    {
        List<string> ends = [];
        for (int n = 0; n < Tasks; n++)
        {
            var end = await DelegateAsync(request, amount, cancellationToken);
            ends.Add(end);
            if (end == "completed") return new("approved", ends);
            if (policy == Policy.Verified)
            {
                bool debited;
                try
                {
                    debited = await DebitedAsync(request, cancellationToken);
                }
                catch (Exception) when (!cancellationToken.IsCancellationRequested)
                {
                    // Without the ledger, a fresh task could pay twice.
                    return new("unknown", ends);
                }
                if (debited) return new("approved", ends);
            }
        }
        return new("failed", ends);
    }

    /// <summary>Start a task for the request, confirm it when asked, and return how the task ended.</summary>
    public async Task<string> DelegateAsync(string request, int amount, CancellationToken cancellationToken)
    {
        try
        {
            var task = await SayAsync($"approve {request} {amount}", null, cancellationToken);
            if (Ended(task) == "input_required") task = await SayAsync($"approved {request}", task, cancellationToken);
            return Ended(task);
        }
        catch (Exception) when (!cancellationToken.IsCancellationRequested)
        {
            return "error";
        }
    }

    private async Task<AgentTask?> SayAsync(string text, AgentTask? task, CancellationToken cancellationToken)
    {
        var message = new Message
        {
            MessageId = Guid.NewGuid().ToString("N"),
            Role = Role.User,
            Parts = [Part.FromText(text)],
            TaskId = task?.Id,
            ContextId = task?.ContextId,
        };
        var answer = await agent.SendMessageAsync(new SendMessageRequest { Message = message }, cancellationToken);
        return answer.Task;
    }

    /// <summary>Whether the ledger has a debit for the request, read in a new session.</summary>
    public async Task<bool> DebitedAsync(string request, CancellationToken cancellationToken)
    {
        await using var session = await ledger(cancellationToken);
        var result = await session.CallToolAsync("status", new Dictionary<string, object?> { ["request"] = request },
            cancellationToken: cancellationToken);
        return Approvals.TextOf(result) == Ledger.Debited;
    }

    /// <summary>A task's state in lower case with words joined by an underscore, such as <c>input_required</c>.</summary>
    public static string Ended(AgentTask? task) =>
        task is null ? "error" : JsonNamingPolicy.SnakeCaseLower.ConvertName(task.Status.State.ToString());
}

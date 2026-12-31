using System.Collections.Concurrent;
using System.Globalization;
using A2A;
using ModelContextProtocol.Client;
using CallToolResult = ModelContextProtocol.Protocol.CallToolResult;
using TextContentBlock = ModelContextProtocol.Protocol.TextContentBlock;

namespace DelegatedApproval;

/// <summary>Opens a session with the ledger's MCP server.</summary>
public delegate Task<McpClient> Connect(CancellationToken cancellationToken);

/// <summary>
/// The approvals agent of a purchasing department, served over Agent2Agent (A2A). A buyer sends it a purchase request,
/// <c>approve &lt;request&gt; &lt;amount&gt;</c>; it asks the buyer to confirm (the task waits for input), and when the
/// buyer answers <c>approved &lt;request&gt;</c> in the same task, it debits the ledger through the ledger's MCP server
/// and completes the task with the debit's id.
/// </summary>
public sealed class Approvals(Connect connect) : IAgentHandler
{
    // Each waiting task's request and amount.
    private readonly ConcurrentDictionary<string, (string Request, int Amount)> asked = new();

    /// <summary>The text of a tool's first content block.</summary>
    public static string TextOf(CallToolResult result) =>
        result.Content.FirstOrDefault() is TextContentBlock block
            ? block.Text
            : throw new InvalidOperationException("The tool answered no text");

    public async Task ExecuteAsync(RequestContext context, AgentEventQueue eventQueue,
        CancellationToken cancellationToken)
    {
        var updater = new TaskUpdater(eventQueue, context.TaskId, context.ContextId);
        var text = (context.UserText ?? "").Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries);
        Message Said(string words) => new()
        {
            Role = Role.Agent,
            MessageId = Guid.NewGuid().ToString("N"),
            ContextId = context.ContextId,
            TaskId = context.TaskId,
            Parts = [Part.FromText(words)],
        };
        if (!context.IsContinuation)
        {
            await updater.SubmitAsync(cancellationToken: cancellationToken);
            if (text is not ["approve", var request, var amount] ||
                !int.TryParse(amount, NumberStyles.None, CultureInfo.InvariantCulture, out var cents))
            {
                await updater.FailAsync(Said("rejected: send approve <request> <amount>"),
                    cancellationToken: cancellationToken);
                return;
            }
            asked[context.TaskId] = (request, cents);
            await updater.RequireInputAsync(Said($"confirm {request}"), cancellationToken: cancellationToken);
            return;
        }
        if (!asked.TryGetValue(context.TaskId, out var waiting))
            throw new InvalidOperationException($"No request waits in task {context.TaskId}");
        if (text is not ["approved", var confirmed] || confirmed != waiting.Request)
        {
            await updater.RequireInputAsync(Said($"confirm {waiting.Request}"), cancellationToken: cancellationToken);
            return;
        }
        asked.TryRemove(context.TaskId, out _);
        string debit;
        await using (var ledger = await connect(cancellationToken))
        {
            debit = TextOf(await ledger.CallToolAsync("debit", new Dictionary<string, object?>
            {
                ["request"] = waiting.Request,
                ["amount"] = waiting.Amount,
            }, cancellationToken: cancellationToken));
        }
        await updater.AddArtifactAsync([Part.FromText(debit)], cancellationToken: cancellationToken);
        await updater.CompleteAsync(cancellationToken: cancellationToken);
    }

    public Task CancelAsync(RequestContext context, AgentEventQueue eventQueue, CancellationToken cancellationToken) =>
        throw new InvalidOperationException("An approval cannot be canceled");
}

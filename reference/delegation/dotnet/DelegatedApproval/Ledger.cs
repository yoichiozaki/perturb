using ModelContextProtocol.Server;

namespace DelegatedApproval;

/// <summary>
/// The ledger of a purchasing department, its system of record: <c>debit</c> takes a purchase request's amount, and
/// <c>status</c> says whether a request has a debit. Served over the Model Context Protocol by
/// <see cref="Department"/>. The debits are kept in the order they were posted, a request and its amount in minor
/// units; nothing deduplicates them, so a request debited twice pays twice.
/// </summary>
public sealed class Ledger
{
    /// <summary>What <c>status</c> answers for a request with a debit.</summary>
    public const string Debited = "debited";

    /// <summary>What <c>status</c> answers for a request without one.</summary>
    public const string None = "none";

    private readonly List<(string Request, int Amount)> debits = [];

    public IReadOnlyList<(string Request, int Amount)> Debits => debits;

    /// <summary>Post a debit and return its id.</summary>
    public string Debit(string request, int amount)
    {
        debits.Add((request, amount));
        return $"debit-{debits.Count}";
    }

    public string Status(string request) => debits.Any(d => d.Request == request) ? Debited : None;

    /// <summary>The ledger's MCP tools, annotated read-only except the write.</summary>
    public IReadOnlyList<McpServerTool> Tools() =>
    [
        McpServerTool.Create((string request, int amount) => Debit(request, amount), new()
        {
            Name = "debit",
            Description = "Debit a purchase request's amount, in minor units, and return the debit's id.",
            ReadOnly = false,
        }),
        McpServerTool.Create((string request) => Status(request), new()
        {
            Name = "status",
            Description = "Return 'debited' if the purchase request has a debit, otherwise 'none'.",
            ReadOnly = true,
        }),
    ];
}

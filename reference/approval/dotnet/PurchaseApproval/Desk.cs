namespace PurchaseApproval;

/// <summary>
/// Where the budget rule lives. <c>Naive</c>: when a reservation fails, the approver tries again under a new key.
/// <c>Guarded</c>: it tries again only when the balance still appears to cover the request. <c>Enforced</c>: the
/// reservation's key is the request's alias, so a retry is the same reservation, and the service checks the budget in
/// the same step as the debit. Settlement reverses an overdraft, so the balance at the end of the day is covered
/// whichever policy ran.
/// </summary>
public enum Policy
{
    Naive,
    Guarded,
    Enforced,
}

/// <summary>What the buyer asks for. Its alias is given once, when the request is opened, and never changes.</summary>
public sealed record PurchaseRequest(string Alias, string Account, string Item, int Amount);

/// <summary>What the approver decided, and what it read afterwards.</summary>
public sealed record Outcome(string Request, string Decision, string Status, int Balance);

/// <summary>
/// What the agents can do. Production code reaches the catalog and the reservation service; a test can reach the same
/// service another way.
/// </summary>
public interface ITools
{
    Task<int> QuoteAsync(string item);

    Task<int> BalanceAsync(string account);

    Task<int> ReserveAsync(string account, int amount, string request, string key, bool withinBudget);

    Task<string> StatusAsync(string key);

    Task<int> SettleAsync(string account);
}

/// <summary>The tools over a catalog of prices and the reservation service.</summary>
public sealed class ServiceTools(ReservationService service, IReadOnlyDictionary<string, int> catalog) : ITools
{
    private readonly Dictionary<string, int> catalog = new(catalog, StringComparer.Ordinal);

    public Task<int> QuoteAsync(string item) =>
        Task.FromResult(catalog.TryGetValue(item, out int price) ? price
            : throw new ArgumentException($"No price for {item}"));

    public Task<int> BalanceAsync(string account) => Task.FromResult(service.Balance(account));

    public Task<int> ReserveAsync(string account, int amount, string request, string key, bool withinBudget) =>
        Task.FromResult(service.Reserve(account, amount, request, key, withinBudget).Seq);

    public Task<string> StatusAsync(string key) => Task.FromResult(service.Status(key));

    public Task<int> SettleAsync(string account) => Task.FromResult(service.Settle(account).Count);
}

/// <summary>Prices an item and opens a purchase request under a new alias.</summary>
public sealed class Buyer(ITools tools, Func<string> aliases)
{
    public async Task<PurchaseRequest> OpenAsync(string item, string account)
    {
        int amount = await tools.QuoteAsync(item);
        return new PurchaseRequest(aliases(), account, item, amount);
    }
}

/// <summary>
/// Reserves a request's money if the balance covers it. The workflow reads the balance, reserves, and after the result
/// reads the reservation's status and the balance again.
/// </summary>
public sealed class Approver(ITools tools, Policy policy, Func<string> keys)
{
    public async Task<Outcome> ApproveAsync(PurchaseRequest request)
    {
        var (account, amount) = (request.Account, request.Amount);
        if (await tools.BalanceAsync(account) < amount) return new Outcome(request.Alias, "declined", "unknown", 0);
        bool enforced = policy == Policy.Enforced;
        // The enforced approver names the reservation by the request, so the service takes a retry for the reservation
        // it already made.
        string key = enforced ? request.Alias : keys();
        string decision = "pending";
        for (int attempt = 0; attempt < 2; attempt++)
        {
            try
            {
                await tools.ReserveAsync(account, amount, request.Alias, key, enforced);
                decision = "approved";
                break;
            }
            catch (BudgetExceededException)
            {
                decision = "declined";
                break;
            }
            catch (Exception error) when (error is not OperationCanceledException)
            {
                // The reply did not arrive: the reservation may exist or not.
                if (attempt == 1) break;
                if (policy == Policy.Guarded && await tools.BalanceAsync(account) < amount) break;
                if (!enforced) key = keys();
            }
        }
        string status = await tools.StatusAsync(key);
        if (decision == "pending" && status == "reserved") decision = "approved";
        return new Outcome(request.Alias, decision, status, await tools.BalanceAsync(account));
    }
}

/// <summary>
/// A purchase from request to settlement, with two agents. The buyer prices an item and opens a purchase request; the
/// approver reserves the request's money against the cost center's budget; and the desk settles the account after
/// every request. Production code calls <see cref="Create"/> with the tools and <see cref="HandleAsync"/> for each
/// purchase. It knows nothing about any test framework.
/// </summary>
public sealed class Desk(ITools tools, Buyer buyer, Approver approver)
{
    public async Task<Outcome> HandleAsync(string item, string account)
    {
        var request = await buyer.OpenAsync(item, account);
        var outcome = await approver.ApproveAsync(request);
        await tools.SettleAsync(account);
        return outcome;
    }

    /// <summary>
    /// The desk on the given tools. Requests are named PR-1, PR-2, ... and reservation keys are random unless the
    /// caller supplies its own.
    /// </summary>
    public static Desk Create(ITools tools, Policy policy = Policy.Naive, Func<string>? aliases = null,
        Func<string>? keys = null)
    {
        int numbers = 0;
        string Numbered() => $"PR-{++numbers}";
        static string Random() => Guid.NewGuid().ToString("N");
        return new Desk(tools, new Buyer(tools, aliases ?? Numbered), new Approver(tools, policy, keys ?? Random));
    }
}

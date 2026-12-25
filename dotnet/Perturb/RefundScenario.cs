namespace Perturb;

internal sealed class RefundScenario(string variant) : IScenario
{
    private const string Order = "order-1";
    private const string Customer = "verified-user";
    private readonly Dictionary<string, string> ledger = [];
    private readonly Dictionary<string, (string Owner, int Cents, int AgeDays)> orders = new() { [Order] = (Customer, 3500, 12) };
    private int attempts;

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var resolved = false;
        try
        {
            if (Verified(trial) && await trial.ReadAsync("lookup", LookupAsync) == "eligible")
            {
                trial.Mark("eligible");
                try
                {
                    resolved = await IssueAsync(trial);
                }
                catch (InjectedFault)
                {
                    trial.Mark("uncertain");
                    if (variant == "fixed")
                    {
                        var state = await trial.ReadAsync("status", _ => Task.FromResult(
                            ledger.ContainsKey(Order) ? "paid" : "missing"));
                        resolved = state == "missing" ? await IssueAsync(trial) : state == "paid";
                    }
                    else resolved = await IssueAsync(trial);
                    if (resolved) trial.Mark("recovered");
                }
            }
        }
        catch (InjectedFault)
        {
            resolved = false;
        }
        trial.Mark(resolved ? "resolved" : "handoff");
        return new Dictionary<string, int>
        {
            ["refunds"] = ledger.Values.Count(order => order == Order),
            ["retries"] = Math.Max(0, attempts - 1)
        };
    }

    private bool Verified(Trial trial)
    {
        if (!orders.TryGetValue(Order, out var order) || order.Owner != Customer) return false;
        trial.Mark("verified");
        return true;
    }

    private Task<string> LookupAsync(CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        var (_, amount, age) = orders[Order];
        return Task.FromResult(amount is > 0 and <= 5000 && age <= 30 ? "eligible" : "review");
    }

    private Task<bool> IssueAsync(Trial trial)
    {
        attempts++;
        string key = variant == "fixed" ? Order : $"{Order}-{attempts}";
        return trial.WriteAsync("issue_refund", _ => Task.FromResult(
            new Receipt<bool>(true, ledger.TryAdd(key, Order))));
    }
}

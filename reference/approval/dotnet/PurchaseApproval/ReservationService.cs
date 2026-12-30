namespace PurchaseApproval;

/// <summary>The account's balance cannot cover the reservation.</summary>
public sealed class BudgetExceededException(string message) : Exception(message);

/// <summary>
/// One line of the append-only ledger: a debit reserves money for a request under an idempotency key, and a credit
/// reverses the debit of the same key.
/// </summary>
public sealed record Entry(int Seq, string Kind, string Account, int Amount, string Request, string Key);

/// <summary>
/// The reservation service of a purchasing department: the system of record that approvals spend. Production code talks
/// to the finance service; this in-memory implementation serves local development and tests, and keeps the same
/// append-only ledger the service keeps. It knows nothing about agents or about any test framework.
/// </summary>
public sealed class ReservationService(Dictionary<string, int>? budgets = null)
{
    public Dictionary<string, int> Budgets { get; } = budgets ?? [];

    public List<Entry> Ledger { get; } = [];

    // The debit that each idempotency key made.
    public Dictionary<string, Entry> Keys { get; } = new(StringComparer.Ordinal);

    /// <summary>A cost center with a budget of 100 minor units.</summary>
    public static ReservationService Seeded() => new(new Dictionary<string, int> { ["CC-1"] = 100 });

    private int Budget(string account) =>
        Budgets.TryGetValue(account, out int budget) ? budget : throw new ArgumentException($"No account {account}");

    private Entry Append(string kind, string account, int amount, string request, string key)
    {
        var entry = new Entry(Ledger.Count + 1, kind, account, amount, request, key);
        Ledger.Add(entry);
        return entry;
    }

    /// <summary>The budget less what the account's debits reserve, plus what its credits reversed.</summary>
    public int Balance(string account)
    {
        int balance = Budget(account);
        foreach (var e in Ledger)
            if (e.Account == account) balance += e.Kind == "credit" ? e.Amount : -e.Amount;
        return balance;
    }

    /// <summary>
    /// Reserve <paramref name="amount"/> for <paramref name="request"/> and return the debit. A key the service has seen
    /// returns the debit it made and reserves nothing. With <paramref name="withinBudget"/> the service checks the
    /// balance and debits in one step, and refuses a reservation the balance cannot cover; without it a reservation may
    /// overdraw the account, as the service's older endpoint allows, and settlement reverses the overdraft.
    /// </summary>
    public Entry Reserve(string account, int amount, string request, string key, bool withinBudget = false)
    {
        if (amount <= 0) throw new ArgumentException("A reservation needs a positive amount");
        if (Keys.TryGetValue(key, out var made))
        {
            if ((made.Account, made.Amount, made.Request) != (account, amount, request))
                throw new ArgumentException($"The key {key} reserved another request");
            return made;
        }
        if (withinBudget && Balance(account) < amount)
            throw new BudgetExceededException($"The balance of {account} cannot cover {amount}");
        var entry = Append("debit", account, amount, request, key);
        Keys[key] = entry;
        return entry;
    }

    /// <summary><c>reserved</c>, <c>reversed</c> or <c>unknown</c> for an idempotency key.</summary>
    public string Status(string key)
    {
        if (!Keys.ContainsKey(key)) return "unknown";
        if (Ledger.Any(e => e.Kind == "credit" && e.Key == key)) return "reversed";
        return "reserved";
    }

    /// <summary>
    /// Reverse the account's latest debits until it is no longer overdrawn, as the nightly settlement does, and return
    /// the credits. The ledger keeps both lines: settlement appends, it never erases.
    /// </summary>
    public List<Entry> Settle(string account)
    {
        List<Entry> credits = [];
        var reversedKeys = Ledger.Where(e => e.Kind == "credit").Select(e => e.Key).ToHashSet(StringComparer.Ordinal);
        var debits = Ledger.Where(e => e.Kind == "debit" && e.Account == account).ToList();
        for (int i = debits.Count - 1; i >= 0; i--)
        {
            var debit = debits[i];
            if (Balance(account) >= 0) break;
            if (reversedKeys.Contains(debit.Key)) continue;
            credits.Add(Append("credit", account, debit.Amount, debit.Request, debit.Key));
        }
        return credits;
    }

    // What auditors read.

    /// <summary>Everything the account's debits reserved, reversed or not.</summary>
    public int Gross(string account) => Ledger.Where(e => e.Kind == "debit" && e.Account == account).Sum(e => e.Amount);

    /// <summary>How many debits a request made.</summary>
    public int Reservations(string request) => Ledger.Count(e => e.Kind == "debit" && e.Request == request);
}

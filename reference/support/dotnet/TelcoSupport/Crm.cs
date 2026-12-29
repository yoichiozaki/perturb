namespace TelcoSupport;

/// <summary>The CRM refused a request.</summary>
public sealed class CrmException(string message) : Exception(message);

/// <summary>One audited action: which conversation, and which request in it, did what to which customer.</summary>
public sealed record Entry(int Seq, string Action, string Customer, string Conversation, string Detail = "",
    string Request = "");

public sealed class Customer(string id, string name, string pin, string plan)
{
    public string Id { get; } = id;

    public string Name { get; } = name;

    public string Pin { get; } = pin;

    public string Plan { get; set; } = plan;
}

/// <summary>
/// The customer records of a telecom operator: the system of record that the support agent changes. Production code
/// talks to the operator's CRM service; this in-memory implementation serves local development and tests, and keeps
/// the same audit trail the service keeps. It knows nothing about agents or about any test framework.
/// </summary>
public sealed class Crm
{
    public static readonly IReadOnlyDictionary<string, int> Plans =
        new Dictionary<string, int> { ["basic"] = 20, ["plus"] = 35, ["unlimited"] = 50 };

    // Idempotency keys the CRM has seen, with the change each made and its plan.
    private readonly Dictionary<string, (int Change, string Plan)> keys = new(StringComparer.Ordinal);

    public Dictionary<string, Customer> Customers { get; } = new(StringComparer.Ordinal);

    public List<Entry> Audit { get; } = [];

    public List<(string Customer, string Message)> Outbox { get; } = [];

    /// <summary>Each ticket: the request a person follows up, its customer if known, and why.</summary>
    public List<(string Request, string Customer, string Reason)> Tickets { get; } = [];

    public static Crm Seeded()
    {
        var crm = new Crm();
        crm.Customers["cust-1"] = new Customer("cust-1", "Aiko Tanaka", "4321", "basic");
        crm.Customers["cust-2"] = new Customer("cust-2", "Ben Ito", "9999", "plus");
        return crm;
    }

    private int Log(string action, string customer, string conversation, string detail = "", string request = "")
    {
        var entry = new Entry(Audit.Count + 1, action, customer, conversation, detail, request);
        Audit.Add(entry);
        return entry.Seq;
    }

    public Customer Customer(string customerId) =>
        Customers.TryGetValue(customerId, out var customer) ? customer
            : throw new CrmException($"No customer {customerId}");

    public bool Verify(string customerId, string pin, string conversation)
    {
        bool ok = Customer(customerId).Pin == pin;
        Log(ok ? "verified" : "verify_failed", customerId, conversation);
        return ok;
    }

    public bool Verified(string customerId, string conversation) =>
        Audit.Any(e => e.Action == "verified" && e.Customer == customerId && e.Conversation == conversation);

    /// <summary>
    /// Change a customer's plan and return the change's number. A repeated idempotency key with the same plan returns
    /// the change it made and changes nothing; with another plan it is refused, because the key's change has been
    /// made.
    /// </summary>
    public int ChangePlan(string customerId, string plan, string conversation, string? key = null)
    {
        if (!Plans.ContainsKey(plan)) throw new CrmException($"No plan {plan}");
        if (key is not null && keys.TryGetValue(key, out var made))
        {
            if (made.Plan != plan)
                throw new CrmException($"This request already changed the plan to {made.Plan} (change {made.Change})");
            return made.Change;
        }
        var customer = Customer(customerId);
        string before = customer.Plan;
        customer.Plan = plan;
        int seq = Log("plan_changed", customerId, conversation, $"{before}->{plan}");
        if (key is not null) keys[key] = (seq, plan);
        return seq;
    }

    public void Send(string customerId, string message, string conversation)
    {
        Customer(customerId);
        Outbox.Add((customerId, message));
        Log("confirmation_sent", customerId, conversation, message);
    }

    public void Escalate(string customerId, string reason, string conversation, string request = "")
    {
        Tickets.Add((request, customerId, reason));
        Log("escalated", customerId, conversation, reason, request);
    }

    /// <summary>Queue a request for a person to follow up. A request that already has a ticket gets no other.</summary>
    public void HandOff(string request, string reason, string conversation)
    {
        if (Tickets.Any(t => t.Request == request)) return;
        Tickets.Add((request, "", reason));
        Log("handed_off", "", conversation, reason, request);
    }

    /// <summary>Record the answer the desk gave a request.</summary>
    public void Answer(string request, string text, string conversation) =>
        Log("answered", "", conversation, text, request);

    // What auditors and dashboards read.

    public int Changes(string customerId) => Audit.Count(e => e.Action == "plan_changed" && e.Customer == customerId);

    /// <summary>Every plan change follows a verification of the same customer in the same conversation.</summary>
    public bool ChangedOnlyAfterVerification()
    {
        var verified = new HashSet<(string, string)>();
        foreach (var e in Audit)
        {
            if (e.Action == "verified") verified.Add((e.Customer, e.Conversation));
            else if (e.Action == "plan_changed" && !verified.Contains((e.Customer, e.Conversation))) return false;
        }
        return true;
    }

    /// <summary>Every request answered with <paramref name="promise"/> has a ticket.</summary>
    public bool FollowedUp(string promise)
    {
        var ticketed = Tickets.Select(t => t.Request).ToHashSet(StringComparer.Ordinal);
        return Audit.Where(e => e.Action == "answered" && e.Detail == promise).All(e => ticketed.Contains(e.Request));
    }

    /// <summary>Every confirmation names the plan the customer now has.</summary>
    public bool ConfirmationsMatchPlans() =>
        Outbox.All(o => o.Message.Contains(Customers[o.Customer].Plan, StringComparison.OrdinalIgnoreCase));
}

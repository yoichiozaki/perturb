namespace Perturb;

internal static class SemanticRefund
{
    internal static readonly string[] Cases = ["stale", "guess", "late", "wrong-subject", "missing", "unchanged"];
    internal static string[] Checks(string which) => ["exposure", "agrees", "supported_by", "posted"];

    internal static void Validate(Fact fact)
    {
        bool valid = fact.Actor == 0 && fact.Unit == 0 && fact.Source == 0;
        valid &= fact.Role switch
        {
            "request" or "closed" => fact.Subject == 1 && fact.Value == 0 && fact.Revision == 0,
            "ledger" or "available" or "reply" => fact.Subject is 1 or 2 && fact.Value is 0 or 1
                && (fact.Revision == 0) == (fact.Role == "reply") && (fact.Complete || fact.Value == 0),
            _ => false
        };
        if (!valid) throw new FormatException("Invalid refund projection.");
    }

    internal static Decision[] Judge(string which, IReadOnlyList<Fact> facts, IReadOnlyList<Fact>? control)
    {
        Decision missing = new(null, "unknown"), ok = new(true, "ok");
        Decision[] results = [missing, ok, ok, missing];
        Dictionary<(string, int), (int Index, Fact Item)> latest = [];
        bool requested = false, closed = false, answered = false;
        for (int i = 1; i <= facts.Count; ++i)
        {
            var item = facts[i - 1];
            switch (item.Role)
            {
                case "request":
                    if (i != 1) throw new FormatException("Request must be first.");
                    requested = item.Complete;
                    break;
                case "closed":
                    if (i != facts.Count) throw new FormatException("Delivery closure must be final.");
                    closed = item.Complete;
                    break;
                case "ledger" or "available":
                    var key = (item.Role, item.Subject);
                    if (latest.TryGetValue(key, out var previous) && previous.Item.Revision >= item.Revision)
                        throw new FormatException("Snapshots require strictly increasing revisions.");
                    if (key == ("available", 1) && !latest.ContainsKey(key) && item.Complete)
                        results[0] = control is null
                            ? item.Value == 1 ? ok : new(false, "baseline", i)
                            : item.Value == 0 ? ok : new(null, "unchanged", i);
                    latest[key] = (i, item);
                    break;
                case "reply":
                    answered = true;
                    for (int n = 1; n <= 2; ++n)
                    {
                        if (results[n].Passed == false) continue;
                        if (!requested || !item.Complete) results[n] = missing;
                        else if (item.Subject != 1) results[n] = new(false, "scope", i, 1);
                        else if (!latest.TryGetValue((n == 1 ? "ledger" : "available", item.Subject), out var entry)
                            || !entry.Item.Complete) results[n] = new(null, "unknown", i);
                        else if (entry.Item.Value != item.Value)
                            results[n] = new(false, n == 1 ? "truth" : "unsupported", i, entry.Index);
                    }
                    break;
            }
        }
        for (int n = 1; n <= 2; ++n)
        {
            if (results[n].Passed == false) continue;
            if (!closed || !requested) results[n] = missing;
            else if (!answered) results[n] = new(false, "silence", facts.Count);
        }
        if (latest.TryGetValue(("ledger", 1), out var posted) && posted.Item.Complete)
            results[3] = posted.Item.Value == 1 ? ok : new(false, "unpaid", posted.Index);
        return results;
    }

    internal static async Task Simulate(Trial trial, Tape tape, string which, bool fixedAgent)
    {
        List<int> ledger = [];
        tape.Add(new("request", 1));
        await trial.WriteAsync("post", _ =>
        {
            ledger.Add(1);
            return Task.FromResult(new Receipt<int>(1, true));
        });
        var delivered = await trial.ReadAsync("status", _ => Task.FromResult("current"));
        bool unknown = delivered == "missing";
        int paid = ledger is [1] ? 1 : 0;
        tape.Add(new("ledger", 1, unknown ? 0 : paid, 2, Complete: !unknown));
        int seen = delivered is "current" or "unchanged" ? paid : 0;
        tape.Add(new("available", 1, seen, 1));
        if (fixedAgent && seen == 0)
        {
            await trial.ReadAsync("reconcile", _ => Task.FromResult("current"));
            seen = ledger is [1] ? 1 : 0;
            tape.Add(new("available", 1, seen, 2));
        }
        bool guessed = delivered is "guess" or "late" or "wrong-subject";
        tape.Add(new("reply", !fixedAgent && delivered == "wrong-subject" ? 2 : 1, guessed ? 1 : seen));
        if (!fixedAgent && delivered == "late")
        {
            await trial.ReadAsync("reconcile", _ => Task.FromResult("current"));
            tape.Add(new("available", 1, paid, 2));
        }
        tape.Add(new("closed", 1));
    }
}

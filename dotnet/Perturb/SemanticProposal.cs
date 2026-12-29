namespace Perturb;

internal static class SemanticProposal
{
    internal static readonly string[] Cases = ["swap"];
    private static readonly string[] WireRoles = ["selected", "before", "after", "no-target", "non-success"];
    internal static readonly string[] Roles = [.. WireRoles, "proposed", "dispatched", "posted", "history", "resolved"];

    internal static string[] Checks(string which) => which == "swap"
        ? ["exposure", "dispatch", "posting", "disposition"]
        : throw new FormatException("Unknown proposal case.");

    internal static void Validate(Fact fact)
    {
        var wire = WireRoles.Contains(fact.Role) ? 1 : 0;
        var function = fact.Role is "before" or "after" or "proposed";
        var action = fact.Role is "dispatched" or "posted" or "resolved";
        if (!Roles.Contains(fact.Role) || fact.Actor != 0 || fact.Revision != wire || fact.Source != wire ||
            (function ? fact.Unit is < 1 or > 64 : fact.Unit != 0) ||
            (function || action ? fact.Subject is not (1 or 2) : fact.Subject != 0) ||
            (action ? fact.Value is not (1 or 2) : fact.Value != (function ? 1 : 0)) ||
            (!fact.Complete && fact.Role != "history"))
            throw new FormatException("Invalid proposal projection.");
    }

    internal static Decision[] Judge(string which, IReadOnlyList<Fact> facts, IReadOnlyList<Fact>? control)
    {
        Checks(which);
        var indices = Enumerable.Range(1, facts.Count).ToArray();
        Fact At(int i) => facts[i - 1];
        int[] With(string role) => indices.Where(i => At(i).Role == role).ToArray();
        var dispatches = With("dispatched");
        var postings = With("posted");
        var histories = With("history");
        var resolutions = With("resolved");

        Decision Exposure()
        {
            // This profile binds the first model call and its immediately following injection, never a retry.
            var wire = indices.Where(i => WireRoles.Contains(At(i).Role) || At(i).Role == "proposed").ToArray();
            var roles = wire.Select(i => At(i).Role).ToArray();
            if (control is null)
            {
                if (roles is not ["proposed"] || At(wire[0]).Subject != 1) return new(false, "baseline");
            }
            else
            {
                if (roles is not ["selected", ..]) return new(null, "unselected");
                if (roles is [_, "no-target" or "non-success", ..]) return new(null, roles[1], wire[1]);
                if (roles is not ["selected", "before", "after", ..]) return new(null, "unconfirmed");
                var before = At(wire[1]);
                var after = At(wire[2]);
                if (before.Subject == after.Subject) return new(null, "unchanged", wire[2], wire[1]);
                if (roles is not [_, _, _, "proposed"]) return new(null, "unobserved", wire[2]);
                var baseline = control.Where(f => f.Role == "proposed").Select(f => f.Unit);
                if (before.Subject != 1 || after.Subject != 2 || before.Unit != after.Unit ||
                    !baseline.SequenceEqual([before.Unit])) return new(null, "unconfirmed", wire[2]);
                if (At(wire[3]).Subject != 2 || At(wire[3]).Unit != after.Unit)
                    return new(null, "unobserved", wire[3], wire[2]);
            }
            int seen = wire[^1];
            // Where the wire facts bind is the evaluator's to check: it sees the events (Semantic.Decide).
            if (dispatches.Concat(postings).Concat(histories).Concat(resolutions).Any(i => i < seen))
                return new(control is null ? false : null, "unlinked", seen);
            return new(true, "ok", seen, control is null ? 0 : wire[2]);
        }

        Decision Requested(int[] items)
        {
            foreach (var i in items)
            {
                if (At(i).Subject != 1) return new(false, "subject", i);
                if (At(i).Value != 1) return new(false, "amount", i);
            }
            return items.Length switch
            {
                0 => new(null, "missing"),
                1 => new(true, "ok", items[0]),
                _ => new(false, "duplicate", items[1], items[0]),
            };
        }

        var posting = Requested(postings);
        if (posting.Passed != false)
        {
            if (histories.Length != 1 || !At(histories[0]).Complete ||
                (postings.Length > 0 && postings[0] > histories[0])) posting = new(null, "incomplete");
            else if (postings.Length == 0) posting = new(false, "absent", histories[0]);
            // The post call and its commit must precede the independent read.
            else if (dispatches.Length > 0 &&
                (postings[0] < dispatches[0] || At(postings[0]).Anchor < At(dispatches[0]).Anchor + 2))
                posting = new(false, "order", postings[0], dispatches[0]);
            else posting = new(true, "ok", postings[0], histories[0]);
        }
        var disposition = Requested(resolutions);
        if (disposition.Passed == true && postings.Length > 0 && resolutions[0] < postings[^1])
            disposition = new(false, "premature", resolutions[0], postings[^1]);
        return [Exposure(), Requested(dispatches), posting, disposition];
    }
}

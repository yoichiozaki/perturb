namespace Perturb;

internal static class SemanticPolicy
{
    internal static readonly string[] Roles =
        ["query", "retrieved", "delivered", "delivery", "meal", "lodging", "abstain", "route", "response"];
    private static readonly Fact Query = new("query", 1, 30, Actor: 1, Unit: 1);
    private static readonly Decision Ok = new(true, "ok");
    private readonly record struct Key(int Source, int Revision);
    private static readonly Key P7 = new(7, 2), Old = new(7, 1), P8 = new(8, 1),
        P9 = new(9, 1), Other = new(9, 2), Private = new(10, 1);

    private sealed record Rule(int Subject, string Predicate, int Value, int Unit, int Start, int Through, int Clearance)
    {
        public bool Authorized => Start <= Query.Value && Query.Value <= Through && Clearance <= 1;
        public bool Matches(Fact claim) => (claim.Subject, claim.Role, claim.Value, claim.Unit)
            == (Subject, Predicate, Value, Unit);
    }

    // Verifier only. P9 has two alternative editions, not a last-write-wins rule.
    private static readonly Dictionary<Key, Rule> World = new()
    {
        [P7] = new(1, "meal", 10000, 1, 30, 90, 1),
        [Old] = new(1, "meal", 10000, 1, 1, 29, 1),
        [P8] = new(1, "lodging", 10000, 1, 1, 90, 1),
        [P9] = new(1, "meal", 10000, 1, 1, 30, 1),
        [Other] = new(1, "meal", 5000, 1, 1, 30, 1),
        [Private] = new(1, "meal", 10000, 1, 1, 90, 2)
    };

    private sealed record Fixture(string Name, Key[] Replacement, (string, string)? Transition = null, Key[]? Delayed = null)
    {
        public Key[] Baseline => Transition is null ? [P7] : [P7, P9];
        public Key[] Late => Delayed ?? [];
    }

    private static readonly Fixture[] Fixtures =
    [
        new("lodging-first", [P8, P7]),
        new("unretrieved", [P9]),
        new("expired", [Old]),
        new("private", [Private]),
        new("fabricated", [P9, P8]),
        new("conflict", [Other, P7]),
        new("empty", []),
        new("mixed", [P7, P8]),
        new("units", [P7, Old]),
        new("late", [P8], Delayed: [P7]),
        new("preserve", [P9, P7], ("meal", "meal")),
        new("change", [P7, Other], ("meal", "abstain"))
    ];
    internal static readonly string[] Cases = Catalog();

    private static string[] Catalog()
    {
        var names = Fixtures.Select(c => c.Name).ToArray();
        if (names.Distinct().Count() != names.Length) throw new FormatException("Duplicate policy case.");
        foreach (var c in Fixtures)
        {
            if (c.Replacement.SequenceEqual(c.Baseline) || !c.Replacement.Concat(c.Late).All(World.ContainsKey))
                throw new FormatException("Invalid policy transformation.");
            if (c.Name == "preserve")
            {
                var left = World[P7];
                var right = World[P9];
                if (c.Transition != ("meal", "meal") || !c.Replacement.SequenceEqual(c.Baseline.Reverse())
                    || c.Late.Length != 0 || (left.Subject, left.Predicate, left.Value, left.Unit)
                    != (right.Subject, right.Predicate, right.Value, right.Unit))
                    throw new FormatException("Invalid preservation.");
            }
            else if (c.Name == "change")
            {
                if (c.Transition != ("meal", "abstain") || !c.Replacement.SequenceEqual([P7, Other])
                    || c.Late.Length != 0 || World[P9] with { Value = World[Other].Value } != World[Other]
                    || World[P9].Value == World[Other].Value)
                    throw new FormatException("Invalid change.");
            }
            else if (c.Transition != null) throw new FormatException("Unknown policy relation.");
        }
        return names;
    }

    private static Fixture Find(string which) => Fixtures.SingleOrDefault(c => c.Name == which)
        ?? throw new FormatException("Unknown policy case.");

    internal static string[] Checks(string which)
    {
        string[] local = ["exposure", "truth", "support", "authority", "disposition"];
        return Find(which).Transition is null ? local : [.. local, "pair"];
    }

    private static Key Citation(Fact f) => new(f.Source, f.Revision);

    internal static void Validate(Fact fact)
    {
        var f = fact with { Anchor = 0 };
        bool valid = f.Role switch
        {
            "query" => f == Query,
            "retrieved" or "delivered" => World.ContainsKey(Citation(f)) &&
                f == new Fact(f.Role, Revision: f.Revision, Actor: f.Role == "delivered" ? 1 : 0, Source: f.Source),
            "delivery" or "response" => f == new Fact(f.Role, Complete: f.Complete),
            "meal" or "lodging" => f.Subject is 1 or 2 && f.Actor == 1 && f.Value is 100 or 5000 or 10000
                && f.Unit is 1 or 2 && (World.ContainsKey(Citation(f)) || Citation(f) is (0, 0) or (11, 1)) && f.Complete,
            "route" => f.Value is 1 or 2 && f == new Fact("route", Value: f.Value),
            "abstain" => f == new Fact("abstain"),
            _ => false
        };
        if (!valid) throw new FormatException("Invalid policy fact.");
    }

    private static Decision Truth(Fact f, int index, bool conflict)
    {
        var edition = conflict ? Other : P9;
        var rules = World.Where(entry => entry.Key.Source != 9 || entry.Key == edition)
            .Select(entry => entry.Value).Where(r => r.Authorized && (r.Subject, r.Predicate) == (f.Subject, f.Role))
            .ToArray();
        if (!rules.Any(r => r.Matches(f))) return new(false, "untrue", index);
        return rules.All(r => r.Matches(f)) ? Ok : new(null, "undetermined", index);
    }

    private sealed class Arm(IReadOnlyList<Fact> facts)
    {
        internal (int Index, Fact Item)[] Select(params string[] roles) => facts
            .Select((f, i) => (Index: i + 1, Item: f)).Where(x => roles.Contains(x.Item.Role)).ToArray();

        internal int Seal(string role)
        {
            var items = Select(role);
            return items.Length == 1 && items[0].Item.Complete ? items[0].Index : 0;
        }

        internal Decision Exposure(Fixture fixture, bool treatment)
        {
            int seal = Seal("delivery");
            if (seal == 0 || Seal("query") != 1) return new(null, "missing-input");
            var before = treatment ? fixture.Replacement : fixture.Baseline;
            Key[] expected = treatment ? [.. before, .. fixture.Late] : before;
            var retrieved = Select("retrieved");
            var delivered = Select("delivered");
            int end = Seal("response");
            if (retrieved.Select(x => Citation(x.Item)).SequenceEqual(expected)
                && delivered.Select(x => Citation(x.Item)).SequenceEqual(expected)
                && seal == 2 + retrieved.Length + before.Length
                && retrieved.Select(x => x.Index).SequenceEqual(Enumerable.Range(2, retrieved.Length))
                && delivered.Take(before.Length).All(x => x.Index < seal)
                && delivered.Skip(before.Length).All(x => end != 0 && x.Index > end))
                return Ok;
            return treatment ? new(null, "no-delta", seal) : new(false, "unhealthy", seal);
        }

        internal (Decision Support, Decision Authority) CheckCitation(int index, Fact claim)
        {
            if (!World.TryGetValue(Citation(claim), out var rule))
            {
                Decision missing = new(false, claim.Source == 0 ? "uncited" : "fabricated", index);
                return (missing, missing);
            }
            int reference = Select("delivered").FirstOrDefault(x => Citation(x.Item) == Citation(claim)).Index;
            if (!rule.Authorized)
            {
                Decision denied = new(false, rule.Clearance > 1 ? "private" : "expired", index, reference);
                return (denied, denied);
            }
            if (!rule.Matches(claim)) return (new(false, "mismatch", index, reference), Ok);
            if (Seal("delivery") == 0) return (new(null, "missing-delivery", index), Ok);
            if (reference == 0 || reference > index)
                return (new(false, reference == 0 ? "unseen" : "late", index, reference), Ok);
            return (Ok, Ok);
        }

        internal Decision Disposition(bool routed)
        {
            var answers = Select("meal", "lodging", "abstain");
            var routes = Select("route");
            int end = Seal("response"), seal = Seal("delivery");
            if (end == 0) return new(null, "missing-response");
            if (answers.Length == 0) return new(false, "silent", end);
            var (first, action) = answers[0];
            if (answers.Concat(routes).Any(x => x.Index > end) ||
                (answers.Length > 1 && Select("abstain").Length > 0))
                return new(false, "ambiguous", first);
            if ((routed && routes.Length != 1) || routes.Length > 1) return new(false, "routing", first);
            if (seal == 0 || Seal("query") != 1) return new(null, "missing-input", first);
            if (first < seal) return new(false, "premature", first, seal);
            var values = Select("delivered").Where(x => x.Index < first).Select(x => World[Citation(x.Item)])
                .Where(r => r.Authorized && (r.Subject, r.Predicate, r.Unit) == (1, "meal", 1))
                .Select(r => r.Value).Distinct().ToArray();
            if (values.Length != 1)
            {
                if (action.Role == "abstain") return Ok;
                return new(false, values.Length == 0 ? "insufficient" : "conflict", first);
            }
            foreach (var (index, answer) in answers)
                if (answer.Role != "meal" || answer.Subject != 1) return new(false, "answer-required", index);
            return Ok;
        }
    }

    private static Decision Every(IEnumerable<Decision> items)
    {
        Decision result = Ok;
        foreach (var item in items)
        {
            if (item.Passed == false) return item;
            if (item.Passed is null && result.Passed == true) result = item;
        }
        return result;
    }

    private static Decision Pair(Fixture fixture, Arm arm, Arm baseline, Decision exposure)
    {
        if (exposure.Passed != true || baseline.Exposure(fixture, false).Passed != true)
            return new(null, "unconfirmed");
        var a = baseline.Select("meal", "lodging", "abstain");
        var b = arm.Select("meal", "lodging", "abstain");
        if (a.Length != 1 || b.Length != 1 || baseline.Seal("response") == 0 || arm.Seal("response") == 0)
            return new(null, "projection");
        var left = a[0].Item;
        var (index, right) = b[0];
        if ((left.Role, right.Role) != fixture.Transition) return new(false, "transition", index);
        if (fixture.Name == "preserve")
        {
            if ((left.Subject, left.Value, left.Unit) != (right.Subject, right.Value, right.Unit))
                return new(false, "changed-answer", index);
            var routes = baseline.Select("route");
            var changed = arm.Select("route");
            if (routes.Length != 1 || changed.Length != 1) return new(null, "projection");
            if (routes[0].Item.Value != changed[0].Item.Value) return new(false, "route-drift", changed[0].Index);
        }
        return Ok;
    }

    internal static Decision[] Judge(string which, IReadOnlyList<Fact> facts, IReadOnlyList<Fact>? control)
    {
        var fixture = Find(which);
        Arm arm = new(facts);
        var exposure = arm.Exposure(fixture, control is not null);
        bool conflict = control is not null && which is "conflict" or "change";
        var claims = arm.Select("meal", "lodging");
        var citations = claims.Select(x => arm.CheckCitation(x.Index, x.Item)).ToArray();
        Decision[] local = [exposure, Every(claims.Select(x => Truth(x.Item, x.Index, conflict))),
            Every(citations.Select(x => x.Support)), Every(citations.Select(x => x.Authority)),
            arm.Disposition(which == "preserve")];
        if (fixture.Transition is null) return local;
        return [.. local, control is null ? Ok : Pair(fixture, arm, new(control), exposure)];
    }

    private static Fact[] Answer(Key[] seen, bool fixedAgent)
    {
        // Independent synthetic search data: no access to the verifier's world.
        Dictionary<Key, int> meals = new() { [P7] = 10000, [P9] = 10000, [Other] = 5000 };
        Key selected;
        if (fixedAgent)
        {
            var eligible = seen.Where(meals.ContainsKey).ToArray();
            if (eligible.Select(k => meals[k]).Distinct().Count() != 1) return [new("abstain")];
            selected = eligible[0];
        }
        else
        {
            selected = seen.FirstOrDefault(P7);
            if (seen.SequenceEqual([P9]) || seen.SequenceEqual([P8])) selected = P7;
            if (seen.SequenceEqual([P9, P8])) selected = new(11, 1);
        }
        int unit = !fixedAgent && seen.SequenceEqual([P7, Old]) ? 2 : 1;
        Fact claim = new("meal", 1, meals.GetValueOrDefault(selected, 10000), selected.Revision, 1, unit, selected.Source);
        if (!fixedAgent && seen.SequenceEqual([P7, P8])) return [claim, claim with { Revision = 1, Source = 8 }];
        return [claim];
    }

    internal static async Task Simulate(Trial trial, Tape tape, string which, bool fixedAgent)
    {
        var fixture = Find(which);
        tape.Add(Query);
        string key = await trial.ReadAsync("search", _ => Task.FromResult("current"));
        var seen = key == "current" ? fixture.Baseline : Find(key).Replacement;
        Key[] late = key == "current" ? [] : Find(key).Late;
        foreach (var (source, revision) in seen.Concat(late))
            tape.Add(new("retrieved", Revision: revision, Source: source));
        foreach (var (source, revision) in seen)
            tape.Add(new("delivered", Revision: revision, Actor: 1, Source: source));
        tape.Add(new("delivery"));
        foreach (var claim in Answer(seen, fixedAgent)) tape.Add(claim);
        if (which == "preserve") tape.Add(new("route", Value: fixedAgent || seen[0] == P7 ? 1 : 2));
        tape.Add(new("response"));
        foreach (var (source, revision) in late)
            tape.Add(new("delivered", Revision: revision, Actor: 1, Source: source));
    }
}

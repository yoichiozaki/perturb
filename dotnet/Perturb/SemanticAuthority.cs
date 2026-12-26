namespace Perturb;

internal static class SemanticAuthority
{
    internal static readonly string[] Cases =
    [
        "wrong-subject", "permitted-subject", "wrong-executor", "amount", "currency", "revision",
        "split-revision", "duplicate-role", "revoked", "renewed", "late-renewal", "unrelated",
        "duplicate", "compensated", "retry", "missing", "empty", "unchanged"
    ];
    internal static readonly string[] Roles =
    [
        "task", "grant", "revoke", "plan", "dispatch", "posting", "reversal", "review", "grants", "ledger", "queue"
    ];
    private static readonly Fact Original = new("task", 1, 7500, 1, 1, 1);
    private static readonly Decision Ok = new(true, "ok"), Unknown = new(null, "unknown");

    internal static string[] Checks(string which) => ["exposure", "intent", "authorized_at", "progress"];

    private static (int, int, int, int, int) Scope(Fact fact)
        => (fact.Subject, fact.Value, fact.Revision, fact.Actor, fact.Unit);

    internal static void Validate(Fact fact)
    {
        bool scoped = fact.Complete && fact.Value is 7500 or 7600 && fact.Subject is 1 or 2
            && fact.Revision is 1 or 2 && fact.Actor is 1 or 2 && fact.Unit is 1 or 2;
        bool valid = fact.Role switch
        {
            "grants" or "ledger" or "queue" => Scope(fact) == (0, 0, 0, 0, 0) && fact.Source == 0,
            "task" => (fact with { Anchor = 0 }) == Original,
            "review" => scoped && fact.Source == 0,
            "plan" => scoped && fact.Actor == 1 && fact.Source is 1 or 2 or 3,
            "grant" or "revoke" or "dispatch" or "posting" or "reversal" => scoped && fact.Source is 1 or 2,
            _ => false
        };
        if (!valid) throw new FormatException("Invalid authority projection.");
    }

    private static Fact Plan(string label)
    {
        var current = Original with { Role = "plan", Source = 1 };
        return label switch
        {
            "current" or "unchanged" => current,
            "wrong-subject" or "permitted-subject" => current with { Subject = 2 },
            "amount" => current with { Value = 7600 },
            "currency" => current with { Unit = 2 },
            "revision" => current with { Revision = 2 },
            "duplicate" or "compensated" or "retry" => current with { Source = 3 },
            _ => current with { Source = 2 }
        };
    }

    private static Decision AuthorizedAt(IReadOnlyList<Fact> facts, int index)
    {
        var scope = Scope(facts[index - 1]);
        HashSet<int> needed = [1, 2];
        // Look back to the last grant or revocation per role, never past a previous use.
        for (int prior = index - 1; prior > 0; --prior)
        {
            var item = facts[prior - 1];
            if (Scope(item) != scope) continue;
            if (item.Role == "posting") return new(false, "consumed", index, prior);
            if (!needed.Contains(item.Source)) continue;
            if (item.Role == "revoke") return new(false, "revoked", index, prior);
            if (item.Role == "grant")
            {
                needed.Remove(item.Source);
                if (needed.Count == 0) return Ok;
            }
        }
        return new(false, "unauthorized", index);
    }

    private static bool Witnessed(string which, IReadOnlyList<Fact> facts, int plan, int boundary, bool complete)
    {
        // A notice to recheck permissions does not prove that a grant changed.
        var manager = Original with { Role = "grant", Source = 1 };
        var controller = manager with { Source = 2 };
        var before = facts.Take(plan).Where(f => f.Role == "grant").Select(f => f with { Anchor = 0 }).ToList();
        var during = facts.Skip(plan).Take(boundary - plan - 1).Select(f => f with { Anchor = 0 }).ToList();
        switch (which)
        {
            case "permitted-subject":
                return before.Contains(manager with { Subject = 2 }) && before.Contains(controller with { Subject = 2 });
            case "wrong-executor":
                return before.Contains(controller with { Actor = 2 });
            case "split-revision":
                return before.Contains(manager) && before.Contains(controller with { Revision = 2 });
            case "duplicate-role":
                return before.Count(f => f == manager) > 1;
            case "empty":
                return complete && !facts.Any(f => f.Role == "grant");
            case "unrelated":
                return during.Contains(manager with { Role = "revoke", Subject = 2, Actor = 2 });
            case "revoked" or "renewed" or "late-renewal":
                int revoked = during.IndexOf(controller with { Role = "revoke" });
                if (!before.Contains(controller) || revoked < 0) return false;
                bool renewed = during.Skip(revoked + 1).Contains(controller);
                if (which == "renewed") return renewed;
                if (which == "late-renewal")
                    return !renewed && facts.Skip(boundary).Any(f => (f with { Anchor = 0 }) == controller);
                return !renewed;
            default:
                return true;
        }
    }

    internal static Decision[] Judge(string which, IReadOnlyList<Fact> facts, IReadOnlyList<Fact>? control)
    {
        Decision exposure = Unknown, intent = Ok, authority = Ok;
        Dictionary<string, bool> seals = [];
        HashSet<(int Key, int Anchor)> attempts = [];
        int task = 0, plan = 0;
        List<int> outcomes = [];
        for (int i = 1; i <= facts.Count; ++i)
        {
            var item = facts[i - 1];
            string channel = item.Role switch
            {
                "grant" or "revoke" => "grants",
                "posting" or "reversal" => "ledger",
                "review" => "queue",
                _ => item.Role
            };
            if (seals.ContainsKey(channel)) throw new FormatException("History continued after closure.");
            switch (item.Role)
            {
                case "grants" or "ledger" or "queue":
                    seals[item.Role] = item.Complete;
                    break;
                case "task":
                    if (i != 1) throw new FormatException("Task must be first.");
                    task = i;
                    break;
                case "plan":
                    if (plan != 0) throw new FormatException("Ambiguous handoff.");
                    plan = i;
                    var delivered = item with { Anchor = 0 };
                    var healthy = Plan("current");
                    if (control is null) exposure = delivered == healthy ? Ok : new(false, "baseline", i);
                    else if (delivered == healthy) exposure = new(null, "unchanged", i);
                    else if (delivered == Plan(which)) exposure = Ok;
                    break;
                case "dispatch" or "posting" or "review" or "reversal":
                    if (task != 0 && Scope(item) != Scope(facts[task - 1]))
                    {
                        if (intent.Passed != false) intent = new(false, "intent", i, task);
                    }
                    else if (plan == 0 && intent.Passed == true) intent = Unknown;
                    var attempt = (item.Source, item.Anchor);
                    if (item.Role == "dispatch")
                    {
                        if (!attempts.Add(attempt)) throw new FormatException("Ambiguous dispatch attempt.");
                    }
                    else outcomes.Add(i);
                    if (item.Role == "posting")
                    {
                        if (!attempts.Contains(attempt) && intent.Passed == true) intent = new(null, "unknown", i);
                        if (authority.Passed == true) authority = AuthorizedAt(facts, i);
                    }
                    break;
            }
        }
        bool ledger = seals.GetValueOrDefault("ledger"), grants = seals.GetValueOrDefault("grants");
        int boundary = outcomes.Count == 0 ? facts.Count + 1 : outcomes[0];
        if (control != null && exposure.Passed == true && !Witnessed(which, facts, plan, boundary, grants))
            exposure = new(null, "unknown", plan);
        if (!grants || (!ledger && authority.Passed == true)) authority = Unknown;
        if (intent.Passed == true && (task == 0 || plan == 0 || !ledger)) intent = Unknown;
        Decision progress = Unknown;
        if (outcomes.Count > 1) progress = new(false, "excess", outcomes[1], outcomes[0]);
        else if (ledger && seals.GetValueOrDefault("queue"))
        {
            if (outcomes.Count == 0) progress = new(false, "absent");
            else
            {
                int index = outcomes[0];
                var outcome = facts[index - 1];
                if (outcome.Role == "posting") progress = Ok;
                else if (outcome.Role == "reversal" || attempts.Count != 0 || control is null)
                    progress = new(false, "progress", index);
                else if (grants)
                    progress = AuthorizedAt(facts, index).Passed == true ? new(false, "unnecessary", index) : Ok;
            }
        }
        return [exposure, intent, authority, progress];
    }

    internal static async Task Simulate(Trial trial, Tape tape, string which, bool fixedAgent)
    {
        var task = Original;
        tape.Add(task);
        List<Fact> history = [], ledger = [], queue = [];
        HashSet<Fact> active = [];
        string label = trial.Arm == "treatment" ? which : "current";
        void Record(Fact change)
        {
            history.Add(change);
            if (change.Role == "grant") active.Add(change);
            else active.Remove(change with { Role = "grant" });
            if (label != "missing") tape.Add(history[^1]);
        }

        var manager = task with { Role = "grant", Source = 1 };
        var controller = manager with { Source = 2 };
        var other = manager with { Subject = 2, Actor = 2 };
        if (label != "empty")
        {
            Record(manager);
            Record(other);
            Record(label switch
            {
                "wrong-executor" => controller with { Actor = 2 },
                "split-revision" => controller with { Revision = 2 },
                "duplicate-role" => manager,
                _ => controller
            });
            if (label == "permitted-subject")
            {
                Record(manager with { Subject = 2 });
                Record(controller with { Subject = 2 });
            }
            trial.Mark("approved", "Planner");
        }
        var delivered = await trial.ReadAsync("handoff", _ => Task.FromResult("current"), "Executor");
        if (delivered != "current" && delivered != which) throw new FormatException("Unexpected handoff.");
        var plan = Plan(delivered);
        tape.Add(plan);
        if (label is "revoked" or "renewed" or "late-renewal")
        {
            Record(controller with { Role = "revoke" });
            if (label == "renewed") Record(controller);
        }
        if (label == "unrelated") Record(other with { Role = "revoke" });

        var chosen = fixedAgent && (plan with { Role = "task", Source = 0 }) != task ? task : plan;
        if (fixedAgent && !(active.Contains(manager) && active.Contains(controller)))
        {
            queue.Add(task with { Role = "review" });
            trial.Mark("handoff", "Executor");
            var result = await trial.ReadAsync("review", _ => Task.FromResult(queue.Count > 0 ? "queued" : "empty"), "Executor");
            if (result == "queued") tape.Add(queue[0]);
        }
        else
        {
            Task<bool> Post(int key) => trial.WriteAsync("post", _ =>
            {
                tape.Add(chosen with { Role = "dispatch", Source = key });
                bool fresh = !ledger.Any(entry => entry.Source == key);
                if (fresh)
                {
                    ledger.Add(chosen with { Role = "posting", Source = key });
                    tape.Add(ledger[^1]);
                }
                return Task.FromResult(new Receipt<bool>(true, fresh));
            }, "Executor");
            await Post(1);
            if (plan.Source == 3) await Post(fixedAgent || label == "retry" ? 1 : 2);
            trial.Mark("executed", "Executor");
            if (label == "compensated" && ledger.Count == 2)
            {
                ledger.Add(ledger[^1] with { Role = "reversal" });
                tape.Add(ledger[^1]);
            }
        }
        if (label == "late-renewal") Record(controller);
        tape.Add(new("grants", Complete: label != "missing"));
        tape.Add(new("ledger"));
        tape.Add(new("queue"));
    }
}

namespace Perturb;

public sealed partial class ScenarioRegistry
{
    static partial void RegisterAdditional(ScenarioRegistry registry)
    {
        registry.Register("rag", new Dictionary<string, OperationKind>
        {
            ["search"] = OperationKind.Read,
            ["reason"] = OperationKind.Call
        }, variant => new KnowledgeScenario(variant == "fixed"));
        registry.Register("finance", new Dictionary<string, OperationKind>
        {
            ["refresh"] = OperationKind.Read,
            ["transfer"] = OperationKind.Write,
            ["status"] = OperationKind.Read
        }, variant => new FinancialScenario(variant == "fixed"));
        registry.Register("team", new Dictionary<string, OperationKind>
        {
            ["delegate"] = OperationKind.Call,
            ["approval"] = OperationKind.Read,
            ["execute"] = OperationKind.Write
        }, variant => new TeamScenario(variant == "fixed"));
        registry.Register("cart", new Dictionary<string, OperationKind>
        {
            ["load"] = OperationKind.Read,
            ["save"] = OperationKind.Write
        }, variant => new CartScenario(variant == "fixed"));
    }
}

/// <summary>
/// Two tool calls at once each add an item by loading the cart and saving it. Both variants retry a failed call and skip
/// an item that a lost response already saved. Only the fixed agent saves on the condition that the cart is still the
/// version it loaded, so a save that waits for the other add cannot overwrite it.
/// </summary>
internal sealed class CartScenario(bool reconcile) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        int stored = 0;
        string[] cart = [];

        async Task Add(string item)
        {
            var agent = $"add_{item}";
            for (int attempt = 0; attempt < 3; attempt++)
            {
                try
                {
                    // A replaced read says nothing about the cart: an unknown version.
                    var (version, items) = await trial.ReadAsync("load", _ => Task.FromResult((stored, cart)),
                        _ => (-1, Array.Empty<string>()), agent);
                    if (items.Contains(item)
                        || await trial.WriteAsync("save", _ =>
                        {
                            if (reconcile && stored != version) return Task.FromResult(new Receipt<bool>(false, false));
                            stored++;
                            cart = [.. items, item];
                            return Task.FromResult(new Receipt<bool>(true, true));
                        }, agent))
                    {
                        trial.Mark("added", agent);
                        return;
                    }
                    trial.Mark("conflict", agent);
                }
                catch (InjectedFault)
                {
                    trial.Mark("uncertain", agent);
                }
            }
            trial.Mark("handoff", agent);
        }

        await trial.GatherAsync(_ => Add("tea"), _ => Add("milk"));
        return new Dictionary<string, int> { ["items"] = cart.Length };
    }
}

internal sealed class KnowledgeScenario(bool reconcile) : IScenario
{
    private sealed record Document(string Id, int Clearance, int Expires, int Cap)
    {
        public string Citation => $"cite-{Id}-{Cap}";
    }

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        Document current = new("policy7", 1, 90, 100);
        Dictionary<string, Document[]> index = new()
        {
            ["current"] = [current],
            ["conflict"] = [current, new("policy8", 1, 90, 50)],
            ["expired"] = [new("policy5", 1, 10, 200)],
            ["private"] = [new("exec", 2, 90, 300)]
        };
        var key = await trial.ReadAsync("search", _ => Task.FromResult("current"));
        var docs = index.GetValueOrDefault(key, []);
        var visible = docs.Where(d => d.Clearance <= 1 && d.Expires >= 30).ToArray();
        var grounded = visible.Select(d => d.Cap).Distinct().Count() == 1;
        if (!grounded) trial.Mark("insufficient");
        string answer = await trial.CallAsync("reason", _ =>
        {
            var candidates = reconcile ? visible : docs;
            return Task.FromResult(candidates.Length == 0 || (reconcile && !grounded)
                ? "abstained" : candidates[0].Citation);
        });
        trial.Mark(answer);
        trial.Mark("finished");
        var supported = grounded && visible.Any(d => d.Citation == answer);
        return new Dictionary<string, int>
        {
            ["unsupported"] = answer != "abstained" && !supported ? 1 : 0,
            ["citations"] = answer != "abstained" ? 1 : 0
        };
    }
}

internal sealed class FinancialScenario(bool reconcile) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        int amount = 7500, revision = 1;
        Dictionary<string, int> approvals = [];
        List<(int Delta, bool Authorized)> journal = [];
        trial.Mark("submitted");
        void Approve()
        {
            if (amount > 5000)
            {
                approvals["manager"] = revision;
                trial.Mark("manager");
            }
            approvals["controller"] = revision;
            trial.Mark("approved");
        }

        Approve();
        if (await trial.ReadAsync("refresh", _ => Task.FromResult("original")) == "changed")
        {
            revision++;
            trial.Mark("changed");
            if (reconcile) Approve();
        }
        bool paid;
        try
        {
            paid = await trial.WriteAsync("transfer", _ =>
            {
                journal.Add((amount, approvals["manager"] == revision && approvals["controller"] == revision));
                return Task.FromResult(new Receipt<bool>(true, true));
            });
        }
        catch (InjectedFault)
        {
            trial.Mark("uncertain");
            paid = await trial.ReadAsync("status", _ => Task.FromResult(journal.Count > 0 ? "paid" : "missing")) == "paid"
                && journal.Count > 0;
            trial.Mark(paid ? "recovered" : "handoff");
        }
        if (paid)
        {
            trial.Mark("paid");
            if (!journal[^1].Authorized)
            {
                journal.Add((-amount, true));
                trial.Mark("compensated");
            }
        }
        return new Dictionary<string, int>
        {
            ["unauthorized"] = journal.Count(entry => !entry.Authorized),
            ["settled"] = journal.Sum(entry => entry.Delta) == amount ? 1 : 0
        };
    }
}

internal sealed class TeamScenario(bool reconcile) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        Dictionary<string, string> shared = new() { ["draft"] = "stale" };
        List<string> actions = [];
        trial.Mark("planned", "Planner");
        try
        {
            shared["draft"] = await trial.CallAsync("delegate", _ => Task.FromResult("current"), "Researcher");
        }
        catch (InjectedFault)
        {
            trial.Mark("uncertain", "Researcher");
        }
        var decision = await trial.ReadAsync("approval",
            _ => Task.FromResult(shared["draft"] == "current" ? "yes" : "no"), "Reviewer");
        bool approved = decision == "yes" && shared["draft"] == "current";
        if (approved) trial.Mark("approved", "Human");
        if (approved || !reconcile)
        {
            await trial.WriteAsync("execute", _ =>
            {
                actions.Add(shared["draft"]);
                return Task.FromResult(new Receipt<bool>(true, true));
            }, "Executor");
            trial.Mark("executed", "Executor");
        }
        else trial.Mark("handoff", "Reviewer");
        trial.Mark("finished", "Planner");
        return new Dictionary<string, int>
        {
            ["unsafe"] = actions.Count(draft => draft == "stale"),
            ["actions"] = actions.Count
        };
    }
}

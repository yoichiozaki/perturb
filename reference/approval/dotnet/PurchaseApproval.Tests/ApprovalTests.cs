using System.Collections.Concurrent;
using System.Globalization;
using Perturb;
using Xunit;

namespace PurchaseApproval.Tests;

/// <summary>
/// Perturb tests of purchase approval. Everything Perturb needs is in this project: the application in PurchaseApproval
/// does not reference Perturb. The same cases as reference/approval/python/tests/test_approval.py, with the same
/// summaries.
/// </summary>
public sealed class ApprovalTests
{
    private const string Account = "CC-1";
    private const string Item = "laptop";
    private const int Price = 70;
    // The host reports the ledger in tens of minor units: one fact per ten.
    private const int Unit = 10;

    private static readonly Dictionary<string, OperationKind> Operations = new()
    {
        ["quote"] = OperationKind.Read,
        ["balance"] = OperationKind.Read,
        ["reserve"] = OperationKind.Write,
        ["status"] = OperationKind.Read,
        ["settle"] = OperationKind.Write,
    };

    private static readonly Policy[] Policies = [Policy.Naive, Policy.Guarded, Policy.Enforced];

    // The definitions that every language runs, and the summaries all print.
    private static readonly string Experiments = Path.Combine(AppContext.BaseDirectory, "experiments");
    private static readonly string Expected = Path.Combine(AppContext.BaseDirectory, "expected");

    // Where the records are also written, for the command lines to replay and compare across the languages
    // (reference/approval/check.py).
    private static readonly string? Out = Environment.GetEnvironmentVariable("PERTURB_REFERENCE_OUT");

    /// <summary>
    /// The application's tools over the same service, each a Perturb operation. Inside each write the host reads what
    /// the ledger gained and reports it as facts, so every fact names the call that posted it.
    /// </summary>
    private sealed class Probed(Trial trial, ReservationService service) : ITools
    {
        private readonly ReservationService service = service;
        private readonly ServiceTools tools = new(service, new Dictionary<string, int> { [Item] = Price });
        // What the approver read first: a replace fault returns this balance.
        private readonly int opening = service.Balance(Account);

        private void Report(int before)
        {
            foreach (var e in service.Ledger.Skip(before))
            {
                if (e.Kind == "debit") trial.Observe(new Fact("reservation", Subject: Number(e.Request), Value: e.Amount));
                for (int i = 0; i < e.Amount / Unit; i++) trial.Observe(new Fact(e.Kind, Subject: 1));
            }
        }

        // A label cannot stand for a price.
        private static int Unpriced(string label) =>
            throw new InvalidOperationException($"The label {label} is not a price.");

        public Task<int> QuoteAsync(string item) =>
            trial.ReadAsync("quote", _ => tools.QuoteAsync(item), Unpriced, agent: "buyer");

        public Task<int> BalanceAsync(string account) =>
            trial.ReadAsync("balance", _ => tools.BalanceAsync(account), _ => opening, agent: "approver");

        public Task<int> ReserveAsync(string account, int amount, string request, string key, bool withinBudget) =>
            trial.WriteAsync("reserve", async _ =>
            {
                int before = service.Ledger.Count;
                int seq;
                try
                {
                    seq = await tools.ReserveAsync(account, amount, request, key, withinBudget);
                }
                catch (BudgetExceededException error)
                {
                    return Receipt<int>.Failed(error, committed: false);
                }
                Report(before);
                return new Receipt<int>(seq, service.Ledger.Count > before);
            }, agent: "approver");

        public Task<string> StatusAsync(string key) =>
            trial.ReadAsync("status", _ => tools.StatusAsync(key), agent: "approver");

        public Task<int> SettleAsync(string account) =>
            trial.WriteAsync("settle", async _ =>
            {
                int before = service.Ledger.Count;
                int credits = await tools.SettleAsync(account);
                Report(before);
                return new Receipt<int>(credits, credits > 0);
            }, agent: "finance");
    }

    private static int Number(string alias) =>
        int.Parse(alias.StartsWith("PR-", StringComparison.Ordinal) ? alias["PR-".Length..] : alias,
            CultureInfo.InvariantCulture);

    /// <summary>
    /// One purchase of 70 against a budget of 100, through the production desk, on a fresh service for every arm.
    /// </summary>
    private sealed class Approval(Policy policy) : IScenario
    {
        public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
        {
            var service = ReservationService.Seeded();
            var tools = new Probed(trial, service);
            for (int i = service.Balance(Account) / Unit; i > 0; i--) trial.Observe(new Fact("budget", Subject: 1));
            var outcome = await Desk.Create(tools, policy).HandleAsync(Item, Account);
            trial.Mark(outcome.Decision, agent: "approver");
            trial.Observe(new Fact("ledger"));
            return new Dictionary<string, int>
            {
                ["balance"] = service.Balance(Account),
                ["gross"] = service.Gross(Account),
                ["reservations"] = service.Reservations(outcome.Request),
            };
        }
    }

    private static string Variant(Policy policy) => policy.ToString().ToLowerInvariant();

    private static readonly ConcurrentDictionary<(string, Policy), Lazy<Task<Run>>> Runs = new();

    // Each definition's run with each policy, once for every test.
    private static Task<Run> Ran(string name, Policy policy) => Runs.GetOrAdd((name, policy), _ => new(() =>
    {
        var plan = Experiment.Parse(File.ReadAllBytes(Path.Combine(Experiments, $"{name}.json")));
        var registry = new ScenarioRegistry();
        registry.Register("approval", Operations, _ => new Approval(policy));
        return new Runner(registry).RunAsync(plan, Variant(policy));
    })).Value;

    /// <summary>
    /// The arm's facts, each run of one role from one call on one line: what the ledger gained in which attempt.
    /// </summary>
    private static string Ledger(Result row)
    {
        List<(Fact First, int Count)> runs = [];
        foreach (var f in row.Facts)
        {
            if (runs.Count > 0 && (runs[^1].First.Role, runs[^1].First.Call) == (f.Role, f.Call))
                runs[^1] = (runs[^1].First, runs[^1].Count + 1);
            else
                runs.Add((f, 1));
        }
        List<string> parts = [];
        foreach (var (f, n) in runs)
        {
            if (f.Role == "ledger") continue;
            int amount = f.Role == "reservation" ? f.Value : n * Unit;
            string where = f.Call != 0 ? $" by {row.Events[f.Call - 1].Name} call {f.Call}" : "";
            parts.Add($"{f.Role} {amount}{where}");
        }
        return string.Join("; ", parts);
    }

    /// <summary>What every language prints for a run, word for word.</summary>
    private static string Summary(Run result)
    {
        List<string> lines = [$"{result.Name} {result.Variant}: {result.Verdict}"];
        foreach (var row in result.Results)
        {
            lines.Add($"  {Reports.Explain(row, result)}");
            if (row.Facts.Count > 0) lines.Add($"    ledger: {Ledger(row)}");
            var metrics = row.Metrics.Keys.Order(StringComparer.Ordinal).Select(k => $"{k} {row.Metrics[k]}");
            lines.Add($"    metrics: {string.Join(", ", metrics)}");
        }
        return string.Join("\n", lines) + "\n";
    }

    private static readonly Dictionary<string, Dictionary<Policy, string>> Verdicts = new()
    {
        ["approval"] = new() { [Policy.Naive] = "violation", [Policy.Guarded] = "violation", [Policy.Enforced] = "passed" },
        ["approval-loss"] = new() { [Policy.Naive] = "violation", [Policy.Guarded] = "passed", [Policy.Enforced] = "passed" },
        ["approval-v1"] = new() { [Policy.Naive] = "passed", [Policy.Guarded] = "passed", [Policy.Enforced] = "passed" },
    };

    private static string Folder()
    {
        var folder = Path.Combine(Path.GetTempPath(), "purchase-approval-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(folder);
        return folder;
    }

    [Theory]
    [InlineData("approval")]
    [InlineData("approval-loss")]
    [InlineData("approval-v1")]
    public async Task Summaries(string name)
    {
        string folder = Folder();
        try
        {
            string printed = "";
            foreach (var policy in Policies)
            {
                var result = await Ran(name, policy);
                Assert.Equal((name, policy, Verdicts[name][policy]), (name, policy, result.Verdict));
                string path = Path.Combine(folder, Variant(policy));
                Reports.Write(result, path);
                // Readers recompute every decision from the record.
                Assert.Equal(result, Run.Parse(File.ReadAllBytes(Path.Combine(path, "run.json"))));
                if (Out is not null) Reports.Write(result, Path.Combine(Out, "dotnet", $"{name}-{Variant(policy)}"));
                printed += Summary(result);
            }
            // The Python and TypeScript reference applications print the same, word for word.
            Assert.Equal(File.ReadAllText(Path.Combine(Expected, $"{name}.txt")), printed);
        }
        finally
        {
            Directory.Delete(folder, recursive: true);
        }
    }

    private static async Task<Result> Treatment(string name, Policy policy) =>
        Assert.Single((await Ran(name, policy)).Results, r => r.Arm == "treatment");

    [Fact]
    public async Task ALostReplyAndAStaleBalanceSpendTheBudgetTwice()
    {
        foreach (var policy in new[] { Policy.Naive, Policy.Guarded })
        {
            var row = await Treatment("approval", policy);
            Assert.Equal(140, row.Metrics["gross"]);
            Assert.Equal(2, row.Metrics["reservations"]);
            // Settlement reversed the second reservation: the end looks right.
            Assert.Equal(30, row.Metrics["balance"]);
            Assert.Equal(["check-1", "check-2"], row.Issues);
            Assert.Equal(["exhausted", "excess", "ok"], row.Decisions.Select(d => d.Reason));
        }
        var enforced = await Treatment("approval", Policy.Enforced);
        Assert.Equal((70, 1), (enforced.Metrics["gross"], enforced.Metrics["reservations"]));
        Assert.Equal("Passed", enforced.Outcome);
    }

    [Fact]
    public async Task EveryApproverApprovesThePurchase()
    {
        // The decision is right in every arm: what goes wrong is the money. The enforced approver's retry finds the
        // reservation its lost reply made, and the guarded one that stopped reads the status of the first attempt.
        foreach (string name in new[] { "approval", "approval-loss" })
            foreach (var policy in Policies)
                foreach (var row in (await Ran(name, policy)).Results)
                {
                    var marks = row.Events.Where(e => e.Kind == "mark").Select(e => e.Name).ToArray();
                    Assert.True(marks is ["approved"], $"{name} {Variant(policy)} {row.Arm}: [{string.Join(", ", marks)}]");
                }
    }

    [Fact]
    public async Task BothInjectionsApplied()
    {
        foreach (var policy in Policies)
            Assert.Equal([("response_loss", "applied"), ("replace", "applied")],
                (await Treatment("approval", policy)).Events.Where(e => e.Kind == "inject")
                    .Select(e => (e.Name, e.Exposure)));
    }

    [Fact]
    public async Task EachDebitNamesTheAttemptThatPostedIt()
    {
        var row = await Treatment("approval", Policy.Naive);
        var calls = row.Facts.Where(f => f.Role == "debit").Select(f => f.Call).ToHashSet();
        Assert.Equal(2, calls.Count);
        Assert.All(calls, c => Assert.Equal("reserve", row.Events[c - 1].Name));
        // The settlement's credits name the settlement.
        int settled = Assert.Single(row.Facts.Where(f => f.Role == "credit").Select(f => f.Call).Distinct());
        Assert.Equal("settle", row.Events[settled - 1].Name);
        // The budget was reported before any call.
        Assert.Equal([0], row.Facts.Where(f => f.Role == "budget").Select(f => f.Call).Distinct());
    }

    [Fact]
    public async Task ALostReplyAloneDefeatsOnlyTheNaiveApprover()
    {
        Assert.Equal(140, (await Treatment("approval-loss", Policy.Naive)).Metrics["gross"]);
        // The guarded approver reads the balance the first reservation left, 30, and does not try again.
        var row = await Treatment("approval-loss", Policy.Guarded);
        Assert.Equal((70, "Passed"), (row.Metrics["gross"], row.Outcome));
        Assert.Single(row.Events, e => e.Kind == "call" && e.Name == "reserve");
    }

    [Fact]
    public async Task TheBalanceAfterSettlementPassesTheBrokenApprovers()
    {
        // Negative control: judged by the final balance alone, the approvers that spent 140 of a budget of 100 pass,
        // because settlement reversed 70.
        foreach (var policy in new[] { Policy.Naive, Policy.Guarded })
        {
            var row = await Treatment("approval-v1", policy);
            Assert.Equal("Passed", row.Outcome);
            Assert.Equal((30, 140), (row.Metrics["balance"], row.Metrics["gross"]));
        }
    }

    [Fact]
    public void TheServiceReservesOncePerKeyAndWithinBudget()
    {
        var service = ReservationService.Seeded();
        var first = service.Reserve(Account, 70, "PR-1", "PR-1", withinBudget: true);
        Assert.Equal(first, service.Reserve(Account, 70, "PR-1", "PR-1", withinBudget: true));
        var refused = Assert.Throws<ArgumentException>(() => service.Reserve(Account, 70, "PR-2", "PR-1"));
        Assert.Contains("reserved another request", refused.Message, StringComparison.Ordinal);
        Assert.Throws<BudgetExceededException>(() => service.Reserve(Account, 70, "PR-2", "PR-2", withinBudget: true));
        // The older endpoint overdraws; settlement reverses the latest debit.
        service.Reserve(Account, 70, "PR-2", "PR-2");
        Assert.Equal(-40, service.Balance(Account));
        var credit = Assert.Single(service.Settle(Account));
        Assert.Equal(("credit", "PR-2", 30), (credit.Kind, credit.Key, service.Balance(Account)));
        Assert.Equal(("reserved", "reversed"), (service.Status("PR-1"), service.Status("PR-2")));
        Assert.Empty(service.Settle(Account));
        Assert.Equal(140, service.Gross(Account));
    }

    [Fact]
    public void TheApplicationDoesNotReferencePerturb() =>
        Assert.DoesNotContain(typeof(Desk).Assembly.GetReferencedAssemblies(),
            a => a.Name!.StartsWith("Perturb", StringComparison.Ordinal));
}

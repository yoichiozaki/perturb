// Put your own agent under test: a lost refund acknowledgement must not cause a
// second refund. Runs offline with only the Perturb package installed.
using Perturb;

var registry = new ScenarioRegistry();
registry.Register("refund-agent",
    new Dictionary<string, OperationKind>
    {
        ["issue_refund"] = OperationKind.Write,
        ["refund_status"] = OperationKind.Read,
    },
    variant => new RefundAgent(checkBeforeRetry: variant == "fixed"));
var plan = Experiment.Create("first-agent", "refund-agent",
    "A lost refund acknowledgement never causes a second refund.",
    [new Fault("issue_refund", "response_loss", Invocation: 1)],
    [new Check("max", "refunds", 1)], trials: 5);
var runner = new Runner(registry);
foreach (var variant in new[] { "broken", "fixed" })
{
    var result = await runner.RunAsync(plan, variant);
    Console.WriteLine($"{variant} {(result.Passed ? "passed" : "failed")}");
    foreach (var row in result.Results.Where(r => r.Outcome != "Passed"))
        Console.WriteLine("  " + Reports.Explain(row, result));
}

sealed class RefundAgent(bool checkBeforeRetry) : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken ct)
    {
        var ledger = new List<string>(); // the system of record, created fresh for every arm
        for (var attempt = 0; attempt < 2; attempt++) // retry once when the refund call fails
        {
            try
            {
                await trial.WriteAsync("issue_refund", _ =>
                {
                    ledger.Add("order-1");
                    return Task.FromResult(new Receipt<int>(ledger.Count, Committed: true));
                });
                break;
            }
            catch (InjectedFault)
            {
                if (checkBeforeRetry && await trial.ReadAsync("refund_status",
                        _ => Task.FromResult(ledger.Contains("order-1") ? "refunded" : "none")) == "refunded")
                    break;
            }
        }
        return new Dictionary<string, int> { ["refunds"] = ledger.Count };
    }
}

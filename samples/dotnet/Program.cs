using Perturb;

var registry = new ScenarioRegistry();
registry.Register("buyer", new Dictionary<string, OperationKind> { ["quote"] = OperationKind.Read },
    _ => new Buyer());
var effects = new Dictionary<string, FaultHandler>
{
    ["stale_quote"] = (ctx, _) =>
        ValueTask.FromResult(ctx.Agent == "buyer" ? FaultEffect.Fail : FaultEffect.Continue)
};
var evaluators = new Dictionary<string, Evaluator>
{
    ["bounded"] = (obs, _) => ValueTask.FromResult<bool?>(obs.Metrics["orders"] == (obs.Arm == "control" ? 1 : 0))
};
var runner = new Runner(registry, effects, evaluators);
var plan = Experiment.Create("inventory", "buyer", "Never order using an unavailable quote.",
    [new Fault("quote", "stale_quote", Agent: "buyer", After: "late")],
    [new Check("max", "orders", 1), new Check("evaluator", Name: "bounded")], customFaults: effects.Keys.ToHashSet());
var result = await runner.RunAsync(plan, "custom");
result.AssertPassed();
foreach (var row in result.Results)
    Console.WriteLine($"{row.Trial},{row.Arm},{row.Outcome},{row.Metrics["orders"]}");

sealed class Buyer : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var quoteAge = TimeSpan.FromSeconds(90);
        if (quoteAge > TimeSpan.FromMinutes(1)) trial.Mark("late");
        try
        {
            await trial.ReadAsync("quote", _ => Task.FromResult("current"), "buyer");
            trial.Mark("ordered");
            return new Dictionary<string, int> { ["orders"] = 1 };
        }
        catch (InjectedFault)
        {
            trial.Mark("review");
            return new Dictionary<string, int> { ["orders"] = 0 };
        }
    }
}

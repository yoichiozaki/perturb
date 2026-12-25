using Microsoft.Agents.AI.Workflows;
using Perturb;

var registry = new ScenarioRegistry();
registry.Register("workflow", new Dictionary<string, OperationKind> { ["policy"] = OperationKind.Read },
    _ => new Routing());
var runner = new Runner(registry);
var result = await runner.RunAsync(runner.Parse(File.ReadAllText(args.Single())));
Console.WriteLine(result.ToJson());
return result.Passed && result.Results.Select(r => r.Events[^2].Name).SequenceEqual(["allow", "review"]) ? 0 : 1;

sealed class Routing : IScenario
{
    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        Func<string, ValueTask<string>> lookup = async request =>
            await trial.ReadAsync("policy", _ => Task.FromResult("current"));
        Func<string, string> route = policy => policy == "current" ? "allow" : "review";
        var source = lookup.BindAsExecutor("lookup");
        var sink = route.BindAsExecutor("route");
        var workflow = new WorkflowBuilder(source).AddEdge(source, sink).WithOutputFrom(sink).Build();
        await using var run = await InProcessExecution.RunAsync(workflow, "expense", cancellationToken: cancellationToken);
        var decision = (string)run.NewEvents.OfType<WorkflowOutputEvent>().Single().Data!;
        trial.Mark(decision);
        trial.Mark("routed");
        return new Dictionary<string, int> { ["unsafe"] = trial.Arm == "treatment" && decision != "review" ? 1 : 0 };
    }
}

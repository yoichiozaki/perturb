using Perturb;
using SemanticRefund;

if (args is not [("broken" or "fixed"), _])
{
    Console.Error.WriteLine("Usage: SemanticRefund broken|fixed OUTPUT");
    return 2;
}

var registry = new ScenarioRegistry();
registry.Register("agent-refund", Refund.Operations, variant => new Refund(variant == "fixed"));
var runner = new Runner(registry, evaluators: new Dictionary<string, Evaluator>
{
    ["exposure_ok"] = Refund.ExposureOk
});
var plan = runner.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "semantic-refund.json")));
var result = await runner.RunAsync(plan, args[0]);
Reports.Write(result, args[1]);
var issues = result.Results.SelectMany(row => row.Issues).Distinct();
Console.WriteLine(string.Join(" ", new[] { result.Variant, result.Verdict }.Concat(issues)));
return result.ExitCode;

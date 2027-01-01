using System.Text.Json;

namespace Perturb;

public sealed partial record Run
{
    /// <summary>
    /// Verify a record and turn one failed treatment into an offline v3 definition. Only the redacted design,
    /// applied fault sites and model decisions survive; the record's manifest and measurements do not.
    /// </summary>
    public static string Distill(ReadOnlySpan<byte> utf8, int trial, string model = "model")
    {
        var run = Parse(utf8);
        Experiment.ValidateLabel(model);
        if (run.ApiVersion is not (Experiment.Version or Experiment.V3))
            throw new FormatException("Distillation needs a v1 or v3alpha1 record.");
        var plan = run.Plan();
        var row = run.Results.SingleOrDefault(r => r.Trial == trial && r.Arm == "treatment");
        if (row is not { Outcome: "Failed" or "Inconclusive" }
            || row.Issues is ["unhandled"] or [.., "exhausted"] || Runner.RuleIssues(plan, row.Events).Any())
            throw new FormatException("Choose a failed or inconclusive treatment with a decision and every fault applied.");
        // v1 names no source call. Recover it with the reader's own schedule, including post-commit losses.
        var sources = new Dictionary<int, int>();
        if (run.ApiVersion == Experiment.Version) Trace(row, plan, false, sources);
        var control = run.Results.Single(r => r.Trial == trial && r.Arm == "control");
        var script = new RecordedScript(model, Turns(control), Turns(row));
        IEnumerable<RecordedTurn> Turns(Result arm)
        {
            foreach (var (tools, providerError) in RecordedScript.Answers(model, arm.Events, sources))
            {
                if (providerError)
                {
                    yield return new RecordedTurn([], false) { ProviderError = true };
                    continue;
                }
                bool unordered = tools.Any(t => t.Gather == true);
                var names = tools.Select(t => t.Name);
                yield return new RecordedTurn((unordered ? names.Order(StringComparer.Ordinal) : names).ToArray(), unordered);
            }
        }
        if (script.Treatment.All(t => t.ProviderError))
            throw new FormatException("The treatment had no answer from the selected model operation.");
        var faults = ExactFaults(row, plan, sources);
        using var bytes = new MemoryStream();
        using (var writer = new Utf8JsonWriter(bytes))
        {
            writer.WriteStartObject();
            foreach (var field in run.Design.EnumerateObject())
                if (field.Name is not ("apiVersion" or "trials" or "faults" or "sampling" or "tolerance" or "confidence" or "script"))
                    field.WriteTo(writer);
            writer.WriteString("apiVersion", Experiment.V3);
            writer.WriteNumber("trials", 1);
            writer.WriteString("sampling", "scripted");
            writer.WriteStartArray("faults");
            foreach (var fault in faults) Exploration.WriteFault(writer, fault);
            writer.WriteEndArray();
            writer.WritePropertyName("script");
            script.Document().WriteTo(writer);
            writer.WriteEndObject();
        }
        var text = PythonJson.Write(JsonElement.Parse(bytes.ToArray()), PythonJson.Layout.SortedIndented) + "\n";
        var distilled = Experiment.Parse(text, faults.Select(f => f.Kind).ToHashSet(StringComparer.Ordinal));
        run.Registered?.Fits(distilled);
        return text;
    }

    private static List<Fault> ExactFaults(Result row, Experiment plan, IReadOnlyDictionary<int, int> sources)
    {
        var invocations = new Dictionary<(string Operation, string Agent), int>();
        var ordinal = new int[row.Events.Count + 1];
        var faults = new List<Fault>();
        foreach (var e in row.Events)
        {
            if (e.Kind == "call")
            {
                var site = (e.Name, e.Agent);
                ordinal[e.Seq] = invocations[site] = invocations.GetValueOrDefault(site) + 1;
            }
            if (e.Kind != "inject" || e.Exposure is not (null or "applied")) continue;
            if (faults.Count == 16) throw new FormatException("A definition can hold at most 16 applied faults.");
            if (e.Name == "outage") throw new FormatException("A domain outage has no exact operation fault.");
            int source = e.Call ?? sources[e.Seq];
            var call = row.Events[source - 1];
            var rule = plan.Faults[e.Rule - 1];
            faults.Add(new Fault(call.Name, rule.Kind, call.Agent, Invocation: ordinal[source], Ms: rule.Ms,
                Value: rule.Value)
            { Calls = rule.Calls });
        }
        return faults;
    }
}

using System.Text.Json;

namespace Perturb;

/// <summary>One request: a provider error, tool operation names, or an empty list for a synthetic text answer.</summary>
public sealed record RecordedTurn(IReadOnlyList<string> Tools, bool Unordered)
{
    public bool ProviderError { get; init; }
}

/// <summary>One sequence of payload-free decisions per arm for a registered model operation.</summary>
public sealed class RecordedScript
{
    internal RecordedScript(string operation, IEnumerable<RecordedTurn> control, IEnumerable<RecordedTurn> treatment)
    {
        Operation = operation;
        Control = Array.AsReadOnly(control.ToArray());
        Treatment = Array.AsReadOnly(treatment.ToArray());
    }

    public string Operation { get; }
    public IReadOnlyList<RecordedTurn> Control { get; }
    public IReadOnlyList<RecordedTurn> Treatment { get; }

    internal IReadOnlyList<RecordedTurn> ForArm(string arm) => arm switch
    {
        "control" => Control,
        "treatment" => Treatment,
        _ => throw new ArgumentOutOfRangeException(nameof(arm))
    };

    internal JsonElement Document()
    {
        using var bytes = new MemoryStream();
        using (var writer = new Utf8JsonWriter(bytes))
        {
            writer.WriteStartObject();
            writer.WriteString("operation", Operation);
            WriteTurns(writer, "control", Control);
            WriteTurns(writer, "treatment", Treatment);
            writer.WriteEndObject();
        }
        return JsonElement.Parse(bytes.ToArray());
    }

    private static void WriteTurns(Utf8JsonWriter writer, string arm, IReadOnlyList<RecordedTurn> turns)
    {
        writer.WriteStartArray(arm);
        foreach (var turn in turns)
        {
            if (turn.ProviderError)
            {
                writer.WriteStartObject();
                writer.WriteString("error", "provider");
                writer.WriteEndObject();
                continue;
            }
            if (turn.Unordered)
            {
                writer.WriteStartObject();
                writer.WritePropertyName("unordered");
            }
            writer.WriteStartArray();
            foreach (string tool in turn.Tools) writer.WriteStringValue(tool);
            writer.WriteEndArray();
            if (turn.Unordered) writer.WriteEndObject();
        }
        writer.WriteEndArray();
    }

    // An injected stop never reached the recorded model. A provider error did, and consumed one request.
    internal static IEnumerable<(TraceEvent[] Tools, bool ProviderError)> Answers(string operation,
        IReadOnlyList<TraceEvent> events, IReadOnlyDictionary<int, int>? v1Sources = null)
    {
        var stopped = events.Where(e => e.Kind == "inject" && (e.Stop ?? e.Name is not ("delay" or "defer")))
            .Select(e => e.Call ?? v1Sources![e.Seq]).ToHashSet();
        List<TraceEvent> tools = [];
        bool answered = false, providerError = false;
        foreach (var e in events)
        {
            if (e.Kind == "call" && e.Name == operation)
            {
                if (answered) yield return (tools.ToArray(), providerError);
                answered = !stopped.Contains(e.Seq);
                providerError = false;
                tools.Clear();
            }
            else if (e.Kind == "note" && e.Name == "provider_error") providerError = true;
            else if (answered && e.Kind == "call") tools.Add(e);
        }
        if (answered) yield return (tools.ToArray(), providerError);
    }

    internal bool Diverged(string arm, IReadOnlyList<TraceEvent> events)
    {
        var turns = ForArm(arm);
        int index = 0;
        TraceEvent[] previous = [];
        foreach (var (tools, providerError) in Answers(Operation, events))
        {
            // Asking again commits the agent to the previous turn's tools. It may stop earlier instead.
            if (index >= turns.Count) return true;
            if (turns[index].ProviderError != providerError) return true;
            if (index > 0)
            {
                var expected = turns[index - 1];
                var observed = previous.Select(e => e.Name);
                if (expected.Unordered) observed = observed.Order(StringComparer.Ordinal);
                int found = 0;
                foreach (string name in observed)
                    if (found < expected.Tools.Count && name == expected.Tools[found]) found++;
                if (found != expected.Tools.Count) return true;
            }
            previous = tools;
            index++;
        }
        return false;
    }
}

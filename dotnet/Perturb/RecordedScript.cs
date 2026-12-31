using System.Text.Json;

namespace Perturb;

/// <summary>One answer: tool operation names, or an empty list for a synthetic text answer.</summary>
public sealed record RecordedTurn(IReadOnlyList<string> Tools, bool Unordered);

/// <summary>A sequence of payload-free decisions of one registered model operation.</summary>
public sealed class RecordedScript
{
    internal RecordedScript(string operation, IEnumerable<RecordedTurn> turns)
    {
        Operation = operation;
        Turns = Array.AsReadOnly(turns.ToArray());
    }

    public string Operation { get; }
    public IReadOnlyList<RecordedTurn> Turns { get; }

    internal JsonElement Document()
    {
        using var bytes = new MemoryStream();
        using (var writer = new Utf8JsonWriter(bytes))
        {
            writer.WriteStartObject();
            writer.WriteString("operation", Operation);
            writer.WriteStartArray("turns");
            foreach (var turn in Turns)
            {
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
            writer.WriteEndObject();
        }
        return JsonElement.Parse(bytes.ToArray());
    }

    // A stopped request never reached the recorded model. A provider error made no decision either.
    internal static IEnumerable<TraceEvent[]> Answers(string operation, IReadOnlyList<TraceEvent> events,
        IReadOnlyDictionary<int, int>? v1Sources = null)
    {
        var stopped = events.Where(e => e.Kind == "inject" && (e.Stop ?? e.Name is not ("delay" or "defer")))
            .Select(e => e.Call ?? v1Sources![e.Seq]).ToHashSet();
        List<TraceEvent> tools = [];
        bool answered = false;
        foreach (var e in events)
        {
            if (e.Kind == "call" && e.Name == operation)
            {
                if (answered) yield return tools.ToArray();
                answered = !stopped.Contains(e.Seq);
                tools.Clear();
            }
            else if (e.Kind == "note" && e.Name == "provider_error") answered = false;
            else if (answered && e.Kind == "call") tools.Add(e);
        }
        if (answered) yield return tools.ToArray();
    }

    internal bool Diverged(IReadOnlyList<TraceEvent> events)
    {
        int index = 0;
        TraceEvent[] previous = [];
        foreach (var tools in Answers(Operation, events))
        {
            // Asking again commits the agent to the previous turn's tools. It may stop earlier instead.
            if (index >= Turns.Count) return true;
            if (index > 0)
            {
                var expected = Turns[index - 1];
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

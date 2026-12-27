using System.Text.Json.Nodes;

namespace Perturb.Tests;

/// <summary>
/// Runs a conformance/scripts workload through the C# SDK (#32). The reference interpreter, conformance/oracle.py,
/// defines the script language; this class performs each step with the public trial API, so a record shows what the
/// SDK did rather than what the oracle expects.
/// </summary>
internal sealed class Script(JsonObject script) : IScenario
{
    private sealed class State
    {
        public HashSet<string> Ledger { get; } = new(StringComparer.Ordinal);
        public Dictionary<string, string> Vars { get; } = new(StringComparer.Ordinal);
        public Dictionary<string, int> Counters { get; } = new(StringComparer.Ordinal);
    }

    public static Dictionary<string, OperationKind> Operations(JsonObject script) =>
        script["operations"]!.AsObject().ToDictionary(p => p.Key, p => (string)p.Value! switch
        {
            "read" => OperationKind.Read,
            "write" => OperationKind.Write,
            _ => OperationKind.Call,
        }, StringComparer.Ordinal);

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken cancellationToken)
    {
        var state = new State();
        await BlockAsync(trial, state, script["steps"]!.AsArray());
        var metrics = new Dictionary<string, int>(StringComparer.Ordinal);
        foreach (var (name, spec) in script["metrics"]!.AsObject())
            metrics[name] = spec!["size"] is not null ? state.Ledger.Count : state.Counters.GetValueOrDefault((string)spec["count"]!);
        return metrics;
    }

    private static async Task BlockAsync(Trial trial, State state, JsonArray steps)
    {
        foreach (var step in steps) await StepAsync(trial, state, step!.AsObject());
    }

    private static async Task StepAsync(Trial trial, State state, JsonObject step)
    {
        string agent = (string?)step["agent"] ?? "agent";
        if (step["mark"] is { } mark) trial.Mark((string)mark!, agent);
        else if (step["note"] is { } note) trial.Note((string)note!, agent);
        else if (step["read"] is { } read)
        {
            var result = await trial.ReadAsync((string)read!, _ => Task.FromResult(step["posted"] is { } key
                ? state.Ledger.Contains((string)key!) ? "yes" : "no"
                : (string)step["value"]!), agent);
            if (step["into"] is { } into) state.Vars[(string)into!] = result;
        }
        else if (step["write"] is { } write)
        {
            await trial.WriteAsync((string)write!, _ =>
            {
                bool committed = (string)step["commit"]! == "fresh" && state.Ledger.Add((string)step["key"]!);
                return Task.FromResult(new Receipt<bool>(true, committed));
            }, agent);
        }
        else if (step["call"] is { } call) await trial.CallAsync((string)call!, _ => Task.FromResult(true), agent);
        else if (step["set"] is { } set) state.Vars[(string)set!] = (string)step["to"]!;
        else if (step["count"] is { } count)
            state.Counters[(string)count!] = state.Counters.GetValueOrDefault((string)count!) + 1;
        else if (step["if"] is { } name)
        {
            bool match = state.Vars.TryGetValue((string)name!, out var value) && value == (string)step["is"]!;
            await BlockAsync(trial, state, match ? step["then"]!.AsArray() : step["else"]?.AsArray() ?? []);
        }
        else if (step["try"] is { } body)
        {
            try
            {
                await BlockAsync(trial, state, body.AsArray());
            }
            catch (InjectedFault signal)
            {
                if (step["kind"] is { } kind) state.Vars[(string)kind!] = signal.Kind;
                await BlockAsync(trial, state, step["catch"]!.AsArray());
            }
            catch (Exception error) when ((bool?)step["all"] == true
                && error is not (ExperimentStoppedException or OperationCanceledException))
            {
                await BlockAsync(trial, state, step["catch"]!.AsArray());
            }
        }
        else if (step["gather"] is { } members)
            await trial.GatherAsync(members.AsArray()
                .Select(member => (Func<CancellationToken, Task>)(_ => BlockAsync(trial, state, member!.AsArray())))
                .ToArray());
        else
            throw new ArgumentException($"Unknown step {step.ToJsonString()}.", nameof(step));
    }
}

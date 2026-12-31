using System.Text.Json.Nodes;

namespace Perturb.Tests;

/// <summary>
/// Runs a conformance/scripts workload through the C# SDK (#32). The reference interpreter, conformance/oracle.py,
/// defines the script language; this class performs each step with the public trial API, so a record shows what the
/// SDK did rather than what the oracle expects.
/// </summary>
internal sealed class Script : IScenario
{
    private readonly JsonObject script;

    public Script(JsonObject script)
    {
        string[] fields = ["name", "operations", "steps", "metrics"];
        if (script.Count != fields.Length || fields.Any(key => !script.ContainsKey(key)))
            throw new ArgumentException("Invalid script fields.");
        _ = Operations(script);
        foreach (var (_, value) in script["metrics"]!.AsObject())
        {
            var metric = value!.AsObject();
            if (metric.Count != 1 || !((string?)metric["size"] == "ledger"
                || metric["count"] is JsonValue count && count.TryGetValue(out string? _)))
                throw new ArgumentException("Unknown metric.");
        }
        ValidateSteps(script["steps"]!.AsArray());
        this.script = script;
    }

    private static readonly Dictionary<string, (string[] Required, string[] Optional)> Shapes = new(StringComparer.Ordinal)
    {
        ["mark"] = (["mark"], ["agent"]),
        ["note"] = (["note"], ["agent"]),
        ["read"] = (["read"], ["value", "posted", "into", "agent"]),
        ["write"] = (["write", "key", "commit"], ["agent"]),
        ["call"] = (["call"], ["agent"]),
        ["set"] = (["set", "to"], []),
        ["count"] = (["count"], []),
        ["if"] = (["if", "is", "then"], ["else"]),
        ["try"] = (["try", "catch"], ["kind", "all"]),
        ["gather"] = (["gather"], []),
    };

    private static void ValidateSteps(JsonArray steps)
    {
        foreach (var node in steps)
        {
            var step = node!.AsObject();
            var heads = Shapes.Keys.Where(step.ContainsKey).ToArray();
            if (heads.Length != 1) throw new ArgumentException("Unknown or ambiguous step.");
            string kind = heads[0];
            var (required, optional) = Shapes[kind];
            if (required.Any(key => !step.ContainsKey(key))
                || step.Any(pair => !required.Contains(pair.Key) && !optional.Contains(pair.Key)))
                throw new ArgumentException("Invalid step fields.");
            if (kind == "read" && step.ContainsKey("value") == step.ContainsKey("posted"))
                throw new ArgumentException("A read requires exactly one of value and posted.");
            if (kind == "write" && (string?)step["commit"] is not ("fresh" or "never"))
                throw new ArgumentException("A write commits fresh or never.");
            if (kind == "if")
            {
                ValidateSteps(step["then"]!.AsArray());
                if (step["else"] is { } otherwise) ValidateSteps(otherwise.AsArray());
            }
            else if (kind == "try")
            {
                ValidateSteps(step["try"]!.AsArray());
                ValidateSteps(step["catch"]!.AsArray());
            }
            else if (kind == "gather")
                foreach (var nodeBody in step["gather"]!.AsArray())
                {
                    var body = nodeBody!.AsArray();
                    if (body.Count == 0 || !Starts(body[0]!.AsObject()))
                        throw new ArgumentException("A member starts with an operation.");
                    ValidateSteps(body);
                }
        }
    }

    private static bool Starts(JsonObject step)
    {
        if (step.ContainsKey("read") || step.ContainsKey("write") || step.ContainsKey("call")) return true;
        return step["try"] is JsonArray body && body.Count > 0 && Starts(body[0]!.AsObject());
    }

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
            "call" => OperationKind.Call,
            _ => throw new ArgumentException("Unknown capability."),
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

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
    private readonly State state;

    internal sealed class State
    {
        public HashSet<string> Ledger { get; } = new(StringComparer.Ordinal);
        public Dictionary<string, string> Vars { get; } = new(StringComparer.Ordinal);
        public Dictionary<string, int> Counters { get; } = new(StringComparer.Ordinal);
        public HashSet<string> Omitted { get; } = new(StringComparer.Ordinal);
        public List<(int Attempt, int Rule)> Pending { get; } = [];
        // The arm's trial, which a custom handler is not given.
        public Trial? Trial { get; private set; }
        public Dictionary<string, (TaskCompletionSource Release, Task Work)> Tasks { get; } = new(StringComparer.Ordinal);

        public void Reset(Trial trial)
        {
            Ledger.Clear();
            Vars.Clear();
            Counters.Clear();
            Omitted.Clear();
            Pending.Clear();
            Trial = trial;
            Tasks.Clear();
        }
    }

    public Script(JsonObject script, State? state = null)
    {
        string[] requiredFields = ["name", "operations", "steps", "metrics"];
        if (requiredFields.Any(key => !script.ContainsKey(key))
            || script.Any(pair => !requiredFields.Contains(pair.Key) && pair.Key != "handlers"))
            throw new ArgumentException("Invalid script fields.");
        _ = Operations(script);
        foreach (var (_, value) in script["metrics"]!.AsObject())
        {
            var metric = value!.AsObject();
            if (metric.Count != 1 || !((string?)metric["size"] == "ledger"
                || metric["count"] is JsonValue count && count.TryGetValue(out string? _)))
                throw new ArgumentException("Unknown metric.");
        }
        if (script["handlers"] is JsonObject handlerSpecs)
            foreach (var (name, node) in handlerSpecs)
            {
                if (new[] { "fail", "timeout", "delay", "defer", "replace", "response_loss", "outage", "late", "redeliver" }.Contains(name, StringComparer.Ordinal))
                    throw new ArgumentException("Cannot register a built-in handler.");
                var spec = node!.AsObject();
                if (spec.Any(pair => pair.Key is not ("effect" or "phase" or "inside"))
                    || (string?)spec["effect"] is not ("fail" or "continue")
                    || (string?)spec["phase"] is not (null or "admit" or "dispatch" or "response"))
                    throw new ArgumentException("Invalid custom handler.");
                ValidateInside(spec["inside"], "observe");
            }
        ValidateSteps(script["steps"]!.AsArray());
        this.script = script;
        this.state = state ?? new State();
    }

    public static Dictionary<string, FaultHandler> Handlers(JsonObject script, State state)
    {
        var handlers = new Dictionary<string, FaultHandler>(StringComparer.Ordinal);
        if (script["handlers"] is not JsonObject specs) return handlers;
        foreach (var (name, node) in specs)
        {
            var spec = node!.AsObject();
            FaultHandler handler = (context, _) =>
            {
                foreach (var step in spec["inside"]?.AsArray() ?? []) Observe(state.Trial!, step!.AsObject());
                if ((string?)spec["effect"] == "fail")
                    return ValueTask.FromResult(FaultEffect.Fail);
                state.Vars[context.Fault.Kind] = "yes";
                state.Pending.Add((context.Attempt, context.Rule));
                return ValueTask.FromResult(FaultEffect.Continue);
            };
            string phase = (string?)spec["phase"] ?? "admit";
            if (phase != "admit")
                handler = FaultPhases.Phased(phase switch
                {
                    "dispatch" => FaultPhase.Dispatch,
                    "response" => FaultPhase.Response,
                    _ => throw new ArgumentException("Unknown custom phase."),
                }, handler);
            handlers.Add(name, handler);
        }
        return handlers;
    }

    private static readonly string[] Slots = ["subject", "value", "revision", "actor", "unit", "source"];

    private static readonly Dictionary<string, (string[] Required, string[] Optional)> Shapes = new(StringComparer.Ordinal)
    {
        ["mark"] = (["mark"], ["agent"]),
        ["note"] = (["note"], ["agent"]),
        ["read"] = (["read"], ["value", "posted", "into", "agent", "unchanged", "inside"]),
        ["write"] = (["write", "key", "commit"], ["agent", "inside", "again", "into"]),
        ["settle"] = (["settle"], []),
        ["call"] = (["call"], ["agent", "inside"]),
        ["observe"] = (["observe"], [.. Slots, "complete", "times", "states"]),
        ["spawn"] = (["spawn", "steps"], []),
        ["join"] = (["join"], []),
        ["attempt"] = (["attempt"], []),
        ["omit"] = (["omit"], []),
        ["set"] = (["set", "to"], []),
        ["count"] = (["count"], []),
        ["if"] = (["if", "is", "then"], ["else"]),
        ["try"] = (["try", "catch"], ["kind", "all"]),
        ["gather"] = (["gather"], []),
        ["wait"] = (["wait"], []),
        ["expose"] = (["expose"], []),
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
            if (kind == "write" && (string?)step["commit"] is not ("fresh" or "never" or "unknown"))
                throw new ArgumentException("A write commits fresh, never or unknown.");
            if (kind == "write" && step.ContainsKey("again") &&
                (step["again"] is not JsonObject again
                || again.Any(p => p.Key is not ("key" or "commit" or "when"))
                || !Is<string>(again["key"]) || !Is<string>(again["commit"])
                || (string?)again["commit"] is not ("fresh" or "never" or "unknown" or "raise")
                || again.ContainsKey("when") && !Is<string>(again["when"])))
                throw new ArgumentException("Invalid second delivery.");
            if (kind == "settle" && (!Is<bool>(step["settle"]) || (bool?)step["settle"] != true))
                throw new ArgumentException("A settle step states true.");
            if (kind == "read" && step["unchanged"] is { } unchanged && (bool?)unchanged is null)
                throw new ArgumentException("unchanged is boolean.");
            if (kind == "wait" && ((int?)step["wait"] is not { } ms || ms < 0))
                throw new ArgumentException("A wait needs a nonnegative duration.");
            if (kind == "expose" && (string?)step["expose"] is not ("applied" or "ineffective"))
                throw new ArgumentException("An exposure report is applied or ineffective.");
            if (kind is "attempt" or "omit" && !Is<string>(step[kind]))
                throw new ArgumentException($"{kind} names a counter or a metric.");
            if (kind == "read" && step.ContainsKey("inside") && step.ContainsKey("unchanged"))
                throw new ArgumentException("An unchanged read has no inside.");
            if (kind == "read") ValidateInside(step["inside"], "observe");
            else if (kind is "write" or "call") ValidateInside(step["inside"], "observe", "attempt", "spawn", "join", "settle");
            else if (kind == "spawn") ValidateInside(step["steps"], "observe", "settle");
            else if (kind == "observe" && (!Is<string>(step["observe"]) || Slots.Any(slot => step.ContainsKey(slot) && !Is<int>(step[slot]))
                || step.ContainsKey("complete") && !Is<bool>(step["complete"])
                || step.ContainsKey("times") && !(Is<int>(step["times"]) && (int)step["times"]! is >= 1 and <= 64)
                || step.ContainsKey("states") && !(Is<string>(step["states"]) && (string)step["states"]! is "anchor" or "call")))
                throw new ArgumentException("Invalid fact.");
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
                        throw new ArgumentException("A member starts with an operation or virtual wait.");
                    ValidateSteps(body);
                }
        }
    }

    private static bool Is<T>(JsonNode? node) => node is JsonValue value && value.TryGetValue(out T? _);

    private static void ValidateInside(JsonNode? steps, params string[] allowed)
    {
        if (steps is null) return;
        if (steps.AsArray().Any(step => !allowed.Any(step!.AsObject().ContainsKey)))
            throw new ArgumentException($"Only {string.Join(", ", allowed)} steps can run here.");
        ValidateSteps(steps.AsArray());
    }

    private static bool Starts(JsonObject step)
    {
        if (step.ContainsKey("read") || step.ContainsKey("write") || step.ContainsKey("call")) return true;
        if (step.ContainsKey("wait")) return true;
        return step["try"] is JsonArray body && body.Count > 0 && Starts(body[0]!.AsObject());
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
        state.Reset(trial);
        await BlockAsync(trial, state, script["steps"]!.AsArray(), cancellationToken);
        var metrics = new Dictionary<string, int>(StringComparer.Ordinal);
        foreach (var (name, spec) in script["metrics"]!.AsObject().Where(pair => !state.Omitted.Contains(pair.Key)))
            metrics[name] = spec!["size"] is not null ? state.Ledger.Count : state.Counters.GetValueOrDefault((string)spec["count"]!);
        return metrics;
    }

    private static async Task BlockAsync(Trial trial, State state, JsonArray steps, CancellationToken cancellationToken)
    {
        foreach (var step in steps) await StepAsync(trial, state, step!.AsObject(), cancellationToken);
    }

    // The steps that an operation's action runs before it returns.
    private static Task InsideAsync(Trial trial, State state, JsonObject step, CancellationToken cancellationToken) =>
        BlockAsync(trial, state, step["inside"]?.AsArray() ?? [], cancellationToken);

    private static void Observe(Trial trial, JsonObject step)
    {
        int Slot(string name) => (int?)step[name] ?? 0;
        var states = (string?)step["states"];
        var fact = new Fact((string)step["observe"]!, Slot("subject"), Slot("value"), Slot("revision"), Slot("actor"),
            Slot("unit"), Slot("source"), (bool?)step["complete"] ?? true, states == "anchor" ? 1 : 0, states == "call" ? 1 : 0);
        for (int times = (int?)step["times"] ?? 1; times > 0; times--) trial.Observe(fact);
    }

    private static async Task StepAsync(Trial trial, State state, JsonObject step, CancellationToken cancellationToken)
    {
        string agent = (string?)step["agent"] ?? "agent";
        if (step["mark"] is { } mark) trial.Mark((string)mark!, agent);
        else if (step["note"] is { } note) trial.Note((string)note!, agent);
        else if (step["read"] is { } read)
        {
            var action = new Func<CancellationToken, Task<string>>(async token =>
            {
                string answer = step["posted"] is { } key
                    ? state.Ledger.Contains((string)key!) ? "yes" : "no"
                    : (string)step["value"]!;
                await InsideAsync(trial, state, step, token);
                return answer;
            });
            bool unchanged = (bool?)step["unchanged"] == true;
            var result = unchanged || step["inside"] is not null
                ? await trial.ReadAsync((string)read!, action, value =>
                {
                    foreach (var inner in step["inside"]?.AsArray() ?? []) Observe(trial, inner!.AsObject());
                    return unchanged && value == (string)step["value"]! ? throw new UnchangedException() : value;
                }, agent)
                : await trial.ReadAsync((string)read!, action, agent);
            if (step["into"] is { } into) state.Vars[(string)into!] = result;
        }
        else if (step["write"] is { } write)
        {
            bool delivered = false;
            var reply = await trial.WriteAsync((string)write!, async token =>
            {
                var request = delivered && step["again"] is JsonObject again ? again : step;
                delivered = true;
                if (request["when"] is { } condition && state.Vars.GetValueOrDefault((string)condition!) != "yes")
                    request = step;
                string commit = (string)request["commit"]!, key = (string)request["key"]!;
                if (commit == "raise") throw new InvalidOperationException("The duplicate failed.");
                bool committed = commit != "never" && state.Ledger.Add(key);
                await InsideAsync(trial, state, step, token);
                return commit == "unknown" ? Receipt<string>.Unknown(key) : new Receipt<string>(key, committed);
            }, agent);
            if (step["into"] is { } into) state.Vars[(string)into!] = reply;
        }
        else if (step["settle"] is not null) await trial.SettleAsync();
        else if (step["call"] is { } call)
            await trial.CallAsync((string)call!, async token =>
            {
                await InsideAsync(trial, state, step, token);
                return true;
            }, agent);
        else if (step["observe"] is not null) Observe(trial, step);
        else if (step["spawn"] is { } spawned)
        {
            var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            state.Tasks.Add((string)spawned!, (release, trial.Fork(async token =>
            {
                await release.Task.WaitAsync(token);
                await BlockAsync(trial, state, step["steps"]!.AsArray(), token);
            })));
        }
        else if (step["join"] is { } joined)
        {
            if (state.Tasks.Remove((string)joined!, out var task))
            {
                task.Release.SetResult();
                await task.Work;
            }
        }
        else if (step["attempt"] is { } attempt) state.Counters[(string)attempt!] = trial.Attempt ?? 0;
        else if (step["omit"] is { } omitted) state.Omitted.Add((string)omitted!);
        else if (step["set"] is { } set) state.Vars[(string)set!] = (string)step["to"]!;
        else if (step["count"] is { } count)
            state.Counters[(string)count!] = state.Counters.GetValueOrDefault((string)count!) + 1;
        else if (step["if"] is { } name)
        {
            bool match = state.Vars.TryGetValue((string)name!, out var value) && value == (string)step["is"]!;
            await BlockAsync(trial, state, match ? step["then"]!.AsArray() : step["else"]?.AsArray() ?? [], cancellationToken);
        }
        else if (step["try"] is { } body)
        {
            try
            {
                await BlockAsync(trial, state, body.AsArray(), cancellationToken);
            }
            catch (InjectedFault signal)
            {
                if (step["kind"] is { } kind) state.Vars[(string)kind!] = signal.Kind;
                await BlockAsync(trial, state, step["catch"]!.AsArray(), cancellationToken);
            }
            catch (Exception error) when ((bool?)step["all"] == true
                && error is not (ExperimentStoppedException or OperationCanceledException))
            {
                await BlockAsync(trial, state, step["catch"]!.AsArray(), cancellationToken);
            }
        }
        else if (step["gather"] is { } members)
            await trial.GatherAsync(members.AsArray()
                .Select(member => (Func<CancellationToken, Task>)(token => BlockAsync(trial, state, member!.AsArray(), token)))
                .ToArray());
        else if (step["wait"] is { } wait)
            await trial.Clock.SleepAsync((int)wait, cancellationToken);
        else if (step["expose"] is { } exposure)
        {
            if (state.Pending.Count == 0) throw new ArgumentException("No custom exposure is pending.");
            var pending = state.Pending[0];
            state.Pending.RemoveAt(0);
            trial.Expose(pending.Attempt, pending.Rule, (string)exposure! == "applied");
        }
        else
            throw new ArgumentException($"Unknown step {step.ToJsonString()}.", nameof(step));
    }
}

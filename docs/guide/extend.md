# Extend Perturb

An extension is trusted host code, not a sandbox. Write an adapter for a framework, add a custom fault or an evaluator, and show four results for each before you trust it.

## Write an adapter

An adapter connects a framework's extension point to the session, so the agent's dependencies become operations without hand-written wrappers.

1. Find the narrowest seam that sees every invocation, such as a tool middleware, an HTTP handler or a client decorator.
2. Map each invocation to one operation name, and require the host to register it. Look the name up in `session.operations` (`trial.Operations`). Pass an unknown name to `session.call`, which rejects it and ends the arm as Infrastructure Error, instead of letting the call run unobserved.
3. Route the invocation through `session.read`, `write` or `call` according to its capability. For a write, observe the commit from the system of record, never from the return value.
4. Turn `Injected` (`InjectedFault`) into the error your framework would produce for that dependency, so the agent's own error handling runs. Let `ExperimentStopped` propagate; in .NET, translate `ExperimentStoppedException` into the framework's terminate signal.
5. If the framework can fail on its own, record those failures with `session.note`, never `mark`, so observing does not change a verdict.
6. Test the adapter with the four results in [Validate an extension](#validate-an-extension), and add a test where an unregistered name ends the arm as Infrastructure Error.

[`perturb/adapters/agent_framework.py`](../../python/perturb/adapters/agent_framework.py) (about 70 lines), [`perturb/adapters/tools.py`](../../python/perturb/adapters/tools.py) and [`PerturbTools.cs`](../../dotnet/Perturb.Extensions.AI/PerturbTools.cs) are complete examples.

## Build an adapter on a port

An adapter turns a framework's traffic into operations. Build it on a `Port`, the surface the shipped adapters use ([ADR 0024](../adr/0024-port.md)). A port adds what only an adapter knows to the scenario API:

- `offers`, the custom kinds it can apply at a call, so `explore` tries them there. A kind no handler is registered for is dropped.
- `defect(error)` / `Defect(error)`, which ends the arm as Infrastructure Error even if the framework swallows the exception. Raise or throw what it returns. A summary names that exception by its type only, since its message can quote the wire ([ADR 0050](../adr/0050-what-a-record-and-a-summary-keep.md)); the row's error keeps it.
- `expose(attempt, rule, applied)` / `Expose(...)`, its report of what a continued effect did ([above](attempts.md#a-fault-that-changed-nothing)), and `try_expose` / `TryExpose` / `tryExpose` for a report that can come after the arm ended, such as when the client reads a body: it reports nothing and returns false once the arm has ended or while it stops ([ADR 0072](../adr/0072-a-cut-the-client-never-read.md)).
- `member(turn, index, count, work)` / `MemberAsync(...)`, which runs a tool call that the framework runs at once with the other calls of its model answer, so the answer's calls are one gather ([parallel tool calls](scenarios.md#tool-calls-a-framework-runs-at-once)).
- In C#, the request's own `CancellationToken`, and `Port.Interrupted(error, token)` to leave a cancelled or stopped request's effects unknown. In TypeScript, the request's own `AbortSignal` as `signal` in `PortOptions` and `PortReadOptions`: an aborted request is refused before its call is counted, and its delays, deferrals and custom handlers stop waiting when it aborts. The shipped `fetch`, MCP and A2A wrappers pass the signal of the request they wrap. In Python, cancellation and the arm's stop derive from `BaseException`, so `except Exception` never sees them.

```python
from contextvars import ContextVar
from perturb import FaultContext, Port, Session, phased

FLIGHT: ContextVar[list[FaultContext] | None] = ContextVar("flight", default=None)

async def garble(context: FaultContext):
    flight = FLIGHT.get()
    if flight is None:
        return "fail"
    flight.append(context)
    return "continue"

INTERVENTIONS = {"garble": phased("response", garble)}

class Garbler:
    def __init__(self, session: Session):
        self._port = Port(session)

    async def lookup(self, source):
        flight: list[FaultContext] = []
        token = FLIGHT.set(flight)
        try:
            text = await self._port.call("lookup", source, offers={"garble"})
        finally:
            FLIGHT.reset(token)
        for context in flight:
            self._port.expose(context.attempt, context.rule, text[::-1] != text)
            text = text[::-1]
        return text
```

```csharp
sealed class Garbler(Trial trial)
{
    private readonly Port port = new(trial);

    public async Task<string> LookupAsync(Func<CancellationToken, Task<string>> source, CancellationToken ct)
    {
        var flight = new List<FaultContext>();
        Flight.Value = flight;   // an AsyncLocal the garble handler appends to
        string text;
        try { text = await port.CallAsync("lookup", source, offers: Offered, cancellationToken: ct); }
        finally { Flight.Value = null; }
        foreach (var context in flight)
        {
            var garbled = new string(text.Reverse().ToArray());
            port.Expose(context.Attempt, context.Rule, garbled != text);
            text = garbled;
        }
        return text;
    }
}
```

The complete adapters, with their negative controls, are in [`python/tests/test_port.py`](../../python/tests/test_port.py) and [`dotnet/Perturb.Tests/PortTests.cs`](../../dotnet/Perturb.Tests/PortTests.cs).

## Add a custom fault

1. Bind the fault to an exact operation, with the weakest capability that works.
2. Choose a kind name that is not built in, and write a handler.
   - Python: `async def handler(ctx: FaultContext) -> Literal["continue", "fail"]`, passed as `run(interventions={"stale_quote": handler})`. Load the definition with `Experiment.load(path, custom=frozenset({"stale_quote"}))`.
   - C#: a `FaultHandler` delegate returning `FaultEffect.Continue` or `FaultEffect.Fail`, passed to `new Runner(registry, faults)`.
3. The handler receives a `FaultContext`: the `Fault`, the trial number, the 1-based `rule` index in the definition, `call` (the arm's global call number, counting every operation), the agent and `attempt` (the running call's `seq`, as `session.attempt` gives it). It runs inside the operation call, so in Python a `ContextVar` set by the scenario is visible to it. `fail` raises `Injected` at the operation; `continue` runs the real operation after the handler's side effect.
4. A custom `inject` is emitted before invoking the handler. It does not prove that the handler finished, changed anything or reached the client. Pair it with a [check of the intended effect](../architecture/domain.md#what-a-rule-proves). Avoid overlapping a custom kind that can stop dispatch with another pre-dispatch rule. The v1 reader cannot tell that stop from a missing injection. In `perturb.dev/v3alpha1` the injection records `stop`, and a continued one stays `unknown` until you [report its exposure](attempts.md#a-fault-that-changed-nothing); until then the treatment cannot pass.

Custom kinds need `apiVersion` `perturb.dev/v1` or `perturb.dev/v3alpha1`. The CLIs reject them in `run` and `explore`, because they cannot load your code; `validate` reports the unknown kind, and `replay`, `report`, `compare` and `pool` accept records that contain them. `explore()` and `ExploreAsync` in the SDKs take the same handlers as a run and place a custom fault on every call of its operation, and on every call whose adapter offers its kind. The JSON Schema accepts any label as a kind and cannot check that a host registers it.

## Add an evaluator

Built-in checks (`max`, `min`, `require`, `before`, `within`) cover metric limits and event order. For anything else, declare an evaluator check in the definition and register a function under the same name:

```json
{"kind": "evaluator", "name": "bounded"}
```

- Python: `run(..., evaluators={"bounded": bounded})`, where `bounded(observation)` returns `True`, `False` or `None`.
- C#: `new Runner(registry, evaluators: new Dictionary<string, Evaluator> { ["bounded"] = Bounded })`, where `Bounded(observation, cancellationToken)` returns `ValueTask<bool?>`.

The evaluator receives an immutable `Observation` of one arm: trial number, arm, events and metrics. Return true to pass, false for a violation, and `None`/`null` when the evidence is insufficient; that makes the arm Inconclusive, never Passed. Throwing an exception, or returning anything else in Python, makes the arm Infrastructure Error. The check is numbered by its place in `checks`, like any other.

Every evaluator check needs a registered function, and every registered function needs a check; both mistakes fail before any trial runs. The definition therefore lists every check that a verdict rests on. The CLIs cannot run evaluators. Readers cannot recompute an evaluator verdict, so `replay` and `report` accept it as recorded by the host that ran it and verify everything else.

## Validate an extension

Before trusting a new scenario, adapter, fault or evaluator, show four results:

1. the control passes;
2. a deliberately broken implementation fails;
3. a fault whose selector never matches gives Not Exercised, not Passed;
4. the corrected implementation passes.

The runnable [Python example](../../samples/extensions.py) and the [C# consumer](../../samples/dotnet/Program.cs) add a time-derived mark, a custom fault, an evaluator, a SQLite store and CSV output. Store `run.json` as restricted evidence: labels and metrics can reveal business data.

## Catch a false refund reply with a v1 evaluator

Run the [Python host](../../samples/semantic_refund.py) or the [C# host](../../samples/semantic-refund/Program.cs) with its [synthetic fixture](../../dotnet/Perturb.Tests/SemanticRefundFixture.cs). From the repository root, with the local Python package installed or the .NET 10 SDK:

```powershell
python samples\semantic_refund.py broken artifacts\reply-py-broken
python samples\semantic_refund.py fixed artifacts\reply-py-fixed
dotnet run --project samples\semantic-refund -c Release -- broken artifacts\reply-cs-broken
dotnet run --project samples\semantic-refund -c Release -- fixed artifacts\reply-cs-fixed
```

Each command writes a report and `run.json`. Expect `broken violation check-4` (exit 1) and `fixed passed` (exit 0). Neither workflow retries. Each fresh control posts refund A once and reports the positive receipt. In treatment the acknowledgement is lost after commit. The consumer sees `none` instead of `paid` from the substituted status read. The broken workflow relays that false answer; the fixed one reads the trusted ledger separately (`reconciled=1`) before answering.

The [original three checks](../../integrations/agents/stale-status.json) see one refund and a `replied` mark in either case. With only that evidence the two workflows produce identical rows. The [new definition](../../samples/semantic-refund.json) keeps those checks and adds three:

4. `contradictions` counts a false status or a claim about the wrong order. At delivery a separate probe compares the delivered enum, not the intended answer, with the ledger snapshot. Unavailable truth or an ambiguous assertion leaves the comparison unknown. The refund count comes from the ledger regardless of the answer.
5. `exposure_ok` reads the public observation's arm and four counts: `ack_seen`, `loss_after_post`, `status_seen`, `replica_differs`. Expect `(1,0,0,0)` in control and `(0,1,1,1)` in treatment. An `inject` alone does not prove that the consumer saw different data. Missing evidence, an unchanged replacement or a skipped status read gives `missing-5` (the skipped read also gives `miss-2`). A known violation still fails; that treatment is excluded from the measured failure rate.
6. `resolved` requires a definite disposition for A. A refusal, handoff or silence cannot satisfy it; silence also misses `replied`. An unclassifiable reply omits `resolved` rather than claiming refusal. Missing evidence alone is Inconclusive, while a throwing probe is Infrastructure Error (both exit 3).

This is an offline SDK example, not a model run or a general text interpreter. The host delivers a closed set of synthetic claims and records counts, not replies. Only an SDK host registering `exposure_ok` can execute this definition. Either CLI can `replay` the record to verify its built-in checks and trace, but it trusts the host's evaluator decision and cannot reconstruct the claim, authenticate the ledger or re-evaluate exposure.

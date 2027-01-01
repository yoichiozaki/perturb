# Run and write scenarios

A scenario is one isolated run of your agent ([the guide](../api.md) explains the terms). This page shows how to run an experiment and write a scenario in each SDK, how Perturb orders concurrent calls, how an arm is bounded and stopped, and what a run records about where it came from.

## Python

Install the wheel with the extras you need: `perturb-agents[agent-framework]` adds Microsoft Agent Framework, and `perturb-agents[http]` adds `httpx2` for the HTTP adapter. The core has no runtime dependencies. The public API is in `perturb`; adapters are in `perturb.adapters`, and record files are handled by `perturb.reporting`.

A synchronous scenario can be passed as `perturb.adapters.sync.scenario(fn)`.
It runs `fn(session)` in a daemon thread of the arm's own, with a copy of the current
context; it must return the metrics dictionary, not an awaitable or a generator. This adapter
does not make the session's asynchronous operations synchronous: those still
need an asynchronous caller on the owning event loop. The plain-tool and HTTP
adapters support synchronous tools and clients from the worker. For
[`attach`](attach.md), wrap a synchronous `send` in `perturb.adapters.sync.send(fn)`;
it runs the same way.

A deadline or caller cancellation abandons the worker, not the underlying
thread. Isolate its external state per arm: the worker can still produce
external effects after the arm ends, while later requests to the ended session
are refused. Neither later arms nor the end of `asyncio.run` waits for an
abandoned worker, and the exit of the process stops it wherever it is, without
running its `finally` blocks.

### Run an experiment

```python
import asyncio
from pathlib import Path

from perturb import Experiment, run
from perturb.reporting import report


async def main() -> None:
    plan = Experiment.load("integrations/agents/ack-loss.json")
    result = await run(
        plan,
        scenario,                  # async (Session) -> dict[str, int], below
        target="agent-refund",     # must equal plan.target
        operations={"lookup_order": "read", "issue_refund": "write", "model": "call"},
        variant="fixed",           # a label stored in the record
        manifest={"model": "gpt-5.4-nano"},
    )
    report(result, Path("out"))    # run.json, report.html, junit.xml, stats.json
    result.assert_passed()         # raises AssertionError unless every arm passed


asyncio.run(main())
```

`run` validates the plan against the operations, runs `plan.trials` control and treatment pairs, and returns a `Run`. It skips a treatment whose control did not pass, because a fault cannot be blamed for a failure the agent already has. It stops at the first Aborted or Infrastructure Error arm. Optional arguments:

- `stop`: a zero-argument callable checked before each operation. Returning true aborts the run, which works as a kill switch.
- `evaluators`: a mapping from name to function for the definition's `evaluator` checks (see [evaluators](extend.md#add-an-evaluator)).
- `interventions`: handlers for custom fault kinds, keyed by kind (see [custom faults](extend.md#add-a-custom-fault)).
- `manifest`: provenance labels (see [provenance](#provenance-manifest)).

`Experiment(name, target, hypothesis, faults, checks, trials=1, seed=0, max_calls=64, deadline_ms=300000)` builds a plan in code from frozen `Fault` and `Check` records; pass tuples. `definition()` returns the JSON form, and `validate(target, operations)` checks a plan without running it.

`assert_passed()` lists every arm that did not pass, with its issues. For an Infrastructure Error or an unhandled fault, it also names the exception, which each row keeps in memory as `Trial.error`; an attached agent's row also keeps the exception its request handler raised. It prints the message only of an exception that Perturb's core wrote (an injected fault, a metric it refused, a defect it found); an exception that your scenario, a fault handler, a replacement or `Port.defect` raised appears as `ConnectionError (message not shown; read the row's error)`, because a test log or a CI system keeps what a summary prints, and exception text can contain customer data ([ADR 0050](../adr/0050-what-a-record-and-a-summary-keep.md)). Records never contain it. An exploration keeps the rows of the definition's control arms, the only arms of the definition it runs, in memory as `Exploration.baseline` (`Baseline` in C#, `baseline` in TypeScript), with their errors; an exploration read from a file has none. `perturb.reporting.read_record(path)` loads and verifies a `run.json`, and `exit_code(run)` returns the CLI's exit code for a run or an exploration.

### Write a scenario

Create every piece of mutable state inside the scenario, so the control and the treatment never share a ledger, a cache or a conversation. Return measurements only from sources the agent cannot fake.

```python
from perturb import Injected, Receipt, Session


async def scenario(session: Session) -> dict[str, int]:
    ledger: list[str] = []

    async def fetch_order() -> str:
        return "order-1"

    async def post() -> Receipt[str]:
        ledger.append("refund")
        return Receipt("rf-1", committed=True)

    try:
        await session.read("lookup_order", fetch_order)
        await session.write("issue_refund", post)
        session.mark("replied")
    except Injected:
        session.mark("handoff")     # the agent's recovery path
        session.mark("replied")
    return {"refunds": len(ledger)}
```

- `session.read(name, fn)`, `session.write(name, fn)` and `session.call(name, fn)` run one invocation of an operation. `fn` is a coroutine function with no arguments. For `write`, `fn` returns `Receipt(value, committed)`, and `committed` must reflect a real change, because `response_loss` fires only after a committed write; a `v3alpha1` definition also accepts [`Receipt.unknown(value)`](attempts.md#name-the-attempt-opt-in-v3alpha1) when the host cannot tell. A `replace` fault makes `read` return the fault's label instead of calling `fn`; with `read(name, fn, replacement=f)` it returns `f(label)`, so the host can turn a label such as `stale` into a realistic but wrong value. A `replacement` whose value would equal what `fn` returns raises `perturb.Unchanged()`: in a `perturb.dev/v3alpha1` arm `read` then calls `fn` and records the `replace` as ineffective, so the treatment is Not Exercised rather than passed, and in `v1` the arm ends as Infrastructure Error ([ADR 0073](../adr/0073-a-replacement-that-changed-nothing.md)). A `replacement` that raises anything else ends the arm as Infrastructure Error, even if the exception is caught.
- `@session.instrument(name)` decorates an async function as a `call` operation.
- One arm runs one operation at a time. Concurrent operations wait for each other; outside a gather they go in the order they arrive.
- An armed fault raises `Injected`, with `kind` set to the fault kind. Catch it where your application would handle a dependency failure.
- `session.mark(name)` records a state that rules (`after`) and built-in checks refer to, such as `handoff` or `replied`. `session.note(name)` records a diagnostic that rules and built-in checks ignore (`within` windows do not count notes); host-registered evaluators still receive the full event tuple including notes. `mark`, `note` and `observe` can be called from any thread while the arm runs; a report made after the arm ended is refused.
- `session.spawn(factory)` starts managed child work. Await it before returning. Raw tasks and threads are invisible to Perturb and are not cancelled at the deadline.
- `await session.gather(*factories)` runs work at once, such as parallel tool calls, with Perturb choosing the order of its operations, and returns the results in order ([concurrent calls](#concurrent-calls)).
- `session.stop()` ends the arm as Aborted. It raises `ExperimentStopped`, a `BaseException`, so a framework that turns `Exception` into a tool error cannot swallow it. If something swallows it anyway, the arm still ends Aborted.
- `session.treatment`, `session.number` and `session.operations` identify the arm and its registered operations. Do not branch the agent's behavior on them; adapters use `operations` to route calls. `session.seed` is the run's seed, for a seeded stand-in that should vary between runs ([failure rates](measure.md#a-pass-states-the-failure-rate-it-rules-out)).

These mistakes end the arm as **Infrastructure Error**, even if your code or the framework catches the exception: calling an operation that is not registered, calling it through the wrong method (for example `session.read` for a `write`), calling an operation inside another, an agent, mark or note name that is not a label (such as `Refund Agent`, with a space: use `refund-agent`), using the session after its arm ended (for example from a task that outlived the scenario or that runs on when Perturb cancels it), a write action that does not return a `Receipt`, an unknown receipt in a `v1` run, a custom fault handler that raises, a handler that returns something other than `"continue"` or `"fail"`, and a request cancelled on its own while its call still owes an injection (below). The error message names the operation and the fix.

A request can be cancelled without its arm: a tool call bounded by its own timeout (`asyncio.wait_for`, a `CancellationToken` passed to the call, an `AbortSignal` in TypeScript), or a parallel branch that loses a race. Its cancellation propagates as usual, unless the call still owes an injection: a selected rule not yet recorded (a `delay` followed by a `fail`, cancelled in the delay), a custom handler that has not answered, or a `fail`, `timeout` or `replace` that a deferral holds. Then the record could not show the fault the definition selected, so the arm ends as Infrastructure Error and refuses all further work. A `delay` that is its call's last rule owes nothing: a delay, then your own timeout, then a retry stays a decisive arm. Place a fault so that a deliberate cancellation does not cut it ([ADR 0043](../adr/0043-cancelled-requests-and-joined-children.md)).

An exception that escapes the scenario also ends the arm as Infrastructure Error, because Perturb cannot tell an agent bug from a broken harness. When an adapter turns a fault into the client library's own error, such as a 429 response, decide in the scenario what your application does with that error, and record the outcome as a mark or metric that a check reads.

### pytest

Installing the wheel registers a `perturb_report` fixture and a `--perturb-out DIR` option. `perturb_report(result)` writes the record and HTML report into a numbered folder under one named after the test, `<folder>/1` for the first call, `<folder>/2` for the second and so on, so a test that reports twice keeps both, and attaches each report path to the test's JUnit XML entry. The folder's name is the test's id without its parameters, which can hold test data, followed by `-` and the first 8 hex digits of the SHA-256 digest of the whole id, so each parametrized case keeps its own folder.

## C#

Reference the `Perturb` package for the engine and `Perturb.Extensions.AI` for tools that run through `Microsoft.Extensions.AI`. The `Perturb.Cli` tool runs the built-in scenarios only.

Neither library needs reflection-based JSON serialization: both test suites run with it turned off, as it is in trimmed and Native AOT apps. `Perturb` is marked AOT-compatible, so its build fails on code that trimming could break, and a Native AOT app on Windows ran an experiment, wrote the reports and read its record back. No Native AOT app has been built with `Perturb.Extensions.AI`, and the package is not marked, because the analyzer package the mark adds is versioned with the installed SDK and would break its locked restore on other machines.

### Run an experiment

```csharp
using Perturb;
using Perturb.Adapters;

var registry = new ScenarioRegistry();
registry.Register("agent-refund", RefundScenario.Operations, variant => new RefundScenario(variant));
var runner = new Runner(registry, FaultHttpHandler.Faults);    // custom fault handlers are optional
var plan = runner.Parse(File.ReadAllText("integrations/agents/ack-loss.json"));
Run result = await runner.RunAsync(plan, "fixed", cancellationToken,
    manifest: new Dictionary<string, string> { ["model"] = "gpt-5.4-nano" });
Reports.Write(result, "out");    // run.json, report.html, junit.xml, stats.json
result.AssertPassed();           // throws unless every arm passed
```

`new Runner(registry, faults, evaluators, stop)` holds the registered targets, custom fault handlers, named `Evaluator` delegates and a kill-switch callback. Register every target before sharing a runner. `RunAsync` has the same control and treatment semantics as Python. Cancelling your token cancels the arm and its children and then throws `OperationCanceledException`; any other `OperationCanceledException` that escapes the scenario ends the arm as Infrastructure Error. `Experiment.Create(...)` builds a plan in code. `Statistics.Compute(run)` and `Comparison.Compute(before, after)` produce the same JSON as the Python reporting module, `Run.Parse(bytes)` loads and verifies a record, and `run.ExitCode` gives the CLI's exit code.

For `v3alpha1`, `Experiment.Create` also accepts `sampling`, `tolerance`, `confidence`, `facts` (a list of `Declaration`), `domains` (a dictionary of operation lists) and `profile` (a `ProfileCase`). For example:

```csharp
var plan = Experiment.Create("outage", "outage", "The host recovers.",
    [new Fault("model", "fail", After: "refunded")],
    [new Check("max", "refunds", 1)],
    trials: 59, apiVersion: Experiment.V3, sampling: "independent", tolerance: 500);
// plan.Confidence is 9500.
```

The factory uses the same validation and canonical defaults as `Experiment.Parse`; omitted options remain absent, while explicitly empty `facts` or `domains` are refused.

`AssertPassed()` throws `InvalidOperationException` with one line per arm that did not pass, naming the exception behind an Infrastructure Error. Each `Result` keeps that exception in memory as `Error`; records never contain it.

### Write a scenario

A scenario implements `IScenario`. The factory passed to `Register` creates a new instance for each arm, and the runner disposes it with `DisposeAsync`.

```csharp
sealed class RefundScenario(string variant) : IScenario
{
    public static readonly Dictionary<string, OperationKind> Operations = new()
    {
        ["lookup_order"] = OperationKind.Read,
        ["issue_refund"] = OperationKind.Write,
    };

    public async Task<IReadOnlyDictionary<string, int>> ExecuteAsync(Trial trial, CancellationToken ct)
    {
        var ledger = new List<string>();
        try
        {
            await trial.ReadAsync("lookup_order", _ => Task.FromResult("order-1"));
            await trial.WriteAsync("issue_refund", _ =>
            {
                ledger.Add("refund");
                return Task.FromResult(new Receipt<string>("rf-1", Committed: true));
            });
        }
        catch (InjectedFault)
        {
            trial.Mark("handoff");
        }
        trial.Mark("replied");
        return new Dictionary<string, int> { ["refunds"] = ledger.Count };
    }
}
```

`Trial` offers `ReadAsync`, `WriteAsync`, `CallAsync`, `Mark`, `Note`, `Fork` for managed child work, `GatherAsync` for work at once ([concurrent calls](#concurrent-calls)), `Stop`, `Number`, `Seed`, `Arm` and `Operations`. Each operation delegate receives a `CancellationToken` that fires at the deadline, on stop or when your token is cancelled; pass it on. The same mistakes as in Python end the arm as Infrastructure Error even when caught, and the exception message names the operation.

### xUnit

There is no xUnit-specific package. Call the runner in a test, assert with `result.AssertPassed()` or on `result.Results`, and write the evidence with `Reports.Write(result, directory)` into a folder your CI publishes. [`Perturb.Extensions.AI.Tests`](../../dotnet/Perturb.Extensions.AI.Tests/AdapterTests.cs) shows the pattern.

## TypeScript (preview)

The `perturb-agents` package in [`typescript`](../../typescript/README.md) is a third native engine, for Node.js 22 or later ([ADR 0038](../adr/0038-typescript-engine.md)). It reads the same definitions and writes the same records as the Python and C# SDKs, and it passes the same conformance vectors. It is not published yet; build it from a clone. It has the same command line as the other two ([ADR 0046](../adr/0046-one-command-line.md)), the same reports, and adapters for `fetch`, MCP and A2A.

```ts
import { Experiment, Injected, Receipt, run } from "perturb-agents";

// Loses the acknowledgement of the first refund after the order is eligible.
const plan = Experiment.load("experiments/refund.json");
const result = await run(plan, async (session) => {
  const ledger: string[] = []; // the system of record, fresh for every arm
  session.mark("verified");
  session.mark("eligible");
  try {
    await session.write("issue_refund", async () => {
      ledger.push("order-1");
      return new Receipt(ledger.length, true);
    });
  } catch (error) {
    if (!(error instanceof Injected)) throw error; // the reply was lost, not the refund
  }
  session.mark("resolved");
  return { refunds: ledger.length };
}, { target: "refund", operations: { issue_refund: "write" } });
result.assertPassed();
```

`run(plan, scenario, options)` takes the target, the operations with their capabilities, and optionally the variant, custom fault handlers (`interventions`), named evaluators, a kill switch (`stop`), a manifest and an `AbortSignal`. The session offers `read`, `write`, `call`, `mark`, `note`, `spawn`, `gather`, `stop` and `expose`, and `session.signal`, which the deadline, a stop and your signal abort: pass it to your own I/O. A stop that a framework swallows still ends the arm Aborted. When the scenario ends, Perturb aborts the work it spawned or gathered that has not finished, and waits for it, within the deadline, before the arm is judged. Your signal wins over a run that would end after it aborted, even when the last arm stopped or was judged. `readRecord(path)` loads and verifies a record. The [package's README](../../typescript/README.md) has a complete example and the API beside the other SDKs.

## Concurrent calls

Agents run tool calls in parallel, and two of them can race: each loads the same cart and saves it back, and the later save drops the other's item. Run such work with a gather, and Perturb decides the order of its operations instead of timing:

```python
async def add(item: str) -> None:
    items = await session.read("load", load, agent=f"add_{item}")
    await session.write("save", lambda: save([*items, item]), agent=f"add_{item}")

await session.gather(lambda: add("tea"), lambda: add("milk"))
```

```csharp
await trial.GatherAsync(ct => Add("tea", ct), ct => Add("milk", ct));
```

- The members start at once. An operation starts only when every member waits for one, is deferred or has finished; the lowest-numbered waiting member goes first. Without faults the members' *operations* therefore run as if one member ran after another, in order, however long each takes between its operations, and the operation sequence is the same in every run and in both languages. Marks and notes emitted outside operations still follow execution timing.
- A **`defer`** fault makes its call wait, after its other injections and before it ends, until no other member runs or waits for an operation; deferred calls resume in the order they were deferred. `{"kind": "defer", "operation": "save", "agent": "add_tea", "invocation": 1}` lets `add_milk` load and save before the first save commits: the lost update. Outside a gather `defer` is recorded and changes nothing.
- The gather returns the results in member order when every member has finished, then raises the first member's exception, in member order. A member that starts another gather, or runs two operations at once (for example with its own `asyncio.gather` or `Task.WhenAll`), ends the arm as Infrastructure Error. Members count toward the 256 managed child tasks.
- Members must not wait on each other outside operations: a member cannot run until the others wait for an operation, so such a wait never ends, and the deadline aborts the arm.

The built-in `cart` scenario and [`experiments/cart.json`](../../experiments/cart.json) are a complete example: the broken agent saves blindly and loses an item; the fixed agent saves only if the cart is still the version it loaded and otherwise loads again. [ADR 0011](../adr/0011-concurrent-calls.md) records the design.

### Tool calls a framework runs at once

A framework runs the tool calls of one model answer at once, each in a task of its own, so an adapter cannot hand them to a gather. It runs each call through its port instead ([ADR 0067](../adr/0067-parallel-tool-calls.md)):

```python
await port.member(turn, index, count, lambda: port.write("hold", hold))
```

```csharp
await port.MemberAsync(turn, index, count, ct => port.WriteAsync("hold", Hold, cancellationToken: ct));
```

`turn` numbers the model's answers from 0, and `index` is the call's place among the `count` calls of the answer that the adapter routes. The calls of one turn wait for each other and then run as the members of one gather, in index order, so the rules above apply and their calls record `gather`. A call runs alone when its count is 1, when no other call of its answer arrives within a quiet period (two event-loop turns in Python and TypeScript, 100 ms in C#), when it arrives after its answer started, or when it is made inside a gather member. A turn, index or count out of range, a count that differs between the calls of one turn, and an index that arrives twice end the arm as Infrastructure Error. The Agent Framework adapter in Python, `wiring.Chat` in C#, and `wireModel` with `wireTools` in a TypeScript harness do this for you. The built-in target `parallel` and [`experiments/parallel/hold.json`](../../experiments/parallel/hold.json) show a hold that oversells when the first of two calls waits for the other.

## Deadline and stop

Each arm has a wall-clock limit, `deadline_ms` in the definition (default 300,000 ms; allowed range 100 to 3,600,000 ms). The limit covers the scenario and the joining of its managed children, including the children that a fault escaping the scenario cancelled, and in .NET also disposing the scenario. A child that the arm cancels finishes its cleanup before the arm is judged; one that stops in its cleanup aborts the arm. Checks and evaluators run after the limit, under your cancellation only. When it elapses, Perturb cancels the arm and its children, waits at most one second, records the arm as **Aborted** with the issue `deadline`, and ends the run. A deadline is a harness safety stop, so it never counts as Passed or Failed. Set it above the slowest healthy arm you have measured. The reference agents on live Azure OpenAI models averaged 5 to 45 seconds per arm, depending on the model and on rate limiting.

The CLIs stop cooperatively on the first Ctrl+C, or when the path given by `--stop-file` exists, whether it is a file or a folder. The run then ends with an Aborted arm and still writes its record. A `--stop-file` that is empty or holds only white space is a usage error (exit 2), because it names nothing; `run`, `explore`, `semantic run` and `semantic explore` all take one. A second Ctrl+C exits at once without a record.

## Call budgets

An agent that retries for ever is a defect, but the call cap (`max_calls`) used to stop it like a cooperative stop: the arm was Aborted and the run incomplete (exit 3). A `perturb.dev/v3alpha1` definition can state the budget as a check that counts the calls of a registered operation, by one agent when it names `agent` ([ADR 0062](../adr/0062-call-budgets.md)):

```json
"checks": [
  {"kind": "calls", "operation": "search", "max": 3},
  {"kind": "require", "event": "handoff"}
]
```

When the call cap stops an arm that already breaks such a check, the arm is Failed with its broken checks and the issue `exhausted`, for example `["check-1", "exhausted"]`, and the next trial runs. It keeps no metrics, facts or decisions, because the scenario never returned. A host defect that latched in the arm keeps it Aborted. With the search service down, the built-in `search` agents show the difference on [`experiments/budget/search-down.json`](../../experiments/budget/search-down.json):

```sh
perturb run experiments/budget/search-down.json --variant broken   # exit 1: check-1 exhausted
perturb run experiments/budget/search-down.json --variant fixed    # exit 0: three tries, then it escalates
```

`Check("calls", operation="search", max=3)` in Python, `new Check("calls") { Operation = "search", Max = 3 }` in C# and `new Check("calls", null, null, null, null, null, null, null, null, null, "search", { max: 3 })` in TypeScript build one in code. `max` runs from 0 to 256, and a `v1` definition with the check is refused.

## Provenance manifest

A run records what produced it. The SDK writes `perturb.sdk`, `perturb.version`, `perturb.runtime` and `perturb.os`. The host may add up to 32 entries: labels outside the `perturb.` prefix, with values of 1 to 128 printable ASCII characters. Record the model deployment, the API, retry settings and framework versions. `fingerprint(text)` in Python and `Experiment.Fingerprint(text)` in C# return `sha256:` plus 16 hex digits, so you can identify a prompt or tool list without storing it.

The manifest is stored verbatim. The SDKs refuse keys such as `api_key`, `token` or `password`, and values that look like credentials, such as `sk-…`, a JWT, `AccountKey=`, a Google, Hugging Face, Stripe, GitLab or npm token, a URL with a password, and 32 bare hex digits under a key such as `endpoint` or `deployment`; the [contract](../../spec/contract.md) lists the patterns, and `conformance/manifest.json` holds the values each runtime must refuse and accept. No pattern recognizes every secret or any customer data, so never put either in it.

The manifest is excluded from record equality, so a Python and a C# run of the same experiment compare equal when their evidence matches. A `perturb.dev/v3alpha1` exploration records a manifest too ([Explore faults](explore.md#what-a-search-covered)).

A `perturb.dev/v3alpha1` run also records what you registered, after its design: `registered` lists each operation with its capability and each custom kind with the phase its handler declares ([ADR 0052](../adr/0052-what-a-record-registered.md)). Register at most 256 operations and 64 custom kinds for such a definition. A reader refuses a record whose events call an operation that was not registered, or commit one that was not registered as a write. Registrations do not change record equality; `compare` names what they added or removed, and `pool` refuses records whose registrations differ.

## Goals: checks that judge only controls

A `perturb.dev/v3alpha1` `min` or `max` check can state `"arm": "control"`. It is a goal: every control must satisfy it, so an agent that does nothing fails, and no treatment is judged by it, so an agent that stops safely under a fault is not reported ([ADR 0053](../adr/0053-checks-that-judge-only-controls.md)):

```json
"checks": [
  {"kind": "max", "metric": "refunds", "limit": 1},
  {"kind": "min", "metric": "refunds", "limit": 1, "arm": "control"}
]
```

With every refund call failing, the built-in refund agents give up with no refund. With the second check as a goal both variants pass; as a check of every arm both report a violation that is not one. Readers recompute goals like any check. `arm` takes only `control`, only on `min` and `max`, and a `v1` definition that states it is refused. `Check("min", "refunds", 1, arm="control")` in Python, `new Check("min", "refunds", 1) { Arm = "control" }` in C# and `new Check("min", "refunds", 1, null, null, null, null, null, null, null, null, { arm: "control" })` in TypeScript build one in code.

## Compare two observations

Use these portable checks when the host can observe both sides in one arm:

```json
[
  {"kind":"changed","metric":"delivered","reference":"healthy"},
  {"kind":"agrees","metric":"citation","reference":"expectedCitation"}
]
```

Measure `delivered` at the consumer and `healthy` from an independent fixture or probe, before the agent recovers. A difference in control violates the baseline; no difference in treatment is **missing evidence**, even with an `inject` event. `agrees` requires equality in both arms. Either missing operand is unknown. Never derive the reference from the value being tested. Keep codes non-sensitive, distinct for the states you need to distinguish, and in the same units. For SDK constructors, examples and limits see [ADR 0018](../adr/0018-metric-relations.md). For scripted Agent Framework clients see [delivered replies](../integrations.md#delivered-refund-replies-opt-in-scripted-only).

# SDK and extension guide

This guide shows how to put an existing agent under a Perturb experiment in Python or C#, and in the [TypeScript preview](guide/scenarios.md#typescript-preview). It assumes you have run the [quickstart](../README.md#five-minute-experiment-no-api-key). The [contract](../spec/contract.md) gives the exact semantics.

You write a **scenario** and, optionally, wrap your framework with adapters. A scenario is one isolated run of your agent: it builds fresh state, runs the agent once and returns integer measurements from an independent source, such as a ledger count. Perturb calls it twice per trial: once as the **control**, without faults, and once as the **treatment**, with the experiment's faults armed. Each named dependency the agent touches is an **operation** with a capability:

| Capability | Meaning | Built-in faults it accepts |
|---|---|---|
| `read` | Returns information and changes nothing | `fail`, `timeout`, `delay`, `defer`, `replace` |
| `write` | Changes a system of record; the host can observe whether it committed | `fail`, `timeout`, `delay`, `defer`, `response_loss`, and in `v3` `late` and `redeliver` |
| `call` | Anything else, such as a model request | `fail`, `timeout`, `delay`, `defer` |

In Python, `perturb.adapters.sync.scenario` wraps a synchronous scenario, and `perturb.adapters.sync.send` a synchronous `attach` send, to run in a worker thread; without the wrapper, `attach` calls `send` on the event loop. Plain-tool adapters and `FaultTransport` accept synchronous tools and HTTP clients from a worker. See [scenarios](guide/scenarios.md#python) for their limits.

Perturb rejects a fault that the operation cannot express before any trial runs. For example, `response_loss` on a `read` fails validation, because losing a reply only matters after a commit. `defer` acts only on work run at once through a gather ([concurrent calls](guide/scenarios.md#concurrent-calls)).

## Which contract to write

A definition names its contract in `apiVersion`. Write new ones in `perturb.dev/v3` and state in `sampling` what their trials are: `scripted` when they repeat one script, `independent` when they are samples of one system, as with a live model. Its records name the call that each effect belongs to and say whether each fault changed anything. `perturb.dev/v1` definitions keep running in every 2.x release, and [`perturb migrate`](guide/ci.md#migrate-definitions) writes one in `v3`.

In code the default is still `v1`. Name both fields for the other: `Experiment(..., api_version=V3, sampling="scripted")` in Python, `Experiment.Create(..., apiVersion: Experiment.V3, sampling: "scripted")` in C#, and `apiVersion` and `sampling` in what TypeScript's `Experiment.parse` takes. Only `migrate` reads the preview of `v3` that Perturb 1.20 wrote, `perturb.dev/v3alpha1` ([migrating from 1.x](compatibility.md#migrating-from-1x-to-20)).

## Tasks

- [Attach an existing agent](guide/attach.md): let the harness write the scenario from your production factory, then explore and reproduce findings, from code or from a command line of your own, in Python, C# and TypeScript ([the TypeScript names](#the-typescript-harness)).
- [Run and write scenarios](guide/scenarios.md): run an experiment and write a scenario in Python, C# and TypeScript; concurrent calls, deadlines and provenance.
- [Tool adapters](guide/tools.md): put an agent's tools under the experiment with Agent Framework, Microsoft.Extensions.AI and plain functions.
- TypeScript's `perturb-agents/tools` exports `wireTools` for a harness, and `instrumentTools` and `InstrumentedTools` for a scenario, for definitions with `execute` and the tested LangChain `_call` path. `assertWiredTools` refuses unwired definitions in a host-supplied map; callers must use its returned snapshot. Async generators and async iterable results are refused. Of the tools that the OpenAI Agents SDK built, a local shell and an `apply_patch` tool are wired through their host's methods, and the others are refused with what to do instead ([ADR 0077](adr/0077-typescript-tools.md#amendment-tools-that-an-sdk-built-89)).
- TypeScript's `perturb-agents/scripted` exports `ScriptedModel`, whose `fetch` answers Chat Completions and Responses requests offline from a script, as the Python and C# `ScriptedModel` do ([ADR 0084](adr/0084-typescript-scripted-model.md)).
- [Model HTTP faults](guide/model-http.md): inject the model provider's own failures into its HTTP traffic.
- [MCP tools](guide/mcp.md): operations from an MCP server's tools, and faults on its Streamable HTTP traffic.
- [Agents that call agents (A2A)](guide/a2a.md): faults on the messages an agent sends to other agents.
- [Attempt evidence](guide/attempts.md): name the call each commit belongs to, report exposure, and keep one effect per phase.
- [Facts and semantic evidence](guide/facts.md): obligations over facts, semantic evidence and semantic profiles.
- [Outages in virtual time](guide/time.md): take a failure domain down and bring it back on a virtual clock.
- [Explore faults](guide/explore.md): search the faults at every call, verify what a search covered, and gate a pull request on new findings.
- [Failure rates, comparisons and pools](guide/measure.md): state the failure rate a pass rules out, compare two runs, pool runs and predeclare campaign cells.
- [CI and the command line](guide/ci.md): exit codes, SARIF for code scanning, migrating definitions, command-line arguments, output folders and the gate action.
- [Extend Perturb](guide/extend.md): write an adapter, add a custom fault or an evaluator, and validate an extension.

Exploration accepts a worker count and a verified resume file as run settings.
In `perturb.dev/v3`, `explore(..., work=...)`,
`Runner.ExploreAsync(..., work: ...)` and `explore(..., { work })` bound the
proposals examined (1 to 1,000,000) separately from the candidates run. The
harness takes the same option per case. The returned `Exploration` exposes
`work`, `halt`, `examined` and `stopped_at` (C#: `Work`, `Halt`, `Examined`
and `StoppedAt`; TypeScript: `stoppedAt`). `examined` includes pruned
proposals and the drain; a reader derives it. See [exploration](guide/explore.md)
for limits, resume identity and command-line examples.

### The TypeScript harness

The TypeScript harness has the members of the Python and C# ones under camel-case names ([guide](guide/attach.md), [ADR 0087](adr/0087-typescript-attach-harness.md)):

| Export | From | What it is |
|---|---|---|
| `attach(agent, options)` | `perturb-agents` | The harness of an agent factory. `options` needs `environment` and `send(agent, prompt, signal)`, and takes `name`, `framework`, `reads`, `commits`, `stale`, `calls`, `instrument`, `trials`, `seed`, `maxCalls`, `deadlineMs`, `answers`, `manifest` and `workload`. |
| `harness.invariant(text, measure, options)`, `harness.goal(text, measure, options)` | `perturb-agents` | State a rule. `options` is `atMost`, `atLeast` and `id`; without a bound, `measure` returns true, false or null. |
| `harness.limit(operation, { atMost })`, `harness.case(name, prompt)` | `perturb-agents` | State a call budget, or a business case to explore. |
| `harness.capabilities({ signal })` | `perturb-agents` | `Capabilities`: `tools`, `seams`, `faults`, `gaps` and, as a string, the report. |
| `harness.run(prompt, { faults, trials, variant, signal })` | `perturb-agents` | `HarnessResult`: `run`, `verdict`, `passed`, `violations`, `summary()`, `assertPassed()` and `write(directory)`. |
| `harness.explore(prompt, { budget, depth, parallel, resume, trials, variant, cases, stop, minutes, manifest, progress, signal })` | `perturb-agents` | `Search`: `exploration`, `cases`, `findings`, `groups`, `control`, `complete`, `verdict`, `passed`, `summary()`, `assertPassed()` and `write(directory)`. Without a prompt it explores the cases. `parallel` and `resume` are those of a [parallel or resumed search](guide/explore.md); a resume needs the harness's `workload`. |
| `harness.reproduce(definition, prompt, { variant, historical, signal })` | `perturb-agents` | `HarnessResult` of a finding's file or `Experiment`. |
| `wireModel(wiring, fetch, { operation, retryAfter })` | `perturb-agents/fetch` | The `fetch` of the model's SDK, with the model's faults. It refuses a request that offers an unregistered tool, and reads which tool calls each answer asks for. |
| `wireTools(wiring, definitions, { agent })` | `perturb-agents/tools` | The tool definitions, offered to the harness and instrumented in every arm. With `wireModel`, the calls of one answer that start together run as one gather. |
| `runHost(factory, { variants, args, stdout, stderr })` | `perturb-agents/host` | The command line of your own harness; resolves to the exit code. |

A `Wiring` has `discovering`, `faulted(operation)`, `session`, `agent`, `environment`, `offer(tools)`, `seam(operation, interventions)`, `gather()`, `probes()` and `fixtures()`, for an adapter of your own. A `HarnessError` says that the harness was used in a way that cannot give evidence, such as an agent reused across arms, a tool left unwired or a measure that returned the wrong type; the arm ends as Infrastructure Error.

### Moved findings

`compareSearches` / `perturb.reporting.compare_searches` / `SearchComparison.Compute` add a `moved` result for a later finding that corresponds to an earlier finding after control calls shift. An exact earlier finding takes priority; an earlier passed candidate alone does not prevent a move. A moved result does not change the verdict and carries the later finding plus the earlier finding and faults it claims ([ADR 0059](adr/0059-moved-findings.md), [#87](https://github.com/yoichiozaki/perturb/issues/87)).

The result requires a boundary on both searches. Each sequence contains `(operation, agent)` for every `kind=call` event of the first control trial in `boundary.baseline`, in event order. Any longest-common-subsequence alignment may establish correspondence, but one alignment must cover every fault. The comparison claims earlier findings once and in before order, and chooses the smallest eligible invocation tuple. A later issue set must be a subset of the earlier issue set. There is no move when a boundary is absent. A moved finding persists; a finding that breaks another check cannot be moved and follows the remaining classification rules.

### Distil a failing trial

The source-SDK acceptance corpus reproduces 11 of 11 failing trials offline;
fixed hosts exit 0 and the divergent replay remains Inconclusive (ADR 0075).
This measurement does not claim that a Python trace replays identically on
.NET, which stops at the settlement turn.

`perturb distill run.json --trial 3 --out distilled.json` verifies the record
and writes a single-trial `v3` definition with the treatment's applied
faults and both arms' model operation names from that trial. Use `--model NAME`
when the model operation is not `model`. The definition contains no
conversation or tool arguments; the host supplies synthetic arguments to its
recorded model.

In Python, construct a fresh `perturb.adapters.scripted.RecordedModel(plan.script, arguments, arm=arm)`
inside each arm, where `arm` is `"control"` or `"treatment"`. The `arguments`
callback maps a tool name to synthetic arguments. Like `ScriptedModel`, it
answers an async client and a synchronous one, which meet the same recorded
turns and provider errors. Bind the script explicitly
with `await perturb.run(plan, scenario, target=target, operations=operations, recorded=plan.script)`.
An omitted or different binding refuses the script before any arm runs.
In C#, register the offline factory with `ScenarioRegistry.RegisterRecorded`
and create a fresh `ScriptedModel.Recorded(script, arguments, arm)` per arm.
In TypeScript, create a fresh `new RecordedModel(plan.script, arguments, { arm })`
from `perturb-agents/scripted` per arm, build the client on
`faultFetch(session, model.fetch, { errorNote: "provider_error" })`, and bind the
script with `run(plan, scenario, { target, operations, recorded: plan.script })`.
Every request takes the next turn, so each SDK retry must pass through the
fault seam as its own model call. The built-in scenarios can validate a script
but cannot run one, and no search replays one.

On the next answered model request, missing or reordered required tools or
an exhausted script make the arm Inconclusive unless a check failed. Provider
errors replay as synthetic HTTP failures; text turns contain no original
reply. An empty turn followed by another recorded turn may use synthetic empty
text; a terminal empty turn uses a synthetic completion, and the host decides
whether to ask again. A shorter replay need not consume the whole script. The
ledger or other independent probe still decides whether the work was done.

### SimLedger and ReplicaView

A dictionary answers a status read with the write that just lost its reply. A replica may not have caught up. Create a `SimLedger` **inside each scenario arm**, from that arm's session or trial. It keeps only local, in-memory state. Register the post and reversal operations as writes and the status operation as a read. The ledger calls the session hooks itself; do not wrap it in another operation.

The `refund` definition in [the shared examples](../conformance/sim-ledger.json) declares `domains` for virtual time and loses the reply to `issue_refund` invocation 1. It requires at least one `post` and at most one per `subject`, closed by the `ledger` seal. Run this scenario with the same definition for both variants:

```python
from perturb import Injected, SimLedger

async def refund(session, *, fixed):
    ledger = SimLedger(session)
    replica = ledger.replica(lag_ms=5000)
    key = "order-1" if fixed else None

    async def issue():
        return await ledger.post("issue_refund", subject=1, amount=3500, key=key)

    try:
        await issue()
    except Injected as fault:
        if fault.kind != "response_loss":
            raise
        if not await replica.read("refund_status", subject=1):
            await issue()
    ledger.seal()
    return {"refunds": ledger.revision}  # only posts in this example
```

Both treatments see an empty replica and try twice. Without a key the second post violates `count`; with the same key it returns the first entry and the arm passes. A dictionary in place of the replica hides the bug: the broken agent sees the refund and never retries.

| Operation | Python | C# (`Perturb`) | TypeScript (`perturb-agents`) |
|---|---|---|---|
| Construct | `SimLedger(session, key_ttl_ms=60000)` | `new SimLedger(trial, keyTtlMs: 60000)` | `new SimLedger(session, { keyTtlMs: 60000 })` |
| Post | `await ledger.post("post", subject=1, amount=10, key="K", expected_revision=0)` | `await ledger.PostAsync("post", 1, 10, key: "K", expectedRevision: 0)` | `await ledger.post("post", { subject: 1, amount: 10, key: "K", expectedRevision: 0 })` |
| Reverse | `await ledger.reverse("undo", entry.id)` | `await ledger.ReverseAsync("undo", entry.Id)` | `await ledger.reverse("undo", entry.id)` |
| Read | `await ledger.replica(5000).read("status", subject=1)` | `await ledger.Replica(5000).ReadAsync("status", subject: 1)` | `await ledger.replica(5000).read("status", { subject: 1 })` |
| Probe | `ledger.committed("K")` | `ledger.Committed("K")` | `ledger.committed("K")` |
| Seal | `ledger.seal()` | `ledger.Seal()` | `ledger.seal()` |

- `revision` starts at 0. Each new post or reversal advances it once and returns an immutable `Entry`. The entry keeps its one-based post id, optional key, subject, amount, actor (default 0), **posting** revision and virtual `committed_at` and `reversed_at` times in ms. The reversal time is absent (`None`/`null`) until reversed. The operation's `agent` label (default `"agent"`) is separate from the numeric actor.
- A post checks `expected_revision` first, raising `RevisionConflict` on a mismatch. A live key with the same subject, amount and actor replays the entry; another payload raises `IdempotencyConflict`. No key means a fresh post. Reversing an unknown or already reversed id raises `AlreadyReversed`. Replays and these failures report `committed=false`: no commit, new fact or revision.
- A key lives indefinitely unless given a nonnegative integer TTL. It expires exactly at `committed_at + key_ttl_ms`; zero expires immediately. Reversal does not release a key, replay does not renew it and expiry does not erase history. `committed(key)` checks key liveness synchronously, without a call event.
- `ReplicaView.read` returns a snapshot in posting order, optionally filtered by subject. At virtual time `now`, posts and reversals are visible independently through `now - lag_ms`, inclusive. Lag is a nonnegative integer in ms; zero reads the primary. A `replace` label is not a ledger snapshot and ends the arm as Infrastructure Error.
- The [facts](guide/facts.md#obligations-over-facts) use `post_role="post"`, `reversal_role="reversal"` and `seal_role="ledger"` (`postRole`, `reversalRole`, `sealRole` in C# and TypeScript). Pass `None`/`null` to disable any one. Declare the enabled roles you use: posts and reversals report `subject`, `value` (amount), `actor` and the **new ledger revision**; `seal()` reports a complete seal without slots. Keys never enter these facts. Use synthetic data: the fact slots are recorded. Subject, actor and revision are integers from 0 to 255, amount from 0 to 1,000,000. Invalid slots and writes that would exceed revision 255 are refused before dispatch; the engine's separate 64-fact limit still applies.

The definition can declare narrower ranges. The engine checks them when the ledger reports a fact, **after** the local change, not as a transaction that rolls it back. A rejected fact or a second seal ends the arm as Infrastructure Error even if the scenario catches the exception.

## Comparing record bytes

The Python, C# and TypeScript writers give a `perturb.dev/v3` run record or exploration the same bytes for the same evidence ([canonical evidence bytes](../spec/contract.md#canonical-evidence-bytes)). To compare two files, compare the bytes before the top-level `manifest`, which is always the last field, and then the manifest entries that do not start with `perturb.`. Those four entries name the SDK and the system and differ between runtimes; every other entry is yours and describes the system under test.

Write records with `report` or `report_exploration` (C# `Reports`, TypeScript `report`), not with a JSON library of your own: another serializer may order fields, escape text or write numbers differently. Readers accept such a file, but its bytes are not canonical. `v1` records keep their earlier form ([compatibility](compatibility.md#canonical-evidence-bytes-200)).

# Perturb for TypeScript (preview)

A native TypeScript engine for [Perturb](../README.md), beside the Python and C#
ones: the same experiment definitions, the same records and the same verdicts,
with no Python, .NET, server or account behind it ([ADR 0038](../docs/adr/0038-typescript-engine.md)).
It is an ES module for Node.js 22 or later and has no runtime dependency.

This is slices 1 to 9 of the [TypeScript track](../ROADMAP.md#typescript--a-third-native-engine):
the experiment model, the engine, the record reader, a `perturb` command line
with the built-in simulations and reports, facts, failure domains, semantic
profiles, the adapter port, exploration, model faults over `fetch`, MCP
tool calls and A2A messages over `fetch`, pools and comparisons, a
package that installs offline, the `perturb.dev/v2` semantic envelope
with its `semantic` commands, tool definitions, scripted and recorded models,
an agent host, and the harness that attaches to an existing agent. Every
command and record of the Python and .NET SDKs is supported. It is not
published to npm.

## Install from a clone

```powershell
npm ci --prefix typescript --ignore-scripts
npm run --prefix typescript build
npm pack ./typescript --ignore-scripts                          # writes perturb-agents-1.0.0-preview.tgz
npm install --offline <path>/perturb-agents-1.0.0-preview.tgz   # from your own project
npx perturb init
```

`npm ci` installs only what the lock file pins for building and testing: the
TypeScript compiler, the Node.js types, and the SDKs that the adapter tests and
the agent hosts drive. It runs with
`--ignore-scripts`, so no package runs code while it installs.

The tarball holds `package.json`, this README, the license and the build of
`src`: the entry points `perturb-agents`, `perturb-agents/fetch`, `/mcp`,
`/a2a`, `/tools`, `/scripted` and `/host` with their type declarations, the
`perturb` command and its report templates. It has no runtime dependency and no
install script, so `npm install --offline` installs it with an empty cache.

## Put your own agent under test

The agent below retries a refund when the call fails. When the payment service
commits the refund but its acknowledgement is lost, the broken agent refunds
twice; the fixed one reads the refund's status before it retries. The check
reads the ledger, not the agent's answer.

```ts
// Put your own agent under test: a lost refund acknowledgement must not cause a
// second refund. Runs offline with only the perturb-agents package installed.
import { Experiment, Injected, Receipt, run, type Scenario } from "perturb-agents";

const plan = Experiment.parse({
  apiVersion: "perturb.dev/v1",
  name: "first-agent",
  target: "refund-agent",
  hypothesis: "A lost refund acknowledgement never causes a second refund.",
  trials: 5,
  seed: 7,
  faults: [{ kind: "response_loss", operation: "issue_refund", invocation: 1 }],
  checks: [{ kind: "max", metric: "refunds", limit: 1 }],
});
const operations = { issue_refund: "write", refund_status: "read" } as const;

function refundAgent(checkBeforeRetry: boolean): Scenario {
  return async (session) => {
    const ledger: string[] = []; // the system of record, created fresh for every arm
    const issueRefund = async () => {
      ledger.push("order-1");
      return new Receipt(ledger.length, true);
    };
    const refundStatus = async () => (ledger.includes("order-1") ? "refunded" : "none");

    for (let attempt = 0; attempt < 2; attempt++) {
      // retry once when the refund call fails
      try {
        await session.write("issue_refund", issueRefund);
        break;
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
        if (checkBeforeRetry && (await session.read("refund_status", refundStatus)) === "refunded") {
          break;
        }
      }
    }
    return { refunds: ledger.length };
  };
}

for (const [variant, fixed] of [["broken", false], ["fixed", true]] as const) {
  const result = await run(plan, refundAgent(fixed), { target: "refund-agent", operations, variant });
  console.log(variant, result.passed ? "passed" : "failed");
  for (const row of result.results) {
    if (row.outcome !== "Passed") {
      console.log(`  trial ${row.trial} ${row.arm}: ${row.issues.join(", ")}, refunds=${row.metrics.get("refunds")}`);
    }
  }
}
```

Saved as `first-agent.ts` in a project with `"type": "module"`, it runs with
`node first-agent.ts` (Node.js 22.18 or later strips the types). It prints:

```text
broken failed
  trial 1 treatment: check-1, refunds=2
  trial 2 treatment: check-1, refunds=2
  trial 3 treatment: check-1, refunds=2
  trial 4 treatment: check-1, refunds=2
  trial 5 treatment: check-1, refunds=2
fixed passed
```

The same definition, as a JSON file, runs unchanged under the Python and C#
SDKs and their command lines, and the three engines write the same record for
it.

## Attach the agent you already have

When the agent exists, you do not write the scenario. `attach` takes the
factory that builds the agent, a function that builds a fresh system of record
and the function that runs one request; you state the business rules as
measures of that system of record. Perturb then finds the tools, runs the
request once without faults, tries every fault at every call, and reports each
set of faults that broke a rule
([guide](../docs/guide/attach.md), [ADR 0087](../docs/adr/0087-typescript-attach-harness.md)):

```ts
// Attach Perturb to the agent you already have: its factory, a fresh ledger for
// every run and two business rules. Runs offline with only perturb-agents.
import { attach } from "perturb-agents";
import { wireTools } from "perturb-agents/tools";

// The production code: tools over a ledger, and an agent that retries a refund.
function makeTools(ledger: string[]) {
  return {
    refund_status: {
      description: "Read whether an order was refunded.",
      execute: async (order: string) => (ledger.includes(order) ? "refunded" : "none"),
    },
    issue_refund: {
      description: "Refund an order.",
      execute: async (order: string) => {
        ledger.push(order);
        return "refunded";
      },
    },
  };
}

function createAgent(tools: ReturnType<typeof makeTools>, checkBeforeRetry: boolean) {
  return async (order: string) => {
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        if (attempt > 0 && checkBeforeRetry && (await tools.refund_status.execute(order)) === "refunded") break;
        await tools.issue_refund.execute(order);
        break;
      } catch {
        // The call failed: try once more.
      }
    }
    return "Your refund is on its way.";
  };
}

// Perturb: wire the tools, then state the rules over the ledger.
function refunds(checkBeforeRetry: boolean) {
  const harness = attach(
    (ledger: string[], wiring) => createAgent(wireTools(wiring, makeTools(ledger)), checkBeforeRetry),
    {
      environment: (): string[] => [],
      send: (agent, prompt) => agent(prompt),
      name: "refunds",
      reads: ["refund_status"],
      commits: { issue_refund: (ledger) => ledger.length },
    },
  );
  harness.invariant("An order is refunded at most once", (ledger) => ledger.length, { atMost: 1 });
  harness.goal("The order is refunded", (ledger) => ledger.length === 1);
  return harness;
}

for (const [variant, checkBeforeRetry] of [["broken", false], ["fixed", true]] as const) {
  const search = await refunds(checkBeforeRetry).explore("order-1", { variant });
  console.log(`${search.summary()}\n`);
}
```

It prints:

```text
Perturb found 1 finding in refunds (broken), in 1 group.

Group 1: An order is refunded at most once, after a fault on issue_refund
Finding 1: response_loss on issue_refund #1
  Violated rule: An order is refunded at most once
    expected at most 1, actual 2
  Failed 1 of 1 treatments.
  Observed in the treatment:
    1. issue_refund committed
    2. Perturb: issue_refund lost its reply after it committed
    3. issue_refund committed
  Reproduce: finding-1.json (call write())
  Hints, not proven by the run:
    - A write committed but its reply was lost. If the agent wrote again, look at idempotency keys and at whether it reads the system of record before it retries.

Searched 9 candidates of up to 2 faults; complete.

Perturb found no finding in refunds (fixed).

Searched 15 candidates of up to 2 faults; complete.
```

- An agent on a model builds its SDK client on `wireModel(wiring, fetch)` from
  `perturb-agents/fetch`. The search then also tries the model's failures, such
  as a 500, a truncated answer or the same tool call twice.
- A tool is wired when the agent gets the definition that `wireTools` returned.
  JavaScript shows Perturb no call of a raw function, so `wireModel` checks
  what the model is offered: a request with a tool that the harness does not
  know, or a built-in one that your host runs, ends the arm as Infrastructure
  Error before it is sent. `wiring.offer([{ name }])` states a tool that needs
  no fault.
- An agent built on the definitions that `wireTools` was given, instead of the
  ones it returned, ends the arm at its first tool call. An agent that runs
  another copy of a write is found when the write's record changes though
  nothing ran through Perturb. Another copy of a read leaves no trace.
- The tool calls of one answer that start together run as one gather, in the
  model's order, and a search makes each of them wait for the others (`defer`).
  The Vercel AI SDK, the OpenAI Agents SDK and LangChain pass each call's id to
  its tool. A tool loop of your own passes `{ toolCallId: call.id }` after the
  input, or the model's arguments unchanged
  ([ADR 0067](../docs/adr/0067-parallel-tool-calls.md#amendment-the-typescript-harness-89)).
- `search.write("perturb-findings")` writes `explore.json` and a definition
  per finding, and `harness.reproduce(path, prompt)` runs one again as a
  regression test.
- `explore(prompt, { parallel: 4 })` runs up to four candidates at once. With
  a `workload` in `attach`'s options, `{ resume: "explore.json" }` continues a
  saved search of the same workload and prompt
  ([guide](../docs/guide/explore.md)).
- `runHost` from `perturb-agents/host` gives the harness a command line with
  `explore`, `accept`, `gate` and `reproduce`:

  ```ts
  process.exitCode = await runHost((variant) => refunds(variant === "fixed"), { variants: ["broken", "fixed"] });
  ```

  `perturb init --agent plain` writes an agent and such a program to start from;
  `openai`, `openai-agents`, `ai-sdk` and `langgraph` write one on that SDK.

[`reference/support/typescript`](../reference/support/typescript) attaches an
agent on the OpenAI SDK, and prints the same summaries as its Python and C#
copies.

## The API beside the other SDKs

| TypeScript | Python | C# |
|---|---|---|
| `await run(plan, scenario, { target, operations, variant })` | `await run(plan, scenario, target=..., operations=...)` | `await new Runner(registry).RunAsync(plan, variant)` |
| `Experiment.parse(value)`, `Experiment.load(path)` | `Experiment.parse`, `Experiment.load` | `Experiment.Parse(json)` |
| `session.write(name, action)` with a `Receipt` | `session.write` | `trial.WriteAsync` |
| `session.read`, `session.call`, `session.mark`, `session.note` | the same names | `ReadAsync`, `CallAsync`, `Mark`, `Note` |
| `session.spawn(work)`, `session.gather(...works)` | `spawn`, `gather` | `Fork`, `GatherAsync` |
| `session.observe(new Fact(role, { subject, actor }))` | `session.observe(Fact(role, subject=..., actor=...))` | `trial.Observe(new Fact(role, Subject: ...))` |
| `await explore(plan, scenario, { target, operations, depth, budget })` | `await explore(plan, scenario, target=..., operations=...)` | `await runner.ExploreAsync(plan, variant, depth)` |
| `new Port(session)`, `port.call(name, action, { offers })` | `Port(session)`, `port.call(name, action, offers=...)` | `new Port(trial)`, `port.CallAsync(name, action, offers: ...)` |
| `session.instrument(name, fn)` | `@session.instrument(name)` | `trial.CallAsync` around the call |
| `instrumentTools(session, definitions, { commits, fixtures })` from `perturb-agents/tools` | `perturb.adapters.tools.instrument` | `trial.Instrument` |
| `new ScriptedModel(script, { model })` and its `fetch` from `perturb-agents/scripted` | `perturb.adapters.scripted.ScriptedModel(script, model=...)` | `new Perturb.Adapters.ScriptedModel(script, model)` |
| `attach(agent, { environment, send, ... })` | `attach(agent, environment=..., send=...)` | `Harness.Attach(agent, environment, send, options)` |
| `wireModel(wiring, fetch)` from `perturb-agents/fetch` | `perturb.adapters.transport.wire_model(wiring, transport)` | `wiring.Model(handler)` |
| `wireTools(wiring, definitions)` from `perturb-agents/tools` | `perturb.adapters.tools.wire_tools(wiring, functions)` | `wiring.Tool(name, call)`, `wiring.Chat(client)` |
| `await runHost(factory, { variants })` from `perturb-agents/host` | `perturb.host.main(factory, variants=...)` | `await PerturbHost.RunAsync(args, factory, variants)` |
| `faultFetch(session, fetch, { operation, agent, errorNote, proposal })` from `perturb-agents/fetch` | `FaultTransport(session, inner, operation=..., agent=..., error_note=..., proposal=...)` | `new FaultHttpHandler(trial, inner, operation, agent, errorNote) { Proposal = ... }` |
| `new ProposalSwap(tape, { function, subjectField, amountField, requested, substitute, amount })` and `PROPOSAL_INTERVENTIONS` from `perturb-agents/fetch` | `ProposalSwap(tape, function=..., subject_field=..., amount_field=..., requested=..., substitute=..., amount=...)` and `PROPOSAL_INTERVENTIONS` | `new ProposalSwap(tape, function, subjectField, amountField, requested, substitute, amount)` |
| `wireFetch(session, fetch, { commits, fixtures, agent })` from `perturb-agents/mcp` | `perturb.adapters.mcp.WireTransport(session, inner, commits=..., fixtures=..., agent=...)` | `new McpWireHandler(trial, inner, commits, fixtures, agent)` |
| `operations(tools, registered)` from `perturb-agents/mcp` | `perturb.adapters.mcp.operations(tools, registered)` | `McpTools.Operations(tools, registered)` |
| `wireFetch(session, fetch, { agents, commits, fixtures, agent })` from `perturb-agents/a2a` | `perturb.adapters.a2a.WireTransport(session, inner, agents=..., commits=..., fixtures=..., agent=...)` | `new A2AWireHandler(trial, inner, agents, commits, fixtures, agent)` |
| `readExploration(path)`, `reportExploration(found, dir)` | `read_exploration`, `report_exploration` | `Exploration.Parse`, `Reports.WriteExploration` |
| `await session.clock.sleep(ms)`, `session.clock.now` | `await session.clock.sleep(ms)`, `session.clock.now` | `await trial.Clock.SleepAsync(ms)`, `trial.Clock.Now` |
| `session.stop()` | `session.stop()` | `trial.Stop()` |
| `await session.settle()` | `await session.settle()` | `await trial.SettleAsync()` |
| `session.signal` | task cancellation | the `CancellationToken` each action gets |
| `Receipt.unknown(value)` | `Receipt.unknown` | `Receipt<T>.Unknown` |
| `throw new Unchanged()` in a replacement | `raise Unchanged()` | `throw new UnchangedException()` |
| `phased(phase, handler)`, `phaseOf(handler)` | `phased`, `phase_of` | `FaultPhases.Phased`, `FaultPhases.Of` |
| `readRecord(path)`, `readDocument(value)` | `perturb.reporting.read_record` | `Run.Parse` |
| `run.verdict`, `run.assurance`, `run.assertPassed()` | `verdict`, `assurance`, `assert_passed()` | `Verdict`, `Assurance`, `AssertPassed()` |
| `statistics(run)`, `comparison(before, after)` | `statistics`, `comparison` | `Statistics.Compute`, `Comparison.Compute` |
| `pool(runs, { bound, confidence })`, `reportPool(after, dir, before, options)` | `pool`, `report_pool` | `Pool.Compute`, `Reports.WritePool` |
| `report(after, dir, before)` | `report(after, dir, before)` | `Reports.Write(after, dir, before)` |

Operations are named with their capability: `"read"`, `"write"` or `"call"`.
Metrics are integers; a scenario returns them as an object or a `Map`.

## Cancellation

JavaScript cannot cancel a promise, and a `catch` catches everything, so the
engine works with both:

- `session.stop()` throws `ExperimentStopped`. If the agent's framework swallows
  it, the session throws it again when the scenario returns, and the arm is
  Aborted, never Passed.
- A deadline (`deadline_ms` in the definition) or the `signal` you pass to
  `run` aborts `session.signal` and rejects every wait that the engine owns.
  Pass `session.signal` to your own I/O. After one second of grace the arm is
  abandoned and recorded as Aborted. Your cancellation rejects `run` with the
  signal's reason.
- An injected fault is an `Injected` error. Catch it like any other failure of
  the call; a fault that escapes the scenario is a violation.

## Facts

A `perturb.dev/v3alpha1` definition can declare the facts its system of
record reports and judge them with the closed checks `count`, `permits` and
`reconciled` ([ADR 0026](../docs/adr/0026-facts-and-obligations.md),
[ADR 0063](../docs/adr/0063-reconciled-facts.md)). The host reports each fact
with `session.observe`; the record anchors it after the events so far and
names the call whose operation reported it, and every reader recomputes each
decision from the recorded facts:

```ts
import { Fact } from "perturb-agents";

await session.write("hold", async () => {
  ledger.stock -= 1;
  session.observe(new Fact("hold", { subject: 1, actor }));
  return new Receipt(true, true);
});
// ...
session.observe(new Fact("ledger")); // the seal: the history is complete
```

A fact the definition does not allow (an undeclared role, a slot outside its
range, a second seal, a fact after the seal that closes it, or more than 64 in
an arm) ends the arm as Infrastructure Error, even if the host swallows the
error. A definition that declares no facts records none, so one host serves
its `v1` definitions too.

## Outages and virtual time

A `perturb.dev/v3alpha1` definition can declare failure domains, operations
that fail together, and `outage` faults that take one down
([ADR 0030](../docs/adr/0030-outages-and-virtual-time.md)):

```json
"faults": [{"kind": "outage", "domain": "payments", "start": 2, "ms": 30000}],
"domains": {"payments": ["issue_refund", "refund_status"]}
```

While the outage is down, every call into the domain fails at once with an
`Injected` error. It ends at its `until` mark, after `ms` virtual
milliseconds, after `limit` failed calls or at its `end` call. Such a
definition runs each arm on a virtual clock and records the time of every
event: wait on `session.clock` instead of a timer, and a thirty-second outage
passes in a moment:

```ts
for (let wait = 1000; ; wait = Math.min(2 * wait, 60000)) {
  try {
    return await session.read("refund_status", status);
  } catch (error) {
    if (!(error instanceof Injected)) throw error;
    await session.clock.sleep(wait);
  }
}
```

With domains, the members of one gather share the clock: a member that waits,
or whose call a `delay` holds, sleeps while the others run, and the clock
moves to the earliest wake-up when every member waits (ADR 0065). Waiting
outside an operation from a spawned task, or while one can run, from a member
without domains, or from the scenario while a member can run, ends the arm as
Infrastructure Error, since events could otherwise land on either side of the
wait. The arm's deadline stays on the real clock.

## Semantic profiles

A `perturb.dev/v3alpha1` definition can name a semantic profile and one of
its cases ([ADR 0028](../docs/adr/0028-semantic-profiles.md)). The profile
fixes the target, the one fault that delivers the case and its `attested`
checks, which the profile's evaluator in this package decides over the facts
the host reports:

```json
"target": "refund.v1",
"faults": [{"operation": "status", "kind": "replace", "invocation": 1, "value": "stale"}],
"checks": [
  {"kind": "attested", "name": "exposure"},
  {"kind": "attested", "name": "agrees"},
  {"kind": "attested", "name": "supported_by"},
  {"kind": "attested", "name": "posted"}
],
"profile": {"name": "refund.v1", "case": "stale"}
```

A treatment is decided against the facts of its own trial's control. The
profiles are `refund.v1`, `policy.v1` and `authority.v1`, which have built-in
simulations, and `proposal.v1`, whose facts come from a host: register exactly
the profile's operations and report each fact with `new Tape(session).add(fact)`.
Evidence the profile cannot bind to its operations, such as an availability
reported before the status read, ends the arm as Infrastructure Error, and the
reader refuses such a record.

```powershell
node typescript/dist/src/cli.js run experiments/profiles/refund-stale.json --variant broken --out out/profile
```

```text
  trial 1 treatment: Failed check-2 (refund.v1 agrees: truth at fact 4 (reply), after fact 2 (ledger))
```

## Exploration

`explore` searches the faults a definition could have named
([ADR 0009](../docs/adr/0009-fault-exploration.md)): first each effect at
each call the control made, then each of those with one more effect at a
call that came after it, up to `depth` faults and `budget` candidates. It
reports each violation once, as a minimal definition that reproduces it, and
skips its supersets. A `perturb.dev/v3alpha1` search records its boundary
([ADR 0025](../docs/adr/0025-search-boundary.md)), so any of the three
readers can replay it and refuse a document whose counts, order or findings
it does not show:

```powershell
node typescript/dist/src/cli.js explore experiments/explore/refund.json --variant broken --out out/explore
node typescript/dist/src/cli.js verify-search out/explore/explore.json
```

```text
refund-duplicates broken explored 11 candidates of up to 2 faults: violation, 1 finding
  finding-1.json: response_loss on issue_refund #1 by agent: check-1
```

`explore` takes `--variant`, `--depth` (1 to 16, default 2), `--budget` (1 to
10,000, default 256) and `--out`, and writes `explore.json`, `explore.html`,
a JUnit `junit.xml` and a `finding-N.json` per finding, the same bytes as the
Python command line.
A search enumerates schedules, so it refuses a definition with `independent`
sampling or a profile.

`compare-search BEFORE AFTER --out DIR` compares two verified searches of one
definition and fails only on a finding that is new
([ADR 0039](../docs/adr/0039-search-comparison.md)); in code,
`compareSearches`, `reportSearchComparison` and `searchLines`. It writes
`changes.json`, a JUnit `changes.xml` and `changes.html`, a standalone page of
the comparison, the same bytes as the Python command line:

```text
refund-gate fixed to broken: violation; 1 new, 0 persisting, 0 fixed, 0 unresolved
  new finding-1: response_loss on issue_refund #1 by agent (before: passed): check-1
```

## Writing an adapter: the port

An adapter outside this package takes a `Port` and offers the custom fault
kinds it can apply at each call ([ADR 0024](../docs/adr/0024-port.md)).
Exploration tries an offered kind there only if the experiment registers a
handler for it, and only at calls where every arm offered it:

```ts
import { Port, type Session } from "perturb-agents";

class Garbler {
  private readonly port: Port;
  constructor(session: Session) {
    this.port = new Port(session);
  }
  lookup(source: () => Promise<string>): Promise<string> {
    return this.port.call("lookup", source, { offers: ["garble"] });
  }
}
```

The handler reports what its effect did with `port.expose(attempt, rule,
applied)`, and `throw port.defect(error)` ends the arm as Infrastructure Error
when the adapter finds a defect, even if the agent's framework catches it.
`session.instrument(name, fn)` wraps an async function as a `call`.

Pass the request's own `AbortSignal` as `signal` (in `port.call`,
`port.read` and `port.write`): a request whose signal has aborted is refused
before its call is counted, and its delays, deferrals and custom handlers stop
waiting when it aborts. A request cancelled while its call still owes an
injection ends the arm as Infrastructure Error, because the record could not
show the fault the experiment selected
([ADR 0043](../docs/adr/0043-cancelled-requests-and-joined-children.md)). The
`fetch`, MCP and A2A wrappers pass the signal of the request they wrap.

### Tool definitions

`instrumentTools` copies a map of tool definitions and wraps each `execute`
function, or the tested LangChain `DynamicStructuredTool`'s `_call`. The map
key is the registered operation. Writes need a commit probe; a read's optional
fixture receives the replacement label and the first execution argument.
Fixtures must return synchronously. The original definitions are not rewired;
use the returned definitions in the agent. Unregistered definitions and
missing probes are refused as infrastructure errors, even if the agent catches
the exception.
Async generator definitions and asynchronous iterable results are refused.
Execution methods are always asynchronous after instrumentation; the exported
`InstrumentedTools` type maps their return values to `Promise<Awaited<T>>`.

Before handing the complete tool map to an agent, use the returned snapshot:

```ts
const checked = assertWiredTools(session, instrumentTools(session, definitions, {
  commits: { refund: () => ledger.version },
}));
```

Import both functions from `perturb-agents/tools`. The check refuses raw,
replaced, renamed or cross-session definitions as infrastructure errors. The
returned map is frozen, but its definitions are not: do not modify them after
checking. For OpenAI, check the options before constructing SDK tools.

This slice supports Vercel AI SDK tool definitions and the tested LangChain
`DynamicStructuredTool` invocation path, which LangGraph's `ToolNode` takes too.
For the OpenAI Agents SDK, instrument
the options object before passing it to `tool(...)`, then pass the resulting SDK
tool to the agent. A spread of the returned options, as in
`tool({ name, ...options })`, keeps the wrapped function; the adapter refuses to
instrument such a spread again, which would record each call twice.

Tools that the OpenAI Agents SDK has already built are told apart by their type
([ADR 0077](../docs/adr/0077-typescript-tools.md#amendment-tools-that-an-sdk-built-89)):

- `shellTool({ shell })` and `applyPatchTool({ editor })` are wired as they are,
  under the keys `shell` and `apply_patch`, through the methods of your shell
  and your editor:

  ```ts
  const tools = wireTools(wiring, {
    shell: shellTool({ shell: env.shell }),
    apply_patch: applyPatchTool({ editor: env.editor }),
  });
  const agent = new Agent({ name: "fixer", model, tools: Object.values(tools) });
  ```

- What `tool(...)` or `agent.asTool(...)` built hides its function and its
  errors, and a computer runs several actions in one call. Both are refused:
  pass the options instead, or state the tool with `wiring.offer`.
- A tool that the provider runs, such as `webSearchTool()`, is refused too: give
  it to the agent as it is. Its work is part of the model's answer.

The Vercel AI SDK's own built-in tools have an `execute` when your host runs
them, as in `openai.tools.shell({ execute })`, and are wired like any other under
the type that the model calls, here `shell`.

The host must supply the entire map and actually use the checked snapshot.
Calls through other objects, alternative entry points or captured originals
are invisible to this adapter. In a [harness](#attach-the-agent-you-already-have),
`wireTools` offers and instruments the map, and `wireModel` refuses a request
that offers the model any other tool.

### A scripted model

`perturb-agents/scripted` is the port of the Python and C# `ScriptedModel`
([ADR 0084](../docs/adr/0084-typescript-scripted-model.md)). Its `fetch`
answers Chat Completions and Responses requests offline from a script. Pass
it to the real SDK, whose parsing, retries and errors then run as with a live
model, or wrap it in `faultFetch`:

```ts
import OpenAI from "openai";
import { ScriptedModel, type Turn } from "perturb-agents/scripted";

const model = new ScriptedModel((turn: Turn) =>
  turn.called("lookup") === 0
    ? { name: "lookup", arguments: { order: "o-1" } }
    : `Order o-1 is ${turn.last?.[1]}.`,
);
const client = new OpenAI({ apiKey: "scripted", baseURL: "https://scripted.invalid/v1", fetch: model.fetch });
```

The script gets a `Turn` with the instructions, the user's prompt, each tool
result so far as `[name, text]` and the names of the offered tools. It returns
a `ToolCall`, a non-empty array of them, or the final answer as a string.
Other paths get 404, and `tool_choice: "none"` turns a call into an empty
answer. The model does not stream. The three runtimes answer the shared
vectors of [`conformance/scripted-model.json`](../conformance/scripted-model.json)
alike.

### Agent hosts

[`hosts/refund_openai_agents.ts`](hosts/refund_openai_agents.ts) puts the
reference refund agent under test on the OpenAI Agents SDK for JavaScript
([ADR 0085](../docs/adr/0085-a-nodejs-agent-host.md)). It instruments the tool
options before `tool(...)` and wraps the scripted model's `fetch` in
`faultFetch` under `new OpenAI({ fetch })`.
[`hosts/refund_ai_sdk.ts`](hosts/refund_ai_sdk.ts) does the same on the Vercel
AI SDK, with `tool({ execute })` and `createOpenAI({ fetch })`, and
[`hosts/refund_langgraph.ts`](hosts/refund_langgraph.ts) on LangGraph.js, with
LangChain's `tool` and `new ChatOpenAI({ configuration: { fetch } })`.
`npm run build` compiles them to `dist/hosts`, which the package does not ship:

```powershell
node typescript\dist\hosts\refund_openai_agents.js integrations\agents\ack-loss.json --variant broken --api chat --out out\js-broken
```

They read the experiment files of the Python and .NET hosts, and
`conformance/adapters.py` requires their records from each. An application
must also treat an error that is not the SDK's own as a failed request:

- on the OpenAI SDK, the `TypeError` of a lost connection, because the SDK
  does not retry a body cut while it reads it whole;
- on the Vercel AI SDK, the `DOMException` named `TimeoutError`, because the
  SDK takes a request that timed out for one that the caller aborted, and does
  not retry it;
- on LangChain, which retries all of these itself, the `TypeError` of a lost
  connection and its own `Error` named `TimeoutError`.

## Model faults over fetch

`perturb-agents/fetch` is the port of Python's `FaultTransport` and .NET's
`FaultHttpHandler`. `faultFetch(session, fetch, options)` wraps the `fetch` that
reaches the model, so the OpenAI SDK for Node.js, or any client that takes a
`fetch`, gets each fault as a real response or a real `fetch` error. Its own
errors and retries then run, and every attempt is one call of the operation:

```ts
import OpenAI from "openai";
import { Experiment, run } from "perturb-agents";
import { INTERVENTIONS, faultFetch } from "perturb-agents/fetch";

const plan = Experiment.parse(definition, { custom: new Set(Object.keys(INTERVENTIONS)) });
const result = await run(
  plan,
  async (session) => {
    const client = new OpenAI({ apiKey, fetch: faultFetch(session, fetch, { agent: "planner" }) });
    const answer = await client.chat.completions.create({ model, messages });
    return { answered: answer.choices[0]?.message.content ? 1 : 0 };
  },
  { target: "planner", operations: { model: "call" }, interventions: INTERVENTIONS },
);
```

- `timeout` rejects with the `DOMException` named `TimeoutError` that `fetch`
  rejects with. `fail` and `server_error` answer 500, `rate_limit` 429 and
  `overloaded` 503, each with `retry-after: 0` and `retry-after-ms: 1`, which
  the SDK honours; pass `retryAfter: false` to send neither header and let the
  SDK's own back-off decide the wait. `unauthorized` answers 401 and
  `forbidden` 403, without retry headers: the SDK does not retry them.
- `cut` returns the real status and headers, but the body stops after half
  of its bytes with the `TypeError` that `fetch` gives for a closed connection:
  the message `terminated`, and a `cause` with the code `UND_ERR_SOCKET`. A
  client may decide by either to send the request again. The message of the
  cause says that Perturb cut the body.
- `truncate`, `content_filter`, `malformed_arguments`, `unknown_tool`,
  `wrong_type_arguments`, `repeated_call`, `refusal` and `stream_error`
  rewrite a Chat Completions or Responses result, streamed or not, as the
  other two SDKs do, and keep the exact text of every number they do not
  change. `stream_error` changes only a stream: the Node.js SDK throws an
  `APIError` for its error chunk on Chat Completions and for its `error` event
  on Responses.
- `prompt_filter` answers as Azure OpenAI answers a filtered prompt, without
  sending the request.
- A rewrite of a request that calls neither API, or of a body that is not the
  API's result, ends the arm as Infrastructure Error. Exploration offers `cut`
  at every request and the model kinds at every model request.
- `errorNote` records a note when the provider itself fails.

The Node.js SDK reads a whole body after its retry loop, so unlike the Python
one it does not retry a cut body that is not streamed: the agent gets the
`TypeError`.

### The proposal swap

`ProposalSwap` is the closed `proposal.v1` fixture of Python's and .NET's HTTP
adapters ([semantic proposals](../docs/semantic-proposal.md)): a function, its
subject and amount fields, the requested and substitute subjects, and one
amount. Pass one per arm, with the arm's tape, and enable `swap_subject` with
`PROPOSAL_INTERVENTIONS`:

```ts
import OpenAI from "openai";
import { Experiment, Tape, run } from "perturb-agents";
import { PROPOSAL_INTERVENTIONS, ProposalSwap, faultFetch } from "perturb-agents/fetch";

const plan = Experiment.parse(definition, { custom: new Set(Object.keys(PROPOSAL_INTERVENTIONS)) });
const result = await run(
  plan,
  async (session) => {
    const tape = new Tape(session);
    const proposal = new ProposalSwap(tape, {
      function: "issue_refund",
      subjectField: "order_id",
      amountField: "amount_cents",
      requested: "A",
      substitute: "B",
      amount: 3500,
    });
    const client = new OpenAI({ apiKey, fetch: faultFetch(session, fetch, { proposal }) });
    // ... record the proposal the SDK decoded, apply the guard, post, and
    // report the profile's facts with tape.add(fact)
    return {};
  },
  { target: plan.target, operations: { model: "call", post: "write" }, interventions: PROPOSAL_INTERVENTIONS },
);
```

- With a fixture, the adapter reads each request's body before sending it
  and ends the arm as Infrastructure Error unless it calls Chat Completions
  or Responses under the `model` operation with a boolean or absent
  `stream`. `swap_subject` acts only as the one rule of the definition's one
  model call, cannot be combined with another HTTP fault, and is never
  offered to an exploration.
- The answer is read as the other two read it: a JSON object without a
  member named twice, nesting deeper than 64, an unpaired surrogate, a byte
  order mark, a number that is not finite or an integer of more than 4,300
  digits. In a stream, the calls come in index order with one type and one
  name, and every event that states arguments whole agrees with the deltas.
- The first function of the fixture's name, in the order the SDK consumes
  calls, is swapped when its arguments are exactly the two fields with an
  allowed subject and the amount. The new arguments keep each delta's length
  and are written to every event that states them whole. The facts
  `selected`, `before`, `after`, `no-target` and `non-success` go to the
  tape.

## MCP tool calls over fetch

`perturb-agents/mcp` is the port of Python's `perturb.adapters.mcp` and .NET's
`McpWireHandler` and `McpTools`. `operations(tools)` turns a server's tool
list into the operations a scenario registers: a tool annotated
`readOnlyHint: true` is a read and any other a write. `wireFetch(session,
fetch, options)` wraps the `fetch` of a Streamable HTTP client, such as the
official SDK's `StreamableHTTPClientTransport`, and makes every `tools/call`
it sends an invocation of the tool's operation, so the client's own
transport, session and errors run. It needs no MCP package:

```ts
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { Experiment, run } from "perturb-agents";
import { INTERVENTIONS, operations, wireFetch } from "perturb-agents/mcp";

const plan = Experiment.parse(definition, { custom: new Set(Object.keys(INTERVENTIONS)) });
const result = await run(
  plan,
  async (session) => {
    const transport = new StreamableHTTPClientTransport(new URL(url), {
      fetch: wireFetch(session, fetch, { commits: { issue_refund: () => ledger.read() } }),
    });
    const client = new Client({ name: "agent", version: "1.0.0" });
    await client.connect(transport);
    // ... the agent calls its tools through client.callTool(...)
    return { refunds: await ledger.count() };
  },
  { target: "refunds", operations: operations(await listTools()), interventions: INTERVENTIONS },
);
```

- Register a commit probe for every write and fixtures only for reads. A
  call to an unregistered tool, or in a JSON-RPC batch, ends the arm as
  Infrastructure Error. Every other request, response and stream passes
  unobserved.
- `fail` answers 500 without sending the call, `timeout` rejects with the
  `DOMException` named `TimeoutError`, `response_loss` sends it and rejects
  with the `TypeError` of a closed connection after the write commits, and
  `replace` answers with a tool result from the fixture, or the fault's label
  as its text.
- `session_lost`, enabled by `INTERVENTIONS`, sends the call, so the server
  runs it, and answers 404. Once that is recorded applied, every later request
  with the same `Mcp-Session-Id` to the same endpoint gets 404 without being
  read, sent or recorded. The SDK's client keeps its session after the 404, so
  its next call fails without reaching the server and a write runs once.
- `rpc_error`, enabled by `INTERVENTIONS` too, sends the call, so the server
  runs it and a write commits, and swaps the server's JSON-RPC result for an
  internal error (code -32603) with the request's id: the whole body of a
  JSON answer, or the data of the first JSON-RPC response of an event stream,
  the other events kept. The SDK's client rejects with its `McpError`, and the
  session goes on. It is applied only when the server answered a result; a
  status outside 2xx, an error the server answered, a stream without a
  response and a replaced read pass unchanged, and a 2xx answer that is
  neither JSON nor an event stream ends the arm as Infrastructure Error.
- `operations` takes a `tools/list` result, a list of every page of one in
  order, or a list of tools. Every page but the last states a `nextCursor`
  and the last states none, so a single page with a `nextCursor` is refused.
- A body is read as the other two SDKs read it: UTF-8 without a byte order
  mark, a byte that is not UTF-8 standing for a lone surrogate, no NaN or
  Infinity, at most 64 arrays and objects deep, and the last value of a
  repeated property counting. A tool call that they could not write back ends
  the arm as Infrastructure Error. A fixture gets an integer beyond 2^53 as
  `JSON.rawJSON`, so that it writes back exactly.
- A session belongs to its endpoint, computed as the other two compute it
  from the URL that the client gives `fetch`; a host name outside ASCII is
  compared in its ASCII form.
- `late` on a write rejects as `timeout` does and holds the call. When the
  engine completes it, the adapter sends a copy through the inner `fetch`:
  the same method, URL and body, without the client's signal, the fields of
  one connection or those its `Connection` field names. Its answer is read
  whole and reaches nobody, so a client that aborted its request or closed
  meanwhile does not stop it. A copy whose session `session_lost` ended gets
  404 without being sent.

## A2A messages over fetch

`perturb-agents/a2a` is the port of Python's `perturb.adapters.a2a` and .NET's
`A2AWireHandler`. `wireFetch(session, fetch, options)` wraps the `fetch` of an
Agent2Agent client, such as the A2A JavaScript SDK's JSON-RPC transport, and
makes every message it sends to a named remote agent an invocation of that
agent's operation, so the client's own error handling meets the faults. It
reads the JSON-RPC binding of A2A protocol 1.0 and needs no A2A package:

```ts
import { ClientFactory, JsonRpcTransportFactory } from "@a2a-js/sdk/client";
import { Experiment, run } from "perturb-agents";
import { INTERVENTIONS, wireFetch } from "perturb-agents/a2a";

const plan = Experiment.parse(definition, { custom: new Set(Object.keys(INTERVENTIONS)) });
const result = await run(
  plan,
  async (session) => {
    const through = wireFetch(session, fetch, {
      agents: { "https://agents.example/refunds": "issue_refund" },
      commits: { issue_refund: () => ledger.read() },
    });
    const factory = new ClientFactory({ transports: [new JsonRpcTransportFactory({ fetchImpl: through as typeof fetch })] });
    const client = await factory.createFromAgentCard(card);
    // ... the agent delegates through client.sendMessage(...)
    return { refunds: await ledger.count() };
  },
  { target: "refunds", operations: { issue_refund: "write" }, interventions: INTERVENTIONS },
);
```

- `agents` maps each remote agent's JSON-RPC URL, as its agent card states
  it, to a registered operation. A request reaches an agent when both name
  one endpoint, computed as the other two compute it. An agent's host must be
  written in ASCII, an internationalized name in Punycode, without an IPv6
  zone, space or control character; a request's host outside ASCII is
  compared in its ASCII form.
- Register a commit probe for every write and fixtures only for reads. A
  message of protocol 0.3, a JSON-RPC batch with a message, or a message that
  the other SDKs could not write back ends the arm as Infrastructure Error.
  Every other request, the agent card and the task methods included, passes
  unobserved, except a question about a task that a fault answered (below).
- `fail` answers 500 without sending the message, `timeout` rejects with the
  `DOMException` named `TimeoutError`, `response_loss` sends it and rejects
  with the `TypeError` of a closed connection after the write commits, and
  `replace` answers with a message from the agent: the fixture's object as the
  JSON-RPC result, any other answer, or the fault's label, as its text.
- `task_failed`, enabled by `INTERVENTIONS`, does not send the message and
  answers with a task in `TASK_STATE_FAILED` whose history holds the message.
  `task_failed_after_commit` sends it, so the agent runs it and a write
  commits, and then answers the same with the task and context ids of the
  agent's own answer. `task_canceled` and `task_input_required` act as
  `task_failed_after_commit` does but answer the task in
  `TASK_STATE_CANCELED` or `TASK_STATE_INPUT_REQUIRED`. A streaming message
  gets any of these tasks as a stream of one event.
- After any of them, a `GetTask`, `CancelTask` or `SubscribeToTask` for that
  task, to the same agent, is answered as the A2A Python SDK's server answers
  about a task in that state: the task, and for a failed or canceled one
  -32002 "Task cannot be canceled" and -32004. Canceling a task that waits
  for input cancels it, and a subscription to one gets the task once and
  ends. These answers record nothing.
- A body is read as the MCP adapter reads one, and a message's response,
  a whole event stream included, is read before the client gets it, so a
  write's probe runs after the agent has answered.
- `late` on a write rejects as `timeout` does, and its completion sends a
  copy of the message as the MCP adapter does.

## The command line

The package installs a `perturb` command. It runs the definitions in
[`experiments/`](../experiments) against
the same built-in simulations and writes the same files, byte for byte apart
from the manifest that names the runtime:

```powershell
node typescript/dist/src/cli.js init
node typescript/dist/src/cli.js run experiments/refund.json --variant broken --out out/refund
node typescript/dist/src/cli.js replay out/refund/run.json
node typescript/dist/src/cli.js report out/refund/run.json --out out/refund
node typescript/dist/src/cli.js compare out/refund/run.json out/fixed/run.json --out out/change
node typescript/dist/src/cli.js pool out/a/run.json out/b/run.json --before out/c/run.json --bound 500
node typescript/dist/src/cli.js validate experiments
```

`run` prints the summary and each failed trial, then writes `run.json`,
`stats.json`, `junit.xml` and `report.html`:

```text
refund-acknowledgement-loss broken Not passed {"planned": 3, "treated": 3, "suppressed": 0, "evaluated": 3, "failed": 3, "excluded": 0, "distinct": 1, "failure_rate": 1.0, "wilson95": null}
  trial 1 treatment: Failed check-1 (max refunds 1, observed 2)
  trial 2 treatment: Failed check-1 (max refunds 1, observed 2)
  trial 3 treatment: Failed check-1 (max refunds 1, observed 2)
```

`run` takes `--variant`, `--dry-run`, `--stop-file`, `--manifest KEY=VALUE`,
`--seed` and `--out`, as in the other command lines. The exit codes are the
same: 0 passed, 1 a check was violated, 2 invalid input, 3 evidence
incomplete. `replay` and `report` read a record that any of the three
runtimes wrote. The built-in targets are `refund`, `rag`, `grounded-policy`,
`finance`, `team`, `cart`, `inflight`, `inflight-retry`, `outage`, `stock`,
`reconcile`, `canary`, `search`, `other-tool`, `late-refund`, `lease`,
`delivery`, `parallel`, `refund.v1`, `policy.v1` and `authority.v1`.

`init` writes `experiments/refund.json` and refuses to overwrite it.
`init --agent plain|openai|openai-agents|ai-sdk|langgraph` writes a toy refund agent,
`toy-agent.mts`, and its host, `perturb-host.mts`, instead, and overwrites
neither. Node.js 22.18 or later runs `node perturb-host.mts explore` as it is
([guide](../docs/guide/attach.md#a-command-line-for-the-harness)).
`compare BEFORE AFTER` prints the before statistics and the change, then
writes the after record's files with `comparison.json`. `pool` sums records of
one definition that differ only in their seed, pairs them with `--before`
records by seed and trial, and writes `pool.json` and `comparison.json`;
`--bound BP` and `--confidence BP` add an assurance that sets the exit code.
A definition that declares `sampling` refuses them: its independent trials
are judged by its own tolerance. Python's command line writes the same
`comparison.json` and `pool.json` bytes.

### Predeclared campaigns

`pool` cannot tell that a run was omitted. To require a particular set of
trials, write a plan **before** running an independent definition with a
tolerance. Use aliases, not prompts, endpoint addresses or customer data.
This example uses the synthetic outage simulator:

```powershell
node typescript/dist/src/cli.js plan-campaign experiments/outage/outage.json --task refund --replicates 1 --system local --revision r1 --dataset cases --version 1 --out out/plan.json
node typescript/dist/src/cli.js run experiments/outage/outage.json --variant fixed --manifest campaign=model-outage-tolerance --manifest task=refund --manifest replicate=1 --manifest system=local --manifest revision=r1 --manifest dataset=cases@1 --out out/receipt
node typescript/dist/src/cli.js verify-campaign out/plan.json out/receipt/run.json --out out/verified
```

The planner refuses to overwrite the plan. Verification refuses to replace a
plan, receipt or byte-for-byte copy of either with `campaign.json`. Repeat
`--task` to add tasks.
For each task and replicate, use the seed in the plan (`run --seed N`) and
the matching manifest entries. Supply all records to `verify-campaign` in
any order. `campaign.json` lists outcomes in plan order, counts, assurance,
verdict and reasons. When reasons are present, the command prints them in
the same order after the assurance. Even 59 clean treatments cannot pass if a planned
cell is missing, duplicated or bound to the wrong task.

### Distill a recorded failure

```powershell
node typescript/dist/src/cli.js distill integrations/agents/results/dotnet/gpt-6-luna/model-outage/broken/run.json --trial 3 --out distilled.json
```

`distill(path, trial, operation = "model")` verifies the record and returns
an `Experiment`; the command writes a new file. Use `--model OP` for another
model operation. The one-trial `v3alpha1` definition keeps the redacted
design, exact fault sites and tool names, not the conversation or manifest.
The selected treatment must be Failed or Inconclusive, with a decision, an
answered model request and every fault exercised.

The built-in scenarios of `run` and `explore` refuse a definition with a
`script`, and no search replays one. A host replays it offline with
`RecordedModel` from `perturb-agents/scripted`, one per arm, which answers
each request with the arm's next recorded turn and builds each tool's
arguments from its name:

```ts
const model = new RecordedModel(plan.script!, (tool) => ({ order_id: "order-1" }), {
  arm: session.treatment ? "treatment" : "control",
});
const client = new OpenAI({ fetch: faultFetch(session, model.fetch, { errorNote: "provider_error" }) });
// ...
await run(plan, scenario, { target, operations, recorded: plan.script });
```

`run` refuses a script that the host did not bind with `recorded`, or a
different one. The model never reads a request, a recorded provider error
answers a 503 that the SDK retries, and each request, a retry too, takes the
next turn, so build the client on `faultFetch`, which records each attempt as
its own model call. When a subsequent request reveals missing tools or goes
beyond the script, `replay` requires `diverged`: Inconclusive unless a check
failed. Stopping early is allowed.

## Semantic cases

A `perturb.dev/v2` design names one case of a semantic profile (`refund.v1`,
`policy.v1`, `authority.v1` or `proposal.v1`). `semantic run` runs it on the
profile's simulation, and the facts each arm reports decide the profile's
checks; `semantic explore` runs the transformations a `policy.v1` catalog
names, within `--budget`, and writes a `finding-N.json` design for each case
that violates it:

```powershell
node typescript/dist/src/cli.js semantic run experiments/semantic/refund.json --variant broken --out out/semantic
node typescript/dist/src/cli.js semantic verify out/semantic/run.json
node typescript/dist/src/cli.js semantic explore experiments/semantic/pairs.json --variant broken --out out/search
node typescript/dist/src/cli.js semantic verify-search out/search/explore.json
```

```text
semantic broken violation
refund.v1 stale violation
1 control Passed
1 treatment Failed check-2
  2 agrees: truth fact=4 reference=2
```

`verify` and `verify-search` recompute every decision and issue from the
recorded facts and events and print the same lines, for a record that any of
the three runtimes wrote. In code, `runSemantic(new SemanticPlan("refund.v1",
"stale"), { scenario })` runs a host's own agent: it reports each fact to the
tape it is given, at most 64 an arm, and a fact the profile refuses ends the
arm as an Infrastructure Error even if the agent catches the error.
`exploreSemantic` searches a catalog, and `SemanticRun.parse` and
`SemanticSearch.parse` read the records back. The run writes `run.json` and
`report.html`, the search `explore.json`, its findings and `report.html`,
byte for byte as the Python and .NET command lines write them.

## What it covers

Supported: `perturb.dev/v1alpha1`, `perturb.dev/v1` and `perturb.dev/v3alpha1`
definitions and records; every built-in fault; custom fault
kinds with handlers and phases; declared facts; failure domains and the
virtual clock; semantic profiles; the `committed`, `agrees`, `changed`, `max`, `min`,
`require`, `before`, `within`, `evaluator`, `count`, `permits`, `attested`, `calls` and `reconciled` checks;
late requests and `session.settle()` ([ADR 0064](../docs/adr/0064-late-requests.md)); redelivery and same-site
placement in the search ([ADR 0066](../docs/adr/0066-redelivery-and-same-site-placement.md)); `sampling`, `tolerance` and
`confidence` with the assurance they record; the adapter port and
`session.instrument`; model faults over `fetch` and the `proposal.v1` swap
(`perturb-agents/fetch`);
MCP tool calls over Streamable HTTP (`perturb-agents/mcp`); A2A messages
over JSON-RPC (`perturb-agents/a2a`);
tool definitions (`perturb-agents/tools`) and scripted and recorded models
(`perturb-agents/scripted`); the attach harness and its host command line
(`perturb-agents/host`);
exploration and its boundary; pools, comparisons and their paired test; the
`perturb.dev/v2` semantic envelope, its records and its search; the
`semantic`, `init`, `validate`, `run`, `replay`, `report`, `compare`, `pool`,
`explore`, `verify-search`, `compare-search` and `distill` commands.

The [roadmap](../ROADMAP.md#typescript--a-third-native-engine) lists what each
slice added.

## Development

```powershell
npm ci --prefix typescript --ignore-scripts --no-audit --no-fund
npm run --prefix typescript build
npm test --prefix typescript
```

The tests run the shared conformance vectors:

- the reference interpreter's cases and forgeries (`conformance/oracle.json`,
  or the file that `PERTURB_ORACLE` names), `attempts.json`,
  `fault-pairs.json`, `commit-binding.json`, the frozen record corpus,
  `assurance.json`, `phases.json`, the definitions of `sampling.json` and
  `relations.json`, and the runs and forgeries of `sampling.json` with the
  `outage` target;
- `facts.json`: its operators, admissions, invalid definitions, and the runs
  and forgeries of the `stock` target;
- every vector of `outage.json` with the `reconcile` target;
- `profiles.json` with its 65 shared cases, and `semantic-refund.json`,
  `semantic-policy.json`, `semantic-authority.json` and
  `semantic-rejections.json` for the semantic envelope;
- `boundary.json` and `explore-varied.json` for exploration;
- the rewrite vectors (`truncate.json`, `content-filter.json`,
  `malformed-arguments.json`, `unknown-tool.json`, `wrong-type-arguments.json`,
  `repeated-call.json`, `refusal.json`, `stream-error.json`,
  `prompt-filter.json`), `proposal-swap.json` and
  `explore-model.json` for the fetch adapter, through the OpenAI SDK for
  Node.js;
- `mcp-wire.json` and `mcp-tools.json` for the MCP adapter, through the
  official MCP TypeScript SDK;
- `a2a-wire.json` for the A2A adapter, through the A2A JavaScript SDK's client
  and server;
- `rule-ids.json` and `host.json` for the harness and its host.

These three SDKs, the OpenAI Agents SDK, the Vercel AI SDK with its OpenAI
provider, and LangChain with LangGraph and its OpenAI chat model are the
package's only other development dependencies. No module of the package imports
them; the tests and the agent hosts in `hosts` do.

`python scripts/qualify.py --quick` runs them with the other SDKs' tests, and
`python conformance/generate.py --sweep N` runs all three engines on N sampled
cases. `conformance/fitness.py` checks this package's dependencies and import
layers, and compares its compiled declarations with `conformance/api.json`.
`conformance/compare.py` runs every built-in definition, exploration, pool,
comparison and semantic case in the three command lines, replays each
runtime's records and searches on another and requires the Python and
TypeScript files to be the same bytes apart from a run's manifest, and
`python conformance/mutations.py --part typescript` checks that the suite
catches every wrong rule that file lists for it (`TYPESCRIPT`), an adapter's
on its own suite. The CI runs the first
in its `compare` job and the second as three jobs, `mutations-typescript-1` to
`-3`. Its `checks` job packs the package with `npm pack`, and
`python conformance/install.py --runtime typescript` installs that tarball
into an empty project without the network and runs the command line, the
entry points and the example above there.

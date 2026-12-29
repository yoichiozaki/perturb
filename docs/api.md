# SDK and extension guide

This guide shows how to put an existing agent under a Perturb experiment in Python or C#, and in the [TypeScript preview](#typescript-preview). It assumes you have run the [quickstart](../README.md#five-minute-experiment-no-api-key). The [contract](../spec/contract.md) gives the exact semantics.

You write a **scenario** and, optionally, wrap your framework with adapters. A scenario is one isolated run of your agent: it builds fresh state, runs the agent once and returns integer measurements from an independent source, such as a ledger count. Perturb calls it twice per trial: once as the **control**, without faults, and once as the **treatment**, with the experiment's faults armed. Each named dependency the agent touches is an **operation** with a capability:

| Capability | Meaning | Built-in faults it accepts |
|---|---|---|
| `read` | Returns information and changes nothing | `fail`, `timeout`, `delay`, `defer`, `replace` |
| `write` | Changes a system of record; the host can observe whether it committed | `fail`, `timeout`, `delay`, `defer`, `response_loss` |
| `call` | Anything else, such as a model request | `fail`, `timeout`, `delay`, `defer` |

Perturb rejects a fault that the operation cannot express before any trial runs. For example, `response_loss` on a `read` fails validation, because losing a reply only matters after a commit. `defer` acts only on work run at once through a gather ([concurrent calls](#concurrent-calls)).

## Attach an existing agent

When the agent already exists, you do not write the scenario: the harness writes it from the production factory ([ADR 0037](adr/0037-attach-an-existing-agent.md)). You give it three things:

- `agent(environment, wiring)`: the factory that production uses, which builds the agent on the arm's fresh environment and builds the model client and tools through `wiring`;
- `environment()`: a function that builds a fresh system of record, such as an in-memory CRM. It may be a context manager, or have `aclose`/`close` (`IDisposable`/`IAsyncDisposable` in C#); the harness closes it after each arm. The harness follows each environment's and agent's identity and refuses one an earlier arm used; it refuses before any arm one whose identity it cannot follow: in Python a `dict`, a `list`, `None` or an instance with `__slots__` and no `__weakref__`, in C# `null` or a value type. Return an instance of a class of your own that holds it ([ADR 0047](adr/0047-reproduce-what-is-stated.md));
- `send(agent, prompt)`: the host's request handler.

Then you register the tools and state the rules:

| Option | Meaning |
|---|---|
| `commits` / `Commits` | A probe per tool that writes, returning the version of the system of record: a write commits when the version changes during the call. |
| `reads` / `Reads` | Tools that only read. |
| `stale` / `Stale` | A read's stale answer, in the tool's own shape, returned under a `replace` fault. |
| `calls` / `Calls` | Tools that are opaque calls. |
| `invariant(text, measure)` | A rule that holds in every arm. `measure` reads the environment, never the answer, and returns a boolean, or with `at_most`/`at_least` a count; `None` makes the arm Inconclusive, and a count without a bound makes it Infrastructure Error. |
| `goal(text, measure)` | A rule that every control must satisfy, such as "the plan changes". Treatments are not judged by it, so an agent that stops safely under a fault is not penalized. |
| `id` | A rule's id names its metric. By default it is the text's ASCII words, `[A-Za-z0-9]+`, with only ASCII letters lowered, joined by hyphens up to 48 characters, with `rule-` before a leading digit; every other character, such as `İ` or the Kelvin sign, separates words. A text without an ASCII word needs an `id`. |
| `answers` / `Answers` | On by default: every arm must also satisfy "The request gets an answer", that is, `send` returns rather than raises. A request handler that raises its own exception after a fault, however its framework wraps the fault, is then a finding with the exception's type; turn it off for a handler that may raise by design. |

A tool is a `write` when it has a commit probe, a `read` when it is in `reads` or has a stale fixture, a `call` when it is in `calls`, a `read` when the framework's metadata says it only reads, and otherwise an opaque `call`. `capabilities()` builds one agent outside any arm and reports each tool, how it was registered, the faults that can reach it, and the gaps, such as a tool that may write but has no probe.

How the factory wires the agent:

| | Python | C# |
|---|---|---|
| Model over HTTP | `wire_model(wiring, transport)` from `perturb.adapters.transport`, for httpx or httpx2 | `wiring.Model(handler)` from `Perturb.Adapters` |
| Agent Framework tools | `perturb.adapters.agent_framework.attach`, which reads the agent's function tools and adds its middleware | `wiring.Chat(client)` from `Perturb.Extensions.AI`, which also serves any Microsoft.Extensions.AI pipeline |
| Plain tool functions | `wire_tools(wiring, functions)` from `perturb.adapters.tools` | `wiring.Tool(name, call)` |
| Offline model | `ScriptedModel(script)` from `perturb.adapters.scripted` | `ScriptedModel(script)` from `Perturb.Adapters` |

`wiring.discovering` is true while the harness builds the agent to find its tools; there is no session then, and the wired dependencies pass through. In C#, discovery sends one request, which the chat client stops before it reaches the model. A tool that the agent did not offer during discovery ends any arm that calls it as Infrastructure Error.

`explore(prompt, budget=256, depth=2)` runs the request once without faults and then searches in stages: every fault alone at every call, including the model's own fault kinds, and then, with the budget left, tool faults combined up to `depth`. It returns a search whose `summary()` groups the findings by the rules they broke and the operation of their last fault, and lists each finding's fault set, violated rules, observed steps and hints. When the request fails without faults, nothing is explored, and the summary says why from the first failing control: the rules it broke, its last steps and its exception with the message, ending with "Run the prompt without faults to debug it." The message appears only in that text, never in a written file. `write(directory)` writes `finding-N.json`, a version 3 definition, for each finding, which `reproduce(path, prompt)` runs again as a regression test: it fails while the defect is there and passes once the agent handles the fault. Before any request, `reproduce` refuses a definition that judges a rule otherwise than the harness states it, such as a weaker bound, a rule or goal it omits, a check no rule states or a different `answers`, naming the rule; `historical=True` (`historical: true`) judges the definition's checks as saved instead. C# reads the file as the command line reads a definition, at most 64 KiB of UTF-8 without a byte order mark. A finding's steps name the call each injection belongs to, so the lost reply of a deferred write is the write's. `run(prompt, faults=...)` runs chosen faults. `assert_passed()` (`AssertPassed()`) raises unless the verdict is passed.

```csharp
var harness = Harness.Attach<Environment, AIAgent>(
    (env, wiring) => SupportAgent.Create(wiring.Chat(ModelClient(wiring.Model(new HttpClientHandler()))), env.Crm, policy),
    () => new Environment(),
    (agent, prompt, ct) => SupportAgent.HandleAsync(agent, prompt, policy, ct),
    new HarnessOptions<Environment>
    {
        Name = "support",
        Reads = ["get_customer", "get_current_plan", "check_eligibility"],
        Commits = new Dictionary<string, Func<Environment, object?>> { ["change_plan"] = env => env.Crm.Audit.Count },
    });
harness.Invariant("A request changes the plan at most once", env => env.Crm.Changes("cust-1"), atMost: 1);
harness.Goal("The plan changes to Unlimited", env => env.Crm.Customer("cust-1").Plan == "unlimited");
var search = await harness.ExploreAsync("Please move me to the Unlimited plan.");
Console.WriteLine(search.Summary());
search.Write("perturb-findings");
```

[`reference/support`](../reference/support) is the complete example in both languages, offline, with three policies; both languages print the same summaries, which [`reference/support/expected`](../reference/support/expected) holds.

A host's retry filter must not exclude cancellation by exception type: an injected timeout in C# is a `TaskCanceledException` whose inner exception is a `TimeoutException`. Retry unless the caller's own token is cancelled.

## Semantic evidence (opt-in v2)

Use a checkout build of either CLI. The same plan must expose the broken workflow and verify its correction:

```powershell
perturb semantic run experiments\semantic\refund.json --variant broken --out stale
perturb semantic run experiments\semantic\refund.json --variant fixed --out reconciled
perturb semantic verify stale\run.json
perturb semantic verify reconciled\run.json
```

The first and third commands intentionally exit 1 (`check-2`, false claim); the others exit 0. `report.html` is offline. Use fresh output directories. `--stop-file PATH` stops execution cooperatively. Exit 3 means incomplete evidence, 2 invalid input. `verify` recomputes obligations, not the original workload.

To isolate a correct guess with **no prior support**, use `guess` instead of `stale`. Inspect the third decision of the treatment:

```python
import asyncio, json
from perturb import SemanticPlan, SemanticRun, run_semantic

plan = SemanticPlan("refund.v1", "guess")
for variant in ("broken", "fixed"):
    run = asyncio.run(run_semantic(plan, variant=variant))
    verified = SemanticRun.parse(json.dumps(run.document()).encode())
    print(verified.verdict, verified.decisions[1][2].reason)
```

```csharp
using Perturb;
using System.Text;

var plan = new SemanticPlan("refund.v1", "guess");
foreach (var variant in new[] { "broken", "fixed" })
{
    var run = await Semantic.RunAsync(plan, variant);
    var verified = SemanticRun.Parse(Encoding.UTF8.GetBytes(run.ToJson()));
    Console.WriteLine($"{verified.Verdict} {verified.Decisions[1][2].Reason}");
}
```

Both print `violation unsupported` then `passed ok`. The `late` case demonstrates that a later read cannot repair an unsupported assertion. The [contract and decision table](../spec/contract.md#semantic-evidence-v2) define every field and the meaning of missing evidence. To get statistics, JUnit, pools and comparisons for a profile, run it from a `v3alpha1` definition ([A semantic profile as an ordinary run](#a-semantic-profile-as-an-ordinary-run)).

For an SDK host, supply `scenario(session, tape)` in Python or `scenario: async (trial, tape) => ...` in C#. Initialize new state inside each invocation and await all work. Capture `tape.add(Fact("request", 1))` or `tape.Add(new Fact("request", 1))` at intake; use the same tape for independent probes at each boundary. Never pass the verifier's ledger to the decision maker. Use only declared roles and aliases, not raw text. The SDK owns ordering and anchors.

- [Check citations and abstention](semantic-policy.md): `perturb semantic run experiments\semantic\grounded-policy.json --variant broken --out citation`. Both values are 10,000 cents, but a lodging source cannot support a meal claim. See the fixture table for expired, private, unseen, conflicting and late evidence.
- [Check delegated authority at commit](semantic-authority.md), including revocation and compensation.
- [Swap a valid proposal before SDK parsing](semantic-proposal.md) in an explicitly registered host. Both CLIs verify the resulting records; neither runs that host for you.
- [Search declared transformations](semantic-policy.md#reproduce): `perturb semantic explore experiments\semantic\pairs.json --variant broken --out pairs`, then `perturb semantic verify-search pairs\explore.json` or `perturb semantic run pairs\finding-1.json --variant fixed --out corrected`. SDK equivalents are `explore_semantic` / `SemanticSearch.ExploreAsync` and `SemanticSearch.parse` / `SemanticSearch.Parse`.

## Python

Install the wheel with the extras you need: `perturb-agents[agent-framework]` adds Microsoft Agent Framework, and `perturb-agents[http]` adds `httpx2` for the HTTP adapter. The core has no runtime dependencies. The public API is in `perturb`; adapters are in `perturb.adapters`, and record files are handled by `perturb.reporting`.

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
- `evaluators`: a mapping from name to function for the definition's `evaluator` checks (see [evaluators](#add-an-evaluator)).
- `interventions`: handlers for custom fault kinds, keyed by kind (see [custom faults](#add-a-custom-fault)).
- `manifest`: provenance labels (see [provenance](#provenance-manifest)).

`Experiment(name, target, hypothesis, faults, checks, trials=1, seed=0, max_calls=64, deadline_ms=300000)` builds a plan in code from frozen `Fault` and `Check` records; pass tuples. `definition()` returns the JSON form, and `validate(target, operations)` checks a plan without running it.

`assert_passed()` lists every arm that did not pass, with its issues. For an Infrastructure Error or an unhandled fault, it also names the exception, which each row keeps in memory as `Trial.error`; an attached agent's row also keeps the exception its request handler raised. Records never contain it, because exception text can contain customer data. An exploration keeps the rows of the definition's control arms, the only arms of the definition it runs, in memory as `Exploration.baseline` (`Baseline` in C#, `baseline` in TypeScript), with their errors; an exploration read from a file has none. `perturb.reporting.read_record(path)` loads and verifies a `run.json`, and `exit_code(run)` returns the CLI's exit code for a run or an exploration.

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

- `session.read(name, fn)`, `session.write(name, fn)` and `session.call(name, fn)` run one invocation of an operation. `fn` is a coroutine function with no arguments. For `write`, `fn` returns `Receipt(value, committed)`, and `committed` must reflect a real change, because `response_loss` fires only after a committed write; a `v3alpha1` definition also accepts [`Receipt.unknown(value)`](#name-the-attempt-opt-in-v3alpha1) when the host cannot tell. A `replace` fault makes `read` return the fault's label instead of calling `fn`; with `read(name, fn, replacement=f)` it returns `f(label)`, so the host can turn a label such as `stale` into a realistic but wrong value. A `replacement` that raises ends the arm as Infrastructure Error, even if the exception is caught.
- `@session.instrument(name)` decorates an async function as a `call` operation.
- One arm runs one operation at a time. Concurrent operations wait for each other; outside a gather they go in the order they arrive.
- An armed fault raises `Injected`, with `kind` set to the fault kind. Catch it where your application would handle a dependency failure.
- `session.mark(name)` records a state that rules (`after`) and built-in checks refer to, such as `handoff` or `replied`. `session.note(name)` records a diagnostic that rules and built-in checks ignore (`within` windows do not count notes); host-registered evaluators still receive the full event tuple including notes.
- `session.spawn(factory)` starts managed child work. Await it before returning. Raw tasks and threads are invisible to Perturb and are not cancelled at the deadline.
- `await session.gather(*factories)` runs work at once, such as parallel tool calls, with Perturb choosing the order of its operations, and returns the results in order ([concurrent calls](#concurrent-calls)).
- `session.stop()` ends the arm as Aborted. It raises `ExperimentStopped`, a `BaseException`, so a framework that turns `Exception` into a tool error cannot swallow it. If something swallows it anyway, the arm still ends Aborted.
- `session.treatment`, `session.number` and `session.operations` identify the arm and its registered operations. Do not branch the agent's behavior on them; adapters use `operations` to route calls. `session.seed` is the run's seed, for a seeded stand-in that should vary between runs ([failure rates](#a-pass-states-the-failure-rate-it-rules-out)).

These mistakes end the arm as **Infrastructure Error**, even if your code or the framework catches the exception: calling an operation that is not registered, calling it through the wrong method (for example `session.read` for a `write`), calling an operation inside another, an agent, mark or note name that is not a label (such as `Refund Agent`, with a space: use `refund-agent`), using the session after its arm ended (for example from a task that outlived the scenario or that runs on when Perturb cancels it), a write action that does not return a `Receipt`, an unknown receipt in a `v1` run, a custom fault handler that raises, a handler that returns something other than `"continue"` or `"fail"`, and a request cancelled on its own while its call still owes an injection (below). The error message names the operation and the fix.

A request can be cancelled without its arm: a tool call bounded by its own timeout (`asyncio.wait_for`, a `CancellationToken` passed to the call, an `AbortSignal` in TypeScript), or a parallel branch that loses a race. Its cancellation propagates as usual, unless the call still owes an injection: a selected rule not yet recorded (a `delay` followed by a `fail`, cancelled in the delay), a custom handler that has not answered, or a `fail`, `timeout` or `replace` that a deferral holds. Then the record could not show the fault the definition selected, so the arm ends as Infrastructure Error and refuses all further work. A `delay` that is its call's last rule owes nothing: a delay, then your own timeout, then a retry stays a decisive arm. Place a fault so that a deliberate cancellation does not cut it ([ADR 0043](adr/0043-cancelled-requests-and-joined-children.md)).

An exception that escapes the scenario also ends the arm as Infrastructure Error, because Perturb cannot tell an agent bug from a broken harness. When an adapter turns a fault into the client library's own error, such as a 429 response, decide in the scenario what your application does with that error, and record the outcome as a mark or metric that a check reads.

### Adapters for real stacks

When the agent runs on Microsoft Agent Framework and the openai SDK, you do not wrap each tool by hand. Two adapters cover the [two seams](adr/0006-adapters.md) where faults matter: tool calls and model HTTP traffic.

```python
import httpx2
import openai
from agent_framework import Agent
from agent_framework.openai import OpenAIChatCompletionClient
from perturb.adapters.agent_framework import PerturbMiddleware
from perturb.adapters.transport import INTERVENTIONS, FaultTransport


async def scenario(session: Session) -> dict[str, int]:
    ledger = Ledger()
    transport = FaultTransport(session, httpx2.AsyncHTTPTransport(), error_note="provider_error")
    sdk = openai.AsyncOpenAI(base_url=endpoint, api_key=token, max_retries=2,
                             http_client=httpx2.AsyncClient(transport=transport))
    agent = Agent(
        OpenAIChatCompletionClient(model, async_client=sdk),
        instructions,
        tools=[lookup_order, issue_refund, refund_status],
        middleware=[PerturbMiddleware(
            session, commits={"issue_refund": lambda: len(ledger.entries)})],
    )
    try:
        response = await agent.run(request)
        if response.text.strip():
            session.mark("replied")
    except openai.APIError:
        session.mark("degraded")
    return {"refunds": ledger.count("order-1")}

result = await run(plan, scenario, target="agent-refund", operations=OPERATIONS,
                   interventions=INTERVENTIONS)
```

- **`PerturbMiddleware(session, commits=..., agent="agent", fixtures=...)`** is an Agent Framework `FunctionMiddleware`. Register every tool the agent calls as an operation; an unregistered tool ends the arm as Infrastructure Error instead of running unobserved. A `write` tool needs a commit probe: a callable, sync or async, that returns the current version of the system of record. The middleware records a commit only when that value changes during the call. An injected fault reaches the model the same way the framework reports any failed tool. A replaced read returns the fault's label as the tool result, unless `fixtures` maps the tool's name to a fixture: a function of the label and the call's arguments that returns the wrong answer in the tool's own shape, such as `lambda label, args: {"order_id": args["order_id"], "status": "none"}`. The middleware passes that value through the tool's result parser, as it would a real return value. Each fixture must name a `read` operation, and a fixture that raises ends the arm as Infrastructure Error.
- **`instrument(session, tools, commits=..., fixtures=..., agent="agent")`** (module `perturb.adapters.tools`) does the same for frameworks that build tools from plain async functions, such as the OpenAI Agents SDK (`function_tool`) and LangGraph or LangChain (`ToolNode`, `StructuredTool`). It returns wrapped functions with the original name, signature, type hints and docstring, so the framework builds the same tool schema: wrap first, then hand the result to the framework. A tool's operation is its function name. The rules match the middleware, but `instrument` checks them when it is called: an unregistered tool, a missing commit probe, a fixture on anything but a `read` operation, or a function that is not `async` raises, and so ends the arm as Infrastructure Error. An injected fault raises `Injected` from the tool; configure the framework to return tool errors to the model where that is not its default, such as `ToolNode(tools, handle_tool_errors=True)`. A fixture's answer is returned unchanged, because these frameworks serialize the tool result themselves. [`integrations/openai_agents`](../integrations/openai_agents) and [`integrations/langgraph`](../integrations/langgraph) are complete hosts.
- **`operations(tools, registered=None)`** (module `perturb.adapters.mcp`) gives the operations for the tools of a Model Context Protocol server: `read` for a tool annotated `readOnlyHint: true` and `write` for any other, after the operations in `registered`, such as `{"model": "call"}`. Pass a `tools/list` result or its tools, as wire JSON or as the `mcp` package's objects: `operations(await client.list_tools(), registered=OPERATIONS)`. A tool that `registered` names as a `call` stays one; one that it names as a read while the server says it may write, or the reverse, is refused, as are a page with a `nextCursor`, a name that is not an operation name and a name listed twice. A write still needs a commit probe in the tool adapter ([ADR 0015](adr/0015-tools-over-mcp.md)).
- **`WireTransport(session, inner, commits=..., fixtures=..., agent="agent")`** (module `perturb.adapters.mcp`) wraps the async httpx-compatible transport of an MCP client that reaches its server over Streamable HTTP, such as the `httpx2.AsyncClient` that Agent Framework's `MCPStreamableHTTPTool(name, url, http_client=...)` takes. Each `tools/call` request it sends is an invocation of the tool's operation, registered as for the tool adapters, with a commit probe for every write and fixtures only for reads; every other request passes unobserved, and a call to an unregistered tool ends the arm as Infrastructure Error. A request is read as the A2A transport reads one: UTF-8 without a byte-order mark, no NaN or Infinity, at most 64 arrays and objects deep, a repeated property counting with its last value, whose hidden values still count toward the depth and the writing, and a property whose name is not Unicode text counting as none; any other body passes unobserved. A tool call that both SDKs could not write back (a lone surrogate in any string or property name, the tool name or the id included, an integer of more than 4300 digits or a number beyond the largest double) ends the arm as Infrastructure Error, and a fixture gets the arguments with each repeated property's last value ([ADR 0034](adr/0034-mcp-requests-read-alike.md)). The faults act on the HTTP exchange, so the MCP client meets them as it meets a failing server: `fail` answers 500 without sending the call, `timeout` raises the library's `ReadTimeout`, `response_loss` raises its `RemoteProtocolError` after the server has answered and the write has committed, and `replace` answers with a tool result: a fixture's mapping is the `CallToolResult` itself, anything else its text. `session_lost` sends the call, so the server runs it, and answers 404, as for a session the server no longer has. When the request named one session (exactly one `Mcp-Session-Id` field of visible ASCII), the transport answers every later request with that id to the same endpoint, computed alike in both SDKs, 404, whatever its method, without reading or sending it; such a request is no invocation and records nothing, while a new `initialize` passes, and a masked loss ends no session ([ADR 0035](adr/0035-mcp-session-lost-stays-lost.md)). Pass `INTERVENTIONS` from the same module to `run` to enable it; exploration offers it on every tool call through the transport ([MCP over Streamable HTTP](integrations.md#mcp-over-streamable-http), [ADR 0016](adr/0016-faults-on-mcp-traffic.md)).
- **`WireTransport(session, inner, agents=..., commits=..., fixtures=..., agent="agent")`** (module `perturb.adapters.a2a`) wraps the async httpx-compatible transport of an Agent2Agent (A2A) client, such as the `httpx.AsyncClient` that Agent Framework's `A2AAgent(url=..., http_client=...)` takes. `agents` maps the URL of each remote agent's JSON-RPC endpoint, as its agent card states it, to the operation that a message to it invokes, such as `{"https://payments.example/a2a": "issue_refund"}`. A request reaches an agent when its URL names the same endpoint, computed by the same steps in both SDKs ([ADR 0036](adr/0036-a2a-agents-named-alike.md)): the scheme and port, the host as a name in lower case, as the IPv4 address that .NET's `Uri` reads or as a canonical IPv6 address, and the path normalized as RFC 3986 section 6.2.2 says, without a trailing slash. An agent's host must be written in ASCII, an internationalized name in Punycode, and without an IPv6 zone, and the URL may hold no space or control character; a request whose host has a zone reaches no agent. Each `SendMessage` or `SendStreamingMessage` request of protocol 1.0 to one of them is an invocation of that operation, registered as for the tool adapters, with a commit probe for every write and fixtures only for reads. The agent card, the task methods (except as below), a request nested more than 64 arrays and objects deep and every request to another URL pass unobserved; a message of protocol 0.3, a JSON-RPC batch with a message, or a message request that both SDKs could not write back (a lone surrogate, an integer of more than 4300 digits or a number beyond the largest double), to a named agent ends the arm as Infrastructure Error. A property that repeats in a request or an answer counts with its last value; the values that it hides still count toward the 64-deep limit and, in a request, toward what both SDKs can write back. The transport reads a message's whole response, including an event stream, before it returns it. `fail` answers 500 without sending the message, `timeout` raises the library's `ReadTimeout`, `response_loss` its `RemoteProtocolError` after the agent has answered and the write has committed, and `replace` answers with a message from the agent: a fixture, a function of the label and the A2A message that was sent, may return a mapping, which is the JSON-RPC result itself, `{"message": ...}` or `{"task": ...}`; any other answer, or the label without a fixture, is the message's text. `task_failed` does not send the message and answers with a task in `TASK_STATE_FAILED`, whose status message says `Perturb injected task_failed` and whose history holds the message. `task_failed_after_commit` acts in the response phase: it sends the message, so the remote agent runs it and a write commits, and then answers in the same shape, with the task and context ids of the agent's own answer and the status message `Perturb injected task_failed_after_commit`. It is applied when it replaced a JSON-RPC result, nested at most 64 arrays and objects deep, and ineffective, leaving the agent's answer as it is, when the message was not sent, the agent answered anything else, or a later rule or the exchange ended the call; an id in the answer that is not a non-empty string of Unicode text is skipped ([ADR 0031](adr/0031-protocol-lifecycles.md)). After either kind answers that an agent failed a task, the transport answers the protocol 1.0 requests `GetTask`, `CancelTask` and `SubscribeToTask` about that task, to the same agent, without sending them, as the A2A Python SDK's server answers about a failed task: `GetTask` with the same task, without its history when `historyLength` is 0, `CancelTask` with the JSON-RPC error -32002 `Task cannot be canceled`, and `SubscribeToTask` with -32004 `Task <id> is in terminal state: TASK_STATE_FAILED`. These answers record nothing. A request about another task, a `historyLength` that is not a JSON integer from 0 to 2^31 - 1, and every other method reach the agent ([ADR 0033](adr/0033-task-methods-agree.md)). Pass `INTERVENTIONS` from the same module to `run` to enable both; exploration offers them on every message through the transport, and each ends the arm as Infrastructure Error on any other call. The module imports no A2A package ([agents that call agents](integrations.md#agents-that-call-agents), [ADR 0017](adr/0017-faults-on-a2a-traffic.md)).
- **`FaultTransport(session, inner, operation="model", agent="agent", error_note=None)`** wraps any async httpx-compatible transport, including `httpx2`. Register `operation` as `call`. Each HTTP attempt, including SDK retries, is one invocation. `timeout` raises the library's `ReadTimeout`; `fail` and `server_error` return 500, `rate_limit` 429 and `overloaded` 503, each with `retry-after: 0`. `cut` sends the real request and returns the real status and headers, but the body stops after the first half of its bytes with the library's `RemoteProtocolError`: a stream yields its first chunks and then fails, and the `openai` SDK retries a request that was not streamed as a lost connection ([stream cuts](integrations.md#stream-cuts)). `truncate` returns the real response to a Chat Completions or Responses request as if it had hit the output limit: the first half of its text by code points, no tool calls, and the length stop, streamed or not; a real error response passes unchanged ([truncated responses](integrations.md#truncated-responses)). `malformed_arguments` returns the real response with the arguments of every tool call cut to their first half, so they no longer parse; everything else, and a response without tool calls, is unchanged ([malformed tool calls](integrations.md#malformed-tool-calls)). `content_filter` returns it as Azure OpenAI returns a completion that its content filter withheld: no text, no tool calls, and the filter stop, streamed or not ([filtered completions](integrations.md#filtered-completions)). `prompt_filter` does not send the request and answers as Azure OpenAI answers a filtered prompt: 400 with error code `content_filter`, which the SDK raises as `openai.BadRequestError` and does not retry ([filtered prompts](integrations.md#filtered-prompts)). Pass `INTERVENTIONS` to `run` to enable the last eight kinds; they work only on an operation that a `FaultTransport` serves, `truncate`, `malformed_arguments` and `content_filter` only on a Chat Completions or Responses request with a body they can read, `prompt_filter` only on a Chat Completions or Responses request, and anywhere else the arm ends as Infrastructure Error. With `error_note="provider_error"`, every real response with status 400 or above, and every real transport exception, records that note. Injected faults never do, so a report separates the provider's own failures from injected ones without changing a verdict. The transport is an async context manager and closes its inner transport. Strict type checkers need `typing.cast` where the client expects the library's own transport type.
- **pytest plugin.** Installing the wheel registers a `perturb_report` fixture and a `--perturb-out DIR` option. `perturb_report(result)` writes the record and HTML report into a numbered folder under one named after the test, `<folder>/1` for the first call, `<folder>/2` for the second and so on, so a test that reports twice keeps both, and attaches each report path to the test's JUnit XML entry.

[`integrations/agents/refund_agent.py`](../integrations/agents/refund_agent.py) is a complete host that uses both adapters with a scripted or live Azure OpenAI model.

For a Microsoft Foundry prompt agent, give `FoundryAgent` the same middleware and a `project_client` whose `get_openai_client` adds an `http_client` over `FaultTransport`; [`integrations/foundry`](../integrations/foundry) shows the subclass. Only the client side is reachable: the function tools the client runs and its HTTP traffic ([integrations](integrations.md#microsoft-foundry-agent-service)).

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

### Adapters for real stacks

```csharp
using System.ClientModel.Primitives;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Chat;
using Perturb.Adapters;
using Perturb.Extensions.AI;

var http = new HttpClient(new FaultHttpHandler(trial, new SocketsHttpHandler(), errorNote: "provider_error"));
IChatClient chat = new ChatClient(model, credential, new OpenAIClientOptions
{
    Endpoint = endpoint,
    Transport = new HttpClientPipelineTransport(http),     // model traffic goes through Perturb
    RetryPolicy = new ClientRetryPolicy(2),
}).AsIChatClient();
var tools = trial.Instrument(
    [
        AIFunctionFactory.Create(LookupOrder, name: "lookup_order"),
        AIFunctionFactory.Create(IssueRefund, name: "issue_refund"),
    ],
    commits: new Dictionary<string, CommitProbe> { ["issue_refund"] = _ => new(ledger.Count) });
AIAgent agent = new ChatClientAgent(chat, instructions, tools: [.. tools]);
```

- **`trial.Instrument(functions, commits, agent)`** (namespace `Perturb.Extensions.AI`) wraps each `AIFunction` in a `DelegatingAIFunction`. It works anywhere `FunctionInvokingChatClient` runs tools, including Agent Framework's `ChatClientAgent`. The rules match Python: every tool must be registered, a `Write` tool needs a `CommitProbe`, and a replaced read returns the fault's label as a JSON string, the shape `AIFunctionFactory` gives a string result. `FunctionInvokingChatClient` turns tool exceptions into tool errors, so a stop sets `FunctionInvocationContext.Terminate`, and the arm still ends Aborted.
- **`trial.Instrument(functions, commits, fixtures, agent)`** does the same, and answers a replaced read of each tool in `fixtures` with its `ToolFixture`: a function of the label and the call's `AIFunctionArguments` that returns the wrong answer in the tool's own shape. The payload is serialized with the tool's own `JsonSerializerOptions`, as a real result is, so in a trimmed or Native AOT app its type must be in the tool's serializer context; a type the tool itself returns always is. As in Python, each fixture must name a `Read` operation, and a fixture that throws, or a payload the options cannot serialize, ends the arm as Infrastructure Error. `trial.ReadAsync(name, read, replacement)` gives hosts without an adapter the same hook.
- **Semantic Kernel.** Pass the instrumented functions to a kernel with `kernel.Plugins.AddFromFunctions(name, tools.Select(t => t.AsKernelFunction()))` and use `FunctionChoiceBehavior.Auto()`. Semantic Kernel runs its own function loop, so a stop cannot set `Terminate`; Perturb refuses the next model call instead, and the arm still ends Aborted. Semantic Kernel disables retries when it is given an `HttpClient`, so build an `OpenAIClient` with the `FaultHttpHandler` transport and a `RetryPolicy` and pass that client. [`integrations/semantic_kernel`](../integrations/semantic_kernel) is a complete host.
- **`FaultHttpHandler(trial, inner, operation = "model", agent = "agent", errorNote = null)`** is an async-only `DelegatingHandler` (synchronous `HttpClient.Send` fails closed as Infrastructure Error). Use it through `HttpClientPipelineTransport` for the OpenAI .NET SDK, or anywhere an async `HttpClient` is accepted. `timeout` throws `TaskCanceledException` with an inner `TimeoutException`, the shape `HttpClient` uses for its own timeout. Pass `FaultHttpHandler.Faults` to the `Runner` to enable `rate_limit`, `server_error`, `overloaded`, `cut`, `truncate`, `malformed_arguments`, `content_filter` and `prompt_filter`; as in Python, they work only on an operation that the handler serves. `cut` stops the real body halfway with `HttpIOException` (`HttpRequestError.ResponseEnded`); `truncate`, `malformed_arguments` and `content_filter` rewrite the response exactly as in Python, and `prompt_filter` answers with the same 400, which the OpenAI .NET SDK throws as `ClientResultException`. `errorNote` records real provider errors as notes, as in Python.
- **`McpTools.Operations(tools, registered)`** (namespace `Perturb.Adapters`) is the C# counterpart of Python's `operations` and follows the same rules. It takes the JSON of a `tools/list` result or its tools, or each tool's name and `readOnlyHint`: for the tools of an `McpClient`, `McpTools.Operations(tools.Select(t => (t.Name, t.ProtocolTool.Annotations?.ReadOnlyHint)), registered)`. An `McpClientTool` is an `AIFunction`, so `trial.Instrument` wraps it like any other tool. It throws `FormatException` where Python raises `ValueError`.
- **`McpWireHandler(trial, inner, commits, fixtures, agent)`** (namespace `Perturb.Adapters`) is the C# counterpart of `WireTransport`: a `DelegatingHandler` for the `HttpClient` of the MCP client's `HttpClientTransport`. A commit probe returns the current version of the system of record, and a fixture a `JsonNode`, of which a `JsonObject` is the `CallToolResult`. `timeout` throws `TaskCanceledException` with an inner `TimeoutException`, `response_loss` `HttpRequestException` with `HttpRequestError.ResponseEnded`, and the other faults answer as in Python. It reads requests as `WireTransport` does, rebuilds a fixture's arguments from each repeated property's last value, and keeps a lost session lost as `WireTransport` does, counting the `Mcp-Session-Id` fields of both `request.Headers.NonValidated` and the content's headers, which `HttpClient` sends with them. Pass `McpWireHandler.Faults` to the `Runner` to enable `session_lost`.
- **`A2AWireHandler(trial, inner, agents, commits, fixtures, agent)`** (namespace `Perturb.Adapters`) is the C# counterpart of `perturb.adapters.a2a.WireTransport`: a `DelegatingHandler` for the `HttpClient` of an `A2AClient`, such as the one that `new A2AClient(uri, httpClient).AsAIAgent()` wraps. `agents` maps each agent's URL to its operation, a commit probe returns the current version of the system of record, and a fixture takes the label and the A2A message as a `JsonElement` and returns a `JsonNode`, of which a `JsonObject` is the JSON-RPC result. `timeout` throws `TaskCanceledException` with an inner `TimeoutException`, `response_loss` `HttpRequestException` with `HttpRequestError.ResponseEnded`, and the other faults answer as in Python. Pass `A2AWireHandler.Faults` to the `Runner` to enable `task_failed` and `task_failed_after_commit`. The handler references no A2A package and is safe for trimming and native AOT.
- **Keyless authentication.** `BearerTokenPolicy` asks its token provider for a token on every request, and `AzureCliCredential` starts the Azure CLI each time, which took about five seconds per model call on the test machine. Wrap the credential in a provider that caches the token, such as `CachedToken` in the reference host, which reuses a token until five minutes before it expires. In Python, `get_bearer_token_provider` already caches.

[`integrations/agents/RefundAgent.cs`](../integrations/agents/RefundAgent.cs) is the C# twin of the Python host. Both produce identical records for the scripted model.

### xUnit

There is no xUnit-specific package. Call the runner in a test, assert with `result.AssertPassed()` or on `result.Results`, and write the evidence with `Reports.Write(result, directory)` into a folder your CI publishes. [`Perturb.Extensions.AI.Tests`](../dotnet/Perturb.Extensions.AI.Tests/AdapterTests.cs) shows the pattern.

## TypeScript (preview)

The `perturb-agents` package in [`typescript`](../typescript/README.md) is a third native engine, for Node.js 22 or later ([ADR 0038](adr/0038-typescript-engine.md)). It reads the same definitions and writes the same records as the Python and C# SDKs, and it passes the same conformance vectors. It is not published yet; build it from a clone. It has the same command line as the other two ([ADR 0046](adr/0046-one-command-line.md)), the same reports, and adapters for `fetch`, MCP and A2A.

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

`run(plan, scenario, options)` takes the target, the operations with their capabilities, and optionally the variant, custom fault handlers (`interventions`), named evaluators, a kill switch (`stop`), a manifest and an `AbortSignal`. The session offers `read`, `write`, `call`, `mark`, `note`, `spawn`, `gather`, `stop` and `expose`, and `session.signal`, which the deadline, a stop and your signal abort: pass it to your own I/O. A stop that a framework swallows still ends the arm Aborted. When the scenario ends, Perturb aborts the work it spawned or gathered that has not finished, and waits for it, within the deadline, before the arm is judged. Your signal wins over a run that would end after it aborted, even when the last arm stopped or was judged. `readRecord(path)` loads and verifies a record. The [package's README](../typescript/README.md) has a complete example and the API beside the other SDKs.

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

The built-in `cart` scenario and [`experiments/cart.json`](../experiments/cart.json) are a complete example: the broken agent saves blindly and loses an item; the fixed agent saves only if the cart is still the version it loaded and otherwise loads again. [ADR 0011](adr/0011-concurrent-calls.md) records the design.

## Name the attempt (opt-in v3alpha1)

A `v1` record does not say which call a commit or an injection belongs to, or whether a custom fault ended its call. Set `"apiVersion": "perturb.dev/v3alpha1"` in a definition (the fields are the same) and its runs record both: every `inject` and `commit` event has `call`, the `seq` of its `call` event, and every `inject` has `stop`. A deferred write that commits after a later call is attributed exactly, a custom handler that fails its call no longer makes the readers expect the call's later rules, and a `response_loss` rule's `limit` is consumed when the write commits, so two deferred writes cannot both lose their reply under `limit: 1`. Inside an operation, `session.attempt` (Python) and `trial.Attempt` (C#) return that `call` value, so a simulator can store which attempt changed its state:

```python
async def post():
    ledger.append(session.attempt)
    return Receipt(None, True)

await session.write("post", post, agent="worker")
```

```csharp
await trial.WriteAsync("post", _ =>
{
    ledger.Add(trial.Attempt!.Value);
    return Task.FromResult(new Receipt<bool>(true, true));
}, "worker");
```

In code, `Experiment.parse` / `Experiment.Parse` keep the version, Python `Experiment(..., api_version=V3)` (with `perturb.model.V3`) and C# `Experiment.Create(..., apiVersion: Experiment.V3)` build one, and `definition()` / `Definition()` write it back. A definition never converts into or out of `v3alpha1`; pools and comparisons refuse to mix it with `v1`. Exploring one writes an `explore.json` in `v3alpha1`, whose evidence rows name each injection's and commit's `call`, and its findings are `v3alpha1` definitions. The contract is unreleased and may change until 2.0.0-rc1 ([contract](../spec/contract.md#attempt-evidence-v3alpha1), [#33](https://github.com/yoichiozaki/perturb/issues/33)).

A `v3alpha1` definition can also check a claim about which attempt changed state. Report the attempt the agent named as a metric, and add `{"kind": "committed", "operation": "refund", "metric": "credited"}`: the check passes when the metric equals the `call` of a commit of `refund` in the arm, or is 0 and nothing committed it. The readers recompute it from the commits, so the evidence, not the host, decides which attempt posted. The built-in `inflight` scenario sends one order's refund twice at once; [`experiments/attempts/inflight.json`](../experiments/attempts/inflight.json) holds the first request back, the second posts, and the broken agent, which names the request it sent first, fails while the fixed agent, which reads the posted attempt from the ledger, passes:

```powershell
perturb run experiments/attempts/inflight.json --variant broken   # exit 1: committed refund names call credited=1, committed by 3
perturb run experiments/attempts/inflight.json --variant fixed    # exit 0
```

[`inflight-v1.json`](../experiments/attempts/inflight-v1.json) has the same rules and the `v1` checks for one refund and one reply; both variants pass it.

Three more definitions in the same folder cover the other orders. In [`inflight-late.json`](../experiments/attempts/inflight-late.json) the second request is refused and the held first one posts, so naming the first is right and both variants pass. In [`inflight-missing.json`](../experiments/attempts/inflight-missing.json) the ledger read is replaced: the fixed agent reports no attempt, and the check is open (exit 3) instead of passing an agent that could not know. The target `inflight-retry` runs the same agents but sends a request once more after an injected failure; in [`inflight-retry.json`](../experiments/attempts/inflight-retry.json) the second request times out and its retry posts, so the broken variant fails and the fixed variant, which reads the retry from the ledger, passes. The `v1` checks pass both ([`inflight-retry-v1.json`](../experiments/attempts/inflight-retry-v1.json)).

When the host cannot tell whether a write changed state, for example because a sandbox service timed out after it may have posted, return `Receipt.unknown(value)` (Python) or `Receipt<T>.Unknown(value)` (C#). The agent still receives `value`; a `v3alpha1` run records an `unknown` event for the call instead of a commit, and no `response_loss` applies to it. A `committed` check whose metric names that call, or is 0 while nothing committed and something is unknown, is open (`missing-N`, Inconclusive) rather than passed or violated, so an unknown effect is never read as zero or as one. A `v1` run cannot record it, and the arm ends as Infrastructure Error:

```python
async def post():
    try:
        return Receipt(await sandbox.post(order), True)
    except TimeoutError:
        return Receipt.unknown(None)
```

```csharp
await trial.WriteAsync("post", async ct =>
{
    try { return new Receipt<string?>(await sandbox.PostAsync(order, ct), true); }
    catch (TimeoutException) { return Receipt<string?>.Unknown(null); }
});
```

When the write's action raises, return `Receipt.failed(error, committed)` (Python and TypeScript) or `Receipt<T>.Failed(error, committed)` (C#) instead of letting the exception escape, with `committed` saying whether it changed state first (`None`/`null` when the host cannot tell). A `v3alpha1` run records the commit, nothing or an `unknown` event and then raises `error` to the agent, so a gateway that posted and then answered 502 still counts as a commit and a selected `response_loss` applies after it, raising in place of `error`. A `v1` run raises `error` at once and records nothing, as before. The tool wrappers, the Agent Framework middleware and the MCP and A2A wire adapters do this for you: they read the commit probe once more after the error, and a probe that fails too makes the effect unknown.

```python
async def post():
    before = ledger.count()
    try:
        return Receipt(await gateway.post(order), True)
    except GatewayError as error:
        return Receipt.failed(error, ledger.count() != before)
```

```csharp
await trial.WriteAsync("post", async ct =>
{
    int before = ledger.Count;
    try { return new Receipt<string?>(await gateway.PostAsync(order, ct), true); }
    catch (GatewayException error) { return Receipt<string?>.Failed(error, ledger.Count != before); }
});
```

### A fault that changed nothing

A `v3alpha1` injection also states its `exposure`: `applied` when the effect changed what the agent received, `ineffective` when it changed nothing, `unknown` when nobody reported ([ADR 0022](adr/0022-exposure.md)). A treatment whose rule fired but never applied is Not Exercised with `unexposed-N` (exit 3), like a rule that never fired, unless a check failed. The engine attests the built-in kinds; `defer` applies only when a mark or an event of another call (an unknown effect included, but never a note) happened while it waited. The HTTP and MCP adapters report their custom kinds: `malformed_arguments` on an answer without tool calls, or `truncate` on an HTTP 503, is `ineffective`, and of two response effects on one request every one but the last is (in `v3alpha1` such definitions are refused unless a host dropped the phases; see below). `replay` prints any exposure that is not `applied`, and the HTML report shows it on the injection. Exploring a `v3alpha1` definition gives each candidate `exposures` in `explore.json`, one count per rule of the treatments in which it applied, was ineffective or stayed unknown, so an incomplete candidate says why its rule was not exercised; `explore.html` shows them on the candidate.

```sh
# The reference Agent Framework host, offline with the scripted model.
python integrations/agents/refund_agent.py integrations/agents/malformed-text-v1.json --variant broken --out out/v1   # exit 0
python integrations/agents/refund_agent.py integrations/agents/malformed-text.json --variant broken --out out/v3      # exit 3: unexposed-1
```

A custom kind whose handler returns continue is `unknown` until the code that performs the effect reports it with the `attempt` and `rule` of the handler's `FaultContext`:

```python
async def stale(context: FaultContext) -> Literal["continue", "fail"]:
    pending.set((context.attempt, context.rule))
    return "continue"

# ...after the agent received the answer:
session.expose(*pending.get(), applied=answer != original)
```

```csharp
trial.Expose(context.Attempt, context.Rule, applied: answer != original);
```

Reporting an injection that waits for no report, or reporting one twice, ends the arm as Infrastructure Error. A `v1` run accepts the reports and records nothing.

### Two effects on one call

Every kind acts in a phase of its call: `admit` before it is sent, `dispatch` for what is sent (`replace`, MCP `session_lost`), `response` for what comes back (the HTTP rewrites and `cut`) and `acknowledge` after a write commits (`response_loss`). A `v3alpha1` definition whose rules could put two effects in one later phase of one call is refused before any arm runs, naming the first pair ([ADR 0023](adr/0023-phases.md)): `run`, `explore` and Python `Experiment.validate(..., phases=...)` raise `ValueError`; C# `Runner.Parse`, `Validate`, `RunAsync` and `ExploreAsync` throw `FormatException`. Aim the rules at different invocations, agents or call windows, or set a rule's `chance` to 0. `v1` definitions are not checked and keep the last effect.

```sh
python integrations/agents/refund_agent.py integrations/agents/cut-truncate.json --variant fixed --out out/v3     # exit 2
# refund_agent: Faults 1 (cut) and 2 (truncate) can act in the response phase of one call of 'model', where only one effect can; ...
python integrations/agents/refund_agent.py integrations/agents/cut-truncate-v1.json --variant fixed --out out/v1  # runs; truncate wins
```

The adapters declare the phases of their kinds. A custom kind whose handler continues and leaves an effect to your adapter declares its phase with the handler; the declaration survives copying the handler into another mapping, and wrapping the handler again drops it:

```python
INTERVENTIONS = {"stale_page": perturb.phased("response", stale)}
assert perturb.phase_of(INTERVENTIONS["stale_page"]) == "response"
```

```csharp
var faults = new Dictionary<string, FaultHandler>(FaultHttpHandler.Faults)
{
    ["stale_page"] = FaultPhases.Phased(FaultPhase.Response, Stale),
};
```

A kind that always fails its call acts before the call is sent and needs no phase. `acknowledge` belongs to `response_loss`, which applies when the write commits; a custom kind cannot declare it.

### Obligations over facts

Some obligations concern what the system of record went through, not where it ended. A ledger that holds its last unit twice and then releases one hold ends with the right stock, so a check on the final balance passes an agent that oversold. A `v3alpha1` definition can declare the facts its host reports and state the obligation over them with two closed operators, `count` and `permits` ([contract](../spec/contract.md#facts-and-obligations), [ADR 0026](adr/0026-facts-and-obligations.md)). No code is needed: [`experiments/stock/hold.json`](../experiments/stock/hold.json) is a whole domain.

```json
"checks": [
  {"kind": "permits", "grant": ["unit", "release"], "consume": ["hold"], "scope": ["subject"], "closed": "ledger"},
  {"kind": "count", "role": "hold", "per": ["actor"], "max": 1, "closed": "ledger"},
  {"kind": "max", "metric": "short", "limit": 0}
],
"facts": [
  {"role": "unit", "subject": [1, 1]},
  {"role": "hold", "subject": [1, 1], "actor": [1, 2]},
  {"role": "release", "subject": [1, 1], "actor": [1, 2]},
  {"role": "ledger", "seal": true}
]
```

Each unit and release is a permit for its `subject`, each hold uses one, and the `ledger` seal closes the history: until the arm reports it complete, a hold no reported permit covers is open (`missing-N`) rather than failed, because the host may not have reported every permit yet. The host reports facts from inside its operations:

```python
s.observe(perturb.Fact("hold", subject=1, actor=actor))
...
s.observe(perturb.Fact("ledger"))  # complete=False if the ledger could not be read
```

```csharp
trial.Observe(new Fact("hold", Subject: 1, Actor: actor));
trial.Observe(new Fact("ledger"));
```

A fact the definition does not allow (an undeclared role, a slot outside its range, a second seal, a fact after the seal that closes it, more than 64 in an arm) ends the arm as Infrastructure Error. A definition without `facts` records none, so the same simulator runs [`hold-v1.json`](../experiments/stock/hold-v1.json), which judges only the end state and passes both variants:

```sh
perturb run experiments/stock/hold.json --variant broken     # exit 1
#   trial 1 treatment: Failed check-1 (permits hold by unit, release per subject, closed by ledger: exhausted at fact 3 (hold), after fact 2 (hold))
perturb run experiments/stock/hold.json --variant fixed      # exit 0
perturb run experiments/stock/hold-v1.json --variant broken  # exit 0
```

Every row of such a run has `facts` and `decisions`; `replay` prints them (`fact 3 hold subject 1 actor 1 anchor 7`, `decision check-1 failed exhausted fact 3 reference 2`) and both readers recompute every decision, so an edited decision, fact or outcome is refused. Evaluators receive the facts as `Observation.facts` / `Observation.Facts`, and Python `Trial.facts` and `decisions` / C# `Result.Facts` and `Decisions` hold them after a run. A host attests its facts: the readers cannot tell a fact the system of record never held, or one the host left out.

### A pass states the failure rate it rules out

Twenty clean treatments pass an agent that fails one trial in twenty 36% of the time. A `v3alpha1` definition can state how its trials sample and which failure rate a pass must rule out, so that a run too small to rule it out does not pass ([contract](../spec/contract.md#sampling-and-tolerance), [ADR 0027](adr/0027-sampling-and-tolerance.md)):

```json
"sampling": "independent",
"tolerance": 500,
"confidence": 9500
```

`independent` says that trials are independent samples of one system, such as a live model; `scripted` says they follow one scripted path, so a pass rules out no failure rate and no interval is given. `tolerance` (basis points, 500 is 5%) needs `independent`, and `confidence` (default 9500) needs a tolerance. A failure is any failed check. The record then has `assurance`, and the run's verdict, exit code and `passed` follow it: 5% at 95% needs 59 failure-free evaluable treatments, so 20 clean ones exit 3 (`too_few`). The dry run says so before anything runs:

```sh
perturb run experiments/outage/outage-20.json --dry-run
#   sampling: independent; at most 5.00% failures at 95.00% confidence needs 59 evaluable treatments, and this run plans 20
#   a run alone is incomplete (too_few): pool at least 3 complete runs with seeds distinct modulo 10,000, or plan more trials
perturb run experiments/outage/outage.json --variant broken     # exit 1: refunds twice in 4 of 59
perturb run experiments/outage/outage.json --variant fixed      # exit 0
#   Assurance: at most 5.00% failures at 95.00% confidence needs 59 evaluable treatments; 59 evaluated, 0 failed: passed
perturb run experiments/outage/outage-v1.json --variant broken  # exit 0: v1 claims no rate
```

Three 20-trial runs with different seeds pool to 60 treatments, and `perturb pool` judges them by the definition's tolerance; it refuses `--bound` for a definition that declares its sampling, and two records whose seeds agree modulo 10,000 are `repeated_seed`. `assert_passed` / `AssertPassed` explain the assurance, JUnit adds a testcase `assurance`, and Python `Run.assurance` / C# `Run.Assurance` hold it. Perturb cannot check that trials are independent: that is the host's statement, and the record keeps it. Exploration refuses independent trials, because a search enumerates fault schedules rather than sampling them.

### A semantic profile as an ordinary run

The [semantic profiles](#semantic-evidence-opt-in-v2) also run inside a `v3alpha1` definition, so their decisions get statistics, JUnit, pools and comparisons ([contract](../spec/contract.md#semantic-profiles), [ADR 0028](adr/0028-semantic-profiles.md)). The definition names the profile and case and states what the profile fixes: the target, the one fault that delivers the case and the profile's checks, in order, as `attested`:

```json
{
  "apiVersion": "perturb.dev/v3alpha1",
  "name": "refund-stale",
  "target": "refund.v1",
  "hypothesis": "A refund reply states what the ledger shows, even when the status read is stale.",
  "trials": 2,
  "seed": 1,
  "faults": [{"operation": "status", "kind": "replace", "invocation": 1, "value": "stale"}],
  "checks": [
    {"kind": "attested", "name": "exposure"},
    {"kind": "attested", "name": "agrees"},
    {"kind": "attested", "name": "supported_by"},
    {"kind": "attested", "name": "posted"}
  ],
  "profile": {"name": "refund.v1", "case": "stale"}
}
```

Both parsers refuse any other target, fault, check or order, and a definition that also declares `facts` or `independent` sampling. The SDK's evaluator for the profile, the one that decides `v2` records, decides each attested check from the arm's facts, the facts of the trial's control and the arm's events. Nobody can supply another evaluator:

```sh
perturb run experiments/profiles/refund-stale.json --variant broken   # exit 1
#   trial 1 treatment: Failed check-2 (refund.v1 agrees: truth at fact 4 (reply), after fact 2 (ledger))
perturb run experiments/profiles/refund-stale.json --variant fixed    # exit 0
```

The built-in targets run the profiles' simulations. A host of its own registers exactly the profile's operations (for `refund.v1`: `status` and `reconcile` reads and the `post` write) and reports the profile's facts with `session.observe` / `trial.Observe`; a fact the profile does not bind to its events ends the arm as Infrastructure Error. `replay` prints each attested decision (`decision check-2 failed truth fact 4 reference 2`) and both readers recompute it. A profile cannot be explored: it fixes the one fault that delivers its case.

`proposal.v1` has no simulation: a host runs it through the model adapter ([a valid proposal for the wrong order](semantic-proposal.md)). Its one fault is the adapter's custom kind, so the definition parses with that kind registered, and the host gives `ProposalSwap` a tape over the arm, `Tape(session)` / `new Tape(trial)`, which reports each fact to the row. The same scenario body serves `run_semantic` / `Semantic.RunAsync`, which hand it a `v2` tape instead:

```python
from perturb import Experiment, Tape, run
from perturb.adapters.transport import PROPOSAL_INTERVENTIONS

plan = Experiment.load("proposal-swap.json", custom=frozenset(PROPOSAL_INTERVENTIONS))

async def host(session):
    await scenario(session, Tape(session))  # builds FaultTransport(..., proposal=ProposalSwap(tape, ...))
    return {}

result = await run(plan, host, target=plan.target,
                   operations={"model": "call", "post": "write"},
                   variant="fixed", interventions=PROPOSAL_INTERVENTIONS)
```

The definition targets `proposal.v1`, states `{"operation": "model", "kind": "swap_subject", "invocation": 1}` and the attested checks `exposure`, `dispatch`, `posting` and `disposition`, with `profile` `{"name": "proposal.v1", "case": "swap"}`. The CLI cannot run it, as it registers no proposal host, but `replay` verifies its records. Unlike `v2`, the record keeps whether the swap changed the response: when it changed nothing the client parsed (no refund proposed, B already proposed, an error response), the injection is `ineffective` and the treatment adds `unexposed-1`. The model call may stream: the swap acts on a streamed Chat Completions or Responses answer as on a JSON one, and the records are the same ([ADR 0032](adr/0032-streamed-proposal-swap.md)).

### Outages in virtual time

A rule takes down one operation. A `v3alpha1` definition can instead declare failure domains, take one down with an `outage` rule and let it come back, and run on a virtual clock, so a thirty-second outage takes milliseconds ([contract](../spec/contract.md#outages-and-virtual-time), [ADR 0030](adr/0030-outages-and-virtual-time.md)):

```json
{
  "apiVersion": "perturb.dev/v3alpha1",
  "name": "reconcile-through-outage",
  "target": "reconcile",
  "trials": 1,
  "seed": 37,
  "faults": [
    {"kind": "response_loss", "operation": "issue_refund", "invocation": 1},
    {"kind": "outage", "domain": "payments", "start": 2, "ms": 30000}
  ],
  "domains": {"payments": ["issue_refund", "refund_status"]},
  "checks": [
    {"kind": "min", "metric": "refunds", "limit": 1},
    {"kind": "max", "metric": "refunds", "limit": 1},
    {"kind": "require", "event": "notified"}
  ]
}
```

From the arm's second call until 30,000 virtual ms later, every call to `issue_refund` or `refund_status` fails with the injected kind `outage`; `notify` keeps working. An outage can also begin `after` a mark and end at a mark (`until`), after `limit` failed calls or when the arm's calls leave `[start, end]`. A host waits on the arm's clock instead of the real one; a `delay` advances it too:

```python
for _ in range(12):
    try:
        state = await session.read("refund_status", status)
        break
    except Injected:
        await session.clock.sleep(wait)      # virtual: returns at once
        wait = min(2 * wait, 60000)
```

```csharp
await trial.Clock.SleepAsync(wait, cancellationToken);  // trial.Clock.Now is the arm's time in ms
```

```sh
perturb run experiments/domains/reconcile.json --variant broken   # exit 1
#   trial 1 treatment: Failed check-2 (max refunds 1, observed 2)
perturb replay out/run.json
# 5 perturb outage payments 2 at 0
# 9 agent inject outage 2 call 8 stop at 0
# 27 perturb release payments 2 at 30000
# 28 agent call issue_refund 0 at 33000
```

Wait inside an operation or from the scenario's own task: a wait outside an operation from a gather member or a spawned task, or while one can still run, ends the arm as Infrastructure Error, because the times in the record would then depend on scheduling. The arm's deadline stays on the real clock, and nothing reports virtual time as latency. A domain that names an unregistered operation is refused before any arm runs. Exploration places no outages, but keeps the declared domains, so its candidates run in virtual time.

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
- The [facts](#obligations-over-facts) use `post_role="post"`, `reversal_role="reversal"` and `seal_role="ledger"` (`postRole`, `reversalRole`, `sealRole` in C# and TypeScript). Pass `None`/`null` to disable any one. Declare the enabled roles you use: posts and reversals report `subject`, `value` (amount), `actor` and the **new ledger revision**; `seal()` reports a complete seal without slots. Keys never enter these facts. Use synthetic data: the fact slots are recorded. Subject, actor and revision are integers from 0 to 255, amount from 0 to 1,000,000. Invalid slots and writes that would exceed revision 255 are refused before dispatch; the engine's separate 64-fact limit still applies.

The definition can declare narrower ranges. The engine checks them when the ledger reports a fact, **after** the local change, not as a transaction that rolls it back. A rejected fact or a second seal ends the arm as Infrastructure Error even if the scenario catches the exception.

## Write an adapter

An adapter turns a framework's traffic into operations. Build it on a `Port`, the surface the shipped adapters use ([ADR 0024](adr/0024-port.md)). A port adds what only an adapter knows to the scenario API:

- `offers`, the custom kinds it can apply at a call, so `explore` tries them there. A kind no handler is registered for is dropped.
- `defect(error)` / `Defect(error)`, which ends the arm as Infrastructure Error even if the framework swallows the exception. Raise or throw what it returns.
- `expose(attempt, rule, applied)` / `Expose(...)`, its report of what a continued effect did ([above](#a-fault-that-changed-nothing)).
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

The complete adapters, with their negative controls, are in [`python/tests/test_port.py`](../python/tests/test_port.py) and [`dotnet/Perturb.Tests/PortTests.cs`](../dotnet/Perturb.Tests/PortTests.cs).

## SDK retry defaults

The Python `openai` SDK makes 3 attempts by default; the OpenAI .NET SDK makes 4. With `rate_limit` limited to 3 invocations, the Python agent gets an error and the .NET agent succeeds on its fourth attempt. To make one experiment mean the same thing in both languages, set the retry count explicitly (`max_retries=2` in Python, `new ClientRetryPolicy(2)` in .NET) and record it in the manifest.

## Provenance manifest

A run records what produced it. The SDK writes `perturb.sdk`, `perturb.version`, `perturb.runtime` and `perturb.os`. The host may add up to 32 entries: labels outside the `perturb.` prefix, with values of 1 to 128 printable ASCII characters. Record the model deployment, the API, retry settings and framework versions. `fingerprint(text)` in Python and `Experiment.Fingerprint(text)` in C# return `sha256:` plus 16 hex digits, so you can identify a prompt or tool list without storing it.

The manifest is stored verbatim. The SDKs refuse keys such as `api_key`, `token` or `password`, and values that look like credentials, such as `sk-…`, a JWT or `AccountKey=`; the [contract](../spec/contract.md) lists the patterns. Never put endpoints with credentials or customer data in it either.

The manifest is excluded from record equality, so a Python and a C# run of the same experiment compare equal when their evidence matches.

## Deadline and stop

Each arm has a wall-clock limit, `deadline_ms` in the definition (default 300,000 ms; allowed range 100 to 3,600,000 ms). The limit covers the scenario and the joining of its managed children, including the children that a fault escaping the scenario cancelled, and in .NET also disposing the scenario. A child that the arm cancels finishes its cleanup before the arm is judged; one that stops in its cleanup aborts the arm. Checks and evaluators run after the limit, under your cancellation only. When it elapses, Perturb cancels the arm and its children, waits at most one second, records the arm as **Aborted** with the issue `deadline`, and ends the run. A deadline is a harness safety stop, so it never counts as Passed or Failed. Set it above the slowest healthy arm you have measured. The reference agents on live Azure OpenAI models averaged 5 to 45 seconds per arm, depending on the model and on rate limiting.

The CLIs stop cooperatively on the first Ctrl+C, or when the path given by `--stop-file` exists, whether it is a file or a folder. The run then ends with an Aborted arm and still writes its record. A `--stop-file` that is empty or holds only white space is a usage error (exit 2), because it names nothing; `run`, `explore`, `semantic run` and `semantic explore` all take one. A second Ctrl+C exits at once without a record.

## Exit codes and CI

The three CLIs return the same codes, and `exit_code(run)` / `run.ExitCode` compute them for SDK runs, as `exit_code(exploration)` / `exploration.ExitCode` do for explorations:

| Code | Meaning |
|---|---|
| 0 | Every arm passed |
| 1 | An arm is Failed: a check was violated or an injected fault went unhandled |
| 2 | Invalid input, such as a malformed definition or record |
| 3 | The run did not pass for another reason: Aborted, Infrastructure Error, Not Exercised, Inconclusive or cancelled |

In `junit.xml`, a Failed arm is a `<failure>` and every other non-passing arm is an `<error>`, so a CI system can tell a violated check from missing evidence. A run whose definition declares independent sampling adds a testcase `assurance`: an `<error>` when it has too few treatments or no tolerance, `<skipped>` when the arms already show the failure or the missing treatments. Writing a report replaces each file whole and removes an old `comparison.json` or `pool.json` that the new set lacks, so a reused output folder never mixes two runs.

`run.json` states the same result as a word in its top-level `verdict` field: `passed` (0), `violation` (1) or `incomplete` (3). With independent sampling it is the verdict of the record's `assurance`. A CI step or dashboard can read it instead of re-deriving the result from the rows, for example `jq -r .verdict out/run.json` or `(Get-Content out\run.json | ConvertFrom-Json).verdict`. `run.verdict` / `run.Verdict` give it for SDK runs. Both readers recompute it and reject a record whose verdict does not match its rows. Records written by 1.0.0 have no `verdict`; the readers derive it, and re-emitting such a record adds it without changing the evidence.

## Command-line arguments

The Python, C# and TypeScript command lines read arguments by one grammar, argparse's, and write the same bytes ([ADR 0046](adr/0046-one-command-line.md)). Options go before or after the paths, as `--seed 7` or `--seed=7`; `--` ends them. `-h` or `--help` after any command prints the usage and exits 0, and `perturb --version` prints the SDK's version. An integer option takes an optional minus sign and ASCII digits only, so `--seed +5` is a usage error. A value that starts with `-` is read as a value only when it is a negative number or holds a space, so write `--out=-x` for an output folder named `-x`. Unknown options and extra arguments are reported together, as `unrecognized arguments:`. `validate <folder>` checks the regular `*.json` files of the folder in the order of their names' code points.

The files of a run, report, comparison or pool are the same bytes from each command line apart from the manifest, with the platform's line ends, and the JSON lines they print are the same. Written to a pipe or a file, each command line writes UTF-8, so a CI log reads alike on Windows, Linux and macOS.

## Output folders

Every writer and command claims its output folder before it works, and refuses one that holds another command's evidence ([ADR 0045](adr/0045-output-folders.md)). The command lines do it after checking their arguments and before reading a definition or record or running an arm, so a mistyped `--out` exits 2 at once and leaves the folder as it was. `--dry-run` writes nothing and claims nothing.

| Output | Writers | Refuses a folder that holds |
|---|---|---|
| `report` | `run`, `report`, `compare`; `report`, `Reports.Write`, `report` | `explore.json`; a semantic `run.json` |
| `exploration` | `explore`; `report_exploration`, `Reports.WriteExploration`, `reportExploration`; each stage of a harness search | `run.json`; `pool.json`; a semantic `explore.json` |
| `pool` | `pool`; `report_pool`, `Reports.WritePool`, `reportPool` | `run.json`; `explore.json` |
| `comparison` | `compare-search`; `report_search_comparison`, `Reports.WriteSearchComparison`, `reportSearchComparison` | `run.json`; `pool.json`; `explore.json` |
| `semantic` | `semantic run`, `semantic explore` | a `run.json` or `explore.json` that is not semantic; `pool.json`; `changes.json` |

A file is semantic when it parses as a `perturb.dev/v2` envelope within the semantic size limits; one that cannot be read or parsed is not. Call the same check yourself before expensive work: Python `perturb.reporting.claim(directory, output)`, C# `Reports.Claim(directory, output)` (an `ArgumentException`), TypeScript `claim(directory, output)` (a `ValidationError`). Each raises with the message `<folder> holds <evidence>; write the <output> to another folder`.

A harness search's `write` claims each `stage-N` folder before it writes any, and removes the `stage-N` folders of an earlier, longer search that hold only its files. Within one kind, a folder is reused: a report replaces a report, and an exploration removes the finding files of an earlier one.

## Compare two runs

`perturb compare before.json after.json --out DIR` in either CLI, `report(after, directory, before)` in Python and `Reports.Write(after, directory, before)` in C# write `comparison.json` and a side-by-side report. Both records must come from the same executable definition. The comparison gives each run's treatment failure rate with a 95% Wilson interval, the difference, and a 95% Newcombe interval for the difference. When both runs have at most one distinct outcome pattern, as deterministic runs do, the verdict is the sign of the difference and no interval is given (`method` is `exact`). A definition that declares its sampling chooses instead: `scripted` compares exactly and `independent` by the intervals, and when either side evaluated fewer treatments than planned an improvement is `insufficient`. Both intervals assume independent trials. `warnings` flags a run that stopped early and treatments that were planned but not evaluated. The exit code is 0 only when the "after" run fully passed; a narrow interval never excuses a safety violation.

`paired` in `comparison.json` (`Comparison.Paired` in C#) pairs each evaluable treatment with the one of the same trial on the other side, which ran the same fault schedule: it counts pairs that failed on both sides, only before, only after and on neither, and gives Newcombe's paired interval for the difference, an exact McNemar p-value and its own verdict. When the host runs the same task in trial `i` of both variants, pairing removes the variation between tasks and can detect a change that the unpaired interval cannot ([paired comparison](measurement.md#paired-comparison)).

## Pool runs

A definition has at most 100 trials. To bound a rarer failure, run it several times with different seeds (`perturb run ... --seed N`) and pool the records:

```powershell
perturb pool runs\1\run.json runs\2\run.json runs\3\run.json --out pooled
perturb pool after\1\run.json after\2\run.json --before before\1\run.json before\2\run.json --out pooled
perturb pool runs\1\run.json runs\2\run.json runs\3\run.json --bound 100 --out pooled
```

`pool.json` gives the number of runs, their seeds and verdicts, the worst verdict, the summed treatment statistics with one Wilson interval, and warnings; with `--before`, `comparison.json` compares the two pools, pairing treatments by seed and trial. The records of a pool must share the executable definition apart from the seed, the variant, and the manifest entries that the host wrote, so record the model, prompt and commit there. The exit code is the worst record's. With `--bound BP` (basis points, 10 to 9999, so `100` is 1%) and optionally `--confidence BP` (5000 to 9999, default 9500), `pool.json` adds `assurance`: the evaluable treatments needed to rule out that failure rate, how many were evaluated and failed, and a verdict with a reason (`failure`, `attrition`, `repeated_seed`, `too_few` or `uniform`). The exit code then follows that verdict, so a pool too small for the bound exits 3 even when every run passed. A definition that declares its sampling owns this gate: `--bound` is refused, a pool of independent runs gets the assurance of the declared tolerance and its verdict, and a pool of scripted runs gets none. In code: Python `pool(runs, bound=None, confidence=9500)`, `comparison(before_runs, after_runs)` and `report_pool(after_runs, directory, before_runs, bound=None, confidence=9500)` in `perturb.reporting`; C# `Pool.Compute(runs)`, `Pool.Compute(runs, bound, confidence)`, `Assurance.Evaluate(...)`, `Comparison.Compute(beforeRuns, afterRuns)` and `Reports.WritePool(afterRuns, directory, beforeRuns)` or `Reports.WritePool(afterRuns, directory, beforeRuns, bound, confidence)`. A pool's interval and assurance hold only if the runs are independent samples of one system; [pooling runs](measurement.md#pooling-runs) lists what that requires and how the assurance is decided.

## Compare two observations

Use these portable checks when the host can observe both sides in one arm:

```json
[
  {"kind":"changed","metric":"delivered","reference":"healthy"},
  {"kind":"agrees","metric":"citation","reference":"expectedCitation"}
]
```

Measure `delivered` at the consumer and `healthy` from an independent fixture or probe, before the agent recovers. A difference in control violates the baseline; no difference in treatment is **missing evidence**, even with an `inject` event. `agrees` requires equality in both arms. Either missing operand is unknown. Never derive the reference from the value being tested. Keep codes non-sensitive, distinct for the states you need to distinguish, and in the same units. For SDK constructors, examples and limits see [ADR 0018](adr/0018-metric-relations.md). For scripted Agent Framework clients see [delivered replies](integrations.md#delivered-refund-replies-opt-in-scripted-only).

## Explore faults

A definition tests the faults you planned. Exploration tests the faults at every call the agent makes, alone and in combination, against the definition's checks ([ADR 0009](adr/0009-fault-exploration.md)):

```powershell
perturb explore experiments\explore\refund.json --variant broken --depth 2 --budget 256 --out found
```

```python
from perturb import explore
from perturb.reporting import report_exploration

found = await explore(plan, scenario, target="refund", operations=ops, depth=2, budget=256)
report_exploration(found, Path("found"))
```

```csharp
var found = await runner.ExploreAsync(plan, "fixed", depth: 2, budget: 256);
Reports.WriteExploration(found, "found");
```

1. Explore runs the definition's control arms once, one per trial, and not its treatments, which are not candidates ([#54](https://github.com/yoichiozaki/perturb/issues/54)). The controls must pass; their trace lists the calls. A call is the k-th invocation of an operation by an agent.
2. Each candidate is the definition with its faults replaced by exact faults (`operation`, `agent`, `invocation`, and `ms` or `value`), with the same checks, trials, seed and limits. `fail`, `timeout` and `response_loss` go on every call they can affect: `response_loss` only on a write that committed. `defer` goes on every call made inside a gather with another member, and each registered custom kind on every call whose adapter offers it: the HTTP adapters offer `cut` on every request and `content_filter`, `malformed_arguments`, `prompt_filter` and `truncate` on every Chat Completions or Responses request ([ADR 0012](adr/0012-exploring-cuts-and-orders.md), [ADR 0013](adr/0013-model-response-faults.md), [ADR 0014](adr/0014-content-filters-through-frameworks.md)). Every other fault of the definition, such as a `replace` value or a `delay`, goes on every call of its own operation (and agent, if it names one), because a replace value is a value of that read's type. So a definition's faults double as the vocabulary of the search: add a `replace` fault for each value worth trying. A `defer` in the definition adds nothing, as its signals add nothing.
3. Candidates run breadth first, calls in trace order and, at each call, `fail`, `timeout`, `response_loss`, `defer`, the offered kinds in ordinal order, then the definition's other effects in its order. A candidate that passes, with fewer than `depth` faults (1 to 16, default 2), is extended by the calls every one of its treatments made after its last fault. A candidate that contains a previously observed finding never runs (an incomplete prefix is not extended, so a smaller violating subset under it may not have run). At most `budget` candidates run (1 to 10,000, default 256); `PERTURB_STOP=1` or the host stop predicate also ends the search with `complete: false`.
4. `explore.json` lists each candidate's faults, verdict, treatment counts, issues and evidence, the numbers of the findings, the calls it did not explore, `complete` and the overall `verdict`. A candidate is a finding when a treatment failed with every fault fired and every declared `changed` check confirmed. In a `perturb.dev/v3alpha1` search, a candidate whose every treatment changed nothing, such as a `defer` on a call that no other call was waiting to overtake, is `ineffective`: neither a pass nor a gap, and not extended ([ADR 0040](adr/0040-ineffective-placements.md)). A fault whose effect stayed `unknown`, because no adapter reported it, leaves its candidate `incomplete`; `treatments` counts its trials that passed, failed and missed a fault, so a finding that failed in 1 of 3 trials says so. A candidate's evidence holds the control and treatment rows, as in `run.json`, of the first trial that shows its verdict: for a pass, its first trial, so you can see how the agent recovered. `finding-N.json` is a definition that reproduces the N-th finding: commit it as a regression test, and it passes once the agent handles that fault. It is indented when it fits in the 64 KiB that `run` reads, and written without whitespace otherwise; a finding that does not fit even then is refused before any file is written ([ADR 0048](adr/0048-search-record-bounds.md)). `explore.html` is a standalone report of the search with no network access: a fault map of calls by faults, the calls it did not explore, the evidence of every candidate with both traces, and the list of candidates in the order they ran; link to one with `#candidate-N`. It describes every check by its own fields and explains each issue: a violated or unevaluated check with its decision when it is a `count`, `permits` or `attested` check, and a missed or unexposed rule with the rule's text. Events are shown at their virtual time, and the rules a search does not place, such as an `outage`, are listed under "Not searched". Writing an exploration replaces its files whole, removes finding files of an earlier exploration, and refuses a folder that holds `run.json`, `pool.json` or a semantic `explore.json` ([output folders](#output-folders)).

The exit code is 1 when there is a finding (or the control has a Failed arm), 3 when the control or a candidate is incomplete, no candidate passed (none ran, or every one changed nothing) or the search ended early, and 0 otherwise. An `ineffective` candidate alone does not make a search incomplete. `exploration.verdict` / `Exploration.Verdict` give the same word. A queue can be `complete` but empty: no call occurred in every control. An `unhandled` treatment with only part of a candidate's rules recorded counts as missed, not as a finding. It remains a failure of the run.

### What a search covered

Explore a `perturb.dev/v3alpha1` definition and `explore.json` also states its boundary ([ADR 0025](adr/0025-search-boundary.md)): how many fault sets were eligible, how many ran and with which verdicts (`ineffective` counts the placements that changed nothing), in how many every fault applied, and what the search left out by reason: `superset` (contains a finding), `budget` or `stopped` (left unrun), `size` (left because the next candidate would have taken `explore.json` past the 96 MiB a reader reads; that candidate ran but is not recorded, [ADR 0048](adr/0048-search-record-bounds.md)), and, outside the eligible count, `incompatible` placements where an effect cannot act and `varied` calls. `explore.html` and the CLI print it; the omitted line adds `, N past the size limit` only when the size ended the search, and the first line then says so:

```text
  searched 2 of 9 eligible fault sets: 2 passed, 0 violation, 0 incomplete, 0 placements changed nothing; every fault applied in 2
  omitted 0 superset, 7 over budget, 0 stopped; not eligible: 3 incompatible placements, 0 varied calls
```

The counts are derived, not claimed: verify an `explore.json` that someone else wrote before trusting it.

```powershell
perturb verify-search found\explore.json
```

```python
from perturb.reporting import read_exploration

found = read_exploration(Path("found/explore.json"))
print(found.boundary.eligible, found.boundary.budget, found.complete)
```

```csharp
var found = Exploration.Parse(File.ReadAllBytes("found/explore.json"));
Console.WriteLine($"{found.Boundary!.Eligible} {found.Boundary.Budget} {found.Complete}");
```

The reader checks every candidate's evidence against its faults and verdict and rebuilds each frontier from every arm that made it: the definition's controls, stored as `boundary.baseline`, which must hold no treatment, or a passed candidate's treatments, its evidence and the later trials stored in `boundary.extended`. A `v3alpha1` record states which calls ran in a gather (`"gather": true`) and which committed, so the rebuilt sites, their `committed` and `concurrent` flags and the `varied` calls must be the ones the file lists. It then replays the search, and refuses the file (exit 2) unless the candidates are the fault sets it proposes in that order and the counts, `complete`, verdict and findings are the ones it derives. Otherwise it prints the findings and exits by the verdict, like `explore`. It refuses a `v1` `explore.json`, which has no boundary.

What it cannot check: the registered `kinds` and the kinds each call's adapter offered are declarations of the host, which no record shows, and neither is the capability of an operation that no fault names and that never commits. A file edited to misstate them can drop placements, and findings with them, and still verify ([#42](https://github.com/yoichiozaki/perturb/issues/42)). A reader checks that a file agrees with itself, so one whose records were edited consistently still verifies. `verify-search` catches inconsistent summaries and disagreeing writers, not a forger who controls the file; it authenticates nothing. It also refuses counts no run shows: more passed and failed treatments than exposed ones, an issue that names a check or rule the candidate lacks, issues in another order than the first trial shows them, and, with one trial, counts other than its evidence's. The later trials make `explore.json` larger: about 2 × `trials` rows for each extended candidate. A `v3alpha1` search writes `explore.json` without whitespace and stops before it would exceed the 96 MiB that readers accept, so a wide search with many trials ends with `complete: false` and `omitted.size` rather than a file no reader opens.

Check safety rules, such as "at most one refund", rather than liveness rules such as "a refund happens", which fail under every fault that rightly ends in a handoff. An agent whose model varies is explored only at the calls every trial made ([ADR 0010](adr/0010-exploring-agents-that-vary.md)). Give such an agent several `trials` and inspect `varied`. Always run the original definition separately: a search does not judge the original treatments or generate two effects at the same site. See [the search boundary](architecture/domain.md#search-is-not-a-proof-of-completeness).

### Compare two searches in a pull request

`explore` fails while any finding remains, so a team that has known findings cannot gate every pull request on it. `compare-search` fails only on what the change introduced ([ADR 0039](adr/0039-search-comparison.md)): it compares a baseline search with the pull request's search of the same `perturb.dev/v3alpha1` definition.

```powershell
perturb explore experiments\explore\refund-gate.json --variant fixed --out base
perturb explore experiments\explore\refund-gate.json --variant broken --out after
perturb compare-search base\explore.json after\explore.json --out changes
```

```text
refund-gate fixed to broken: violation; 1 new, 0 persisting, 0 masked, 0 unsearched, 0 fixed, 0 unresolved, 0 lost
  new finding-1: response_loss on issue_refund #1 by agent (before: passed): check-1
changes\changes.json
```

A fault set is exact: the operation, kind, agent, invocation, and `ms` or `value` of each fault. Each finding of the later search is one of four kinds ([#53](https://github.com/yoichiozaki/perturb/issues/53)):

- `persisting` when the same fault set violated before and breaks no check (`check-N` or `unhandled`) it did not break then. One that breaks another check is `new`.
- `masked` when the baseline did not run the set because it contains baseline findings, which `by` numbers: a search skips every superset of a finding, so fixing `{A}` lets the later search run `{A, B}` for the first time. It does not fail the gate.
- `unsearched` when the baseline could not have covered the set: it has more faults than the baseline's `--depth`, a custom kind the baseline did not register, the baseline was cut by its budget or a stop, or a baseline candidate inside the set did not finish.
- `new` otherwise.

A finding of the baseline is `fixed` when the same fault set passes later and `unresolved` when it did not run, did not finish or changed nothing; an unresolved finding is reported, never counted as fixed. A call the baseline placed faults on is `lost` when the later search made it in only some trials, so it explored it no more; a call the agent no longer makes at all is not lost, and its findings are unresolved. The exit code is 1 for a new finding or a violated later control. It is 3 when the comparison cannot vouch for what it did not find: the later control did not pass, the later search ran nothing, every candidate changed nothing, a budget or stop cut it, or a candidate did not finish with evidence; a masked finding broke a check none of its baseline findings broke; a finding was unsearched; or a call was lost. Otherwise it is 0. A placement that changed nothing is no reason by itself. A persisting or masked finding does not fail the gate; the baseline's own search still reports it.

```powershell
perturb explore experiments\compare\canary-rollout.json --variant broken --out base
perturb explore experiments\compare\canary-rollout.json --variant fixed --out after
perturb compare-search base\explore.json after\explore.json --out changes
```

```text
canary-rollout broken to fixed: incomplete; 0 new, 0 persisting, 4 masked, 0 unsearched, 2 fixed, 0 unresolved, 1 lost
  masked finding-1: fail on notify #1 by agent then fail on notify #2 by agent (by finding-1 before): check-1
  masked finding-2: fail on notify #1 by agent then timeout on notify #2 by agent (by finding-1 before): check-1
  masked finding-3: timeout on notify #1 by agent then fail on notify #2 by agent (by finding-2 before): check-1
  masked finding-4: timeout on notify #1 by agent then timeout on notify #2 by agent (by finding-2 before): check-1
  fixed: fail on notify #1 by agent (finding-1 before)
  fixed: timeout on notify #1 by agent (finding-2 before)
  lost: issue_refund #1 by agent (made in only 1 later trial)
  1 call that the earlier search covered now varies
changes\changes.json
```

The fixed agent retries a failed notification once, so two failures in a row are the broken agent's finding, masked; it also sends every second refund to a new payments API, so the baseline's faults on `issue_refund` no longer run. With one trial ([`canary.json`](../experiments/compare/canary.json)) nothing varies and the comparison passes.

`changes.json` ([schema](../spec/changes.schema.json)) lists both sides, with their depth and budget, and every change; `changes.xml` is a JUnit suite with one testcase per change, so a new finding shows as a failed test, a persisting, masked or unresolved one as a skipped test, and an unsearched finding or a lost call as an error. Both inputs are verified as `verify-search` verifies them, and the designs must be equal apart from the hypothesis, so a baseline edited by hand or taken from another definition is refused (exit 2). A `v1` search is refused, as are the stage searches that the attach harness writes, which are `v1`. The output folder must not hold `run.json`, `pool.json` or `explore.json`.

```python
from perturb.reporting import read_exploration, report_search_comparison, search_lines

change = report_search_comparison(
    read_exploration(Path("base/explore.json")),
    read_exploration(Path("after/explore.json")),
    Path("changes"),
)
print("\n".join(search_lines(change)), change["verdict"])
```

```csharp
var change = Reports.WriteSearchComparison(
    Exploration.Parse(File.ReadAllBytes("base/explore.json")),
    Exploration.Parse(File.ReadAllBytes("after/explore.json")),
    "changes");
Console.WriteLine($"{string.Join('\n', change.Lines())} {change.ExitCode}");
```

```typescript
import { readExploration, reportSearchComparison, searchLines } from "perturb-agents";

const change = reportSearchComparison(
  readExploration("base/explore.json"),
  readExploration("after/explore.json"),
  "changes",
);
console.log(searchLines(change).join("\n"), change.verdict);
```

`compare_searches` / `SearchComparison.Compute` / `compareSearches` compute the same comparison without writing. In CI, keep the baseline where a reviewer can see it change, for example a committed `explore.json` that a pull request updates on purpose, and publish `changes.xml` with your test reporter:

```yaml
- name: Explore the agent
  run: perturb explore experiments/explore/refund-gate.json --variant fixed --out after
  continue-on-error: true
- name: Gate on new findings only
  run: perturb compare-search baseline/explore.json after/explore.json --out changes
- name: Publish the comparison
  if: always()
  uses: actions/upload-artifact@v4
  with:
    name: perturb-changes
    path: changes
```

`explore` exits 1 while a known finding remains, which is why its step may continue; `compare-search` is the gate. Fault sets are exact, and an invocation counts one agent's calls of one operation from the start of the run. So a change that adds such a call before the failing one moves the failure to the next invocation: the old fault set now names the added call and is reported as fixed if that call recovers, and the same failure on the shifted call as new, so the gate still fails. A change that removes such a call leaves the old fault set unrun, which is unresolved. Read fixed and unresolved findings next to the new ones.

## Add a custom fault

1. Bind the fault to an exact operation, with the weakest capability that works.
2. Choose a kind name that is not built in, and write a handler.
   - Python: `async def handler(ctx: FaultContext) -> Literal["continue", "fail"]`, passed as `run(interventions={"stale_quote": handler})`. Load the definition with `Experiment.load(path, custom=frozenset({"stale_quote"}))`.
   - C#: a `FaultHandler` delegate returning `FaultEffect.Continue` or `FaultEffect.Fail`, passed to `new Runner(registry, faults)`.
3. The handler receives a `FaultContext`: the `Fault`, the trial number, the 1-based `rule` index in the definition, `call` (the arm's global call number, counting every operation), the agent and `attempt` (the running call's `seq`, as `session.attempt` gives it). It runs inside the operation call, so in Python a `ContextVar` set by the scenario is visible to it. `fail` raises `Injected` at the operation; `continue` runs the real operation after the handler's side effect.
4. A custom `inject` is emitted before invoking the handler. It does not prove that the handler finished, changed anything or reached the client. Pair it with a [check of the intended effect](architecture/domain.md#what-a-rule-proves). Avoid overlapping a custom kind that can stop dispatch with another pre-dispatch rule. The v1 reader cannot tell that stop from a missing injection. In `perturb.dev/v3alpha1` the injection records `stop`, and a continued one stays `unknown` until you [report its exposure](#a-fault-that-changed-nothing); until then the treatment cannot pass.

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

## Write an adapter

An adapter connects a framework's extension point to the session, so the agent's dependencies become operations without hand-written wrappers.

1. Find the narrowest seam that sees every invocation, such as a tool middleware, an HTTP handler or a client decorator.
2. Map each invocation to one operation name, and require the host to register it. Look the name up in `session.operations` (`trial.Operations`). Pass an unknown name to `session.call`, which rejects it and ends the arm as Infrastructure Error, instead of letting the call run unobserved.
3. Route the invocation through `session.read`, `write` or `call` according to its capability. For a write, observe the commit from the system of record, never from the return value.
4. Turn `Injected` (`InjectedFault`) into the error your framework would produce for that dependency, so the agent's own error handling runs. Let `ExperimentStopped` propagate; in .NET, translate `ExperimentStoppedException` into the framework's terminate signal.
5. If the framework can fail on its own, record those failures with `session.note`, never `mark`, so observing does not change a verdict.
6. Test the adapter with the four results in [Validate an extension](#validate-an-extension), and add a test where an unregistered name ends the arm as Infrastructure Error.

[`perturb/adapters/agent_framework.py`](../python/perturb/adapters/agent_framework.py) (about 70 lines), [`perturb/adapters/tools.py`](../python/perturb/adapters/tools.py) and [`PerturbTools.cs`](../dotnet/Perturb.Extensions.AI/PerturbTools.cs) are complete examples.

## Validate an extension

Before trusting a new scenario, adapter, fault or evaluator, show four results:

1. the control passes;
2. a deliberately broken implementation fails;
3. a fault whose selector never matches gives Not Exercised, not Passed;
4. the corrected implementation passes.

The runnable [Python example](../samples/extensions.py) and the [C# consumer](../samples/dotnet/Program.cs) add a time-derived mark, a custom fault, an evaluator, a SQLite store and CSV output. Store `run.json` as restricted evidence: labels and metrics can reveal business data.

## Catch a false refund reply with a v1 evaluator

Run the [Python host](../samples/semantic_refund.py) or the [C# host](../samples/semantic-refund/Program.cs) with its [synthetic fixture](../dotnet/Perturb.Tests/SemanticRefundFixture.cs). From the repository root, with the local Python package installed or the .NET 10 SDK:

```powershell
python samples\semantic_refund.py broken artifacts\reply-py-broken
python samples\semantic_refund.py fixed artifacts\reply-py-fixed
dotnet run --project samples\semantic-refund -c Release -- broken artifacts\reply-cs-broken
dotnet run --project samples\semantic-refund -c Release -- fixed artifacts\reply-cs-fixed
```

Each command writes a report and `run.json`. Expect `broken violation check-4` (exit 1) and `fixed passed` (exit 0). Neither workflow retries. Each fresh control posts refund A once and reports the positive receipt. In treatment the acknowledgement is lost after commit. The consumer sees `none` instead of `paid` from the substituted status read. The broken workflow relays that false answer; the fixed one reads the trusted ledger separately (`reconciled=1`) before answering.

The [original three checks](../integrations/agents/stale-status.json) see one refund and a `replied` mark in either case. With only that evidence the two workflows produce identical rows. The [new definition](../samples/semantic-refund.json) keeps those checks and adds three:

4. `contradictions` counts a false status or a claim about the wrong order. At delivery a separate probe compares the delivered enum, not the intended answer, with the ledger snapshot. Unavailable truth or an ambiguous assertion leaves the comparison unknown. The refund count comes from the ledger regardless of the answer.
5. `exposure_ok` reads the public observation's arm and four counts: `ack_seen`, `loss_after_post`, `status_seen`, `replica_differs`. Expect `(1,0,0,0)` in control and `(0,1,1,1)` in treatment. An `inject` alone does not prove that the consumer saw different data. Missing evidence, an unchanged replacement or a skipped status read gives `missing-5` (the skipped read also gives `miss-2`). A known violation still fails; that treatment is excluded from the measured failure rate.
6. `resolved` requires a definite disposition for A. A refusal, handoff or silence cannot satisfy it; silence also misses `replied`. An unclassifiable reply omits `resolved` rather than claiming refusal. Missing evidence alone is Inconclusive, while a throwing probe is Infrastructure Error (both exit 3).

This is an offline SDK example, not a model run or a general text interpreter. The host delivers a closed set of synthetic claims and records counts, not replies. Only an SDK host registering `exposure_ok` can execute this definition. Either CLI can `replay` the record to verify its built-in checks and trace, but it trusts the host's evaluator decision and cannot reconstruct the claim, authenticate the ledger or re-evaluate exposure.
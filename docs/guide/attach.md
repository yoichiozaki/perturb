# Attach an existing agent

When the agent already exists, you do not write the scenario: the harness writes it from the production factory ([ADR 0037](../adr/0037-attach-an-existing-agent.md)). Python, C# and TypeScript ([ADR 0087](../adr/0087-typescript-attach-harness.md)) have the same harness and print the same text. You give it three things:

- `agent(environment, wiring)`: the factory that production uses, which builds the agent on the arm's fresh environment and builds the model client and tools through `wiring`;
- `environment()`: a function that builds a fresh system of record, such as an in-memory CRM. It may be a context manager, or have `aclose`/`close` (`IDisposable`/`IAsyncDisposable` in C#; `Symbol.asyncDispose`, `Symbol.dispose` or `close` in TypeScript); the harness closes it after each arm. The harness follows each environment's and agent's identity and refuses one an earlier arm used; it refuses before any arm one whose identity it cannot follow: in Python a `dict`, a `list`, `None` or an instance with `__slots__` and no `__weakref__`, in C# `null` or a value type, in TypeScript `null`, `undefined` or a primitive. Return an instance of a class of your own that holds it ([ADR 0047](../adr/0047-reproduce-what-is-stated.md));
- `send(agent, prompt)`: the host's request handler. C# also passes the arm's `CancellationToken`, and TypeScript its `AbortSignal`; hand it on, so that no request outlives its arm.

In Python `send` runs on the arm's event loop and returns an awaitable. If your
handler is synchronous, opt in to a worker thread with
`send=perturb.adapters.sync.send(handler)`: each arm runs it in a daemon thread of
its own, with a copy of the current context. Without the wrapper a handler that
blocks holds up the deadline, and one that returns anything but an awaitable ends the
arm as Infrastructure Error. So does a wrapped handler that returns an awaitable or a
generator, whose work has not run, and an `async def` handler whose result is itself
an awaitable or a generator. A deadline abandons the worker, not the underlying
thread: its external effects may continue after the arm ends, so isolate them
per arm. Synchronous plain tools and HTTP clients run their blocking work in
the worker thread; the adapter submits the operation to the arm's event loop
and waits for the result.

A synchronous tool's commit probe and stale fixture run in the worker thread that
called the tool. The harness calls `environment()`, the `agent` factory and each rule's `measure`,
and closes the environment, on the event loop, not in the worker. A resource
bound to the thread that made it, such as a default `sqlite3` connection opened
in `environment()`, therefore fails in a synchronous tool. Open it with
`check_same_thread=False`, or keep the database's path in the environment and
open a connection for each use.

In TypeScript `send` may return a value or a promise. One that returns a generator
ends the arm as Infrastructure Error, because a generator runs nothing until
someone consumes it: consume it within `send`.

Then you register the tools and state the rules:

| Option | Meaning |
|---|---|
| `commits` / `Commits` | A probe per tool that writes, returning the version of the system of record: a write commits when the version changes during the call. |
| `reads` / `Reads` | Tools that only read. |
| `stale` / `Stale` | A read's stale answer, in the tool's own shape, returned under a `replace` fault. |
| `calls` / `Calls` | Tools that are opaque calls. |
| `invariant(text, measure)` | A rule that holds in every arm. `measure` reads the environment, never the answer, and returns a boolean, or with `at_most`/`at_least` (`atMost`/`atLeast`) a count; `None` (`null`) makes the arm Inconclusive, and a count without a bound makes it Infrastructure Error. |
| `goal(text, measure)` | A rule that every control must satisfy, such as "the plan changes". Treatments are not judged by it, so an agent that stops safely under a fault is not penalized. |
| `limit(tool, at_most)` | A call budget: every arm calls the tool at most `at_most` times, from 0 to 256 (`Limit(tool, atMost)` in C#, `limit(tool, { atMost })` in TypeScript). The rule reads "search is called at most 3 times", and an agent that loops until the call cap stops it fails the rule instead of ending the search ([ADR 0062](../adr/0062-call-budgets.md)). |
| `id` | A rule's id names its metric. By default it is the text's ASCII words, `[A-Za-z0-9]+`, with only ASCII letters lowered, joined by hyphens up to 48 characters, with `rule-` before a leading digit; every other character, such as `İ` or the Kelvin sign, separates words. A text without an ASCII word needs an `id`. |
| `answers` / `Answers` | On by default: every arm must also satisfy "The request gets an answer", that is, `send` returns rather than raises. A request handler that raises its own exception after a fault, however its framework wraps the fault, is then a finding with the exception's type; turn it off for a handler that may raise by design. |

TypeScript takes these options, `name` and `framework` in one object, and the rules' bounds and ids in another: `invariant(text, measure, { atMost: 1, id: "one-charge" })`. It refuses an option it does not know.

A tool is a `write` when it has a commit probe, a `read` when it is in `reads` or has a stale fixture, a `call` when it is in `calls`, a `read` when the framework's metadata says it only reads, and otherwise an opaque `call`. `capabilities()` builds one agent outside any arm and reports each tool, how it was registered, the faults that can reach it, and the gaps, such as a tool that may write but has no probe.

## Wire the agent

How the factory wires the agent:

| | Python | C# | TypeScript |
|---|---|---|---|
| Model over HTTP | `wire_model(wiring, transport)` from `perturb.adapters.transport`, for httpx or httpx2 | `wiring.Model(handler)` from `Perturb.Adapters` | `wireModel(wiring, fetch)` from `perturb-agents/fetch`, as the SDK's `fetch` option |
| Agent Framework tools | `perturb.adapters.agent_framework.attach`, which reads the agent's function tools and adds its middleware | `wiring.Chat(client)` from `Perturb.Extensions.AI`, which also serves any Microsoft.Extensions.AI pipeline | |
| Plain tool functions | `wire_tools(wiring, functions)` from `perturb.adapters.tools` | `wiring.Tool(name, call)` | `wireTools(wiring, definitions)` from `perturb-agents/tools`, for [definitions](../../typescript/README.md#tool-definitions) with `execute` or LangChain's `_call` |
| Offline model | `ScriptedModel(script)` from `perturb.adapters.scripted` | `ScriptedModel(script)` from `Perturb.Adapters` | `new ScriptedModel(script).fetch` from `perturb-agents/scripted` |

`wiring.discovering` is true while the harness builds the agent to find its tools; there is no session then, and the wired dependencies pass through. In every arm `wiring.faulted(operation)` is true and the adapters wrap their seams. In C#, discovery sends one request, which the chat client stops before it reaches the model. A tool that the agent did not offer during discovery ends any arm that calls it as Infrastructure Error.

A JavaScript framework calls the function it was given, so Perturb cannot see a call of one you forgot to wire. TypeScript checks the other end: `wireModel` reads each Chat Completions or Responses request, and one that offers the model a tool the harness did not register ends the arm as Infrastructure Error before it is sent. Wire the tool with `wireTools`, or state one that needs no fault with `wiring.offer([{ name: "web_lookup" }])`, which registers it as an opaque call. A built-in tool that your host runs, such as a local shell or a computer, is one of them, by its type. Tools that the provider runs, such as web search or a hosted MCP server, are part of the model's answer: the model's faults reach them, and `capabilities()` does not list them.

Build the agent on the tools that `wireTools` returned. One built on the definitions it was given ends its arm at the first tool call, and one that runs another copy of a write ends it when the write's record changes though nothing ran through Perturb. A read or an opaque call through another copy leaves no trace ([ADR 0087](../adr/0087-typescript-attach-harness.md#amendment-a-function-that-the-harness-did-not-wire-89)); `assertWiredTools` in the `instrument` option checks the map your agent holds.

`wireTools` takes the options of an OpenAI Agents SDK tool, not the tool that `tool(...)` built, and builds on its `shellTool` and `applyPatchTool` as they are ([tool definitions](../../typescript/README.md#tool-definitions)). An agent used as a tool (`agent.asTool(...)`) needs no wiring of its own, because its model and its tools are wired where it is built: state it with `wiring.offer`.

When the model asks for several tool calls in one answer and the framework runs them at once, the Agent Framework adapter and `wiring.Chat(client, c => c.AllowConcurrentInvocation = true)` run them as one gather in the model's order, so a search can make one call wait for the others with `defer` ([ADR 0067](../adr/0067-parallel-tool-calls.md)). `capabilities()` says whether the adapter groups them, and a script can answer with several calls: `[ToolCall("release", {"order": 2}), ToolCall("hold", {"order": 1})]`, an array of `ToolCall` in C#, or `[{ name: "release", arguments: { order: 2 } }, ...]` in TypeScript.

In TypeScript, `wireModel` and `wireTools` group them together: the one reads which calls an answer asks for, and the other runs them. The Vercel AI SDK, the OpenAI Agents SDK and LangChain pass each call's id to its tool. In a tool loop of your own, pass it after the input, as in `tool.execute(input, { toolCallId: call.id })`. Without an id, a call is found by its tool and its input, which must then be the model's arguments, parsed or as it wrote them. Calls that your loop runs one after another are recorded as before.

A tool that another agent of the host calls, such as a billing agent's `charge`, names it: `wire_tools(wiring, functions, agent="billing")`, `wiring.Tool("charge", call, agent: "billing")` or `wireTools(wiring, definitions, { agent: "billing" })`, or `Tool(..., agent="billing")` for an adapter of your own ([ADR 0056](../adr/0056-harness-cases.md)). Its calls are recorded under that agent, so a fault names that agent's call; `capabilities()` shows `by billing` beside the tool, and a finding's trigger says `response_loss on charge #1 by billing`. The name is a label, like an operation's.

## Explore and reproduce

Use `work=10000` in Python, `work: 10000` in C# or
`await harness.explore(prompt, { work: 10000 })` in TypeScript to bound
[proposals examined](explore.md#bound-the-proposals-not-just-the-candidates)
separately from candidates run. Each case gets the full allowance. When
this limit or a stop cuts short the count, the summary identifies the cut
instead of claiming an exhaustive count. `accept` refuses a cut even if no
candidate failed.

`explore(prompt, budget=256, depth=2)` runs the request once without faults and then searches it in one `perturb.dev/v3alpha1` exploration ([ADR 0056](../adr/0056-harness-cases.md)): every fault alone at every call, including the model's own fault kinds, and the tools' faults combined up to `depth`. A seam's faults, such as the model's, are tried only alone ([ADR 0054](../adr/0054-operations-tried-alone.md)). It returns a search whose `summary()` groups the findings by the rules they broke and the operation of their last fault, and lists each finding's fault set, violated rules, observed steps and hints. It ends with what the search covered, such as `Searched 136 candidates of up to 2 faults, trying faults on model only alone; complete.`; when the budget, a stop or the size limit ended it, `incomplete:` names the cause and how many discovered candidates were still pending. `search.exploration` (`search.Exploration`) is the core exploration.

When the request fails without faults, nothing is explored, and the summary says why from the first failing control: the rules it broke, its last steps and its exception with the message, ending with "Run the prompt without faults to debug it." The message appears only in that text, never in a written file. `write(directory)` writes `explore.json`, `explore.html`, `junit.xml` and `finding-N.json`, a `perturb.dev/v3alpha1` definition, for each finding, which `reproduce(path, prompt)` runs again as a regression test: it fails while the defect is there and passes once the agent handles the fault. A goal is a `min` check that judges only controls ([ADR 0053](../adr/0053-checks-that-judge-only-controls.md)), so `perturb verify-search` re-verifies a harness search and `perturb compare-search` compares two of them in a pull request ([guide](explore.md#compare-two-searches-in-a-pull-request)).

Before any request, `reproduce` refuses a definition that judges a rule otherwise than the harness states it, such as a weaker bound, a rule or goal it omits, a check no rule states or a different `answers`, naming the rule; `historical=True` (`historical: true` in C# and TypeScript) judges the definition's checks as saved instead. A `perturb.dev/v1` finding written before 2.0, whose goal is the host's evaluator, runs only that way. C# and TypeScript read the file as the command line reads a definition, at most 64 KiB of UTF-8 without a byte order mark. A finding's steps name the call each injection belongs to, so the lost reply of a deferred write is the write's. `run(prompt, faults=...)` runs chosen faults. `assert_passed()` (`AssertPassed()`, `assertPassed()`) raises unless the verdict is passed.

`attach(..., manifest={"model": "gpt-4.1"})` (`HarnessOptions.Manifest`, the `manifest` option in TypeScript) labels every run and exploration of the harness with what produced it, such as the model deployment or the prompt revision ([ADR 0052](../adr/0052-what-a-record-registered.md)). The harness validates it when it is attached, as the core does.

## Cases

A product has more than one request worth exploring. State each as a case, then explore without a prompt:

```python
harness.case("upgrade", "Please move me to the Unlimited plan.")
harness.case("refund", "I was charged twice last month.")
search = await harness.explore()
search.write("perturb-findings")
```

Each case is its own search with the whole budget, in the order the cases were stated; its definitions are named after the case and target the harness, so a later search of the same case compares with it. The search's verdict is the worst of the cases', its control passes only when every case's control passed, and `search.cases` (`search.Cases`) holds each case's search. Its findings and groups are the cases' in order, each numbered within its case, and the summary starts with `Perturb explored 2 cases of support (custom): violation.` and then prints each case's summary under `support, case upgrade`. `write(directory)` writes each case to a folder of its name, such as `perturb-findings/upgrade/explore.json`, claims every such folder before it writes any, and refuses a folder that holds `run.json`, `pool.json` or `explore.json` of its own.

A case name is a label: a letter, then up to 63 letters, digits, `_`, `.` or `-`. `case` refuses a name already stated, one that differs from another only in case, one that ends with a dot or is a Windows device name such as `con` or `lpt1`, and an empty prompt. The prompt is never recorded.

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

```ts
const harness = attach<Environment, SupportAgent>(
  (env, wiring) => {
    const client = new OpenAI({ fetch: wireModel(wiring, fetch) });
    const decorate = (tools: SupportTools) => wireTools(wiring, tools);
    return createSupportAgent(client, "gpt", env.crm, { policy, decorate });
  },
  {
    environment: () => new Environment(),
    send: (agent, prompt, signal) => handle(agent, prompt, policy, signal),
    name: "support",
    reads: ["get_customer", "get_current_plan", "check_eligibility"],
    commits: { change_plan: (env) => env.crm.audit.length },
  },
);
harness.invariant("A request changes the plan at most once", (env) => env.crm.changes("cust-1"), { atMost: 1 });
harness.goal("The plan changes to Unlimited", (env) => env.crm.customer("cust-1").plan === "unlimited");
const search = await harness.explore("Please move me to the Unlimited plan.");
console.log(search.summary());
search.write("perturb-findings");
```

[`reference/support`](../../reference/support) is the complete example in Python, C# and TypeScript, offline, with three policies; the three languages print the same summaries, which [`reference/support/expected`](../../reference/support/expected) holds, and write the same search records. [`typescript/examples/attach-agent.ts`](../../typescript/examples/attach-agent.ts) is a smaller one in a single file.

In code, `explore` also takes `cases` (only these cases), `stop` (a function polled before each candidate and operation), `minutes` (a time budget above 0 and at most 1,440), `manifest` (labels added to the harness's for this search) and `progress` (called with the case's name and the number of candidates recorded); in TypeScript they are options after the prompt, which is `null` or absent for cases: `explore(null, { cases: ["refund"] })`. TypeScript's `capabilities`, `run`, `explore` and `reproduce` also take a `signal`, which cancels them, as a `CancellationToken` does in C#. A stop or the time budget ends the search at the next operation, incomplete; when it ends a control, the summary says `the search was stopped before the control finished` rather than blaming the agent ([ADR 0057](../adr/0057-host-command-line.md)).

## A command line for the harness

A small program of your own hands the harness to the host, which reads the arguments and runs the command ([ADR 0057](../adr/0057-host-command-line.md)). Nothing is loaded by name, so the program imports its harness as a test would:

```python
# perturb_host.py
from perturb.host import main
from tests.support import support  # variant -> Harness

raise SystemExit(main(support, variants=("main",)))
```

```csharp
// Program.cs of a console project that references Perturb
return await PerturbHost.RunAsync(args, variant => Support.Harness(variant), "main");
```

```ts
// perturb-host.ts
import { runHost } from "perturb-agents/host";
import { support } from "./tests/support.ts"; // variant -> Harness

process.exitCode = await runHost(support, { variants: ["main"] });
```

| Command | What it does |
|---|---|
| `capabilities` | Prints the harness's capability report. |
| `explore` | Searches every case, or each `--case NAME`, and writes one folder per case (default `perturb-explore`). |
| `accept --baseline DIR` | Searches and writes the search as the baseline, findings included, so the gate fails only on a new one. An incomplete search writes nothing and exits 3, or 1 when a control failed. |
| `gate --baseline DIR` | Searches, compares each case with its baseline folder and writes `OUT/search/<case>` and `OUT/changes/<case>` (default `perturb-gate`), then prints the comparison lines. A baseline must hold one folder per case and no evidence of its own; a folder of a case the harness no longer states is refused. |
| `reproduce finding.json` | Runs a finding again with its case's prompt: `refund-finding-1` reproduces the case `refund`. |

`explore`, `accept` and `gate` take `--case`, `--depth`, `--budget`, `--work N` (1 to 1,000,000 proposals per case), `--parallel N` (1 to 64), `--minutes M` (1 to 1,440), `--stop-file PATH` and `--manifest KEY=VALUE`. `explore` and `accept` also take `--resume PATH` with exactly one selected case. Omit `--work` to inherit the saved limit or give a new total covering the proposals already examined, including the drain. A fresh search without `--work` has no proposal limit.

The harness must state the same `workload` (an argument of `attach` in Python, `HarnessOptions.Workload` in C#, an option of `attach` in TypeScript) as the saved search ([explore](explore.md)). Perturb compares that workload but cannot verify it, so `accept --resume` trusts your statement that the saved arms ran this agent; a finished search with the same workload, prompt and manifest becomes the baseline without running the agent again. `gate` refuses `--resume` (exit 2): it must judge arms of the current agent, and a saved search cannot prove that its arms are. Every command takes `--variant`, one of the program's variants, the first by default. The grammar and the exit codes are the command line's ([CI](ci.md#exit-codes-and-ci)): 0 passed, 1 a violation or a new finding, 2 invalid input, 3 incomplete. Every ten candidates the host prints a line such as `perturb-host: refund: 10 candidates` on standard error, with `, 4.2 minutes left` under `--minutes`; the first Ctrl+C stops the search at the next operation and keeps it, the second cancels it.

`perturb init --agent NAME` writes a toy refund agent with one invariant and one goal, and its host, into the current folder, with the variants `main` and `broken`: the main agent checks a refund's status before it tries again, and the broken one retries blindly, so a lost reply refunds twice.

| Command line | `NAME` | Files |
|---|---|---|
| Python | `plain`, `agent-framework`, `openai-agents`, `langgraph` | `toy_agent.py` and `perturb_host.py` |
| C# | `plain`, `extensions-ai` | `PerturbHost.csproj`, `Program.cs` and `ToyAgent.cs`, pinned to the SDK's version |
| TypeScript | `plain`, `openai` (a tool loop on the OpenAI SDK), `openai-agents` (the OpenAI Agents SDK), `ai-sdk` (the Vercel AI SDK), `langgraph` (LangGraph.js) | `toy-agent.mts` and `perturb-host.mts`, which Node.js 22.18 or later runs as they are |

None overwrites a file, and C# refuses a folder that holds any `.cs` or `.csproj`, which its project would compile. `python perturb_host.py accept --baseline perturb-baseline` (`dotnet run -- accept ...`, `node perturb-host.mts accept ...`) then writes the baseline, and `gate --baseline perturb-baseline --variant broken` exits 1 after printing:

```text
refund main to broken: violation; 1 new, 0 persisting, 0 moved, 0 masked, 0 unsearched, 0 fixed, 0 unresolved, 0 lost
  new finding-1: response_loss on issue_refund #1 by refunds (before: passed): check-1
perturb-gate/changes
```

The agents on a framework call their model through the model seam, so the search also asks for the refund twice in one model answer (`repeated_call`), and the framework runs both calls before the model can check anything. Their main variant's refund is idempotent, as a payment service's is under an idempotency key, and the broken one's gate prints a second new finding first: `new finding-1: repeated_call on model #2 by refunds`, then `new finding-2: response_loss on issue_refund #1 by refunds`.

To type-check the TypeScript files with the rest of a project, set `allowImportingTsExtensions` or `rewriteRelativeImportExtensions` in its `tsconfig.json`: Node.js needs the `.mts` extension in the host's import.

## Retry filters

A host's retry filter must not exclude cancellation by exception type: an injected timeout in C# is a `TaskCanceledException` whose inner exception is a `TimeoutException`. Retry unless the caller's own token is cancelled.

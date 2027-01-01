# 0087 - The TypeScript attach harness

**Accepted.** `perturb-agents` exports `attach`, the TypeScript counterpart of
Python's `perturb.attach` and C#'s `Harness.Attach`
([ADR 0037](0037-attach-an-existing-agent.md)). `perturb-agents/host` runs a
harness from a team's own command line
([ADR 0057](0057-host-command-line.md)), and
[`reference/support/typescript`](../../reference/support/typescript) is the
third copy of reference application A
([#89](https://github.com/yoichiozaki/perturb/issues/89), slices 4 and 5).
No definition, record or rule of the contract changes.

## Context

- A Node.js team that already had an agent had to write the scenario itself:
  name every operation, wrap the tools and the model's `fetch`, translate its
  business rules into checks and word its own findings. Python and C# teams
  give the harness a factory, an environment and a request handler.
- People read the harness's text, and the reference application compares it
  byte for byte. A third implementation can drift in its words, its candidates
  or its verdicts without any single test noticing.
- In Python, Agent Framework's middleware sees every tool call, and in C# the
  function-invoking chat client does. A tool that was not offered during
  discovery therefore ends the arm when the agent calls it. A JavaScript
  framework calls the function it was given. Nothing stands between it and a
  function that the host forgot to wire, so its writes would run outside the
  experiment and an arm could pass without showing them.

## Decision

- **API.** The package root exports `attach(agent, options)`. The harness has
  `invariant`, `goal`, `limit`, `case`, `capabilities`, `run`, `explore` and
  `reproduce`, with the meaning, the defaults and the order of evaluation of
  the other two. Options are objects in camel case (`atMost`, `deadlineMs`),
  and an option nobody reads is refused with a `TypeError`, as Python and C#
  refuse an unknown argument. The root is one flat namespace, so the outcome of
  a run is `HarnessResult`, its C# name. Ids, definitions, capability reports,
  summaries and files are those of the other runtimes.
- **Wiring is the adapters'.** `wireModel(wiring, fetch)` in
  `perturb-agents/fetch` and `wireTools(wiring, definitions)` in
  `perturb-agents/tools` build on `faultFetch` and `instrumentTools`. They
  import the harness; the harness imports no adapter and no vendor SDK
  (`conformance/fitness.py`).
- **An unwired tool is refused where the model reads it.** `wireModel` reads
  every Chat Completions and Responses request. When it offers the model a
  function, a custom tool or a function in a namespace that the harness did
  not register, the arm ends as Infrastructure Error before the request is
  sent, whatever the agent does with the error. The model never learns of the
  tool, so it cannot ask for it. A tool that needs no fault is stated with
  `wiring.offer([{ name }])`. It becomes an opaque call, and the capability
  report lists it as a gap. Tools that the provider runs, other routes and a
  body the provider could not read pass through.
- **Discovery sends nothing.** The harness builds one agent and reads what
  `wireTools` offered. `wireTools` refuses, at discovery, a definition that no
  arm could wire: one without `execute` or `_call`, one that streams, and one
  whose own `name` differs from its key, because the model would call the one
  and the record would name the other.
- **Identity.** Every JavaScript object has an identity that a `WeakSet`
  follows, so the harness accepts a plain object, an array or a `Map` as an
  agent or an environment, which Python cannot for a `dict` or a `list`
  ([ADR 0047](0047-reproduce-what-is-stated.md)). It refuses `null`,
  `undefined` and primitives.
- **Release and cancellation.** An environment is closed by its
  `Symbol.asyncDispose`, `Symbol.dispose` or `close`, the first it has. `send`
  gets the arm's `AbortSignal` as a third argument, so a handler can pass it on
  and no request outlives its arm. `capabilities`, `run`, `explore` and
  `reproduce` take a `signal`, which also ends a discovery that waits for its
  agent.
- **A refusal that follows the other two.** `reproduce` refuses a definition
  with a recorded script before discovery builds an agent, which could
  otherwise open a live client.
- **Parallel tool calls.** The calls of one answer that start together run as
  one gather when the agent wires both its model and its tools
  ([ADR 0067](0067-parallel-tool-calls.md#amendment-the-typescript-harness-89)).
- **Parallel and resumed searches** follow
  [ADR 0074](0074-parallel-and-resumed-searches.md), with the messages of the
  Python harness. `parallel` above 1 refuses the whole search when a factory
  returns an object that an earlier arm had. `resume` needs the harness's
  `workload`, and the same workload, prompt, manifest and SDK as the saved
  search.
- **A handler that did no work.** JavaScript awaits any value, so `send` may be
  synchronous. A generator is refused as the host's defect, as in Python
  ([ADR 0076](0076-synchronous-python-agents.md)): it runs nothing until
  someone consumes it, and the arm would be judged without a request.
- **The host.** `runHost(factory, { variants })` has the commands, options,
  exit codes and messages of the other hosts and returns the exit code. It
  never ends the process, and it loads nothing by name. The argument grammar
  moved from the command line into a module that both import
  ([ADR 0046](0046-one-command-line.md)). The shared cases of
  `conformance/host.json` run in the three suites, and one of them now holds
  the whole capability report. `perturb init --agent` writes such a program
  ([ADR 0057](0057-host-command-line.md#amendment-the-typescript-scaffold-89)).
- **Reference application A.** The Node.js copy runs its own tool loop on the
  official OpenAI SDK, one call after another, and a tool parses its arguments
  itself. An agent framework would have been another application: the OpenAI
  Agents SDK refuses a garbled call before any tool code runs, while Agent
  Framework in Python and C# reports it as a failed call of the tool, so the
  records could not be equal. The application does not import Perturb.
- **The comparison.** Each language's tests print the summaries in
  `reference/support/expected`. `conformance/adapters.py` now also requires the
  three languages' folders of every search to hold the same files, byte for
  byte, apart from the manifest and the `gather` flag, which only Python's
  concurrent tool calls set. The three command lines then verify and compare
  the searches of all three writers.

## Consequences

- The searches of the naive, guarded and enforced policies have 178, 197 and
  197 candidates and 22, 4 and 0 findings in all three languages. The 35 files
  that each language writes are the same, with the exceptions above. Each
  candidate, call, exposure and verdict is thus held, not only the text.
- Host and agent code share one process. A JavaScript host that leaves a
  handle open keeps the process alive after a cancelled command, because
  `runHost` returns instead of exiting.
- The package gains one entry point, `perturb-agents/host`, and 29 names.
  Nothing existing changed.
- `conformance/mutations.py` holds the rules with the list
  `HARNESS_TYPESCRIPT` and, for the reference application, with
  `REFERENCE_TYPESCRIPT`, the same seven controls as in the other languages.

## Limits

- A raw function under the name of a registered tool is detected only as the
  [amendment](#amendment-a-function-that-the-harness-did-not-wire-89) says.
  `assertWiredTools` ([ADR 0077](0077-typescript-tools.md)) inside the
  `instrument` option checks the map that an agent holds.
- An agent that reaches its model without `wireModel` is not checked. The
  capability report then says that the model is not wired.
- MCP and A2A seams are not wired by the harness, as in the other runtimes.

## Amendment: a function that the harness did not wire (#89)

The first version refused a request that offers the model an unregistered
function. It let a built-in tool pass that the agent's host runs, such as a
local shell, and it could not see an agent that ran an unwired function under
the name of a wired one.

- **Built-in tools.** `wireModel` reads every tool a request offers. One that
  the agent's host runs goes by its type: `apply_patch`, `computer`,
  `computer_use_preview`, `local_shell`, `shell` unless it runs in a container,
  and `tool_search` and `video_read` when the client runs them. A type that
  Perturb does not know is treated as one of them, because it may be the host's
  to run ([ADR 0038](0038-typescript-engine.md)). `wireTools` wires a local
  shell and an editor ([ADR 0077](0077-typescript-tools.md#amendment-tools-that-an-sdk-built-89));
  `wiring.offer([{ name: "computer" }])` states another. What the provider runs
  passes, as part of its answer.
- **Tools that the conversation adds.** Those of a `tool_search_output` or a
  `configuration_update` item are read like the request's own.
- **The definitions that `wireTools` was given.** A definition is an object, and
  its function is looked up when the tool is called. Until the agent's work in
  an arm ends, a refusal stands in its place: a call outside an operation ends
  the arm as Infrastructure Error before the tool runs. So an agent built on the
  definitions, instead of what `wireTools` returned, is found at its first call
  of any tool. A wired tool may use the function of another within its own call.
  Afterwards the definitions are as they were. A frozen one cannot be watched.
- **Another copy of a write's function.** JavaScript cannot intercept a call of
  a function that someone holds. A write leaves a trace, though: an answer asks
  for it, its commit probe then reads another value, and the arm recorded
  nothing in between, nor was it running a tool that could explain the change.
  The harness looks for that before each request to the model and when the
  agent's work ends, and ends the arm. For this it reads the probe once more for
  each answer that asks for a write.
- **What stays unseen.** A read or an opaque call through another copy of its
  function leaves no trace, nor does a write while the arm recorded something
  else. A call that was answered and never ran is no proof, because frameworks
  do that too: for invalid arguments, a rejected approval or a call they have
  answered before. An arm must not fail for it.
- **The other languages have no counterpart.** An adapter that owns the tool
  loop, Agent Framework's middleware or `wiring.Chat`, sees every call and needs
  none. Python's `wire_tools` and C#'s `wiring.Tool` do not see a raw function
  either.

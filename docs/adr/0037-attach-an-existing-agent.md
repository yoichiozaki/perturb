# 0037 - Attach Perturb to an existing agent

**Accepted.** Both SDKs gain a harness that attaches Perturb to an agent that
production code builds, states business rules over the agent's environment,
explores faults and reports grouped findings that reproduce as regression
tests. It is built on the existing engine, exploration and definitions; no
rule of the contract changes, and every definition it writes is a
`perturb.dev/v1` definition, which `reproduce` runs again as a regression test.

## Context

Perturb proves effects with a ledger, but every earlier sample wrote its agent
for Perturb: the tools called `session.write`, the scenario named every
operation and the checks were written in the definition language. A team with
an agent already in production has none of that. It has a factory that builds
the agent from a model client and a set of tools, a host that sends one
request, and business rules that it can state only about its own system of
record ("a request changes the plan at most once"). The adoption measure was
the code a team writes before the first useful finding, and how quickly it
can read that finding.

## Decision

- **A factory, not an instance.** `attach(agent, environment=..., send=...)`
  in Python and `Harness.Attach(agent, environment, send, options)` in C#
  take the factory that production uses, called as `agent(environment,
  wiring)`, a function that builds a fresh environment, and the host's
  request handler. Every arm builds its own environment and agent, so no state
  leaks between control and treatment. A factory that returns an agent or an
  environment the harness has already seen ends the arm as Infrastructure
  Error; one whose identity the harness cannot follow is refused before any
  arm (ADR 0047).
- **Rules measure the environment.** `invariant(text, measure)` must hold in
  every arm; `goal(text, measure)` must hold in every control and judges no
  treatment, so an agent that stops safely under a fault is not penalized.
  A measure returns a boolean, or with `at_most`/`at_least` a count, read from
  the environment and never from the agent's answer; `None` makes the arm
  Inconclusive. Invariants become the definition's checks; goals become host
  evaluators named `goal.<id>` that judge only controls, so a definition that
  a finding writes runs again only under a harness that states the same goals
  (amended by [ADR 0047](0047-reproduce-what-is-stated.md): the same rules,
  each judged alike).
- **Classification order.** A tool is a `write` when it has a commit probe, a
  `read` when it is named in `reads` or has a stale fixture, a `call` when it
  is named in `calls`, a `read` when its framework metadata says it only
  reads, and otherwise an opaque `call`. A tool that may write without a probe
  stays opaque, and the capability report lists it as a gap.
  `capabilities()` builds one environment and agent outside any arm and
  reports the tools, how each was registered, the faults that can reach each
  and the gaps.
- **A staged search** (replaced by one search per request or case,
  [ADR 0056](0056-harness-cases.md)). `explore(prompt, budget, depth)` ran two core
  explorations. The first tries every fault alone, at depth 1, at every
  operation, including the kinds a seam such as the model adds. The second
  spends the budget that is left on tool faults combined up to `depth`, while
  the seams pass through unfaulted. Without seams, or at depth 1, one stage
  does both. A fault set is reported once across stages, and findings that
  break the same rules after a fault at the same operation, handled or not,
  form one group. The summary says a group may still have more than one cause.
- **Wiring.** The core `Wiring` offers tools, declares seams and tells an
  adapter whether an operation is faulted in this arm; it is not faulted while
  the harness discovers the agent (or, before ADR 0056, in a stage that left a
  seam out), and the adapter then passes the dependency through. Adapters wrap the model and
  the tools:
  - Python: `wire_model(wiring, transport)` in `perturb.adapters.transport`
    and `wire_tools(wiring, functions)` in `perturb.adapters.tools`. Python
    has no extension methods, and the core does not import adapters
    (`conformance/fitness.py`), so they are functions. The Agent Framework
    driver, `perturb.adapters.agent_framework.attach`, reads the agent's
    function tools from `default_options` and adds its middleware after the
    factory returns, through the core's `instrument` hook.
  - C#: `wiring.Model(handler)` in `Perturb.Adapters` and
    `wiring.Chat(client)` in `Perturb.Extensions.AI`, inside the factory, plus
    the core `wiring.Tool(name, call)` for an agent that invokes its tools
    itself. `Chat` returns a `FunctionInvokingChatClient` subclass, because
    Agent Framework's `ChatClientAgent` keeps a client that already invokes
    functions instead of adding its own, and so the same wiring serves any
    Microsoft.Extensions.AI pipeline. The C# core has no `instrument` hook.
- **Discovery.** Python reads the tools without a request. In C# the tools are
  known only from the options of the first model request, so the harness runs
  one request while discovering: the chat client reads `options.Tools` and
  throws before the request reaches the model, and the harness catches it. A
  tool that appears after discovery is not registered, and invoking it ends the
  arm as Infrastructure Error.
- **A scripted model.** `ScriptedModel`, in both SDKs, answers Chat
  Completions and Responses requests from a script over the conversation, so
  reference applications and tests run offline through the real client SDKs.
  A tool result that is a JSON string literal reaches the script decoded,
  because Microsoft.Extensions.AI serializes a string result to JSON while
  Python's Agent Framework sends it raw.
- **Reference application A.** `reference/support` holds the same telecom
  support agent in both languages, with three policies (naive, guarded,
  enforced). The application imports nothing from Perturb; the tests attach
  it. Both languages compare the exploration summary of each policy, byte for
  byte, with `reference/support/expected/*.txt`.

## Consequences

- A host must filter retries on its caller's cancellation, not on the
  exception type. A C# injected timeout is a `TaskCanceledException` whose
  inner exception is a `TimeoutException`, and a host that excluded every
  `OperationCanceledException` never retried it while Python's did; the
  goldens found it.
- `Perturb.Extensions.AI` references `Microsoft.Extensions.Logging.Abstractions`,
  a dependency of Microsoft.Extensions.AI itself, because the only constructor
  of `FunctionInvokingChatClient` takes an `ILoggerFactory`. `dotnet/Api`
  allows that assembly; the package still references Microsoft.Extensions.AI
  alone.
- The API snapshot only adds members.
- On reference application A, the naive policy has 17 findings in 4 groups
  (55 candidates in the first stage and 94 in the second), the guarded policy
  3 in 1 group, and the enforced policy none, identically in both languages.
  The C# reference tests take about 4 s and the Python ones about 37 s.
- `conformance/mutations.py` adds 6 Python controls on the harness, 4 adapter
  controls with the selector `harness`, 7 C# controls on the harness and the
  scripted model, and 4 controls on the chat and model wiring in
  `CHAT_DOTNET`. All are caught.
- `conformance/adapters.py` type-checks and tests the Python reference, and
  restores, checks the format of and tests the C# reference.

## Limits

- The harness wires the model and function tools. MCP and A2A seams, an
  agent's own retries around the model, and multi-agent hosts are not wired
  yet; such a dependency runs unobserved, or ends the arm as Infrastructure
  Error if it reaches a tool that was not offered.
- C# discovery runs the host up to its first model request, so work the host
  does before that request also runs once outside any arm.
- A goal judges controls only. A rule about what a treatment must still
  achieve is an invariant.
- Grouping is a reading aid, not a diagnosis: two findings in one group may
  have different causes.

## Amendment: a request gets an answer (#49)

The harness first noted a request handler's own exception as `agent_error`
and judged only the environment, so an agent that crashed after a fault, or a
framework that gave up on a failed model call, passed. A crash is now a
finding by default: the harness marks `answered` when `send` returns, every
definition it writes requires that mark, and a failed `require` reads as "The
request gets an answer" with "the request handler raised" and the exception's
type. The rule is
a check of the definition rather than a host evaluator, so the CLI and any
reader recompute it from the record. `answers=False` (`Answers = false`)
drops the check for a handler that raises by design; the exception then stays
a note, as before. A search whose control fails names the broken rules, the
last eight steps and the exception with its message, which the summary alone
shows: exception text can hold customer data, so records never contain it.
`Exploration.baseline` keeps the definition's rows in memory for that, in all
three runtimes. Through Agent Framework and Microsoft.Extensions.AI an
exploration now also reports the model faults that end a request in the
framework's exception, a group of its own after the tool findings. Reference
application A's summaries do not change, because its host catches the
provider's errors.

[ADR 0050](0050-what-a-record-and-a-summary-keep.md) narrows the failed
control's line: a summary prints an exception's message only when the core
wrote it, and names the host's exception by its type, since a test log or a CI
system keeps what a summary prints. `Exploration.baseline` still holds the
exception.

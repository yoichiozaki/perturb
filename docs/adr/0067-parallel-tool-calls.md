# 0067 - Parallel tool calls run as a gather

**Accepted.** An adapter runs the tool calls that a framework runs at once
for one model answer through its port, `port.member(turn, index, count, work)`
(`Port.MemberAsync` in C#), and they run as one gather whose order Perturb
fixes and a `defer` can change
([#83](https://github.com/yoichiozaki/perturb/issues/83)). Definitions,
records and readers are unchanged.

## Context

- "The model asked to hold the last unit for two orders in one answer, and
  both holds went through." Frameworks run the tool calls of one answer at
  once: Agent Framework in Python starts each in a task of its own and
  gathers them unless `allow_concurrent_invocation` is off, and
  Microsoft.Extensions.AI's `FunctionInvokingChatClient` starts them together
  when `AllowConcurrentInvocation` is on (it is off by default).
- The adapters routed each call as an ordinary operation. The calls went in
  the order they arrived, recorded no `gather`, and a search never offered a
  `defer` between them, so a race between two calls of one answer could not
  be found. The known limitations said so and told hosts to run the calls
  through a gather themselves.
- `session.gather` takes the work as functions in one place. An adapter sees
  each call on its own, from the framework's tool loop, in a task the
  framework started.

## Decision

- **The port.** `port.member(turn, index, count, work)` runs `work`, the
  adapter's call of tool call `index` of the `count` that the model asked for
  in its answer `turn`. `turn` numbers the answers the port sees, from 0;
  `index` is the call's place among the calls of the answer that the adapter
  routes, from 0. The first call to arrive opens the answer's batch. The
  batch starts when `count` calls have arrived, or when no call arrived for a
  quiet period; a call that never arrives is left out. Two or more calls that
  arrived run `work` as the members of one gather, in index order, under the
  rules of `session.gather` (R-GATHER-1 to R-GATHER-4), and their calls
  record `gather`. A call alone, a call that arrives after its batch started,
  a call with `count` 1 and a call made inside a gather member run `work` as
  an ordinary call.
- **A callback.** The port sets the gather membership around `work`. A C#
  `AsyncLocal` set inside an awaited method does not flow back to its caller,
  so a method that only joined the batch could not put the caller's next
  operation in the gather. The three runtimes take the same shape.
- **The quiet period.** Two turns of the event loop in Python, two macrotask
  turns (`setImmediate`) in TypeScript, and 100 ms of real time in C#, where
  thread-pool continuations race with calls that arrive synchronously. The
  adapters pass exact counts, so the quiet period matters only for a call
  that never comes, such as the next call of a client that runs an answer's
  calls one after another: each then runs alone.
- **Defects.** A `turn` outside 0 to 2,147,483,647, a `count` outside 1 to
  256, an `index` outside 0 to `count` − 1, a value that is not an integer
  (Python and TypeScript), a `count` that differs from the one the batch
  opened with, and an index that arrives twice end the arm as Infrastructure
  Error. A call cancelled while it waits leaves the batch, and an empty batch
  is dropped; a member cancelled after the start gives up its place, so the
  others go on. TypeScript cannot cancel a promise, so its `member` takes
  `{ signal }`: a call that still waits leaves with the signal's reason, and
  after the start the work ends itself and its place is given up when it
  settles. A value that is not an integer is a `TypeError` in Python and
  TypeScript; JavaScript cannot tell `1.0` from `1`. C# takes `int`s and raises
  the range defects as `ArgumentException`, and `MemberAsync` takes the
  request's `CancellationToken`.
- **Agent Framework (Python).** `PerturbMiddleware.answers` is a chat
  middleware that `attach` adds beside the function middleware. After each
  model response, or on the final response of a stream, it numbers the answer
  and places, by call id, each call that the framework will run: a function
  call the client runs itself that names a function tool of the request
  without required approval or `declaration_only`. The function middleware
  runs a placed call through `port.member`. A client whose
  `allow_concurrent_invocation` is off starts each call once the previous one
  has finished, so each runs alone.
- **Microsoft.Extensions.AI (C#).** A new overload `wiring.Chat(inner,
  configure)` takes an `Action<FunctionInvokingChatClient>` that sets the tool loop's
  options, such as `AllowConcurrentInvocation`. With it on, `PerturbChat`
  runs each call through `MemberAsync`, with the loop's `Iteration` as the
  turn and the call's place among the response's calls that the loop
  invokes (those that name an `AIFunction` of the request) as index and
  count. A recording client under the loop keeps each response's calls and
  finds them by object identity, because with the Responses API the loop
  clears its history and a function invocation sees none of the answer. With
  `AllowConcurrentInvocation` off, the calls run one after another as before.
  `PerturbTools` and Python's `tools.py`, which wrap tools without a tool
  loop, stay unordered.
- **Capabilities.** An adapter that groups an answer's calls reports it with
  `wiring.gather()` / `wiring.Gather()`, and `capabilities()` gains the row
  "Reordered parallel tool calls (defer)": supported when the framework runs
  an answer's tool calls at once, "unordered" for an adapter that does not
  group them, or no tools.
- **The scripted model.** A script step may be several tool calls, which the
  scripted model returns in one answer (`call_N` ids in order; on Responses,
  one `function_call` item each).
- **The exit test.** The built-in target `parallel` (`stock` read, `hold`
  write) and [`experiments/parallel/hold.json`](../../experiments/parallel/hold.json):
  the model asks in one answer to hold the last unit for two orders, and each
  call reads the stock and then holds. With `defer` on the first hold, the
  second call reads the unit too; the broken ledger posts both holds
  (`permits` and `max short 0` fail, exit 1) and the fixed ledger refuses the
  deferred hold (exit 0). A depth-1 search finds only that `defer`. The negative
  control is a framework that runs the calls one after another: each call
  then has a count of 1, no `defer` is offered, and the broken ledger passes.

## Consequences

- Through Agent Framework, parallel tool calls now record `gather`, in `v1`
  records too, and a `defer` rule on them acts where it used to be
  `ineffective`. A tool of such a batch that starts a gather, or runs two
  operations at once, now ends the arm as Infrastructure Error, as a gather
  member that does so always has.
- A client that runs calls one after another pays two event-loop turns per
  call in Python and nothing in C#, where the adapter does not group them.
- The record format does not change, so the readers accept these records
  without a new rule. An engine could still write an applied `defer` at a
  call without `gather`: in a gather of one member, the deferral let a
  spawned task's call go first.
  [#106](https://github.com/yoichiozaki/perturb/issues/106) closed that gap
  for gathers of either kind: a deferral now waits only while another member
  of its gather is unfinished, and the readers refuse an applied `defer` at a
  call without `gather`.
- Python's scaffolds on other frameworks (OpenAI Agents SDK, LangGraph) do not
  group calls: their capabilities say "unordered".

## Amendment: the TypeScript harness (#89)

The attach harness for Node.js
([ADR 0087](0087-typescript-attach-harness.md)) groups the calls too
([#89](https://github.com/yoichiozaki/perturb/issues/89)). A JavaScript
framework has no middleware between an answer and its tools, so two seams share
the work: `wireModel` reads the answer, and `wireTools` runs its calls.

- **Reading the answer.** `wireModel` reads each Chat Completions or Responses
  answer, JSON or streamed, as the agent reads it, and gives each call of a
  tool that `wireTools` wired its turn, index and count. It does so before the
  agent gets the end of a JSON body, or the event that completes a stream,
  because a client may run the tools before the stream ends. The body keeps its
  pace and its errors, so a `cut` still acts when the agent reads up to it
  ([ADR 0072](0072-a-cut-the-client-never-read.md)). Any other response is
  handed on itself. A call that its framework starts before the answer is
  complete runs as an ordinary one.
- **Finding the call.** The Vercel AI SDK, the OpenAI Agents SDK and LangChain
  each pass the id of the model's call to the tool, in a place of its own. A
  team's own tool loop may pass none. Then the call is the one that asks for
  this tool with this input, parsed or as the model wrote it, in the latest
  answer that has one. A call whose id no answer holds runs as an ordinary one.
- **Capabilities.** The row says "supported" when both seams are wired. An
  agent with only one of them stays "unordered".
- **No new refusal.** A tool wired by `wireTools` is one operation, and the
  engine refuses an operation inside another, grouped or not. Grouping
  therefore ends no arm of such an agent that passed before.

The exit test is the release and hold case of the other two languages, on the
OpenAI Agents SDK, on the Vercel AI SDK and on LangGraph's `ToolNode`, over both
APIs, streamed or not: the search finds `defer on release #1`. The negative control is a loop that runs the
calls one after another, as the Vercel AI SDK also does with
`toolCallConcurrency: 1`. Its control records no `gather` and its search offers
no `defer`.
Reference application A has such a loop, and its 35 files did not change.

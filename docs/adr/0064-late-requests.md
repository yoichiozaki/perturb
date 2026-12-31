# 0064 - Late requests

**Accepted.** In `perturb.dev/v3alpha1` a built-in kind `late` ends a write's
call with a timeout while the engine keeps its request, which completes later,
as the call it belongs to
([#80](https://github.com/yoichiozaki/perturb/issues/80)). `perturb.dev/v1`
and the `perturb.dev/v2` semantic records are unchanged.

## Context

- "The payment call timed out, my agent read the status, saw nothing, and paid
  again. Then the first payment went through." The usual fix for a lost reply
  is to read the status before retrying. `response_loss` drops the reply after
  the write committed, so the status read sees the commit and that fix passes.
  Nothing could express a request that commits after the agent read the
  status, which is where the fix fails.
- A `defer` reorders calls that are in flight together inside a gather. A late
  request is not in flight from the agent's view: its call already ended with
  a timeout, and later calls of the same agent run before it commits.

## Decision

- **The kind.** `late` acts on writes, in the dispatch phase, and only in
  `v3alpha1`. It takes the usual filters and either `calls` (1..256, default
  1) or `ms` (1..86400000), not both, and no `value`. `ms` needs `domains`,
  because only a definition with domains runs on the virtual clock. The
  canonical fault keeps `calls` last: `operation`, `kind`, `agent`, `after`,
  `invocation`, `chance`, `start`, `end`, `limit`, `ms`, `value`, `domain`,
  `until`, `calls`; a `late` fault without `ms` always states `calls`. A
  `late` and a `replace` rule on one operation are refused, as a
  `response_loss` and a `replace` rule are. `late` is exempt from the check
  that `ms` is below `deadline_ms`: its time is when the request completes,
  not how long the agent waits.
- **The call.** The injection is recorded with `stop` true and `exposure`
  `ineffective`. The engine keeps the action, waits as `defer` would for its
  gather, and raises the timeout signal: the agent receives exactly what a
  `timeout` gives it (`Injected.kind`/`Kind` is `timeout`), and so do the
  adapters, which already map a timeout. The issue said the agent gets a
  signal named `late`; a kind it can tell apart from a timeout would let an
  agent behave in a way it cannot in production.
- **Completion.** A held request completes once, under the operation lock,
  with `session.attempt` set to its call:
  - just before the arm admits the `calls`-th call after it, counting every
    call admitted after the injection, including the calls admitted while it
    waited for its gather;
  - for `ms`, at the first admission (or settle) at which the clock has
    reached the injection's time plus `ms`;
  - or in `session.settle()` / `trial.SettleAsync()` / `session.settle()`,
    which completes everything still held.

  Several requests due at one admission complete in the order their calls
  were admitted. At one admission the order is: due completions, then the
  outage transitions of the call's window, then the call. The issue put the
  transitions first; completing first keeps the readers' rule that the
  transitions immediately precede their call.
- **The record.** A completion writes `{"kind": "complete", "name": O,
  "agent": A, "rule": j, "call": c}` and then, as the receipt says, `commit`
  or `unknown` for c, or nothing. The injection becomes `applied` when the
  completion is recorded. A receipt's error reaches nobody: the agent saw its
  timeout long ago. An action that raises, or a receipt that is not one, is a
  host defect, and the arm ends as Infrastructure Error, because the record
  could not show what the request did. A cancellation during a completion
  ends the arm as Infrastructure Error too.
- **Settle.** The host calls it when the agent has finished and before it
  measures; the harness calls it between `send` and the measures, and every
  built-in target that injects `late` calls it. It is strict in every arm:
  calling it inside an operation, from a gather member or a spawned task, or
  while such a task can run, is a host defect, even when nothing is held. A
  stop or a deadline drops what is still held and never fakes a completion.
- **Unexposed.** A request that never completed leaves its injection
  `ineffective`, so the rule is `unexposed-N` and the arm is Not Exercised
  unless a check failed. `explain` adds "; call settle() before measuring" to
  the unexposed rule of a `late` fault, byte for byte in the three CLIs.
- **Readers.** A `complete` is a `v3alpha1` event with `call` and `rule`
  (1..16), refused in a control. It names a call that a `late` injection of
  that rule ended, with the same operation and agent, at most once, in the
  order the calls were admitted. The completion's `commit` or `unknown` must
  follow it at once. A call admitted while a held request was due, by `calls`
  or by its time, is refused. A `late` injection is `applied` exactly when its
  request
  completed. Facts may name the completing call while it runs.
- **What readers cannot tell.** A group of completions followed by a call is
  either the due set or a settle that completed everything; any other group
  must complete everything held. The readers accept both, so they never
  refuse what a runtime wrote. A row that ended early (aborted, deadline,
  infrastructure or exhausted) is not checked for what it still held.
- **The search.** `explore` places a `late` rule only when the definition
  names one, with its `calls` or `ms`, at each call of its write that
  committed in every arm, like `response_loss`. The issue asked to try it on
  every committed write of every definition; doing so would change every
  `v3alpha1` search's candidates and every golden exploration, and
  [ADR 0061](0061-failures-that-last-in-the-search.md) set the same
  precedent for failures that last. The harness's searches add no `late`.
- **Wire adapters deferred.** The issue's slice 2, completing a held request
  through the MCP and A2A wire adapters after their client closed, is not
  shipped. Those adapters present a `late` injection as a timeout like every
  adapter, but the held request is the adapter's own action. The kill
  criterion allowed shipping slice 1 (core, tool adapters and harness) alone;
  [#105](https://github.com/yoichiozaki/perturb/issues/105) tracks the wire;
  the amendment below ships it.

## Consequences

- The built-in target `late-refund` (`status` read, `issue_refund` write) and
  [`experiments/late/refund.json`](../../experiments/late/refund.json) are the
  exit test. `late` on `issue_refund` with `calls: 2` holds the first refund;
  the agent reads the status (call 4), which says "missing"; the held refund
  completes just before the retry (call 7) and commits as call 1. The broken
  agent sends a new key with each attempt, so the retry posts a second refund
  and `max refunds 1` fails (exit 1). The fixed agent sends the order as its
  key and posts once (exit 0).
  [`refund-loss.json`](../../experiments/late/refund-loss.json), the same
  definition with `response_loss`, passes both: the status read sees the
  commit. The issue's "second commit naming call 1" holds in the vector run
  `settled`, where the request completes in `settle()`; in the exit test the
  completion comes first.
- A depth-1 search of the broken agent tries `fail`, `timeout`,
  `response_loss` and `late` on the refund and finds only `late`; the fixed
  agent passes all four.
- Shared vectors in [`conformance/late.json`](../../conformance/late.json)
  hold 13 refused definitions, one that cannot run (`late` on a read), 14
  runs (a request due at a call, one settled, one never settled, the same
  key, an unknown receipt, two due at one call, timed requests at and before
  their time, a due completion before an outage begins at the same call,
  facts that name the completing call, a settle inside an operation, two and
  three requests held at once and settled together, and one held request
  left unfinished after another completes) and 19 forged records that every
  reader refuses. Each of the last five forgeries is refused by one reader
  rule alone, so removing any of those rules lets a forgery through.
- `Session.settle` / `Trial.SettleAsync` / `Session.settle` are new public
  API. Records gain one event kind; `v3alpha1` is not frozen until
  2.0.0-rc.1, where `late`, `calls` and `complete` freeze.

## Amendment: late requests over the wire adapters (#105)

The MCP and A2A wire adapters now complete a request that a `late` injection
held, in all three runtimes. The adapter answers the client as a timeout as
before; when the held action runs, after the client's call ended, it sends the
request itself.

### Decisions

- **A copy, not the original.** The held request goes as a copy through the
  adapter's inner transport, without the client's signal or cancellation. The
  copy keeps the method, URL, HTTP version and body bytes. It drops the fields
  that belong to one connection (`Connection`, `Content-Length`,
  `Keep-Alive`, `Proxy-Authenticate`, `Proxy-Authorization`,
  `Proxy-Connection`, `TE`, `Trailer`, `Transfer-Encoding`, `Upgrade`) and
  every field that the request's `Connection` field names. Its answer is read
  whole (a stream to its end) and received by nobody; C# disposes it. Before
  this change, Python already re-sent the original request, hop fields
  included; C# failed because the client had disposed its request; TypeScript
  failed when the client had aborted the request's signal (for example after
  `client.close()`).
- **When the copy is taken.** C# takes its snapshot before the write enters the
  port, while the client's exchange is open, because the client may dispose
  the request at any time after. The body is already buffered for the
  adapter's own read, so the snapshot adds no read. Python builds the copy
  when the held action runs, from the request whose body it already read;
  TypeScript from the fields and body it read when the request arrived.
- **A lost session stays lost.** A copy that names an MCP session that
  `session_lost` ended is answered 404 without being sent, as every later
  request in that session is. The issue proposed reading a 404 as an unknown
  receipt; instead the write's commit probe decides, as for every wire write,
  so a 404 that the server answered after committing still counts as a commit.
- **The negative control is `timeout`.** The issue named `response_loss`. On
  the reference hosts `response_loss` already fails the broken agent (the
  acknowledgement is lost after the commit, and it retries with a new key), so
  it cannot separate the two agents. With `timeout` nothing reaches the
  server, and both agents refund once.
- **Where the exit test runs.** The built-in targets never cross a wire
  adapter, so a `verify_*` case in `compare.py` cannot exercise this path. The
  exit test runs on the four reference hosts that use a wire adapter (MCP wire
  and A2A, Python and .NET), and the TypeScript suite drives the official MCP
  and A2A JavaScript SDKs.
- **Nothing is faked on a client that closes.** Agent Framework Python's MCP
  client ends its streamable HTTP session on any transport error, already
  recorded as `CLOSES` in `conformance/adapters.py`. On that host every later
  tool call fails locally, so only the held refund reaches the server: the
  broken agent passes the late experiment, and the control fails its
  `min refunds 1` check. The gate checks that host with `closed()` instead of
  requiring its records to match.

### Evidence

- Shared vectors: [`mcp-wire.json`](../../conformance/mcp-wire.json) cases 69
  and 70 and [`a2a-wire.json`](../../conformance/a2a-wire.json) cases 71 and 72.
  They check the refunds the server took, the fields it received and the
  events. Before the change Python failed 3 of them (hop fields, and the lost
  session's events), C# 3 (no commit) and TypeScript 4 (`AbortError`); after
  it, all pass in every runtime.
- Host exit test:
  [`late-refund.json`](../../integrations/agents/late-refund.json) and its
  control
  [`late-refund-control.json`](../../integrations/agents/late-refund-control.json).
  On Agent Framework A2A (Python and .NET) and MCP wire (.NET), the broken
  agent exits 1 with two refunds and the fixed one exits 0; the control
  passes both. Their records are identical across hosts and model APIs.
  Before the change, both .NET hosts recorded a `complete` without a commit,
  and the broken agent refunded once.
- `conformance/adapters.py` checks, in `completed()`, that the late records
  are identical on every wire host but the closing one, that each late
  treatment has exactly one `complete` and it committed, that the control has
  none, and that the comparison on the reference host is "improved".
- TypeScript drives the official MCP SDK's client and server (a late refund
  that completes at the next call, one completed by `settle()` after
  `client.close()`, and the timeout control) and the official A2A JavaScript
  client against the SDK's `DefaultRequestHandler`.
- Mutation controls in all three runtimes remove the copy, the hop and
  `Connection` drops, the token trimming and the lost-session 404; each fails
  the wire vectors.

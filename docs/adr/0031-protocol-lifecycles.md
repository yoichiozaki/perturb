# 0031 - Protocol lifecycles

**Accepted for slice A.** The A2A wire adapters gain a second custom kind,
`task_failed_after_commit`: the remote agent runs the message, so a write
commits, and the answer the client receives says the agent failed the task.
Definitions, records, `explore.json` and the other adapters keep their shape
([#39](https://github.com/yoichiozaki/perturb/issues/39), slice A;
[ADR 0020](0020-road-to-2.md), theme 8). Later slices of #39, the A2A task
methods, MCP session eviction and streamed argument rewrites, will extend this
record.

## Context

`task_failed` ([ADR 0017](0017-faults-on-a2a-traffic.md)) answers a failed
task without sending the message, so the ledger stays empty and an agent that
retries a failed delegation costs nothing. The dangerous case is the A2A form
of a lost reply: the payments agent refunds, then reports the task as failed,
and the orchestrator has to find out whether the refund went through before
it asks again. Only a host's own custom kind could express it, and only by
calling the remote agent itself.

## Decision

- **A response-phase kind.** `task_failed_after_commit` is enabled by the same
  `perturb.adapters.a2a.INTERVENTIONS` / `A2AWireHandler.Faults` and declared
  `response` with `phased` / `FaultPhases.Phased`, because it changes what
  comes back. Its handler marks the message in flight with its attempt and rule
  and continues, so the message is sent, the remote agent runs it, and a
  write's commit probe sees the commit: the record shows `call`, `inject`,
  `commit`, as for MCP `session_lost`. On any call that does not pass through
  an A2A adapter it ends the arm as Infrastructure Error.
- **The agent's own task.** When the agent's answer is a JSON-RPC result, the
  adapter replaces it with a task in `TASK_STATE_FAILED` whose status message
  says `Perturb injected task_failed_after_commit` and whose history holds the
  message: the shape of `task_failed`, but with the task and context ids of
  the agent's answer (from `task.id`, or `taskId` of a `message`,
  `statusUpdate` or `artifactUpdate`, and `contextId`, the first that each
  result names), so a client that asks the agent about the task asks about the
  one it ran. Without them it uses the message's ids, else new ones. A
  streaming message gets a stream of one event, as for `task_failed`.
- **Applied only when it replaced a result.** The adapter reports the effect
  applied when it replaced a 200 response whose JSON body has a `result` and
  no `error`, or whose event stream has at least one event, each with a
  `result` and no `error`. It reports it ineffective, and returns the agent's
  answer unchanged, when the message was not sent (a later `replace` answered
  it), the agent answered anything else (an HTTP error, a JSON-RPC error, an
  empty or failing stream), or a later rule or the exchange ended the call
  (`fail`, `response_loss`, a transport error). A stop or a cancellation
  leaves it unknown. Both adapters read an event stream the same way: lines
  end with CR, LF or CRLF, a blank line ends an event, `data` lines join with
  LF, and an unterminated last event is dropped, as a client drops it; one
  leading byte-order mark is dropped, and JSON's non-standard constants are
  refused.
- **Read alike.** Each SDK's JSON reader has its own limits, so the adapters
  state the ones that decide. An id counts only if it is a non-empty string of
  Unicode text; one with a lone surrogate is skipped. No number decides
  anything, so Python reads integers of any length, as .NET does. When a
  property repeats, its last value counts, as both readers keep it. A request
  or answer nested more than 64 arrays and objects deep, counting the
  outermost, is not read: a failed task's history holds the message two
  levels deeper than the request does, and at 64 both SDKs parse and write
  every echo with their defaults (.NET's message parser stops at 64 and its
  writer at 1000, and Python 3.11's recursion limit is 1000). A
  message request that both SDKs could not write back in an
  answer ends the arm as Infrastructure Error, like a 0.3 message or a batch:
  one with a lone surrogate in any string or property name, which .NET cannot
  write, or with an integer of more than 4300 digits or a number beyond the
  largest double, which Python cannot (both runtimes round to the same
  double). Python reads a request's bytes as .NET does: UTF-8 without a
  byte-order mark, a byte that is not UTF-8 standing for a lone surrogate,
  and without NaN or Infinity; any other body passes
  unobserved, as does a request whose method is not Unicode text.
- **Offered to exploration.** Like `task_failed`, it is offered on every
  message through the adapters, so a search on an A2A host tries it at every
  delegated call.

## Consequences

- The exit test: `task-failed-after-commit.json` fails the first refund after
  it commits. Through Agent Framework .NET the model reads the failure; the
  broken variant refunds again and fails, and the guarded and fixed variants
  read `refund_status`, which says `refunded`, and reply. Agent Framework
  Python hands the model its own request again, as it does for `task_failed`,
  so the model reads the refund as done, which it is, and every variant
  passes. `task-failed.json`, which never sends the message, is the negative
  control: there `refund_status` says `none`.
- Exploring `safety.json` on the A2A hosts tries 30 single faults, and the
  broken .NET A2A host finds `task_failed_after_commit` on `issue_refund` #1.
- `conformance/a2a-wire.json` gains 25 requests, 39 in all.
  - Three show the kind: a write applied, a streaming message that takes the
    agent's ids, and a JSON-RPC error that leaves the effect ineffective.
  - Six pin how answers are read: lone-surrogate ids in a body and in a stream,
    an integer of 5,000 digits, 64 and 65 levels deep, and a repeated property.
  - Sixteen pin how requests are read:
    - lone surrogates in a string and in a property name;
    - a byte that is not UTF-8, and a surrogate encoded in UTF-8;
    - a byte-order mark;
    - 64 and 65 levels deep, with `fail`;
    - a message echoed by `task_failed` and by `task_failed_after_commit` from
      a request 64 deep, so a 66-deep answer, and one 65 deep that is not read;
    - NaN, and a method that is not Unicode text;
    - integers of 4300 and 4301 digits;
    - the largest double, and the next number up.
  - New optional fields: `apiVersion`, `remote`, `answer`, `verbatim`, `body`,
    `rpcError`, `exposures` and `issues`.
  - Both suites also check the three masked placements: a later `fail`, a
    later `response_loss`, and a later `replace` on a read.

## Limits

- The task methods still pass unobserved, so a client's `GetTask` reads the
  remote agent's real state, which says completed. Slice C answers them as the
  failure says ([ADR 0033](0033-task-methods-agree.md)); `task_canceled` and
  `task_input_required` are later slices.
- Neither reference client asks about the task after a failure; the
  reconciliation in the exit test goes through the `refund_status` tool.

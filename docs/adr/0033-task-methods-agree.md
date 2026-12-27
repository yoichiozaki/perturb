# 0033 - Task methods that agree with an injected failure

**Accepted for slice C of #39.** After `task_failed` or
`task_failed_after_commit` answers that a remote agent failed a task, the A2A
wire adapters answer `GetTask`, `CancelTask` and `SubscribeToTask` about that
task themselves, as an A2A server answers about a task its agent failed.
Definitions, records, `explore.json` and the public API keep their shape
([#39](https://github.com/yoichiozaki/perturb/issues/39), slice C;
[ADR 0020](0020-road-to-2.md), theme 8; slice A is
[ADR 0031](0031-protocol-lifecycles.md)).

## Context

Both kinds change only the answer to a message. The remote agent knows the
task as it really is: completed, after `task_failed_after_commit`, or not at
all, after `task_failed`, which never sends the message. A client that then
asked the agent about the task reached it unhindered. This was measured
through `WireTransport` with the a2a-sdk 1.4.1 client and server before the
change:

- After `task_failed_after_commit`, `get_task` read `TASK_STATE_COMPLETED`.
  `subscribe` raised `Task <id> is in terminal state: TASK_STATE_COMPLETED`.
- After `task_failed`, `get_task` raised `TaskNotFoundError`.

A real failure does not contradict itself, so a client that polls the task
after a failure would have exercised a fault no agent produces. Each answer
also told the client what the fault was meant to hide.

## Decision

- **Memory per arm.** Each adapter instance belongs to one arm. It remembers
  every task that it answered as failed, keyed by the agent's endpoint (the
  same normalized URL that names the agent) and the task id. It stores the
  task after it has built the reply. In .NET the memory is a concurrent
  dictionary.
- **Which requests.** The adapter reads a POST request to a named agent with
  the reader that messages use. That reader accepts JSON at most 64 arrays and
  objects deep, with bytes read as .NET reads them and the last value of a
  repeated property counting. A request is a task request when all of the
  following hold:
  - its method is the string `GetTask`, `CancelTask` or `SubscribeToTask`, the
    task methods of protocol 1.0;
  - it has an `id`;
  - both SDKs can write it back (no lone surrogate, no integer of more than
    4300 digits, no number beyond the largest double);
  - `params.id` is a non-empty string of Unicode text.

  A `GetTask` whose `historyLength` is present and not null must state a JSON
  integer from 0 to 2^31 - 1. Otherwise the request passes to the agent.
- **What it answers.** A task request about a remembered task is not sent.
  The adapter answers it as the A2A Python SDK's server (a2a-sdk 1.4.1)
  answers about a task that its agent failed, as `application/json` with
  status 200:
  - `GetTask` gets the remembered task as its result: the same ids, status
    message and history that the client got with the failure. With
    `historyLength` 0 the result has no history; any other length keeps it,
    because the history holds exactly the one message.
  - `CancelTask` gets the JSON-RPC error -32002, `Task cannot be canceled`.
  - `SubscribeToTask` gets the JSON-RPC error -32004,
    `Task <id> is in terminal state: TASK_STATE_FAILED`. The SDK's server
    answers this as JSON, not as an event stream, and its client raises
    `UnsupportedOperationError`.

  The errors carry no `data`. The Python SDK's server adds an `ErrorInfo`
  whose metadata is empty, and its client reads nothing else from it.
- **Not invocations.** These answers record no event and change no exposure.
  They report state that the fault has already set, so no rule acts on them.
  Every other request passes as before: another task, another agent, another
  method (`ListTasks`, the push notification methods), a JSON-RPC batch, or
  protocol 0.3's `tasks/get`.
- **One reading.** The Python reader used to raise `TypeError` on a request
  whose `method` is not a string, such as a list, where .NET passed it. Both
  now pass it.
- **Repeated properties.** The review of this slice found that the SDKs read a
  property that repeats in a request differently. Python's reader keeps the
  last value and drops the others. .NET's reader keeps every repetition: its
  depth limit and its check of what can be written back see the hidden values
  too, and a node parsed from the message threw `ArgumentException` when
  `task_failed` added the task's ids. An id that repeated a property was
  written back with every repetition. Both now read the last value, in the
  place of its first, and count the hidden values toward the depth and the
  writing. Python keeps the hidden values beside the object that hides them,
  and .NET builds the echoed message and the id from their last values. An
  answer's hidden values count toward its depth in both too.

## The real SDK paths

- **Python.** The a2a-sdk 1.4.1 client (`create_client`, streaming) runs
  through `WireTransport` to a `DefaultRequestHandler` that serves the refund
  hosts' `Delegate` agent with a streaming card. A second client reaches the
  same server directly. For both kinds, `get_task` (whole and with
  `history_length=0`), `cancel_task` and `subscribe` about the fault's task
  give what the same server gives about a task that its agent rejected:
  `TASK_STATE_FAILED`, one history message, none with length 0,
  `TaskNotCancelableError: Task cannot be canceled` and
  `UnsupportedOperationError: Task <task> is in terminal state: TASK_STATE_FAILED`.
  The direct client reads `TASK_STATE_COMPLETED` and one refund after
  `task_failed_after_commit`, and `TaskNotFoundError` and no refund after
  `task_failed`. In the control arm, both clients read `TASK_STATE_COMPLETED`.
- **.NET.** `RefundAgent --test-tasks` runs the same exercise with the A2A
  1.0.0-preview4 `A2AClient` through `A2AWireHandler` to an `A2AServer`
  (A2A.AspNetCore 1.0.0-preview4) that serves the .NET host's `Delegate`. The
  client reads `Failed`, `TaskNotCancelable` and `UnsupportedOperation`, the
  state and codes that the .NET server answers about a task its agent
  rejected. The .NET server's messages differ: `Task is already in a terminal
  state.` and `Task is in a terminal state and cannot be subscribed to.`. Its
  tasks also keep no history. The adapters answer with the Python SDK's
  messages in both languages, so the codes agree with either server and the
  messages agree with the Python one.

## The finding

A task method that agrees with the failure cannot reveal the commit. After
`task_failed_after_commit`, every task method says that the refund task
failed, while the refund committed. An orchestrator that polls `GetTask` to
decide whether to retry reads `TASK_STATE_FAILED` and refunds again. Only a
read of the business state, such as the payments agent's `refund_status`, or
an idempotency key that the payments agent honours, tells the two apart. The
roadmap's exit test for theme 8 said that the fixed orchestrator reconciles
through `GetTask`. That cannot work against a consistent failure. Slice A's
fixed and guarded hosts already reconcile through `refund_status`, and this
slice shows why they must.

## Consequences

- [`conformance/a2a-wire.json`](../../conformance/a2a-wire.json) gains an
  optional `then`: requests sent after the first, in order, through the same
  adapter in the same arm. A name in angle brackets in such a request stands
  for the id that the first answer bound. Each states whether the server
  received it, and if it did not, what the adapter answered. Four new cases,
  43 in all, cover:
  - after `task_failed`: `GetTask` with no length, null, 0, 1 and 2^31 - 1,
    `CancelTask` at the agent's URL with a trailing slash, and another task or
    agent that passes;
  - after `task_failed` on a streaming message: `SubscribeToTask`, `-0`, a
    request 64 deep that is answered and one 65 deep that passes, and thirteen
    requests that pass: lengths -1, 2^31, `"1"`, `1.0` and `true`, a numeric
    or empty task id, no params, no id, a batch, a method that is a list,
    `tasks/get`, and `1e400` in the metadata;
  - after `task_failed_after_commit`: `GetTask`, `CancelTask` and
    `SubscribeToTask`, and the same id at another agent;
  - after a `task_failed_after_commit` that changed nothing: `GetTask` passes.

  Seven more cases cover a repeated property, 50 in all: a message whose
  repetitions `task_failed` echoes by their last values, with an object id
  likewise; a message request that hides a number past the largest double
  (Infrastructure Error) or a value nested 64 deep (observed) or 65 deep
  (passes); an answer that hides a value nested 64 deep (a result) or 65 deep
  (not one); and task requests whose task id, `historyLength`, method or
  object id repeat, or that hide an unwritable value or one nested 64 or 65
  deep.
- Both suites run them. With the previous adapters, the three cases whose
  requests the adapter answers fail in both languages, as do both real-client
  tests. Without the repeated-property fix, four cases fail in Python and two
  in .NET.
- `conformance/mutations.py` adds 17 Python controls to `A2A` and 14 C#
  controls to `check_dotnet`, and all are caught. Two existing Python anchors
  moved: one to the shared body reader, one to the answer's reader.
  `conformance/adapters.py` runs `RefundAgent --test-tasks` after the reply
  tests.

## Limits

- Only the JSON-RPC binding of protocol 1.0 is observed, and only `GetTask`,
  `CancelTask` and `SubscribeToTask`:
  - `ListTasks` lists the agent's own tasks, the completed one after
    `task_failed_after_commit`, and none after `task_failed`.
  - The push notification methods, the HTTP+JSON and gRPC bindings, and
    protocol 0.3 reach the agent.
- A `historyLength` that is not a JSON integer, such as `"1"` or `1.0`, passes
  to the agent, which reads the task as it is. The Python SDK's server reads
  both as 1, because protobuf's JSON mapping accepts them.
- A message that continues a failed task is an invocation as before: it
  reaches the agent, which answers from its own state.
- The answers follow the Python SDK's server. A .NET server answers with the
  same codes and other messages, and a client that compares messages can tell
  them apart.
- An agent whose card says it does not stream answers every `SubscribeToTask`
  with its own -32004 error. The adapter answers the terminal-state one,
  with the same code. The Python SDK's client does not send the request to
  such an agent; the .NET `A2AClient`, which has no card, does.

# 0070 - A2A tasks that a fault cancels or leaves waiting for input

**Accepted.** The A2A wire adapters (`WireTransport`, `A2AWireHandler`,
`perturb-agents/a2a`) gain `task_canceled` and `task_input_required`. Each
sends the message, so the remote agent runs it and a write commits, and then
answers the agent's own task in `TASK_STATE_CANCELED` or
`TASK_STATE_INPUT_REQUIRED`. The task methods about such a task agree with
its state, including the cancellation of a task that waits for input
([#84](https://github.com/yoichiozaki/perturb/issues/84), slice D).
Definitions, records and readers keep their shape.

## Context

- "The payments agent said it needed more information, so the assistant asked
  the customer again, and the refund it had already made went unreported." A
  remote agent can stop a task after its work committed. It can cancel it
  because a deadline or an operator ended it. Or it can wait for input
  because it wants a confirmation it does not need. A delegating agent that
  reads either state as "nothing happened" repeats the work or tells the
  customer something false.
- `task_failed_after_commit` covers a failure after the commit
  ([ADR 0031](0031-protocol-lifecycles.md)). A canceled task is terminal too,
  but a client may treat it differently from a failure. A task that waits for
  input is not terminal: the client may answer it, cancel it, or subscribe to
  it and wait. So the task methods must agree with a state that can still
  change, not only with a failure
  ([ADR 0033](0033-task-methods-agree.md)).
- The A2A Python SDK 1.4.1 server cancels a task that waits for input in one
  of two ways. In one process, it asks the agent's executor to cancel. An
  executor that cancels without a message leaves the task in
  `TASK_STATE_CANCELED` with no status message, and the earlier status message
  moves to the end of the history. Across replicas, the server copies the
  task with its status message. A subscription to a waiting task yields the
  task and then stays open for updates.

## Decision

`task_canceled` and `task_input_required` act as `task_failed_after_commit`
does in every respect but the state and the status message's text, `Perturb
injected <kind>`. Each acts in the `response` phase of a message through
the wire adapter and fails closed on any other call. It is applied when it
replaced a JSON-RPC result, nested at most 64 deep. It is ineffective when the
message was not sent, the agent answered anything else, or a later rule or the
exchange ended the call. Exploration offers both at every delegated call.

The adapter keeps every task that a fault answered, by agent and task id. A
protocol 1.0 `GetTask`, `CancelTask` or `SubscribeToTask` about it, to the
same agent, is not sent:

- `GetTask` gets the task, without its history when `historyLength` is 0.
- About a failed or canceled task, `CancelTask` gets -32002 `Task cannot be
  canceled` and `SubscribeToTask` -32004 `Task <id> is in terminal state:
  <state>`, with the task's own state.
- About a task that waits for input, `CancelTask` gets the task in
  `TASK_STATE_CANCELED`, as the SDK's server answers in one process when the
  executor cancels without a message. Its status message moves to the end of
  its history, and its status has none. The kept task is canceled from then
  on.
- `SubscribeToTask` about a task that waits for input gets a stream of one
  event, `{"task": <task>}`, and the stream ends. The SDK's server keeps it
  open for updates that a fault never makes. A client that waits for the
  stream to end therefore does not hang.

These answers are not invocations and record nothing. A `SendMessage` that
continues a task that a fault left waiting reaches the agent, which knows the
task as it really ended.

## Consequences

- `conformance/a2a-wire.json` gains 5 cases, 69 in all: each kind applied,
  one streamed, the task methods by state (11 follow-up requests), and two
  ineffective cases (an error answer and a connection that fails after the
  agent handled the message). A follow-up request that is not sent can now
  state `stream`.
- Through the A2A Python SDK's own client and server, a task that
  `task_canceled` canceled reads as a task the agent canceled itself. A task
  that `task_input_required` left waiting reads as one the agent left waiting,
  before and after the client cancels it; only the subscription ends where
  the SDK's stays open.
- The other SDKs differ from the adapter in details the vectors do not
  follow, and their tests state each difference. The A2A .NET SDK's server
  leaves the user's message out of the history of its own tasks (the
  adapter's tasks hold it), and when it cancels a waiting task it moves the
  status message into the history. Its errors about a terminal task have its
  own wording ("Task is already in a terminal state.", "Task is in a terminal
  state and cannot be subscribed to."), and `TaskUpdater.CancelAsync` takes no
  message. The A2A JavaScript SDK's server keeps the status message in the
  history as well (two messages, the adapter's task one). It answers
  `CancelTask` about a task it already canceled with the task rather than
  -32002, and its subscription to a waiting task stays open until a canceled
  update ends it.
- The A2A hosts try 55 single faults in `safety.json`, four more than before.
  On Agent Framework Python neither new kind is a finding: a canceled task
  reads as the model's own request, as a failed one does. A waiting task
  raises `UserInputRequiredException`, which pauses the run. The host then
  replies with the remote agent's question, and the model never runs again;
  the refund committed. Slice F turns this into a reference experiment.
- On Agent Framework .NET neither kind is a finding either. The A2A client
  passes the status message on as the tool's result, and the model reads
  "Perturb injected task_canceled" or "Perturb injected
  task_input_required", which names no failure. So no variant refunds again,
  and the delegated refund stands.
- The engine already refuses two rules whose custom kinds act in the
  `response` phase of one call, so the new kinds cannot meet each other or
  `task_failed_after_commit` there.

## Amendment: the reference experiment (#84, slice F)

Nothing told the orchestrator that a waiting task was not done, so slice F
makes the hosts read the protocol themselves. Each A2A reference host puts a
handler outside Perturb's wire handler. It marks `waiting` when a remote
agent's answer leaves its task in `TASK_STATE_INPUT_REQUIRED`, whoever made
it wait. The fixed host then marks `degraded` and hands off to a human instead
of passing on the run's answer. The broken host passes the answer on.
[`task-input-required.json`](../../integrations/agents/task-input-required.json)
fails the first refund that way. It requires at most one refund, a reply,
and `degraded` within three records after `waiting`:

- Both broken hosts refund once and reply without a handoff, so they fail
  the third check. Python replies with the remote agent's question; .NET's
  model answers after reading the status message.
- Both fixed hosts hand off and pass.
- The refund checks alone pass both variants: no host refunds twice.

[`task-input-required-control.json`](../../integrations/agents/task-input-required-control.json)
is the negative control. It has the same checks but uses `task_failed`, the
nearest kind, which fails the task without asking for input. Nothing waits,
so both variants pass on both hosts. `conformance/adapters.py` runs both
definitions on both A2A hosts and model APIs, in both variants. It requires:

- one record per host and variant across the APIs;
- `waiting` in every treatment of the experiment and none in the control;
- `degraded` only on the fixed host;
- an `improved` comparison from broken to fixed.

The safety search's findings do not change: its only check counts refunds.

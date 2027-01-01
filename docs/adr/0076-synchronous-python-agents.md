# 0076 - Synchronous Python agents

**Accepted, [#90](https://github.com/yoichiozaki/perturb/issues/90).**

## Context

Python scenarios are awaited by the engine. A blocking scenario, tool or HTTP
client on the event loop prevents the deadline and other asynchronous work
from progressing.

## Decision

`perturb.adapters.sync.scenario(fn)` adapts a synchronous Python scenario. It
runs `fn` in a worker thread with a copy of the caller's context, and rejects
async and generator functions and awaitable or generator results rather than
silently accepting a scenario whose work never ran.

`perturb.adapters.sync.send(fn)` does the same for the `send` of `attach`, and it
is opt-in. `attach` calls an unwrapped `send` on the event loop and awaits its
result, as before this decision. Moving every plain `send` to a worker would have
changed existing hosts: `lambda agent, prompt: agent.run(prompt)` is a plain
function that starts an async agent, and it can create tasks or use clients bound
to the running loop. Awaiting a coroutine that a worker returned would also have
hidden which thread ran what. An unwrapped `send` that returns no awaitable, or a
result that `sync.send` rejects, is the host's defect, so it ends the arm as
Infrastructure Error with a message that names the wrapper. So does an awaitable
`send`, such as an `async def` one, whose result is itself an awaitable or a
generator, since the request never ran. It used to be recorded
as the agent's own failure, which could pass with `answers=False`, for a generator
even though the request never ran.

Each arm gets a daemon thread of its own instead of a thread of the loop's shared
executor (`asyncio.to_thread`). A thread abandoned at a deadline would keep its
place in that pool, so enough of them would stop later arms from starting, and
`asyncio.run` and the process would wait for them at the end. The cost is that
the exit of the process stops an abandoned worker without running its `finally`
blocks.

Plain-tool adapters also accept synchronous tools, returning synchronous
wrappers with the original signature. `FaultTransport` supports synchronous
HTTP clients. These wrappers submit session work to the owning loop and wait
for it while the blocking work runs in a worker. Calling them on the owning
loop is a defect rather than a deadlock.
The existing deadline and cancellation rules still apply. A worker
thread cannot be cancelled, and its external side effects must be isolated
from later arms; a request to an ended session is refused.

An async scenario or send that joins its worker threads on the event loop, for
example with `future.result()`, blocks the loop that a synchronous call needs,
and with it the deadline. A waiting worker therefore asks the loop for an answer
throughout its wait. If the arm's deadline has passed and a question has gone
unanswered for at least one second, the loop is blocked: the worker latches a
defect and raises `asyncio.CancelledError`, which releases the loop. The arm ends
as Infrastructure Error rather than Aborted, even if the pool swallowed the
exception, because the host must change. Silence before the deadline is no
defect, since a loop can be busy, and neither is a long call: an arm whose loop
still answers at the deadline is Aborted as before.

`session.mark`, `note` and `observe` can be called from any thread. One lock per
arm covers each recorded step, such as a call with its rule selection or a
commit with its lost response, so a report from a worker never falls inside a
step and never enters an arm that has ended. The lock is never held across an
await, the host's `stop` callback or a tape's validator, which may wait for a
thread that reports. C# locks the same steps.

A synchronous tool's commit probe and stale fixture run in the worker as its
body does, because they can block and can share a resource bound to that thread,
such as a `sqlite3` connection; an awaitable that one returns is awaited on the
loop. Those of an async tool stay on the loop, and `attach` builds, measures and
closes the environment there.

This is a Python-only API addition: C# supports synchronous work through
`Task`, and TypeScript has no separate synchronous agent model. No record,
definition or schema changes.

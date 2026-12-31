# 0076 - Synchronous Python agents

**Accepted, [#90](https://github.com/yoichiozaki/perturb/issues/90).**

## Context

Python scenarios are awaited by the engine. A blocking scenario, tool or HTTP
client on the event loop prevents the deadline and other asynchronous work
from progressing.

## Decision

`perturb.adapters.sync.scenario(fn)` adapts a synchronous Python scenario with
`asyncio.to_thread`, preserving the caller's context. It rejects asynchronous
functions and awaitable results rather than silently accepting a mismatched
scenario. A plain `attach` send runs in a worker with `asyncio.to_thread` as
well; if it returns an awaitable, the harness awaits it on the owning loop.
Plain-tool adapters also accept synchronous tools, returning synchronous
wrappers with the original signature. `FaultTransport` supports synchronous
HTTP clients. These wrappers submit session work to the owning loop and wait
for it while the blocking work runs in a worker. Calling them on the owning
loop is a defect rather than a deadlock.
The existing deadline and cancellation rules still apply. A worker
thread cannot be cancelled, and its external side effects must be isolated
from later arms; a request to an ended session is refused.

This is a Python-only API addition: C# supports synchronous work through
`Task`, and TypeScript has no separate synchronous agent model. No record,
definition or schema changes.

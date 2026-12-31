# 0076 - Synchronous Python scenarios

**Accepted, first part of [#90](https://github.com/yoichiozaki/perturb/issues/90).**

## Context

Python scenarios are awaited by the engine. A blocking scenario on the event
loop prevents the deadline and other asynchronous work from progressing.

## Decision

`perturb.adapters.sync.scenario(fn)` adapts a synchronous Python scenario with
`asyncio.to_thread`, preserving the caller's context. It rejects asynchronous
functions and awaitable results rather than silently accepting a mismatched
scenario. The existing deadline and cancellation rules still apply. A worker
thread cannot be cancelled, and its external side effects must be isolated
from later arms; a request to an ended session is refused.

This is a Python-only API addition: C# supports synchronous work through
`Task`, and TypeScript has no separate synchronous agent model. No record,
definition or schema changes.

## Remaining

This first part does not support synchronous `attach` sends, tool wrappers or
HTTP transports. Those require a thread-to-loop bridge that preserves
cancellation, fault exposure, late work, streaming and per-arm isolation. The
offline synchronous agent parity test and the corresponding mutation controls
remain to be implemented with that bridge.

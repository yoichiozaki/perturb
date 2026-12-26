# 0011 — Concurrent calls: gathers and `defer`

**Accepted for 1.4.0.** A scenario runs work at once with a gather: Python `session.gather(*works)`, C# `trial.GatherAsync(works)`. Perturb, not timing, decides the order in which the members' operations run, and a new built-in fault kind, `defer`, changes that order. Records keep their shape: a deferral is an `inject` event, and the only reader change is that a commit may follow a call that `defer` let other calls pass.

## Why

Agents call tools in parallel: a model returns several tool calls in one turn, and frameworks run them at once. Two of those calls can race on the same state, and the outcome depends on which one finishes first. Before 1.4.2, an arm ran one operation at a time, in the order callers reached it. That hid races twice over: the order was the runtime's, so a run could not choose it, and it could differ between runs and between the two SDKs, so it could not be a finding either.

## Decision

1. **A gather is a group with deterministic turns.** Members start at once. An operation of a member starts only when no member runs code outside an operation, that is, when every member waits for an operation, is deferred or has finished. Then the lowest-numbered waiting member goes; when none waits, the deferred members resume in the order they were deferred. Without faults the members' operations therefore run as if one member ran after another, in order, whatever each member's own timing. This is the systematic-testing idea behind controlled schedulers such as Coyote, at the granularity Perturb already observes: the operation.
2. **`defer` reorders.** A selected `defer` is recorded like any injection, right after its call. After the call's other injections, the call waits before it ends (before its action runs, its replacement returns or its injected failure is raised) until no other member runs or waits. A write whose save waits that way commits after the other member's load and save: the lost update. Outside a gather nothing else is in flight, so `defer` changes nothing there, and the treatment shows that it fired.
3. **The rules stay fail-closed.** A member that starts another gather, or has two operations in flight (for example through its own `asyncio.gather` or `Task.WhenAll`), is a host defect and ends the arm as Infrastructure Error: a nested or overlapping member would make the turns ambiguous. Members count toward the 256 managed child tasks.
4. **A gather behaves like a join.** It returns results in member order after every member has finished; then it raises the first member's exception in member order, with an abort first. A failing member does not cancel the others, so their operations, and the trace, do not depend on when the failure happened.
5. **Readers accept deferred commits and nothing else.** A commit matches its call, or, when `defer` let later calls pass, the oldest deferred call of its operation and agent. A record without `defer` faults is checked exactly as before, so a commit moved after another call in such a record is still rejected. [ADR 0020](0020-road-to-2.md) amends the choice among matching calls: the call whose `response_loss` selection agrees with the next event, because a younger held call can commit while an older one does not.

## The exit test

Both test suites run a cart that two members fill at once, each by reading the cart and writing it back, with member 1 sleeping longer before its first call. Without faults the trace is member 1's read, write and commit, then member 2's, every time. `defer` on the first write makes member 2 read and write in between; the first write then commits a cart without member 2's item, and the treatment fails its `min items 2` check. `defer` on the first read instead lets it see the other item, and the run passes. The built-in `cart` scenario and [`experiments/cart.json`](../../experiments/cart.json) repeat this through both CLIs: the broken agent, which saves blindly, fails; the fixed agent, which saves only if the cart is still the version it loaded and otherwise loads again, passes. `conformance/compare.py` requires identical records, and exploring the definition finds the deferred save as a finding of the broken agent and nothing for the fixed one.

## Limits

- **One order per deferral.** `defer` moves a call behind every other member, not behind one chosen call, so it reaches the interleavings in which one member's call waits for the rest. That covers a lost update between two members; races that need three members to interleave in a particular way need several deferrals or are out of reach.
- **Only gathered work is scheduled.** Work started with `spawn`/`Fork`, or concurrency inside a framework that Perturb does not wrap, still runs in admission order. Adapters do not yet run a framework's parallel tool calls through a gather.
- **An overlap is caught when it happens.** A member's second operation is a defect only if it starts while the first is in flight. In .NET an operation can finish on another thread before the member starts its next one, so code such as `Task.WhenAll` over two short operations overlaps on one run and not on another. Python's event loop gives the same answer every time. Do not rely on the check to find such code; run each member's operations one after another.
- **Members that wait on each other deadlock.** A member that waits, outside an operation, for something another member does would wait forever, because that member cannot run until it waits too. The arm deadline ends such an arm as Aborted.
- **Commit attribution by name.** Two deferred calls of the same operation by the same agent are told apart only by order; if the older one does not commit and a `response_loss` is selected for the younger one, a reader may reject a record the engine wrote. Give members different agents, as the built-in cart does.

## Rejected alternatives

- **Admission order as the control.** It is what the engine did; it depends on timing and differs between the SDKs, so neither the control nor a finding would reproduce.
- **A random schedule per trial.** It finds races by chance and needs a seed that both SDKs interpret identically; a fault kind places the reordering exactly where a finding says, and exploration can enumerate it.
- **An `order` field in the definition.** A per-gather permutation would be precise but is a new definition field with its own validation, and it cannot express "this call goes last" independently of how many members a run has.
- **A new event kind for a resumed call.** The `inject` event already marks where the call was deferred, and the commit marks when it finished; a new kind would change every reader and report for no new information.

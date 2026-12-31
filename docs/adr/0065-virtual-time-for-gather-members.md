# 0065 - Virtual time for the members of a gather

**Accepted.** In a `perturb.dev/v3alpha1` definition with domains, the
members of a `session.gather` share the arm's virtual clock: a member that
waits on it, or whose call a `delay` holds, sleeps while the other members
run, and the clock advances to the earliest wake-up only when every member
waits ([#81](https://github.com/yoichiozaki/perturb/issues/81)). Definitions
without domains and `perturb.dev/v1` are unchanged, except that the cap on
waits below applies to every arm.

## Context

- "Two workers share a lease. One stalls in a write past the lease's expiry
  while the other takes over. I want that in virtual time,
  deterministically." Before this change, `session.clock.sleep` from a gather
  member outside an operation was refused (Infrastructure Error), and a
  `delay` in a timed arm advanced the clock at once while it held the
  operation lock, so no other member could run during the stall: the standby
  either could not wait or woke only after the stalled write had landed, and
  the broken workflow passed.
- [ADR 0030](0030-outages-and-virtual-time.md) gave each arm one
  virtual clock that a single task advances. A gather already orders its
  members' operations deterministically: an operation starts only when no
  member runs code. The same rule can decide when time passes.

## Decision

- **Who shares the clock.** The members of one gather, in a definition with
  domains. Spawned tasks do not: Perturb cannot tell when the task that
  spawned them is blocked on them, so their waits stay refused outside an
  operation, and a member may not wait while a spawned task can run. Agent
  and framework timers are not virtual (the kill criterion).
- **States.** A member runs, waits for an operation's turn, is deferred,
  sleeps until a wake-up time, or has finished. A wake-up is `(time, order)`,
  where `order` counts the wake-ups registered in the arm so far.
- **Turns.** When no member runs: the lowest-numbered member waiting for an
  operation goes; otherwise the sleeping member with the earliest wake-up
  (ties in registration order) goes, after the clock moved to its time and
  recorded each timed release it passed at the release's own time; otherwise
  the deferred members resume in the order they were deferred. A deferred
  call therefore waits for the sleepers too: it goes after the other members.
  A member whose wait was cancelled is skipped, so a stopped arm records no
  later time.
- **Waits.** `session.clock.sleep(ms)` outside an operation, from a member of
  a gather in a definition with domains and while no spawned task can run,
  sleeps the member until `now + ms`. From the scenario it advances the
  clock at once, as before, only when no spawned task or member can run. A
  wait inside an operation still advances the clock at once, holding the
  lock; one that would pass a sleeping member's wake-up is a host defect
  (Infrastructure Error), because that member would wake late.
- **Delays.** A `delay` at a call of a member of a gather with more than one
  member (the call event's `gather` is true), in a definition with domains,
  records its injection at the current time, releases the operation lock and
  sleeps until `now + ms`; when it wakes it takes the lock again and the call
  goes on with its next injection or its action. Elsewhere a delay advances
  the clock at once, as before.
- **Limits.** A wake-up past the clock's limit (86,400,000 ms) stops the arm
  at once, as a delay past it did. More than 4,096 waits on the clock in one
  arm, in any definition, stop the arm, so a loop of waits ends at the same
  point on every machine instead of at the real deadline. A member
  that waits on anything Perturb cannot see, such as another member's event,
  counts as running: the sleepers never wake, and the real deadline ends the
  arm (`deadline`), never a spin. The stop, the deadline and external
  cancellation stay real and win over simulation.
- **Readers.** A `delay` injection at a call whose event states `gather` in
  a definition with domains puts the call to sleep until the injection's time
  plus `ms`. Until its next own event, the call holds no lock: other calls'
  events may follow at any time not before the clock, and the sleeping call
  can still commit, as a deferred call can. Its next own event, an injection
  it still owed or its commit or unknown effect, must be at or after its
  wake-up, and only an injection can follow while it owed one. A wake-up past
  the clock's limit requires the row to be Aborted. Sleeps outside an
  operation record nothing, so readers cannot check when a member woke; the
  timed releases are checked as before.

## Consequences

- The built-in target `lease` (`acquire` and `issue_refund` writes, a
  `status` read) runs two workers in one gather. Worker 1 takes a
  10,000 ms lease at once; worker 2 waits 12,000 ms, takes the lease if it
  expired, and each refunds only if the status shows none.
  [`experiments/domains/lease-expiry.json`](../../experiments/domains/lease-expiry.json)
  delays worker 1's refund by 15,000 ms: worker 2 takes over at 12,000 and
  refunds, and worker 1's refund lands at 15,000. The broken ledger posts it
  (two refunds, exit 1); the fixed ledger checks the fencing token and
  refuses it (exit 0).
  [`lease-short.json`](../../experiments/domains/lease-short.json), a 5,000 ms
  stall, passes both. Without domains the standby's wait is refused.
- Shared vectors in [`conformance/concurrent.json`](../../conformance/concurrent.json)
  run scripted members in the three runtimes, with the record each must
  write, and forgeries every reader refuses. The issue named the file
  `outage-concurrent.json`; it covers more than outages.
- A gather member's wait in a definition with domains, which was a host
  defect, now runs. A delay at a concurrent call in such a definition now
  lets the other members run, which changes no shipped definition: none
  delays a call in a gather.
- The issue's tie order ("outage transitions, due completions, ready
  results, timeouts, then members by index") reduces here to: releases at
  the time they are due, then members waiting for a turn by index, then
  sleepers by wake-up and registration, then deferrals. Late requests
  complete at the next admission, as [ADR 0064](0064-late-requests.md) says.

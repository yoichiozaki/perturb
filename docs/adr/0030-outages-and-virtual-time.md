# 0030 - Outages of failure domains in virtual time

**Accepted.** A `perturb.dev/v3alpha1` definition may declare failure domains
and take one down with an `outage` rule. While it is down, every call to its
operations fails; it ends at a mark, after a number of failed calls, when the
arm's calls leave its window or after a virtual duration. Each arm has a
virtual clock that delays and host waits advance without waiting, and a
definition with domains records the clock on every event
([#37](https://github.com/yoichiozaki/perturb/issues/37), slice A;
[ADR 0020](0020-road-to-2.md), theme 6).

## Context

A rule names one operation, counts that operation's calls and stops after its
`limit`. Nobody could state that payments are down together with their status
check and come back thirty seconds later. Two independent rules approximate
it badly: a `fail` on `refund_status` with `limit: 1` lets the second status
read through, so an agent that gives up after three reads and refunds again is
never caught. `delay` waited in real time, so a thirty-second outage did not
fit in a test, and a 1 ms delay cost about 13 ms of OS wait
([measurement](../measurement.md)).

## Decision

- **Domains.** `domains`, last in the canonical definition, maps 1 to 8
  labels to 1 to 16 distinct registered operations. Only `v3alpha1` has it:
  earlier records keep no virtual time. The canonical definition lists the
  domains in the ordinal order of their names, so the order a definition gives
  them changes neither its record nor its executable design (amended by
  [#56](https://github.com/yoichiozaki/perturb/issues/56)).
- **One outage rule.** `{"kind": "outage", "domain": D}` with optional
  `after`, `until`, `start`, `end`, `limit` (default 256) and `ms`
  (1 to 86,400,000). It has no operation, agent, invocation or value, and no
  chance: it begins when its window and mark are reached, not by a draw. An
  outage that never fails a call is missed, like any rule that never fires.
- **Check points, not a scheduler.** The runtime begins and ends outages only
  at fixed points: the start of the treatment arm, after a mark (ends by
  `until`, then begins), before a call (ends of windows the call leaves, then
  begins), after an outage fails a call (its `limit`), and while the clock
  advances (timed ends, in order of time and then rule). Each begin and end is
  an event, `outage` or `release`, named after the domain with agent
  `perturb` and the rule's number. Because every point is an event or a
  clock step, readers replay the same points from the record and refuse a
  transition that is missing, early, late or extra.
- **A down domain fails the call, not the rules.** The lowest-numbered down
  outage that covers the operation records one `inject` with `stop` true and
  exposure `applied`, and the agent receives the injected signal `outage`.
  The call's other rules do not act, but they still count it, so the
  call ordinals and invocations of the rest of the definition do not depend on
  whether an outage was down.
- **The clock.** Integer milliseconds per arm, from 0, at most 86,400,000. A
  `delay` advances it by its `ms` together with its injection, recording the
  releases it passes at their own times before anything else; a host advances
  it with `session.clock.sleep(ms)` / `trial.Clock.SleepAsync(ms)`. With
  domains, a delay only yields; without them it still waits in real time, as
  before, and the record has no time. A wait is always virtual. Past the limit
  the arm stops (Aborted). The deadline stays on the real clock, and the
  virtual clock is never reported as latency.
- **Time stands still within a call until its injections are recorded.** The
  call that a down domain fails records its outage injection right after its
  call event, and between a call and its next injection time passes only
  through the call's own `delay` or inside a custom handler. Readers check
  both, so a record cannot move a release into a failed call or let time pass
  where nothing could wait.
- **Transitions do not make a deferral applied.** A transition recorded while
  a `defer` holds its call always comes with the mark or the other call's
  event that made it, so it is left out of `R-ATTEMPT-2`
  ([ADR 0029](0029-reference-interpreter.md)): otherwise a release that the
  call's own delay passed would let a record claim the deferral was applied
  when no other call went first.
- **Waits that timing could reorder are host defects.** A wait outside an
  operation from a gather member or a forked task, or while one of them can
  run, ends the arm as Infrastructure Error: another task could record events
  before or after it, so the times in the record would depend on scheduling.
  Inside an operation a wait is allowed, because operations run one at a
  time.
- **No `TimeProvider` yet.** The issue proposed a C# `TimeProvider`.
  Advancing one moves every timer created from it, including the cancellation
  sources that host code and the deadline link to, so they would fire at
  once. The explicit `VirtualClock` keeps the clock in the runtime's hands;
  a provider can be layered on it later.

## Consequences

- The exit test: a refund's reply is lost and, from the next call, payments
  and their status check are down for thirty virtual seconds while `notify`
  stays up. The broken agent checks three times a second apart, refunds again
  every five seconds and posts a second refund when payments return; the fixed
  agent backs off until the status answers and reconciles once. The run takes
  milliseconds. The same agent passes a `v1` definition of independent rules.
- `replay` prints `at T`; `--dry-run` states each outage and that virtual time
  applies; `explain` names a missed outage's domain.
- Exploration places no outage and keeps the declared domains in what it
  derives, so its candidates run in virtual time. (Since
  [ADR 0061](0061-failures-that-last-in-the-search.md) a `v3alpha1` search
  places each outage rule from each call into its domain.)
- The reference interpreter of ADR 0029 does not cover outages or virtual
  time; the conformance vectors and both readers do.

## Limits

- Concurrency: waits outside operations are refused while other tasks can
  run, instead of scheduling them in virtual time. A discrete-event scheduler
  for gather members and forked tasks is a later slice.
- Late completions, where a request the caller gave up on completes after a
  timeout, are not modelled.
- An outage has no `chance` and no per-agent scope; a definition with an
  outage on one agent's view of a domain has to wait.
- The clock does not reach timers inside vendor SDKs or the operating system.

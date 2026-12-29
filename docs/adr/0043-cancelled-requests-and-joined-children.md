# 0043 - A cancelled request that owes an injection ends its arm

**Accepted.** A request that its own caller cancels while its call still owes
an injection ends the arm as Infrastructure Error, and the arm refuses all
further work. An arm joins the children it cancels before it is judged, and
the caller's cancellation of a run wins over an arm that stops or is judged
after it. TypeScript requests carry their own signal into the engine. Python,
C# and TypeScript implement it natively
([#48](https://github.com/yoichiozaki/perturb/issues/48)). This amends
[ADR 0041](0041-refused-labels-and-late-work-latch.md) and the latch list of
R-OUT-7.

## Context

An agent framework cancels single requests all the time: a tool call bounded
by its own timeout, a user who stops a turn, a parallel branch that loses a
race. The cancellation ends the request, not the arm, and the agent goes on.
Perturb's engines did not tell such a cancellation apart from the request's
end:

- A delay before a `fail` on one call, cancelled in the delay, never recorded
  the `fail`. The arm then passed its checks, or ended Not Exercised, while
  the injection the definition selected never ran: an arm could pass without
  the fault it claims to have injected.
- A custom handler that had not answered when its request was cancelled left
  its injection `unknown` forever, and a later call recorded on top of it.
- A deferral that held a `fail` stayed `ineffective` when its request was
  cancelled during the wait, although other calls had already gone first.
- In TypeScript, `Port` and the `fetch`, MCP and A2A wrappers ignored the
  request's `AbortSignal`, so an aborted request still waited for its delay,
  or was answered by an injection, and a body read that the request's own
  abort ended was noted as a provider error.
- TypeScript did not join the children and gather members that an escaping
  fault left running, so their cleanup overlapped the next arm.
- The caller's cancellation of a run was lost in TypeScript when it arrived
  while the arm stopped or was judged.

## Decision

- A call owes an injection while a selected rule is not yet recorded, while a
  custom handler has not answered, or while a deferral holds a terminal
  `fail`, `timeout` or `replace` (custom or not). A delay owes what comes
  after it, so a delay that is its call's last before rule owes nothing and
  its cancellation propagates without a defect (delay, then a host timeout,
  then a retry stays a decisive arm).
- A request cancelled while its call owes an injection latches a defect, and
  every later entry point of the session raises it: the arm ends as
  Infrastructure Error and its record stays readable, as no call is recorded
  after one whose selected injections are missing. A cancellation of the arm
  itself (stop, deadline, the caller's cancellation of the run, or the arm's
  end) is not one: it propagates as before.
- Each runtime detects a request-local cancellation natively: Python when the
  call's task is cancelled and the arm is neither aborted nor closed; .NET
  when the call's token is cancelled and the arm's own token is not;
  TypeScript when the error is the reason of the request's signal and the arm
  is neither aborted nor closed.
- A cancelled deferral records its exposure by the rule a deferral that
  resumes uses: `applied` when another call recorded anything meanwhile.
- TypeScript: `PortOptions.signal` and `PortReadOptions.signal` take the
  request's `AbortSignal`. A request already aborted is refused before its
  call is counted; a delay, a deferral, the gather and the session lock, and
  a custom handler stop waiting when it aborts. The `fetch`, MCP and A2A
  wrappers pass the signal of the request they wrap, and `faultFetch` notes no
  provider error for a body read that the request's own abort ended.
- TypeScript's `finish` cancels the unfinished children and gather members and
  joins them, as Python and .NET join their cancelled tasks; the deadline
  bounds the join. A child that the arm cancels finishes its cleanup before
  the arm is judged, and a child that stops in its cleanup aborts the arm.
- TypeScript checks the caller's signal before it returns a run, including
  one whose last arm stopped or ended as Infrastructure Error.
- The deadline covers the scenario and the joining of its children, not the
  judging; checks and evaluators run under the caller's cancellation only.

## Consequences

- [`conformance/cancellation.json`](../../conformance/cancellation.json)
  holds six arms that the three runtimes drive natively: four that owe an
  injection end as Infrastructure Error with the same events, two negative
  controls pass, and every reader refuses five forgeries. With the old
  engines, the four owing cases fail in each runtime (Python and .NET record
  a pass or Not Exercised; TypeScript hangs in the custom handler), and the
  two negative controls pass.
- An arm that was Passed or Not Exercised because a cancelled request dropped
  its selected injection is now Infrastructure Error. A host that cancels a
  request deliberately in the middle of an injection should place the fault
  so that it does not: on another operation or after the delay.
- A TypeScript host that passes no signal sees no change in its calls. A
  TypeScript child that ignores the arm's signal now holds the arm until the
  deadline instead of overlapping the next arm, as in Python and .NET.

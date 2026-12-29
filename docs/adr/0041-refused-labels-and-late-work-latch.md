# 0041 - Refused labels and late work latch

**Accepted.** An operation, mark or note whose agent or name is not a label,
and anything a session offers called after its arm ended, are host defects
that latch: the arm ends as Infrastructure Error even when the scenario or a
framework catches the exception. Python, C# and TypeScript implement it
natively ([#52](https://github.com/yoichiozaki/perturb/issues/52)).

## Context

The contract latches a host defect "because a swallowed defect would otherwise
let an unobserved arm pass" ([R-OUT-7](../../spec/contract.md)). Its list
named an unregistered operation, the wrong capability, a nested operation and
the defects of writes and handlers, but not two ways for a call to go missing
from the record.

A framework's agent name often holds a space, such as `Refund Agent`, which a
label refuses. `await session.read("look", look, agent="Refund Agent")` raised
`ValueError` (`FormatException` in .NET, `ValidationError` in TypeScript). A
tool-calling framework turns that exception into a tool error for the model,
so the call never ran, the record did not show it, both arms passed and the
verdict was `passed`, in `v1` and `v3alpha1` and in all three runtimes. A
mark or a note with such a name or agent failed the same way.

Work on an arm that has ended went missing the same way. When an unhandled
fault ends the scenario, the runtime cancels its managed tasks; a task that
then records a note of its own cancellation, or calls an operation, got an
error that nothing latched, and its call was not recorded.

## Decision

- An operation checks its agent before anything else, and latches the
  refusal. A mark or a note latches a refused name or agent. The trace still
  holds only labels.
- Every entry point of a session latches when its arm has ended: an operation,
  a mark, a note, a spawn, a gather, a wait on the arm's clock, a report of a
  fact or of an exposure, and envelope evidence. In .NET a caller's
  cancellation still comes first, as before.
- The latch decides the arm by the existing precedence: Aborted, then a
  latched defect, then the computed verdict. A deadline or a stop that ends
  the arm therefore stays Aborted, though work that outlives it latches.
- Adapters that check an agent when they are built, such as the tool wrappers
  and the wire handlers, keep raising at once: a host builds them in its own
  code, where no framework catches the error.

## Consequences

- A run whose agent was named `Refund Agent` fails closed instead of passing
  without the call. The fix is a label, such as `refund-agent`.
- A treatment that an unhandled fault ended as Failed (`unhandled`) ends as
  Infrastructure Error when a managed task that the runtime cancels then calls
  the session. Such a task should catch its cancellation without calling the
  session.
- Records, schemas and the public API do not change.
- [`conformance/latched.json`](../../conformance/latched.json) holds fourteen
  cases that the three runtimes run: one per entry point with an invalid label,
  one per entry point after the arm ended, and two valid labels that must
  still run. With the old engines twelve fail in each runtime.

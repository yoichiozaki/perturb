# 0075 - Distil a failing trial without its conversation

**Proposed; do not ship.** A verified failed treatment can be distilled to a one-trial
`v3alpha1` definition with its applied fault sites and a script of operation
names. A recorded model uses synthetic arguments to replay those decisions
offline. The experiment's ledger or other independent probe still decides
whether the business obligation held.

## Context

A live failure may depend on the decisions the model made around a fault.
The existing scripted model follows its prompt, so it need not reproduce
those decisions. Saving the live conversation would preserve prompts,
arguments and replies that do not belong in a regression fixture.

## Decision

- Verify the original record and refuse a passing or absent trial, a trial with
  `miss-N` or `unexposed-N`, one without a decision, and more than 16 applied
  faults.
- Store only registered operation names for each successful model turn and
  the exact applied fault sites. Preserve unordered calls as sorted groups.
  Never copy the conversation, arguments, replies, endpoint or model text.
- Build arguments in trusted host code. Both arms get fresh model and host
  state. The TypeScript engine refuses execution of a script until its own
  recorded model is available; it must not ignore one.
- On the next model request, missing or reordered tools, or exhaustion of the
  recorded turns, yields `diverged` and cannot pass. It is Inconclusive unless
  a check failed, in which case the arm is Failed. Readers independently
  recompute the issue. An arm may stop before consuming the whole script.
- Prespecify the failing corpus before measuring reproduction. Do not ship
  distillation if fewer than nine in ten reproduce or a divergent run passes.

## Measurement

Offline replay of the unmodified host workflow reproduced 2 of 11 prespecified
failures (18.2%). All seven C# controls posted two refunds without injection
and suppressed their treatments. Python trials 10 and 12 missed all three
fault sites and posted one refund. The recorded provider error and an
intermediate empty decision cannot be reproduced from the extracted decisions
alone. An earlier 9/11 measurement used a control-only receipt that suppressed
the second decision and is not valid evidence. The result is below the kill
criterion; distillation is not ready for release.

## Consequences

Definitions and records without a script keep their meaning. A consumer of
scripted `v3alpha1` definitions and `diverged` records must upgrade its
reader. The extracted script is evidence of operation order, not a proof of
the original conversation's contents or of business effects.

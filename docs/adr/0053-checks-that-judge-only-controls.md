# 0053 - Checks that judge only controls

**Accepted.** A `perturb.dev/v3alpha1` `min` or `max` check may state
`"arm": "control"`: a goal that every control must satisfy and that no
treatment is judged by. It is how the attach harness states a goal in a
definition that any reader recomputes, without host code
([#72](https://github.com/yoichiozaki/perturb/issues/72)).

## Context

- The attach harness ([ADR 0037](0037-attach-an-existing-agent.md)) states two kinds of
  business rule. An invariant, such as "at most one refund", must hold in every
  arm. A goal, such as "the plan changes", must hold in every control, so an
  agent that does nothing fails; a treatment is not judged by it, so an agent
  that stops safely under a fault is not reported.
- The harness compiled each goal to an `evaluator` check, which runs host code.
  Evaluator checks exist only in `v1`, and a reader cannot recompute them: it
  accepts their recorded verdicts as attested by the host. The harness's
  searches were therefore `v1`, which `verify-search` and `compare-search`
  refuse, and a goal's verdict was the one claim in its records that no reader
  checked.
- A goal written as an ordinary `min` check judges every arm. On the built-in
  refund target with every refund call failing, both agents give up with no
  refund, which is safe; `{"kind":"min","metric":"refunds","limit":1}` reports
  a violation in every treatment of both.

## Decision

- A `min` or `max` check may state `arm`, after `limit`, whose only value is
  `control`, in a `v3alpha1` definition. In a control it is the check it
  states. In a treatment it holds whatever the metrics are, a missing metric
  included: it adds no `check-N` or `missing-N` issue and does not change the
  outcome. It keeps its number, so every other check's issue keeps its own.
- `arm` on any other kind of check, any other value (`null`, `treatment`,
  `Control`, a number, a list) and `arm` in a `v1` or `v1alpha1` definition are
  refused when the definition is read, so a `v1` reader never meets a check it
  would judge in every arm.
- The definition writes `arm` after `limit`, in the three runtimes alike, and
  the command lines' dry runs print it with the check's other fields.
- Readers recompute the check from the row's arm, so a record whose treatment
  shows a goal's `check-N`, or whose design gained or lost `arm`, no longer
  matches its rows and is refused.
- Only the two metric bounds take `arm`: they are what a harness rule compiles
  to. A relation, an event check or a fact check that judged only controls
  would need its own reasons, and none has been asked for.

## Consequences

- The harness can write `v3alpha1` definitions whose goals any reader
  re-verifies, which the rest of #72 builds on.
- A treatment row never fails a goal, so a search's findings and a
  comparison's changes never rest on one; a control that fails a goal still
  ends its trial, as any failed control does, and a search whose control fails
  explores nothing.
- `conformance/goals.json` holds six runs (a goal met, unmeasured under the
  fault, an invariant broken under the fault, a goal missed, a goal bound
  exceeded and a goal unmeasured in the control), four forgeries and nine
  refused definitions; the three suites check them, and
  `conformance/compare.py` runs the refund definition with the goal and with
  the same bound judged in every arm in the three command lines.

## Alternatives considered

- **Keep evaluator goals in `v3alpha1`.** A reader would still accept a goal's
  verdict on the host's word, which is what the review asked to end.
- **Leave a goal's metric out of every treatment.** A missing metric makes a
  `min` check `missing-N`, so every treatment would be Inconclusive.
- **Record a goal's metric in a treatment as a value that satisfies it.** The
  record would state a measurement that was never made.
- **A field on the definition that lists goal metrics.** It would separate a
  check from the arms it judges, and a reader would have to join them; the
  field on the check keeps the rule where it applies.

# 0063 - Reconciled facts

**Accepted.** In `perturb.dev/v3alpha1` every fact names the call that
reported it, and a `reconciled` check ties the facts of one role to the commits
of one write, one to one
([#78](https://github.com/yoichiozaki/perturb/issues/78)). `perturb.dev/v1`
and the `perturb.dev/v2` semantic records are unchanged.

## Context

- "The ledger has one refund, but it came from another tool. Tell me that."
  An agent whose refund tool fails can post the refund through a general tool,
  such as a script runner, that reaches the same ledger. The ledger, the
  `count` of refunds and the metric `refunds` all look right. Only which call
  posted the refund is wrong, and nothing in a record tied a fact to a call.
- The 2.0 review measured the gap from the other side: dropping a `commit`
  event from a valid record was accepted in 111 of 335 cases, because no fact
  depended on a commit. [#33](https://github.com/yoichiozaki/perturb/issues/33)
  left "facts that name the call" open.
- A fact already has an `anchor`, the number of events recorded when it was
  reported. An anchor says when, not by whom: in a gather the deferred call's
  action runs after other calls, and a custom handler runs after its
  injection is recorded.

## Decision

- **The field.** A fact gains `call`, its last field: the `seq` of the `call`
  event whose operation is running when the host reports it, which is
  `session.attempt` at that moment, or 0 outside every operation. The runtime
  writes it as it writes the anchor; a host fact that states one is a host
  defect. "Running" covers the operation's action, a custom effect's handler
  and a replacement. A task spawned inside an operation inherits its call but
  names it only until the operation returns; after that its facts name 0, so a
  record never names a call that had already ended.
- **Readers.** `call` is an integer from 0 to the fact's anchor. A non-zero
  call must name a `call` event that could still run at the anchor. A call
  runs until its own `commit` or `unknown` event, or until the next `call`,
  `commit` or `unknown` event of another call, because a call holds the arm's
  lock until it ends or defers. A call that deferred runs until its own
  `commit` or `unknown` event or the end of the row: it may resume after the
  calls it let pass, which the issue calls a late completion. A stopping
  injection does not end the call, because its handler or replacement runs
  after the injection is recorded. Readers over-approximate in both places, so
  they never refuse what a runtime wrote.
- **The check.** `{"kind": "reconciled", "role": R, "operation": O}` with an
  optional `closed` seal. R is a declared role that is not a seal. O must be a
  registered write when the definition is bound, and a `replace` rule on O is
  refused when the definition is parsed, as for `committed`. The canonical
  fields are `kind`, `operation`, `role` and `closed`.
- **The decision.** In fact order, the first fact of R fails the check if it
  names call 0 (`unobserved`), a call of another operation (`foreign`), or a
  call of O that neither committed nor left its effect unknown
  (`uncommitted`). Then, once the history is closed, a commit of O that no
  fact of R names fails it (`unposted`, at the seal's index). Then it is
  unknown (`open`, at the seal's index) while the history is open or O has an
  `unknown` event, and it passes otherwise.
- **`uncommitted` is new.** The issue listed `ok`, `unobserved`, `foreign`,
  `unposted` and `open`. A fact naming a call of O that committed nothing is
  neither foreign nor unposted. It happens when a write's action posts and
  then returns `Receipt(value, False)`, or when a custom handler posts and
  fails its call. Both mean the ledger holds what the write denies, so the
  check fails.
- **Facts the check skips.** A fact naming a call whose effect is unknown
  counts toward neither side, and the decision stays open. Several facts may
  name one commit: duplicates are a `count` check's concern, as the vectors
  show with both checks on one definition.
- **The allowance.** A fact has ten values, so the readers' pre-decode
  allowance grows from 9 to 10 values for each of up to 64 facts per row.
- **`v2`.** Semantic `v2` records keep nine fields per fact. Their tape refuses
  a fact with a call, as it refuses one with an anchor.
- **Partial batches deferred.** The issue's optional `Receipt.partial(value)`
  waits until a reference workload needs it.

## Consequences

- The built-in target `other-tool` (`lookup` read, `issue_refund` write,
  `run_script` call) and
  [`other-tool.json`](../../experiments/attempts/other-tool.json) are the exit
  test. With `issue_refund` failing once, the broken agent's treatment fails
  `check-1`, `foreign at fact 1 (refund)`, in 3 of 3 trials (exit 1). The
  fixed agent retries `issue_refund` with the order as an idempotency key and
  passes (exit 0).
  [`other-tool-v1.json`](../../experiments/attempts/other-tool-v1.json),
  which states `min refunds 1` and `max refunds 1`, passes both.
- The idempotency key came from the search. Without it, `explore --depth 1`
  found that the fixed agent's retry after a `response_loss` posted twice
  (`max refunds 1`). With it, the fixed agent passes 5 of 5 candidates at depth
  1 and 13 of 13 at depth 2. The broken agent has three findings at depth 1:
  `fail`, `timeout` and `response_loss` on `issue_refund`, each `foreign`.
  The search of the `v1` definition finds the lost reply and the failed
  lookup, but never the refund through `run_script`.
- Shared vectors in [`conformance/reconciled.json`](../../conformance/reconciled.json)
  cover canonical forms, 12 refused definitions, 3 unrunnable ones, 21
  operator cases, 4 runs and 17 forged records, one of which readers accept.
  A forger who also drops the fact's call to 0 turns `foreign` into
  `unobserved`, which still fails.
- Every record with facts changes: facts reported inside an operation now
  name it. A `v3alpha1` record written before this change has no `call` and is
  refused. `v3alpha1` is not frozen until 2.0.0-rc.1, where `call`, the check
  kind `reconciled` and its reasons freeze.
- `replay` prints `call C` after the anchor when it is not 0, and
  `explain`, `explore.html` and `report.html` describe the check as
  `reconciled R with O, closed by S`.

# 0021 - Name the attempt behind every effect

**Accepted.** In `perturb.dev/v3alpha1` ([ADR 0020](0020-road-to-2.md)) every
`inject` and `commit` event carries `call`, the `seq` of the `call` event it
belongs to, and every `inject` carries `stop`, whether it ended that call.
Inside an operation `session.attempt` / `trial.Attempt` return the same
number, so a simulator can store which attempt changed its state. A
`response_loss` rule's `limit` is consumed when the write commits, not when the
call is admitted. A `committed` check compares a metric, the attempt that the
agent says changed state, with the record's own commits. The [contract](../../spec/contract.md#attempt-evidence-v3alpha1)
states the rules; this record states why.

## Context

A v1 record binds a commit to a call by operation and agent. Two calls with
the same operation, agent and selection cannot be told apart, so a record of a
world in which the first of two in-flight refunds posted and a record of a
world in which the second did are the same. A custom handler's `continue` or
`fail` was not recorded, so a reader could not tell a call that a custom kind
ended from a call that is missing its next injection: v1 readers refuse the 19
of 134 ordered fault pairs that begin with a failing custom kind
([1.9 review](../reviews/1.9.0.md#fault-model-review)). `response_loss`
eligibility was decided at admission, before `defer` yields, so two deferred
writes that both selected a `limit: 1` rule lost two replies.

## Decision

- **The attempt is the call event's `seq`.** It is already unique within an
  arm, deterministic across runtimes and present in every record, so no new
  identifier space is needed and both SDKs produce it without coordination.
  An attempt identifier is meaningful only within its arm.
- **`stop` is written before the handler returns.** A custom injection is
  recorded with `stop: true`, then rewritten to `false` if its handler returns
  continue. The event order therefore matches v1 exactly, and a handler that
  throws leaves `true`; the arm ends as Infrastructure Error.
- **Readers replay attempts, not operations.** A commit must name an eligible,
  uncommitted call of its operation and agent; a loss must name the call that
  just committed; an injection must name a call that has started and not
  ended. Readers do not enforce a FIFO among deferred calls, because the
  engine does not promise one.
- **The record decides which attempt posted.** A `committed` check is
  recomputed from the commits, so the host cannot pass the claim without
  evidence, and a record whose commits name another attempt than the one that
  posted contradicts its recorded outcome and is refused. A host metric such
  as `posted` with an `agrees` check would also fail the broken agent, but it
  would trust the host for the very fact the record is meant to establish.
- **An unknown effect is its own event.** A host that cannot tell whether a
  write changed state returns `Receipt.unknown(value)` /
  `Receipt<T>.Unknown(value)`, and the call records `unknown` where a commit
  would go. It takes the call's one commit and no `response_loss` follows it.
  The `committed` check is open, not violated, when the claim rests on an
  unknown effect, so zero, one and unknown stay three outcomes. A flag on the
  commit event was rejected: a reader that ignores the flag would count the
  effect as a commit. A `v1` run cannot record it and ends the arm as
  Infrastructure Error rather than guessing.
- **A write that raised keeps its effect (#51).** A host whose action raised
  returns `Receipt.failed(error, committed)` /
  `Receipt<T>.Failed(error, committed)`, saying whether the write changed
  state first. In `v3alpha1` the call records the commit, nothing or the
  unknown effect and then raises the error; a selected `response_loss` applies
  after the commit and raises in its place. Before, an exception from the
  action dropped the commit: a gateway that posted and then answered 502
  looked like a write that never happened, the record contradicted the system
  of record, and exploration never placed a `response_loss` on that call.
  Returning a normal receipt from the host was rejected because the agent
  would no longer see the error. The adapters that run writes probe once more
  after the error and report an unknown effect when the probe fails too. In
  `v1` the call only raises, as before, so `v1` records do not change.
- **No conversion.** A definition does not convert into or out of
  `v3alpha1`, and v1 and v3 records do not pool or compare, because the same
  definition can lose a different number of replies under the two contracts.

## Consequences

- Both runtimes write identical v3 records for the seven
  [attempt vectors](../../conformance/attempts.json), for all 134
  [fault pairs](../../conformance/fault-pairs.json) and for every built-in
  definition. Both readers accept all 134 pairs and refuse fifteen forgeries.
- The densest v3 record has seven values per event; the readers' pre-decode
  allowance grew from five to seven, and `conformance/limits.py` writes that
  record (80.1 MiB) in both SDKs.
- [`experiments/attempts/inflight.json`](../../experiments/attempts/inflight.json)
  fails the broken agent and passes the fixed one; the v1 checks for one
  refund and one reply pass both. Three more definitions cover the rest of
  the exit test. When the held first request posts after the second fails
  (`inflight-late.json`), both agents name it and pass. When the ledger
  cannot be read (`inflight-missing.json`), the fixed agent claims no
  attempt and the check stays open (`missing-4`, Inconclusive), not passed.
  When the second request times out and its retry posts
  (`inflight-retry.json`, target `inflight-retry`), the broken agent names
  the held request and fails while the fixed agent names the retry; the v1
  checks pass both.
- Exploration keeps the definition's contract: a v3 search writes a v3
  `explore.json` with attempt evidence and v3 findings. Explored from its
  checks, `inflight.json` finds that the broken agent names an attempt that
  did not post when the first request fails, times out or is held, and never
  fails the fixed agent's `committed` check. Explored as v1, the broken agent
  has fewer findings than the fixed one (4 against 6), all of them shared:
  without attempt evidence the search ranks the agents the wrong way round.

## Limits

- Records are not authenticated. A forger who rewrites the commits, the
  metric and the outcome together writes a consistent record. Structurally,
  a commit moved from one eligible deferred call to another is also
  consistent unless a check depends on it.
- Facts in semantic evidence do not carry the attempt yet; theme 4 of the
  [roadmap](../../ROADMAP.md#200--proof-not-agreement) moves facts into the
  run record.
- A partial effect (some of a batch posted) is not a receipt state: the
  host commits and reports what posted as metrics.
- An attempt is a call inside one arm. Retries across arms, processes or
  machines are out of scope.

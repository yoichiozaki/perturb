# 0066 - Redelivery and same-site placement

**Accepted.** In `perturb.dev/v3alpha1` a built-in kind `redeliver` delivers a
write's request twice, and a search that extends a candidate whose last fault
continued its call tries that same call again with effects of a later phase
([#82](https://github.com/yoichiozaki/perturb/issues/82)). `perturb.dev/v1`
and the `perturb.dev/v2` semantic records are unchanged.

## Context

- "Our transport delivers twice and the second copy lost its key. Each fault
  alone is harmless." A consumer that deduplicates by idempotency key and
  treats a keyless message as new posts a refund twice only when both happen
  to one message. Nothing could deliver a request twice, and a record could
  not show two commits of one call.
- A search extended a passing candidate only at calls made after its last
  injection. A fault that changes what is sent and lets the call go on, such
  as a custom kind that drops a key, could therefore never meet a second
  effect at the same call, even one that acts later in the call.

## Decision

- **The kind.** `redeliver` acts on writes, in the dispatch phase, and only
  in `v3alpha1`. It takes the usual filters and no `ms`, `value` or `calls`.
  It is refused beside a `replace` rule on the same operation, as
  `response_loss` and `late` are. A host that registered a custom kind named
  `redeliver` must rename it.
- **The call.** The injection is recorded with `stop` false and `exposure`
  `ineffective`, and the call goes on to its other effects. Then its action
  runs and, if it returned a receipt, runs again at once, under the same
  attempt; the injection becomes `applied` when the second delivery starts.
  The agent receives the first delivery's result: the second's exception or
  receipt error is dropped, as a transport's duplicate reaches nobody. A
  second delivery that returns no receipt is a host defect, so the arm ends
  as Infrastructure Error.
- **The record.** Both deliveries run before either is recorded, so the
  second effect event follows the first at once: the first delivery's
  `commit` or `unknown`, then the second's, then a selected `response_loss`,
  which acts after the last delivery when either committed. A cancellation
  during either delivery records neither, as for any write cancelled inside
  its action.
- **Phases.** A `redeliver` rule keeps the dispatch phase open, as a custom
  kind that continues does
  ([ADR 0023](0023-phases.md)): a later `late`, `redeliver` or custom
  dispatch rule, or an earlier custom dispatch rule, that could act on the
  same call is refused before any arm runs. A `late` rule before it ends the
  call first and is allowed.
- **Readers.** A call may have a second `commit` or `unknown` only right
  after its first and only when it has a `redeliver` injection, which two
  require to be `applied`. A later stopping injection on that call, other
  than `response_loss`, requires it `ineffective`. A call with one effect
  event or none cannot show whether its second delivery ran, so both
  exposures are accepted there.
- **Same site.** In a `v3alpha1` search, after a candidate passes whose last
  fault's injection continued its call in every treatment (`stop` false), the
  candidate's frontier starts with that call, listed in `boundary.calls` with
  `phase`, that fault's phase. Only effects of a later phase are tried there,
  in the order `admit`, `dispatch`, `response`, `acknowledge`. The phases of
  custom kinds come from the record's registered kinds, so readers rebuild the
  same frontier. A `delay` counts only in a definition with `domains`, where it
  moves the virtual clock and can change which path the agent takes; without
  the clock a delay changes nothing the next effect sees. The search places
  `redeliver` only where the definition names it, at a write that committed in
  every arm, as it places `late`.

## Consequences

- The built-in target `delivery` (`send_refund` write) and
  [`experiments/delivery/refund.json`](../../experiments/delivery/refund.json)
  are the exit test. Its host registers the custom kind `lost_key` (`admit`):
  the handler notes the attempt and continues, and the transport sends that
  attempt's request without its key and reports the effect applied. The
  command lines read a definition of a built-in target with the kinds its host
  registers. With both faults the broken consumer posts twice (exit 1) and
  the fixed one, which deduplicates by order, once (exit 0). Each fault alone
  passes both. A depth-2 search of the broken consumer finds `lost_key` then
  `redeliver` on `send_refund` #1, only through the same site; a depth-1
  search passes it.
- Negative controls: [`refund-v1.json`](../../experiments/delivery/refund-v1.json)
  cannot state `redeliver`, and its depth-2 search passes the broken consumer;
  the mutation that removes the same-site entry lets the `v3alpha1` search
  pass it too.
- Existing `v3alpha1` searches can change. A search whose last fault continued
  its call, such as a `defer` in a gather, now lists that call again and may
  run more candidates. In the shared boundary vectors no new candidate ran,
  but four searches count more `incompatible` placements: `response_loss`
  offered at the same call of a read or of a write that did not commit in
  every arm. A `v3alpha1` `explore.json` written before this change whose
  search continued a call no longer verifies: explore again. The 134 fault
  pairs do not change.
- The issue proposed the omission counts `same_phase`, `masked` and
  `already_seen`. An effect of the same or an earlier phase is not part of
  the same site's space, as an effect that does not match a site is not part
  of that site's, so nothing is omitted and no count is added; a fault set
  run before is skipped as it always was.
- The issue asked to put same-site placement behind `--same-site` if
  `integrations/agents/safety.json` grew more than 2.5 times. That definition
  is `perturb.dev/v1`, which has no same-site placement, so it does not grow
  and there is no flag.
- The issue's second story, a `delay` and a `response_loss` on one write
  against a five-second deduplication cache, is not expressible: a `delay`
  acts in `admit`, before the request is sent, so it cannot separate two
  deliveries. Two deliveries with time between them need a `redeliver` that
  waits, which this change does not add.
- Shared vectors in [`conformance/redeliver.json`](../../conformance/redeliver.json)
  hold 6 refused definitions, 4 that cannot run, 10 runs and 9 forged
  records, and [`conformance/explore-same-site.json`](../../conformance/explore-same-site.json)
  7 searches and 9 forged explorations, which the three runtimes check. Each
  forgery that changes an exposure or a stop states the outcome and verdict
  that exposure implies, so only the redelivery rule refuses it.

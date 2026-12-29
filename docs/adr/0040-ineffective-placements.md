# 0040 - A placement that changed nothing is not a gap

**Accepted.** In a `perturb.dev/v3alpha1` search, a candidate whose every
treatment changed nothing is `ineffective`: neither a pass nor an incomplete
candidate. It is not extended, it does not make the search incomplete, and the
boundary counts it in `ineffective`. A search passes only when at least one
candidate passed. Python, C# and TypeScript implement it natively and write
the same bytes ([#50](https://github.com/yoichiozaki/perturb/issues/50)).

## Context

A `v3alpha1` record states what each injection did ([ADR 0022](0022-exposure.md)):
`applied`, `ineffective` or `unknown`. A rule that fired but never applied is
`unexposed-N`, and a treatment with such a rule is Not Exercised, so its
candidate was `incomplete` ([ADR 0025](0025-search-boundary.md)). One cause of
`unexposed-N` is a gap in the evidence: an adapter that never reported a
custom effect, whose exposure stays `unknown`. The other is not a gap at all:
a `defer` held a call that no other call was waiting to overtake, so holding
it changed nothing, and the runtime records `ineffective`.

The second case made correct agents look unfinished. With fixed agents,
`experiments/stock/hold.json` explored 55 candidates and left 10 incomplete,
every one a deferral recorded `ineffective`; `inflight.json` left one to four,
depending on depth. Each such search exited 3, and `compare-search` reported
"N later candidates did not finish with evidence" for a search that had
finished. A team learns to ignore exit 3, which then hides the real gaps.

Dropping those placements from the search is not an option. Whether a
deferral changes anything is known only after the arm ran, and a reader must
be able to see that the placement was tried.

## Decision

- **Candidate verdict.** A `v3alpha1` candidate is `ineffective` when every
  control passed and every treatment changed nothing: each is Not Exercised
  only because of `unexposed-N` issues, and every injection of those rules in
  that treatment was `ineffective`. An `unknown` exposure is a gap, so such a
  candidate stays `incomplete`. A `v1` record does not state exposures and
  never has an `ineffective` candidate.
- **Search.** An `ineffective` candidate is not extended, like an incomplete
  one, and its fault set is not a finding. It does not make the search
  incomplete. The search verdict is `violation` for a finding, else
  `incomplete` for an incomplete candidate, an unfinished search or no
  candidate that passed (none ran, or every one changed nothing), else
  `passed`.
- **Boundary.** `boundary.ineffective` follows `incomplete`, and `attempted`
  is the sum of the four verdict counts.
- **Reader.** A reader refuses a candidate labelled `ineffective` unless its
  issues are all `unexposed-N`, its treatments are 0 passed, 0 failed and
  `trials` missed, and no exposure is `unknown`, and refuses a candidate with
  those properties under any other label. Because each candidate rule targets
  one call and is injected at most once per treatment, these aggregate counts
  decide the per-treatment rule. The evidence must be trial 1 with a passed
  control and a treatment that changed nothing.
- **Comparison.** `compare-search` treats `ineffective` as a status like any
  other: an earlier finding that is now `ineffective` is `unresolved`. It is
  no reason for `incomplete` by itself, but a later search in which every
  candidate changed nothing gives the reason "every later candidate changed
  nothing".
- **Reports.** The CLIs print "N placement(s) changed nothing" in the boundary
  line. `explore.html` labels such a candidate "Changed nothing", offers it as
  a filter, and counts it in its own column.

## Consequences

- `hold.json` with the fixed agent now passes: 45 passed, 10 ineffective.
  `inflight.json` at depth 1 has 6 passed, 2 violations and 1 ineffective.
  `inflight-missing.json` still has 7 incomplete candidates, because six of
  its treatments missed a `committed` check's evidence.
- A `v3alpha1` `explore.json` written before this change, with such a
  candidate labelled `incomplete` and no `boundary.ineffective`, is refused.
  Explore again to regenerate it; `v3alpha1` is unreleased and may change.
- `conformance/boundary.json` gains a search of `hold.json` and four
  forgeries: an ineffective candidate called incomplete, a missed one called
  ineffective, an ineffective one with an unknown exposure, and one without
  evidence. `conformance/compare.py` checks that six definitions compare with
  themselves as passed while `inflight-missing.json` stays incomplete.

## Not done

- The attach harness writes `v1` definitions ([ADR 0037](0037-attach-an-existing-agent.md)),
  so a harness search cannot report an ineffective placement yet.
- A custom fault handler that knows its effect cannot act can still only
  continue and let its adapter report `ineffective`; it cannot decline the
  placement before the arm runs.

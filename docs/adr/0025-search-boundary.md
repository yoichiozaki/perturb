# 0025 - A search states its boundary, and readers replay it

**Accepted.** A `perturb.dev/v3alpha1` `explore.json` records the space its
search covered and what it left out, by reason, and both SDKs verify that
record by replaying the search from it
([#38](https://github.com/yoichiozaki/perturb/issues/38), slice A;
[ADR 0020](0020-road-to-2.md)).

## Context

`explore.json` listed the candidates that ran, `complete`, and the calls
that only some trials made (`varied`). It did not say how many fault sets the
search could have run, how many it skipped as supersets of a finding, how
many a budget or a stop left unrun, or which placements no effect fitted. A
search cut by its budget after two candidates and a search that ran all nine
looked alike apart from `complete`, and a reader could not tell whether a
claimed count was true: nothing in the file let it be recomputed. A count
stated by the producer and trusted by the reader is a claim rather than
evidence.

A first design that serialized only counts failed review: a forger can keep
them consistent with each other (eligible 2, attempted 2, budget 0, complete
true, passed) while the candidates show a cut search. Counts are only
evidence if the reader can derive them.

## Decision

- **The boundary is derived.** A `v3alpha1` `explore.json` has `boundary`,
  after `varied`, holding the inputs of the search and its counts:
  - `kinds`, the registered custom kinds in ordinal order, which decide the
    effects offered;
  - `baseline`, the control and treatment rows of the definition's first
    trial, in `run.json` row shape;
  - `calls`, the sites of each frontier: `after` (0 for the control,
    otherwise the 1-based candidate that was extended), `operation`, `agent`,
    `invocation`, `capability`, `committed`, `concurrent` and `offers`;
  - `eligible`, `attempted`, `passed`, `violation`, `incomplete`, `exposed`
    and `omitted` {`incompatible`, `superset`, `varied`, `budget`,
    `stopped`}.

  `eligible = attempted + superset + budget + stopped`. `incompatible`
  (distinct fault sets that would place an effect where it cannot act on a
  call of its operation and agent, unless the same set is also proposed where
  it fits) and `varied` (calls
  only some trials made) lie outside `eligible`. `budget` and `stopped` count
  the distinct fitting fault sets the search still had to propose when it
  ended, other than those already run and supersets of a finding; which of
  the two depends on whether `budget` candidates ran.
  `exposed` counts candidates with at least one treatment in which every
  rule's injection was applied; each candidate states that number as its own
  `exposed`, after `exposures`.
- **Readers replay.** Python `perturb.reporting.read_exploration(path)`, C#
  `Exploration.Parse(utf8)` and `perturb verify-search <explore.json>` in both
  CLIs verify a `v3alpha1` exploration in four steps. Each candidate's
  evidence is read as a trace of its faults and must agree with its verdict,
  treatments and exposures. The calls listed for each frontier must be those
  its evidence made after its last injection, in order, apart from the varied
  ones, and a committed site needs a commit: the baseline's control for the
  first frontier, a passed candidate's treatment for the others. With one
  trial that row is every arm of the frontier, so a site that committed there
  must also be listed as committed. An operation that a `replace` fault names
  is a read, and one that a `response_loss` fault names, or that commits or
  leaves an unknown effect anywhere in the evidence, is a write, because the
  runtime refuses anything else; its calls must state that capability. The
  search is then replayed with the same skeleton the producer uses: the k-th
  fault set it proposes must be candidate k, and nothing may be left to run
  unless the document says so. Last, the document re-serialized from what
  was derived must equal the input, compared as JSON text, so a count written
  as `7.0` or `true` is refused as C#'s typed reader refuses it. Counts,
  `complete`, the verdict and the findings are therefore recomputed, never
  trusted. The site facts the replay starts from are another matter (see
  Limits).
- **One skeleton.** The producer and the reader share the frontier queue,
  the deduplication of fault sets and the superset and incompatibility
  accounting (`_Search` in Python, `Runner.Search` in C#), so they cannot
  disagree about what a search proposes.
- **v1 is unchanged.** A `v1` `explore.json` has no `boundary` and no
  `exposed`; the schema forbids both there, and the readers refuse a `v1`
  exploration rather than verify it without a boundary.

## Consequences

- [`conformance/boundary.json`](../../conformance/boundary.json) holds five
  searches of [`inflight.json`](../../experiments/attempts/inflight.json):
  cut at a budget of 2 (eligible 9, attempted 2, budget 7), complete at depth
  1 (9 of 9), the same with one trial, at depth 2 (24 of 36, 12 supersets of
  findings, 16 incompatible placements), and the broken agent (10 of 10).
  Both SDKs write them byte for byte and each reads the other's.
  Twenty-seven forgeries edit them; both readers and both CLIs refuse every
  one with exit 2. Among them are the balanced forgery above, a hidden
  control call, a dropped baseline, reordered candidates, an `exposed` above
  the applied count, a committed write relabelled as a plain call, a commit
  left unclaimed in a one-trial search, and counts written as `9.0` or
  `false`.
- The control frontier is checked against evidence: without `baseline` a
  forger could drop a control call from `calls`, together with the
  candidates on it, and claim a complete search. Disabling only the baseline
  check makes both readers accept that forgery, and likewise for the
  capability, one-trial commit and type checks and their forgeries.
- `explore.html` states the boundary and, for an unfinished search, how many
  eligible fault sets it left unrun.
- The `explore.json` reader adds a pre-decode structure check sized to the
  exploration, and reads at most 96 MiB, like a record.

## Limits

- **Some site facts are trusted.** No event records whether a call ran in a
  gather (`concurrent`) or which kinds its adapter offered (`offers`). With
  several trials the reader holds one row per frontier, so it cannot tell
  whether a call that committed there committed in every arm (`committed`),
  or whether a call it made was missed by another trial (`varied`). The
  capability of an operation that no fault names and that never commits is
  also unchecked. Misstating such a fact removes placements from the replay,
  and with them any findings there, while the search still replays as
  complete. A code review of this slice reproduced it: exploring
  `inflight.json` with the broken agent at depth 1 finds `fail`, `timeout`
  and `defer` on the first refund. Moving that call into `varied`, clearing
  `concurrent` on the second, and keeping only the candidates the reduced
  replay proposes gives a file that both readers accept as a complete pass.
  So `verify-search` shows that the boundary, the candidates and the verdict
  follow from the stated sites and the evidence. It does not yet show that
  the stated sites are the calls the agent made in every arm.
  [#42](https://github.com/yoichiozaki/perturb/issues/42) records these
  facts on each `call` event and keeps every arm a frontier is derived from,
  so they become evidence.
- `incompatible` is a diagnostic, not a guarantee that every definable
  experiment was considered: the search places only the effects the
  definition and the registered kinds offer, as before.
- Same-site combinations of compatible phases are not yet explored, so
  `eligible` does not include them. That is slice B of #38 (1.17).
- Replay proves the record is consistent with its evidence. It does not
  authenticate the evidence, which a forger could fabricate as a whole run;
  that needs signed artifacts (#41).

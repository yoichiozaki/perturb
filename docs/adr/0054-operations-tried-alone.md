# 0054 - Operations tried alone

**Accepted.** A `perturb.dev/v3alpha1` search may name registered operations
whose faults it tries only by themselves. No candidate adds such a fault to
another, and no candidate that holds one is extended. The record states the
operations in `boundary.alone` and counts the combinations it left out in
`boundary.omitted.alone`. A reader replays the search with them
([#72](https://github.com/yoichiozaki/perturb/issues/72)).

## Context

- The attach harness ([ADR 0037](0037-attach-an-existing-agent.md)) faults two
  kinds of operation. Its seams, such as the model, are operations that an
  adapter observes on every turn. Its tools are the operations the agent
  chooses. A seam fault combined with a tool fault multiplies the search
  without finding anything new: the seam fault already ends or reshapes the
  turn.
- So the harness ran two searches, called stages. The first tried every fault
  alone, at depth 1. The second combined the tools' faults up to the depth,
  with what was left of the budget. Each stage had its own control, budget and
  boundary. Nothing in either record said that the two belonged together.
  `compare-search` could compare one stage with another stage but not with
  the pair.
- A search that skipped some combinations without saying so would look
  complete to a reader while it had not tried those sets. A count that the
  reader cannot recompute would be the host's word.

## Decision

- `explore(..., alone=)`, `ExploreAsync(..., alone:)`,
  `explore(..., { alone })` and `perturb explore --alone OP` (repeatable) take
  registered operations. A name nothing registered is refused before any arm
  runs, and so is any name in a `v1` search, whose record has no boundary to
  state it.
- The search places a fault on such an operation only on the empty prefix, at
  the control's calls, as it places any other fault there. If a frontier with
  a non-empty prefix would add a fault on one, the search counts that set and
  does not propose it. Before that it checks whether the effect could act
  there: a set where it could not is counted as `incompatible`, as before. A
  candidate that holds a fault on one of these operations is not extended,
  whatever its verdict.
- `boundary.alone` lists the operations in ordinal order, after `calls`, and
  every `v3alpha1` exploration writes it, empty when the search named none.
  `omitted.alone`, after `varied`, counts the distinct sets the search did not
  propose for this reason. These sets are outside `eligible`, like
  `incompatible` and `varied`: the search never proposed them. The sets that
  would have extended a candidate holding such a fault are not counted. Like
  those past the depth, the search never discovered them.
- A reader takes `boundary.alone` as a host setting, like the depth and the
  budget. It accepts only registered names, each once, in ordinal order. It
  replays the search with them and refuses a list that changes the candidates
  or the counts. A list that changes neither describes the search as well as
  the one it used: on `hold`, adding `release` to `stock` changes nothing.
- The size bound of [ADR 0048](0048-search-record-bounds.md) now reserves nine
  digits for each of fourteen counts.

## Consequences

- One search tries the seams' faults alone and combines the tools', with one
  control, one budget and one boundary. Part 4 of #72 replaces the harness's
  stages with it ([ADR 0056](0056-harness-cases.md)).
- A `v3alpha1` `explore.json` written before this change lacks
  `boundary.alone` and `omitted.alone`, so readers refuse it: explore again.
  `v1` explorations do not change.
- On the built-in `hold` definition at depth 2, trying `stock` alone runs 22
  candidates instead of 55 and counts 12 sets in `omitted.alone`. On the
  `inflight` definition, trying `refund_status` alone runs the same 24
  candidates. The 12 sets that were supersets of a finding become
  `omitted.alone`, because a set on an operation tried alone is never
  proposed. `conformance/boundary.json` holds both searches and ten forgeries
  of the new fields. The three suites read them, and `conformance/compare.py`
  explores both with `--alone` in each command line.

## Alternatives considered

- **Keep two stages and link their records.** A reader would have to join two
  documents whose controls ran separately. The second stage's control could
  differ from the first's, and neither boundary would cover the whole space.
- **Depth per operation.** It is more general, but nothing has asked for a
  model fault combined with exactly one tool fault. A single list is what the
  harness needs, and a reader replays it the same way.
- **Leave the skipped sets uncounted.** The search would look complete while
  it had not tried those sets, and a reader could not tell this search from
  one that found nothing to combine.

# 0086 - Search halt and the work budget

**Accepted.** A `perturb.dev/v3alpha1` search can bound the proposals it
examines, even after it stops running candidates. Its record names what cut
it short ([#85](https://github.com/yoichiozaki/perturb/issues/85), part B).
This amends [ADR 0025](0025-search-boundary.md), [ADR 0048](0048-search-record-bounds.md)
and [ADR 0074](0074-parallel-and-resumed-searches.md).

## Problem

`budget` bounds candidate executions. It charges nothing for a million
proposals that cannot run. Even a search out of candidates to spend still
drained its frontiers to count every omission, ignoring a stop. Abandoning
the count without recording where it ended would let a reader mistake a
partial count for exhaustive coverage. Counting whatever the workers had
prefetched would give a parallel search different evidence.

## Decision

- `work` (`--work N`) is an optional integer from 1 to 1,000,000, per
  search, so per case in a harness. A fresh search without it is unlimited.
  This leaves room for many placements per candidate at the maximum candidate
  budget of 10,000. `v1` refuses the option; neither `v1` nor semantic
  searches gain fields.
- The Python, C# and [TypeScript attach harnesses](0087-typescript-attach-harness.md)
  pass the limit to the same native search they use without it. TypeScript's
  `HarnessExploreOptions.work` is optional. All three hosts accept `--work`
  on `explore`, `accept` and `gate`; an omitted option stays absent so a
  resume inherits the verified limit without changing the workload or prompt
  fingerprints. `gate` still refuses `--resume`.
- Charge one proposal for each site and effect that match by operation,
  agent or domain and are allowed by the site's phase. Charge before testing
  compatibility, `alone`, duplication or supersets, in proposal order, once
  even for an in-flight proposal. A varied call is not a site. At an exact
  limit, checking whether another such pair exists does not construct or
  classify it. With none left, the limit did not cut the search.
- The same cursor serves execution and the drain. Already admitted work
  commits in order up to the cut. A drain runs no candidate. A stop newly
  observed during it ends the count before the next placement. When a stop
  already holds on entry, count at most the rest of the current page of 128
  proposals, starting from proposal one. This keeps small stopped searches'
  exact counts without an unbounded tail. Speculation cannot enter the next
  page ahead of uncommitted results, so one and eight workers give the same
  prefix. Results still commit individually. The work check comes first.
- `explore.json` states `work` when set, and `halt` only at a cut. If the
  count was interrupted, `halt` is `work` or `stop`, even during a budget
  or size drain. Only a stop that interrupts enumeration also records
  `stoppedAt`, the number examined: the host's stop time is not replayable.
  Otherwise `halt` is `budget`, `size` or `stop` when that cause left
  pending candidates. An undecided control with an `aborted` row is a `stop`
  and reruns on resume: the evidence cannot distinguish a host stop from
  another abort. Other non-passing controls have no `halt`. A cut makes
  `complete` false; a finding still takes precedence in the verdict.
- Count only examined placements. `omitted.budget`, `size` or `stopped`
  retains the reason the counted eligible sets did not become recorded
  candidates. There is no `omitted.work`: how many sets the unseen tail
  contains is precisely what we cannot afford to count. No pending set is
  needed for a work cut. `changes.json` sides carry `work` and `halt` when
  present; `stoppedAt` is for replay, not comparison.
- Replay the placements and the drain with the stated `work` and any stop
  cursor. Refuse an unreachable cursor, a missing or different `halt`, or
  disagreement with the resulting boundary. A resume inherits `work` unless
  supplied. Its explicit limit must cover the verified count, **including**
  drain work, but need not cover an unused allowance. Replay through the
  saved candidates, not past their drain: those pending sets may now run.
  Recalculate the size cut with the new settings. A complete search still
  resumes to itself.

## Consequences

An old cut without `halt` must be run again. An uncut search without `work`
keeps its bytes and size threshold. Of the 126 bytes reserved for the
boundary counts, at most 72 can be used: six counts add at most four digits
each, six at most eight each, and two pending counts stay zero. `halt` and
`stoppedAt` need at most 38 of the remaining 54. An explicit `work` is charged
in the skeleton. C# adds overloads rather than removing existing signatures.

[`search-halt.json`](../../conformance/search-halt.json) checks the boundary
and readers, including the seventh proposal of `refund-gate`: with the
reply lost after commit, the broken agent refunds twice and the fixed agent
once. Stopping at six proves neither safe. Replay checks consistency, not
authenticity: a host's stop time and the size of a discarded candidate cannot
be inferred from the evidence it retained. A proposal limit is not a limit
on elapsed time, arm calls or bytes.

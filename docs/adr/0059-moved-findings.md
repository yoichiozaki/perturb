# 0059 - Findings that move between calls

**Accepted.** `perturb compare-search BEFORE AFTER` may classify a later
finding as moved when the agent inserts or removes calls and the finding
corresponds to an earlier finding at the same position in an aligned control
sequence.

## Context

The exact fault set includes each fault's `operation`, `kind`, `agent`,
`invocation`, `ms` and `value`. It deliberately makes `issue_refund #1`
and `issue_refund #2` different findings. If a change adds
an earlier call, exact comparison can call that shift a fixed finding and the
later shifted finding a new regression. That is useful evidence, but it can
also hide a known finding behind a different invocation number and make the
comparison fail when no issue changed.

ADR 0039 already compares exact sets and refuses to decide finding identity
from operation names or other heuristics. Issue 87 adds a narrow, evidence-
bounded correspondence for searches that retained control-call boundaries.

## Decision

- **Identity priority.** Exact fault-set identity is checked before move
  matching. If the later fault set has a violating status in the earlier
  search, classify it as persisting or new exactly as ADR 0039 requires.
  Priority applies when that set was an earlier finding; an earlier passed
  candidate with the exact set does not by itself prohibit a move.
- **Issue subset.** A move is eligible only when the later finding's issue
  set is a subset of the earlier finding's issue set. The subset rule uses
  `check-N` and `unhandled` issues. If the later finding adds an issue, it is
  not moved.
- **Call correspondence.** Both searches must have a boundary. For each,
  take every `kind=call` event in the first control trial of
  `boundary.baseline`, in event order, and form its `(operation, agent)`
  sequence. Compute a longest-common-subsequence correspondence between
  those sequences. Any LCS alignment may be used if one alignment establishes
  correspondence for every fault in the two findings.
- **One alignment.** A finding does not collect separate correspondences:
  all of its faults must fit one alignment of the earlier and later control
  sequences. Separate pairings cannot combine unrelated calls into a move.
- **Fault matching.** The findings must have equal fault counts. Sort each
  finding's faults by (`operation`, `kind`, `agent`, `ms`, `value`, `calls`,
  `invocation`) and pair them in that order. Each pair must have the same
  `operation`, `kind`, `agent`, `ms`, `value` and `calls`, and at least one pair
  must have different invocations. Each fault must identify a call in its
  side's control sequence by `operation`, `agent` and `invocation`.
- **Alignment test.** Map fault pairs to call-position pairs and deduplicate
  identical pairs. Sort by earlier position, then later position. Both
  coordinates must strictly increase and paired calls must have equal
  `(operation, agent)`. The sum of the LCS lengths of all gaps before,
  between and after these pairs plus the number of distinct pairs must equal
  the LCS length of the whole sequences. This admits any maximum alignment
  containing every pair, including several faults on the same pair of calls.
- **Claiming.** A later finding may claim at most one earlier finding. Claims
  are considered in BEFORE finding order, and each earlier finding is claimed
  at most once. For an earlier finding,
  choose the eligible unclaimed later candidate with the lexicographically
  smallest invocation tuple in the candidate's existing fault order, breaking
  ties by later finding number. Tuple comparison is deterministic and is not
  a similarity score.
- **No boundary.** If either search has no boundary, no move is
  inferred. The existing exact, masked, unsearched and new classifications
  remain unchanged.
- **Persistence and output.** A moved later finding is persisting: it does not
  contribute a new finding or change the comparison verdict. `changes.json`
  reports it in `moved`, with the later `finding` and `faults` and an
  `earlier` object containing the earlier `finding` and `faults`. Its `before`
  is the claimed earlier finding's status, `violation`. JUnit marks
  it skipped. A claimed earlier finding is excluded from both fixed and
  unresolved.

## Consequences

A call added before a failing call may move the finding to the next invocation
without turning it into a new regression. The result explicitly names both
findings and fault sets, so a reviewer can inspect the shift.

The two-findings-on-one-operation case follows from rule 2: exact identity
takes priority over move matching. Before, the findings are `{refund#1}` and
`{refund#2}`. After a harmless refund is inserted first, the violations are
`{refund#2}` and `{refund#3}`. `{refund#2}` persists by identity and cannot
also be claimed by a move; `{refund#3}` is new, `{refund#1}` is fixed, and the
comparison exits 1.

If no move exists, or a move would add an issue, the later finding follows
the normal exact, masked, unsearched and new classification rules.

The boundary remains the evidence boundary. A call with no corresponding
aligned control call cannot be moved. A lost call still follows the lost-call
rules in ADR 0039.

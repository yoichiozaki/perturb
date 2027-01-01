# 0090 - Reference rules for exploration

**Accepted.** The reference interpreter computes a scripted `v3alpha1`
search from [R-SEARCH-1 to R-SEARCH-17](../../spec/contract.md#numbered-rules).
Each SDK must produce that `explore.json` and its reader must refuse the
forgeries ([#94](https://github.com/yoichiozaki/perturb/issues/94), slice 4;
[ADR 0029](0029-reference-interpreter.md), [ADR 0088](0088-reference-rules-facts.md)).

## Context

A search can lose a finding without changing a single run. For example, the
seventh placement on the refund gate loses the reply to a committed refund.
A cutoff at six shows neither a defect nor safety. If all three searches
charge for the wrong placements, comparing their records will not tell us.
Nor will a reader that uses the same enumeration as its writer.

## Decision

- [`search_oracle.py`](../../conformance/search_oracle.py) uses only the
  standard library and the [run oracle](../../conformance/oracle.py). It runs
  the original controls alone, then the paired arms of each candidate. The
  script can change in trial two, in both arms, to expose a varying call, a
  varying ordinal or a violation first seen in that trial.
- Enumerate serially. The result of speculation must be the record of the
  ordered commitments, not the work the workers happened to finish. A lasting
  timeout can already be running when its single timeout becomes a finding;
  the later result counts as a superset, never as another candidate. The
  serial model tests this without another parallel scheduler.
- Count proposals before fit and deduplication. In particular the three
  engines consider **every** registered kind at the automatic position, even
  if it was not offered. An explicit declaration of that kind proposes it
  again, this time without requiring an offer. Both cost work; a set admitted
  by the second is not also incompatible. The older text described only the
  placements tried, not the two proposals.
- Preserve the frontier of a passing candidate even if recording it uses up
  the budget. With several trials keep the later rows of every extended
  candidate, including one with no site after its injection. A resume uses
  the saved controls and candidates, but not the old drain. Counting calls
  of the script in serial searches detects accidental re-execution even
  when it would give the same rows.
- Compare decoded records, excluding only the `perturb.*` provenance
  entries. Test hosts keep a `workload` label. A reduced byte bound tests
  the size cut away from the platform-specific difference in those entries.
  The oracle accepts its own earlier results as checkpoints. Each SDK first
  verifies the checkpoint with its ordinary search reader.
- Each numbered rule has a wrong implementation. The generator keeps the
  smallest changed record for each rule a reader can refute. A standalone
  file cannot prove what the earlier search was (R-SEARCH-15) or how large
  an unrecorded candidate would have been (R-SEARCH-17). Test these two
  decisions by running the search, not by demanding that readers guess.

## Evidence and correction

[`search-oracle.json`](../../conformance/search-oracle.json) holds 40 curated
and 12 sampled searches on 14 existing scripts, with 15 forgeries. Under
one [definition](../../experiments/explore/refund-gate.json) the broken
agent has one finding in 11 candidates: the ledger holds two refunds. The
fixed agent has one refund after the same loss and passes all 17 candidates.
At depth one and `work: 7` the cut cannot hide the broken agent's finding.

`search/late-identity` found a disagreement. A definition names `late`
on the first and second invocations of `issue_refund`, with `calls` 1 and 2.
The search places **both** waits at the first committed write. With depth
and budget one, the drain therefore counts six pending sets and seven
eligible. TypeScript omitted `calls` from its fault key and counted five
and six. It also refused the correct search on replay. The TypeScript
search and its reader now include `calls`, as Python and C# already did.
No schema or public API changed. Rerun any affected TypeScript search
before resuming or comparing it.

The three new common-mode controls change which trial shows a violation,
whether automatic registered kinds cost work and whether a changed budget
loses the saved work limit. Each names its rejecting case. The [status
log](../development-status.md#reference-rules-for-search-94-slice-4)
records the native test and mutation results.

## Limits

This is not a reference for real scheduling, cancellation, adapter offers
or arbitrary host code. It models placement of `late`, `redeliver` and
`outage` in the drain but initially refused to run those candidates. [ADR 0091](0091-reference-rules-effects.md)
adds their execution to the run oracle. The existing hand-written searches, including
the parallel, size, stop and resume tests, remain in force. `v1` has no
replayable search boundary and is outside this interpreter.

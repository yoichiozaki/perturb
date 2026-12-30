# 0048 - A search bounds the records it writes

**Accepted.** A `perturb.dev/v3alpha1` search writes its `explore.json`
compact and stops before a candidate would take it past what a reader reads; a
finding is written so that `run` reads it, or refused; and the readers bound a
candidate's counts, issues and varied calls by what the runs can show
([#62](https://github.com/yoichiozaki/perturb/issues/62)). This amends
[ADR 0025](0025-search-boundary.md).

## Context

- A candidate's counts were bounded one by one. Three trials of a caught
  `fail` at depth 1 still verified with `passed` 3 after `exposures[0].applied`
  and `exposed` were edited from 3 to 1, and an extra `missing-99` issue was
  accepted with one check. C# added `failed`, `missed` and `passed` before it
  checked their bounds, so `failed` = `int.MaxValue` and `missed` = 1 wrapped.
  Python also accepted issues in another order than the first trial shows, and
  with one trial, issues that no arm shows.
- `varied` was bounded by `(budget + 1) * max_calls`, which bounds the listed
  sites, not the calls only some trials made: with `trials` 3, `max_calls` 1
  and `budget` 1, a control whose trials call as `a1`, `a2` and `a3` lists
  three varied calls, and Python's reader refused the search it had written.
- `finding-N.json` was always indented. One operation with `fail`, 24 roles of
  64 characters and 32 `permits` checks is a 57,122-byte definition whose
  first finding takes 68,940 bytes indented, past the 65,536 that `run` reads.
- `explore.json` was indented too (reference application A: 336 KiB instead of
  149 KiB) and unbounded, so a wide search could write a document that no
  reader accepts.
- C# derived a candidate's design through the definition parser, which applies
  the 64 KiB input bound, so a search of a definition near the limit threw
  `FormatException` on its first finding while Python and TypeScript went on.

## Decision

- **Compact records.** A `v3alpha1` `explore.json` is written without
  whitespace; a `v1` one stays indented, as before.
- **The size of the record ends a search.** While it searches, a `v3alpha1`
  search tracks an upper bound of its compact document: the skeleton with no
  candidate, with room for nine digits in each of the boundary's thirteen
  counts, plus each recorded candidate, finding number, listed call, varied call
  and extension with its separator. A candidate that would take the bound past
  96 MiB, the most a reader reads (128 MiB since
  [ADR 0058](0058-record-limit.md)), is not recorded: it and every set the search
  still had to propose are counted in a new `omitted.size`, the search is not
  complete, and `eligible = attempted + superset + budget + stopped + size`.
  The command lines say that the size of `explore.json` ended the search. A
  reader cannot tell this stop from a stop requested by the host; it checks
  that the pending sets are counted once, in `size` or in `stopped`.
- **Findings run.** `finding-N.json` is indented when that file, with the
  platform's line ends, takes at most 65,536 bytes, and compact otherwise. A
  finding that takes more even compact is refused before any file is written:
  "Finding N takes X bytes even compact, and run reads a definition of at most
  65,536; nothing was written". The attached harness writes its findings by the
  same rule.
- **Counts the runs can show.** A reader checks each count's bounds before it
  adds any. A candidate needs `passed + failed ≤ exposed ≤` the least
  `applied` of its rules and `exposed + missed ≤ trials`. An issue is
  `check-N` or `missing-N` with N at most the checks, `miss-N` or
  `unexposed-N` with N at most the rules (at most two digits), or `unhandled`,
  `aborted`, `deadline` or `infrastructure`. The issues are listed as the arms
  showed them, so those of the evidence's first trial come first; with one
  trial the evidence holds every arm and decides the issues, the treatments,
  the exposures and `exposed` exactly.
- **Varied calls.** `varied` holds at most `(1 + extended) × trials ×
  max_calls` entries: only the frontiers whose arms ran several trials can vary.
- **One derivation.** C# builds a candidate's and a finding's design from its
  definition without the input bound, as Python and TypeScript do.

## Consequences

- A `v3alpha1` `explore.json` written before this change has no
  `omitted.size` and is refused; explore the definition again. Consumers that
  compared its bytes see the compact layout; its JSON values are unchanged.
- Forged candidates with issues past the checks or rules, issues in another
  order than the first trial's, exposures that do not cover the passed and
  failed treatments, or counts that overflow are refused by every reader.
  [`conformance/boundary.json`](../../conformance/boundary.json) adds seven
  such forgeries, and every accepted search there states `"size": 0`.
- A finding may be compact. `run` reads either layout; a definition that
  cannot fit even compact cannot be written by a search, so the search says so
  rather than writing a file `run` refuses.
- The bound is conservative by at most the room left for digits and
  separators (122 bytes for the search of `inflight.json` in
  [`boundary.json`](../../conformance/boundary.json)), and the three runtimes
  stop at the same candidate.

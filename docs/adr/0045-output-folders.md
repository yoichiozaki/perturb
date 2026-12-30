# 0045 - A command claims its output folder before it works

**Accepted.** Every writer and every command line refuse an output folder that
holds another command's evidence, and a command line does so before it reads
its input or runs anything. Ordinary and semantic (`perturb.dev/v2`) outputs
refuse each other's folders. A harness search removes the stage folders of an
earlier search that it lacks, and the pytest plugin writes each report into
its own folder. Python, C# and TypeScript implement it natively
([#57](https://github.com/yoichiozaki/perturb/issues/57)).

## Context

The writers already refused a folder that held a run, a pool or an
exploration they would mix with, but only when they wrote:

- `perturb explore definition.json --out X`, with `run.json` or `pool.json` in
  `X`, ran every candidate and then refused the folder and wrote nothing; so
  did `perturb run` into a folder that held `explore.json`. An hour of live
  evidence could be lost to a typo in `--out`.
- `semantic run` and `semantic explore` replaced any `run.json` and
  `explore.json` and removed `finding-1.json` and `finding-2.json`, so a
  semantic result written into an ordinary exploration deleted its record and
  first two findings and kept `explore.html` and `finding-3.json` onward. An
  ordinary report written into a semantic folder replaced its record and kept
  the semantic `report.html` of another run.
- `Search.write` of a one-stage search left the `stage-2` folder of an earlier
  two-stage search in the same folder, and `Search.summary` counted one call
  that only some trials made once per stage and per candidate that showed it.
- The pytest plugin's `perturb_report` wrote every call of one test into the
  same folder, so the second report replaced the first.

## Decision

- `claim(directory, output)` (Python `perturb.reporting.claim`, C#
  `Reports.Claim`, TypeScript `claim`) refuses the folder for `output`, one of
  `report`, `exploration`, `pool`, `comparison` and `semantic`, with the
  message `<folder> holds <evidence>; write the <output> to another folder`
  (`semantic result` for `semantic`; .NET ends it with a period). It reads
  nothing but the `run.json` or `explore.json` whose kind it needs.
- What each output refuses, in this order:

  | Output | Refuses |
  |---|---|
  | report | `explore.json`; a semantic `run.json` |
  | exploration | `run.json`; `pool.json`; a semantic `explore.json` |
  | pool | `run.json` ("a run record"); `explore.json` ("an exploration") |
  | comparison | `run.json`; `pool.json`; `explore.json` |
  | semantic | a `run.json` or `explore.json` that is not semantic ("of another command"); `pool.json`; `changes.json` |

- A `run.json` or `explore.json` is semantic when it is at most 4 MiB (8 MiB
  and 64 KiB for `explore.json`, the semantic readers' limits), decodes as
  UTF-8 after an optional byte order mark, and parses as a JSON object whose
  last `apiVersion` is `perturb.dev/v2`. A file that cannot be read or parsed,
  or that is a folder, is not, so a semantic command refuses it and an
  ordinary one treats it as its own.
- Every writer calls `claim` first. Every command line calls it after its
  arguments are checked and before it reads a definition or record or runs an
  arm: `run` (but not `--dry-run`), `report`, `compare`, `pool`, `explore`,
  `compare-search`, `semantic run` and `semantic explore`. A refused folder
  exits 2.
- The semantic commands remove every `finding-N.json` they do not write, not
  only the first two.
- `Search.write` claims every stage folder before it writes any, and after
  writing removes each `stage-N` folder beyond its stages that holds only
  `explore.json`, `explore.html` and `finding-K.json` files. A stage folder
  that holds anything else is left alone. `Search.summary` counts a call that
  only some trials made once, by operation, agent and invocation. (Amended by
  [ADR 0056](0056-harness-cases.md): a harness writes one search, or one per
  case into a folder of its name, claims every case folder before it writes
  any, and has no stage folders.)
- The pytest plugin writes the k-th `perturb_report` call of a test into
  `<folder>/k` and records each report's path.

## Consequences

- [`conformance/claims.json`](../../conformance/claims.json) holds 32 cases
  that the three suites run against `claim`, and each suite runs every command
  into a refused folder with a missing input: exit 2 with the folder's
  message, the folder byte for byte as it was. `conformance/compare.py`
  checks that the three command lines refuse six such folders alike.
- A semantic result can no longer be written into a folder of an ordinary run
  or exploration, nor an ordinary report or exploration into a semantic
  folder: write it to another folder, or remove the old one first.
- A pytest report is now at `<folder>/1/report.html` rather than
  `<folder>/report.html`; the `perturb_report` user property holds the path
  of each.
- Report folders are still reused within one kind of output: a report replaces
  a report and removes a stale `pool.json` or comparison, as before.

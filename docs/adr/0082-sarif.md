# 0082 - SARIF beside the JUnit files

**Accepted.** With `--sarif`, `run`, `report`, `compare`, `explore` and
`compare-search` also write a SARIF 2.1.0 log beside the JUnit file they
already write: `report.sarif`, `explore.sarif` or `changes.sarif`. The three
runtimes write it byte for byte alike, so code scanning shows the same
results whichever SDK a repository uses
([#96](https://github.com/yoichiozaki/perturb/issues/96), first slice; opus
F16, carbon F7 and astra F12 of the [2.0 review](../reviews/2.0.0-review.md)).

## Context

- A CI system reads `junit.xml` and `changes.xml` as test results. Code
  scanning (GitHub's `upload-sarif`, Azure DevOps' SARIF viewer, an editor's
  SARIF viewer) reads SARIF instead, and shows each result where it points
  in the repository. A test report has no place in the source to point at.
- The evidence that a result rests on is the definition a command ran, or
  the record or exploration it read: the file a reviewer opens and changes.
  Every result therefore points at that file. Perturb has no line numbers for
  a check or a fault: a definition is JSON, and the three runtimes do not
  keep the positions they parse, so each result points at line 1.
- Code scanning matches an artifact's URI against the files of the
  checkout. A path as a command line was given it, relative to the
  repository's root, matches; an absolute path matches only where the
  checkout is, and Windows separators match nowhere.

## Decision

- **When.** `--sarif` is a flag like `--dry-run`: a value
  (`--sarif=yes`) or a second `--sarif` is invalid input. `run --dry-run
  --sarif` writes nothing, as `--dry-run` writes nothing. The SDK writers
  take the same choice as an argument: Python `sarif=path`, C# the overloads
  with `string? sarif`, TypeScript `{ sarif: path }`. Without it no log is
  written, and every writer removes a `report.sarif`, `explore.sarif` or
  `changes.sarif` it does not write, as it removes a stale `comparison.json`,
  so a reused folder never holds a log of an earlier invocation.
- **Where.** Every result is located at `region.startLine` 1 of one
  artifact: the command's last path, the definition for `run` and
  `explore`, the record for `report` and `compare`, and the later
  exploration for `compare-search`. Its URI splits the path at `/` and `\`,
  drops empty and `.` segments, joins the rest with `/` after a leading `/`
  when the path began with a separator, and percent-encodes every UTF-8
  byte outside `A-Z a-z 0-9 - . _ ~ /` with upper-case hex: `C:\work\x.json`
  becomes `C%3A/work/x.json`.
- **Rules.** Every log lists the same eleven rules in this order, each with a
  short and a full description, help that links to
  [the CI guide](../guide/ci.md#sarif), and a default level: `violation`,
  `finding` and `new` (error); `incomplete`, `unsearched`, `lost` and
  `unresolved` (warning); `persisting` and `masked` (note); `assurance`
  (warning); and `moved` (note). A result names its rule's id and index.
- **Results.** They mirror the testcases of the JUnit file that did not pass,
  in its order, each message beginning with the definition's name:
  - a run's Failed arm is a `violation` error and every other arm that did
    not pass an `incomplete` warning, with the line the command lines print
    for it; an assurance that did not pass is a warning when it is a gate the
    arms cannot show (`no_tolerance`, `too_few`, a JUnit `<error>`) and a note
    otherwise (a JUnit `<skipped>`), with its text;
  - an exploration's control is a `violation` error when it violated a check
    and an `incomplete` warning when the search cannot vouch for what it did
    not find, with the reasons of its `search` testcase, and each finding is
    a `finding` error, `finding-N.json: <faults>: <issues>`;
  - a comparison of searches states the later search as its `search`
    testcase does, then each new, persisting, moved, masked, unsearched and
    unresolved finding and each lost call at its rule's level, with the line
    the command lines print for it. A fixed finding is no result.
- **Bytes.** The log is JSON as Python's `json.dumps(indent=2)` writes it,
  with only printable ASCII and the platform's line ends, in one field order.

## Alternatives

- **One SARIF file per command, not per kind.** A single name would let a
  folder reused by `run` and `explore` hold a log of the wrong kind; one name
  per JUnit file follows the folder rules of [ADR 0045](0045-output-folders.md).
- **Locate a result at its check or fault.** It would need each parser to
  keep JSON positions, which the three runtimes' parsers do not expose alike,
  and a record or exploration holds its definition inside another document.
  Line 1 of the file a reviewer opens is the same in every runtime.
- **An unresolved finding as a note.** It does not change the comparison's
  exit code, and JUnit skips it. The issue asks for a warning: an earlier
  finding that the later search did not confirm fixed is a fix nobody has
  shown, which a reviewer should see.
- **Absolute URIs or `file:` URIs.** They match only on the machine that
  wrote them, and differ between the runtimes' path APIs.

## Consequences

- `report`, `report_exploration` and `report_search_comparison` gain the
  keyword `sarif`; C# `Reports.Write`, `WriteExploration` and
  `WriteSearchComparison` gain overloads; TypeScript `report`,
  `reportExploration` and `reportSearchComparison` gain an optional
  `SarifOptions`. Existing calls are unchanged.
- A broken `experiments/refund.json` gives three errors, one per failing
  trial, as its `junit.xml` has three failures; #96's exit test of one error
  for the broken variant needs a definition with one trial.
- The host command line of an attached agent (`gate`, `accept`) takes no
  `--sarif` yet: it has no definition file to point at.
- `conformance/compare.py` `verify_sarif` runs fourteen commands in the three
  command lines and requires the same bytes, every result at the given path,
  all eleven rules raised and the levels that the JUnit files count.

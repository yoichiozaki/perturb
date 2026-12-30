# CI and the command line

The three command lines behave alike, so a CI step reads the same exit codes, files and log lines on every platform.

## Exit codes and CI

The three CLIs return the same codes, and `exit_code(run)` / `run.ExitCode` compute them for SDK runs, as `exit_code(exploration)` / `exploration.ExitCode` do for explorations:

| Code | Meaning |
|---|---|
| 0 | Every arm passed |
| 1 | An arm is Failed: a check was violated or an injected fault went unhandled |
| 2 | Invalid input, such as a malformed definition or record |
| 3 | The run did not pass for another reason: Aborted, Infrastructure Error, Not Exercised, Inconclusive or cancelled |

In `junit.xml`, a Failed arm is a `<failure>` and every other non-passing arm is an `<error>`, so a CI system can tell a violated check from missing evidence. A run whose definition declares independent sampling adds a testcase `assurance`: an `<error>` when it has too few treatments or no tolerance, `<skipped>` when the arms already show the failure or the missing treatments. Writing a report replaces each file whole and removes an old `comparison.json` or `pool.json` that the new set lacks, so a reused output folder never mixes two runs.

`run.json` states the same result as a word in its top-level `verdict` field: `passed` (0), `violation` (1) or `incomplete` (3). With independent sampling it is the verdict of the record's `assurance`. A CI step or dashboard can read it instead of re-deriving the result from the rows, for example `jq -r .verdict out/run.json` or `(Get-Content out\run.json | ConvertFrom-Json).verdict`. `run.verdict` / `run.Verdict` give it for SDK runs. Both readers recompute it and reject a record whose verdict does not match its rows. Records written by 1.0.0 have no `verdict`; the readers derive it, and re-emitting such a record adds it without changing the evidence.

## Command-line arguments

The Python, C# and TypeScript command lines read arguments by one grammar, argparse's, and write the same bytes ([ADR 0046](../adr/0046-one-command-line.md)). Options go before or after the paths, as `--seed 7` or `--seed=7`; `--` ends them. `-h` or `--help` after any command prints the usage and exits 0, and `perturb --version` prints the SDK's version. An integer option takes an optional minus sign and ASCII digits only, so `--seed +5` is a usage error. A value that starts with `-` is read as a value only when it is a negative number or holds a space, so write `--out=-x` for an output folder named `-x`. Unknown options and extra arguments are reported together, as `unrecognized arguments:`. `validate <folder>` checks the regular `*.json` files of the folder in the order of their names' code points.

The files of a run, report, comparison or pool are the same bytes from each command line apart from the manifest, with the platform's line ends, and the JSON lines they print are the same. Written to a pipe or a file, each command line writes UTF-8, so a CI log reads alike on Windows, Linux and macOS.

## Output folders

Every writer and command claims its output folder before it works, and refuses one that holds another command's evidence ([ADR 0045](../adr/0045-output-folders.md)). The command lines do it after checking their arguments and before reading a definition or record or running an arm, so a mistyped `--out` exits 2 at once and leaves the folder as it was. `--dry-run` writes nothing and claims nothing.

| Output | Writers | Refuses a folder that holds |
|---|---|---|
| `report` | `run`, `report`, `compare`; `report`, `Reports.Write`, `report` | `explore.json`; a semantic `run.json` |
| `exploration` | `explore`; `report_exploration`, `Reports.WriteExploration`, `reportExploration`; a harness search, and each case of one | `run.json`; `pool.json`; a semantic `explore.json` |
| `pool` | `pool`; `report_pool`, `Reports.WritePool`, `reportPool` | `run.json`; `explore.json` |
| `comparison` | `compare-search`; `report_search_comparison`, `Reports.WriteSearchComparison`, `reportSearchComparison` | `run.json`; `pool.json`; `explore.json` |
| `semantic` | `semantic run`, `semantic explore` | a `run.json` or `explore.json` that is not semantic; `pool.json`; `changes.json` |

A file is semantic when it parses as a `perturb.dev/v2` envelope within the semantic size limits; one that cannot be read or parsed is not. Call the same check yourself before expensive work: Python `perturb.reporting.claim(directory, output)`, C# `Reports.Claim(directory, output)` (an `ArgumentException`), TypeScript `claim(directory, output)` (a `ValidationError`). Each raises with the message `<folder> holds <evidence>; write the <output> to another folder`.

A harness search of cases claims each case's folder before it writes any, and refuses a folder that holds `run.json`, `pool.json` or `explore.json` of its own ([ADR 0056](../adr/0056-harness-cases.md)). Within one kind, a folder is reused: a report replaces a report, and an exploration removes the finding files of an earlier one.

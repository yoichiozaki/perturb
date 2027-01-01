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

In `junit.xml`, a Failed arm is a `<failure>` and every other non-passing arm is an `<error>`, so a CI system can tell a violated check from missing evidence. A run whose definition declares independent sampling adds a testcase `assurance`: an `<error>` when it has too few treatments or no tolerance, `<skipped>` when the arms already show the failure or the missing treatments. Writing a report replaces each file whole and removes an old `comparison.json` or `pool.json` that the new set lacks, so a reused output folder never mixes two runs. On Windows, a file that another process such as a virus scanner holds open for a moment is replaced once it is released; a hold of more than 1.27 s fails the command.

`run.json` states the same result as a word in its top-level `verdict` field: `passed` (0), `violation` (1) or `incomplete` (3). With independent sampling it is the verdict of the record's `assurance`. A CI step or dashboard can read it instead of re-deriving the result from the rows, for example `jq -r .verdict out/run.json` or `(Get-Content out\run.json | ConvertFrom-Json).verdict`. `run.verdict` / `run.Verdict` give it for SDK runs. Both readers recompute it and reject a record whose verdict does not match its rows. Records written by 1.0.0 have no `verdict`; the readers derive it, and re-emitting such a record adds it without changing the evidence.

## SARIF

With `--sarif`, `run`, `report`, `compare`, `explore` and `compare-search` also write a SARIF 2.1.0 log beside the JUnit file: `report.sarif`, `explore.sarif` or `changes.sarif` ([ADR 0082](../adr/0082-sarif.md)). Code scanning then shows each result on the file the command read: the definition for `run` and `explore`, the record for `report` and `compare`, and the later exploration for `compare-search`, at its first line. Give that path relative to the repository's root, as code scanning matches it against the checkout; the log writes it with `/` separators and percent-encodes what a URI cannot hold. Without `--sarif` the command writes no log and removes one an earlier invocation left in the folder. The SDK writers take the same choice: `report(run, out, sarif="experiments/refund.json")`, `Reports.Write(run, out, null, "experiments/refund.json")`, `report(run, out, null, { sarif: "experiments/refund.json" })`.

| Rule | Level | A result for |
|---|---|---|
| `violation` | error | a Failed arm, or a search whose control violated a check |
| `finding` | error | each finding of an exploration, with its `finding-N.json` |
| `new` | error | a finding the earlier search did not have |
| `incomplete` | warning | an arm or a search that ended without the evidence to decide |
| `unsearched` | warning | a finding the earlier search could not cover |
| `lost` | warning | a call the earlier search covered that the later one explored no more |
| `unresolved` | warning | an earlier finding the later search did not confirm fixed |
| `persisting` | note | a finding the earlier search had too |
| `masked` | note | a finding the earlier search skipped as a superset of its findings |
| `assurance` | warning, or note | independent treatments that cannot bound the failure rate; a note when the arms already show it |
| `moved` | note | a finding matched to an earlier finding at shifted invocations |

The results mirror the JUnit testcases that did not pass, so a violated check is an error and missing evidence a warning, as `<failure>` and `<error>` are in JUnit; an unresolved finding is a warning, though JUnit skips it and the comparison can still exit 0. The three command lines write the same bytes. On GitHub, upload the log after the step, even when it fails:

```yaml
      - run: perturb run experiments/refund.json --out perturb-out --sarif
      - uses: github/codeql-action/upload-sarif@<commit>
        if: always()
        with:
          sarif_file: perturb-out/report.sarif
          category: perturb
```

## Migrate definitions

`perturb migrate PATH` rewrites a definition of an earlier contract, or a folder of them, in `perturb.dev/v3`, and prints each change that can alter its verdict ([ADR 0083](../adr/0083-migrate.md)). It reads `perturb.dev/v1alpha1`, `v1` and `v3alpha1` definitions, `v3` ones that state no `sampling`, and `perturb.dev/v2` plans of one case, which become profile definitions; it refuses records, which keep the contract they ran in. `v3alpha1`, the preview of `v3`, runs nowhere since 2.0.0-rc.1, so migrate such a definition before you run it; `v1` definitions keep running. The written definition states every default, with `sampling` `scripted` where it had none, as the three command lines write it, byte for byte.

```text
$ perturb migrate experiments/refund.json --check
Outdated: experiments/refund.json (perturb.dev/v1)
  sampling: now required; set to scripted, so compare judges a change by the exact method and warns of attrition, and pool refuses --bound
  fault 1 (response_loss): its limit is consumed when the write commits, not when the call is selected
  crashes: a treatment that ends on an unhandled fault after every rule applied counts as failed in statistics, comparisons and pools
```

`--check` writes nothing and exits 1 when any file would change, so a CI step can keep definitions current. Without it, the files that change are rewritten in place and a current one is left as it is; `--out` writes every file to another folder or file instead. Every file is read before any is written, so an invalid one, named in the error, leaves them all as they were. Run the migrated definitions broken and fixed before committing them: the lines name what may change, and only a run shows whether it did.

## Command-line arguments

The Python, C# and TypeScript command lines read arguments by one grammar, argparse's, and write the same bytes ([ADR 0046](../adr/0046-one-command-line.md)). Options go before or after the paths, as `--seed 7` or `--seed=7`; `--` ends them. `-h` or `--help` after any command prints the usage and exits 0, and `perturb --version` prints the SDK's version. An integer option takes an optional minus sign and ASCII digits only, so `--seed +5` is a usage error. A value that starts with `-` is read as a value only when it is a negative number or holds a space, so write `--out=-x` for an output folder named `-x`. Unknown options and extra arguments are reported together, as `unrecognized arguments:`. `validate <folder>` checks the regular `*.json` files of the folder in the order of their names' code points.

The files of a run, report, comparison or pool are the same bytes from each command line apart from the manifest, with the platform's line ends, and the JSON lines they print are the same. Written to a pipe or a file, each command line writes UTF-8, so a CI log reads alike on Windows, Linux and macOS.

### Distil a recorded failure

Distillation is unreleased and blocked by its offline reproduction criterion;
see [ADR 0075](../adr/0075-distilled-trials.md).

Run `perturb distill run.json --trial 3 --out distilled.json` to write a
single-trial definition for an offline host. Add `--model NAME` if the
recorded model operation has a different name. The command verifies the
record first and refuses passing, unexposed, missed or undecided treatments.
The host supplies synthetic tool arguments; neither the conversation nor its
arguments or replies are copied from the original record.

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

## Gate an attached agent

The host of an attached agent ([guide](attach.md#a-command-line-for-the-harness)) gates a pull request against the baseline that `accept` wrote, which you keep in the repository. The composite action [`.github/actions/gate`](../../.github/actions/gate/action.yml) runs its `gate`, uploads the folder it wrote even when the gate fails, and fails the step with the gate's exit code ([ADR 0057](../adr/0057-host-command-line.md)):

```yaml
      - uses: yoichiozaki/perturb/.github/actions/gate@<commit>
        with:
          command: python perturb_host.py   # or `dotnet run --project tests/PerturbHost --`, or `node perturb-host.mts`
          baseline: perturb-baseline        # the default
          # out: perturb-gate, variant: the host's first, working-directory: ., artifact: perturb-gate
```

The step's output `code` is the gate's exit code. When `GITHUB_STEP_SUMMARY` is set, the gate appends its comparison lines to the job summary under `## Perturb gate: <harness> <variant>: <verdict>`, and each case's `changes.xml` is a JUnit file that a test reporter can read. Inputs reach the step's script through the environment, never as text in it, and the action uses only actions pinned to a commit; `scripts/workflows.py` refuses an unpinned `uses` in this repository's workflows and actions. This repository's `checks` job runs the action on the toy agent of `perturb init --agent plain`: the main variant passes, and the broken one fails the step with code 1.

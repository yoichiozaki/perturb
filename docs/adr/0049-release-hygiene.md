# 0049 - Release hygiene: minors, baselines, one version, receipts

**Accepted.** CI runs every Python minor the package names, and the command
lines print the same usage errors on each; the .NET mutation shards take their
test count from the unchanged tree; the three runtimes state one release; the
Azure pipeline publishes only the JUnit of runs that must pass; the explore
schema states what its readers require; and `scripts/cloud.py --receipt` shows
that a run was full on every system before a release relies on it
([#67](https://github.com/yoichiozaki/perturb/issues/67)). This amends
[ADR 0046](0046-one-command-line.md).

## Context

- `python/pyproject.toml` admits `>=3.11` and named 3.11 to 3.13, and CI ran
  the core on 3.11, 3.12 and 3.13 only. argparse prints choices differently by
  minor: 3.12.16 joins them unquoted, while 3.11.18, 3.13.17, 3.14.11 and
  3.15.3 quote each with `repr`; 3.14 colors the message when `PYTHON_COLORS`
  or `FORCE_COLOR` asks; 3.15 adds "maybe you meant" by default. The vectors of
  `conformance/arguments.json` checked the exit code alone, so on 3.15 seven
  argument tests failed and nothing in CI saw it. TypeScript reported an unknown
  command as `perturb rn: error: invalid choice: 'rn'`.
- `conformance/mutations.py` compared each .NET mutation run with a hand count
  of the oracle tests (`_oracle_tests()`, last 805). Every change that added a
  test had to raise it, and a stale count failed every shard.
- The Python and .NET constants and packages said `1.0.0` and TypeScript
  `0.1.0` through every milestone after 1.0.0, so `perturb.version` in a
  manifest could not say which rules wrote a record.
- `azure-pipelines.yml` published `artifacts/parity/*/junit.xml` with
  `failTaskOnFailedTests`. The files lie two folders deeper
  (`<lang>/<definition>/<variant>/junit.xml`), so the glob matched none;
  written to match, it would have published a broken variant's intended
  failures as failed tests.
- A differential probe validated the 114 documents the conformance runs write
  against `spec/run.schema.json`, `explore.schema.json` and
  `changes.schema.json`: all are valid, and no schema refuses what a reader
  accepts. Where a schema was laxer, the explore schema lacked the run schema's
  row rules and accepted a design without `deadline_ms`, `max_calls` or a
  fault's `chance`, `start`, `end` and `limit`, which every reader refuses.
- `scripts/cloud.py` followed the newest run of a commit. A documentation-only
  run passes `qualified` with `checks` alone, a pull request's run has no
  macOS, and a cancelled or superseded push run may have no jobs at all.

## Decision

- **Minors.** The `python-versions` job runs 3.11, 3.13, 3.14 and 3.15, and the
  qualify jobs run 3.12; the classifiers name exactly these.
  `scripts/workflows.py` requires the classifiers to equal the minors of CI's
  setup steps, each a quoted version, `requires-python` to be `>=` the lowest,
  and the self-hosted loop to run the same matrix. It refuses a minor left
  out, an unquoted `3.1`, an undeclared `3.99`, a raised floor and a differing
  loop.
- **Messages.** The Python parser turns argparse's color and suggestions off
  on 3.14 and later and prints an invalid choice as
  `argument <name>: invalid choice: '<value>' (choose from a, b)` on every
  minor. TypeScript reports an unknown command with the parser `perturb`. A case
  of `conformance/arguments.json` with `parser` requires the last line of
  standard error to be `<parser>: error: <error>`; four cases have one.
- **Baselines.** Each .NET oracle shard runs the selected tests on the unchanged
  tree first and requires exit 0, every outcome passed, and every filter term to
  match a test in the TRX. Each mutant must then report as many outcomes, exit 1
  and fail one. The `_check_extensions` worker also requires every term to
  match.
- **One version.** `conformance/fitness.py` requires `SDK_VERSION` in
  `model.py`, `pyproject.toml`, `SdkVersion` in `Experiment.cs`,
  `Directory.Build.props`, `SDK_VERSION` in `model.ts`, `package.json` and both
  versions of `package-lock.json` to state the newest released heading of
  `CHANGELOG.md`, TypeScript's with `-preview`. Completing a milestone raises
  all of them together with a new heading. TypeScript now states
  `1.0.0-preview`.
- **JUnit.** `conformance/compare.py` copies the `junit.xml` of each run that
  must pass, after checking that it has no failure or error, to
  `artifacts/parity/passing/<lang>-<definition>-<variant>.xml`, clears that
  folder first and fails when it ends empty. The pipeline publishes only that
  folder; `scripts/workflows.py` refuses the old pattern.
- **Schemas.** `explore.schema.json` states the run schema's row rules for the
  baseline, the extended rows and the candidates' evidence, and requires the
  design's `deadline_ms` and `max_calls` and each fault's `chance`, `start`,
  `end` and `limit`.
- **Receipt.** `scripts/cloud.py --receipt [--run ID]` reads the plan from
  ci.yml at a clean HEAD: every qualify job on Windows and Linux and the macOS
  groups, the `hosts` jobs, the version jobs of the literal matrices, `changes`
  and `qualified`. It prints the commit, the run, the scope (full,
  documentation only or unknown), the planned and shown jobs, and each system's
  runner image, CPython, .NET SDK and Node.js versions from its checks job's
  log. It refuses a run that is unfinished, did not succeed, or was not full,
  and a job that is missing, unplanned or not passed. It also refuses a log
  that states no runner, and a version job that set up another version.

## Consequences

- `scripts/receipts.json` saves six real runs: full, documentation only,
  cancelled with jobs, cancelled before any job, skipped, and the full run
  against today's plan. It adds two edited controls: a version job on another
  minor and a log without its runner. `scripts/workflows.py`, in the checks
  gate, requires each case's scope and its refusals, each reason matched both
  ways; eight hand-made mutants of the decision are caught.
- A minor that changes argparse's wording fails the version jobs, not a
  release. The parser overrides argparse's private `_check_value`, present
  from 3.11 to 3.15; a minor that drops it fails those jobs as well.
- A pull request that adds a .NET test no longer edits `mutations.py`.
- A record's `perturb.version` names the release whose rules wrote it, once a
  milestone raises it. Version 1.18.0 follows milestone 1.18.
- What the schemas still do not state: duplicate fact roles and array lengths
  tied to other values, which JSON Schema cannot express, and the readers'
  refusal of `perturb.dev/v1` explorations, which record no boundary to verify;
  the explore schema describes them for reports.

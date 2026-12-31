# 0083 - perturb migrate

**Accepted.** `perturb migrate PATH [--check] [--out PATH]` writes a
definition of an earlier contract in the current one and prints one line for
each change that can alter its verdict. The three command lines write the
same bytes and print the same lines
([#96](https://github.com/yoichiozaki/perturb/issues/96), second slice; opus
F16, carbon F7 and astra F12 of the [2.0 review](../reviews/2.0.0-review.md)).

## Context

- A team with forty `perturb.dev/v1` definitions wants to know, before it
  moves them, which verdicts the current contract may judge differently.
  Changing `apiVersion` by hand says nothing about that, and makes invalid
  definitions of `perturb.dev/v2` plans, which have no faults or checks.
- The current contract differs from `v1` in five ways that a definition
  cannot show: `sampling` decides how `compare` and `pool` judge a change; a
  `response_loss` limit is consumed when the write commits, not when the
  call is selected; an arm whose rule changed nothing is Not Exercised, not
  Passed; two rules that act in one phase of a call are refused; and a
  treatment that ends on an unhandled fault counts as failed in statistics,
  comparisons and pools ([ADR 0060](0060-crashes-count-in-v3-statistics.md)).
- A record is evidence of the contract it ran in and is never rewritten
  ([ADR 0020](0020-road-to-2.md)).

## Decision

- **Input.** PATH is a definition or a folder, whose files ending in `.json`
  are read in the order of their names' code points, as `validate` reads
  them. Migrate reads `perturb.dev/v1alpha1`, `v1` and `v3alpha1`
  definitions and `perturb.dev/v2` plans of one case. It refuses a record
  (a document with `design`), a `v2` search of several cases (`cases`) and
  any other `apiVersion`, naming the file. Every file is read and migrated
  before any is written, so one invalid file leaves every file as it was.
- **Output.** The definition in the target contract, expanded as the three
  SDKs write a definition: every default stated, the fields in the order
  `apiVersion name target hypothesis trials seed max_calls deadline_ms
  faults checks facts profile sampling tolerance confidence domains`, as
  Python's `json.dumps(indent=2)` writes it with the platform's line ends.
  A file that would exceed the 64 KiB a definition may hold is written
  compact, and refused when even that exceeds it. A definition without
  `sampling` gains `scripted`. A `v2` plan becomes the profile definition of
  its case: the case as name, the profile as target, the profile's delivery
  fault and attested checks, its trials, seed and deadline, and
  `profile` `{name, case}`.
- **Target.** Until the freeze the target is `perturb.dev/v3alpha1`; the
  freeze renames it `perturb.dev/v3`, and
  [`conformance/migrate.json`](../../conformance/migrate.json) states it as
  `target`. A definition is current when it is already in the target and
  nothing changes.
- **Changes.** Each line names one change, in this order: `sampling` when
  the definition has none; for a definition of `v1alpha1`, `v1` or a `v2`
  plan, each `response_loss` rule (its limit is consumed at commit) and each
  rule of another kind than `fail`, `timeout` and `delay` (an arm where it
  changes nothing is Not Exercised); each pair of a custom rule and a later
  custom or `replace` rule on the same operation whose calls can meet (they
  are refused if both act in one phase, which only the host's phases
  decide); and the crash rule.
- **Writing.** Without `--out`, the files that change are rewritten in place
  and a current one is left as it is. With `--out`, every file is written:
  into the folder `--out` names when PATH is a folder or `--out` an existing
  folder, else to that file. A file is written to a temporary name beside it
  and then renamed. Each file prints `Migrated: PATH (source)`, `Current:
  PATH` or, with `--out`, `... to DEST` and `Current: PATH, copied to DEST`,
  then its changes indented by two spaces. The command exits 0.
- **Check.** `--check` writes nothing, prints `Outdated: PATH (source)` or
  `Current: PATH` and the changes, and exits 1 when any file is outdated.
  With `--out` it is invalid input, exit 2.

## Alternatives

- **Rewrite only `apiVersion` and add `sampling`.** It would keep a file's
  own layout, but it needs a fourth JSON writer in each runtime that keeps
  the source's spacing and order, and the defaults a later contract may
  change would stay implicit. The expanded definition is what `run` records
  as `design`, which every runtime already writes alike.
- **`independent` sampling.** `outage-v1.json` passes its broken host with
  twenty trials. Sampled independently with `outage.json`'s 5% tolerance,
  the same trials are too few to show it, since 59 are needed, and the run
  exits 3 (`too_few`). `scripted` keeps every shipped definition's verdict
  and is the issue's choice.
- **Migrate records too.** A record that claims a contract it did not run
  under is forged evidence.
- **Split a `v2` search into one file per case.** The names and the folder
  would be migrate's invention; the refusal says to migrate a plan of each
  case.
- **Name a change only where it changes the verdict.** That needs the host:
  whether a rule changes nothing, which phase a custom kind acts in and
  whether a treatment crashes are known only when it runs. Migrate names
  each change that can apply, and the gate below shows that none of them
  changes a shipped verdict.

## Consequences

- The three command lines gain `migrate`; their usage text, the choice list
  of an unknown command and
  [`conformance/arguments.json`](../../conformance/arguments.json) list it.
  No public API changes: Python `perturb.migration`, C# `Migration`
  (internal) and TypeScript `migration.ts` (not exported) serve the command
  line.
- [`conformance/migrate.json`](../../conformance/migrate.json) holds nine
  migrating and five refused cases that the three suites read.
- `conformance/compare.py` `verify_migrate` migrates every shipped `v1alpha1`
  and `v1` definition and `v2` plan of one case, nineteen in all, runs each
  migrated definition broken and fixed in the three command lines and
  requires the exit code that the original gave, exactly. Its negative
  control samples the migrated `outage-v1.json` independently with
  `outage.json`'s tolerance, and requires that run not to pass; it exits 3. The mixed folder
  [`conformance/migrate`](../../conformance/migrate) migrates to the same
  bytes and lines in the three command lines, `--check` exits 1 before and 0
  after, and each migrated definition with `--sarif` gives one error broken
  and none fixed.
- Host code that a definition does not show, such as an adapter that raises
  `Unchanged` or returns `Receipt.unknown`, is not a change migrate can name;
  its effect is the exposure line of the rule it serves.

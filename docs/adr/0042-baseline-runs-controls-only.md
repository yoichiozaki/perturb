# 0042 - An exploration's baseline runs the controls only

**Accepted.** `explore` runs the definition's control arms, one per trial, and
not its treatments. A `perturb.dev/v3alpha1` `explore.json` stores those
controls as `boundary.baseline`, and every reader refuses a baseline that holds
a treatment. Python, C# and TypeScript implement it natively
([#54](https://github.com/yoichiozaki/perturb/issues/54)). This amends
[ADR 0025](0025-search-boundary.md).

## Context

A search needs the calls the agent makes when nothing fails, and only the
control arms show them: each candidate replaces the definition's faults, so the
definition's own treatments are not candidates. The search still ran the whole
definition, controls and treatments, and the run stops at a treatment that ends
it, such as an Infrastructure Error.

[`experiments/explore/grounded-archived.json`](../../experiments/explore/grounded-archived.json)
has two trials and a fault that replaces the search result with a key the
fixture does not hold, so its treatment raises a host error. Before this
change, `perturb explore experiments/explore/grounded-archived.json --variant
fixed --depth 1` in Python printed "control incomplete: the control must pass
to explore" and exited 3: the baseline was trial 1's control, Passed, and
trial 1's treatment, Infrastructure Error, and trial 2's control never ran. The
search proposed nothing and could not be complete, whatever the agent did under
the candidates' faults.

## Decision

- The engines' internal run takes a flag that runs the control arm of each
  trial only (`_run(..., controls=True)`, `RunCoreAsync(..., controls: true)`,
  `runArms(..., controls)`), and `explore` uses it for the definition. A
  control that fails still ends the search before any candidate, as before.
- `boundary.baseline` holds those controls, one row per trial in order. The
  readers read it as a record whose rows are all control arms (a passed control
  is followed by the next trial's control), so a baseline that holds a
  treatment is refused (exit 2).
- Candidates, their evidence and `extended` are unchanged.

## Consequences

- The same command now explores 3 of 3 eligible fault sets (2 passed,
  1 incomplete), `complete` true, and exits 3 for the incomplete candidate; the
  baseline is trial 1's and trial 2's controls, both Passed.
- A search runs `trials` fewer arms for the definition.
- A `v1` `explore.json` stores no baseline and does not change. A `v3alpha1`
  `explore.json` written before this change stores the definition's
  treatments in its baseline, and the readers now refuse it; explore again.
  `v3alpha1` is unreleased.
- [`conformance/boundary.json`](../../conformance/boundary.json) adds the
  `archived` search, accepted as incomplete with 2 passed and 1 incomplete, and
  the forgery `baseline-holds-a-treatment`. With the old engines and readers,
  the new search, the forgery and a native test fail in each runtime.

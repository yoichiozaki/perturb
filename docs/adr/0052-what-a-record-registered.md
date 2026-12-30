# 0052 - What a record registered

**Accepted.** A `perturb.dev/v3alpha1` run record and exploration state what
the host registered, each operation with its capability and each custom kind
with its phase, and readers hold every event and listed call to it; an
exploration also carries a manifest, and a search comparison names what the
hosts registered and recorded differently without letting it decide the
verdict ([#71](https://github.com/yoichiozaki/perturb/issues/71)). This
replaces `boundary.kinds` of [ADR 0025](0025-search-boundary.md).

## Context

- A reader inferred an operation's capability from the evidence: a `replace`
  made it a read, a `response_loss`, a commit or an unknown effect a write, and
  a `committed` check a write too. Nothing tied an event's operation to what
  the host had registered. Renaming the operation of one `call`, `commit` or
  `unknown` event, or of one listed call, to a name nobody registered was
  accepted by the Python reader in 12 of 36 such documents of
  `experiments/stock/hold.json`, 9 of 24 of
  `experiments/attempts/inflight.json` and 31 of 98 of a depth-1 search of
  `hold.json`; the review found 411 of 1,023 renamed records accepted across
  the runtimes. A search listed its custom kinds in `boundary.kinds` and its
  sites' capabilities, but the capability of an operation that never commits
  and that no fault names stayed a declaration that could be misstated to
  remove placements from a search that still verified.
- `explore()` took no manifest and `explore.json` wrote none, so a search did
  not say which model, prompt or commit it searched, and `compare-search` could
  not say that two searches differ only by the model.

## Decision

- **Registrations.** A `v3alpha1` record has `registered` after `design`:
  `{"operations": {NAME: read|write|call}, "kinds": {KIND:
  admit|dispatch|response}}`, both in ordinal order. Python builds it with
  `registrations(operations, interventions)`, C# with `Registered.Of` and
  TypeScript with `registrations()`; each runtime exposes it as
  `Run.registered` / `Run.Registered` and `Exploration.registered` /
  `Exploration.Registered`. A `v3alpha1` host registers at most 256 operations
  and 64 custom kinds, so a record lists them all; more is refused before any
  arm runs. A run whose faults are all outages may register no operation, so
  the schema sets no minimum. In `explore.json` the field follows `design` and
  replaces `boundary.kinds`.
- **Readers.** A reader checks the shape and the order, then fits the design
  to the registrations through the runtime's own validation (Python
  `Experiment.validate`, C# `Runner.Validate` with stand-in handlers,
  TypeScript `Experiment.validate`), so it refuses exactly what the runtime
  would have refused when it ran. A row may `call` only a registered operation
  and `commit` or leave `unknown` only a registered write; a listed call must
  state its operation's registered capability. The capability inference is
  gone: registrations are stated, not derived.
- **Equality and comparison.** Registrations are not part of design or run
  equality. `pool` refuses records whose registrations differ, as it refuses
  another host's manifest. `compare` adds `registered` when both records are
  `v3alpha1`, and `compare-search` always writes `registered` and `manifest`:
  what each side registered that the other did not, and the host's manifest
  entries that differ. The `perturb.*` entries describe the SDK and are never
  compared, as `pool` already ignored them. Neither field decides a verdict.
- **Manifest.** `explore(..., manifest=)`, `Runner.ExploreAsync(...,
  manifest:)`, `explore(..., { manifest })` and `perturb explore --manifest
  KEY=VALUE` take the entries `run` takes, with the same refusals (ADR 0050).
  A `v3alpha1` `explore.json` writes `manifest` last; a `v1` exploration
  writes none and refuses a non-empty manifest.
- **Vectors.** `conformance/registered.json` holds two runs and a search, the
  registrations and field order each states, how many single-event renames
  each has, 25 cases and three comparisons. The three suites check every
  rename and case; `conformance/compare.py` (`verify_registered`) runs them
  through the three command lines, a sample of the renames included, and
  compares two searches written by two other command lines.

## Consequences

- Every rename is refused by every reader: 0 of 36, 24 and 98.
- Some edits stay undetectable, and the contract says so. The `offers` at a
  site are the host's adapters' declaration. In a run record a read that no
  `replace` names can be registered as a call, and an unused operation or kind
  can be added; a search with an extra kind is refused, because its replay
  counts that kind's placements as incompatible. Agents are not registered, so
  an agent renamed alike in every event stays undetectable.
- `explore.json` and `run.json` of `v3alpha1` change shape; `v3alpha1` is
  unreleased, and older `v3alpha1` documents are refused. Byte comparisons of
  explorations across runtimes now strip the manifest, as those of runs do.
- The harness still writes `v1` stage files and takes no manifest; a `v3`
  harness search is [#72](https://github.com/yoichiozaki/perturb/issues/72).
  (Done in [ADR 0056](0056-harness-cases.md): the harness writes `v3alpha1`
  and takes a manifest.)
- C# `Runner.ExploreAsync` gains a trailing optional `manifest` parameter,
  which is source compatible and not binary compatible.
- Eleven mutation controls in each runtime remove the listed-capability rule,
  either half of the row rule, the unknown effect, the ordinal order, the fit,
  the pool rule, a changed registration, the SDK-entry filter, the operation
  limit or the `v1` manifest refusal.

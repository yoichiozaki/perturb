# 0028 - Semantic profiles as attested evaluators in one envelope

**Accepted.** A `perturb.dev/v3alpha1` definition may name a semantic profile
and one of its cases. The SDK's evaluator for that profile then decides the
definition's `attested` checks over the facts its host reports, inside an
ordinary `run.json`. The profiles stay code; they do not become data over
closed operators ([#35](https://github.com/yoichiozaki/perturb/issues/35),
slice B1; [ADR 0019](0019-semantic-evidence.md),
[ADR 0020](0020-road-to-2.md), [ADR 0026](0026-facts-and-obligations.md)).

## Context

Semantic evidence (`perturb.dev/v2`) has its own plan, run, catalog and search
envelopes, its own runner, verifier and report, and no statistics, pools,
comparisons, JUnit or sampling. ADR 0026 added facts and two closed operators,
`count` and `permits`, to `v3alpha1` so that a domain can be written as a
definition, and left the four `v2` profiles for the next slice. #35 set a kill
criterion for that slice: if eight closed operators cannot reproduce the
profiles' decisions, ship one envelope with SDK evaluators over facts, marked
`attested`.

A study prototyped the translation against every arm record of the shared
vectors:

- Six operators (`count`, `permits`, `states`, `matches`, `order`, `paired`)
  reproduce the passed status and the cited facts of refund (14 arm records),
  authority (68) and proposal checks 2 to 4 (52). They do so only after two
  parameters are added to the shipped operators (`permits.quorum`, because
  authority needs two distinct grant sources, and a check-level `settled`
  flag, because shipped `count` passes an open minimum) and after one
  citation convention is fixed for unknown decisions.
- Four rules cannot be written in those operators at all: the post-count
  override, which reads commit events; the proposal's anchor ordering; the
  authority profile's witnessed grant history; and the driver's binding of
  facts to events. No vector fires them, so a translation would pass the
  vectors and silently weaken the checks.
- Proposal exposure is expressible only as about ten clauses that restate the
  procedure step by step.
- Policy needs a constant reference table, a per-arm edition of it, a keyed
  join from delivered facts to it, an any/all quantifier and a distinct count.
  That is a small query language, which ADR 0019 refuses, and two of those
  operators would each have a single use, against the issue's rule of two
  independent uses.

The kill criterion fires.

## Decision

- **One envelope.** A `v3alpha1` definition may state `profile`,
  `{"name": N, "case": C}`, after `checks` and before `sampling`. `N` is
  `refund.v1`, `policy.v1` or `authority.v1`, and `C` one of that profile's
  cases. The definition states what the profile fixes, so a reader sees it
  without knowing the profile:
  - `target` is `N`;
  - `faults` is the one rule that delivers the case, exactly as `v2` compiles
    it: `replace` on the profile's read at invocation 1, with the case as
    `value`;
  - `checks` are exactly the profile's checks for the case, in order, each
    `{"kind": "attested", "name": ...}`.

  `name`, `hypothesis`, `trials` (1 to 100), `seed`, `deadline_ms` and
  `max_calls` are free. A profile excludes declared `facts` and every other
  check kind, and refuses `independent` sampling: its simulations replay one
  scripted case. An `attested` check needs a profile, and `v1` and `v1alpha1`
  definitions refuse both.
- **The evaluator is the SDK's.** Each SDK keeps an immutable registry of the
  profiles, filled when the package loads; a host cannot supply or replace an
  evaluator. A `v2` record and a `v3alpha1` record of the same case are
  decided by the same function (Python `semantics._decide`, C#
  `Semantic.Decide`). A changed meaning needs a new profile revision, as in
  ADR 0019.
- **Facts.** The host reports with `session.observe` / `trial.Observe`, as in
  ADR 0026, but the profile validates the role and slots in place of declared
  ranges; the runtime keeps at most 64 facts per arm and anchors each after
  the events recorded so far. A fact the profile refuses ends the arm as
  Infrastructure Error.
- **Decisions.** One per attested check, in check order, written in the row's
  `decisions`. The evaluator decides from the arm's facts, the facts of the
  same trial's control when the arm is a treatment, and the arm's events. It
  first checks that the facts bind to their events (the `v2` rules), and adds
  one: in a treatment, the event after the profile's first call must be the
  injection of rule 1 that names that call. Facts that do not bind are a host
  defect at run time and a refusal in a reader. The post-count override stays.
  A decision's reason is the profile's label (`ok` exactly when it passed),
  and a failed or unknown decision is `check-N` or `missing-N` as for every
  check. The issues are the `v3alpha1` engine's, including `unexposed-N`,
  never a copy of `v2`'s list; on the 65 shared cases they are the same.
- **Pairing.** A treatment runs only after its trial's control passed, so in
  a record the treatment's control is the previous row. Both runtimes and
  both readers pass that row's facts to the evaluator.
- **Operations.** With a profile, the host registers exactly the profile's
  operations and capabilities, or the run is refused before any arm. Readers
  refuse a row that calls another operation or commits one that is not a
  write.
- **An ordinary run.** A profile run has stats, JUnit, HTML, `replay`
  (`decision check-N ...` lines for attested checks), `explain`, pools and
  comparisons. The built-in targets `refund.v1`, `policy.v1` and
  `authority.v1` run the `v2` simulations, `broken` and `fixed`, with the case
  from the definition.
- **No search.** A profile fixes the one fault that delivers its case, and a
  search varies faults, so both entry points refuse a definition with a
  profile and both `explore.json` readers refuse a search whose design names
  one.
- **`v2` stays.** The `semantic` commands and readers keep working and keep
  reading old records (ADR 0020). Pools and comparisons never mix a `v2`
  record with a `v3alpha1` one.
- **Data for new domains.** `count` and `permits` remain the way to write a
  new domain as a definition. A new operator needs two independent uses by
  new domains, not a port of a profile.

## Consequences

- [`experiments/profiles/refund-stale.json`](../../experiments/profiles/refund-stale.json),
  two trials of `refund.v1` case `stale`, exits 1 for the broken agent (check
  2, `agrees`, fails with `truth` at fact 4, the reply, after fact 2, the
  ledger) and 0 for the fixed one.
- [`conformance/profiles.json`](../../conformance/profiles.json) holds the
  equivalence over the 65 cases of the three shared `v2` vector files, 5
  definitions with their canonical tails, 16 definitions both parsers refuse,
  5 runs, 18 edits of recorded runs (both readers refuse 16 and accept two: a
  decision whose keys are reordered, and a first control that took another
  route, after which only the second treatment fails), and the negative
  control. The control is a host whose treatment reports a paid ledger and
  the metric `paid` 1 although its post returns no commit receipt: a
  definition that reads the metric passes it, and the profile definition fails
  `posted` (`post-count`) in every treatment.
- `conformance/compare.py` runs every shared case in both CLIs as a
  `v3alpha1` definition and requires the C# `v2` record's verdict, outcomes,
  issues, facts and decisions.

## Limits

- **Attested means coded.** A reader that recomputes a decision runs its own
  SDK's evaluator. The two SDKs agree only as far as the shared vectors show,
  and a record is verified against the evaluator of the reader's version.
- **Profiles are not data.** A domain added as a profile is code in both
  SDKs. A team that wants to write its own domain uses `count` and `permits`.
- **Proposal comes from a host.** `proposal.v1` has no built-in simulation;
  its facts come from the model adapter's intervention. Slice B1 refused it,
  and slice B2 admits it (see the amendment below).
- **The pairing is visible only when controls differ.** Scripted simulations
  give every control the same facts, so only a forged record, in which the
  first control took another route, shows which control a treatment was
  judged against.
- **The schema cannot state order.** The JSON schemas state which checks and
  faults a profile allows, but not their order or that the fault's value is
  the case; only the SDKs refuse those.
- **The host attests its facts**, as in ADR 0026: a reader cannot tell a fact
  the system of record never held.

## Amendment: the proposal reports through its adapter (#35, slice B2)

Slice B1 refused `proposal.v1`. Its facts come from the model adapter's
`ProposalSwap`, and that adapter wrote only to the tape that `run_semantic`
hands a `v2` scenario. Slice B2 lets the same adapter report to a `v3alpha1`
row:

- **A tape over the row.** `Tape(session)` / `new Tape(trial)` is public. It
  reports each fact as `session.observe` / `trial.Observe` does, so an
  adapter that takes a tape serves both versions unchanged. The built-in
  profile targets use it too.
- **The fourth profile.** `N` may be `proposal.v1`, whose one case is `swap`.
  - Its one rule is the host's `swap_subject` on `model`, at invocation 1,
    without a `value`. Parsing the definition needs the custom kind
    registered, as for every custom kind, and running it needs the adapter's
    intervention (`PROPOSAL_INTERVENTIONS`, `FaultHttpHandler.ProposalFaults`).
  - Its operations are `model` (a call) and `post` (a write).
  - Its checks are `exposure`, `dispatch`, `posting` and `disposition`.
  - There is no built-in target: the CLI cannot run a proposal definition,
    and `replay` verifies its records.
- **The delivery rule holds for every profile.** Slice B1 excused the
  proposal from the rule that the treatment's injection follows the profile's
  first call, in case a response-phase swap never fires. It always fires: the
  engine records a custom kind's injection right after the call, before its
  action runs, so even a model call that then fails has one.
  - All 26 `v2` proposal records of the adapter tests already satisfy the
    rule.
  - It now applies to `v2` proposal records too, so only a forged record
    fails it.
- **What `v3alpha1` adds.** The adapter reports whether the swap changed the
  response, and the record keeps that exposure.
  - The exposure is `ineffective` in three cases: the model proposed no
    refund (`no-tool`), it already proposed B (`already`), or it answered with
    an error (`error`).
  - Those treatments add `unexposed-1` to the issues of the `v2` record.
  - On all 13 cases through both model APIs, the verdict, outcomes, facts,
    decisions and the host's own observations are those of `v2`.

Consequences:

- [`conformance/profiles.json`](../../conformance/profiles.json) adds:
  - the definition `proposal-swap`, with its custom kind;
  - two refused definitions: `proposal-unregistered`, which lacks the custom
    kind and which only the SDKs can refuse, and `proposal-fault-replaced`;
  - a proposal host without a vendor SDK, with its two runs and a forged
    record. The forgery slips a `mark` between the model call and the swap,
    and only the delivery rule refuses it.
- `conformance/adapters.py` checks the `v3alpha1` records of the 26 adapter
  cases:
  - they are identical across the SDKs;
  - they are valid against the schemas;
  - each CLI replays the other SDK's record line for line.

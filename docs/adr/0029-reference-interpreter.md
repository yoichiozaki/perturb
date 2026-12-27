# 0029 - A reference interpreter both SDKs can fail

**Accepted.** A test-only interpreter in `conformance/` computes, from numbered
rules of the contract, the record that a run must write. Both SDKs must write
that record, and both readers must accept it and refuse the records that
break a rule
([#32](https://github.com/yoichiozaki/perturb/issues/32), theme 1 of the
[2.0 roadmap](../../ROADMAP.md#200--proof-not-agreement);
[ADR 0020](0020-road-to-2.md)).

## Context

Every conformance gate before this one compared the SDKs with each other.
`conformance/compare.py` requires the two CLIs to write the same records and
to read each other's, and the shared vector files hold records that both
runtimes write byte for byte. A rule that both SDKs implement the same wrong
way passes all of them, unless a hand-written expectation happens to depend
on it. The two SDKs are written by the same authors from the same text, so a
shared misreading is the likely kind of mistake, and the agreement gates
cannot see it.

## Decision

- **Numbered rules.** `spec/contract.md` gains a section, "Numbered rules",
  that restates 26 rules with identifiers: ten for scheduling (`R-SCHED-*`),
  four for gathers (`R-GATHER-*`), three for attempts in `v3alpha1`
  (`R-ATTEMPT-*`) and nine for outcomes (`R-OUT-*`). Each restates what the
  contract already said, so that vectors, mutants and gates can cite it; the
  one new sentence is the reader refusal of `R-ATTEMPT-2`, below.
- **An interpreter that imports neither SDK.** `conformance/oracle.py` runs a
  workload under a `v1` or `v3alpha1` definition with the built-in kinds
  `fail`, `timeout`, `delay`, `replace`, `defer` and `response_loss`, and the
  checks `require`, `before`, `within`, `max` and `min`, and returns the rows
  and the verdict. It is in the repository only, ships in no package, and
  `conformance/fitness.py` refuses it if it imports an SDK.
- **Workloads as data.** Nine scripts in `conformance/scripts` describe what an
  agent does: marks, notes, reads, writes that commit, plain calls, branches
  on read values, caught signals, counters and gathers. Each SDK's test suite
  interprets them as a scenario (`python/tests/script.py`,
  `dotnet/Perturb.Tests/Script.cs`). Two of them are the refund agent, broken
  and fixed, and reproduce the refund golden trace in both SDKs.
- **Generated vectors.** `conformance/generate.py` draws definitions for each
  script from a fixed linear congruential generator and adds curated ones
  that reach rules a random draw rarely reaches. Of 486 candidates it keeps
  117: the curated ones, the first six drawn per script, and every other one
  that reaches a rule or a mutant no kept case does.
  `conformance/oracle.json` holds each case's definition, expected record,
  the rules it reaches and the rules it distinguishes.
- **A mutant per rule.** The interpreter has, for every rule, a mutant that
  implements that one rule wrongly. A case whose record changes under the
  mutant rejects the rule; a case whose run reaches the rule's decision
  accepts it. `fitness.py` fails unless every rule of the contract section
  has both, and unless the interpreter's rules and the contract's agree.
- **Forgeries.** For the 19 rules a record alone can show, a mutant's record
  is a forgery that every reader must refuse; `oracle.json` keeps up to six
  per rule. A reader sees neither the members of a gather nor the order in
  which held calls resume, nor host code, so the `R-GATHER-*` rules,
  `R-ATTEMPT-3`, `R-OUT-6` and `R-OUT-7` have none, and `R-ATTEMPT-1` and
  `R-ATTEMPT-2` keep only those that no other run could explain.
- **Gates.** Both suites run every case and forgery (`test_oracle.py`,
  `ScriptTests`). `scripts/qualify.py` checks that `oracle.json` is what the
  interpreter computes (`generate.py --check --oracle-only`) and runs both
  SDKs on 10,000 more cases drawn from another seed, with up to 100 forgeries
  per rule (`generate.py --sweep 10000`, written to `artifacts/`). The
  mutation gate applies twelve wrong rules to each SDK, the same rules in
  both, and every one must fail the vectors.

## Consequences

- The vectors found a defect both readers shared. A `v3alpha1` deferral is
  `applied` only if a mark or an event of another call was recorded while it
  held its call. Both readers accepted a record whose deferral claimed
  `applied` although its call committed right after the injection, which
  turns Not Exercised (`unexposed-1`) into Passed. Both readers now refuse it
  (`R-ATTEMPT-2`), and no runtime writes such a record.
- A code review then found that the contract's sentence for this rule named
  only calls, marks and commits, while both runtimes and both readers also
  count an `unknown` effect of another call. The code was consistent, so
  `R-ATTEMPT-2` now states what they do, and both suites pin it with a
  record in which such an effect is the only event during the hold.
- A Python probe ran all 486 candidates: the SDK wrote the interpreter's
  record for every one, and its reader accepted each and refused every
  refutable forgery.
- `mutations.py --shared` applies each of the twelve wrong rules to both SDKs
  at once and runs `compare.py`, which stayed green on six of them; the
  vectors reject all twelve in each SDK
  ([1.12 review](../reviews/1.12.0.md#a-reference-both-sdks-can-fail-32)).

## Limits

- **One reading of the contract.** The interpreter is independent of the SDK
  code, not of its authors. A rule that the contract states wrongly is wrong
  in all three.
- **Scope.** It covers no custom kinds, facts, profiles, evaluators, metric
  relations (`agrees`, `changed`, `committed`), sampling declarations,
  deadlines, child tasks or exploration. Those keep their hand-written
  vectors.
- **Timing.** The scripts keep marks out of a gather member until its first
  operation, because the contract leaves the order of code outside
  operations to timing.
- **Random draws miss some rules.** In the 10,000-case sweep, `R-SCHED-9`
  rejected one case and `R-GATHER-4` none; the curated cases are what reach
  them.

# 0078 - Predeclared campaigns

**Accepted.** An opt-in campaign declares a fixed cohort and its rate criterion
before outcomes are observed ([#88](https://github.com/yoichiozaki/perturb/issues/88)).

## Context

An ordinary pool sees only the records supplied to it. A convenient subset can
therefore appear to meet a rate bound after an unfavourable run is omitted.
Seed and trial alone also do not identify the task on which a fix was measured.

## Decision

- A versioned plan fixes the definition digest, system and dataset revisions,
  independent sampling, tolerance, confidence, stopping rule, exclusion policy
  and ordered task/replicate/seed/trial cells. Identifiers are aliases.
- Each group produced by `plan-campaign` uses a successive seed. The digest
  binds the redacted canonical definition without its seed or trial count.
- `verify-campaign` binds validated v3 records to the declared cells and
  preserves missing, duplicate, mismatched, unexposed and excluded work as
  explicit non-passes. It applies the existing assurance rule only after
  accounting for the declared population. A failed arm remains a failure.
- The result lists outcomes in plan order and names the plan by digest. Neither
  planning nor verification invokes a remote service or stores private task
  payloads.

## Consequences

Existing definitions, run records and `pool` retain their meaning. A campaign
does not prove the host's independence declaration or task aliases are truthful.
Task-aware comparison and authorized live campaign execution require separate
implementation; rendering existing live tables is not a completeness gate.
The existing run manifest limits each value to 128 characters. Two 64-character
dataset aliases plus `@` produce 129 characters: that valid plan cannot be
bound to a valid record until the manifest contract is extended.

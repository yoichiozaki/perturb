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
  Cell identity is `(task, replicate, trial)`; the seed still binds evidence.
  Dataset `id` and `version` are each at most 63 characters so `id@version`
  fits the manifest's 128-character value limit.
- Each group produced by `plan-campaign` uses a successive seed. The digest
  binds the redacted canonical definition without its seed or trial count.
- `verify-campaign` binds validated v3 records to the declared cells and
  preserves missing, duplicate, mismatched, unexposed and excluded work as
  explicit non-passes. It applies the existing assurance rule only after
  accounting for the declared population. A failed arm remains a failure.
- The result lists outcomes and evaluability flags in plan order and names the plan by digest. Neither
  planning nor verification invokes a remote service or stores private task
  payloads.
- `compare-campaign` requires the same campaign name and complete
  `(task, replicate, trial)` key set on both sides. It pairs evaluable outcomes
  by that key, never by seed; differing seeds and plan digests are provenance,
  not task identity. It reuses the existing Newcombe/McNemar paired arithmetic,
  and non-evaluable cells make an apparent improvement insufficient.
- `integrations/agents/live.py --campaign PLAN` runs only the declared
  task/replicate/seed groups. Each host record carries the campaign, task,
  replicate, system, revision and dataset aliases; the table renderer remains
  a renderer and does not establish campaign completeness.

## Consequences

Existing definitions, run records and `pool` retain their meaning. A campaign
does not prove the host's independence declaration or task aliases are truthful.
Campaign comparison refuses different cell populations rather than silently
discarding unpaired work. Scripted campaign executions exercise the same host
and ledger paths without contacting a model endpoint; live evidence still
requires the owner's authorized run.

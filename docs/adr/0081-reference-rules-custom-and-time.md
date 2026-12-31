# 0081 - Reference rules for custom kinds and virtual time

**Accepted.** Extend the independent reference interpreter with the behavior
already implemented by the Python, C# and TypeScript engines for registered
custom fault kinds and virtual time ([#94](https://github.com/yoichiozaki/perturb/issues/94)).

## Context

The oracle's numbered rules covered selection, attempts and outcomes, but left
registered kinds and virtual time to agreement among the SDKs. Agreement alone
cannot show that the shared behavior is correct. These two groups freeze the
existing contract as independent rules and generated vectors.

## Decision

- Custom handlers in scripted workloads are declared in a script-level
  `handlers` map. A handler states `fail` or `continue`; its optional `phase`
  defaults to `admit`. A continuing handler remains `unknown` until an
  explicit `expose` workload step resolves the pending attempt and rule to
  `applied` or `ineffective`. The step resolves the oldest pending report,
  matching the order in which ordinary sequential operations expose them.
- The workload's `wait` step calls the SDK's virtual clock. Sleeps emit no
  events. The reference interpreter independently schedules gather sleepers
  by `(wake-up time, registration order)`. The `deadline_ms` safety stop
  remains real-time; virtual time alone never expires it.
- Rule wording explicitly separates an applied custom stop from a continuing
  custom effect, preserves `Unchanged` replacement semantics, and distinguishes
  virtual clock bounds from the real deadline and cancellation controls.

## Consequences

Generated records now have a language-neutral oracle for the two rule groups.
The three script interpreters exercise their public runtime APIs rather than
fabricating recorded events. Workload parsers reject unknown steps and fields
before any branch runs.

## Limits

Facts, metric relations, sampling declarations, outage transitions, real-time
deadline expiration, exploration, `late` and same-site effects remain outside
this slice. The reference interpreter models the ordinary gather sleep order,
not real scheduler timing or host tasks that Perturb cannot observe.

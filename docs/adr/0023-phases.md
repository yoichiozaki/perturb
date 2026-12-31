# 0023 - Two effects never act in one phase of one call

**Accepted.** In `perturb.dev/v3alpha1` ([ADR 0020](0020-road-to-2.md),
[ADR 0022](0022-exposure.md)) every fault kind acts in one phase of a call, and
a definition whose rules could put two effects in one later phase of one call
is refused before any arm runs, naming both rules. The
[contract](../../spec/contract.md#attempt-evidence-v3alpha1) states the rules;
this record states why ([#34](https://github.com/yoichiozaki/perturb/issues/34)).

## Context

An HTTP request has one effect slot: when `cut`, `truncate`,
`content_filter` and `malformed_arguments` meet one request, the last one
wins. The MCP adapters answer a read with 404 when `session_lost` precedes a
`replace`, so the fixture's answer never reaches the client. Exposure
([ADR 0022](0022-exposure.md)) records the masked effect as `ineffective`, so
the treatment is Not Exercised rather than passed, but only after the run, and
only if every trial meets the masking. The definition itself is the mistake.

## Decision

- **Four phases.** `admit` (before the call is sent: `fail`, `timeout`,
  `delay`, `defer`, and every custom kind by default), `dispatch` (what is
  sent, or whether it is: `replace`, MCP `session_lost`), `response` (what
  comes back: HTTP `cut`, `truncate`, `content_filter`,
  `malformed_arguments`, `swap_subject`) and `acknowledge` (after a write
  commits: `response_loss`). A call takes any number of admit effects in rule
  order and at most one effect in each later phase.
- **`cut` is a response effect.** #34 listed it under dispatch but also
  required `cut` + `truncate` to be refused. `cut` sends the request and
  stops the real response body halfway, so it competes with the rewrites for
  the same bytes.
- **Only a continuing rule can be masked.** Rules i < j conflict only when
  rule i is a custom kind. `replace` and `response_loss` end their call, so a
  later rule never acts after them: `replace` + `replace` and
  `response_loss` + `response_loss`, which the
  [fault pairs](../../conformance/fault-pairs.json) cover, stay valid, as does
  `replace` followed by `session_lost`.
- **Acknowledge belongs to `response_loss`.** It applies when the write
  commits, after every pre-dispatch handler and outside rule order. A custom
  handler has no hook there, so a custom kind may declare admit, dispatch or
  response only.
- **Apart, or refused.** Two rules are refused unless their fields prove
  they never select one call: a `chance` of 0, different named agents,
  feasible call numbers that do not overlap (from `max(start, invocation)` to
  `min(end, max_calls)`, because a rule's k-th invocation is at least the
  arm's k-th call), or different invocations counted over the same calls
  (each rule counts the calls that match its operation, agent and `after`
  mark, so invocations of rules with different filters are not comparable).
  The draws are not analysed: two rules with `chance` 1 are refused although
  their samples may never coincide. Over-refusal costs the author a field;
  under-refusal costs a silent pass.
- **The phase travels with the handler.** `perturb.phased(phase, handler)` /
  `FaultPhases.Phased(phase, handler)` returns a handler that carries its
  phase, and the adapters export their kinds that way, so hosts that merge
  the adapters' mappings, as every shipped host does, need no new argument. A
  separate registration type was considered; it would leave every existing
  host without the check until it changed its code. The price is that a host
  that wraps a handler drops its phase; exposure still records what happens.
- **Refused where the definition is bound.** Python `Experiment.validate`
  takes `phases`, and `run` and `explore` pass those of their interventions;
  C# `Runner.Validate`, `Parse`, `RunAsync` and `ExploreAsync` read them from
  the registered handlers. The message is the same in both SDKs. `v1`
  definitions are not checked: v1 is frozen and keeps the last effect.

## Consequences

- [`conformance/phases.json`](../../conformance/phases.json): 27 rule sets,
  12 refused with the same pair and phase by both runtimes, 15 accepted, all
  27 accepted under v1. Both suites also check that a refused definition
  starts no arm, that exploration refuses before its first run, and the
  phases the adapters declare.
- Exit test in `conformance/adapters.py`: the Agent Framework hosts in Python
  and .NET refuse [`cut-truncate.json`](../../integrations/agents/cut-truncate.json)
  for a run and an exploration, and the wire hosts refuse
  [`session-lost-replace.json`](../../integrations/agents/session-lost-replace.json):
  exit 2, both rules named, nothing written. The same model faults in
  [`cut-truncate-v1.json`](../../integrations/agents/cut-truncate-v1.json) run,
  both act on the first model call, and the fixed host fails; and
  [`replace-session-lost.json`](../../integrations/agents/replace-session-lost.json)
  is accepted. Each record is the same in both languages. The hosts now
  exit 2 on a definition their registration refuses.
- None of the 134 fault pairs changed: they hold no custom kind with a later
  phase.
- An HTTP request in v3alpha1 can no longer carry two response effects
  through the shipped adapters; the adapters' handling of several effects on
  one request remains for hosts that drop the phase, and both adapter suites
  still test it that way.

## Limits

- Effects of different phases are accepted even where one masks the other:
  MCP `session_lost` before a `response_loss` that drops the reply after the
  write commits, or a rewrite before a `fail`. Exposure records the masked
  effect as `ineffective`.
- A custom kind that always fails needs no phase; one declared in a later
  phase is treated as continuing, so it can be refused with a rule that it
  would in fact stop.
- The phase is host code's claim about its own handler, like exposure.

## Amendment: a replace that changed nothing (#84)

A `replace` whose replacement raises `Unchanged` does not end its call
([ADR 0073](0073-a-replacement-that-changed-nothing.md)), so a later rule of
the dispatch phase can act after it. Pairs that start with `replace` stay
valid: the later rule acts only when the replacement changed nothing, so one
effect of the phase still reaches the agent.

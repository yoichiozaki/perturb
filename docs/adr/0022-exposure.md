# 0022 - A fault that changed nothing is not a pass

**Accepted.** In `perturb.dev/v3alpha1` ([ADR 0020](0020-road-to-2.md),
[ADR 0021](0021-attempt-evidence.md)) every `inject` event carries
`exposure`: `applied` when the effect changed what the agent received,
`ineffective` when it changed nothing, and `unknown` when nobody reported what
it did. A treatment arm whose rule fired but never applied is Not Exercised
with the issue `unexposed-N`, as a rule that never fired is with `miss-N`. The
[contract](../../spec/contract.md#attempt-evidence-v3alpha1) states the rules;
this record states why ([#34](https://github.com/yoichiozaki/perturb/issues/34)).

## Context

An `inject` event meant only that the engine reached a rule. Several effects
can reach a call and change nothing:

- `malformed_arguments` on a reply with no tool call, or `truncate` and
  `content_filter` on an HTTP error response, leave every byte as it was. On
  the reference Agent Framework hosts, the malformed-call fault aimed at the
  final answer (model invocation 3) passes both variants in v1.
- `defer` on a call that is alone in flight lets nothing go first.
- When two response effects meet one HTTP request, the last one wins; the
  first was recorded as if it had acted.
- MCP `session_lost` followed by a failing rule on the same call never shows
  the client a lost session.
- A custom kind that continues leaves its effect to an adapter that the
  engine cannot see.

A run that scores these as evaluated treatments reports resilience that was
never tested.

## Decision

- **Exposure is a field of the injection.** It sits on the event it
  describes, so a reader cannot attach it to another injection, and a v1
  reader of a v3 record cannot mistake it for an event. A separate event per
  report was rejected: it would add an ordering rule and a way to forge one.
- **The runtime attests what it can see.** `fail`, `timeout`, `replace`,
  `delay` and `response_loss` are always `applied`. `defer` is `applied` only
  if an event other than a note was recorded while it waited: a mark or an
  event of another call, an `unknown` effect included (stated precisely as
  `R-ATTEMPT-2` in [ADR 0029](0029-reference-interpreter.md)); notes never
  count, so observing cannot change exposure. Outside a gather nothing else is
  in flight and `defer` is `ineffective`. A custom kind whose handler fails
  its call is `applied`.
- **An adapter reports the rest.** A custom kind whose handler continues is
  `unknown` until its adapter calls `session.expose(attempt, rule, applied)` /
  `trial.Expose(attempt, rule, applied)` with the attempt and rule of its
  `FaultContext`. Reporting an injection that does not wait for a report
  (another attempt or rule, or a second report) is a host defect: the arm ends
  as Infrastructure Error. The HTTP adapters compare the rewritten body with
  the original body serialized the same way (JSON, or each server-sent event),
  report `cut` as applied (since [ADR 0072](0072-a-cut-the-client-never-read.md),
  only when the client reads up to the cut), a rewrite of a non-2xx response as
  ineffective, and
  every effect before the last on one request as ineffective. The MCP adapters
  report `session_lost` applied when they answer 404 and ineffective when a
  later rule or the exchange ends the call first. A request that its caller
  cancels, or that the arm's stop interrupts, leaves its effects `unknown` in
  both SDKs.
- **Unexposed is Not Exercised, not Inconclusive.** #34 proposed
  Inconclusive. Inconclusive means a check could not decide (`missing-N`); an
  unexposed rule means the experiment did not run the condition it names,
  which is what `miss-N` already means. Both give exit 3. A failed check still
  gives Failed: an agent that breaks under an ineffective fault is broken
  without it.
- **Blocked is derived, not recorded.** A rule that a stopping injection
  prevented is not owed on that call, and if it never fires elsewhere the
  arm already shows `miss-N`. Recording it would add a state that readers
  must recompute anyway.
- **Readers check the set, not the bytes.** Readers refuse an exposure that
  the kind cannot have (a built-in kind other than `defer` that is not
  `applied`, a `defer` that is `unknown`, a stopping injection that is not
  `applied`, an injection without exposure) and recompute `unexposed-N`
  from the events. One exception: a custom handler that raised, or was
  cancelled or stopped, leaves its stopping injection `unknown`, which is
  allowed only in an arm that ended without a decision (`aborted`, `deadline`
  or `infrastructure`). Readers cannot check whether an adapter's report is true.
- **v1 records are unchanged.** v1 runs track reports but do not record
  them, so v1 output stays byte for byte the same.

## Consequences

- The v3alpha1 [attempt vectors](../../conformance/attempts.json) gained a
  deferral with nothing to pass (Not Exercised, `unexposed-1`; v1 passes it),
  a custom handler that raises (Infrastructure Error, its injection
  `unknown`) and four forgeries: a lost reply recorded as ineffective, a custom stop
  recorded as unknown, an unexposed rule that claims a pass, and an injection
  without exposure. The custom continue followed by `fail` is now Not
  Exercised. Of the 134 [fault pairs](../../conformance/fault-pairs.json), 48
  went from Passed to Not Exercised; every one involves `defer` alone on its
  call or a custom continue that nobody reports.
- The rewriting-fault fixtures ([`truncate.json`](../../conformance/truncate.json),
  [`content-filter.json`](../../conformance/content-filter.json),
  [`malformed-arguments.json`](../../conformance/malformed-arguments.json)) state
  each rewrite's exposure, and both adapter test suites require it: the
  error-status cases and the text-only reply are ineffective.
- Exit test: `conformance/adapters.py` runs
  [`malformed-call-v3.json`](../../integrations/agents/malformed-call-v3.json),
  [`malformed-text.json`](../../integrations/agents/malformed-text.json) and
  [`malformed-text-v1.json`](../../integrations/agents/malformed-text-v1.json)
  on the Agent Framework hosts in Python and .NET, through the real OpenAI
  Chat Completions and Responses clients over scripted HTTP, in both variants.
  Aimed at the refund call the fault is applied, and the v3 record without
  the new fields equals the v1 record. Aimed at the final answer, v1 passes
  every treatment and v3alpha1 records each injection as ineffective and each
  treatment as Not Exercised (exit 3). #34 expected the broken host to fail
  and the fixed host to pass on the malformed call; on these hosts both
  variants enter the tool and return the parsing error to the model, so both
  pass, and the exit test shows the exposure contrast instead.
- Exploration counts an unexposed rule as missed, and a `v3alpha1`
  `explore.json` gives each candidate `exposures`: per rule, the treatments in
  which it applied, was ineffective or stayed unknown. Both CLIs write the
  same counts; a reader cannot recompute them from the evidence, which holds
  one trial.
- A v3 injection has one more field: the readers' pre-decode allowance grew
  from seven to eight values per event. The densest v3 record, whose workload
  reports every custom effect as ineffective, grew from 80.1 MiB to 84.4 MiB,
  and `conformance/limits.py` writes and cross-reads it in both SDKs.

## Limits

- Adapters are trusted host code. A wrong report is a wrong record.
- Exposure says that the agent received something different, not that its
  logic depended on the difference.
- Two effects of one phase on one call, such as `cut` and `truncate` on one
  request or MCP `session_lost` before `replace` on one read, are now refused
  before any arm runs ([ADR 0023](0023-phases.md)). Effects of different
  phases can still mask each other; exposure records the masked one. A
  public port that replaces the adapters' access to private engine members
  is the next slice of #34.
- Only the HTTP and MCP adapters continue a custom kind, and both report it.
  The A2A adapter's `task_failed` fails its call, so the runtime attests it;
  the tool adapters offer no custom kind. A third-party adapter that continues
  and never reports leaves its injections `unknown`, so its treatments are Not
  Exercised rather than passed.
- `explore.json` does not count exposures yet.

## Amendment: a replacement that changed nothing (#84)

`replace` is no longer always `applied`. A replacement that returns what
the real read would return raises `Unchanged` (C# `UnchangedException`);
in a `perturb.dev/v3alpha1` arm the injection is then `ineffective` with
`stop: false` and the call goes on to its later rules and its read
([ADR 0073](0073-a-replacement-that-changed-nothing.md)). Readers accept a
`replace` as `applied` or `ineffective` and refuse one whose `stop`
differs from whether it is `applied`.
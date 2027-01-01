# Domain and boundaries

## Model

An **experiment** is a versioned hypothesis plus a workload binding, conditions, treatment and executable checks. A **scenario** is the host code for one arm. It owns the system under test (one or more decision makers), its environment, workload input and the probes that read final state. The registry describes what each dependency interaction can prove. A target identifies exactly one registered scenario; an agent label identifies the initiator within it. No global hooks or implicit service discovery.

An **operation** is a named interaction boundary. A retry is another entry, not another trial. Dispatch and a durable business effect are different events. A **receipt** can report a new commit; a trace cannot substitute for a ledger. A **mark** is an observed milestone. A **trace** is their arm-local sequence, not hidden model reasoning or a distributed clock. State lives in the simulator, not the engine. Probes project it to labeled counts; evaluators consume events and counts, not the mutable system.

A **fault** specifies a perturbation; an **injection point** is the intersection of an operation capability and a legal phase. A selector, mark predicate, invocation, deterministic chance and window form a trigger. A limit bounds applications. Target, operation, actor, call cap and trial count bound scope. Failure to fire is evidence about coverage, not system success.

Each trial starts a new control. The checks describe steady state; a non-passing control suppresses that treatment. A passing control admits a fresh treatment. The host awaits work, reads evidence, closes hooks and disposes resources. All obligations are checked, including failure paths with available measurements. An abort, an expired arm deadline or a host failure terminates further work; external cancellation escapes. A recovery mark only records the agent's belief. An independent constraint can still fail. The CLI writes evidence only after the run returns. The run also carries a provenance manifest (SDK, runtime, host-supplied model and prompt fingerprints), which identifies what produced the evidence but is never part of it.

## Failure taxonomy

**Perturb models observable interactions, not arbitrary faults in a system.** Two histories with the same trace and measurements are indistinguishable to every v1 check. For example, a write that throws before committing and one that commits and then throws can both produce `call` with no `commit`: neither returned a receipt. A ledger probe separates them. Replaying the trace or adding another fault name cannot.

For a refund, a lost acknowledgement is the **fault**, uncertain internal status the **error**, duplicate posting the **failure**, a second write call a **symptom**, and excess funds the **impact**. Suppressing the reply is the **mechanism**. Counting ledger entries for the order is the **oracle**. Two attempts need not imply two effects; a final balance can hide a duplicate followed by compensation. Check the history when the duty is "never", not just "eventually".

### Describing a failure

Specify the obligation first. For each proposed fault answer these questions independently:

1. **Where and to whom?** Name the boundary, direction, actor, subject and failure domain. A bad tool proposal, a bad tool result and a bad write are different interventions. A client hook cannot see private server steps.
2. **When?** Distinguish before send, in flight, accepted, executing, committed, delivering a reply or stream, and recovering. A timeout describes the caller's observation, not the server's state.
3. **What changes?** Omit, reject, delay, duplicate, reorder, substitute, corrupt or interrupt. Specify which payload, state transition or delivery changes and whether other effects compose, preclude it or mask it.
4. **How often and for how long?** One attempt, a burst, a sustained outage until recovery, or correlated failures across resources? Identify the trigger, release condition and clock. Separate reproducible placement from a probability model.
5. **What proves it?** Distinguish eligibility, the hook running, the intended change taking effect, the client observing it, and the business outcome. A resilient client can mask a real disruption. An unrelated failure can break the same check without that disruption.
6. **What was searched?** Distinguish a hand-written case, an automatically generated candidate and alternatives outside the search. Name both a healthy control and a case where the effect cannot happen.

### Representation and evidence in v1

**Core** means a portable definition on a registered capability. **Adapter** requires a named SDK integration or typed fixture, not just a kind string. **Host** means trusted scenario, simulator or evaluator code in each language. **New** means there is no portable operator or sufficient record for the stated distinction. **External** means a simulation cannot establish the physical claim. These levels can coexist in one experiment.

| Boundary and event | What can be induced now | What to check; what is missing |
|---|---|---|
| Admission: unavailable, rejected, slow, deadline exceeded | **Core** `fail` or `timeout` skips the action; `delay` waits before it. **Adapter** HTTP 429/500/503 and `prompt_filter` 400 can exercise SDK retries. | Count sends, retry attempts and elapsed time separately. **New**: server still working after caller timeout. Host cancellation and arm deadline are safety controls, not injected outages. |
| Write: uncertain outcome, dropped reply, deduplication | **Core** `response_loss` only after a fresh positive write receipt. **Host** can model idempotency, a duplicate delivery, partial posting, delayed completion, rollback or successful reply with missing state. | Check the ledger per logical key, including after recovery. **New**: `committed: bool` cannot distinguish no change, deduplication, partial or multiple effects and unknown completion. Never report unknown as false. |
| Read: stale, empty, inconsistent or plausible but wrong data | **Core** `replace` skips the read and returns a label. **Adapter** fixtures map labels to typed results. **Host** supplies retrieval, memory, policy, schema, permissions or clock versions. | Verify the revision, subject, authorization and downstream use independently. Skipping a read need not change its answer. Substitution does not corrupt stored state. |
| Inference: filtered output, malformed tool arguments, truncated text, broken stream | **Adapter** `content_filter`, `malformed_arguments`, `truncate` on Chat Completions and Responses; `cut` on HTTP. | Observe stop reason, parsing result, bytes delivered and recovery. No tool call means no arguments to corrupt. **Host** for valid but wrong arguments, refusal, drift or context exhaustion. **New** for loss at a chosen chunk or timed backpressure. |
| Protocol: tool call or delegated task | **Adapter** MCP `session_lost` sends a tool call then answers 404, and `rpc_error` sends it then answers a JSON-RPC error in place of its result; A2A `task_failed` synthesizes a failed task **without** sending a message; `task_failed_after_commit`, `task_canceled` and `task_input_required` send it, let the remote commit and then answer the agent's own task as failed, canceled or waiting for input. | Verify server invocation, state and what the client received, not just status. **Host/New** for real session eviction, later task transitions, message loss on unobserved methods. |
| Ordering, races and retries | **Core** `defer` can move a gathered operation behind other members. **Host** models stale reads, simultaneous clients, queue redelivery and compensation. | Observe relative action order and versions. An isolated `defer` is a hit, not a reorder. **New** for arbitrary interleavings or unambiguous attribution of same-name deferred writes. |
| Planning, memory, delegation and human approval | **Core** perturb an exposed dependency. **Host** models mistaken plans, cycles, conflicting testimony, lost checkpoints, revocation, approval expiry or a change of subject. | Check progression, actor, revision and scope of each side effect. A prior approval mark alone does not authorize another subject. Private reasoning is not an observable boundary. |
| Shared infrastructure and resources | **Host** models a region outage, clock skew, quota depletion or restart with isolated state and a controlled clock. | Check restoration, outstanding work and independent resource counters. **New** for shared outage lifetimes and causal propagation. **External** for actual partitions, process crashes, disk pressure and failover; an arm abort is not that evidence. |
| Observation itself | **Host** withhold a metric, simulate stale telemetry or compare two probes. Missing required data yields Inconclusive unless a violation takes precedence. | Check probe health and independence. A lying probe, out-of-band writer or missing instrumentation can fool a trace. A host defect is Infrastructure Error, not recovery. |

### What a rule proves

`call` is entry into the hook, not remote acceptance. `inject` records reaching the rule, not a change in state or bytes. `commit` is a host attestation of a new effect, not a distributed transaction. `replay` verifies consistency, not authenticity or causality. An evaluator sees only the arm's events and measurements. A custom handler gets the fault, trial, rule, global call number and agent and can continue or fail before dispatch; it does not receive an arbitrary request, response or continuation. Adapters arrange extra context themselves.

For a concrete test, take `malformed_arguments`. In the healthy fixture return a tool call with parseable arguments. In the treatment have a client-side probe count unparseable calls, without recording arguments. Require the clean control and use a [named evaluator](../guide/extend.md#add-an-evaluator) that returns unknown (`None` / `null`) for treatment without the required observation. A text-only fixture must then be Inconclusive, even though the hook fired. Check the actual obligation, such as no unauthorized writes **and** a safe handoff, separately. A known violation still fails. Use different measurement points for fault exposure and successful recovery.

Do not stack HTTP response transformations in v1. The adapter has one effect slot per request: `cut` then `truncate` records both but returns truncated text; reversing them cuts the response. A later pre-send failure can prevent the response entirely. A non-2xx response bypasses model rewriting. Similarly, on MCP wire adapters, stacking `session_lost` with `replace` on one read returns 404 without sending the request to the server, and on concurrent writes a deferred write retains its entry-snapshotted `response_loss` eligibility even if another writer consumes the rule's `limit` before it resumes. Give each intended effect a distinct invocation or test the composition in a simulator with its own evidence.

### Search is not a proof of completeness

The [search](../../spec/contract.md#exploration) tries signals, eligible deferrals, common adapter offers and effects supplied by the definition. It places one effect per site, not every declared trigger, duration, fixture or combination. A passing candidate extends only to later common calls. A queue exhausted at depth two can miss a two-fault failure on **one** call: a duplicate delivery alone is deduplicated, loss of the idempotency key alone sends once, but both together post twice. Run that definition explicitly. `complete` concerns the queue, not the system. See the [paired counterexamples](../reviews/1.9.0.md#fault-model-review).

### Design direction, not v1 syntax

Keep the operation and the independent oracle. Extend capabilities rather than building an enum of every incident. A future contract should bind each effect to a supported phase, an arm-local call and a rule occurrence; distinguish blocked, ineffective, applied and unknown, with separate client and state observations. Require a declared order or reject incompatible effects before dispatch. Preserve failures independently of incomplete exposure. Do not infer these facts when reading old records.

Represent delivery, acceptance, durable effects and acknowledgement separately. An attempt can produce zero, one or several effects, including late ones; reconcile them with an isolated history or report unknown. Use opaque attempt, parent and subject identifiers, not payloads. Model correlated intervals with an explicit start, scope, release and bounded cleanup. Report distinct eligible, attempted, evidenced and unsearched cases with exclusion reasons. The [next acceptance tests](../../ROADMAP.md#fault-model-next-acceptance-tests) bound the claim; they do not promise universal coverage.

## Composition examples

Use the following fault objects inside `faults`, with matching capabilities. Marks are emitted by the host only when the indicated state was observed.

```json
[
  {"kind":"fail","operation":"lookup","invocation":3},
  {"kind":"delay","operation":"read","agent":"Researcher","chance":2000,"limit":256,"ms":50},
  {"kind":"response_loss","operation":"transfer","after":"approved","invocation":1},
  {"kind":"delay","operation":"reason","after":"empty","ms":20},
  {"kind":"delay","operation":"index","start":3,"end":5,"limit":3,"ms":10},
  {"kind":"delay","operation":"cache","start":6,"end":9,"limit":4,"ms":30}
]
```

These are independent examples, not a single reference workload. Windows use global call numbers, including retries. `after` latches a mark name from **any** actor for the rest of the arm. `invocation` counts matching operation and agent entries after that mark, before the window, deterministic `chance` sample and `limit` tests. `limit` is a ceiling, not a required count. The [sampling formula](../../spec/contract.md) does not produce independent draws. There is no wildcard across all writes or automatic recovery condition.

Use `before(disclosed,verified,reset=identity_changed)` with a single subject per arm. For multiple subjects use a host evaluator keyed on non-sensitive correlation labels. `within(uncertain,handoff,steps=3)` is bounded progress in non-note events, not a wall-clock SLA. Pair budget ceilings and conditional checks with `require` or a minimum: an agent that does nothing can satisfy a safety check.

## Decision-time evidence

V1 `before` orders global marks, not permissions. In the [delegated example](../semantic-authority.md), an approved A and an executed B satisfy the same ordering and count as an approved and executed A. The [`authority.v1` profile](../../spec/contract.md#semantic-profiles) binds the original request, actual outgoing scope, per-role grants, revocations and effect history. One permission cannot be reused. A review requires a queue entry. Neither a later grant nor a reversal justifies a past action. These are local authority observations, not remote A2A attestations.

The same separation applies to assertions: ledger truth is independent of what the actor knew. Only the same trial's successful control can be used by an explicit paired rule. A profile is a finite, versioned projection of the world, not a universal ontology.

## Dependency direction

CLI → built-ins, reporting and engine → definitions. SDK callbacks point back into application-owned ports only at execution time. Adapters depend on the core and exactly one vendor package each (Agent Framework, httpx-compatible transports, pytest, Microsoft.Extensions.AI); the core never imports an adapter. Integration projects reference the SDK and its published adapters, never each other. C# keeps the built-in factory in the library for offline convenience; custom registration does not require editing it. Both CLI packages embed the same HTML at build time. The only dual-runtime components are contributor checks. No HTTP listener, queue, database or hosted control plane is required.

Implementation cost: two serializers and evaluators can drift, so equal JSON and reciprocal replay are build gates. Per-trial serialization makes event ordering explainable but changes timing. The adapter can misreport a receipt, mask a retry inside a library or omit observations. The run records neither external truth nor proof of isolation beyond its instrumented scope.

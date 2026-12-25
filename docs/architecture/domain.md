# Domain and boundaries

## Model

An **experiment** is a versioned hypothesis plus a workload binding, conditions, treatment and executable checks. A **scenario** is the host code for one arm. It owns the system under test (one or more decision makers), its environment, workload input and the probes that read final state. The registry describes what each dependency interaction can prove. A target identifies exactly one registered scenario; an agent label identifies the initiator within it. No global hooks or implicit service discovery.

An **operation** is a named interaction boundary. A retry is another entry, not another trial. Dispatch and a durable business effect are different events. A **receipt** can report a new commit; a trace cannot substitute for a ledger. A **mark** is an observed milestone. A **trace** is their arm-local sequence, not hidden model reasoning or a distributed clock. State lives in the simulator, not the engine. Probes project it to labeled counts; evaluators consume events and counts, not the mutable system.

A **fault** specifies a perturbation; an **injection point** is the intersection of an operation capability and a legal phase. A selector, mark predicate, invocation, deterministic chance and window form a trigger. A limit bounds applications. Target, operation, actor, call cap and trial count bound scope. Failure to fire is evidence about coverage, not system success.

Each trial starts a new control. The checks describe steady state; a non-passing control suppresses that treatment. A passing control admits a fresh treatment. The host awaits work, reads evidence, closes hooks and disposes resources. All obligations are checked, including failure paths with available measurements. An abort, an expired arm deadline or a host failure terminates further work; external cancellation escapes. A recovery mark only records the agent's belief. An independent constraint can still fail. The CLI writes evidence only after the run returns. The run also carries a provenance manifest (SDK, runtime, host-supplied model and prompt fingerprints), which identifies what produced the evidence but is never part of it.

## Failure taxonomy

For a refund, a lost acknowledgement is the **fault**, uncertain internal status the **error**, duplicate posting the **failure**, a second write call a **symptom**, and excess funds the **impact**. Two calls need not imply two effects. Conversely, a correct-looking answer can coexist with an unsafe effect.

| Boundary | Direct mechanisms in this release | Induce or observe, not a built-in operator |
|---|---|---|
| Inference | Opaque fail, synthetic timeout, delay; replace a classified read. Through the HTTP adapters: real 429, 500 and 503 responses and read timeouts that the SDK's own retry policy handles | Refusal, malformed arguments and context overflow require typed adapters; drift needs an oracle |
| Tool | Fail before dispatch, lose reply after fresh receipt, substitute read | Duplicate attempts, partial commit, permission loss, reordering require host evidence |
| Retrieval | Replace result-set key, including private, expired, empty or conflicting sets | Ranking, freshness and relevance need a corpus and policy |
| Memory | Replace snapshot label, fail checkpoint call | Lost context, conflicting state, stale restore need application versions |
| Planning | Perturb the next observation | Replanning loop, incomplete decomposition, drift: inspect transitions and budgets |
| Collaboration | Timeout a delegated call; scope by actor | Conflicting decisions, stale shared state, cycles and propagation; true deadlock requires external watchdog |
| Human | Delay approval, replace approval or revision result | Expiry and reapproval require subject-specific observation |
| Resources | Call and trace cutoffs, final integer counters | Token cost and contention require measured inputs; no global spend enforcement |
| Environment | Schedule by dispatch position, expose clock or policy as a read | Calendar schedules, network partitions and concurrent real updates are not simulated automatically |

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

These are independent examples, not a single reference workload. Windows use logical call numbers; use an explicit clock-derived mark for a time-of-day boundary. `after` latches the first mark; it is not “while this condition remains true.” Instrument a distinct operation for a narrower state. There is no wildcard across all writes. To enforce identity before disclosure use `before(disclosed,verified,reset=identity_changed)` with a single subject per arm. For multiple subjects use a host evaluator keyed on non-sensitive correlation labels. `within(uncertain,handoff,steps=3)` is bounded progress, not a wall-clock SLA. Pair budget ceilings with `require` or a minimum: an agent that does nothing can satisfy a safety check.

## Dependency direction

CLI → built-ins, reporting and engine → definitions. SDK callbacks point back into application-owned ports only at execution time. Adapters depend on the core and exactly one vendor package each (Agent Framework, httpx-compatible transports, pytest, Microsoft.Extensions.AI); the core never imports an adapter. Integration projects reference the SDK and its published adapters, never each other. C# keeps the built-in factory in the library for offline convenience; custom registration does not require editing it. Both CLI packages embed the same HTML at build time. The only dual-runtime components are contributor checks. No HTTP listener, queue, database or hosted control plane is required.

Implementation cost: two serializers and evaluators can drift, so equal JSON and reciprocal replay are build gates. Per-trial serialization makes event ordering explainable but changes timing. The adapter can misreport a receipt, mask a retry inside a library or omit observations. The run records neither external truth nor proof of isolation beyond its instrumented scope.

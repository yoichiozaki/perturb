# 0003 — Bound execution and verify recorded injections

**Accepted for local evaluation.** An experiment file describes data, not executable code. A host registers callbacks and operation capabilities. The CLI cannot load arbitrary code or route effects to a URL. The default targets keep state in memory. No automatic rollback, production routing, arbitrary expressions or implicit success on missing evidence.

The first record readers checked operation and phase but accepted a recorded hit after its configured chance was edited to zero. Both readers returned exit 0. Extract a per-arm scheduler in each language and reuse it for dispatch and verification. Check recorded hits against selectors, entry-time state, declaration order, prior applications, dispatch budgets and observed commits. Both readers now reject the altered record with exit 2. Preserve independent implementations across languages: reusing a single executable engine would make this differential check less useful.

Record normalized executable configuration but omit the hypothesis and payloads. Preserve ordering rather than clocks. This permits local comparison without a service and reduces accidental data capture. It also loses timing, identity, plugin implementation and external state. Adding telemetry after the fact cannot establish a real commit. Trusted host code can still supply incorrect observations; use a separate ledger and maintain provenance outside the editable record.

Rejected alternatives: trusting a persisted pass bit, running host plugins during replay, or interpreting a fault file as privileged script. Each would make old evidence difficult to review safely. A future signed envelope should cover the original observations and build identity without changing deterministic trace equality.

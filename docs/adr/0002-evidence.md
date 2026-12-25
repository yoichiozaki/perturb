# 0002 — Separate a dispatch, commit, acknowledgement and outcome

Accepted after running the same refund plan on both runtimes. Both versions reported `resolved` after the lost acknowledgement. Only the broken trace had two commits and the independent ledger counted two instead of one. A retry assertion alone would also reject safe deduplicated replay.

Keep three operation capabilities: opaque calls, replaceable reads and receipt-bearing writes. Do not create a subclass per agent, provider or failure combination. Bind ports by label at startup; use a typed receipt only when mutation is observable. A receipt indicates a **new** commit, not a successful lookup of an existing key. `response_loss` has one legal phase, so a free phase selector would add invalid combinations. Require a progress check or lower bound as well as a ceiling; doing nothing is not resilience.

Consequences: hooks are explicit, a dishonest adapter can fabricate evidence, and local sequence numbers do not imply distributed causality. Require a separate state probe when the decision involves money. The baseline checks the same obligations, so treatment-only duties must use conditional checks, not an unconditional requirement that the fault happened.

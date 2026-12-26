# 0019 - Replay bounded evidence rather than trusting a semantic score

**Opt-in, unreleased.** Keep v1 and its evaluator semantics intact. Use a
`perturb.dev/v2` envelope with a closed, versioned profile and case. Profile
revision selects an immutable vocabulary, producers, checks in declaration
order and a single intervention. Changing any of them needs a new revision.
No free-form rules, metric prefixes, hidden text or cross-arm identifiers.
The CLI uses `semantic run`, `semantic verify` and `semantic explore`; v1
statistics, pooling, comparison and generic exploration must reject v2.

Each arm owns an ordered tape of at most 64 immutable facts. The role is a
profile-defined producer/predicate pair. Other fields are synthetic integer
slots (`subject`, `value`, `revision`, `actor`, `unit`, `source`), `complete`
and the anchor (number of trace events already observed; zero before the first).
Fact ordinals are one-based in capture order and break ties. Only earlier
observations can support a claim. Each decision or posting is itself a fact,
not a lookup by mark name. Facts are local to one trial and arm. Unknown is
not evidence of absence. The host is trusted to report the observation at
the boundary, not to decide whether it satisfies an obligation.

Reuse native scheduling, cancellation, control suppression, trace verification
and defect handling. Compile the declared checks into private evaluator slots
for execution only. On replay, validate the exact compiled design and trace,
then recompute each slot from the facts, including any paired obligation,
without executing the producer. Reject mismatched explanations, outcomes,
issues or verdict. This verifies consistency, not authenticity. Do not upgrade
old records: they lack the necessary observations.

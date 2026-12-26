# 0020 - Reach 2.0 through a new contract, not a redefined one

**Accepted for planning.** 2.0 changes event meaning: commits, injections and
facts name the attempt that caused them, handler returns are recorded,
`response_loss` `limit` is consumed at commit, and a selected rule that changed
nothing no longer counts as exercised. [Compatibility](../compatibility.md)
requires a new contract version for a changed event meaning, and
`perturb.dev/v2` is already documented on the published site as the semantic
envelope of [ADR 0019](0019-semantic-evidence.md). Do not redefine it.

Write new evidence as the opt-in `perturb.dev/v3alpha1` while the themes of the
[2.0 roadmap](../../ROADMAP.md#200--proof-not-agreement) land, and freeze it as
`perturb.dev/v3` at the release candidate. Package versions and contract
versions stay independent, as they are in 1.x. Two of the three reviews
proposed relabelling the unreleased v2 envelope as `v2alpha1` and reusing
`v2`; the published documentation, the repository's own records and the rule
above decided against it.

Keep strict readers for `v1alpha1`, `v1` and `v2` throughout 2.x. They verify
old records under their original rules and never receive attempt links,
exposure or facts the record did not contain. A definition may be migrated; a
record may not. v1 and v3 evidence never pool or compare with each other.

Fix readers when they reject records their own runtime writes. Both v1 readers
assumed that the oldest held call of an operation and agent made a commit; a
record in which a younger held call committed, or in which the current call
did not commit and a held one did, was refused. The commit now binds to the
call whose `response_loss` selection matches the event that follows it,
preferring the current call, then the oldest held call. Calls with the same
operation, agent and selection remain indistinguishable in v1; only v3 can say
which one committed.

Keep one rule from the 1.x reviews: agreement between the two SDKs is not
correctness. A test-only reference interpreter written from numbered contract
rules joins the gates before the v3 contract freezes. It never ships and never
imports SDK code.

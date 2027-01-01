# 0091 - Reference rules for late requests, redelivery and outages

**Accepted.** Extend the independent run and search interpreters with the
remaining three built-in `v3alpha1` effects ([#94](https://github.com/yoichiozaki/perturb/issues/94),
slice 5). This applies [ADR 0064](0064-late-requests.md),
[ADR 0066](0066-redelivery-and-same-site-placement.md) and
[ADR 0030](0030-outages-and-virtual-time.md) to scripted workloads and
supersedes the placement-only limit of [ADR 0090](0090-reference-rules-search.md).

## Problem

The status read that prevents a duplicate refund after a lost reply can
come **before** the original request commits. A customer can also receive
two refunds if a second delivery lost its key, or if a payment outage
lasts through the agent's status checks. Hand-written records test several
examples of each. They cannot tell us what to expect when a gather delay
changes which request is held first, or two domains fail together.

## Decision

- Number nine rules for late requests, six for redelivery and nine for
  outages in the [contract](../../spec/contract.md#numbered-rules). Keep the
  existing R-SEARCH-3 phase rule for same-site placement. The search
  interpreter uses the run interpreter for every candidate; neither imports
  an SDK.
- Hold a late action, not an effect fabricated at injection. `calls` counts
  admissions **after the injection**; `ms` measures virtual time from it.
  When requests complete together, order them by **call admission**, not
  by injection. Run them as the original call before the incoming call's
  window transitions. A clock advance is not an admission. Only `settle`
  flushes the rest.
- A script specifies what a second invocation of the write's action would
  do. It does not deliver a copy itself. `again` can supply another key,
  an unknown receipt or an exception, and `into` lets the caller distinguish
  replies. A fact reported by either delivery precedes both receipt events.
  A committed first delivery still loses its reply if the copy's effect
  is unknown.
- Compute outage starts and releases at the specified checkpoints. The
  first covering rule alone fails a call, but all ordinary rules count its
  entry. Count a strike, not a transition, as an injection. Release ties
  on the virtual clock in rule order, even when domains overlap.
- Give each rule an interpreter mutant. Keep forgeries only when a reader
  can refute them from the events and decisions. A reader cannot recover a
  timeout's spelling, see a missing or misplaced host `settle`, or infer
  a delivery, reply or exception that left no evidence.

## A shared defect

In `late-order/c1/v3` a timed delay puts the first writer to sleep. The
second writer is held first. They use the same ledger key. All three SDKs
settled the second call first and attributed the only commit for that key
to it. All three readers rejected their own records because the original
call numbers went backwards. Fixing the writers alone still failed: the
readers compared the ordered group with held requests in injection order.

Keep the runtime queue in call order, restoring it only when an injection
arrives out of order. The readers order their snapshots by call as well,
both the full set at settle and the subset due at the next admission.
`late-order/c2/v3` makes just two of three due together; `c3` makes all
three due together. No event fields, public APIs or `v1` semantics change.
Rerun affected workloads rather than rearranging a trace: the order can
change what the ledger did.

## Evidence and limits

The [run vectors](../../conformance/oracle.json) add 64 curated and 66
sampled cases and 77 forgeries; the [search vectors](../../conformance/search-oracle.json)
add nine searches and three forgeries. Earlier cases are unchanged. One
definition per pair of searches finds the extra refund only on the broken
agent: `late` after two calls, `lost_key` with `redeliver` at one site and
`response_loss` followed by an outage. Losing a reply without a delayed
commit, either delivery fault alone and one failed status read are
negative controls.

The [status log](../development-status.md#reference-rules-for-effects-94-slice-5)
lists commands and results. The sweep samples registered kinds; these are
synthetic handlers, not a model or wire adapter. The reference does not
simulate real deadlines, cancellation, malformed receipt objects or
arbitrary handler code. Those retain their native tests.

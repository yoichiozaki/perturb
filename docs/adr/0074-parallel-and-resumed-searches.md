# 0074 - Parallel and resumed searches

**Accepted.** Exploration can run candidates concurrently and continue a verified
`perturb.dev/v3alpha1` exploration without changing the search record format.

## Problem

A long search should use independent workers and continue after a cut without
changing the findings or trusting an unverified partial result. Completion order
is not proposal order: recording whichever candidate finishes first can change
the finding that prunes a later candidate.

## Decision

- `parallel` is a run setting from 1 to 64, default 1. Candidates may execute
  concurrently, but commit in proposal order without waiting for a whole batch.
  A proposal already in flight is seen, and at commit a superset of an earlier
  finding is discarded and counted.
- New frontiers join the queue's end. An empty generator is not exhaustion while
  work is in flight. At a cut, speculative work has no effect on the recorded
  candidates or findings; the remaining proposals are accounted for as they
  would be by a serial drain. No more candidates are started than fit in the
  remaining candidate budget.
- `resume` verifies a v3 exploration using the ordinary reader and search replay.
  Its design, registrations, target, variant, depth and `alone` set must match,
  and the new budget cannot be below the recorded candidate count. The search
  replays the recorded candidates before continuing, applying the size limit
  under the new budget. An aborted, incomplete control is rerun: the record
  does not distinguish a stop from another abort. A complete record resumes to
  itself. V1 explorations cannot be resumed.
- Both settings are absent from `explore.json`; its schema and size limit stay
  unchanged. Cancellation cancels and awaits all in-flight work.
- When parallelism exceeds one, a harness refuses the whole search if its
  environment or agent factory returns an object an earlier arm had. A row in
  the record is not enough: arms that shared state may already have passed.

### What a harness search is bound to

A definition does not hold the prompt or the agent, so a harness could resume
the search of another agent and report its verdict. `variant` is only a label.

- The host states a `workload` where it builds the harness
  (`attach(workload=)`, `HarnessOptions.Workload`, `attach`'s `workload` option
  in TypeScript): a text that names the agent's code and variant, its model and settings, tools, starting data,
  measures and custom faults. Without it, `resume` is refused.
- Its searches record the fingerprints of the workload and the prompt as
  `harness.workload` and `harness.prompt`. A manifest that sets either is
  refused, so `--manifest` cannot replace them. The texts are not recorded.
- A resume needs equal fingerprints, equal host manifest entries and the same
  SDK. This holds for a complete record too.
- `gate` refuses `--resume`: it judges the current agent, and no record can
  prove that its arms ran it.

The workload is a trusted attestation, not a verified identity. Perturb cannot
derive one: a closure's captured values, a model deployment and a remote tool
are invisible to it, and a hash of the visible part would claim an equality it
did not check. A host that keeps one workload for two agents is not caught. The
fingerprint is a short unsalted hash, so a guess at a short text can be
confirmed. SDK, runtime and operating system versions are not compared.

Migration: `workload` is optional and only a resume needs it. A host manifest
that already uses `harness.workload` or `harness.prompt` must rename the entry.

The proposal-work budget, its stop and drain semantics, and a recorded halt
reason are separate in [ADR 0086](0086-search-halt-and-work-budget.md).

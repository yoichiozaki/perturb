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
  concurrently, but commit in proposal order. A proposal already in flight is
  seen, and at commit a superset of an earlier finding is discarded and counted.
- New frontiers join the queue's end. An empty generator is not exhaustion while
  work is in flight. At a cut, speculative work has no effect on the recorded
  candidates or findings; the remaining proposals are accounted for as they
  would be by a serial drain. No more candidates are started than fit in the
  remaining candidate budget.
- `resume` verifies a v3 exploration using the ordinary reader and search replay.
  Its design, registrations, target, variant, depth and `alone` set must match,
  and the new budget cannot be below the recorded candidate count. The search
  replays the recorded candidates before continuing. A complete record resumes
  to itself. V1 explorations cannot be resumed.
- Both settings are absent from `explore.json`; its schema and size limit stay
  unchanged. A harness must refuse a reused environment object when parallelism
  exceeds one. Cancellation cancels and awaits all in-flight work.

The proposal-work budget, its stop and drain semantics, and a recorded halt
reason are separate work. This decision does not add them.

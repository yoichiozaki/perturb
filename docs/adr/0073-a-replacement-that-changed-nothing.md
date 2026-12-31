# 0073 - A replacement that changed nothing

**Accepted.** A `replace` whose replacement is the value the real read would
return changed nothing for the agent. The replacement says so by raising
`Unchanged` (C# `UnchangedException`, TypeScript `Unchanged`). In a
`perturb.dev/v3alpha1` arm, the engine then records the injection
`ineffective` with `stop: false`, and the call goes on to its later rules and
its real action ([#84](https://github.com/yoichiozaki/perturb/issues/84),
slice E; astra P3 of the [2.0 review](../reviews/2.0.0-review.md)). This
completes the consumer exposure that [ADR 0072](0072-a-cut-the-client-never-read.md)
began for `cut`.

## Context

- `replace` answers a read with `replacement(label)` and never runs the read
  ([ADR 0022](0022-exposure.md) records it `applied`, always). A replacement
  can still give the agent what the read would have given it: a stale
  fixture of a status that has not changed since the last write, the
  previous value of a read that ran once, or a fixture whose case equals the
  current state. Then the arm passes as if the agent had survived stale data
  that it never saw. That is the same-value replacement of astra P3.
- The engine cannot tell. It never runs the read, and comparing values is not
  portable: Python's `==`, .NET's default `Equals` (reference equality for a
  class) and JavaScript's `===` (identity for an object) would judge the same
  host's values differently, so the three runtimes would record different
  exposures. The wire adapters answer from a fixture without sending, so they
  do not see the real answer either.
- The replacement, or the fixture it calls (the plain-tool, Agent Framework,
  MCP and A2A adapters' fixtures and the harness's stale fixtures), is host
  code that knows what it changed.

## Decision

- **The signal.** A replacement raises `perturb.Unchanged()` (C#
  `throw new UnchangedException()`, TypeScript `throw new Unchanged()`) to
  state that the value it would return equals what the read returns. The
  adapters call their fixtures inside the replacement, so a fixture raises it
  the same way. Without a replacement, `replace` returns its label, as
  before.
- **`perturb.dev/v3alpha1`.** The engine changes the `replace` injection to
  `exposure: "ineffective"` and `stop: false`, and the call goes on: its later
  rules act in order, and its action runs, so the agent gets the real value
  and a wire adapter sends the request. The deferrals of the call already
  waited before the replacement ran, so they do not wait again.
- **`v1` and `v1alpha1`.** Those records cannot state that a `replace` changed
  nothing, so the signal is a host defect: the arm ends as Infrastructure
  Error, "Unchanged needs apiVersion perturb.dev/v3alpha1", as
  `Receipt.unknown` does.
- **Readers.** A `replace` may be `applied` or `ineffective`, and it ends its
  call exactly when it is applied: an applied `replace` with `stop: false`, or
  an ineffective one with `stop: true`, is refused. After an ineffective
  `replace`, the call's later rules must follow, as after any injection that
  does not end its call.
- **Phases.** Pairs of rules that start with `replace` stay accepted
  ([ADR 0023](0023-phases.md)): the later rule acts only after a replacement
  that changed nothing, and then only one effect of the phase reaches the
  agent.

## Alternatives

- **Run the read and compare.** The engine would have to run every replaced
  read, which `replace` exists to avoid, and to compare values that the three
  runtimes compare differently.
- **Compare the JSON on the wire.** The wire adapters could send the request
  and compare its result with the fixture. That covers only the wire, sends
  what `replace` promises not to send, and would call two answers different
  that differ only where the agent never looks.

## Consequences

- `Unchanged`, `UnchangedException` and `Unchanged` are new public API.
  Replacements that never raise them, and every existing record, are
  unchanged.
- A `perturb.dev/v3alpha1` treatment whose only rule is an unchanged `replace`
  is Not Exercised with `unexposed-N` instead of Passed, and a search marks
  such a candidate `ineffective`.
- A reader before this change refuses a record with an ineffective `replace`.
- [`conformance/unchanged.json`](../../conformance/unchanged.json) holds the
  runs that the three runtimes write byte for byte and the forgeries that
  the three readers refuse; one run puts a deferral before an unchanged
  `replace` in a gather, where a second wait would reorder the calls.
- [`mcp-wire.json`](../../conformance/mcp-wire.json) and
  [`a2a-wire.json`](../../conformance/a2a-wire.json) gain cases whose fixture
  raises `Unchanged`: the request is sent and the client gets the real
  answer, an `rpc_error` before the `replace` then swaps it, and `v1` ends
  the arm as Infrastructure Error.

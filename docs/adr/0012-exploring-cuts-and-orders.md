# 0012 — Exploring cuts and orders

**Accepted for 1.4.0.** Exploration places `defer` on every call made inside a gather with another member, and each registered custom kind on the calls whose adapter offers it; the HTTP adapters offer `cut`. A definition no longer has to name either fault for a search to reach a race or a stream cut. Records, definitions and `explore.json` keep their shape.

## Why

The 1.3 search ([ADR 0009](0009-fault-exploration.md)) placed the signals `fail`, `timeout` and `response_loss` on every call, and every other effect only on the calls of the operation the definition named it for. That suits effects that need a value, such as a `replace` label or a `delay`. `defer` and `cut` need none, but a search still reached them only if the tester had already written the fault, that is, only if the tester already suspected the race or the cut. Finding what nobody suspected is the point of exploration.

Neither can go on every call blindly. `defer` changes nothing outside a gather, so a candidate there would repeat the control. `cut` acts on an HTTP response, so on any other call its handler reports a host defect and the arm ends as Infrastructure Error.

## Decision

1. **The engine tells exploration what a call allows; the record does not.** For every call, the engine keeps three facts in memory: whether it was made inside a gather with another member, which registered custom kinds its adapter offers, and whether it committed. Exploration reads them from its own runs (Python's private `_run`, C#'s private `RunCoreAsync`), keyed by the sequence number of the call event. `run()`, `RunAsync` and records are unchanged.
2. **`defer` goes on every call that another member could pass.** That means a call made by a member of a gather with at least two members. Calls outside a gather, or in a gather of one, never get one. The definition's own `defer` faults add nothing, as its signals add nothing: exploration places them itself.
3. **Adapters offer kinds.** An adapter that can apply a custom kind to a call says so when it dispatches the call, and exploration tries each registered custom kind, in ordinal order, at every call that offers it. `FaultTransport` and `FaultHttpHandler` offer `cut` only. `rate_limit`, `server_error` and `overloaded` answer with an error status at the same place where the `fail` signal answers 500, and the SDKs retry them alike. Trying them would multiply the candidates for each model call without reaching new behaviour. A definition that names them still has them searched on its operation, as before.
4. **One order of effects.** At each call: `fail`, `timeout`, `response_loss`, `defer`, the offered kinds in ordinal order, then the definition's other effects in definition order. Both SDKs build candidates in this order, so their `explore.json` files stay identical.
5. **The engine attributes commits.** In 1.3, a commit belonged to the latest call, because calls were serialized. A deferred write commits after other calls, so exploration now takes "this write committed" from the engine, which knows.
6. **A finding carries its own custom kinds.** A finding can use a kind the definition never named, such as an offered `cut`. C# `Exploration.Findings` now validates each finding against the custom kinds of its own faults, which already ran with registered handlers. Before, it used the definition's kinds and threw on such a finding.

## The exit test

- Both engine test suites explore the built-in cart from [`experiments/explore/cart.json`](../../experiments/explore/cart.json), whose only fault is a `fail` signal.
  - The broken agent: 123 candidates and 4 findings. The first is `defer` on `add_tea`'s first save, the hand-written experiment of 1.4.2. Its finding fails the blind save, and the conditional save passes it.
  - The second finding holds two calls, `add_tea`'s load and `add_milk`'s save. That is an order no single `defer` reaches: tea loads after milk has loaded, and milk saves last.
  - The fixed agent passes all 140 candidates.
  - `conformance/compare.py` explores the same definition through both CLIs with identical files and runs the first finding through both.
- Both adapter test suites explore an agent that streams its answer through the real OpenAI SDK. The HTTP kinds are registered, and the definition's only fault is a `fail` signal.
  - The broken agent answers with the words it has when the stream fails: 9 candidates and 3 findings, each ending in a `cut`. A failed or timed-out request is retried by the SDK before the stream starts, so those candidates pass.
  - The fixed agent asks again and passes all 12.
  - Both suites must write [`conformance/explore-model.json`](../../conformance/explore-model.json) byte for byte, then named `explore-cut.json`. Since 1.5.1 the adapters also offer `truncate` ([ADR 0013](0013-model-response-faults.md)), and the file holds that search.

## Limits

- **Only the built-in adapters offer.** The offer is internal to each SDK, so a custom kind from another adapter is searched only where the definition names it.
- **Some deferrals change nothing.** A call of the last member to run has no one to wait for, so its `defer` repeats the control. Its candidate passes and is extended like any other. Telling such calls apart in advance would need the schedule of every candidate.
- **The orders a search reaches** are those that holding up to `depth` calls produces. Each extra level multiplies the candidates, so interleavings of many members are only partly reachable within a budget.
- **One cut per request, at a fixed place.** The body stops after its first half; a response that only fails when cut elsewhere is not found.

## Rejected alternatives

- **Facts in the record**, such as a `member` field on events. It would make concurrent traces easier to read and commit attribution exact, but it is a contract change: every reader would need it, and a 1.3 reader would reject the record of any gather, even one without `defer`. Exploration needs the facts only during its own runs.
- **Every registered custom kind on every call.** Most candidates would end as Infrastructure Error, because an HTTP kind cannot act outside the transport.
- **Every HTTP kind offered.** That gives four times the candidates for each model call with no new behaviour (see decision 3).
- **An `explore` parameter listing extra effects.** It is the definition's fault list by another name, and it would still require the tester to suspect the fault.

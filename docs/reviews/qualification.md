# Qualification review — 2026-12-25

Decision: **hold the stable release and publication**. Two independent agent reviews informed the refund and SDK milestones. The implementers performed the corrective checks and release assessment that followed; these are not an external audit, penetration test, legal opinion or certification.

## M0: design review

The differentiator is not a unique fault taxonomy. It is a falsifiable business outcome under a confirmed intervention. Keep the unit of composition small: operation capability, selection rule, effect, observation and check. Do not couple the core to provider request classes, a remote service or a fluent inheritance tree. The [runtime decision](../adr/0001-runtime.md) accepts duplicated implementations in exchange for native async control, debugger support and deployment.

## M1: independent refund findings

| Priority and concern | Change and verification | Residual risk |
|---|---|---|
| P0: fixed path handled lost replies but not failure before posting | Read status first. Retry once with the original key only if missing. Both `prewrite` and `compound` vectors show one posting and one retry on each runtime. | The provider must enforce key stability and retention. |
| P0: work could escape the observation window | Register children, reject nested hooks, drain admitted work and refuse an unjoined success. Native cancellation, lifecycle and isolation tests pass. | Detached application work is not generally discoverable. The host owns it. |
| P0: name and target alone allowed irrelevant comparisons | Embed normalized, redacted design; reject mismatched checks and schedules. Recheck completeness and evidence in both readers. | Matching design does not establish matching application or evaluator builds. |
| P1: repeated identical traces looked like an inferential experiment | Suppress Wilson intervals for one signature; align boundary values. Compare statistics and explicitly document the denominator. | More than one signature still does not prove independent sampling. |
| P1: narrow parity checks and different extension affordances | Compare full records, reciprocal replay, schemas, JUnit, golden events and optional host extensions. Both SDKs accept a named pre-dispatch effect and an evaluator. | Native type systems differ. Extension code is not portable input data. |

**Abstraction decision:** keep the receipt separate from the tool return. The observed second commit distinguished the failed run when the final answers did not. A generic retry counter would reject a safe retry after a pre-dispatch failure. See [ADR 0002](../adr/0002-evidence.md).

## M2: independent adoption review

| Priority and concern | Action and evidence |
|---|---|
| P0: missing policies, intake information and license | Added contributor, security, compatibility, status and roadmap documents. The license was left open at this review and chosen later ([ADR 0004](../adr/0004-license.md)). |
| P0: the protocol example's handoff check could pass if no uncertainty was declared | Added a deliberately broken publisher and an independent `unsafe_publish` count. Its control passes; treatment fails `check-1` with one publication even when `uncertain` is absent. Fixed treatment has zero publications and hands off. |
| P0: tool-result fixtures were not protocol evidence | Local official MCP servers now expose both successful and error tools. Clients discover and invoke them; an error result is checked separately. The hosted transport and native model failure paths remain untested. |
| P1: dependency and artifact isolation | Added SHA-256 Python locks, separate disposable environments, NuGet locked restores, warning-strict builds and integration artifacts. The .NET examples use the source project; a separate clean consumer tests the NuGet package. No hosted run claimed. |
| P1: telemetry and cross-language drift | Verify the observed span count and fault tag in each language. Compare full integration records, not just exit codes. C# already defaulted to `fixed`; a variant mismatch was not reproduced. |

## Extension cost

Counts are source lines including blanks at review time. Files count host source, project, requirements and shared definition where applicable; generated locks and qualification harnesses are excluded. These are change-surface measurements, not productivity scores.

| Addition | Files and source lines | Core / public API / existing cases | Concepts and trade-off |
|---|---|---|---|
| Inventory host with age-based trigger, `stale_quote` fault, order constraint, CSV and Python SQLite round trip | 3 files; Python 79, C# 39 | No change required to either finalized SDK or existing tests. Both installed consumers emitted matching CSV. | Register one read, emit a mark, bind a handler, check metrics and consume a record. This reuses a mark, not a new scheduling language. SQLite is an in-memory example, not a durable multi-user store. |
| Microsoft Agent Framework workflow | 5 files; Python 43, C# 28 | No core or public API change. Real routing changes from `allow` to `review`. | Wrap the executor read. The workflow still owns graph state and errors. |
| Local MCP, scripted OpenAI transport and OpenTelemetry | 5 files; Python 134, C# 136 | No core or public API change. Separate optional dependencies and negative control. | One hook per session/attempt. Protocol setup and local cleanup cost more code than the fault. Not a transparent proxy. |

The initial extension review did require aligning SDK handler and evaluator capabilities. The table describes additions **after** that alignment. Avoid adding a store interface or vendor base class until another backend needs lifecycle guarantees not provided by the result document.

## M3: corrective checks and release review

- **P0, evidence:** both readers initially returned 0 on a recorded injection whose chance was changed to zero. The [shared eligibility decision](../adr/0003-local-safety.md) now rejects seven incompatible schedule or call-budget edits in both languages. A snapshot alone could not catch this behavioral change.
- **P0, business safety:** a stale draft paired with a false approval caused an unsafe action. The corrected team also requires a current draft. A false payment status after a pre-write timeout caused an empty-journal error. The corrected finance example hands off and still fails the unfulfilled settlement check. Private, expired and empty retrievals abstain.
- **P1, API:** a misspelled .NET built-in variant could select broken behavior. Reject it before trials; keep arbitrary labels for custom scenarios. The public API baseline did not change.
- **P1, science and performance:** mirrored mutations are rejected by actual assertion failures. Reviewed variable tail timings and the cost of serializing operations. No inference of real failure rates or distributed causality.
- **Product and enterprise:** the short local setup, concrete counterexample and corrected comparison support evaluation by an engineering team. They do not support a production risk decision. Open gates are tracked in [development status](../development-status.md).

# Perturb — Chaos Engineering for AI Agents

Inject failures. Observe behavior. Verify resilience.

For a team deciding whether to ship a change to an autonomous workflow, the unit of success is a business obligation under a **confirmed** disruption. A plausible answer and a green transport span are neither necessary nor sufficient evidence that money moved once. Perturb pairs a control with an intervention, preserves their traces separately and checks independent state. A missed injection must never improve a score.

First customer: the engineer who owns a refund integration and has neither production credentials nor permission to move funds in CI. First decision: replace a blind retry with reconciliation against a ledger. Next: check knowledge access, authorization freshness and delegation. Start with deterministic local systems, then instrument a real framework; do not infer production reliability from these fixtures.

Research decisions before implementation:

- [Chaos Toolkit](https://chaostoolkit.org/reference/api/experiment/) separates the steady-state hypothesis, method and rollback; [FIS](https://docs.aws.amazon.com/fis/latest/userguide/stop-conditions.html) stops at a threshold. Gate treatment on a clean control, bound work independently of assertions, discard local state rather than promise external rollback.
- [AgentChaos](https://arxiv.org/html/2608.06790v1) combines HTTP faults with trigger verification. [AgentChaosBench](https://arxiv.org/html/2608.14680v1) separates diagnosis from intervention labels. Retain applied-rule indices, but never infer an external commit or causality from a model response.
- [Idempotency](https://docs.stripe.com/api/idempotent_requests) depends on provider semantics and key lifetime. Reconcile first; test the side effect, not the retry count.
- [Agent Framework middleware](https://learn.microsoft.com/en-us/agent-framework/concepts/agents/middleware/) and [workflows](https://learn.microsoft.com/en-us/agent-framework/concepts/workflows/builder-and-execution) expose useful boundaries. [OpenAI calls](https://developers.openai.com/api/docs/guides/function-calling?api-mode=responses), [MCP results](https://modelcontextprotocol.io/specification/2026-07-28/server/tools) and [GenAI telemetry](https://opentelemetry.io/docs/specs/semconv/registry/attributes/gen-ai/) have different identities and error semantics. Use explicit hooks and record labels, not bodies. Documentation is not integration evidence.

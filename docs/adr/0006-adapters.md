# 0006 — Framework adapters: two seams per language

**Accepted for 1.0.0.** Perturb integrates with real agent stacks at two seams in each language:

| Seam | Python | .NET | Faults it can inject |
| --- | --- | --- | --- |
| Tool invocation | `perturb.adapters.agent_framework.PerturbMiddleware` (Microsoft Agent Framework `FunctionMiddleware`); since roadmap item 1.1.1 also `perturb.adapters.tools.instrument`, which wraps async tool functions for frameworks that build tools from them, such as the OpenAI Agents SDK and LangGraph | `Perturb.Extensions.AI.PerturbTools.Instrument` (`DelegatingAIFunction`, used by any `FunctionInvokingChatClient`, including MAF `ChatClientAgent`, and by Semantic Kernel through `AsKernelFunction`) | `fail`, `timeout`, `delay`, `replace` (reads) and `response_loss` after an observed commit (writes) |
| Model HTTP | `perturb.adapters.transport.FaultTransport` (httpx/httpx2 async transport, as used by the `openai` SDK) | `Perturb.Adapters.FaultHttpHandler` (`DelegatingHandler`, as used by OpenAI .NET via `HttpClientPipelineTransport`) | `rate_limit` 429, `server_error` 500, `overloaded` 503, `fail` 500, `timeout`, `delay`; since roadmap item 1.4.1 also `cut`, the real response with its body stopped halfway, and since 1.5.1 `truncate`, the real response as if it had hit the output limit, since 1.5.2 `malformed_arguments`, the real response with tool call arguments that do not parse, since 1.5.3 `content_filter`, the real response as Azure OpenAI returns a completion its content filter withheld, and since 1.6.2 `prompt_filter`, the 400 with which it rejects a filtered prompt |

## Why these seams

- **Tool invocation is where side effects happen.** Wrapping the tool lets an adapter observe a commit. Before and after the call, it compares a host-supplied probe of the system of record, such as a ledger length or row version. Only then is `response_loss` after commit meaningful. Telemetry cannot prove a commit after the fact (ADR 0003).
- **The HTTP layer is below every SDK feature.** A fault there is a real 429 or timeout, so the SDK's own exception types, retry policy and `retry-after` handling all run. Each SDK attempt is one invocation, so retries are visible in the trace. This seam is independent of the API shape: the same handler served Chat Completions and the Responses API without changes.
- **Rejected: proxies and SDK monkey-patching.** A local HTTP proxy needs ports and TLS handling, and it cannot see tool calls. Monkey-patching breaks on SDK updates and hides what is injected. A `DelegatingAIFunction` in .NET reaches every framework that runs `AIFunction` tools through `FunctionInvokingChatClient`, without depending on any of them. Semantic Kernel consumes the same functions through `AsKernelFunction`; since roadmap item 1.1.1 its own function loop is tested offline ([integrations](../integrations.md#other-frameworks)).

## Rules both languages follow

- **Fail closed.** An unregistered tool fails the arm as Infrastructure Error, never a silent pass. Python checks at call time in the middleware and when `instrument` wraps the tools; .NET checks in `Instrument`. A write tool without a commit probe is rejected at construction.
- **An injected fault reaches the model the way the framework reports any failed tool** ("Error: Function failed."). The agent sees a realistic failure, not a Perturb-specific message.
- **A replaced read has the same shape as a real result.** `AIFunctionFactory` returns JSON-serialized values, so the .NET replacement is a JSON string too. A test found that the first version passed a raw string, which a model could tell apart.
- **The stop signal cannot become a tool error** (ADR 0005).
- **Each adapter imports only the standard library, the core and its own vendor package.** `conformance/fitness.py` checks this for both languages, and the API snapshot covers adapter signatures.

## Measured consequence: SDK retry defaults differ

The `openai` Python SDK makes 3 attempts by default. OpenAI .NET (`System.ClientModel`) makes 4, and it reports exhausted timeouts as an `AggregateException` of `TaskCanceledException`. With the same experiment (`rate_limit`, limit 3), the Python agent sees an error while the .NET agent succeeds on its fourth attempt. The adapter tests pin each SDK's native behavior.

The reference hosts set the .NET retry count to 2 so that one experiment file means the same thing in both languages. They record `retries` in the manifest. Adopters comparing languages must do the same or expect different verdicts.

## Limits

- Streaming responses are counted as one invocation at the HTTP layer. Since roadmap item 1.4.1, `cut` stops a response partway: the adapter reads the real body and returns its first half before a dropped connection, so it changes what the agent receives but not when ([stream cuts](../integrations.md#stream-cuts)).
- An injected HTTP fault surfaces as the SDK's own exception. If that exception escapes the scenario, the arm is Infrastructure Error, not Failed (an uncaught `Injected` from a tool hook is Failed). Production code should catch errors at its own boundary and record a mark, as the reference hosts do.
- The Responses API path was verified live only at 1.0.0, when the scripted offline model spoke Chat Completions only. Since roadmap item 1.1.2 a scripted Responses stand-in covers it offline ([integrations](../integrations.md#chat-completions-and-the-responses-api)).

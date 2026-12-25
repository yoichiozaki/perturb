# 0014 — Content filters through the frameworks

**Accepted for 1.6.0.** The reference hosts run an experiment whose last model reply is filtered, and `conformance/adapters.py` requires how each framework passes the filter on. The fixed hosts treat an empty reply as no answer and hand off. The HTTP adapters gain `prompt_filter`, the 400 with which Azure OpenAI rejects a filtered prompt, and the hosts run it on the prompt that carries the refund result. Records and definitions keep their shape.

## Why

`content_filter` (roadmap 1.5.3, [ADR 0013](0013-model-response-faults.md)) shows that the SDKs report a filtered completion as a success with the filter stop. An agent does not meet the SDK, though: it meets its framework, which decides whether the filter is an empty answer, a refusal or an error. That choice decides what a production agent does next, and the frameworks were not tested for it. In 1.5.2 the frameworks met a malformed tool call in three ways; a filtered reply is as likely to differ.

## Decision

1. **Filter the reply after the refund.** [`filtered-reply.json`](../../integrations/agents/filtered-reply.json) puts `content_filter` on the third model call of the scripted refund agent, the one that writes the reply after the refund committed. Every host runs it in the broken and fixed variants on every API it supports, 20 trials each, with the checks of the other reference experiments: exactly one refund and a reply.
2. **Read the reaction from the broken trace.** A broken host that gets an empty answer marks no reply, so its trace ends at the injection. One that gets an exception runs the agent again, as it does after any error, so the trace goes on with the next model call. `conformance/adapters.py` reads that and requires each framework's reaction: `silent` or `raised`. Hosts of one reaction must produce identical records.
3. **The fixed hosts hand off on an empty reply.** An exception already ended in a handoff that states what the ledger shows. The fixed variant now does the same when the reply is empty, so every fixed host has the same record whatever its framework did with the filter, and the comparison with each broken reaction is `improved`. The broken and guarded variants keep treating an empty reply as the answer.
4. **A filtered prompt is an answer to a request that is never sent.** `prompt_filter` is a custom kind of `FaultTransport` and `FaultHttpHandler`, enabled like the others. Its handler fails the call, and the adapter answers 400 with the body that Azure OpenAI documents for a filtered prompt: error code `content_filter`, `param` `prompt`, `status` 400 and the inner error code `ResponsibleAIPolicyViolation`. The inner error names no category, because the fault cannot know which one would have fired, and the message says that Perturb injected it. [`conformance/prompt-filter.json`](../../conformance/prompt-filter.json) pins the status and body for both languages. Like the rewriting kinds it acts only on Chat Completions and Responses requests, and on any other request the arm ends as Infrastructure Error.
5. **Exploration offers it.** The HTTP adapters offer `prompt_filter` on every model request. The status kinds are left to the `fail` signal because they behave like its 500. A filtered prompt does not: the SDKs retry a 500 and never a 400, so only this kind reaches the agent with the error at once.
6. **Filter the prompt that carries the refund result.** [`filtered-prompt.json`](../../integrations/agents/filtered-prompt.json) puts `prompt_filter` on the third model call, the one that sends the refund's result back to the model, as when a tool result trips Prompt Shields. Every framework raises, so the hosts of a variant must produce the same record, as in the other reference experiments, with Agent Framework Python's settlement call on the Responses API removed as in the model outage.

## The exit test

- All 10 framework, language and API hosts run `filtered-reply.json` in both variants. The broken hosts fail; the fixed hosts pass, each with `degraded` and `replied` after the injection, and their records are identical.
- Agent Framework in both languages, the Foundry host, LangGraph and Semantic Kernel are `silent`: the agent's reply is empty and nothing raises, so the broken hosts end without a reply and with one refund. The OpenAI Agents SDK is `raised`: `ModelRefusalError` on Chat Completions and `ModelBehaviorError` on the Responses API. The broken host runs the agent again and refunds twice.
- The fixed record compared with a broken record of each reaction is `improved`.
- Both adapter test suites answer a Chat Completions request, an Azure deployment's Chat Completions request and a Responses request with the status and body of `conformance/prompt-filter.json`, and the inner transport never sees the treatment's request; on an embeddings request the arm ends as Infrastructure Error.
- Through the real OpenAI SDK in each language, on Chat Completions and Responses, streamed and not, the treatment raises the SDK's bad-request error with status 400 and code `content_filter`, and the trace is the call and then `inject prompt_filter`, with no retry.
- All 10 framework, language and API hosts run `filtered-prompt.json` in both variants with identical records per variant. Every broken host refunds twice in every treatment; every fixed host passes; the comparison is `improved`.

## Limits

- **The last reply only.** A filter on an earlier call leaves the refund undone. The fixed hosts then hand off with a reply that says a human will follow up, and the refund check fails, as every liveness check fails under a handoff.
- **An empty reply, not the stop reason.** The fixed hosts look at the text, not at the stop reason, which each framework exposes differently. A filter that left partial text would pass as an answer.
- **The scripted model.** As in all offline host experiments, the replies are scripted, and no live deployment has filtered one.
- **One body for both APIs.** The service documents the filtered prompt's body for Chat Completions; `prompt_filter` answers a Responses request with the same body. The SDKs read only the status and the error object, which have the same shape on both APIs.
- **No category.** An agent that branches on which category fired, such as a jailbreak, cannot be tested with `prompt_filter`; it sees only the inner error code.

## Rejected alternatives

- **Reading the stop reason in each host.** It would make each fixed host depend on where its framework puts the finish reason, and the five hosts would differ where this test needs them to agree. An empty reply is what an agent must not send to a customer, whatever the cause.
- **A `fail` with status 400.** A status kind with a generic body would make the SDKs raise the right type, but not with the code `content_filter`, which Agent Framework Python reads to raise its own content-filter exception.
- **Retrying the filtered call in the fixed hosts.** The hosts can only run the whole agent again, and running it again after the refund committed is the defect the broken variant shows. A framework-level retry of the single model call would be safe, and is left to the agents that need it.

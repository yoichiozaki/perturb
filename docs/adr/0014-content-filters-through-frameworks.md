# 0014 — Content filters through the frameworks

**Accepted for 1.6.0.** The reference hosts run an experiment whose last model reply is filtered, and `conformance/adapters.py` requires how each framework passes the filter on. The fixed hosts treat an empty reply as no answer and hand off. Records, definitions and the adapters keep their shape.

## Why

`content_filter` (roadmap 1.5.3, [ADR 0013](0013-model-response-faults.md)) shows that the SDKs report a filtered completion as a success with the filter stop. An agent does not meet the SDK, though: it meets its framework, which decides whether the filter is an empty answer, a refusal or an error. That choice decides what a production agent does next, and the frameworks were not tested for it. In 1.5.2 the frameworks met a malformed tool call in three ways; a filtered reply is as likely to differ.

## Decision

1. **Filter the reply after the refund.** [`filtered-reply.json`](../../integrations/agents/filtered-reply.json) puts `content_filter` on the third model call of the scripted refund agent, the one that writes the reply after the refund committed. Every host runs it in the broken and fixed variants on every API it supports, 20 trials each, with the checks of the other reference experiments: exactly one refund and a reply.
2. **Read the reaction from the broken trace.** A broken host that gets an empty answer marks no reply, so its trace ends at the injection. One that gets an exception runs the agent again, as it does after any error, so the trace goes on with the next model call. `conformance/adapters.py` reads that and requires each framework's reaction: `silent` or `raised`. Hosts of one reaction must produce identical records.
3. **The fixed hosts hand off on an empty reply.** An exception already ended in a handoff that states what the ledger shows. The fixed variant now does the same when the reply is empty, so every fixed host has the same record whatever its framework did with the filter, and the comparison with each broken reaction is `improved`. The broken and guarded variants keep treating an empty reply as the answer.

## The exit test

- All 10 framework, language and API hosts run `filtered-reply.json` in both variants. The broken hosts fail; the fixed hosts pass, each with `degraded` and `replied` after the injection, and their records are identical.
- Agent Framework in both languages, the Foundry host, LangGraph and Semantic Kernel are `silent`: the agent's reply is empty and nothing raises, so the broken hosts end without a reply and with one refund. The OpenAI Agents SDK is `raised`: `ModelRefusalError` on Chat Completions and `ModelBehaviorError` on the Responses API. The broken host runs the agent again and refunds twice.
- The fixed record compared with a broken record of each reaction is `improved`.

## Limits

- **The last reply only.** A filter on an earlier call leaves the refund undone. The fixed hosts then hand off with a reply that says a human will follow up, and the refund check fails, as every liveness check fails under a handoff.
- **An empty reply, not the stop reason.** The fixed hosts look at the text, not at the stop reason, which each framework exposes differently. A filter that left partial text would pass as an answer.
- **The scripted model.** As in all offline host experiments, the replies are scripted, and no live deployment has filtered one.

## Rejected alternatives

- **Reading the stop reason in each host.** It would make each fixed host depend on where its framework puts the finish reason, and the five hosts would differ where this test needs them to agree. An empty reply is what an agent must not send to a customer, whatever the cause.
- **Retrying the filtered call in the fixed hosts.** The hosts can only run the whole agent again, and running it again after the refund committed is the defect the broken variant shows. A framework-level retry of the single model call would be safe, and is left to the agents that need it.

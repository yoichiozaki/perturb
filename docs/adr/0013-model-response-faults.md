# 0013 — Faults in what the model returns

**Accepted for 1.5.0.** The HTTP adapters gain fault kinds that keep the real model exchange and change what the response says. The first, `truncate`, returns the real response to a Chat Completions or Responses request as if it had hit the output limit. Exploration tries it on every such request. Records, definitions and `explore.json` keep their shape.

## Why

Every HTTP fault before 1.5 makes a model call fail: an error status, a timeout, or a body cut off by a dropped connection. SDKs and frameworks are built to retry those, and the reference agents show that they do. An agent more often goes wrong when a call succeeds with an answer it cannot use. A completion stopped at the output limit is the most common case: it arrives with status 200, the SDK raises nothing, and the only sign is a stop reason that the agent has to check. If it does not, it takes half an answer for a whole one, or never runs the tool call that the model was about to make.

## Decision

1. **Rewrite the real response at the HTTP seam.** `truncate` is a custom kind of `FaultTransport` and `FaultHttpHandler`, enabled like `cut`. Its handler returns continue, so the real request is sent and the call stays one invocation; the adapter then rewrites the real response before the SDK reads it. The SDK, its parser and the framework above it run unchanged, as they would on a real truncation.
2. **Half of the text, no tool calls, the API's length stop.** The response keeps the first half of its text, counted in Unicode code points so that both languages cut at the same place: per choice for Chat Completions, across all `output_text` parts for Responses. It loses its tool calls: Chat Completions `tool_calls` and `function_call`, Responses `function_call` and `custom_tool_call` items. It states the length stop: `finish_reason: "length"` on every choice, or `status: "incomplete"` with `incomplete_details.reason: "max_output_tokens"`, and `incomplete` on each shortened message. Tool calls go whole, not halfway, because a half-written call is a different fault with a different reaction in each framework; roadmap 1.5.2 gives it its own kind.
3. **Streams are rewritten event by event.** A Chat Completions stream keeps the first half of each choice's content deltas, drops tool call deltas, and changes every finish reason to `length`. A stream that never states one gets a last chunk that does, before `[DONE]`. A Responses stream drops the events of function call items and renumbers the output indices after them. Its text deltas and the `done` events that repeat the text keep the same half, and `response.completed` becomes `response.incomplete` with the rewritten response. Every other event passes unchanged.
4. **Fail closed on what it cannot rewrite.** The adapter knows the API from the request path (`…/chat/completions` or `…/responses`, as on OpenAI and Azure OpenAI). `truncate` on any other request is refused by its handler. A successful body that is neither the API's JSON nor its event stream is a defect that the adapter latches. Either way the arm ends as Infrastructure Error, even if the framework swallows the exception. A real error response has no answer to cut and passes unchanged.
5. **One contract for both languages.** [`conformance/truncate.json`](../../conformance/truncate.json) lists bodies and what `truncate` makes of each, including the two defects and the unchanged error. Both adapter test suites serve every body through their adapter and compare the result after parsing, so the rewrite is pinned independently of JSON formatting.
6. **Exploration offers it on model requests.** The HTTP adapters offer `cut` on every request and `truncate` on every Chat Completions or Responses request ([ADR 0012](0012-exploring-cuts-and-orders.md)), so a search reaches a truncation without a hand-written fault and never tries one where it would be a defect.

## The exit test

- Both adapter test suites serve each body of `conformance/truncate.json` through their adapter with a `truncate` fault: the control gets the body unchanged, the treatment gets the rewrite the file states, and the two defect cases end as Infrastructure Error while the scenario swallows the exception.
- Through the real OpenAI SDK in each language, on Chat Completions and Responses, streamed and not, the control reads `one two three four` with its tool call, and the treatment reads `one two t` with the length stop and no tool call. The trace is the call and then `inject truncate`, with no retry.
- Both suites explore an agent that streams its answer with the HTTP kinds registered and a `fail` signal as the definition's only fault. The broken agent answers with what it has: 12 candidates, and 6 findings that end in a `cut` or a `truncate`. The fixed agent asks again on an error or a length stop and passes all 20. Both write [`conformance/explore-model.json`](../../conformance/explore-model.json) byte for byte; 1.4.3 named it `explore-cut.json`.

## Limits

- **Half is not a token boundary.** A real truncation stops at a token; `truncate` stops at half of the code points, which can split a word or a grapheme cluster. Agents should not depend on either.
- **Usage counts are kept.** The response still reports the provider's token counts, so it claims more output tokens than the text it holds.
- **Not timed.** As with `cut`, the adapter reads the whole real body before it returns the rewrite, so a truncated stream arrives when the real response has finished.
- **Two APIs.** Only Chat Completions and Responses requests can be truncated. Other model APIs need their own custom kind.

## Rejected alternatives

- **A scripted truncated response.** Replacing the response with a canned one would test the agent against a model that does not exist. Rewriting the real response keeps the model's own text, tool choice and metadata.
- **Cutting the bytes, as `cut` does.** A response cut short without an error is not valid JSON or a complete stream, so the SDK would fail, not report a length stop.
- **Keeping tool calls.** A truncated response that still carries complete tool calls is not truncated, and agents that run them would pass where a real truncation fails.

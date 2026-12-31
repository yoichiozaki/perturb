# 0068 - Model and protocol faults

**Accepted.** The HTTP adapters (`FaultTransport`, `FaultHttpHandler`,
`faultFetch`) gain five kinds that rewrite a real model answer,
`unknown_tool`, `wrong_type_arguments`, `repeated_call`, `refusal` and
`stream_error`, and two statuses that the SDKs do not retry, `unauthorized`
(401) and `forbidden` (403). Exploration offers all seven at every model
request. Retried statuses ask the SDK to wait one millisecond, and a host
option sends them without retry headers
([#84](https://github.com/yoichiozaki/perturb/issues/84), slices A and B).
Definitions, records and readers are unchanged: the kinds are custom kinds
that a host enables like `truncate`.

## Context

- "The model called a tool that does not exist, and the agent told the
  customer the refund was done." A model can name a tool that the agent did
  not declare, pass an argument of the wrong type, ask for the same call
  twice in one answer, refuse, or break off its stream with an error event.
  Each reaches the agent through the SDK as a successful response, so a
  status fault cannot produce it, and `malformed_arguments`, the nearest
  existing kind, gives arguments that do not parse rather than arguments
  that parse and are wrong.
- A provider that rejects the credentials answers 401 or 403. The SDKs do not
  retry either, so the agent sees the error at once, unlike the 500 of `fail`,
  which the SDK retries before the agent sees anything.
- Retried statuses carried `retry-after: 0` and `retry-after-ms: 0`. The
  OpenAI SDKs for Python and JavaScript honor `retry-after-ms` only above
  zero, so they fell back to their own back-off of about half a second per
  retry, and an offline search spent most of its time waiting. The issue
  named `rate_limit` and `overloaded`; the header goes on `fail` and
  `server_error` too, which the SDKs retry alike.

## Decision

Shared by the five rewrites, as by `truncate` ([ADR 0013](0013-model-response-faults.md)):

- They act in the response phase, only on a Chat Completions or Responses
  request; on any other request the arm ends as Infrastructure Error. A real
  response with a status outside 2xx passes unchanged. A body that is not the
  API's result, or a choice, tool call or output index that the rule reads
  and that is not an integer from 0 to 2^31 - 1, ends the arm as
  Infrastructure Error.
- The fault is applied when the rewrite changed what the client parses, and
  ineffective otherwise (the exposure of [ADR 0022](0022-exposure.md)).
- A function call is a Chat Completions tool call with a `function` object,
  or the legacy `function_call`; a Responses item of type `function_call`.
  Custom tool calls are not function calls.

The rules, pinned by `conformance/unknown-tool.json`,
`wrong-type-arguments.json`, `repeated-call.json`, `refusal.json` and
`stream-error.json` for the three runtimes:

- **`unknown_tool`.** The first function call with a string name of each
  choice, or of the Responses output, is named `perturb_unknown_tool`. In a
  Chat Completions stream, every delta of a choice that names the call named
  first in that choice's deltas; in a Responses stream, the added and done
  items of the function call announced first, its arguments done event when
  it has a name, and the final response by the JSON rule.
- **`wrong_type_arguments`.** Every function call's arguments that parse as
  JSON (RFC 8259, without NaN or Infinity) to an object nested at most 64
  deep have their first scalar value, in text order and skipping member
  names, replaced in place: a string by its length in code points as a JSON
  integer (a lone surrogate counts once), any other value by a JSON string of
  its text as written (`3500` becomes `"3500"`, `true` becomes `"true"`). The
  rest of the text is unchanged byte for byte; other arguments are unchanged.
  In a stream, a call's argument deltas are joined, rewritten and spread back
  over the same deltas: each delta but the last keeps its length in code
  points, and the last takes the rest. Done events, items and the final
  response are rewritten whole.
- **`repeated_call`.** Each choice's first function call is copied to the end
  of its tool calls, and the first Responses function call item to the end of
  the output, with `_perturb` after each string `id` and `call_id`. A legacy
  function call is not repeated. In a Chat Completions stream, one chunk per
  choice states the copy whole at the next tool call index: the top-level
  members of the chunk that first held the call, without `choices` and
  `usage`, with one choice holding the call's id, type, name and joined
  arguments, placed before the choice's first finish reason, else before
  `[DONE]`, else at the end. In a Responses stream, the call's done item is
  added and done again at the next output index before the first
  `response.completed` or `response.incomplete` (else at the end); the copies
  are numbered after the largest earlier sequence number, every later
  integer sequence number grows by two, and the final response holds the
  copy by the JSON rule. (Amended by
  [ADR 0071](0071-repeated-calls-in-stored-conversations.md): a later
  Responses request that answers the copy without stating it gets the copy
  stated, since the service stored the answer without it.)
- **`refusal`.** The refusal is the text "Perturb injected refusal: I'm
  sorry, but I can't help with that." A Chat Completions message with
  non-empty text gets `content: null` and the refusal; its tool calls stay. A
  Responses message whose text parts hold text gets refusal parts in their
  place that share the refusal as the argument spread does. In a Chat
  Completions stream, a choice's content deltas with text become null
  content and refusal deltas sharing the refusal. In a Responses stream, an
  item's text deltas become `response.refusal.delta` events sharing the
  refusal (without `logprobs`), its text done events
  `response.refusal.done` with the part's refusal, its parts refusal parts,
  and its annotation events go; done items and the final response follow the
  JSON rule.
- **`stream_error`.** A stream keeps its events before the data event that
  follows the first half of its data events (n data events, `[DONE]` not
  counted, keep floor(n / 2)), drops `[DONE]`, and ends with the API's error
  event, still with status 200: in Chat Completions `data: {"error":
  {"message": M, "type": "server_error", "param": null, "code": null}}`, in
  Responses `event: error` with `{"type": "error", "code": "server_error",
  "message": M, "param": null, "sequence_number": N}`, N one after the largest
  kept sequence number or 0. M is "Perturb injected stream_error: the server
  had an error while processing your request." A JSON answer passes
  unchanged.

The statuses and the retry headers:

- `unauthorized` answers 401 and `forbidden` 403 before sending, with the
  body `{"error": {"message": "Perturb injected K", "type": K, "code":
  "401"}}` of the other statuses and no retry header. They act on any
  request through the adapter; exploration offers them at model requests.
- `fail`, `server_error`, `rate_limit` and `overloaded` carry `retry-after: 0`
  and `retry-after-ms: 1`. A host option (`retry_after=False` in Python,
  `RetryAfter = false` in C#, `retryAfter: false` in TypeScript) sends them
  without retry headers, so each SDK waits its own back-off.

## Consequences

- An exploration tries seven more kinds at each model call. The streamed
  answer of `conformance/explore-model.json` has 42 candidates instead of
  21, and its findings add `forbidden`, `refusal`, `stream_error` and
  `unauthorized`; the fixed agent there also asks again after a refusal or a
  stream that ended without a stop, and the fixture's last chunk has the
  stop. Each reference host's safety search tries 21 more candidates.
- The SDKs read the kinds differently, and that is what they test. On
  `stream_error`, openai-python raises `APIError` on a Chat Completions
  error chunk and yields the Responses `error` event; openai-node 7.80.0
  throws `APIError` on both; OpenAI .NET 2.15.0 skips the Chat Completions
  error chunk, so the stream ends without a finish reason and no error, and
  yields a `StreamingResponseErrorUpdate` on Responses. The Python and
  Node.js SDKs honor `retry-after-ms`; OpenAI .NET reads only `Retry-After`.
  An agent must therefore judge a stream by its stop, not by an exception.
- The MCP kind and paging of #84 came in slice C
  ([ADR 0069](0069-rpc-errors-and-paged-tool-lists.md)). The A2A kinds
  (`task_canceled`, `task_input_required`), the consumer exposure of a
  same-value `replace` and an unread `cut`, and the exit tests on the
  reference hosts are later slices of this issue.

## Amendment: the exit test of `repeated_call` (#84, slice F)

[`repeated-call.json`](../../integrations/agents/repeated-call.json) asks
for the refund twice in model answer #2 on every reference host. It requires
exactly one refund and a reply. Every framework runs both calls, so the
broken tool, with a fresh key per call, refunds twice and fails. The fixed
tool's key makes the second call a no-op, and it passes.
`conformance/adapters.py` adds it to the experiments whose records must be
identical on every host and model API: 52 runs, all equal to the Agent
Framework Python host's on Chat Completions. `malformed-call.json`, which
breaks the same answer's call instead of repeating it, is the negative
control: no broken host refunds twice there.

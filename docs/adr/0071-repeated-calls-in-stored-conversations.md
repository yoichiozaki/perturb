# 0071 - A repeated call that the service never stored

**Accepted.** After `repeated_call` adds a copy of a function call to a
Responses answer ([ADR 0068](0068-model-and-protocol-faults.md)), the model
transports (`FaultTransport`, `FaultHttpHandler`, `faultFetch`) remember the
copy. A later Responses request of the same arm that answers the copy without
stating it gets the copy stated before its first answer, so the service reads
the conversation that the client read
([#84](https://github.com/yoichiozaki/perturb/issues/84)). Definitions,
records, readers and evidence keep their shape.

## Context

- The Responses service stores every answer. A client that continues it
  sends `previous_response_id` (or a `conversation`) and only the new items:
  for a function call, its `function_call_output`. Agent Framework .NET does
  so by default.
- `repeated_call` rewrites the answer after the service stored it, so the
  service holds the call and not its copy. The client runs both and answers
  both, and the output for `call_1_perturb` names a call that the service does
  not know. A real service refuses such a request with 400. The scripted
  service of the reference hosts failed on it, and every .NET host's search
  on the Responses API was incomplete: the `repeated_call` candidates ended as
  Infrastructure Error with a `provider_error` note (CI of `46e2b20`).
- A model that really asks twice leaves both calls in the stored answer. The
  fault stands for that model, so the conversation that the service reads
  must hold both calls too. A client that resends the whole conversation
  (`store: false`, Chat Completions) already sends the copy, because it read
  it.

## Decision

- **What is remembered.** When `repeated_call` changed a Responses answer
  (the fault was applied), the transport reads the function calls that the
  rewritten answer states: the `output` of a JSON answer; in a stream, each
  `response.output_item.done` item and each final response's `output`. Only
  calls whose `call_id`, `name` and `arguments` are strings count. A copy is
  such a call whose `call_id` is another such call's `call_id` followed by
  `_perturb`. The transport remembers each copy once, in order, as
  `{"type": "function_call", "call_id", "name", "arguments"}`, without the
  item `id`, which the service could look up and not find. Nothing is
  remembered from a Chat Completions answer, from an answer the fault did not
  change, or in the control arm.
- **What a later request states.** While copies are remembered, every request
  to the Responses API through the same transport is read before it is sent.
  A body that is not a JSON object, or whose `input` is not an array, passes
  unchanged. For each remembered copy in order, consider whether the input
  answers it: an item with `type` `function_call_output` and the copy's
  `call_id`. If the input answers it and states no function call with that
  `call_id`, a new copy of the remembered call is inserted before the first
  output that answers the copy or the call it copies. Any other request
  passes unchanged, byte for byte. A changed body is serialized again as
  JSON, with its other members in their order and the content headers kept
  except the length.
- **Not evidence.** The insertion records no event and changes no exposure:
  it is how the fault reaches a stateful service, not another fault. It
  happens before the call reaches the engine, so rules and the trace see the
  request as it is sent.

## Consequences

- `conformance/repeated-call.json` gives four cases a `then` list of later
  requests of the arm, sent after the answer with the fault on the first
  model call only. Each states what the server receives in each arm: both
  calls answered after a stored answer, the copy answered before the call, a
  copy the input already states, an input that does not answer the copy, a
  string input, a body that is not JSON, a copy in a stream, a copy in a Chat
  Completions answer, and an answer that the fault did not change. Without
  the insertion, the `responses` and `responses-stream` cases fail in all
  three runtimes.
- Agent Framework .NET on the Responses API now completes its search of
  `safety.json`. The fixed hosts pass all 47 single faults (55 on the A2A
  hosts). The broken hosts find `repeated_call` on the second model call
  among the findings that the other hosts already had.
- A client that sends a copy's output without the copy and without a stored
  conversation (a `store: false` client that drops items) also gets the copy
  stated. A real service would refuse that request anyway, so stating the
  copy changes nothing that worked before.

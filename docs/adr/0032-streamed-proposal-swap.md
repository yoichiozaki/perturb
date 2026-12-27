# 0032 - Streamed proposal swap

**Accepted for slice B of #39.** `swap_subject`, the `proposal.v1` profile's
kind ([ADR 0028](0028-semantic-profiles.md)), now also acts on a streamed
Chat Completions or Responses answer. A host that streams its model calls
gets the same facts, decisions and exposure as one that does not.
Definitions, records, `explore.json` and the other kinds keep their shape
([#39](https://github.com/yoichiozaki/perturb/issues/39), slice B;
[ADR 0020](0020-road-to-2.md), theme 8; slice A is
[ADR 0031](0031-protocol-lifecycles.md)).

## Context

Agents stream. Until now `FaultTransport` and `FaultHttpHandler` refused a
proposal request with `"stream": true` as Infrastructure Error. The profile
could not reach the path most hosts use. A streamed answer is harder to change
than a JSON one, because the client assembles a call from fragments, and the
SDKs assemble differently:

- openai-python's `accumulate_delta` joins every string fragment of a tool
  call, including the name.
- The OpenAI .NET sample keeps the last name it sees.
- Microsoft.Extensions.AI keeps the first.
- openai-python places a chat tool call and a Responses output item at the
  position their index names, not in arrival order.

A swap that is right for one client could be wrong for another. The adapters
therefore accept only the streams on which all of them agree, and refuse the
rest as a defective fixture.

## Decision

- **The request.** A proposal request may be streaming or not. Its `stream`
  member, when present, must be `true` or `false` (JSON `null` is refused),
  and the request body must be a fixture as defined below. The response's
  media type decides the reading: `application/json` is read as before, and
  `text/event-stream` is read as an event stream. Any other media type is
  Infrastructure Error.
- **A fixture is read alike.** Both SDKs read the JSON body, the data of each
  event, and the request through one reader:
  - a JSON object with unique member names, nested at most 64 arrays and
    objects deep, counting the outermost;
  - no `NaN` or `Infinity`;
  - integers of at most 4,300 digits, not counting the sign, and other
    numbers finite;
  - every string and member name Unicode text, with no lone surrogate.

  Anything else is Infrastructure Error: "Invalid proposal fixture" on the
  answer, and "Expected a model request" on the request. This also closes two
  latent differences on the JSON path. Before this change, Python read a body
  nested 65 to about 990 levels deep that .NET refused. A number beyond the
  largest double, such as `1e400`, went the other way: .NET passed it through,
  and Python read it as infinity and then failed to write it back.
- **An event stream.** An event without `data` lines, such as a keep-alive
  comment, is kept as it is. Data `[DONE]` ends the stream, and any data after
  it is refused. All other data must be a fixture object.
- **Chat Completions.**
  - The stream has at least one choice, and every choice's index is 0. An
    absent or null index counts as 0.
  - `choices`, `delta` and `tool_calls` must be of the right JSON type when
    present.
  - Every tool-call delta states its `index`. New indexes come in order: 0,
    1, and so on.
  - A call's stated types must agree. A call is a function exactly when its
    type is `function`, so an untyped call is not one, as on the JSON path.
  - A call states its name at most once.
  - Its string `arguments` fragments are joined in order.
- **Responses.**
  - The stream has at least one `response.*` event.
  - Each `response.output_item.added` names the next output index.
  - A function call is a `function_call` item from `output_item.added`,
    `output_item.done`, or the `output` of `response.completed` or
    `response.incomplete`, where the item's position is its index.
  - Its `function_call_arguments.delta` events, which must have a string
    `delta`, are the pieces of its arguments.
  - Its arguments are also stated whole:
    - by `function_call_arguments.done`, which must have string `arguments`,
      and whose `name` counts as a statement of the name;
    - by its `done` and completed items;
    - by its added item, unless that item's arguments are empty.
  - Every whole statement must equal the joined pieces, or the first whole
    statement when there are no deltas. The names must agree.
  - A delta or done event for an index that has no `function_call` item is
    refused.
- **The swap.**
  - The function calls go to the same `ProposalSwap` validation as a JSON
    answer, in index order. The unit is the call's ordinal among function
    calls, so the fixture's target is 2 in both APIs.
  - When the swap changes a call's arguments, the new text is spread over the
    call's pieces: each piece but the last keeps its length in code points,
    and the last takes the rest. Every whole statement then gets the new text.
  - With no target, the `no-target` fact is recorded and the stream is
    returned unchanged. When the target already holds the substitute, the
    stream is also unchanged. Either way the exposure is `ineffective`.
- **Shared vectors.** [`conformance/proposal-swap.json`](../../conformance/proposal-swap.json)
  holds 14 requests and 55 answers: what each answer becomes, its facts and
  its exposure, or `null` for Infrastructure Error. The cases were written
  from these rules, not from either implementation. Both adapter suites serve
  every case through `FaultTransport` / `FaultHttpHandler` under a profile run
  whose control passes. They compare the control's bytes, the treatment's
  decoded answer, the facts and the exposure.

## Consequences

- Both adapter suites now run every proposal case of
  [`semantic-proposal.json`](../../conformance/semantic-proposal.json) streamed,
  on Chat Completions and Responses, through the real OpenAI SDKs. Python uses
  `client.chat.completions.stream(...).get_final_completion()` and
  `client.responses.stream(...).get_final_response()`. .NET uses
  `CompleteChatStreamingAsync`, accumulating tool-call updates by index, and
  `CreateResponseStreamingAsync`, reading the completed response. For `v2`
  and the `v3alpha1` profile run, the records equal the non-streamed ones.
- The negative control is the old gate: with `stream is not False` (Python) or
  `is not JsonValueKind.False` (.NET), the streamed runs and the `stream: true`
  request vector fail.
- `conformance/mutations.py` adds 26 Python controls (`HTTP`, run by
  `check_adapters` with the A2A controls) and 24 C# controls (`HTTP_DOTNET`,
  run by `check_http_dotnet` over `Perturb.Extensions.AI.Tests`).
  `conformance/adapters.py` runs both. A lone surrogate in a member name has
  no C# control, because System.Text.Json throws when it first reads the
  object's names.

## Limits

- The other rewriting kinds (`truncate`, `content_filter`,
  `malformed_arguments`) still read an event stream leniently, as before:
  repeated members, depth and lone surrogates may be read differently by the
  two SDKs.
- A stream that the SDKs assemble differently is refused, not rewritten. That
  includes a name stated twice, out-of-order indexes, or several choices. A
  real service that sends such a stream cannot be the proposal fixture.
- An untyped chat tool call is not a function. The OpenAI .NET SDK assumes
  `function` for it, but the JSON path already decided otherwise.
- The swap rewrites the stream it is given. It does not cut it or time it, so
  a client that acts on a partial call before the stream ends is not
  exercised.

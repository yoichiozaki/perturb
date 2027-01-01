# 0084 - TypeScript scripted model

**Accepted.** The subpath `perturb-agents/scripted` exports `ScriptedModel`,
the TypeScript counterpart of Python's `perturb.adapters.scripted.ScriptedModel`
and C#'s `Perturb.Adapters.ScriptedModel`
([ADR 0037](0037-attach-an-existing-agent.md)). It is a `fetch` that answers
Chat Completions and Responses requests offline from a script
([#89](https://github.com/yoichiozaki/perturb/issues/89), second slice).

## Context

- An experiment on an agent must run without a key, a network or a model
  whose answers change, so that the control and the treatment differ only by
  the fault. Python and C# ship a scripted model for this. A TypeScript host
  had to write its own fake `fetch`, which an SDK may read differently from a
  real answer, and could not run one script in the three languages.
- The behaviour of the two existing models was fixed only by each SDK's own
  tests. No shared vectors held them to each other, so a third port could
  drift unnoticed.

## Decision

- **API.** `new ScriptedModel(script, { model })` has a `fetch` property, to
  pass as an SDK's `fetch` option or to wrap in `faultFetch`, and a
  `requests` count. The script is `(turn: Turn) => Step`. A `Turn` holds the
  `instructions` (system and developer text), the user's `prompt`, each tool
  result so far as `[name, text]`, and the names of the offered `tools`, with
  `called(tool)` and `last`. A `Step` is a `ToolCall`, a non-empty array of
  them for one answer with several calls, or the final answer as a string.
- **Wire behaviour.** It is the same as in the other runtimes. The routes are
  `/chat/completions` and `/responses`, and any other path gets 404 without a
  turn. Call ids count the results seen, so they are `call_{results+1+n}`.
  Chat answers are `chatcmpl-{requests}`, and responses are `resp_{n}`,
  stored so that a client may continue with `previous_response_id`; an
  unknown id is refused. `tool_choice: "none"` turns a call into an empty
  answer. A tool result sent as a JSON string is read as the string, and a
  result whose call the history does not hold is read under an empty name.
- **Shared vectors.** [`conformance/scripted-model.json`](../../conformance/scripted-model.json)
  holds six cases written once from Python's model. Each case is one model
  answering its exchanges in order, with the turn the script saw, the status
  and the answer. The Python, C# and TypeScript suites read every case and
  compare the call arguments as JSON values: Python writes them with
  `json.dumps` spacing, C# and TypeScript compactly, and an SDK parses both
  alike.
- **Refusals.** A step that is no call and no answer, or an empty array, is
  refused with the runtime's usual error: `TypeError` in Python and
  TypeScript, `InvalidOperationException` in C#. The TypeScript model also
  refuses a script that is not a function, a body that is not a JSON object,
  and an aborted signal, before the script runs.
- **Layers.** The module imports nothing, neither an SDK nor the engine, and
  no module of the package imports it (`conformance/fitness.py`). Its tests
  drive the real OpenAI SDK and both models of the OpenAI Agents SDK, and
  compose it under `faultFetch`.

## Consequences

- A TypeScript host can run the scripted experiments that Python and C#
  hosts run, and a script written for one runtime answers alike in the
  others.
- A change to one runtime's scripted model that the vectors see fails that
  runtime's suite.
- The model does not stream, as in Python and C#. An SDK that asks for a
  stream gets a JSON answer.
- The recorded model that replays a live trial
  ([#108](https://github.com/yoichiozaki/perturb/pull/108)) is
  `RecordedModel` in the same module
  ([ADR 0075](0075-distilled-trials.md#amendment-the-typescript-recorded-model-89)).

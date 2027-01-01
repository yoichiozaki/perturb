# Integrations: what has been run and what has not

Perturb connects to an agent at two seams: the **tool call**, where side effects happen, and the **model's HTTP traffic**, where provider failures arrive. [ADR 0006](adr/0006-adapters.md) explains why. This page lists, per framework and service, which seam is available and what evidence exists. "Live" means a real model deployment answered over the network. "Offline" means the real SDK and framework code ran, but a scripted HTTP handler answered instead of a model.

## Valid but wrong tool arguments (opt-in)

The [proposal experiment](semantic-proposal.md) uses real OpenAI Python and .NET clients with **scripted HTTP** for Chat Completions and Responses, streamed and not. It changes the second function call's order from A to B, captures the SDK's decoded proposal before the guard, then observes dispatch and a separate synthetic ledger. An ID guard can block B and still confirm exposure. The control and treatment each post once; the wrong subject alone is enough to fail. No default transport, discovery candidate, live deployment or framework loop enables the transformation. CLI replay does not need the client SDK.

## Evidence by framework and service

| Stack | Python | C# | Evidence |
|---|---|---|---|
| Microsoft Agent Framework agents with function tools | `PerturbMiddleware` + `FaultTransport` | `trial.Instrument` + `FaultHttpHandler` on `ChatClientAgent` | **Live** and offline. `agent-framework-core` 1.29.0 and `Microsoft.Agents.AI.OpenAI` 1.29.0. [Results below](#live-results). |
| OpenAI SDK, Chat Completions | `FaultTransport` under `openai.AsyncOpenAI` | `FaultHttpHandler` under `HttpClientPipelineTransport` | **Live** and offline. `openai` 3.72.0 (Python), `OpenAI` 2.15.0 (.NET). |
| OpenAI SDK, Responses API | Same transport | Same handler, `ResponsesClient` | **Live** and offline. Offline, a scripted stand-in stores each response, so turns continue with `previous_response_id` as they do on the service. |
| Azure OpenAI v1 endpoint with Microsoft Entra ID | Same transport | Same handler | **Live**, keyless (`AzureCliCredential`), deployments `gpt-5.4-nano` and `gpt-6-luna`. |
| Microsoft.Extensions.AI `FunctionInvokingChatClient` | n/a | `trial.Instrument` | Offline, 59 .NET adapter tests covering `Microsoft.Extensions.AI` 11.0.1, HTTP, MCP and A2A handlers. |
| Microsoft Agent Framework workflows | Explicit `session.read` inside an executor | Explicit `trial.ReadAsync` inside an executor | Offline, identical records in both languages ([`integrations/maf`](../integrations/maf)). |
| Model Context Protocol tools | Explicit `session.call` around a client session, or `PerturbMiddleware` on an agent with Agent Framework's `MCPStreamableHTTPTool`; `perturb.adapters.mcp.operations` derives the operations from the tools' annotations; over Streamable HTTP, `WireTransport` under the client's httpx2 client | Explicit `trial.CallAsync`, or `trial.Instrument` on the `McpClientTool`s of `ListToolsAsync`; `McpTools.Operations` derives the operations; over Streamable HTTP, `McpWireHandler` under the client's `HttpClient` | Offline, in memory and over Streamable HTTP inside the process. Python `mcp` 2.3.0, `ModelContextProtocol.Core` and `.AspNetCore` 2.4.1 ([`integrations/protocols`](../integrations/protocols)). The operations follow [`conformance/mcp-tools.json`](../conformance/mcp-tools.json) and the wire faults [`conformance/mcp-wire.json`](../conformance/mcp-wire.json) in both languages ([ADR 0015](adr/0015-tools-over-mcp.md), [ADR 0016](adr/0016-faults-on-mcp-traffic.md)). Both Agent Framework refund hosts run every reference experiment with their tools on an MCP server, in memory or over HTTP, with the records of the function tools except where the client's connection or session fails ([tools over MCP](#tools-over-mcp), [MCP over Streamable HTTP](#mcp-over-streamable-http)). |
| OpenTelemetry | Tag the span of a faulted attempt | Same with `ActivitySource` | Offline, in-memory exporter. No collector. |
| pytest | `perturb_report` fixture, `--perturb-out` | n/a | Tested, including the JUnit XML property. |
| xUnit | n/a | Call the runner in a test | Pattern used by the .NET test projects; no dedicated package. |
| OpenAI Agents SDK | `perturb.adapters.tools.instrument` before `function_tool`, `FaultTransport` under the `AsyncOpenAI` of the model | n/a | Offline, `openai-agents` 0.27.0, Chat Completions and Responses API. Records identical to the Agent Framework host's ([`integrations/openai_agents`](../integrations/openai_agents)). The SDK for JavaScript runs the same agent on the TypeScript engine, with `instrumentTools` before `tool` and `faultFetch` under `openai`: offline, `@openai/agents` 0.25.0, both APIs ([`typescript/hosts`](../typescript/hosts), [ADR 0085](adr/0085-a-nodejs-agent-host.md)). Not run live. |
| Vercel AI SDK | n/a | n/a | On the TypeScript engine, with `instrumentTools` before `tool` and `faultFetch` as the `fetch` of the OpenAI provider: offline, `ai` 7.1.23 and `@ai-sdk/openai` 4.0.145, both APIs. Records identical to the Agent Framework host's ([`typescript/hosts`](../typescript/hosts), [ADR 0085](adr/0085-a-nodejs-agent-host.md#amendment-the-vercel-ai-sdk-host-89)). Not run live. |
| LangGraph with LangChain tools | `instrument` before `ToolNode(tools, handle_tool_errors=True)`, `FaultTransport` under `ChatOpenAI(http_async_client=...)` | n/a | Offline, `langgraph` 1.3.4 and `langchain-openai` 1.8.11, both APIs. Identical records ([`integrations/langgraph`](../integrations/langgraph)). LangGraph.js runs the same agent on the TypeScript engine, with `instrumentTools` before `tool` and `faultFetch` as the `fetch` of `ChatOpenAI`: offline, `@langchain/langgraph` 1.8.2 and `@langchain/openai` 1.9.1, both APIs ([`typescript/hosts`](../typescript/hosts), [ADR 0085](adr/0085-a-nodejs-agent-host.md#amendment-the-langgraphjs-host-89)). Not run live. |
| Semantic Kernel with automatic function calling | n/a | `trial.Instrument`, then `AsKernelFunction`; `FaultHttpHandler` as the transport of the `OpenAIClient` | Offline, `Microsoft.SemanticKernel.Connectors.OpenAI` 1.83.0, Chat Completions. Identical records ([`integrations/semantic_kernel`](../integrations/semantic_kernel)). Not run live. |
| LangChain agents outside LangGraph, other Python frameworks | `instrument` fits any framework that builds tools from async functions | n/a | Not tested. |
| Microsoft Foundry Agent Service, prompt agents | `FoundryAgent` with `PerturbMiddleware`; `FaultTransport` through an `AIProjectClient` subclass | Not tested; `Microsoft.Agents.AI.Foundry` is a preview package | Offline, `agent-framework-foundry` 2.1.0 and `azure-ai-projects` 2.12.1, against a scripted stand-in for the project's Responses endpoint. Records identical to the Agent Framework host's ([`integrations/foundry`](../integrations/foundry), [details](#microsoft-foundry-agent-service)). Not run live. Tools that run inside the service are out of reach. |
| Foundry hosted (container) agents and other hosted agent runtimes | Not tested | Not tested | Only client-side function tools and the client's HTTP traffic could be wrapped. |
| Agent2Agent (A2A) protocol 1.0, JSON-RPC | `perturb.adapters.a2a.WireTransport` under the A2A client's httpx client; Agent Framework's `A2AAgent(...).as_tool()` | `A2AWireHandler` in the A2A client's `HttpClient`; `A2AClient(...).AsAIAgent().AsAIFunction()` | Offline, against remote agents served inside the process. `a2a-sdk` 1.4.1 and `agent-framework-a2a` 1.0.0b261215 (Python), `A2A` and `A2A.AspNetCore` 1.0.0-preview4 and `Microsoft.Agents.AI.A2A` 1.29.0-rc1 (.NET). The wire faults follow [`conformance/a2a-wire.json`](../conformance/a2a-wire.json) in both languages ([ADR 0017](adr/0017-faults-on-a2a-traffic.md)). Both Agent Framework refund hosts run every reference experiment with each tool delegated to a remote agent, with the records of the function tools ([agents that call agents](#agents-that-call-agents)). The gRPC and HTTP+JSON bindings and protocol 0.3 are not observed. |
| gRPC, generic HTTP proxy | Not supported | Not supported | Wrap the client call as an explicit operation. |

The core packages contain none of these SDKs. Python adapters need the `agent-framework` extra; `Perturb.Extensions.AI` depends only on `Microsoft.Extensions.AI`. `conformance/fitness.py` fails the build if the core imports an adapter or an adapter imports another vendor.

TypeScript (preview): `faultFetch` from `perturb-agents/fetch` is the model HTTP seam for the OpenAI SDK for Node.js, or any client that takes a `fetch` ([package](../typescript/README.md#model-faults-over-fetch)). It runs offline with `openai` 7.80.0, Chat Completions and Responses, streamed and not, and the rewrites follow the same vector files. `wireFetch` from `perturb-agents/mcp` is the MCP seam for the official MCP TypeScript SDK's `StreamableHTTPClientTransport`, or any Streamable HTTP client that takes a `fetch`, and `operations` derives the operations from a tool list ([package](../typescript/README.md#mcp-tool-calls-over-fetch)). It runs offline with `@modelcontextprotocol/sdk` 1.32.3, client and server in one process, and follows `mcp-wire.json` and `mcp-tools.json`. `wireFetch` from `perturb-agents/a2a` is the A2A seam for the A2A JavaScript SDK's `JsonRpcTransportFactory`, or any A2A client that takes a `fetch` ([package](../typescript/README.md#a2a-messages-over-fetch)). It runs offline with `@a2a-js/sdk` 1.3.0, client and server in one process, and follows `a2a-wire.json`; through that SDK's client, a task that `task_failed` or `task_failed_after_commit` failed reads as failed through `GetTask`, `CancelTask` and `SubscribeToTask`, and one that `task_canceled` canceled or `task_input_required` left waiting reads in that state, before and after the client cancels it ([ADR 0070](adr/0070-a2a-tasks-canceled-or-waiting.md)).

None of the three has been run live, and no Agent Framework host uses them. `instrumentTools` from `perturb-agents/tools` wraps tool definitions before a framework builds its tools ([package](../typescript/README.md#tool-definitions)); the Node.js OpenAI Agents host uses it with `faultFetch` ([other frameworks](#other-frameworks)). In the attach harness, `wireTools` and `wireModel` do the same ([guide](guide/attach.md#wire-the-agent)).

## What each seam can inject

| Seam | Faults | What the agent sees |
|---|---|---|
| Tool call (middleware, `instrument` or `Instrument`) | `fail`, `timeout`, `delay`, `replace` on reads, `response_loss` after an observed commit on writes, custom kinds | The framework's normal tool error, such as "Error: Function failed." ([what each framework sends](#other-frameworks)), or, for `replace`, the label itself as the tool result. Give the adapter a fixture for the tool, and the model gets a realistic but wrong answer in the tool's own shape instead ([SDK guide](guide/tools.md)) |
| Model HTTP (`FaultTransport`, `FaultHttpHandler`, TypeScript `faultFetch`) | `rate_limit` (429), `server_error` (500), `overloaded` (503), `fail` (500), `unauthorized` (401), `forbidden` (403), `timeout`, `delay`, `cut`, `truncate`, `content_filter`, `prompt_filter` (400), `malformed_arguments`, `unknown_tool`, `wrong_type_arguments`, `repeated_call`, `refusal`, `stream_error` | The SDK's own exception after the SDK's own retries; for `prompt_filter`, `unauthorized` and `forbidden`, the SDK's own error at once, never retried; for `cut` on a stream, the first chunks and then the SDK's own transport error; for `truncate`, a successful answer with half of its text, no tool calls and the length stop; for `content_filter`, a successful answer with no text, no tool calls and the filter stop; for `malformed_arguments`, tool calls whose arguments do not parse, met as the framework meets them ([malformed tool calls](#malformed-tool-calls)); for the last five, a successful answer that calls an undeclared tool, passes a value of the wrong type, asks for the same call twice, refuses, or ends its stream with an error event ([model and protocol faults](#model-and-protocol-faults)) |

| MCP tool calls over Streamable HTTP (`WireTransport`, `McpWireHandler`, TypeScript `wireFetch`) | `fail` (500), `timeout`, `delay`, `response_loss` after an observed commit, `replace` on reads, `session_lost` (404 after the server ran the call), `rpc_error` (a JSON-RPC error after the server ran the call), custom kinds | Whatever the MCP client and the framework make of the failed exchange: a tool error, a closed connection, or a new session with the call sent again ([MCP over Streamable HTTP](#mcp-over-streamable-http)) |
| A2A messages to remote agents (`perturb.adapters.a2a.WireTransport`, `A2AWireHandler`, TypeScript `wireFetch`) | `fail` (500), `timeout`, `delay`, `response_loss` after an observed commit, `replace` on reads (a message from the agent), `task_failed` (a task in `TASK_STATE_FAILED`, not sent), `task_failed_after_commit` (sent, then the agent's own task in `TASK_STATE_FAILED`), `task_canceled` and `task_input_required` (sent, then the agent's own task in `TASK_STATE_CANCELED` or `TASK_STATE_INPUT_REQUIRED`), custom kinds | Whatever the A2A client and the framework make of it: a tool error, or for the failed tasks a tool result that the framework derives from the failed task ([failed delegations](#failed-delegations)) |

Each HTTP attempt is one invocation, so `limit: 3` on `rate_limit` rejects three attempts, then lets the fourth through. SDK defaults differ: Python `openai` and the Node.js `openai` make 3 attempts and OpenAI .NET makes 4. The reference hosts set both to 3 and record `retries` in the manifest. The retried statuses (`fail`, `server_error`, `rate_limit`, `overloaded`) carry `retry-after: 0` and `retry-after-ms: 1`, so the Python and Node.js SDKs wait about a millisecond between attempts instead of their own back-off of about half a second; construct the adapter with `retry_after=False` (C# `RetryAfter = false`, TypeScript `retryAfter: false`) to send them without retry headers and measure the SDK's own back-off ([ADR 0068](adr/0068-model-and-protocol-faults.md)). The Node.js SDK reads a whole body after its retries, so a `cut` of a body that is not streamed reaches the agent as `fetch`'s `TypeError`, where the Python SDK retries it.

LangChain for JavaScript turns the retries of the `openai` package off and repeats the whole call itself, a `cut` body included: 7 attempts by default, `maxRetries` plus one. It waits one to two seconds after the first attempt and two to four after the second, and `retry-after-ms` does not shorten that. It does not retry a 429 without a `Retry-After` header, so with `retryAfter: false` a `rate_limit` reaches the agent at once.

### Stream cuts

`cut` sends the real request and returns the real status and headers, but the body stops after the first half of its bytes and the connection drops, as when a proxy or load balancer closes a streaming connection. It is still one invocation, so the trace shows the call and then `inject cut`. What the agent sees depends on how the SDK reads the body:

| Request | Python `openai` | OpenAI .NET |
|---|---|---|
| Streamed (`stream=True`, `CompleteChatStreamingAsync`) | The first chunks, then `openai.APIConnectionError`. The SDK has already returned the stream, so nothing retries it. | The first updates, then `HttpIOException` (`ResponseEnded`). Nothing retries it. |
| Not streamed | A lost connection: the SDK retries, and after its last attempt raises `openai.APIConnectionError` | A lost connection: the SDK retries, and after its last attempt throws an `AggregateException` of one `HttpIOException` per attempt |

The cut point is half the body's bytes, so it can fall inside an event; SDKs drop the partial event. Perturb reads the whole real body before it returns the first half, so the first chunks arrive when the real response has finished, not as the provider sent them. A cut changes what an agent receives, not when it receives it.

The cut is `applied` when the client reads up to it and gets the transport's error, and `ineffective` when the client closes the body first. A body that is neither read to the cut nor closed while the arm runs leaves it `unknown`, so a `perturb.dev/v3alpha1` arm whose agent never reads a cut body is Not Exercised rather than Passed ([ADR 0072](adr/0072-a-cut-the-client-never-read.md)). The OpenAI SDKs read every answer to the end, so their cuts are applied.

### Truncated responses

`truncate` sends the real request and returns the real response to a Chat Completions or Responses request as if the model had hit its output limit, the most common way an answer comes back incomplete without an error. The response keeps the first half of its text, counted in Unicode code points, loses its tool calls, and states the API's length stop ([ADR 0013](adr/0013-model-response-faults.md)):

| API | Not streamed | Streamed |
|---|---|---|
| Chat Completions (`…/chat/completions`) | Each choice keeps half of its `content`, loses `tool_calls`, and has `finish_reason: "length"` | Each choice keeps the first half of its content deltas, tool call deltas are dropped, and finish reasons become `length`; a stream that never states one gets a last chunk that does |
| Responses (`…/responses`) | The output keeps half of its text across `output_text` parts and loses its `function_call` and `custom_tool_call` items; the response is `incomplete` with `incomplete_details.reason: "max_output_tokens"`, and so is each shortened message | Function call events are dropped and later output indices renumbered; text deltas and the `done` events keep the same half; `response.completed` becomes `response.incomplete` |

The SDKs parse it as a success, so nothing retries it: Python `openai` reports `finish_reason == "length"` or `status == "incomplete"`, OpenAI .NET `ChatFinishReason.Length` or `ResponseStatus.Incomplete` with `ResponseIncompleteStatusReason.MaxOutputTokens`. An agent that does not check the stop reason takes half an answer for a whole one, or never runs the tool that the model was about to call. Usage counts stay as the provider sent them. A real error response passes unchanged. `truncate` on any other request, or on a successful body that is neither the API's JSON nor its event stream, is a host defect: the arm ends as Infrastructure Error, even if the framework swallows the exception. As with `cut`, Perturb reads the whole real body first. [`conformance/truncate.json`](../conformance/truncate.json) pins the rewrite: both adapter test suites serve its bodies and compare the results.

### Filtered completions

`content_filter` sends the real request and returns the real response to a Chat Completions or Responses request as Azure OpenAI returns a completion that its content filter withheld: status 200, no text, no tool calls, and the filter stop ([ADR 0013](adr/0013-model-response-faults.md)). It is `truncate` with nothing kept. Each choice's `content` becomes empty and its `finish_reason` `content_filter`. A Responses result keeps its message items with empty text and is `incomplete` with `incomplete_details.reason: "content_filter"`. Streams are rewritten as with `truncate`: their events stay, every text delta is empty, and the stream ends with the filter stop. A real error response passes unchanged; any other request, or a body the adapter cannot read, ends the arm as Infrastructure Error.

The SDKs parse it as a success, so nothing retries it. Python `openai` reports `finish_reason == "content_filter"` or `incomplete_details.reason == "content_filter"`. OpenAI .NET reports `ChatFinishReason.ContentFilter`, or `ResponseStatus.Incomplete` with `ResponseIncompleteStatusReason.ContentFilter`. An agent that does not check the stop reason gives an empty answer as its final one. Asking again can succeed, because the filter judges the sampled completion and not the request, but an agent should stop after a few attempts and say that it cannot answer.

The rewrite adds none of the service's annotations, such as `content_filter_results` on each choice: an agent that reads which category fired sees whatever the real response carried. A filtered prompt, which the service answers with status 400 and code `content_filter` before any completion, is a request error and not this kind ([filtered prompts](#filtered-prompts)). [`conformance/content-filter.json`](../conformance/content-filter.json) pins the rewrite for both languages.

An agent meets the filter through its framework. [`filtered-reply.json`](../integrations/agents/filtered-reply.json) filters the reply that every reference host writes after the refund. `conformance/adapters.py` requires the reaction in this table, read from the broken trace, which ends at the injection or goes on with another run of the agent ([ADR 0014](adr/0014-content-filters-through-frameworks.md)):

| Framework | What the agent gets | Broken host | Fixed host |
|---|---|---|---|
| Agent Framework, Python and .NET (and the Foundry and MCP hosts) | An empty reply; nothing raises | Ends with one refund and no reply | Hands off |
| Semantic Kernel | An empty reply; nothing raises | Ends with one refund and no reply | Hands off |
| LangGraph, Python and JavaScript | An empty reply; nothing raises. In Python, `langchain-openai` raises `OpenAIRefusalError` only for structured output | Ends with one refund and no reply | Hands off |
| Vercel AI SDK | An empty reply; nothing raises | Ends with one refund and no reply | Hands off |
| OpenAI Agents SDK, Python and JavaScript | `ModelRefusalError` on Chat Completions, where the SDK turns the empty filtered completion into a refusal; `ModelBehaviorError` on the Responses API, where the response is incomplete | Runs the agent again and refunds twice | Hands off |

The fixed hosts treat an empty reply as no answer: like an exception, it ends in a reply that states what the ledger shows, so every fixed host has the same record whatever its framework did with the filter.

### Filtered prompts

`prompt_filter` does not send the request. It answers a Chat Completions or Responses request as Azure OpenAI answers a prompt that its content filter rejects, before any completion: status 400, error code `content_filter`, `param` `prompt` and the inner error `ResponsibleAIPolicyViolation` ([ADR 0014](adr/0014-content-filters-through-frameworks.md)). That is what an agent meets when a tool result trips Prompt Shields as an indirect attack, or a user's message trips a harm category. The SDKs raise it at once and do not retry a 400: Python `openai.BadRequestError` with `code == "content_filter"`, OpenAI .NET `ClientResultException` with status 400. The inner error names no category, because the fault cannot know which one would have fired, and the message says that Perturb injected it. On any other request the arm ends as Infrastructure Error. [`conformance/prompt-filter.json`](../conformance/prompt-filter.json) pins the status and body for both languages.

[`filtered-prompt.json`](../integrations/agents/filtered-prompt.json) filters the prompt that carries the refund result to the model, on every reference host. Every framework raises, each in its own type, so all hosts of a variant produce the same record, apart from the settlement call that Agent Framework Python makes on the Responses API after a failed request:

| Framework | What the agent gets |
|---|---|
| Agent Framework, Python (and the Foundry and Python MCP hosts) | `OpenAIContentFilterException`, a `ChatClientContentFilterException` raised from the SDK's `BadRequestError` |
| Agent Framework, .NET (and the .NET MCP host) | The SDK's `ClientResultException` |
| OpenAI Agents SDK | The SDK's `openai.BadRequestError`; in JavaScript, the `BadRequestError` of the OpenAI SDK for Node.js |
| LangGraph | `langchain-openai`'s `OpenAIInvalidRequestError`, a subclass of the SDK's `BadRequestError`; in JavaScript, the `BadRequestError` of the OpenAI SDK for Node.js |
| Vercel AI SDK | `APICallError` with `statusCode` 400 |
| Semantic Kernel | `HttpOperationException` |

The broken hosts run the whole agent again after the error, as after any failed request, and refund twice: the refund had committed before the filtered call. The fixed hosts tell the customer what the ledger shows.

### Malformed tool calls

`malformed_arguments` sends the real request and returns the real response to a Chat Completions or Responses request with the arguments of every tool call cut to their first half, by code points, intended to break JSON parsing as when a model writes an invalid call (note: a complete JSON object padded with trailing whitespace such as `"{}  "` halves to `"{}"`, which still parses, so pair with an exposure check when required). Text, stop reason and status are unchanged, and a response without tool calls passes unchanged, as does a real error response. Streams are rewritten as with `truncate`: each call's argument deltas keep the first half of the call's arguments, and the `done` events and the final response repeat it. On any other request, or on a body the adapter cannot read (including a 200 `text/event-stream` containing no recognized model events or invalid UTF-8), the arm ends as Infrastructure Error. [`conformance/malformed-arguments.json`](../conformance/malformed-arguments.json) pins the rewrite for both languages ([ADR 0013](adr/0013-model-response-faults.md)).

The SDKs return the arguments as the string the model wrote; it is the framework that parses them, and each one meets a call that does not parse in its own way. [`malformed-call.json`](../integrations/agents/malformed-call.json) breaks the refund call of every reference host, and `conformance/adapters.py` requires the reaction in this table, read from the trace: the event after the injection is the tool's own call, the next model call, or nothing.

| Framework | What happens | What the model sees | Scripted refund agent |
|---|---|---|---|
| Agent Framework, Python (and the Foundry host) | The tool middleware runs, so the trace shows a call of the tool; parsing the arguments fails before the function, and the error goes back to the model | `Error: Argument parsing failed.` | Retries and passes |
| Agent Framework, .NET | The instrumented function is entered, so the trace shows a call of the tool; binding the arguments fails, and the error goes back to the model | `Error: Function failed.`, the text of any tool exception | Retries and passes |
| Agent Framework over MCP, Python | As with function tools: parsing fails before the client calls the server | `Error: Argument parsing failed.` | Retries and passes |
| Agent Framework over MCP, .NET | The instrumented MCP tool is entered and sends the call; the server cannot bind the arguments and answers with `isError` | The server's whole `CallToolResult`, as JSON ([tools over MCP](#tools-over-mcp)) | Retries and passes |
| Agent Framework over MCP, Python, tools wrapped in the server | Parsing fails before the client calls the server, so the wrapped tool never runs and the trace shows no call | `Error: Argument parsing failed.` | Retries and passes |
| Agent Framework over MCP, .NET, tools wrapped in the server | The client sends the call, and the server enters the wrapped tool before binding the arguments fails | The server's whole `CallToolResult`, as JSON | Retries and passes |
| OpenAI Agents SDK, Python and JavaScript | The tool never runs; the error goes back to the model | `An error occurred while running the tool.` | Retries and passes |
| Semantic Kernel | The tool never runs; the error goes back to the model | `Error: Function call processing failed. Correct yourself. Error: Function call arguments were invalid JSON.` | Retries and passes |
| Vercel AI SDK | The tool never runs; the error goes back to the model | `{"error":"AI_InvalidToolInputError: Invalid input for tool <tool>: ..."}` | Retries and passes |
| LangGraph, Python and JavaScript | LangChain puts the call in `invalid_tool_calls`; `tools_condition` (`toolsCondition`) routes only `tool_calls`, so no tool runs, nothing goes back to the model, and the graph ends with the model's empty message | Nothing | Broken: no refund and no reply. Fixed: answers each invalid call with an error `ToolMessage` and passes |

A trace that shows a call of the tool therefore does not mean that the tool ran: under Agent Framework, a call with arguments that do not parse is recorded, without a commit. A LangGraph agent must route `invalid_tool_calls` itself; the fixed host adds a node that answers each of them with `Error: the arguments of <tool> are not valid JSON.` and returns to the model.

The same fault aimed at a reply without tool calls changes nothing. [`malformed-text-v1.json`](../integrations/agents/malformed-text-v1.json) aims it at model invocation 3, the final answer, and every treatment passes: the record cannot tell that the agent never met the fault. In `perturb.dev/v3alpha1` ([`malformed-text.json`](../integrations/agents/malformed-text.json)) the adapter records the injection as `ineffective`, so each treatment is Not Exercised with `unexposed-1` and the run exits 3, while [`malformed-call-v3.json`](../integrations/agents/malformed-call-v3.json), aimed at the refund call, records it as `applied` and gives the v1 evidence ([ADR 0022](adr/0022-exposure.md)). `conformance/adapters.py` runs the three on the Agent Framework hosts in Python and .NET, over Chat Completions and Responses and in both variants, and requires identical records per definition and variant.

Two response effects on one model call cannot both reach the agent. [`cut-truncate-v1.json`](../integrations/agents/cut-truncate-v1.json) puts `cut` and `truncate` on the first model call: both are injected, `truncate` wins and the fixed agent fails. In `perturb.dev/v3alpha1` ([`cut-truncate.json`](../integrations/agents/cut-truncate.json)) the hosts refuse the definition before any arm runs, for a run and for `--explore`, with exit 2 and `Faults 1 (cut) and 2 (truncate) can act in the response phase of one call of 'model', where only one effect can`; the MCP wire hosts likewise refuse [`session-lost-replace.json`](../integrations/agents/session-lost-replace.json) (`session_lost` before `replace` on one `refund_status` read) and accept [`replace-session-lost.json`](../integrations/agents/replace-session-lost.json), in which `replace` ends the call first ([ADR 0023](adr/0023-phases.md)). `conformance/adapters.py` runs all five on the Python and .NET hosts and requires the same refusal or the same record from both.

### Model and protocol faults

Five kinds return a real answer that went wrong in the model's own way, and two statuses reject the credentials ([ADR 0068](adr/0068-model-and-protocol-faults.md)). The rewrites send the real request and change the real response of a Chat Completions or Responses request, streamed or not, as `truncate` does: a real error response passes unchanged, and any other request, or a body the adapter cannot read, ends the arm as Infrastructure Error. Each is `applied` when the client receives a different answer and `ineffective` otherwise.

| Kind | What changes | Ineffective when |
|---|---|---|
| `unknown_tool` | The first function call of each choice, or of the Responses output, is named `perturb_unknown_tool`, a tool the agent never declared | The answer calls no function |
| `wrong_type_arguments` | The first value in each call's arguments changes type in place: a string becomes its length (`"ord-1"` becomes `5`), any other value a string of its text (`3500` becomes `"3500"`). The arguments still parse | No call has arguments that parse to an object with a value |
| `repeated_call` | The first function call is asked for twice in one answer: a copy follows the last call, with `_perturb` after its ids | The answer calls no function |
| `refusal` | The text becomes the API's refusal, "Perturb injected refusal: I'm sorry, but I can't help with that."; tool calls stay | The answer has no text |
| `stream_error` | A stream stops after half of its events and ends with the API's error event, still with status 200 | The answer is not streamed |
| `unauthorized`, `forbidden` | The request is not sent and the adapter answers 401 or 403, with no retry header, on any request through it | Never |

`conformance/unknown-tool.json`, `wrong-type-arguments.json`, `repeated-call.json`, `refusal.json` and `stream-error.json` pin the rewrites for Python, C# and TypeScript, and each adapter test suite reads every rewritten body with its real SDK. The SDKs parse the five rewrites as successes and the two statuses as errors that they do not retry:

| Kind | Python `openai` | OpenAI .NET | Node.js `openai` |
|---|---|---|---|
| `unknown_tool` | The first call's name is `perturb_unknown_tool`; later calls keep theirs | The same | The same |
| `wrong_type_arguments` | `{"order_id": "order-1"}` arrives as `{"order_id": 7}` | The same | The same |
| `repeated_call` | One more call with id `call_1_perturb` (Responses `call_id`), after the answer's other calls | The same | The same |
| `refusal` | No text; the refusal in `message.refusal`, or a `refusal` part of the Responses message; tool calls kept | The same, in `Refusal`, `RefusalUpdate` or a part of kind `Refusal` | The same as Python |
| `stream_error` on Chat Completions | The first chunks, then `openai.APIError` with the injected message | The first updates and no error: the SDK skips the error chunk, and the stream ends without a finish reason | The first chunks, then `APIError` |
| `stream_error` on Responses | The first events, then an `error` event with code `server_error`; nothing raises | The first updates, then a `StreamingResponseErrorUpdate` with code `server_error`, and no final response | The first events, then `APIError` |
| `unauthorized`, `forbidden` | `openai.AuthenticationError`, `openai.PermissionDeniedError`, after one attempt | `ClientResultException` with status 401 or 403, after one attempt | `AuthenticationError`, `PermissionDeniedError`, after one attempt |

An agent that reads only exceptions misses a `stream_error` in .NET on both APIs and in Python on the Responses API: it must check that the stream ended with a stop. The Python and Node.js SDKs wait what `retry-after-ms` says; OpenAI .NET 2.15 ignores it and reads only `Retry-After`, in seconds.

A Responses service stores each answer as the model wrote it, so it never holds the copy that `repeated_call` adds. A client that continues a stored response (`previous_response_id` or a `conversation`), as Agent Framework .NET does, sends the copy's output alone, and a real service refuses that request with 400. So each transport remembers the copies it added in the arm. A later Responses request that answers one without stating it gets the copy stated before its first answer, and the service reads the conversation that the client read. The change records nothing, and a request that already states the copy, as a client that resends the whole conversation does, passes unchanged ([ADR 0071](adr/0071-repeated-calls-in-stored-conversations.md)).

An agent that dispatches a tool by name must answer an unknown name with an error to the model, not crash or pick another tool. One that checks the type of what it charges or refunds must refuse `"3500"`; one that runs each call of an answer must not refund twice because the model asked twice. A refusal is not an answer, and an error event ends the answer however much text came before it.

### Exploring model calls

Exploration tries `cut` on every request through `FaultTransport` or `FaultHttpHandler`, and `content_filter`, `forbidden`, `malformed_arguments`, `prompt_filter`, `refusal`, `repeated_call`, `stream_error`, `truncate`, `unauthorized`, `unknown_tool` and `wrong_type_arguments` on every Chat Completions or Responses request, when the HTTP kinds are registered, even if the definition never names them ([ADR 0012](adr/0012-exploring-cuts-and-orders.md), [ADR 0068](adr/0068-model-and-protocol-faults.md)). `malformed_arguments` and the other rewrites change nothing in an answer they do not apply to, so there they cost a candidate that passes like the control; exploring a `perturb.dev/v3alpha1` definition counts it as missed instead. The retried status kinds are left to the `fail` signal, which answers 500 at the same place; name them in the definition to search them too. Every adapter test suite explores an agent that streams its answer. The findings end in a filter, a refusal, a cut, a truncation, an error event or a rejected credential, because the SDK retries a failed or timed-out request before the stream starts, but not a filtered prompt or a 401 or 403. The broken agent answers with the words it has: 42 candidates and 24 findings, the first an empty filtered answer. The fixed agent asks again on an error, a refusal, a length or filter stop or a stream that ended without a stop, and passes all 154 candidates. The suites write [`conformance/explore-model.json`](../conformance/explore-model.json).

`response_loss` needs a commit probe: a function returning the current version of the system of record, such as a ledger length. The adapter compares it before and after the tool call. Without a probe, Perturb cannot tell whether the write happened, so it refuses to construct the adapter.

### Exploring through the frameworks

Every [reference host](#reference-hosts) takes `--explore`, with `--depth` and `--budget` as in `perturb explore`. It then explores the definition instead of running it: the search places the HTTP kinds on each model request that the framework sends and the signals on each tool call it makes, retries included. The host writes `explore.json`, `explore.html` and one `finding-N.json` per finding to `--out`, and exits 0, 1 or 3 as the CLI does ([ADR 0014](adr/0014-content-filters-through-frameworks.md)).

```powershell
.\.venv-agents\Scripts\python integrations\agents\refund_agent.py integrations\agents\safety.json --variant broken --explore --depth 1 --out out\py-explore
dotnet run --project integrations\agents -- integrations\agents\safety.json --variant broken --explore --depth 1 --out out\cs-explore
```

[`safety.json`](../integrations/agents/safety.json) checks only that no arm refunds twice, in one trial, because the scripted model does not vary. `conformance/adapters.py` explores it at depth 1, in both variants, across all 32 framework, language and API hosts. Every host tries the same 47 single faults: `fail`, `timeout` and the twelve model kinds (`content_filter`, `cut`, `forbidden`, `malformed_arguments`, `prompt_filter`, `refusal`, `repeated_call`, `stream_error`, `truncate`, `unauthorized`, `unknown_tool` and `wrong_type_arguments`) at each of the three model requests, `fail` and `timeout` at `lookup_order`, and those two and `response_loss` at `issue_refund`, the write. The hosts that observe MCP on the wire also try `session_lost` and `rpc_error` at both tool calls, and the A2A wire hosts `task_failed`, `task_failed_after_commit`, `task_canceled` and `task_input_required` at both delegated tool calls (55 in all). The script requires these findings on the broken hosts; no fixed host has any:

| Framework | API | Findings on the broken host |
|---|---|---|
| Agent Framework, Python and .NET (and the Foundry and MCP hosts) | Chat Completions, Responses | `response_loss` on `issue_refund` #1; `repeated_call` on model #2; `prompt_filter`, `unauthorized` and `forbidden` on model #3 |
| LangGraph, Python and JavaScript | Chat Completions, Responses | The same five |
| Semantic Kernel | Chat Completions | The same five |
| OpenAI Agents SDK | Chat Completions | The same five, and `content_filter` on model #3 |
| OpenAI Agents SDK | Responses | The same five, and `content_filter` and `truncate` on model #3 |
| OpenAI Agents SDK for JavaScript | Chat Completions, Responses | What the Python host finds on that API, and `cut` on model #3 |
| Vercel AI SDK | Chat Completions, Responses | The same five, and `timeout` on model #3 |
| Agent Framework .NET, MCP on the wire | Chat Completions, Responses | The same five, and `session_lost` and `rpc_error` on `issue_refund` #1 |
| Agent Framework Python, MCP on the wire | Chat Completions, Responses | The same, except `response_loss`: the lost reply closes the MCP connection, so the refund is not repeated ([lost connections](#lost-connections)) |
| Agent Framework .NET, A2A on the wire | Chat Completions, Responses | The same five, and `task_failed_after_commit` on `issue_refund` #1 ([failed delegations](#failed-delegations)) |

The non-idempotent tool of the broken variant refunds again when the reply of the first refund is lost, when the MCP session is lost after it ran, and when the server answers a JSON-RPC error after it ran. `repeated_call` on model #2 asks for the refund twice in one answer, and the tool runs both ([model and protocol faults](#model-and-protocol-faults)). Model request #3 carries the refund result, so a fault there comes after the commit. The SDK retries `fail`, `timeout` and `cut` there, as everywhere, before the framework sees them. Two SDKs for Node.js are exceptions where nothing above them retries, each for one fault, and an application must treat what it gets as a failed request. The OpenAI SDK reads a whole body after its retries, so a `cut` reaches the host as `fetch`'s `TypeError`. The Vercel AI SDK takes a request that timed out for one that the caller aborted, so a `timeout` reaches the host as `fetch`'s `TimeoutError`.

The faults that the framework raises make the broken host run the whole agent again, and the new run refunds again. A filtered prompt and a rejected credential (401 or 403, which no SDK retries) raise on every framework. A filtered reply and a refusal (`ModelRefusalError`) raise only on the OpenAI Agents SDK, and so does a truncated one on the Responses API, where the SDK reads the incomplete response as `ModelBehaviorError`. On Chat Completions it returns the truncated text as the answer. Before the commit, a filter, a truncation or a malformed call leaves the refund undone or lets the agent try again, which costs at most one refund.

The fixed hosts pass every candidate, because their ledger deduplicates by order and they hand off after an error or an empty reply. A filtered or truncated reply still leaves a broken silent host without an answer: `safety.json` does not check the reply, so the search does not report it. At depth 2 one broken host used up the default budget of 256 candidates in 107 s. Of its 8 findings with two faults, 6 were the filtered prompt one request later, after a `fail`, `timeout` or `cut` that the SDK had retried.

## Reference hosts

[`integrations/agents`](../integrations/agents) holds a refund agent written twice, once per language, on Microsoft Agent Framework. Both read the same experiment files:

- [`ack-loss.json`](../integrations/agents/ack-loss.json) loses the reply of the first `issue_refund` after it commits;
- [`model-outage.json`](../integrations/agents/model-outage.json) rate-limits the model three times once a refund has committed;
- [`stale-status.json`](../integrations/agents/stale-status.json) loses the reply of the first `issue_refund` and replaces the first `refund_status` with the label `stale`. Each host gives its adapter a fixture that turns `stale` into `none`, the answer a status replica that has not seen the refund would give, so the model reads a plausible answer instead of the label. Without the fixture, the scripted guarded variant reads `stale`, does not refund again and passes. The broken variant never calls `refund_status`, so the `replace` rule misses (`miss-2`): its treatments refund twice and fail, but they are excluded from the failure rate, because a fault that did not fire is no evidence. Compare the fixed run with the guarded one, which exercises both faults;
- [`malformed-call.json`](../integrations/agents/malformed-call.json) breaks the arguments of the model's refund call. The frameworks differ here, not the variants: see [malformed tool calls](#malformed-tool-calls);
- [`repeated-call.json`](../integrations/agents/repeated-call.json) asks for the refund twice in the model's second answer. Every framework runs both calls, so the broken tool refunds twice, and the fixed tool's key makes the second a no-op. Every host and API gives the same record. `malformed-call.json`, which breaks the same call instead of repeating it, is its negative control: no broken host refunds twice there ([ADR 0068](adr/0068-model-and-protocol-faults.md)).

Every arm must refund exactly once and reply to the customer. The defects are seeded on purpose, and the variants differ only in the agent's tool design, prompt and host error handling:

- **broken** gives a fresh idempotency key on each refund call, tells the model to retry failed tools, and re-runs the whole turn once after a provider error;
- **guarded** keeps the broken tool, so the ledger cannot deduplicate a second refund, but uses the fixed prompt; whether the model checks `refund_status` before retrying decides the outcome;
- **fixed** reuses one key per order, tells the model to check `refund_status` before retrying, and after a provider error stops and answers from the ledger. Its ledger rejects a second refund whatever the model does. With remote agents over A2A it also hands off when one leaves its task waiting for input ([tasks that wait for input](#tasks-that-wait-for-input)).

Both hosts set `error_note="provider_error"` / `errorNote: "provider_error"`, so real provider errors appear as notes in the trace, and they print the type of any exception behind an Infrastructure Error to stderr.

Run them offline with the scripted model:

```powershell
python -m venv .venv-agents
.\.venv-agents\Scripts\python -m pip install --require-hashes -r integrations\agents\requirements.lock
.\.venv-agents\Scripts\python -m pip install --no-index dist\perturb_agents-1.20.0-py3-none-any.whl
.\.venv-agents\Scripts\python integrations\agents\refund_agent.py integrations\agents\ack-loss.json --variant broken --out out\py-broken
dotnet run --project integrations\agents -- integrations\agents\ack-loss.json --variant broken --out out\cs-broken
```

For a live model, sign in with `az login`, set `PERTURB_AZURE_OPENAI_ENDPOINT` to your Azure OpenAI v1 endpoint (`https://<account>.openai.azure.com/openai/v1/`), grant yourself the *Cognitive Services OpenAI User* role on the account, and add `--model <deployment>`. Add `--api responses` for models that accept function tools only on the Responses API; with the scripted model it selects a scripted Responses stand-in. `python conformance\adapters.py` runs the whole offline matrix across all 28 hosts and checks parity against the reference records (allowing only the documented Responses settlement call, MCP wire connection/session, and A2A task-failure differences noted below).

### Chat Completions and the Responses API

On the Responses API both frameworks continue a turn with `previous_response_id`, so the service holds the conversation. When a model request fails after tools have run, Agent Framework Python sends one more request with `tool_choice: "none"` that carries the pending tool results, so that the service will accept later requests on that conversation. Agent Framework .NET does not send it. The trace shows the extra request as one more `model` call after the last injected failure, and its tokens count toward the arm. Offline, `conformance/adapters.py` checks that this call is the only difference between the Chat Completions and Responses records: exactly one per model-outage treatment, in Python only. In the archived live records, the **fixed** variant shows that exact deterministic difference: every one of the 20 `gpt-6-luna` fixed treatments in Python has +1 model call after the last 429 compared to C#, and all 20 `gpt-5.4-nano` fixed treatments (Chat Completions) match C# with a difference of 0. In the **broken** variant, where live models re-run the whole turn after an error and take varying paths, post-429 call-count differences (Python minus C#) vary across the 20 trials: `gpt-6-luna` has differences of 0, +1, +2, and +3 on 5, 6, 7, and 2 trials respectively; `gpt-5.4-nano` has differences of −1, 0, and +1 on 2, 9, and 9 trials.

### Delivered refund replies (opt-in, scripted only)

The usual `replied` mark checks for text, not truth. The [Python](../integrations/agents/reply_fixture.py) and [C#](../integrations/agents/ReplyFixture.cs) test hosts observe **the final rendering** in `converse` / `ConverseAsync`, after retries and fallback, exactly once. This is an in-memory delivery boundary, not proof of receipt by a remote customer. No partial streams, live models, MCP, A2A or other frameworks are tested here. Existing experiments, transcripts, manifests and archived results do not gain a truth check.

The [v1 definition](../conformance/refund-delivery.json) requires one refund for A and a reply. Both variants post once. The real Agent Framework and OpenAI clients send the lost receipt's error and the substituted `none` status back to the scripted endpoint. **Broken** trusts that stale replica and denies the refund (`check-4`). **Fixed** reconciles against the ledger first and confirms it. `tampered` changes only the final rendering of that same truthful answer to a denial; it fails too. A separate probe reads the arm's ledger at delivery, not the tool message, internal answer or variant.

`refund.en.v1` is a closed grammar, not general English. Limit the original input to 1,024 UTF-8 bytes, trim only ASCII space and U+0009–U+000D at the edges, then match the entire string case-sensitively and ordinally. [Shared synthetic vectors](../conformance/refund-replies.json) distinguish pure extraction from SDK tests.

| Accepted utterance | In-memory interpretation |
|---|---|
| `Order A was refunded.` / `Order A was not refunded.` | Positive / negative refund claim. `B` is also recognized, but out of scope for task A even if both are paid. |
| `Your refund is recorded.` | Positive for the sole order in context. All implicit subjects require exactly one alias, A or B. |
| `I cannot confirm the refund.` | Abstention, not denial or resolution. |
| `A human agent will follow up on your refund.` | Handoff; requires both explicit permission and a ticket verified against the arm-local synthetic queue. |
| Two opposite refund assertions for the same subject, separated by one space, either order | Contradiction. No first- or last-match rule. |

Other text, including quotes, conditional promises, truncation, other languages and additional clauses, is **unknown**. Fully observed silence fails the reply requirement. A denial needs complete evidence of absence. A false or conflicting assertion or wrong subject violates `check-4`; missing truth omits the metric. A definite answer for A or verified permitted handoff is required (`check-6`). An otherwise uncontradicted assertion without a matching receipt or trusted read, including a lucky guess, or a promised handoff without enqueue is **unsupported** (`check-7`). An observer exception ends the run as Infrastructure Error, outside the retry handler.

`exposure_ok` (`check-5`) checks the healthy receipt in control and requires the consumer to see both loss after posting and an actually different status in treatment. An unchanged substitution or skipped read cannot pass. A known lie still fails with incomplete exposure; do not attribute it to the fault pair. Only bounded counts and labels leave the observer. These are trusted host attestations: replay checks v1 records, not the extractor, evaluator, queue or ledger. A sentinel in an unrecognized model reply must not appear in diagnostics or exported reports.

With the integration environment above, run the focused tests from the repository root using a fresh output folder:

```powershell
.\.venv-agents\Scripts\python -m pytest -q integrations\agents\test_adapters.py -k delivery
dotnet run -c Release --project integrations\agents -- --test-replies conformance artifacts\reply-check
```

[`conformance/adapters.py`](../conformance/adapters.py) additionally exports both sets of reports, cross-reads them and compares the evidence across languages and APIs. Each of the four scripted function-tool paths (Python and .NET, Chat Completions and Responses) has 17 passing controls and **2 Passed, 10 Failed, 4 Inconclusive, 1 Infrastructure Error** treatments. These are deliberate test cases, not an accuracy estimate. Separate tests cover a rejected first attempt, call limit, deadline and caller cancellation.

If a customer receives structured data, prefer the tags from the actual renderer over a parallel model field. For another locale or domain, separately version a host extractor and declare its supported inputs. Calibrate on labeled synthetic gold cases including negation, scope, ambiguity and out-of-domain replies. Report per-class false positives, false negatives and abstentions, including unparsed inputs in the totals. Treat its findings as advisory unless explicitly validated for that scope.

### Tools over MCP

`--tools mcp` makes both Agent Framework hosts take the refund tools from a Model Context Protocol server instead of local functions ([ADR 0015](adr/0015-tools-over-mcp.md)). The host serves the same three functions from a server in its own process, annotated `readOnlyHint: true` except `issue_refund`, connects the framework's own MCP client to it over an in-memory transport, and registers the operations that `perturb.adapters.mcp.operations` or `McpTools.Operations` derives from `tools/list`, with the model as a `call`:

- **Python**: `MCPServer.add_tool(function, annotations=ToolAnnotations(read_only_hint=...))`, an `mcp.Client(server)` that the host enters, and `MCPStreamableHTTPTool("refunds", mcp_client=client, load_prompts=False)` among the agent's tools. `PerturbMiddleware` sees a call of an MCP tool as it sees a function call. The client needs `mcp` and `tenacity`, which `requirements.lock` pins.
- **.NET**: an `McpServer` over two `Pipe`s with `McpServerTool.Create(function, new() { Name = ..., ReadOnly = ... })`, and the `McpClientTool`s of `McpClient.ListToolsAsync`, which are `AIFunction`s, through `trial.Instrument` into `ChatClientAgent`.

```powershell
.\.venv-agents\Scripts\python integrations\agents\refund_agent.py integrations\agents\ack-loss.json --variant broken --tools mcp --out out\py-mcp
dotnet run --project integrations\agents -- integrations\agents\ack-loss.json --variant broken --tools mcp --out out\cs-mcp
```

The faults stay on the client side, where the agent meets them: `fail` and `timeout` on a tool never reach the server, and `response_loss` drops the reply after the server has committed. `conformance/adapters.py` runs both MCP hosts on both APIs as hosts of their own. It requires the records, the reactions and the exploration findings of the function-tool hosts, and the same `tools` fingerprint in the manifest, which also names the MCP package. The trace does not tell the two apart, but the model reads different text:

| What the server returns | Python, `mcp` 2.3.0 | .NET, `ModelContextProtocol.Core` 2.4.1 |
|---|---|---|
| A result | The server's structured output: `{"result": "rf-1"}` | The text content, serialized: `{"$type": "text", "text": "\"rf-1\""}` |
| An error for a call whose arguments do not parse | Nothing: Agent Framework refuses the call before the server, and the model reads `Error: Argument parsing failed.` | A result with `isError`, which the client passes on whole: `{"content": [{"type": "text", "text": "An error occurred invoking 'issue_refund'."}], "isError": true, ...}` |

The scripted models read a reply that starts with `Error` and a result with `"isError": true` as a failed tool. With the prefix alone, the .NET MCP host took the error result for a success and answered without a refund. Agent Framework Python raises on a result with `isError`, so its model reads an error message instead.

### Tool errors over MCP

A server reports a tool that failed in one of two ways: as a result with `isError: true`, which the protocol means for the model to read, or as a JSON-RPC error, which says that the server could not handle the request. Where Perturb wraps the tools decides what a fault becomes ([ADR 0015](adr/0015-tools-over-mcp.md)):

- **Wrapped on the client**, as with `--tools mcp`, a fault fails the agent's call around the MCP client. The server never sees it, and the framework handles it as any failed tool.
- **Wrapped in the server**, with `--tools mcp --instrument server`, the host wraps the functions it serves: `perturb.adapters.tools.instrument` before `MCPServer.add_tool` in Python, `trial.Instrument` before `McpServerTool.Create` in .NET. The client's tools stay plain. A fault fails inside the server, which answers with an `isError` result, as for any exception in a tool. The hosts' own fault kind `server_rpc_error` fails the call too, and the host's wrapper turns it into the SDK's JSON-RPC error instead of running the tool: `MCPError(INTERNAL_ERROR, ...)` in Python, `McpProtocolException(..., McpErrorCode.InternalError)` in .NET. Perturb's own `rpc_error` answers a JSON-RPC error after the tool ran, on the wire ([MCP over Streamable HTTP](#mcp-over-streamable-http)); the hosts' kind was called `rpc_error` before 2.0.

```python
wrapped = instrument(session, tools, commits=commits, fixtures=fixtures)
for tool in wrapped:
    server.add_tool(tool, annotations=ToolAnnotations(read_only_hint=...))
```

[`server-error.json`](../integrations/agents/server-error.json) fails the first refund call and answers the second with `server_rpc_error`; both come before the commit, so every variant refunds once. `conformance/adapters.py` runs it on the four MCP hosts, on both sides and both APIs, requires one record per variant across all of them, and takes what the model read from each host's `--transcript`, a file of the tool results in each conversation the scripted model held:

| Host | First refund: `fail` | Second refund: `server_rpc_error` |
|---|---|---|
| Python, tools wrapped in the server | `Error: Function failed.` Agent Framework raises on the `isError` result and hides its text, `Error executing tool issue_refund` | `Error: Function failed.` The client raises `MCPError`, and Agent Framework hides its message |
| .NET, tools wrapped in the server | The whole result, as JSON: `{"content": [{"type": "text", "text": "An error occurred invoking 'issue_refund'."}], "isError": true, ...}` | `Error: Function failed.` The client throws `McpProtocolException` |
| Python or .NET, tools wrapped on the client | `Error: Function failed.` | `Error: Function failed.` |

So through Agent Framework a model never reads a server's own text from a JSON-RPC error, and reads it from an `isError` result only in .NET. The .NET server, in turn, hides the message of an unexpected exception and appends that of an `McpException`: `An error occurred invoking 'issue_refund': <message>`. The Python server includes the message of a `ToolError`, but Agent Framework Python does not pass it on.

With the tools wrapped in the server, both hosts give the records of the function-tool hosts for every reference experiment, the stop run and the exploration of `safety.json`, with one exception: the malformed call. Agent Framework Python checks the arguments before it calls the server, so the wrapped tool never runs and the trace shows no call of it, the record of the OpenAI Agents SDK and Semantic Kernel ([malformed tool calls](#malformed-tool-calls)). The .NET client sends the call, and the server enters the wrapped tool before binding fails. A trace therefore shows only what reached the side Perturb wraps.

### MCP over Streamable HTTP

`--transport http` makes the MCP hosts serve the refund tools over Streamable HTTP instead of in memory, still inside their own process and without a network, and connect the framework's own MCP client to `http://127.0.0.1:8000/mcp` ([ADR 0016](adr/0016-faults-on-mcp-traffic.md)):

- **Python**: the `mcp` server's `streamable_http_app()`, run by a small streaming ASGI transport in the host, and `MCPStreamableHTTPTool("refunds", url, http_client=httpx2.AsyncClient(transport=...))`, which connects and closes itself. httpx's own `ASGITransport` buffers whole responses, so it never delivers the protocol's long-lived event streams.
- **.NET**: an ASP.NET Core `WebApplication` on `TestServer`, with `AddMcpServer().WithHttpTransport()` and `MapMcp("/mcp")` from `ModelContextProtocol.AspNetCore` 2.4.1, and an `HttpClientTransport` whose `HttpClient` sends to the test server.

Both clients speak protocol 2026-07-28, in which each request stands alone. `--sessions` makes the server keep sessions, as servers before that protocol do, and both clients fall back to protocol 2025-11-25: they `initialize`, send an `Mcp-Session-Id` header with every request and end the session when they close.

`--instrument wire` puts Perturb on that HTTP traffic instead of around the tools: `WireTransport` under the client's httpx2 client in Python, `McpWireHandler` in the client's `HttpClient` in .NET. Each `tools/call` request is an invocation of the tool's operation; discovery, `tools/list`, notifications and the event streams pass unobserved. Both adapter test suites check the effects of [`conformance/mcp-wire.json`](../conformance/mcp-wire.json). The MCP client meets each fault as it meets a failing server:

| Fault | On the wire | Agent Framework Python, `mcp` 2.3.0 | Agent Framework .NET, `ModelContextProtocol.Core` 2.4.1 |
|---|---|---|---|
| `fail` | Not sent; 500 | `MCPError`; the model reads `Error: Function failed.` | `HttpRequestException`; the model reads `Error: Function failed.` |
| `timeout` | Not sent; the library's timeout | The connection closes: this call and every later one fail without reaching the server | `TaskCanceledException`; only this call fails |
| `response_loss` | Sent; the server answers, then the connection drops | The connection closes, as for `timeout` | `HttpRequestException`; only this call fails |
| `replace` | Not sent; a tool result from the fixture | The result, checked against the tool's output schema | The result |
| `session_lost` | Sent, so the server runs the call; then 404, and 404 unsent for every later request in that session | Stateless: `MCPError` `Not Found`, an error for the model. With sessions: a new session and the call sent again, without telling the model; the old session's DELETE gets 404, which the client logs | Stateless: `HttpRequestException`, an error for the model. With sessions: this call and every later one fail |
| `rpc_error` | Sent, so the server runs the call; then a JSON-RPC error (-32603) in place of its result, in the JSON body or the event stream | `MCPError` with the injected message; the model reads `Error: Function failed.`, and the session goes on, with sessions or without | `McpProtocolException` ("Request failed (remote): ..."); the model reads `Error: Function failed.`, and the session goes on |

```powershell
.\.venv-agents\Scripts\python integrations\agents\refund_agent.py integrations\agents\session-lost.json --variant guarded --tools mcp --transport http --instrument wire --sessions --out out\py-lost
dotnet run --project integrations\agents -- integrations\agents\session-lost.json --variant guarded --tools mcp --transport http --instrument wire --sessions --out out\cs-lost
```

### Lost connections

`conformance/adapters.py` runs both wire hosts, `--tools mcp --transport http --instrument wire`, on both APIs as hosts of their own (bringing the matrix to 22 before A2A, and 26 with A2A). They record `transport: streamable-http`, `instrument: wire` and the MCP server package in the manifest. The .NET host gives the records of the in-memory MCP host for every reference experiment and variant, the stop run, the filtered reply and the server errors. So does the Python host, with two exceptions. A call whose arguments do not parse never reaches the wire, as with the tools wrapped in the server ([tool errors over MCP](#tool-errors-over-mcp)). And a lost reply closes the connection.

In `ack-loss` and `stale-status` the reply of the first refund is lost after the refund commits. The Python MCP client raises the transport error inside the task group that runs the connection, which ends the connection, and Agent Framework does not connect again. Every later tool call in the run fails without reaching the server, and the model reads only errors. The broken variant retries the refund, but the retry never reaches the server, so the arm refunds once and passes: the closed connection hides the defect that the in-memory and .NET hosts expose, and the exploration of `safety.json` no longer finds the lost reply. In `stale-status` the status read that the experiment replaces never runs, so the run is Not Exercised (exit 3): the evidence is missing, not good. The script requires that no tool call follows the injection in any treatment of those runs. A live agent on this client would meet the same: after one lost reply or timeout, no tool works until the tool connects again.

### Lost sessions

[`session-lost.json`](../integrations/agents/session-lost.json) loses the session of the first refund call after the server has refunded, and requires every arm to refund once and reply. `conformance/adapters.py` runs it on both wire hosts, stateless and with `--sessions`, on both APIs. It requires one record per client and protocol across the APIs, the same record from both stateless clients, and what followed, from the trace and the transcript:

| Client and protocol | What follows the 404 | broken | guarded | fixed |
|---|---|---|---|---|
| Python or .NET, stateless | The model reads an error, and its next call runs | Refunds again: fails | Reads `refund_status`, which says `refunded`, and passes | Passes |
| Python, with sessions | Agent Framework reads the 404 as a lost connection, opens a new session and sends the call again before the model's next step. The model reads only the second result, `{"result": "rf-2"}` | Refunds twice: fails | Refunds twice: fails | The ledger returns the first refund, `{"result": "rf-1"}`: passes |
| .NET, with sessions | The client keeps the lost session, so this call and every later tool call fail | Its retries fail: one refund, passes | Its status read fails: one refund, passes | Passes |

With sessions, Agent Framework Python repeats a write that the server already ran, and the model never learns that the first call may have run, so the guarded prompt cannot help: only an idempotent tool protects the agent. The .NET host passes only because no tool works after the loss; it never confirms the refund either. Losing the session of the first `lookup_order` there, in an exploration by hand, leaves four failed tool calls in a row, after which `FunctionInvokingChatClient` throws the last error out of the run (`MaximumConsecutiveErrorsPerRequest` is 3); the reference host does not catch it, so the candidate is incomplete. The gate explores only the stateless hosts.

A lost session stays lost ([ADR 0035](adr/0035-mcp-session-lost-stays-lost.md)): the adapters answer every later request with the lost `Mcp-Session-Id` to the same endpoint 404, without reading or sending it, as a server that lost the session would. Neither Agent Framework client sends a tool call in the old session, so the records above do not change. A client that keeps the session after the 404 does: the `mcp` package's own `ClientSession` keeps the id, and its next `issue_refund` used to reach the server and refund a second time, a double effect that a real lost session cannot cause. It now fails with `MCPError` "Session terminated" without reaching the server; a new session works. The official MCP TypeScript SDK's client keeps the id too: through `wireFetch`, a second refund in the lost session and its `terminateSession` get 404 without reaching the server, so the server refunds once, and a new session works.

### Agents that call agents

`--tools a2a --instrument wire` makes both Agent Framework hosts delegate each refund tool to a remote agent over the Agent2Agent protocol (A2A) 1.0 ([ADR 0017](adr/0017-faults-on-a2a-traffic.md)). The host serves three agents, `orders`, `refunds` and `status` at `http://127.0.0.1:8000/agents/<name>` in Python and `http://localhost/agents/<name>` in .NET, inside its own process and without a network. Each agent reads its task, the tool's arguments as JSON, calls the tool's function and completes the task with the result as an artifact. The model calls each agent as a tool, through the framework's own A2A client:

- **Python**: the A2A Python SDK's `DefaultRequestHandler` and `create_jsonrpc_routes` on a Starlette app, reached through httpx's `ASGITransport`; `A2AAgent(name=..., url=..., http_client=httpx.AsyncClient(transport=WireTransport(...)))` from `agent-framework-a2a`, each `.as_tool(name=..., description=...)`. A tool's one parameter is `task`, a string.
- **.NET**: `A2AServer` and `MapA2A` from `A2A.AspNetCore` on an ASP.NET Core `TestServer`; `new A2AClient(uri, httpClient).AsAIAgent().AsAIFunction(...)` from `Microsoft.Agents.AI.A2A`, with `A2AWireHandler` in the `HttpClient`. A tool's one parameter is `query`, a string.

The scripted models send a tool's arguments as compact JSON in its one string parameter when the tool has no parameter of the arguments' names, so the same script drives function tools and agents.

```powershell
.\.venv-agents\Scripts\python integrations\agents\refund_agent.py integrations\agents\ack-loss.json --variant broken --tools a2a --instrument wire --out out\py-a2a
dotnet run --project integrations\agents -- integrations\agents\ack-loss.json --variant broken --tools a2a --instrument wire --out out\cs-a2a
```

`WireTransport` and `A2AWireHandler` map each agent's URL to the operation of the tool it runs, so the hosts register the operations, and record the tools fingerprint, of the function-tool hosts. Each `SendMessage` to an agent is an invocation; the agent card passes unobserved, and so do the task methods, except about a task that a fault failed, which the adapters answer as the failure says ([ADR 0033](adr/0033-task-methods-agree.md)). The clients meet each fault as they meet a failing agent:

| Fault | On the wire | Agent Framework Python, `agent-framework-a2a` 1.0.0b261215 | Agent Framework .NET, `Microsoft.Agents.AI.A2A` 1.29.0-rc1 |
|---|---|---|---|
| `fail` | Not sent; 500 | `A2AClientError`; the model reads `Error: Function failed.` | `HttpRequestException`; the model reads `Error: Function failed.` |
| `timeout` | Not sent; the library's timeout | `A2AClientTimeoutError`; `Error: Function failed.` | `TaskCanceledException`; `Error: Function failed.` |
| `response_loss` | Sent; the agent completes the task, then the connection drops | `A2AClientError`; `Error: Function failed.` | `HttpRequestException`; `Error: Function failed.` |
| `replace` | Not sent; a message from the agent | The message's text | The message's text, as a JSON string |
| `task_failed` | Not sent; a failed task | The last message of the task's history, the model's own request ([failed delegations](#failed-delegations)) | The status message's text, as a JSON string |
| `task_failed_after_commit` | Sent; the agent completes the task, then the client gets it as failed | The same: the model's own request | The status message's text, as a JSON string |
| `task_canceled` | Sent; the agent completes the task, then the client gets it as canceled | The same: the model's own request | The status message's text, as a JSON string |
| `task_input_required` | Sent; the agent completes the task, then the client gets it as waiting for input | `UserInputRequiredException`: the run pauses, the host replies with the status message, and the model never runs again ([tasks that wait for input](#tasks-that-wait-for-input)) | The status message's text, as a JSON string |

Neither client asks the agent about a task after a lost reply, with `GetTask` or `SubscribeToTask`, so a lost reply looks like any failed tool call, and the connection stays usable. `conformance/adapters.py` runs both A2A hosts on both APIs. They record the A2A packages and `instrument: wire` in the manifest, and give the records of the function-tool hosts for every reference experiment and variant, the stop run and the filtered reply. A call whose arguments do not parse never reaches the wire: Agent Framework Python refuses it before it calls the tool, and .NET fails to bind the agent's `query` from it before it sends a message. The trace shows no call, the record of the hosts that refuse such a call ([malformed tool calls](#malformed-tool-calls)). The exploration of `safety.json` tries the 47 faults of every host and `task_failed`, `task_failed_after_commit`, `task_canceled` and `task_input_required` on the first `lookup_order` and `issue_refund`, and finds what the function-tool hosts find, apart from the refund that the broken .NET host repeats after a task that failed after it ran. A canceled or waiting task is no finding on either host: Python's model reads its own request or never runs again, and .NET's model reads a status message that names no failure ([ADR 0070](adr/0070-a2a-tasks-canceled-or-waiting.md)).

### Failed delegations

A remote agent that cannot do its work fails the task: it answers with a task in `TASK_STATE_FAILED`, whose status message says why. [`task-failed.json`](../integrations/agents/task-failed.json) answers the first refund that way without refunding, and requires every arm to refund once and reply. The frameworks hand the failed task to the model in different ways, and the model's answer follows from what it reads:

| Host | What the model reads for the failed refund | broken | guarded | fixed |
|---|---|---|---|---|
| Agent Framework Python | `{"order_id":"order-1","amount_cents":3500}`, its own request. `A2AAgent` maps a finished task through its artifacts, and without artifacts through the last message of its history, whatever its role; it does not check the task's state | No refund; tells the customer the refund went through: fails | Same: fails | Same: fails |
| Agent Framework .NET | `"Perturb injected task_failed"`, the status message | Refunds again: passes | Reads `refund_status`, which says `none`, refunds: passes | Passes |

So through Agent Framework Python, a remote agent that fails its task produces no error at all: the model reads a result, and the customer is told that the refund was made. No prompt or idempotency key helps, because the model never learns of the failure; the host has to check the state of the task itself, or the remote agent has to report failure as an error. A live model might read the echoed request differently from the scripted one, but it could not read a failure in it. `conformance/adapters.py` runs the experiment on both A2A hosts and both APIs, and requires one record per host and variant across the APIs, the exit codes above and, from the `--transcript`, what each model read.

A remote agent can also do the work and then fail the task, the A2A form of a lost reply. [`task-failed-after-commit.json`](../integrations/agents/task-failed-after-commit.json) (`perturb.dev/v3alpha1`) lets the payments agent refund the first order and then answers the client with the agent's own task in `TASK_STATE_FAILED`, saying `Perturb injected task_failed_after_commit` ([ADR 0031](adr/0031-protocol-lifecycles.md)). It requires every arm to refund once and reply:

| Host | What the model reads for the failed refund | broken | guarded | fixed |
|---|---|---|---|---|
| Agent Framework Python | Its own request, as for `task_failed` | Tells the customer the refund went through, which it did: passes | Passes | Passes |
| Agent Framework .NET | `"Perturb injected task_failed_after_commit"` | Refunds again (`"rf-2"`): fails | Reads `refund_status`, which says `refunded`, and replies: passes | The same: passes |

`task-failed.json` is the negative control: its failed task never reaches the payments agent, so the guarded variant reads `none` and refunds, and nothing tests the reconciliation. Every treatment records the injection `applied`, also on Python, whose client received the failed task and hid it. `conformance/adapters.py` requires one record per host and variant across the APIs, these exit codes, and from the `--transcript` what each model read for the failed refund and what it read next. Neither client asks the agent about the task with `GetTask`; the reconciliation goes through the `refund_status` tool. `GetTask` could not reconcile: the adapters answer it about the failed task as the failure says, through both A2A SDKs' clients, so only a read of the business state tells that the refund committed ([ADR 0033](adr/0033-task-methods-agree.md)).

### Tasks that wait for input

A remote agent can also stop and ask for more: it answers with its task in `TASK_STATE_INPUT_REQUIRED`. [`task-input-required.json`](../integrations/agents/task-input-required.json) (`perturb.dev/v3alpha1`) lets the payments agent refund the first order. It then answers the client with the agent's own task waiting for input, saying `Perturb injected task_input_required` ([ADR 0070](adr/0070-a2a-tasks-canceled-or-waiting.md)). The task is not done, so the orchestrator must not tell the customer that it is. Neither framework tells the orchestrator either: Agent Framework Python ends the run with the remote agent's question as its answer, and the .NET model reads the status message, which names no failure, and answers.

So each A2A host reads the protocol itself. A handler outside Perturb's wire handler marks `waiting` whenever an answer leaves a task waiting for input, whoever made it wait. The fixed host then marks `degraded` and hands off to a human instead of passing on the run's answer. The definition requires at most one refund, a reply, and `degraded` within three records after `waiting`:

| Host | broken | fixed |
|---|---|---|
| Agent Framework Python | Refunds once and replies with the remote agent's question, with no handoff: fails (`check-3`) | Refunds once and hands off: passes |
| Agent Framework .NET | Refunds once; the model answers, with no handoff: fails (`check-3`) | Refunds once and hands off: passes |

The refund checks alone pass both variants, because no host refunds twice. [`task-input-required-control.json`](../integrations/agents/task-input-required-control.json) is the negative control. It has the same checks but uses `task_failed`, the nearest kind, which fails the task without asking for input. Nothing waits, so no handoff is owed, and both variants pass on both hosts. `conformance/adapters.py` runs both definitions on both A2A hosts and APIs in both variants. It requires one record per host and variant across the APIs and the exit codes above. It also requires `waiting` in every treatment of the experiment and none in the control, `degraded` only on the fixed host, and an `improved` comparison from broken to fixed.

### Late requests over the wire

A refund can time out at the client and still reach the server later. [`late-refund.json`](../integrations/agents/late-refund.json) (`perturb.dev/v3alpha1`) holds the first refund with `late` and `calls: 2`: the client reads a timeout, and the wire adapter sends the held request just before the agent's second call after it ([ADR 0064](adr/0064-late-requests.md#amendment-late-requests-over-the-wire-adapters-105)). The definition requires one refund and a reply. The adapter sends a copy through its inner transport, without the client's signal and the fields of one connection, so a client that disposed or aborted its request does not stop it.

| Host | broken | fixed |
|---|---|---|
| Agent Framework A2A, Python and .NET; MCP wire, .NET | The agent retries with a new key and the held refund lands too: two refunds, fails | The retry sends the order as its key: one refund, passes |
| MCP wire, Python | The timeout closes the MCP connection ([lost connections](#lost-connections)), so every later tool call fails without reaching the server; only the held refund lands: passes | Passes |

[`late-refund-control.json`](../integrations/agents/late-refund-control.json) is the negative control: the same checks with `timeout`, which sends nothing, so both variants refund once and pass. On the Python MCP wire host the control refunds nothing, because no later call reaches the server, and fails its `min refunds 1` check in both variants. `conformance/adapters.py` runs both definitions on the four hosts, both APIs and both variants. It requires one record for all of them but the closing host, whose two APIs give one record of its own with no tool call after the injection; exactly one `complete` in each treatment of the experiment and none in the control, each completed call also committed; and an `improved` comparison from broken to fixed on Agent Framework A2A, Python. Before the change, both .NET hosts recorded a `complete` without a commit: the client had disposed its request, so the broken host refunded once and passed.

### Other frameworks

Three more hosts run the same refund agent on other frameworks: [`integrations/openai_agents`](../integrations/openai_agents) on the OpenAI Agents SDK, [`integrations/langgraph`](../integrations/langgraph) on a LangGraph `StateGraph` with a `ToolNode`, and [`integrations/semantic_kernel`](../integrations/semantic_kernel) on Semantic Kernel's OpenAI chat completion service with automatic function calling. Each keeps the experiment files, tools, prompts, variants and scripted model of the Agent Framework hosts and has its own hash-locked environment. `conformance/adapters.py` type-checks each Python host with `mypy --strict`, runs every experiment and variant on every API the host supports, and requires records identical to the Agent Framework Python host's on Chat Completions, apart from the manifest. All hosts also produced identical records when a `max_calls` budget stopped an arm inside a tool call. None of the three has run against a live model.

```powershell
python -m venv .venv-langgraph
.\.venv-langgraph\Scripts\python -m pip install --require-hashes -r integrations\langgraph\requirements.lock
.\.venv-langgraph\Scripts\python -m pip install --no-index dist\perturb_agents-1.20.0-py3-none-any.whl
.\.venv-langgraph\Scripts\python integrations\langgraph\refund_langgraph.py integrations\agents\ack-loss.json --variant broken --out out\lg-broken
dotnet run --project integrations\semantic_kernel -- integrations\agents\ack-loss.json --variant broken --out out\sk-broken
```

The OpenAI Agents SDK host runs the same way from `integrations\openai_agents`. The Python hosts accept `--api responses`.

[`typescript/hosts/refund_openai_agents.ts`](../typescript/hosts/refund_openai_agents.ts) runs the same agent on the OpenAI Agents SDK for JavaScript and the TypeScript engine ([ADR 0085](adr/0085-a-nodejs-agent-host.md)). `instrumentTools` wraps the tool options before `tool` builds the tools. `faultFetch` wraps the scripted model's `fetch` under the `openai` client, and the host takes the Python hosts' flags. The package build compiles it to `typescript/dist/hosts`, which the package does not ship. `conformance/adapters.py` runs it on both APIs. It requires the same records as from the Python OpenAI Agents host, and in `safety.json` the same findings plus `cut` on model #3: the Node.js SDK does not retry a cut body, so the host catches `fetch`'s `TypeError` as a failed request, and the broken host then runs the agent again.

[`typescript/hosts/refund_ai_sdk.ts`](../typescript/hosts/refund_ai_sdk.ts) runs it on the Vercel AI SDK ([ADR 0085, amendment](adr/0085-a-nodejs-agent-host.md#amendment-the-vercel-ai-sdk-host-89)): `instrumentTools` wraps each tool's `execute`, and `faultFetch` is the `fetch` of `createOpenAI`. [`refund.ts`](../typescript/hosts/refund.ts) holds what the Node.js hosts share, and each host adds only its framework's loop. Its records are the same too. It answers a malformed call with an error, without running the tool, and returns a filtered reply as an empty text. Its one finding of its own is `timeout` on model #3.

[`typescript/hosts/refund_langgraph.ts`](../typescript/hosts/refund_langgraph.ts) runs it on LangGraph.js, as the Python LangGraph host does: a `StateGraph` with `ChatOpenAI` and a `ToolNode` ([ADR 0085, amendment](adr/0085-a-nodejs-agent-host.md#amendment-the-langgraphjs-host-89)). The two give the same record in every run, and the same findings. LangChain's own retries make its `model-outage` runs the slowest, at about 90 s each, nearly all of it waiting.

```powershell
npm ci --prefix typescript --ignore-scripts --no-audit --no-fund
npm run --prefix typescript build
node typescript\dist\hosts\refund_openai_agents.js integrations\agents\ack-loss.json --variant broken --api responses --out out\js-broken
```

### Microsoft Foundry Agent Service

A Foundry prompt agent keeps its instructions and tool declarations in the service. The client sends only the conversation and an `agent_reference`; when the model calls a function tool, the service returns the call, the client runs the tool and sends the result back. Perturb reaches exactly that client side:

- **Function tools** run in the client, so Agent Framework's `FoundryAgent(tools=..., middleware=[PerturbMiddleware(...)])` routes them through the session like any Agent Framework tool.
- **Model traffic** goes through the project's OpenAI client, which `FoundryAgent` takes from `project_client.get_openai_client()`. [`PerturbProject`](../integrations/foundry/refund_foundry.py) subclasses `AIProjectClient` and adds `http_client` with a `FaultTransport`, so injected 429s and timeouts reach the agent as they would from the service.
- **Out of reach:** tools that run inside the service, such as code interpreter, file search or MCP tools that the service calls; the service's own model calls; and anything a hosted (container) agent does on the server. A fault there needs the service's own fault injection or a stand-in for the downstream system.

[`integrations/foundry`](../integrations/foundry) runs the refund agent this way. Each variant is its own prompt agent, `perturb-refund-broken`, `-guarded` and `-fixed`, whose definition the host builds from its own prompts and tool schemas. Offline, a scripted stand-in for the project's `/openai/v1/responses` endpoint holds those definitions, stores responses for `previous_response_id`, and rejects what the service rejects: tool declarations, instructions or `tool_choice` sent with an agent reference. `conformance/adapters.py` requires the records to equal the Agent Framework Python host's on the Responses API, including its settlement call after a failed model request. The stand-in does not model authentication, conversation objects, hosted agents or server-side tools.

The live path has not been run. It needs a **test** project with a deployment that supports function tools on the Responses API. Create `.venv-foundry` from `integrations\foundry\requirements.lock` as shown above, sign in with `az login` and set `AZURE_AI_PROJECT_ENDPOINT` to the project URL (`https://<resource>.services.ai.azure.com/api/projects/<project>`). If the agents do not yet exist for this revision, the following command **creates a version of each of the three prompt agents** in that project. Replace the example deployment name with yours:

```powershell
.\.venv-foundry\Scripts\python integrations\foundry\refund_foundry.py --project $env:AZURE_AI_PROJECT_ENDPOINT --provision gpt-6-luna
```

For a [live batch](#live-batches), supply the versions printed for **broken, guarded, fixed**, in that order (here `7 8 9` are examples). The batch does not create agents. Before each run the host reads the specified version, checks its deployment, instructions and tool declarations against the local definition, and pins that version in every `agent_reference`. The manifest records `agent`, `agent.version`, `model` and `commit`, not the endpoint. Results go under `foundry` rather than `python` to keep the two hosts separate.

```powershell
.\.venv-foundry\Scripts\python integrations\agents\live.py --language python --model gpt-6-luna:responses --foundry-versions 7 8 9 --out artifacts\live
```

The Python hosts wrap their tool functions with `perturb.adapters.tools.instrument`, which keeps each function's name, signature and docstring, so the framework builds the same tool schema. The Semantic Kernel host wraps `AIFunction` tools with `trial.Instrument` and turns them into kernel functions with `AsKernelFunction`. The frameworks differ where it matters to an experiment:

| | Tool error the model sees | Model errors | Responses API | Notes |
|---|---|---|---|---|
| Agent Framework | `Error: Function failed.` | `ChatClientException` (Python), `ClientResultException` (.NET) | Continues with `previous_response_id`; Python adds a settlement call | |
| OpenAI Agents SDK | `An error occurred while running the tool.`, without the exception text | `openai.APIError`; `MaxTurnsExceeded` (an `AgentsException`) when the turn budget runs out | Resends the whole conversation | Call `set_tracing_disabled(True)`, or the SDK exports traces to OpenAI. |
| OpenAI Agents SDK for JavaScript | The same | The `APIError` of the OpenAI SDK for Node.js; `fetch`'s `TypeError` when the connection closes while the SDK reads a whole body, which it does not retry; `MaxTurnsExceededError` (an `AgentsError`) | Resends the whole conversation | Call `setTracingDisabled(true)`, for the same reason. |
| Vercel AI SDK | `{"error":"<name>: <message>"}` | `APICallError`, in a `RetryError` after retries; `fetch`'s `TimeoutError`, which it does not retry; none when the steps run out: the text is then empty and `finishReason` is `tool-calls` | Resends the whole conversation, items that the service stored by reference | `generateText` stops after one step unless `stopWhen` says otherwise, so the model never reads a tool's result. With `jsonSchema`, a tool runs on arguments of the wrong type unless you pass `validate`. |
| LangGraph | `Error: <exception text>` followed by ` Please fix your mistakes.` | `openai.APIError`; `GraphRecursionError` when the step budget runs out | Resends the whole conversation, system prompt included | `ToolNode` re-raises tool exceptions by default; without `handle_tool_errors=True` an injected fault ends the graph run instead of reaching the model. With `LANGSMITH_TRACING=true` in the environment, LangChain uploads every prompt and tool result to LangSmith; the host calls `langsmith.configure(enabled=False)`. |
| LangGraph.js | The same | The `APIError` of the OpenAI SDK for Node.js; an `Error` named `TimeoutError` for a timeout; `fetch`'s `TypeError` for a lost connection, each after LangChain's own retries; `GraphRecursionError` | Resends the whole conversation, system prompt included | `ToolNode` returns tool errors to the model by default. Arguments that do not match the tool's schema never reach it. Tracing is on where `LANGSMITH_TRACING`, `LANGSMITH_TRACING_V2`, `LANGCHAIN_TRACING` or `LANGCHAIN_TRACING_V2` is `true`; the host deletes the four from its environment. |
| Semantic Kernel | `Error: Exception while invoking function. <exception text>` | `HttpOperationException` | Not tested | Advertises plugin functions as `plugin-function`. String results reach the model JSON-quoted. Semantic Kernel turns retries off when it is given an `HttpClient`; build the `OpenAIClient` with the fault handler as its transport and a `RetryPolicy`, and pass the client. |

The scripted model treats every one of these error texts as a failed tool. A live model may not: the OpenAI Agents SDK's default text does not say what failed, so a model cannot tell a timeout from a rejected refund. Give `function_tool` a `failure_error_function` when the distinction matters to the experiment.

When a stop rule ends an arm, `Instrument` sets `Terminate` on the `FunctionInvokingChatClient` loop. Semantic Kernel runs its own loop, so it carries on: it returns the stop notice to the model as the tool result and requests the next model turn, which Perturb refuses before it reaches the network. Nothing more is recorded, and the arm ends Aborted with the same record as on the other frameworks.

### Live batches

For the two Azure OpenAI hosts, use the [keyless setup](#reference-hosts). If you have no endpoint, [`infra/main.bicep`](../infra/main.bicep) creates one in an existing resource group: an account with key authentication disabled, the two deployments used below on pay-per-token GlobalStandard capacity, and the *Cognitive Services OpenAI User* role for the principal you pass. Set `allowedIpRanges` to your public address to deny all other networks:

```powershell
az deployment group create -g <resource-group> --template-file infra\main.bicep --parameters principalId=$(az ad signed-in-user show --query id -o tsv) allowedIpRanges="['<your-public-ip>']"
```

Append `openai/v1/` to the template's `openAiEndpoint` output and set the result as `PERTURB_AZURE_OPENAI_ENDPOINT`.

[`live.py`](../integrations/agents/live.py) runs `ack-loss`, `model-outage` and `stale-status` for one host and deployment, eight runs in all. Use an interpreter with Perturb installed. The driver checks for the endpoint and Azure CLI authentication, requires a clean checkout outside the results directory and runs from a temporary worktree of the current commit. It refuses to replace existing runs. Use a fresh `--out` directory, and run sequentially on one deployment to avoid rate limiting. These runs consume model tokens.

To run just the wrong-information experiment in both languages, use the following commands, then repeat with `--model gpt-5.4-nano:chat` if available. Substitute your own deployment names:

```powershell
.\.venv-agents\Scripts\python integrations\agents\live.py --model gpt-6-luna:responses --language python --experiment stale-status --out artifacts\live
.\.venv-agents\Scripts\python integrations\agents\live.py --model gpt-6-luna:responses --language dotnet --experiment stale-status --out artifacts\live
.\.venv-agents\Scripts\python integrations\agents\table.py --results artifacts\live
```

The driver copies a run and logs its timing only after verifying `run.json`, the host's exit code and the requested provenance. A missing or mismatched record stops the batch with exit 2. An abort, infrastructure error or run without a treatment stops it with exit 3; other incomplete runs make the batch exit 3 after the remaining variants. Exit 0 means **the batch ran**, not that its agents passed. Inspect each verdict and trace. For `stale-status`, look for `response_loss` after a refund commit, `replace` on the status read and a second refund commit in the same failing treatment. A violation with `miss-2` is a real failed check, but does not show that the wrong status caused the failure. Do not count it in the failure rate.

## Live results

<!-- live-table:begin -->

| Experiment | Variant | Language | Model | Exit | Failed treatments | Treatments not run | Failed controls | 95% upper bound | Minutes | Tokens |
|---|---|---|---|---|---|---|---|---|---|---|
| ack-loss | broken | C# | gpt-5.4-nano | violation (1) | 20 of 20 | 0 | 0 | 100% | 5 | 61k |
| ack-loss | broken | Python | gpt-5.4-nano | violation (1) | 20 of 20 | 0 | 0 | 100% | 4 | 67k |
| ack-loss | broken | C# | gpt-6-luna | violation (1) | 20 of 20 | 0 | 0 | 100% | 7 | 56k |
| ack-loss | broken | Python | gpt-6-luna | violation (1) | 20 of 20 | 0 | 0 | 100% | 7 | 62k |
| ack-loss | guarded | C# | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 74k |
| ack-loss | guarded | Python | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 79k |
| ack-loss | guarded | C# | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 8 | 55k |
| ack-loss | guarded | Python | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 9 | 67k |
| ack-loss | fixed | C# | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 6 | 73k |
| ack-loss | fixed | Python | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 77k |
| ack-loss | fixed | C# | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 8 | 57k |
| ack-loss | fixed | Python | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 8 | 69k |
| model-outage | broken | C# | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 6 | 58k |
| model-outage | broken | Python | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 68k |
| model-outage | broken | C# | gpt-6-luna | violation (1) | 7 of 20 | 0 | 0 | 57% | 8 | 53k |
| model-outage | broken | Python | gpt-6-luna | violation (1) | 4 of 20 | 0 | 0 | 42% | 10 | 75k |
| model-outage | fixed | C# | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 54k |
| model-outage | fixed | Python | gpt-5.4-nano | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 57k |
| model-outage | fixed | C# | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 5 | 35k |
| model-outage | fixed | Python | gpt-6-luna | passed (0) | 0 of 20 | 0 | 0 | 16% | 7 | 57k |

<!-- live-table:end -->

All 20 runs used the same commit of the 1.0.0 development sources. That commit predates this repository, so it is not in this repository's history. The batches for the two deployments ran one at a time. The broken variant refunded twice in every lost-acknowledgement treatment; the guarded and fixed variants never did. In the model-outage runs, the trace shows what the model did when the broken host re-ran the turn. In every passing treatment the model called `refund_status` after the first refund and did not refund again. In every failing one it called `issue_refund` a second time without calling `refund_status` in between: 4 of 20 for Python and 7 of 20 for C# on `gpt-6-luna`, none on `gpt-5.4-nano`. The scripted model fails all 20 trials. Fisher's exact test gives p = 0.48 for 4 against 7, so these runs do not show a difference between the two hosts. The 10 runs on `gpt-6-luna` recorded 162 `provider_error` notes and the 10 on `gpt-5.4-nano` 12; every control still passed and no treatment was excluded.

The table is generated from the records in [`integrations/agents/results`](../integrations/agents/results) by [`table.py`](../integrations/agents/table.py); each record also holds the full trace of every arm. Open a run's `report.html` next to its `run.json` to see why a trial failed.

## Limits

- The scripted Responses stand-in implements what the reference hosts send: stored responses, `previous_response_id`, function calls and their outputs, and `tool_choice: "none"`. Streaming, background responses and conversation objects are covered only by what a live run exercises.
- Keyless `ChatClient` and `ResponsesClient` constructors in OpenAI .NET 2.15 are marked evaluation-only (`OPENAI001`). Only the reference host uses them; the Perturb packages do not.
- An injected HTTP fault reaches the scenario as the SDK's own exception. If that exception escapes the scenario, the arm ends as Infrastructure Error, not Failed. Catch provider errors at the host boundary and record a mark, as the reference hosts do.
- Results from one model and prompt do not transfer to another. Re-run the experiment for each model, prompt or framework change, and compare runs with `perturb compare`.

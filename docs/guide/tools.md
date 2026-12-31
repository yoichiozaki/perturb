# Tool adapters

When the agent runs on Microsoft Agent Framework and the openai SDK, you do not wrap each tool by hand. Two adapters cover the [two seams](../adr/0006-adapters.md) where faults matter: tool calls and model HTTP traffic. This page covers tool calls; [model HTTP faults](model-http.md) covers the model, and the [MCP](mcp.md) and [A2A](a2a.md) pages cover tools and agents reached over HTTP.

## Python

```python
import httpx2
import openai
from agent_framework import Agent
from agent_framework.openai import OpenAIChatCompletionClient
from perturb.adapters.agent_framework import PerturbMiddleware
from perturb.adapters.transport import INTERVENTIONS, FaultTransport


async def scenario(session: Session) -> dict[str, int]:
    ledger = Ledger()
    transport = FaultTransport(session, httpx2.AsyncHTTPTransport(), error_note="provider_error")
    sdk = openai.AsyncOpenAI(base_url=endpoint, api_key=token, max_retries=2,
                             http_client=httpx2.AsyncClient(transport=transport))
    agent = Agent(
        OpenAIChatCompletionClient(model, async_client=sdk),
        instructions,
        tools=[lookup_order, issue_refund, refund_status],
        middleware=[PerturbMiddleware(
            session, commits={"issue_refund": lambda: len(ledger.entries)})],
    )
    try:
        response = await agent.run(request)
        if response.text.strip():
            session.mark("replied")
    except openai.APIError:
        session.mark("degraded")
    return {"refunds": ledger.count("order-1")}

result = await run(plan, scenario, target="agent-refund", operations=OPERATIONS,
                   interventions=INTERVENTIONS)
```

### `PerturbMiddleware`

**`PerturbMiddleware(session, commits=..., agent="agent", fixtures=...)`** is an Agent Framework `FunctionMiddleware`. Register every tool the agent calls as an operation; an unregistered tool ends the arm as Infrastructure Error instead of running unobserved. A `write` tool needs a commit probe: a callable, sync or async, that returns the current version of the system of record. The middleware records a commit only when that value changes during the call. An injected fault reaches the model the same way the framework reports any failed tool. A replaced read returns the fault's label as the tool result, unless `fixtures` maps the tool's name to a fixture: a function of the label and the call's arguments that returns the wrong answer in the tool's own shape, such as `lambda label, args: {"order_id": args["order_id"], "status": "none"}`. The middleware passes that value through the tool's result parser, as it would a real return value. Each fixture must name a `read` operation, and a fixture that raises ends the arm as Infrastructure Error.

### `instrument`

**`instrument(session, tools, commits=..., fixtures=..., agent="agent")`** (module `perturb.adapters.tools`) does the same for frameworks that build tools from plain functions, such as the OpenAI Agents SDK (`function_tool`) and LangGraph or LangChain (`ToolNode`, `StructuredTool`). It returns wrapped functions with the original name, signature, type hints and docstring, so the framework builds the same tool schema: wrap first, then hand the result to the framework. Async functions retain async wrappers; synchronous functions retain synchronous wrappers, and must be called from a worker, not the arm's event-loop thread. A tool's operation is its function name. The rules match the middleware, but `instrument` checks them when it is called: an unregistered tool, a missing commit probe, a fixture on anything but a `read` operation, or a non-callable raises, and so ends the arm as Infrastructure Error. An injected fault raises `Injected` from the tool; configure the framework to return tool errors to the model where that is not its default, such as `ToolNode(tools, handle_tool_errors=True)`. A fixture's answer is returned unchanged, because these frameworks serialize the tool result themselves. [`integrations/openai_agents`](../../integrations/openai_agents) and [`integrations/langgraph`](../../integrations/langgraph) are complete hosts.

A synchronous tool normally runs in its caller's worker thread, and so do its
commit probe and its fixture: they can share a resource bound to that thread,
such as a `sqlite3` connection, and a slow one does not hold up the deadline. An
awaitable that the probe or fixture returns is awaited on the arm's event loop.
The probe and fixture of an async tool run on the loop. A `late` write held until
after the caller returns runs its body and each probe in other threads, so they
must not rely on resources bound to the caller's thread.

Calls with invalid arguments are observed even when a fixture is configured: a fail or timeout can be injected, and an invalid call reaching a replacement invokes the tool to raise its own error instead of calling the fixture.

A fixture whose answer would equal the tool's real one, such as a stale status that has not changed yet, raises `perturb.Unchanged()`. In a `perturb.dev/v3alpha1` arm the tool then runs and the `replace` is recorded as ineffective, so the treatment is Not Exercised rather than passed; in `v1` the arm ends as Infrastructure Error ([ADR 0073](../adr/0073-a-replacement-that-changed-nothing.md)). The MCP and A2A wire adapters treat their fixtures the same way and then send the request.

[`integrations/agents/refund_agent.py`](../../integrations/agents/refund_agent.py) is a complete host that uses both adapters with a scripted or live Azure OpenAI model.

For a Microsoft Foundry prompt agent, give `FoundryAgent` the same middleware and a `project_client` whose `get_openai_client` adds an `http_client` over `FaultTransport`; [`integrations/foundry`](../../integrations/foundry) shows the subclass. Only the client side is reachable: the function tools the client runs and its HTTP traffic ([integrations](../integrations.md#microsoft-foundry-agent-service)).

## C#

```csharp
using System.ClientModel.Primitives;
using Microsoft.Agents.AI;
using Microsoft.Extensions.AI;
using OpenAI;
using OpenAI.Chat;
using Perturb.Adapters;
using Perturb.Extensions.AI;

var http = new HttpClient(new FaultHttpHandler(trial, new SocketsHttpHandler(), errorNote: "provider_error"));
IChatClient chat = new ChatClient(model, credential, new OpenAIClientOptions
{
    Endpoint = endpoint,
    Transport = new HttpClientPipelineTransport(http),     // model traffic goes through Perturb
    RetryPolicy = new ClientRetryPolicy(2),
}).AsIChatClient();
var tools = trial.Instrument(
    [
        AIFunctionFactory.Create(LookupOrder, name: "lookup_order"),
        AIFunctionFactory.Create(IssueRefund, name: "issue_refund"),
    ],
    commits: new Dictionary<string, CommitProbe> { ["issue_refund"] = _ => new(ledger.Count) });
AIAgent agent = new ChatClientAgent(chat, instructions, tools: [.. tools]);
```

### `trial.Instrument`

**`trial.Instrument(functions, commits, agent)`** (namespace `Perturb.Extensions.AI`) wraps each `AIFunction` in a `DelegatingAIFunction`. It works anywhere `FunctionInvokingChatClient` runs tools, including Agent Framework's `ChatClientAgent`. The rules match Python: every tool must be registered, a `Write` tool needs a `CommitProbe`, and a replaced read returns the fault's label as a JSON string, the shape `AIFunctionFactory` gives a string result. `FunctionInvokingChatClient` turns tool exceptions into tool errors, so a stop sets `FunctionInvocationContext.Terminate`, and the arm still ends Aborted.

**`trial.Instrument(functions, commits, fixtures, agent)`** does the same, and answers a replaced read of each tool in `fixtures` with its `ToolFixture`: a function of the label and the call's `AIFunctionArguments` that returns the wrong answer in the tool's own shape. The payload is serialized with the tool's own `JsonSerializerOptions`, as a real result is, so in a trimmed or Native AOT app its type must be in the tool's serializer context; a type the tool itself returns always is. As in Python, each fixture must name a `Read` operation, a fixture whose answer would equal the real one throws `UnchangedException`, and a fixture that throws anything else, or a payload the options cannot serialize, ends the arm as Infrastructure Error. `trial.ReadAsync(name, read, replacement)` gives hosts without an adapter the same hook.

### Semantic Kernel

Pass the instrumented functions to a kernel with `kernel.Plugins.AddFromFunctions(name, tools.Select(t => t.AsKernelFunction()))` and use `FunctionChoiceBehavior.Auto()`. Semantic Kernel runs its own function loop, so a stop cannot set `Terminate`; Perturb refuses the next model call instead, and the arm still ends Aborted. Semantic Kernel disables retries when it is given an `HttpClient`, so build an `OpenAIClient` with the `FaultHttpHandler` transport and a `RetryPolicy` and pass that client. [`integrations/semantic_kernel`](../../integrations/semantic_kernel) is a complete host.

[`integrations/agents/RefundAgent.cs`](../../integrations/agents/RefundAgent.cs) is the C# twin of the Python host. Both produce identical records for the scripted model.

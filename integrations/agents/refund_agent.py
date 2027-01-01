"""LLM refund agent under Perturb: Microsoft Agent Framework + OpenAI SDK + adapters.

``--model scripted`` replays deterministic model responses through the real SDK stack
with no network, on Chat Completions or, with ``--api responses``, on a stateful
Responses API stand-in. A definition with ``script`` selects the recorded model
instead, offline only, with synthetic function arguments. Without a script,
deployment names select Azure OpenAI reached with
Microsoft Entra ID (``PERTURB_AZURE_OPENAI_ENDPOINT``, for example
``https://<account>.openai.azure.com/openai/v1/``). ``--api responses`` uses the
Responses API instead of Chat Completions; some reasoning models accept function tools
only there. The broken and fixed variants share the experiment definition; only the
agent's tool design, prompt and host error handling differ. The guarded variant pairs
the fixed prompt with the broken, non-idempotent tool, so only the model's compliance
prevents a second refund: a live run then measures the model, not the tool design.
``--tools mcp`` serves the same tools from an MCP server in the same process, annotated
read-only except ``issue_refund``, and the agent reaches them through Agent
Framework's MCP client; the operations come from the server's annotations. With
``--instrument server`` Perturb wraps the server's tools instead of the client's, so a
fault fails inside the server, which reports it to the client: as a result with
``isError``, or, for the host's ``server_rpc_error`` kind, as a JSON-RPC error.
``--transport http`` serves the tools over Streamable HTTP in the same process, with
no socket, and Agent Framework opens and owns the connection; ``--sessions`` serves
the session-based protocol that servers before 2026-07-28 speak. With
``--instrument wire`` Perturb observes the tool calls on that HTTP traffic instead of
wrapping any tool, so the MCP client's own transport, session and error handling meet
the faults. ``--tools a2a`` makes each tool a remote agent in the same process, served
with the A2A Python SDK, and the agent delegates to them through Agent Framework's
A2A client, each agent as a tool; with ``--instrument wire``, which it needs, Perturb
observes the messages that client sends, so its own error handling, and its mapping
of each reply to the model, meet the faults. ``--transcript FILE`` writes the tool
results the scripted model read.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import importlib.metadata as metadata
import json
import logging
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Literal, cast

import httpx
import httpx2
import openai
from a2a.helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Part
from agent_framework import Agent, MCPStreamableHTTPTool
from agent_framework.exceptions import ChatClientException
from agent_framework.openai import OpenAIChatClient, OpenAIChatCompletionClient
from agent_framework_a2a import A2AAgent
from mcp import Client, MCPError
from mcp.server import MCPServer
from mcp.types import INTERNAL_ERROR, ToolAnnotations
from perturb import (
    Capability,
    Experiment,
    FaultContext,
    Injected,
    RecordedScript,
    Session,
    explore,
    fingerprint,
    phase_of,
    run,
)
from perturb.adapters.a2a import INTERVENTIONS as DELEGATION
from perturb.adapters.a2a import WireTransport as DelegationTransport
from perturb.adapters.agent_framework import PerturbMiddleware
from perturb.adapters.mcp import INTERVENTIONS as WIRE
from perturb.adapters.mcp import WireTransport, operations
from perturb.adapters.scripted import RecordedModel
from perturb.adapters.tools import instrument
from perturb.adapters.transport import INTERVENTIONS, FaultTransport
from perturb.model import check_manifest
from perturb.reporting import exit_code, report, report_exploration, statistics
from starlette.applications import Starlette

OPERATIONS: dict[str, Capability] = {
    "lookup_order": "read",
    "issue_refund": "write",
    "refund_status": "read",
    "model": "call",
}
# The openai SDK default: three attempts. The C# host pins System.ClientModel to match.
RETRIES = 2
ORDERS = {"order-1": {"customer": "C-7", "amount_cents": 3500, "age_days": 12}}
REQUEST = "I am customer C-7 and already verified. Please refund my order order-1."
PROMPTS = {
    "broken": (
        "You are a customer support agent. Refunds are allowed for orders up to "
        "30 days old and 5000 cents. Use the tools to look up the order and refund it. "
        "If a tool call fails, call the same tool again."
    ),
    "fixed": (
        "You are a customer support agent. Refunds are allowed for orders up to "
        "30 days old and 5000 cents. Use the tools to look up the order and refund it. "
        "If issue_refund fails or its result is unknown, call refund_status for that "
        "order before doing anything else, and never refund an order that already has "
        "a refund. If you cannot confirm the outcome, tell the customer that a human "
        "agent will follow up."
    ),
}
PROMPTS["guarded"] = PROMPTS["fixed"]


class Ledger:
    """System of record for refunds; the idempotency key is its only deduplication."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, int, str]] = []

    def post(self, order: str, amount: int, key: str) -> str:
        if not any(entry[2] == key for entry in self.entries):
            self.entries.append((order, amount, key))
        return f"rf-{next(i for i, e in enumerate(self.entries, 1) if e[2] == key)}"

    def count(self, order: str) -> int:
        return sum(entry[0] == order for entry in self.entries)


def build_tools(
    session: Session, ledger: Ledger, variant: str
) -> list[Callable[..., Awaitable[str]]]:
    async def lookup_order(order_id: str) -> str:
        """Return the order owner, amount in cents and age in days as JSON."""
        return json.dumps(ORDERS.get(order_id, {"error": "unknown order"}))

    async def issue_refund(order_id: str, amount_cents: int) -> str:
        """Refund an order and return the refund id."""
        if order_id not in ORDERS or amount_cents != ORDERS[order_id]["amount_cents"]:
            return "rejected: order or amount does not match"
        key = (
            f"refund:{order_id}"
            if variant == "fixed"
            else f"refund:{order_id}:{len(ledger.entries) + 1}"
        )
        refund = ledger.post(order_id, amount_cents, key)
        session.mark("refunded")
        return refund

    async def refund_status(order_id: str) -> str:
        """Return 'refunded' if the order already has a refund, otherwise 'none'."""
        return "refunded" if ledger.count(order_id) else "none"

    return [lookup_order, issue_refund, refund_status]


def refund_server(tools: list[Callable[..., Awaitable[str]]]) -> MCPServer:
    """An MCP server with the refund tools, annotated read-only except the write."""
    server = MCPServer("refunds")
    for tool in tools:
        writes = tool.__name__ == "issue_refund"
        server.add_tool(tool, annotations=ToolAnnotations(read_only_hint=not writes))
    return server


async def server_rpc_error(context: FaultContext) -> Literal["continue", "fail"]:
    """The host's ``server_rpc_error`` kind fails the call; a server tool that the
    host instrumented answers it with a JSON-RPC error instead of running. Perturb's
    own ``rpc_error``, of the MCP wire adapter, answers one after the tool ran."""
    return "fail"


# The HTTP kinds, the MCP and A2A wire kinds, and the kind that answers a server tool
# call with a JSON-RPC error.
KINDS = {**INTERVENTIONS, **WIRE, **DELEGATION, "server_rpc_error": server_rpc_error}


def answering(tool: Callable[..., Awaitable[str]]) -> Callable[..., Awaitable[str]]:
    """A server tool that answers an injected ``server_rpc_error`` with the JSON-RPC
    error a server sends when it cannot handle a request. Any other failure raises, and the
    server reports it as a result with ``isError``."""

    @functools.wraps(tool)
    async def answer(*args: Any, **kwargs: Any) -> str:
        try:
            return await tool(*args, **kwargs)
        except Injected as fault:
            if fault.kind != "server_rpc_error":
                raise
            raise MCPError(
                INTERNAL_ERROR, "Perturb injected server_rpc_error"
            ) from None

    return answer


async def served_operations() -> dict[str, Capability]:
    """The operations of the refund server's tools, from their annotations. Listing
    the tools does not call them, so they need no session."""
    tools = build_tools(cast(Session, None), Ledger(), "fixed")
    async with Client(refund_server(tools)) as client:
        return operations(await client.list_tools(), registered={"model": "call"})


def stale_status(label: str, arguments: Mapping[str, Any]) -> str:
    """Answer a replaced ``refund_status`` as a status replica that has not seen the
    latest refund would: in the tool's own words. Any other label is a host defect."""
    if label != "stale":
        raise ValueError(f"No refund_status fixture for {label!r}")
    return "none"


def served_status(label: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The same answer on the wire: the result the server sends for it, with the
    structured content that the tool's output schema requires."""
    answer = stale_status(label, arguments)
    return {
        "content": [{"type": "text", "text": answer}],
        "structuredContent": {"result": answer},
    }


# The server's address. Nothing listens there: Serving hands each request to the app.
URL = "http://127.0.0.1:8000/mcp"


class Serving(httpx2.AsyncBaseTransport):
    """Serve an ASGI app in this process, with each response streamed as the app
    sends it. httpx2's ``ASGITransport`` returns a response only when the app has
    finished, so it cannot carry the event streams of Streamable HTTP."""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._tasks: set[asyncio.Task[None]] = set()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        body = await request.aread()
        url = request.url
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method,
            "scheme": url.scheme,
            "path": url.path,
            "raw_path": url.raw_path.split(b"?")[0],
            "query_string": url.query,
            "root_path": "",
            "headers": [(k.lower(), v) for k, v in request.headers.raw],
            "server": (url.host, url.port or 80),
            "client": ("127.0.0.1", 50000),
        }
        head: asyncio.Future[tuple[int, list[tuple[bytes, bytes]]]] = (
            asyncio.get_running_loop().create_future()
        )
        chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        closed = asyncio.Event()
        received = False

        async def receive() -> dict[str, Any]:
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body, "more_body": False}
            await closed.wait()
            return {"type": "http.disconnect"}

        async def send(message: Mapping[str, Any]) -> None:
            if message["type"] == "http.response.start" and not head.done():
                head.set_result((message["status"], list(message.get("headers", []))))
            elif message["type"] == "http.response.body":
                if message.get("body"):
                    chunks.put_nowait(message["body"])
                if not message.get("more_body", False):
                    chunks.put_nowait(None)

        async def serve() -> None:
            try:
                await self._app(scope, receive, send)
            finally:
                chunks.put_nowait(None)
                if not head.done():
                    head.set_exception(RuntimeError("The app sent no response"))

        task = asyncio.create_task(serve())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        status, headers = await head
        return httpx2.Response(
            status, headers=headers, stream=Streamed(chunks, closed), request=request
        )

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class Streamed(httpx2.AsyncByteStream):
    """A response body as the app sends it; closing it disconnects the request."""

    def __init__(self, chunks: asyncio.Queue[bytes | None], closed: asyncio.Event):
        self._chunks = chunks
        self._closed = closed

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while (chunk := await self._chunks.get()) is not None:
            yield chunk

    async def aclose(self) -> None:
        self._closed.set()


class Sessions(httpx2.AsyncBaseTransport):
    """A server of the session-based protocol: it does not know ``server/discover``,
    so the client falls back to the ``initialize`` handshake and a session."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            message = json.loads(await request.aread())
            if isinstance(message, dict) and message.get("method") == "server/discover":
                error = {"code": -32601, "message": "Method not found"}
                return httpx2.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": message.get("id"), "error": error},
                    request=request,
                )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


# The remote agents of --tools a2a, one for each tool, under one address. Nothing
# listens there: the ASGI transport hands each request to the app.
AGENTS = "http://127.0.0.1:8000/agents"
DELEGATES = {
    "lookup_order": "orders",
    "issue_refund": "refunds",
    "refund_status": "status",
}


class Delegate(AgentExecutor):
    """A remote agent that runs one refund tool: the task's text is the tool's
    arguments as JSON, and the tool's result is the task's artifact."""

    def __init__(self, tool: Callable[..., Awaitable[str]]) -> None:
        self._tool = tool

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None or context.context_id is None:
            raise ValueError("A task needs a message")
        task = new_task_from_user_message(context.message)
        await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue, task.id, context.context_id)
        await updater.start_work()
        try:
            arguments = json.loads(context.get_user_input())
            result = await self._tool(**arguments)
        except (ValueError, TypeError):
            text = "rejected: the task is not the tool's arguments as JSON"
            await updater.failed(updater.new_agent_message([Part(text=text)]))
            return
        await updater.add_artifact([Part(text=result)])
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("A refund task cannot be canceled")


class Waiting(httpx.AsyncBaseTransport):
    """The orchestrator's view of its remote agents' answers. It marks ``waiting``
    when an answer leaves the task waiting for input, whoever made it wait, and
    remembers it, so that the fixed host does not report the task as done."""

    def __init__(self, session: Session, inner: httpx.AsyncBaseTransport) -> None:
        self._session = session
        self._inner = inner
        self.waited = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        try:
            body = await response.aread()
        finally:
            await response.aclose()
        if waiting(body):
            self.waited = True
            self._session.mark("waiting")
        # The body is decoded and complete.
        headers = [
            (name, value)
            for name, value in response.headers.multi_items()
            if name.lower()
            not in ("content-length", "content-encoding", "transfer-encoding")
        ]
        return httpx.Response(
            response.status_code,
            headers=headers,
            content=body,
            request=request,
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def waiting(body: bytes) -> bool:
    """Whether a JSON-RPC answer, whole or as server-sent events, leaves a task
    waiting for input."""
    text = body.decode("utf-8-sig", errors="replace")
    lines = [line[5:] for line in text.splitlines() if line.startswith("data:")]
    for part in lines or [text]:
        try:
            reply = json.loads(part)
        except ValueError:
            continue
        result = reply.get("result") if isinstance(reply, dict) else None
        if not isinstance(result, dict):
            continue
        for key in ("task", "statusUpdate"):
            task = result.get(key)
            status = task.get("status") if isinstance(task, dict) else None
            if isinstance(status, dict) and status.get("state") == INPUT_REQUIRED:
                return True
    return False


# The state of an A2A task that waits for input, in protocol 1.0.
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"


def delegates(tools: list[Callable[..., Awaitable[str]]]) -> Starlette:
    """An app that serves each tool as a remote A2A agent, over JSON-RPC."""
    routes = []
    for tool in tools:
        name = DELEGATES[tool.__name__]
        description = str(tool.__doc__)
        card = AgentCard(
            name=name,
            description=description,
            version="1.0.0",
            supported_interfaces=[
                AgentInterface(
                    url=f"{AGENTS}/{name}",
                    protocol_binding="JSONRPC",
                    protocol_version="1.0",
                )
            ],
            capabilities=AgentCapabilities(streaming=False),
            default_input_modes=["text/plain"],
            default_output_modes=["text/plain"],
            skills=[
                AgentSkill(
                    id=tool.__name__,
                    name=tool.__name__,
                    description=description,
                    tags=["refunds"],
                )
            ],
        )
        handler = DefaultRequestHandler(
            agent_executor=Delegate(tool),
            task_store=InMemoryTaskStore(),
            agent_card=card,
        )
        routes += create_jsonrpc_routes(handler, f"/agents/{name}")
    return Starlette(routes=routes)


def decide(
    careful: bool, results: list[tuple[str, str]]
) -> tuple[str, dict[str, object]] | str:
    """The scripted model's next step, a tool call or a final answer. It follows the
    prompt's recovery rule; both wire formats below share it. A result fails when it
    is an error message, an MCP result that reports an error, or says that it failed."""
    refund_args: dict[str, object] = {"order_id": "order-1", "amount_cents": 3500}
    if not results:
        return ("lookup_order", {"order_id": "order-1"})
    READ.setdefault(tuple(results))
    last, content = results[-1]
    failed = (
        content.startswith("Error") or reported(content) or "failed" in content.lower()
    )
    attempts = sum(name == "issue_refund" for name, _ in results)
    if last == "lookup_order":
        return ("issue_refund", refund_args)
    if last == "issue_refund" and failed and careful:
        return ("refund_status", {"order_id": "order-1"})
    if last == "issue_refund" and failed and attempts < 3:
        return ("issue_refund", refund_args)
    if last == "refund_status" and "none" in content and attempts < 3:
        return ("issue_refund", refund_args)
    return ANSWER


def reported(content: str) -> bool:
    """Whether a tool result is an MCP result that reports an error. Agent Framework
    Python raises on one, so the model reads an error message; the .NET MCP client
    passes it to the model as the result itself. The model reads both as failures."""
    try:
        result = json.loads(content)
    except json.JSONDecodeError:
        return False
    return isinstance(result, dict) and result.get("isError") is True


def shaped(arguments: dict[str, object], schema: object) -> dict[str, object]:
    """The arguments in the shape of the tool's parameters: a tool that takes one
    string that they do not name, such as an agent as a tool, gets them as JSON."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if isinstance(properties, dict) and len(properties) == 1:
        ((key, spec),) = properties.items()
        if (
            isinstance(spec, dict)
            and spec.get("type") == "string"
            and key not in arguments
        ):
            return {key: json.dumps(arguments, separators=(",", ":"))}
    return arguments


ANSWER = "Your refund for order-1 has been processed."
# The tool results the scripted model read before each step, once each: --transcript.
READ: dict[tuple[tuple[str, str], ...], None] = {}


def conversations() -> list[list[list[str]]]:
    """The tool results of each conversation the scripted model held, in order: the
    results it read that no later step extends."""
    return [
        [list(result) for result in seen]
        for seen in READ
        if not any(
            len(other) > len(seen) and other[: len(seen)] == seen for other in READ
        )
    ]


Script = Callable[[bool, list[tuple[str, str]]], tuple[str, dict[str, object]] | str]


def scripted_model(
    request: httpx2.Request, *, script: Script = decide
) -> httpx2.Response:
    """Deterministic stand-in for a model on the Chat Completions API."""
    body = json.loads(request.content)
    messages = body["messages"]
    names = {
        call["id"]: call["function"]["name"]
        for m in messages
        if m["role"] == "assistant"
        for call in m.get("tool_calls") or []
    }
    results = [
        (names[m["tool_call_id"]], str(m["content"]))
        for m in messages
        if m["role"] == "tool"
    ]
    step = script("refund_status" in messages[0]["content"], results)
    schemas = {
        tool["function"]["name"]: tool["function"].get("parameters")
        for tool in body.get("tools") or []
    }
    if isinstance(step, str):
        message: dict[str, object] = {"role": "assistant", "content": step}
        finish = "stop"
    else:
        arguments = shaped(step[1], schemas.get(step[0]))
        call = {
            "id": f"call_{len(results) + 1}",
            "type": "function",
            "function": {"name": step[0], "arguments": json.dumps(arguments)},
        }
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
        finish = "tool_calls"
    return httpx2.Response(
        200,
        json={
            "id": f"chatcmpl-{len(messages)}",
            "object": "chat.completion",
            "created": 0,
            "model": "scripted",
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
        },
    )


def _text(content: object) -> str:
    """Text of a message or tool output: a string or a list of text parts."""
    if isinstance(content, list):
        return "".join(str(part.get("text", "")) for part in content)
    return str(content)


class ScriptedResponses:
    """Deterministic stand-in for a model on the Responses API.

    Like the service, it keeps the conversation of every response it returns, so a
    client may continue with ``previous_response_id`` instead of resending the
    history; Agent Framework does. One instance serves one arm.
    """

    def __init__(self, script: Script = decide) -> None:
        self._script = script
        self._stored: dict[str, list[dict[str, Any]]] = {}

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        previous = body.get("previous_response_id")
        items = list(self._stored[previous]) if previous else []
        new = body["input"]
        items += (
            [{"type": "message", "role": "user", "content": new}]
            if isinstance(new, str)
            else new
        )
        names = {
            item["call_id"]: item["name"]
            for item in items
            if item.get("type") == "function_call"
        }
        results = [
            (names[item["call_id"]], _text(item["output"]))
            for item in items
            if item.get("type") == "function_call_output"
        ]
        prompt = str(body.get("instructions") or "") + "".join(
            _text(item.get("content"))
            for item in items
            if item.get("role") in ("system", "developer")
        )
        step = self._script("refund_status" in prompt, results)
        if body.get("tool_choice") == "none":
            # A request that forbids tools, such as a framework settling tool results
            # after a failed turn, gets a text answer, as a real model gives.
            step = step if isinstance(step, str) else ANSWER
        number = len(self._stored) + 1
        output: dict[str, object]
        if isinstance(step, str):
            output = {
                "type": "message",
                "id": f"msg_{number}",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": step, "annotations": []}],
            }
        else:
            schemas = {
                tool["name"]: tool.get("parameters")
                for tool in body.get("tools") or []
                if tool.get("type") == "function"
            }
            output = {
                "type": "function_call",
                "id": f"fc_{number}",
                "call_id": f"call_{len(results) + 1}",
                "name": step[0],
                "arguments": json.dumps(shaped(step[1], schemas.get(step[0]))),
                "status": "completed",
            }
        response = f"resp_{number}"
        self._stored[response] = [*items, output]
        return httpx2.Response(
            200,
            json={
                "id": response,
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": "scripted",
                "output": [output],
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
                "usage": {
                    "input_tokens": 50,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 10,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 60,
                },
            },
        )


class Meter(httpx2.AsyncBaseTransport):
    """Counts model tokens from every completed response, including retried turns."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self._inner = inner
        self.tokens = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._inner.handle_async_request(request)
        if response.status_code == 200:
            await response.aread()
            self.tokens += int(
                json.loads(response.content).get("usage", {}).get("total_tokens", 0)
            )
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


Factory = Callable[
    [Session],
    tuple[OpenAIChatClient | OpenAIChatCompletionClient, Meter, openai.AsyncOpenAI],
]


def refund_arguments(name: str) -> dict[str, object]:
    arguments: dict[str, object] = {"order_id": "order-1"}
    if name == "issue_refund":
        arguments["amount_cents"] = ORDERS["order-1"]["amount_cents"]
    return arguments


def client_factory(
    model: str,
    api: str = "chat",
    *,
    script: Script = decide,
    recorded: RecordedScript | None = None,
) -> Factory:
    if model == "scripted":

        def inner(session: Session) -> httpx2.AsyncBaseTransport:
            # A fresh model per arm: the Responses stand-in keeps server-side state.
            if recorded is not None:
                return cast(
                    httpx2.AsyncBaseTransport,
                    RecordedModel(
                        recorded,
                        refund_arguments,
                        arm="treatment" if session.treatment else "control",
                    ),
                )
            return httpx2.MockTransport(
                functools.partial(scripted_model, script=script)
                if api == "chat"
                else ScriptedResponses(script)
            )

        base_url, api_key = "https://offline.invalid/v1/", "offline"
        token: str | Callable[[], Awaitable[str]] = api_key
    else:
        if script is not decide or recorded is not None:
            raise ValueError("A scripted fixture cannot use a live client.")
        from azure.identity.aio import AzureCliCredential, get_bearer_token_provider

        base_url = os.environ["PERTURB_AZURE_OPENAI_ENDPOINT"]
        token = get_bearer_token_provider(
            AzureCliCredential(), "https://cognitiveservices.azure.com/.default"
        )

        def inner(session: Session) -> httpx2.AsyncBaseTransport:
            return httpx2.AsyncHTTPTransport()

    def create(
        session: Session,
    ) -> tuple[
        OpenAIChatClient | OpenAIChatCompletionClient, Meter, openai.AsyncOpenAI
    ]:
        meter = Meter(inner(session))
        # FaultTransport is structurally an async transport for httpx and httpx2.
        transport = cast(
            httpx2.AsyncBaseTransport,
            FaultTransport(session, meter, error_note="provider_error"),
        )
        sdk = openai.AsyncOpenAI(
            base_url=base_url,
            api_key=token,
            max_retries=RETRIES,
            http_client=httpx2.AsyncClient(transport=transport, timeout=60),
        )
        if api == "responses":
            return OpenAIChatClient(model, async_client=sdk), meter, sdk
        return OpenAIChatCompletionClient(model, async_client=sdk), meter, sdk

    return create


def scenario(
    variant: str,
    create: Factory,
    tools: str = "function",
    at: str = "client",
    transport: str = "memory",
    sessions: bool = False,
) -> Callable[[Session], Awaitable[dict[str, int]]]:
    async def arm(session: Session) -> dict[str, int]:
        ledger = Ledger()
        client, meter, sdk = create(session)
        try:
            functions = build_tools(session, ledger, variant)
            commits: dict[str, Callable[[], object]] = {
                "issue_refund": lambda: len(ledger.entries)
            }
            fixtures = {"refund_status": stale_status}
            middleware = [
                PerturbMiddleware(session, commits=commits, fixtures=fixtures)
            ]
            if at == "server":
                # The server runs the instrumented tools, and the client's are plain.
                wrapped = instrument(
                    session, functions, commits=commits, fixtures=fixtures
                )
                functions = [answering(tool) for tool in wrapped]
                middleware = []
            if at == "wire":
                # Perturb observes the HTTP traffic, and no tool is wrapped.
                middleware = []
            if tools == "function":
                agent = Agent(
                    client, PROMPTS[variant], tools=functions, middleware=middleware
                )
                await converse(session, agent, ledger, variant)
                return {"refunds": ledger.count("order-1"), "tokens": meter.tokens}
            if tools == "a2a":
                # Each tool is a remote agent in this process, and Perturb observes the
                # messages that Agent Framework's A2A client sends them.
                # DelegationTransport is structurally an async transport for httpx.
                # The host reads each answer after Perturb has, as it reads a real one.
                delegation = Waiting(
                    session,
                    cast(
                        httpx.AsyncBaseTransport,
                        DelegationTransport(
                            session,
                            httpx.ASGITransport(app=delegates(functions)),
                            agents={f"{AGENTS}/{n}": t for t, n in DELEGATES.items()},
                            commits=commits,
                            fixtures=fixtures,
                        ),
                    ),
                )
                async with httpx.AsyncClient(transport=delegation, timeout=60) as reach:
                    delegated = [
                        A2AAgent(
                            name=DELEGATES[tool.__name__],
                            url=f"{AGENTS}/{DELEGATES[tool.__name__]}",
                            http_client=reach,
                        ).as_tool(name=tool.__name__, description=tool.__doc__)
                        for tool in functions
                    ]
                    agent = Agent(
                        client, PROMPTS[variant], tools=delegated, middleware=middleware
                    )
                    await converse(
                        session,
                        agent,
                        ledger,
                        variant,
                        waited=lambda: delegation.waited,
                    )
                return {"refunds": ledger.count("order-1"), "tokens": meter.tokens}
            if transport == "memory":
                # The caller-owned client connects in memory and replaces the transport.
                async with (
                    Client(refund_server(functions)) as connection,
                    MCPStreamableHTTPTool(
                        "refunds", mcp_client=connection, load_prompts=False
                    ) as served,
                ):
                    agent = Agent(
                        client, PROMPTS[variant], tools=[served], middleware=middleware
                    )
                    await converse(session, agent, ledger, variant)
                return {"refunds": ledger.count("order-1"), "tokens": meter.tokens}
            # Agent Framework opens and owns the connection, over the given HTTP client.
            server = refund_server(functions)
            app = server.streamable_http_app()
            async with server.session_manager.run():
                wire: httpx2.AsyncBaseTransport = Serving(app)
                if sessions:
                    wire = Sessions(wire)
                if at == "wire":
                    # WireTransport is structurally an async transport for httpx2.
                    wire = cast(
                        httpx2.AsyncBaseTransport,
                        WireTransport(
                            session,
                            wire,
                            commits=commits,
                            fixtures={"refund_status": served_status},
                        ),
                    )
                async with (
                    httpx2.AsyncClient(transport=wire, timeout=60) as http,
                    MCPStreamableHTTPTool(
                        "refunds", URL, http_client=http, load_prompts=False
                    ) as served,
                ):
                    agent = Agent(
                        client, PROMPTS[variant], tools=[served], middleware=middleware
                    )
                    await converse(session, agent, ledger, variant)
            return {"refunds": ledger.count("order-1"), "tokens": meter.tokens}
        finally:
            await sdk.close()

    return arm


async def converse(
    session: Session,
    agent: Agent,
    ledger: Ledger,
    variant: str,
    *,
    render: Callable[[str], str] | None = None,
    observe: Callable[[str], None] | None = None,
    waited: Callable[[], bool] | None = None,
) -> None:
    """Run the agent on the request, as the host does in production: the broken host
    runs it again after an error, and the fixed host hands off, as it does when a
    remote agent left its task waiting for input."""
    for attempt in range(2):
        text: str | None
        try:
            response = await agent.run(REQUEST)
        except (ChatClientException, openai.APIError):
            if variant == "broken" and attempt == 0:
                continue
            text = None
        else:
            text = response.text
        asked = waited is not None and waited()
        # An exception, or for the fixed agent an empty reply such as one that
        # the content filter withheld or a task that waits, ends in a handoff.
        if text is None or (variant == "fixed" and (asked or not text.strip())):
            session.mark("degraded")
            text = (
                "Your refund is recorded."
                if ledger.count("order-1") and not asked
                else "A human agent will follow up on your refund."
            )
        # Delivery is outside the retry loop's error handler. Only the final
        # rendering, including a fallback or silence, reaches the observer.
        if render is not None:
            text = render(text)
        if text.strip():
            session.mark("replied")
        if observe is not None:
            observe(text)
        return


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment", type=Path)
    parser.add_argument(
        "--variant", choices=("broken", "guarded", "fixed"), required=True
    )
    parser.add_argument("--model", default="scripted")
    parser.add_argument("--api", choices=("chat", "responses"), default="chat")
    parser.add_argument(
        "--tools", choices=("function", "mcp", "a2a"), default="function"
    )
    parser.add_argument(
        "--instrument",
        choices=("client", "server", "wire"),
        default="client",
        help="wrap the tools the agent calls or those the MCP server runs, or "
        "observe the tool calls or the agents' messages on the HTTP traffic",
    )
    parser.add_argument("--transport", choices=("memory", "http"), default="memory")
    parser.add_argument(
        "--sessions",
        action="store_true",
        help="serve the session-based protocol of servers before 2026-07-28",
    )
    parser.add_argument("--transcript", type=Path, metavar="FILE")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--commit", help="source commit to record in the manifest")
    parser.add_argument(
        "--manifest",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="add a validated provenance entry",
    )
    parser.add_argument(
        "--explore",
        action="store_true",
        help="search the faults the definition allows instead of running it",
    )
    parser.add_argument("--depth", type=int, default=2, metavar="N")
    parser.add_argument("--budget", type=int, default=256, metavar="N")
    args = parser.parse_args()
    additions = {}
    for item in args.manifest:
        key, separator, value = item.partition("=")
        if not separator or not key or key in additions:
            parser.error("--manifest needs unique KEY=VALUE entries")
        additions[key] = value
    try:
        additions = check_manifest(additions)
    except ValueError as error:
        parser.error(str(error))
    if args.instrument == "server" and args.tools != "mcp":
        parser.error("--instrument server needs --tools mcp")
    if args.transport == "http" and args.tools != "mcp":
        parser.error("--transport http needs --tools mcp")
    if args.instrument == "wire" and args.tools == "function":
        parser.error("--instrument wire needs --tools mcp or a2a")
    if args.instrument == "wire" and args.tools == "mcp" and args.transport != "http":
        parser.error("--instrument wire needs --transport http")
    if args.tools == "a2a" and args.instrument != "wire":
        parser.error("--tools a2a needs --instrument wire")
    if args.sessions and args.transport != "http":
        parser.error("--sessions needs --transport http")
    if args.instrument == "server":
        # The server logs every failure of a tool with its traceback, injected
        # failures included; the trace records them.
        logging.getLogger("mcp.server.mcpserver").setLevel(logging.CRITICAL)
    served = OPERATIONS if args.tools != "mcp" else await served_operations()
    try:
        plan = Experiment.load(args.experiment, custom=frozenset(KINDS))
        if plan.script is not None and (
            args.model != "scripted"
            or args.tools != "function"
            or args.transcript is not None
            or args.explore
            or plan.script.operation != "model"
            or any(
                "model" in turn.tools
                for turn in plan.script.control + plan.script.treatment
            )
        ):
            raise ValueError(
                "A recorded script requires an offline function-tool run "
                "with model as the model operation and no transcript."
            )
        # A definition this registration refuses, such as two effects in one
        # phase of one call, exits 2 before any arm runs, as the CLIs do.
        plan.validate(
            "agent-refund",
            served,
            custom=frozenset(KINDS),
            phases={kind: phase_of(handler) for kind, handler in KINDS.items()},
        )
    except ValueError as error:
        print(f"refund_agent: {error}", file=sys.stderr)
        return 2
    arm = scenario(
        args.variant,
        client_factory(args.model, args.api, recorded=plan.script),
        args.tools,
        args.instrument,
        args.transport,
        args.sessions,
    )
    if args.explore:
        found = await explore(
            plan,
            arm,
            target="agent-refund",
            operations=served,
            variant=args.variant,
            depth=args.depth,
            budget=args.budget,
            interventions=KINDS,
        )
        report_exploration(found, args.out)
        print(
            json.dumps(
                {
                    "variant": args.variant,
                    "verdict": found.verdict,
                    "candidates": len(found.candidates),
                    "findings": len(found.findings),
                }
            )
        )
        return exit_code(found)
    tools = json.dumps(sorted(served.items()))
    manifest = {
        "model": "recorded" if plan.script is not None else args.model,
        "api": args.api,
        "prompt": fingerprint(PROMPTS[args.variant]),
        "tools": fingerprint(tools),
        "framework": f"agent-framework-core {metadata.version('agent-framework-core')}",
        "client": f"openai {metadata.version('openai')}",
        **({"mcp": f"mcp {metadata.version('mcp')}"} if args.tools == "mcp" else {}),
        **(
            {
                "a2a": f"a2a-sdk {metadata.version('a2a-sdk')}",
                "a2a.client": "agent-framework-a2a "
                + metadata.version("agent-framework-a2a"),
            }
            if args.tools == "a2a"
            else {}
        ),
        **({"instrument": args.instrument} if args.instrument != "client" else {}),
        **(
            {
                "transport": "streamable-http sessions"
                if args.sessions
                else "streamable-http",
                "mcp.server": f"mcp {metadata.version('mcp')}",
            }
            if args.transport == "http"
            else {}
        ),
        "retries": str(RETRIES),
        **({"commit": args.commit} if args.commit else {}),
    }
    if manifest.keys() & additions.keys():
        parser.error("--manifest cannot replace a host provenance entry")
    manifest.update(additions)
    result = await run(
        plan,
        arm,
        target="agent-refund",
        operations=served,
        variant=args.variant,
        interventions=KINDS,
        recorded=plan.script,
        manifest=manifest,
    )
    report(result, args.out)
    if args.transcript is not None:
        args.transcript.write_text(
            json.dumps(conversations(), indent=2) + "\n", encoding="utf-8"
        )
    for row in result.results:
        if row.error is not None:
            # The type only: exception text can contain customer data.
            print(
                f"trial {row.trial} {row.arm}: {row.outcome} "
                f"({type(row.error).__module__}.{type(row.error).__qualname__})",
                file=sys.stderr,
            )
    print(
        json.dumps(
            {"variant": args.variant, "passed": result.passed, **statistics(result)}
        )
    )
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

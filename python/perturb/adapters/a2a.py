"""Faults on the traffic of an Agent2Agent (A2A) client that delegates tasks to
remote agents over JSON-RPC.

An agent that calls another agent sends it a message, and the remote agent answers
with a message or with a task that it runs to an end state. :class:`WireTransport`
wraps the HTTP transport of an A2A client, such as Agent Framework's ``A2AAgent``,
and turns every message that the client sends to a remote agent the host names into
an invocation of that agent's operation, so the client's own error handling, and
the framework's mapping of the reply to the model, meet the faults. It is the
Python counterpart of the C# ``A2AWireHandler`` and needs no A2A package: it reads
the JSON-RPC binding of A2A protocol 1.0.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import re
import uuid
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Generic, Literal, Protocol, TypeVar, cast
from urllib.parse import quote, urlsplit

from ..engine import (
    ExperimentStopped,
    FaultContext,
    Injected,
    Intervention,
    Receipt,
    Session,
)
from ..model import Capability, label

# The adapters do not depend on each other, so these repeat those of the tool, HTTP
# and MCP adapters.
Probe = Callable[[], object]
Fixture = Callable[[str, Mapping[str, Any]], object]

Req = TypeVar("Req")
Resp = TypeVar("Resp")
RequestT = TypeVar("RequestT", contravariant=True)
ResponseT = TypeVar("ResponseT", covariant=True)


class _AsyncTransport(Protocol[RequestT, ResponseT]):
    async def handle_async_request(self, request: RequestT) -> ResponseT: ...

    async def aclose(self) -> None: ...


def _library(request: object) -> Any:
    # The request type belongs to the client library (httpx or httpx2), even
    # when the inner transport is a wrapper defined elsewhere.
    return importlib.import_module(type(request).__module__.partition(".")[0])


async def _observe(session: Session, probe: Probe) -> object:
    try:
        value = probe()
        if inspect.isawaitable(value):
            return await value
        return value
    except (asyncio.CancelledError, ExperimentStopped):
        raise
    except Exception as exc:
        raise session._fail(exc) from None


async def _changed(session: Session, probe: Probe, before: object) -> bool:
    after = await _observe(session, probe)
    try:
        return bool(after != before)
    except Exception as exc:
        raise session._fail(exc) from None


# The methods that send a remote agent a message, in protocol 1.0 and 0.3.
_SENDS = frozenset({"SendMessage", "SendStreamingMessage"})
_LEGACY = frozenset({"message/send", "message/stream"})
_FAILED = "Perturb injected task_failed"


# The message in flight in this async context, which the task_failed handler checks.
class _Call:
    __slots__ = ("operation",)

    def __init__(self, operation: str) -> None:
        self.operation = operation


_CALLING: ContextVar[_Call | None] = ContextVar("perturb_a2a_call", default=None)


async def _fail_task(context: FaultContext) -> Literal["continue", "fail"]:
    call = _CALLING.get()
    if call is None or call.operation != context.fault.operation:
        raise RuntimeError(
            "Fault kind 'task_failed' acts on a message to a remote A2A agent, so "
            f"{context.fault.operation!r} must be the operation of an agent that a "
            "WireTransport observes"
        )
    return "fail"


INTERVENTIONS: Mapping[str, Intervention] = {"task_failed": _fail_task}
"""Pass to ``run(interventions=...)``, with any others, to enable ``task_failed``."""

_OFFERS = frozenset(INTERVENTIONS)


_PCT = re.compile(r"%[0-9a-fA-F]{2}")


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 section 5.2.4 dot-segment removal, matching httpx and .NET Uri."""
    inp = path
    out: list[str] = []
    while inp:
        if inp.startswith("../"):
            inp = inp[3:]
        elif inp.startswith("./"):
            inp = inp[2:]
        elif inp.startswith("/./"):
            inp = "/" + inp[3:]
        elif inp == "/.":
            inp = "/"
        elif inp.startswith("/../"):
            inp = "/" + inp[4:]
            if out:
                out.pop()
        elif inp == "/..":
            inp = "/"
            if out:
                out.pop()
        elif inp in (".", ".."):
            inp = ""
        else:
            if inp.startswith("/"):
                end = inp.find("/", 1)
            else:
                end = inp.find("/")
            if end == -1:
                out.append(inp)
                inp = ""
            else:
                out.append(inp[:end])
                inp = inp[end:]
    return "".join(out)


def _endpoint(url: str) -> tuple[str, str, int, str]:
    """An endpoint as the scheme, host, port and canonical path, without a trailing slash."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(
            f"An A2A agent needs an absolute http or https URL, not {url!r}"
        )
    port = (443 if scheme == "https" else 80) if parts.port is None else parts.port
    normalized = _remove_dot_segments(parts.path)
    encoded = quote(normalized, safe="/:@!$&'()*+,;=-._~%")
    canonical = _PCT.sub(lambda m: m.group(0).upper(), encoded).rstrip("/")
    return scheme, parts.hostname.lower(), port, canonical


def _try_endpoint(url: str) -> tuple[str, str, int, str] | None:
    try:
        return _endpoint(url)
    except ValueError:
        return None


class WireTransport(Generic[Req, Resp]):
    """Wrap the async httpx-compatible transport of an A2A client; every message it
    sends to one of ``agents`` becomes an invocation of that agent's operation.

    ``agents`` maps the URL of each remote agent's JSON-RPC endpoint, as its agent
    card states it, to the operation that a message to it invokes; the scheme, host,
    port and path must match, apart from a trailing slash. Each operation must be
    registered, a ``write`` needs a commit probe, and fixtures answer only reads. A
    message is a ``SendMessage`` or ``SendStreamingMessage`` request of protocol 1.0.
    A message of protocol 0.3, or a JSON-RPC batch with a message, to one of the
    agents ends the arm as Infrastructure Error. Every other request, response and
    stream passes unobserved, including the agent card and the task methods. A
    message's response, including the whole event stream of a streaming message, is
    read before it is returned, so a write's commit probe runs after the remote agent
    has answered.

    Faults act on the HTTP exchange, so the client's own error handling runs.
    ``fail``, and any custom kind that fails, does not send the message and answers
    500, as a failing agent or gateway does. ``timeout`` does not send it and raises
    the library's ``ReadTimeout``. ``response_loss`` sends it and, after the write
    commits, raises the library's ``RemoteProtocolError``, as when the connection
    drops before the response. ``delay`` waits and then sends it. ``replace`` does
    not send it and answers with a message from the agent: a fixture's answer that is
    a mapping is the JSON-RPC result itself, ``{"message": ...}`` or
    ``{"task": ...}``; any other answer, or the fault's label without a fixture, is
    the single text part of the agent's message, a string as it is and other values
    as compact JSON. ``task_failed``, enabled by :data:`INTERVENTIONS`, does not send
    the message and answers that the agent failed the task: a task in
    ``TASK_STATE_FAILED`` whose status message says ``Perturb injected task_failed``
    and whose history holds the message, as the A2A Python SDK's server reports a
    failed task. A streaming message gets the answer as a stream of one event.
    """

    def __init__(
        self,
        session: Session,
        inner: _AsyncTransport[Req, Resp],
        *,
        agents: Mapping[str, str],
        commits: Mapping[str, Probe] | None = None,
        fixtures: Mapping[str, Fixture] | None = None,
        agent: str = "agent",
    ):
        commits = dict(commits or {})
        fixtures = dict(fixtures or {})
        if not agents:
            raise ValueError("Name at least one A2A agent and its operation")
        endpoints: dict[tuple[str, str, int, str], str] = {}
        for url, operation in agents.items():
            endpoint = _endpoint(url)
            if endpoint in endpoints:
                raise ValueError(f"A2A agent {url!r} is named twice")
            if operation not in session.operations:
                raise ValueError(
                    f"A2A agent {url!r} invokes {operation!r}, which is not registered"
                )
            endpoints[endpoint] = operation
        missing = sorted(
            {
                name
                for name in endpoints.values()
                if session.operations[name] == "write" and name not in commits
            }
        )
        if missing:
            raise ValueError(f"Provide a commit probe for {', '.join(missing)}")
        for name in sorted(fixtures):
            kind = session.operations.get(name)
            if kind != "read":
                state = "is not registered" if kind is None else f"is a {kind}"
                raise ValueError(f"A fixture needs a read operation; {name!r} {state}")
        self._session = session
        self._inner = inner
        self._endpoints = endpoints
        self._commits = commits
        self._fixtures = fixtures
        self._agent = label(agent)

    async def handle_async_request(self, request: Req) -> Resp:
        real: Any = request
        endpoint = _try_endpoint(str(real.url))
        name = None if endpoint is None else self._endpoints.get(endpoint)
        message = None if name is None else await _message(real)
        if name is None or message is None:
            return await self._inner.handle_async_request(request)
        if message == "batch":
            raise self._session._fail(
                ValueError(
                    "A JSON-RPC batch that sends an A2A message is not supported"
                )
            )
        if message == "legacy":
            raise self._session._fail(
                ValueError(
                    "A2A protocol 0.3 is not supported; send messages with protocol "
                    "1.0's SendMessage or SendStreamingMessage"
                )
            )
        rpc_id, method, sent = message
        token = _CALLING.set(_Call(name))
        try:
            return await self._dispatch(request, rpc_id, method, name, sent)
        except Injected as fault:
            lib = _library(request)
            if fault.kind == "timeout":
                raise lib.ReadTimeout(
                    "Perturb injected a read timeout", request=request
                ) from None
            if fault.kind == "response_loss":
                raise lib.RemoteProtocolError(
                    "Perturb injected response_loss: the connection closed "
                    "before the response",
                    request=request,
                ) from None
            if fault.kind == "task_failed":
                return cast(Resp, _reply(real, rpc_id, method, _failed(sent)))
            return cast(
                Resp,
                lib.Response(
                    500, text=f"Perturb injected {fault.kind}", request=request
                ),
            )
        finally:
            _CALLING.reset(token)

    async def _dispatch(
        self,
        request: Req,
        rpc_id: object,
        method: str,
        name: str,
        message: dict[str, Any],
    ) -> Resp:
        session, agent = self._session, self._agent
        capability: Capability = session.operations[name]

        async def send() -> Resp:
            return await _whole(
                request, await self._inner.handle_async_request(request)
            )

        if capability == "write":
            probe = self._commits[name]

            async def write() -> Receipt[Resp]:
                before = await _observe(session, probe)
                response = await send()
                try:
                    committed = await _changed(session, probe, before)
                except BaseException:
                    await cast(Any, response).aclose()
                    raise
                return Receipt(response, committed)

            receipt = await session._dispatch(
                name, agent, write, "write", offers=_OFFERS
            )
            return receipt.value
        if capability == "read":
            fixture = self._fixtures.get(name)

            def replacement(fault: str) -> Resp:
                answer = fault if fixture is None else fixture(fault, message)
                return cast(
                    Resp, _reply(request, rpc_id, method, _answer(message, answer))
                )

            return cast(
                Resp,
                await session._dispatch(
                    name, agent, send, "read", replacement, offers=_OFFERS
                ),
            )
        return await session._dispatch(name, agent, send, "call", offers=_OFFERS)

    async def __aenter__(self) -> WireTransport[Req, Resp]:
        enter = getattr(self._inner, "__aenter__", None)
        if enter is not None:
            await enter()
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None = None,
        value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        leave = getattr(self._inner, "__aexit__", None)
        if leave is not None:
            await leave(kind, value, traceback)
        else:
            await self._inner.aclose()

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _message(
    request: Any,
) -> tuple[object, str, dict[str, Any]] | Literal["batch", "legacy"] | None:
    """The id, method and A2A message of a request that sends one, or None."""
    if getattr(request, "method", None) != "POST":
        return None
    try:
        body = json.loads(await request.aread())
    except ValueError:
        return None
    if isinstance(body, list):
        sends = any(
            isinstance(m, Mapping) and m.get("method") in _SENDS | _LEGACY for m in body
        )
        return "batch" if sends else None
    if not isinstance(body, Mapping):
        return None
    method = body.get("method")
    if method in _LEGACY:
        return "legacy"
    if method not in _SENDS or "id" not in body:
        return None
    params = body.get("params")
    message = params.get("message") if isinstance(params, Mapping) else None
    return body["id"], method, dict(message) if isinstance(message, Mapping) else {}


async def _whole(request: object, response: Resp) -> Resp:
    """The response, read whole and readable again by the client."""
    real: Any = response
    try:
        body = await real.aread()
    finally:
        await real.aclose()
    # The body is decoded and complete.
    headers = [
        (name, value)
        for name, value in real.headers.multi_items()
        if name.lower()
        not in ("content-length", "content-encoding", "transfer-encoding")
    ]
    return cast(
        Resp,
        _library(request).Response(
            real.status_code,
            headers=headers,
            content=body,
            request=request,
            extensions=real.extensions,
        ),
    )


def _answer(message: Mapping[str, Any], answer: object) -> dict[str, Any]:
    """The result of a replaced message: a mapping as it is, anything else as the
    text of the agent's message."""
    if isinstance(answer, Mapping):
        return dict(answer)
    text = (
        answer if isinstance(answer, str) else json.dumps(answer, separators=(",", ":"))
    )
    reply: dict[str, Any] = {
        "messageId": uuid.uuid4().hex,
        "role": "ROLE_AGENT",
        "parts": [{"text": text}],
    }
    context = message.get("contextId")
    if isinstance(context, str):
        reply["contextId"] = context
    return {"message": reply}


def _failed(message: Mapping[str, Any]) -> dict[str, Any]:
    """The result of a task that the agent failed: the message's task, or a new one,
    with the message in its history."""
    task = message.get("taskId")
    task = task if isinstance(task, str) and task else uuid.uuid4().hex
    context = message.get("contextId")
    context = context if isinstance(context, str) and context else uuid.uuid4().hex
    status = {
        "messageId": uuid.uuid4().hex,
        "contextId": context,
        "taskId": task,
        "role": "ROLE_AGENT",
        "parts": [{"text": _FAILED}],
    }
    return {
        "task": {
            "id": task,
            "contextId": context,
            "status": {"state": "TASK_STATE_FAILED", "message": status},
            "history": [{**message, "contextId": context, "taskId": task}],
        }
    }


def _reply(request: Any, rpc_id: object, method: str, result: object) -> Any:
    """A JSON-RPC response with ``result``: a stream of one event for a streaming
    message."""
    envelope = {"jsonrpc": "2.0", "id": rpc_id, "result": result}
    lib = _library(request)
    if method == "SendStreamingMessage":
        event = json.dumps(envelope, separators=(",", ":")).encode()
        return lib.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"data: " + event + b"\n\n",
            request=request,
        )
    return lib.Response(200, json=envelope, request=request)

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
import math
import re
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Generic, Literal, Protocol, TypeVar, cast
from urllib.parse import quote, urlsplit

from ..engine import (
    ExperimentStopped,
    FaultContext,
    Injected,
    Intervention,
    Port,
    Receipt,
    Session,
    phased,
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


async def _observe(port: Port, probe: Probe) -> object:
    try:
        value = probe()
        if inspect.isawaitable(value):
            return await value
        return value
    except (asyncio.CancelledError, ExperimentStopped):
        raise
    except Exception as exc:
        raise port.defect(exc) from None


async def _changed(port: Port, probe: Probe, before: object) -> bool:
    after = await _observe(port, probe)
    try:
        return bool(after != before)
    except Exception as exc:
        raise port.defect(exc) from None


# The methods that send a remote agent a message, in protocol 1.0 and 0.3.
_SENDS = frozenset({"SendMessage", "SendStreamingMessage"})
_LEGACY = frozenset({"message/send", "message/stream"})
_TASK_FAILED = "task_failed"
_AFTER_COMMIT = "task_failed_after_commit"


# The message in flight in this async context. The task_failed handlers check it;
# task_failed_after_commit marks it with the injection's attempt and rule, and the
# transport answers it after the remote agent has.
class _Call:
    __slots__ = ("after", "operation", "sent")

    def __init__(self, operation: str) -> None:
        self.operation = operation
        self.after: tuple[int, int] | None = None
        self.sent = False


_CALLING: ContextVar[_Call | None] = ContextVar("perturb_a2a_call", default=None)


def _flight(context: FaultContext, kind: str) -> _Call:
    call = _CALLING.get()
    if call is None or call.operation != context.fault.operation:
        raise RuntimeError(
            f"Fault kind {kind!r} acts on a message to a remote A2A agent, so "
            f"{context.fault.operation!r} must be the operation of an agent that a "
            "WireTransport observes"
        )
    return call


async def _fail_task(context: FaultContext) -> Literal["continue", "fail"]:
    _flight(context, _TASK_FAILED)
    return "fail"


async def _fail_after_commit(context: FaultContext) -> Literal["continue", "fail"]:
    _flight(context, _AFTER_COMMIT).after = (context.attempt, context.rule)
    return "continue"


INTERVENTIONS: Mapping[str, Intervention] = {
    _TASK_FAILED: _fail_task,
    _AFTER_COMMIT: phased("response", _fail_after_commit),
}
"""Pass to ``run(interventions=...)``, with any others, to enable ``task_failed``
and ``task_failed_after_commit``."""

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
    A message of protocol 0.3, a JSON-RPC batch with a message, or a message request
    that both SDKs could not write back in an answer (a lone surrogate, an integer of
    more than 4300 digits or a number beyond a double) to one of the agents ends the
    arm as Infrastructure Error. A request nested more than 64 arrays and objects
    deep is not read. Every other request, response and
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
    failed task. ``task_failed_after_commit``, also enabled by :data:`INTERVENTIONS`,
    acts in the response phase: it sends the message, so the remote agent runs it
    and a write commits, and then answers in the same shape that the agent failed
    the task, with the task and context ids of the agent's own answer, saying
    ``Perturb injected task_failed_after_commit``. It is applied only when the agent
    answered with a JSON-RPC result, every event of a stream being one, nested at
    most 64 arrays and objects deep; an id in it that is not a non-empty string of
    Unicode text is skipped. It is ineffective, and the agent's answer reaches the
    client unchanged, when the message was not sent, the agent answered anything
    else, or a later rule or the exchange ended the call. A streaming message gets
    either failed task as a stream of one event.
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
        self._port = Port(session)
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
            raise self._port.defect(
                ValueError(
                    "A JSON-RPC batch that sends an A2A message is not supported"
                )
            )
        if message == "legacy":
            raise self._port.defect(
                ValueError(
                    "A2A protocol 0.3 is not supported; send messages with protocol "
                    "1.0's SendMessage or SendStreamingMessage"
                )
            )
        if message == "unwritable":
            raise self._port.defect(
                ValueError(
                    "An A2A message request must hold only Unicode text, integers "
                    "of at most 4300 digits and finite numbers, which both SDKs "
                    "can write back; this one does not"
                )
            )
        rpc_id, method, sent = message
        flight = _Call(name)
        token = _CALLING.set(flight)
        try:
            try:
                response = await self._dispatch(
                    request, rpc_id, method, name, sent, flight
                )
            except Exception:
                # A later rule or the exchange ended the call before the failed
                # task. A stop or a cancellation leaves it unknown.
                if flight.after is not None:
                    self._session.expose(*flight.after, False)
                raise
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
            if fault.kind == _TASK_FAILED:
                return cast(
                    Resp, _reply(real, rpc_id, method, _failed(sent, _TASK_FAILED))
                )
            return cast(
                Resp,
                lib.Response(
                    500, text=f"Perturb injected {fault.kind}", request=request
                ),
            )
        finally:
            _CALLING.reset(token)
        if flight.after is None:
            return response
        ids = _remote(response) if flight.sent else None
        if ids is None:
            self._session.expose(*flight.after, False)
            return response
        failed = _reply(real, rpc_id, method, _failed(sent, _AFTER_COMMIT, *ids))
        self._session.expose(*flight.after, True)
        return cast(Resp, failed)

    async def _dispatch(
        self,
        request: Req,
        rpc_id: object,
        method: str,
        name: str,
        message: dict[str, Any],
        flight: _Call,
    ) -> Resp:
        port, agent = self._port, self._agent
        capability: Capability = port.operations[name]

        async def send() -> Resp:
            response = await _whole(
                request, await self._inner.handle_async_request(request)
            )
            flight.sent = True
            return response

        if capability == "write":
            probe = self._commits[name]

            async def write() -> Receipt[Resp]:
                before = await _observe(port, probe)
                response = await send()
                try:
                    committed = await _changed(port, probe, before)
                except BaseException:
                    await cast(Any, response).aclose()
                    raise
                return Receipt(response, committed)

            return await port.write(name, write, agent=agent, offers=_OFFERS)
        if capability == "read":
            fixture = self._fixtures.get(name)

            def replacement(fault: str) -> Resp:
                answer = fault if fixture is None else fixture(fault, message)
                return cast(
                    Resp, _reply(request, rpc_id, method, _answer(message, answer))
                )

            return cast(
                Resp,
                await port.read(
                    name, send, agent=agent, replacement=replacement, offers=_OFFERS
                ),
            )
        return await port.call(name, send, agent=agent, offers=_OFFERS)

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
) -> (
    tuple[object, str, dict[str, Any]] | Literal["batch", "legacy", "unwritable"] | None
):
    """The id, method and A2A message of a request that sends one, or None;
    "unwritable" marks one that both SDKs could not write back in an answer.
    The body is read as .NET reads it: UTF-8 without a byte order mark, any byte
    that is not UTF-8 standing for a lone surrogate, without NaN or Infinity, at
    most ``_DEPTH`` deep."""
    if getattr(request, "method", None) != "POST":
        return None
    try:
        body = json.loads(
            (await request.aread()).decode("utf-8", "surrogateescape"),
            parse_constant=_constant,
            parse_int=_integer,
            parse_float=_real,
        )
    except (ValueError, RecursionError):
        return None
    if not _within(body, _DEPTH):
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
    if not _writable(body):
        return "unwritable"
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


def _failed(
    message: Mapping[str, Any],
    kind: str,
    task: str | None = None,
    context: str | None = None,
) -> dict[str, Any]:
    """The result of a task that the agent failed: the agent's own task, else the
    message's, else a new one, with the message in its history."""
    task = task or _id(message.get("taskId")) or uuid.uuid4().hex
    context = context or _id(message.get("contextId")) or uuid.uuid4().hex
    status = {
        "messageId": uuid.uuid4().hex,
        "contextId": context,
        "taskId": task,
        "role": "ROLE_AGENT",
        "parts": [{"text": f"Perturb injected {kind}"}],
    }
    return {
        "task": {
            "id": task,
            "contextId": context,
            "status": {"state": "TASK_STATE_FAILED", "message": status},
            "history": [{**message, "contextId": context, "taskId": task}],
        }
    }


def _events(text: str) -> list[str]:
    """The data of each server-sent event in ``text``. Lines end with CR, LF or
    CRLF, a blank line ends an event, an event's data lines join with LF, and an
    event that the body leaves unterminated is dropped, as a client drops it."""
    events: list[str] = []
    data: list[str] = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")[:-1]:
        if not line:
            if data:
                events.append("\n".join(data))
            data = []
            continue
        field, colon, value = line.partition(":")
        if field == "data":
            data.append(value[1:] if colon and value.startswith(" ") else value)
    return events


def _constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def _number(text: str) -> object:
    # No number decides anything, and JSON bounds no number's length.
    return 0


# A request or answer nested deeper than this is not read, in either SDK. A failed
# task's history holds the message two levels deeper than the request does, so both
# SDKs parse and write every echo with their defaults.
_DEPTH = 64


def _within(value: object, depth: int) -> bool:
    """Whether the JSON value nests at most ``depth`` arrays and objects."""
    pending = [(value, 1)]
    while pending:
        item, level = pending.pop()
        if isinstance(item, dict):
            children: Iterable[object] = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if level > depth:
            return False
        pending.extend((child, level + 1) for child in children)
    return True


def _scalars(text: str) -> bool:
    """Whether the string is Unicode text, without a lone surrogate."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class _Unwritable:
    """A number of a request that Python cannot write back as JSON."""


_UNWRITABLE = _Unwritable()

# CPython writes no integer of more than this many digits by default.
_DIGITS = 4300


def _integer(text: str) -> object:
    return _UNWRITABLE if len(text.lstrip("-")) > _DIGITS else int(text)


def _real(text: str) -> object:
    value = float(text)
    return _UNWRITABLE if math.isinf(value) else value


def _writable(value: object) -> bool:
    """Whether both SDKs can write the JSON value back: every string and key
    Unicode text, and every number one that Python reads exactly or finitely."""
    pending = [value]
    while pending:
        item = pending.pop()
        if item is _UNWRITABLE or (isinstance(item, str) and not _scalars(item)):
            return False
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


def _id(value: object) -> str | None:
    """A task or context id: a non-empty string of Unicode text."""
    return value if isinstance(value, str) and value and _scalars(value) else None


def _remote(response: object) -> tuple[str | None, str | None] | None:
    """The task and context ids of the agent's answer to a message, or None when
    the answer is not a JSON-RPC result: a 200 response whose JSON body has a
    ``result``, or whose event stream has at least one event and a ``result`` in
    every event, nested at most ``_DEPTH`` deep. An id that is not a non-empty
    string of Unicode text is skipped."""
    real: Any = response
    if real.status_code != 200:
        return None
    text = real.content.decode("utf-8-sig", errors="replace")
    media = real.headers.get("content-type", "").partition(";")[0].strip().lower()
    bodies = _events(text) if media == "text/event-stream" else [text]
    results: list[object] = []
    for body in bodies:
        try:
            reply = json.loads(body, parse_constant=_constant, parse_int=_number)
        except (ValueError, RecursionError):
            return None
        if not _within(reply, _DEPTH):
            return None
        if not isinstance(reply, Mapping) or "result" not in reply or "error" in reply:
            return None
        results.append(reply["result"])
    if not results:
        return None
    task: str | None = None
    context: str | None = None
    for result in results:
        if not isinstance(result, Mapping):
            continue
        for key, field in (
            ("task", "id"),
            ("message", "taskId"),
            ("statusUpdate", "taskId"),
            ("artifactUpdate", "taskId"),
        ):
            part = result.get(key)
            if not isinstance(part, Mapping):
                continue
            task = task or _id(part.get(field))
            context = context or _id(part.get("contextId"))
    return task, context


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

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

import ipaddress
import json
import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Generic, Literal, cast
from urllib.parse import urlsplit

from ..engine import (
    FaultContext,
    Injected,
    Intervention,
    Port,
    Receipt,
    Session,
    phased,
)
from ..model import Capability, label
from ._wire import (
    _DEPTH,
    Fixture,
    Probe,
    Req,
    Resp,
    _AsyncTransport,
    _body,
    _changed,
    _constant,
    _detached,
    _ipv4,
    _library,
    _method,
    _object,
    _observe,
    _path,
    _scalars,
    _settled,
    _whole,
    _within,
    _writable,
)

# The methods that send a remote agent a message, in protocol 1.0 and 0.3.
_SENDS = frozenset({"SendMessage", "SendStreamingMessage"})
_LEGACY = frozenset({"message/send", "message/stream"})
_TASK_FAILED = "task_failed"
_AFTER_COMMIT = "task_failed_after_commit"
_CANCELED = "task_canceled"
_INPUT = "task_input_required"
# The state of the agent's own task that each kind acting after the agent
# answered gives it.
_STATES = {
    _AFTER_COMMIT: "TASK_STATE_FAILED",
    _CANCELED: "TASK_STATE_CANCELED",
    _INPUT: "TASK_STATE_INPUT_REQUIRED",
}

# The methods that ask a remote agent about a task, in protocol 1.0.
_TASK_METHODS = frozenset({"GetTask", "CancelTask", "SubscribeToTask"})


# The message in flight in this async context. The task_failed handlers check it;
# the kinds that act after the agent answered mark it with the injection's attempt
# and rule and the state they give the task, and the transport answers it after
# the remote agent has.
class _Call:
    __slots__ = ("after", "operation", "sent", "state")

    def __init__(self, operation: str) -> None:
        self.operation = operation
        self.after: tuple[int, int] | None = None
        self.state = ""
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


def _after(kind: str) -> Intervention:
    async def mark(context: FaultContext) -> Literal["continue", "fail"]:
        flight = _flight(context, kind)
        flight.after = (context.attempt, context.rule)
        flight.state = kind
        return "continue"

    return phased("response", mark)


INTERVENTIONS: Mapping[str, Intervention] = {
    _TASK_FAILED: _fail_task,
    _AFTER_COMMIT: _after(_AFTER_COMMIT),
    _CANCELED: _after(_CANCELED),
    _INPUT: _after(_INPUT),
}
"""Pass to ``run(interventions=...)``, with any others, to enable ``task_failed``,
``task_failed_after_commit``, ``task_canceled`` and ``task_input_required``."""

_OFFERS = frozenset(INTERVENTIONS)


# A remote agent is named by its endpoint, computed with the steps of _wire.
def _endpoint(url: str) -> tuple[str, str, int, str] | None:
    """An agent's endpoint as the scheme, host, port and normalized path, or
    None for a URL that is not absolute http or https or whose host is not
    ASCII or is an IPv6 address with a zone. The host is the name in lower
    case, the dotted IPv4 address or the canonical IPv6 address in brackets.
    The ADR 0035 steps, as the MCP adapter computes a session's endpoint."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = parts.hostname
    if scheme not in ("http", "https") or not host or not host.isascii():
        return None
    if ":" in host:
        if "%" in host:
            return None
        try:
            host = f"[{ipaddress.IPv6Address(host)}]"
        except ValueError:
            return None
    else:
        host = _ipv4(host) or host
    port = (443 if scheme == "https" else 80) if port is None else port
    return scheme, host, port, _path(parts.path)


class WireTransport(Generic[Req, Resp]):
    """Wrap the async httpx-compatible transport of an A2A client; every message it
    sends to one of ``agents`` becomes an invocation of that agent's operation.

    ``agents`` maps the URL of each remote agent's JSON-RPC endpoint, as its agent
    card states it, to the operation that a message to it invokes. A request reaches
    an agent when its scheme, port, host and path name the same endpoint, computed
    by the same steps in both SDKs: a numeric host is the IPv4 address that .NET's
    ``Uri`` reads, an IPv6 address is canonical, a name is compared in lower case,
    and the path is normalized as RFC 3986 section 6.2.2 says, without a trailing
    slash. An agent's host must be written in ASCII, an internationalized name in
    Punycode, and an IPv6 address without a zone, and its URL may hold no space or
    control character; a request whose host has a zone reaches no agent. Each operation must be
    registered, a ``write`` needs a commit probe, and fixtures answer only reads. A
    message is a ``SendMessage`` or ``SendStreamingMessage`` request of protocol 1.0.
    A message of protocol 0.3, a JSON-RPC batch with a message, or a message request
    that both SDKs could not write back in an answer (a lone surrogate, an integer of
    more than 4300 digits or a number beyond a double) to one of the agents ends the
    arm as Infrastructure Error. A request nested more than 64 arrays and objects
    deep is not read. Every other request, response and
    stream passes unobserved, including the agent card and the task methods,
    except for a task that a fault failed (below). A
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
    either failed task as a stream of one event. ``task_canceled`` and
    ``task_input_required``, enabled by :data:`INTERVENTIONS` too, act as
    ``task_failed_after_commit`` does but answer the agent's own task in
    ``TASK_STATE_CANCELED`` or ``TASK_STATE_INPUT_REQUIRED``, whose status message
    says ``Perturb injected <kind>``.

    The transport keeps each task that a fault answered, so that the agent's
    answers about it agree with the fault. A ``GetTask``, ``CancelTask`` or
    ``SubscribeToTask`` request of protocol 1.0 for that task id, to the same agent,
    is not sent and is answered as the A2A Python SDK's server answers about a
    task in that state: ``GetTask`` with the task, without its history when the
    request's ``historyLength`` is 0. For a failed or canceled task, which is
    terminal, ``CancelTask`` gets the JSON-RPC error -32002, ``Task cannot be
    canceled``, and ``SubscribeToTask`` the JSON-RPC error -32004, ``Task <id> is
    in terminal state: <state>``. For a task that requires input, ``CancelTask``
    gets the task in ``TASK_STATE_CANCELED``, as the SDK's server answers when the
    agent cancels it without a message: the status message moves to the end of the
    history and the status has none. The task stays canceled from then on.
    ``SubscribeToTask`` gets a stream of one event, the task, which ends there,
    where the SDK's server keeps it open for updates that a fault never makes. These answers are not invocations and record nothing.
    A ``GetTask`` whose ``historyLength`` is not an integer from 0 to 2**31 - 1,
    and a request read as a message request would not be, passes to the agent.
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
            # .NET's Uri trims or escapes a space or control character that
            # urlsplit keeps or strips, so an agent's URL may hold none.
            plain = not any(c <= " " or c == "\x7f" for c in url)
            endpoint = _endpoint(url) if plain else None
            if endpoint is None:
                raise ValueError(
                    "An A2A agent needs an absolute http or https URL without spaces "
                    "or control characters, whose host is written in ASCII without "
                    f"an IPv6 zone, not {url!r}"
                )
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
        # The tasks that a fault answered, by agent and task id.
        self._tasks: dict[tuple[tuple[str, str, int, str], str], dict[str, Any]] = {}

    async def handle_async_request(self, request: Req) -> Resp:
        real: Any = request
        endpoint = _endpoint(str(real.url))
        name = None if endpoint is None else self._endpoints.get(endpoint)
        if endpoint is None or name is None:
            return await self._inner.handle_async_request(request)
        asked = await _task_request(real)
        if asked is not None:
            rpc_id, method, task_id, history = asked
            task = self._tasks.get((endpoint, task_id))
            if task is None:
                return await self._inner.handle_async_request(request)
            if method == "CancelTask" and task["status"]["state"] == _WAITING:
                # As the SDK's server cancels a waiting task whose executor
                # cancels it without a message.
                moved = [*task["history"], task["status"]["message"]]
                task = {**task, "status": {"state": _ENDED}, "history": moved}
                self._tasks[endpoint, task_id] = task
                return cast(Resp, _reply(real, rpc_id, method, task))
            return cast(Resp, _about(real, rpc_id, method, task, history))
        message = await _message(real)
        if message is None:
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
                # A later rule or the exchange ended the call before the task
                # in its new state. A stop or a cancellation leaves it unknown.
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
                result = _task(sent, _TASK_FAILED, "TASK_STATE_FAILED")
                reply = _reply(real, rpc_id, method, result)
                self._tasks[endpoint, result["task"]["id"]] = result["task"]
                return cast(Resp, reply)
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
        result = _task(sent, flight.state, _STATES[flight.state], *ids)
        answered = _reply(real, rpc_id, method, result)
        self._tasks[endpoint, result["task"]["id"]] = result["task"]
        self._session.expose(*flight.after, True)
        return cast(Resp, answered)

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
            # Set once the call ended. A late injection's message is sent after
            # that, when the client stopped waiting, so it goes as a copy.
            ended = False

            async def write() -> Receipt[Resp]:
                held = ended
                before = await _observe(port, probe)
                try:
                    response = await (self._complete(request) if held else send())
                except Exception as error:
                    return Receipt.failed(error, await _settled(probe, before))
                try:
                    committed = await _changed(port, probe, before)
                except BaseException:
                    await cast(Any, response).aclose()
                    raise
                return Receipt(response, committed)

            try:
                return await port.write(name, write, agent=agent, offers=_OFFERS)
            finally:
                ended = True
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

    async def _complete(self, request: Req) -> Resp:
        """Send a message that a ``late`` injection held, after its call ended
        (ADR 0064): a copy, through the inner transport, read whole and then
        received by nobody."""
        copy = _detached(request)
        return await _whole(copy, await self._inner.handle_async_request(copy))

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
    body = await _body(request)
    if isinstance(body, list):
        sends = any(_method(m) in _SENDS | _LEGACY for m in body)
        return "batch" if sends else None
    if not isinstance(body, Mapping):
        return None
    method = _method(body)
    if method in _LEGACY:
        return "legacy"
    if method not in _SENDS or "id" not in body:
        return None
    if not _writable(body):
        return "unwritable"
    params = body.get("params")
    message = params.get("message") if isinstance(params, Mapping) else None
    return body["id"], method, dict(message) if isinstance(message, Mapping) else {}


async def _task_request(request: Any) -> tuple[object, str, str, int | None] | None:
    """The id, method, task id and history length of a request about a task, or
    None. Its JSON-RPC id must be one that both SDKs can write back, its task id a
    non-empty string of Unicode text, and a GetTask's ``historyLength``, when
    stated, an integer from 0 to 2**31 - 1."""
    body = await _body(request)
    method = _method(body)
    if (
        not isinstance(body, Mapping)
        or method not in _TASK_METHODS
        or "id" not in body
        or not _writable(body)
    ):
        return None
    params = body.get("params")
    task = _id(params.get("id")) if isinstance(params, Mapping) else None
    if task is None or method is None:
        return None
    history = cast(Mapping[str, Any], params).get("historyLength")
    if method != "GetTask":
        history = None
    elif history is not None and not (type(history) is int and 0 <= history < 2**31):
        return None
    return body["id"], method, task, history


def _about(
    request: Any, rpc_id: object, method: str, task: dict[str, Any], history: int | None
) -> Any:
    """What the A2A Python SDK's server answers about a task that a fault answered,
    other than the cancellation of one that requires input. GetTask gets the task,
    without its history, which holds one message, when historyLength is 0. A
    subscription to a task that requires input gets the task as a stream of one
    event; about a terminal task, the others get the SDK's errors without their
    ErrorInfo data."""
    state = task["status"]["state"]
    if method == "GetTask":
        result = {k: v for k, v in task.items() if k != "history" or history != 0}
        reply: dict[str, object] = {"result": result}
    elif method == "SubscribeToTask" and state == _WAITING:
        return _reply(request, rpc_id, method, {"task": task})
    elif method == "CancelTask":
        reply = {"error": {"code": -32002, "message": "Task cannot be canceled"}}
    else:
        message = f"Task {task['id']} is in terminal state: {state}"
        reply = {"error": {"code": -32004, "message": message}}
    return _library(request).Response(
        200, json={"jsonrpc": "2.0", "id": rpc_id, **reply}, request=request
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


# The state of a task that waits for input, and the state that canceling it gives.
_WAITING = "TASK_STATE_INPUT_REQUIRED"
_ENDED = "TASK_STATE_CANCELED"


def _task(
    message: Mapping[str, Any],
    kind: str,
    state: str,
    task: str | None = None,
    context: str | None = None,
) -> dict[str, Any]:
    """The result of a task that the agent left in ``state``: the agent's own task,
    else the message's, else a new one, with the message in its history."""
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
            "status": {"state": state, "message": status},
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


def _number(text: str) -> object:
    # No number decides anything, and JSON bounds no number's length.
    return 0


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
            reply = json.loads(
                body,
                object_pairs_hook=_object,
                parse_constant=_constant,
                parse_int=_number,
            )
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
    message or a subscription."""
    envelope = {"jsonrpc": "2.0", "id": rpc_id, "result": result}
    lib = _library(request)
    if method in ("SendStreamingMessage", "SubscribeToTask"):
        event = json.dumps(envelope, separators=(",", ":")).encode()
        return lib.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"data: " + event + b"\n\n",
            request=request,
        )
    return lib.Response(200, json=envelope, request=request)

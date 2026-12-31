"""Operations for the tools of a Model Context Protocol server, and faults on the
MCP traffic of a client that reaches its server over Streamable HTTP.

An MCP server states in each tool's annotations whether the tool changes its
environment: ``readOnlyHint: true`` says that it does not, and the protocol
assumes that a tool without that hint may. :func:`operations` turns a server's
tool list into the operations a scenario registers, so a host does not restate
them, and an exploration offers ``response_loss`` on every tool that the server
does not mark read-only. A write still needs a commit probe in the adapter that
runs it. :class:`WireTransport` is such an adapter: it observes the tool calls
on the HTTP traffic between an MCP client and its server, so the client's own
transport, session and error handling run. Both are the Python counterparts of
the C# ``McpTools.Operations`` and ``McpWireHandler``, and need no MCP package.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Iterable, Mapping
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
    _integer,
    _ipv4,
    _library,
    _method,
    _object,
    _observe,
    _path,
    _real,
    _settled,
    _whole,
    _within,
    _writable,
)


def operations(
    tools: object, *, registered: Mapping[str, Capability] | None = None
) -> dict[str, Capability]:
    """The operations for ``tools``, after those in ``registered``: ``read`` for a
    tool annotated ``readOnlyHint: true`` and ``write`` for any other.

    ``tools`` is a ``tools/list`` result, a list of every page of one in order,
    or a list of tools, as wire JSON or as the ``mcp`` package's objects. Every
    page but the last states a ``nextCursor`` and the last states none, so a
    single result with a ``nextCursor`` is one page of several and is refused;
    pass every page. Each tool's name must be an operation name, a letter
    followed by up to 63 letters, digits, ``_``, ``.`` or ``-``, and appear once
    across the pages; rename a tool on the client otherwise. A tool that
    ``registered`` names as a ``call`` stays one, as for a write whose effect the
    host cannot observe; one that it names as the other of ``read`` and
    ``write`` is refused, because the host and the server disagree about
    whether it writes.
    """
    found: dict[str, Capability] = {}
    for n, tool in enumerate(_tools(tools), 1):
        name, hint = _tool(tool, n)
        if name in found:
            raise ValueError(f"MCP tool {name!r} is listed twice")
        found[name] = "read" if hint is True else "write"
    merged = dict(registered or {})
    for name, capability in found.items():
        known = merged.get(name)
        if known == "call":
            continue
        if known is not None and known != capability:
            raise ValueError(
                f"{name!r} is registered as a {known}, but the server annotates "
                f"it as a {capability}"
            )
        merged[name] = capability
    return merged


def _page(page: object) -> tuple[object, object] | None:
    """The ``nextCursor`` and tools of a ``tools/list`` result, or None for
    anything else: a result has ``tools`` and no ``name``."""
    if isinstance(page, Mapping):
        if "tools" not in page or "name" in page:
            return None
        return page.get("nextCursor"), page["tools"]
    if not hasattr(page, "tools") or hasattr(page, "name"):
        return None
    cursor = getattr(page, "next_cursor", None)
    return (cursor if cursor is not None else getattr(page, "nextCursor", None)), (
        page.tools
    )


def _tools(tools: object) -> list[object]:
    single = _page(tools)
    pages: list[tuple[object, object]]
    if single is not None:
        pages = [single]
    elif isinstance(tools, Iterable) and not isinstance(tools, (str, bytes, Mapping)):
        items = list(tools)
        each = [_page(item) for item in items]
        stated = [page for page in each if page is not None]
        pages = stated if items and len(stated) == len(items) else [(None, items)]
    else:
        pages = [(None, tools)]
    found: list[object] = []
    for n, (cursor, listed) in enumerate(pages, 1):
        if cursor is not None and n == len(pages):
            raise ValueError(
                "A tools/list result with nextCursor is one page of several"
            )
        if cursor is None and n < len(pages):
            raise ValueError(
                "Only the last page of a tools/list result has no nextCursor"
            )
        if isinstance(listed, (str, bytes, Mapping)) or not isinstance(
            listed, Iterable
        ):
            raise ValueError("Expected a tools/list result or a list of MCP tools")
        found.extend(listed)
    return found


def _tool(tool: object, n: int) -> tuple[str, bool | None]:
    annotations: Any
    if isinstance(tool, Mapping):
        name, annotations = tool.get("name"), tool.get("annotations")
        if annotations is not None and not isinstance(annotations, Mapping):
            raise ValueError(f"MCP tool {n} has annotations that are not an object")
        hint = None if annotations is None else annotations.get("readOnlyHint")
    else:
        name, annotations = (
            getattr(tool, "name", None),
            getattr(tool, "annotations", None),
        )
        hint = (
            None
            if annotations is None
            else getattr(
                annotations,
                "read_only_hint",
                getattr(annotations, "readOnlyHint", None),
            )
        )
    try:
        checked = label(name)
    except ValueError:
        raise ValueError(
            f"MCP tool {n} needs a name that is an operation name: a letter, then up "
            "to 63 letters, digits, '_', '.' or '-'"
        ) from None
    if hint is not None and not isinstance(hint, bool):
        raise ValueError(
            f"MCP tool {checked!r} has a readOnlyHint that is not a boolean"
        )
    return checked, hint


# A session belongs to its endpoint, computed with the steps of _wire.
def _endpoint(url: str) -> tuple[str, str, int, str] | None:
    """An endpoint as the scheme, host, port and normalized path, or None for
    a URL that is not absolute http or https or whose host is an IPv6 address
    with a zone. The host is the ASCII name in lower case, the dotted IPv4
    address or the canonical IPv6 address in brackets."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname
    if ":" in host:
        if "%" in host:
            return None
        try:
            host = f"[{ipaddress.IPv6Address(host)}]"
        except ValueError:
            return None
    else:
        host = _ipv4(host) or host
    port = (443 if scheme == "https" else 80) if parts.port is None else parts.port
    return scheme, host, port, _path(parts.path)


_SESSION_HEADER = b"mcp-session-id"


def _session(request: Any) -> tuple[tuple[str, str, int, str], str] | None:
    """The endpoint and session that a request names: one ``Mcp-Session-Id``
    field, whatever the case of its name, whose value without the spaces and
    tabs around it is visible ASCII, as the protocol requires of a session id.
    Two fields, even alike, or any other value name no session."""
    values = [v for k, v in request.headers.raw if k.lower() == _SESSION_HEADER]
    if len(values) != 1:
        return None
    value = bytes(values[0]).strip(b" \t")
    if not value or any(byte < 0x21 or byte > 0x7E for byte in value):
        return None
    endpoint = _endpoint(str(request.url))
    return None if endpoint is None else (endpoint, value.decode("ascii"))


# The tool call in flight in this async context. The session_lost handler marks
# it with the injection's attempt and rule, and the transport answers it after
# the server has run it; the rpc_error handler marks it likewise, and the
# transport swaps the server's result for an error.
class _Call:
    __slots__ = ("erred", "lost", "operation", "replaced")

    def __init__(self, operation: str) -> None:
        self.operation = operation
        self.lost: tuple[int, int] | None = None
        self.erred: tuple[int, int] | None = None
        self.replaced = False


_CALLING: ContextVar[_Call | None] = ContextVar("perturb_mcp_call", default=None)


def _flight(context: FaultContext) -> _Call:
    call = _CALLING.get()
    if call is None or call.operation != context.fault.operation:
        raise RuntimeError(
            f"Fault kind {context.fault.kind!r} acts on an MCP tool call over "
            f"HTTP, so {context.fault.operation!r} must be a tool called through "
            "a WireTransport"
        )
    return call


async def _lose(context: FaultContext) -> Literal["continue", "fail"]:
    _flight(context).lost = (context.attempt, context.rule)
    return "continue"


async def _err(context: FaultContext) -> Literal["continue", "fail"]:
    _flight(context).erred = (context.attempt, context.rule)
    return "continue"


INTERVENTIONS: Mapping[str, Intervention] = {
    "session_lost": phased("dispatch", _lose),
    "rpc_error": phased("response", _err),
}
"""Pass to ``run(interventions=...)``, with any others, to enable ``session_lost``
and ``rpc_error``."""

_OFFERS = frozenset(INTERVENTIONS)


class WireTransport(Generic[Req, Resp]):
    """Wrap the async httpx-compatible transport of an MCP Streamable HTTP client;
    every ``tools/call`` request it sends becomes an invocation of the tool's
    operation.

    The operation is the tool's name, registered as the tool adapters require:
    from :func:`operations`, with a commit probe for every ``write`` and fixtures
    only for reads. A call to an unregistered tool, or in a JSON-RPC batch, ends
    the arm as Infrastructure Error. Every other request, response and stream
    passes unobserved. A tool call's response is read whole before it is
    returned, so a write's commit probe runs after the server has answered.

    A request is read as both SDKs read it: a POST whose body is UTF-8 without a
    byte order mark, any byte that is not UTF-8 standing for a lone surrogate,
    JSON without NaN or Infinity, nested at most 64 arrays and objects deep,
    the last value of a repeated property counting in the place of its first,
    as a fixture also gets the arguments. Any other body passes unobserved. A
    tool call that both SDKs could not write back, one with a string that is
    not Unicode text, an integer of more than 4300 digits or a number past the
    largest double, counting the values that a repeated property hides, ends
    the arm as Infrastructure Error too.

    Faults act on the HTTP exchange, so the client's own transport, session and
    error handling run. ``fail``, and any custom kind that fails, does not send
    the request and answers 500, as a failing server or gateway does.
    ``timeout`` does not send it and raises the library's ``ReadTimeout``.
    ``response_loss`` sends it and, after the write commits, raises the
    library's ``RemoteProtocolError``, as when the connection drops before the
    response. ``delay`` waits and then sends it. ``replace`` does not send it and
    answers with a tool result: a fixture's answer that is a mapping is the
    ``CallToolResult`` itself, in the server's own shape, including any
    structured content its output schema requires; any other answer, or the
    fault's label without a fixture, is its single text content, a string as it
    is and other values as compact JSON; under protocol version 2026-07-28 or later the
    result also states ``resultType: complete``. ``session_lost``, enabled by
    :data:`INTERVENTIONS`, sends the request, so the server runs the call, and
    answers 404, as a server answers a session it no longer knows: a client of
    the session-based protocol reads that its session ended. When the request
    named a session, one ``Mcp-Session-Id`` field of visible ASCII, the session
    stays lost once the 404 is recorded applied: every later request with that
    id to the same endpoint, whatever its method, is answered 404 without being
    read, sent or recorded, so a client must start a new session. An event
    stream that the client opened before stays open. ``rpc_error``, enabled by
    :data:`INTERVENTIONS` too, sends the request, so the server runs the call
    and a write commits, and then swaps the server's JSON-RPC result for an
    internal error (code -32603) with the request's id: the whole body of a JSON
    answer, or the data of the first JSON-RPC response of an event stream, the
    other events kept. It is applied only when the server answered a result; a
    status outside 2xx, an error the server answered, a stream without a
    response and a replaced read pass unchanged, and a 2xx answer that is
    neither JSON nor an event stream ends the arm as Infrastructure Error.
    """

    def __init__(
        self,
        session: Session,
        inner: _AsyncTransport[Req, Resp],
        *,
        commits: Mapping[str, Probe] | None = None,
        fixtures: Mapping[str, Fixture] | None = None,
        agent: str = "agent",
    ):
        commits = dict(commits or {})
        fixtures = dict(fixtures or {})
        missing = sorted(
            name
            for name, kind in session.operations.items()
            if kind == "write" and name not in commits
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
        self._commits = commits
        self._fixtures = fixtures
        self._agent = label(agent)
        # The sessions that session_lost ended, by endpoint and id.
        self._lost: set[tuple[tuple[str, str, int, str], str]] = set()

    async def handle_async_request(self, request: Req) -> Resp:
        named = _session(request)
        if named is not None and named in self._lost:
            # A session that a fault ended stays lost: the request is not read,
            # sent or recorded.
            return cast(Resp, _library(request).Response(404, request=request))
        call = await _tool_call(request)
        if call is None:
            return await self._inner.handle_async_request(request)
        if call == "batch":
            raise self._port.defect(
                ValueError("A JSON-RPC batch that calls a tool is not supported")
            )
        if call == "unwritable":
            raise self._port.defect(
                ValueError(
                    "An MCP tool call must hold only Unicode text, integers of at "
                    "most 4300 digits and finite numbers, which both SDKs can "
                    "write back; this one does not"
                )
            )
        rpc_id, name, arguments = call
        capability = self._session.operations.get(name)
        if capability is None:
            raise self._port.defect(
                ValueError(f"Register MCP tool {name!r} with the Perturb scenario")
            )
        flight = _Call(name)
        token = _CALLING.set(flight)
        try:
            try:
                response = await self._dispatch(
                    request, rpc_id, name, capability, arguments
                )
            except Exception:
                # A later rule or the exchange ended the call before the 404
                # or the error.
                for injection in (flight.lost, flight.erred):
                    if injection is not None:
                        self._session.expose(*injection, False)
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
            return cast(
                Resp,
                lib.Response(
                    500, text=f"Perturb injected {fault.kind}", request=request
                ),
            )
        finally:
            _CALLING.reset(token)
        if flight.lost is not None:
            # The answer is built before the injection is recorded applied, and
            # the session is lost from then on. The server's answer, and any
            # error in its place, never reaches the client.
            gone = _library(request).Response(404, request=request)
            self._session.expose(*flight.lost, True)
            if flight.erred is not None:
                self._session.expose(*flight.erred, False)
            if named is not None:
                self._lost.add(named)
            return cast(Resp, gone)
        if flight.erred is not None:
            if flight.replaced:
                # A replaced read never reached the server.
                self._session.expose(*flight.erred, False)
                return response
            try:
                answer, applied = _errored(request, rpc_id, response)
            except ValueError as error:
                raise self._port.defect(
                    RuntimeError(
                        f"Fault kind 'rpc_error' cannot read this answer: {error}"
                    )
                ) from None
            self._session.expose(*flight.erred, applied)
            return cast(Resp, answer)
        return response

    async def _dispatch(
        self,
        request: Req,
        rpc_id: object,
        name: str,
        capability: Capability,
        arguments: dict[str, Any],
    ) -> Resp:
        port, agent = self._port, self._agent

        async def send() -> Resp:
            return await _whole(
                request, await self._inner.handle_async_request(request)
            )

        if capability == "write":
            probe = self._commits[name]
            # Set once the call ended. A late injection's request runs after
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
                answer = fault if fixture is None else fixture(fault, arguments)
                flight = _CALLING.get()
                if flight is not None:
                    flight.replaced = True
                return cast(Resp, _answer(request, rpc_id, answer))

            return cast(
                Resp,
                await port.read(
                    name, send, agent=agent, replacement=replacement, offers=_OFFERS
                ),
            )
        return await port.call(name, send, agent=agent, offers=_OFFERS)

    async def _complete(self, request: Req) -> Resp:
        """Send a tool call that a ``late`` injection held, after its call ended
        (ADR 0064): a copy, through the inner transport, read whole and then
        received by nobody. A session that ``session_lost`` ended stays lost, so
        a copy that names it is answered 404 without being sent."""
        named = _session(request)
        if named is not None and named in self._lost:
            return cast(Resp, _library(request).Response(404, request=request))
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


async def _tool_call(
    request: Any,
) -> tuple[object, str, dict[str, Any]] | Literal["batch", "unwritable"] | None:
    """The id, tool name and arguments of a ``tools/call`` request, or None;
    "unwritable" marks one that both SDKs could not write back in an answer."""
    message = await _body(request)
    if isinstance(message, list):
        calls = any(_method(m) == "tools/call" for m in message)
        return "batch" if calls else None
    if not isinstance(message, Mapping) or _method(message) != "tools/call":
        return None
    params = message.get("params")
    name = params.get("name") if isinstance(params, Mapping) else None
    if "id" not in message or not isinstance(name, str):
        return None
    if not _writable(message):
        return "unwritable"
    arguments = cast(Mapping[str, Any], params).get("arguments")
    return (
        message["id"],
        name,
        dict(arguments) if isinstance(arguments, Mapping) else {},
    )


# The first protocol version whose results state their type.
_RESULT_TYPES = "2026-07-28"


def _answer(request: Any, rpc_id: object, answer: object) -> Any:
    if isinstance(answer, Mapping):
        result = dict(answer)
    else:
        text = (
            answer
            if isinstance(answer, str)
            else json.dumps(answer, separators=(",", ":"))
        )
        result = {"content": [{"type": "text", "text": text}]}
    version = request.headers.get("mcp-protocol-version", "")
    if version >= _RESULT_TYPES:
        result.setdefault("resultType", "complete")
    return _library(request).Response(
        200,
        json={"jsonrpc": "2.0", "id": rpc_id, "result": result},
        request=request,
    )


# What rpc_error answers in place of the server's result: JSON-RPC's internal
# error, with the id of the request.
_RPC_ERROR: Mapping[str, object] = {
    "code": -32603,
    "message": "Perturb injected rpc_error: the server failed after the tool ran",
}
# An event of a stream: lines that are not empty, then an empty line.
_EVENT = re.compile(r"((?:[^\r\n]+(?:\r\n|\r|\n))+)(?:\r\n|\r|\n)")
_LINE = re.compile(r"[^\r\n]+")


def _errored(request: Any, rpc_id: object, response: Any) -> tuple[Any, bool]:
    """The answer with the server's JSON-RPC result swapped for ``_RPC_ERROR``,
    and whether it was swapped. A status outside 2xx, an error the server
    answered, and a stream without a response pass unchanged; a 2xx answer that
    is neither a JSON-RPC response as JSON nor an event stream raises
    ValueError."""
    if not 200 <= response.status_code < 300:
        return response, False
    error = json.dumps(
        {"jsonrpc": "2.0", "id": rpc_id, "error": dict(_RPC_ERROR)},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    media = response.headers.get("content-type", "").partition(";")[0].strip()
    if media.lower() == "application/json":
        try:
            reply = _reply(response.content.decode("utf-8"))
        except UnicodeDecodeError:
            reply = None
        if reply is None:
            raise ValueError("the JSON answer is not a JSON-RPC response")
        if reply == "error":
            return response, False
        body = error
    elif media.lower() == "text/event-stream":
        try:
            text = response.content.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("the event stream is not UTF-8") from None
        swapped = _swapped(text, error)
        if swapped is None:
            return response, False
        body = swapped
    else:
        raise ValueError(f"an answer of type {media or 'none'!r}")
    headers = [
        (name, value)
        for name, value in response.headers.multi_items()
        if name.lower() != "content-length"
    ]
    return (
        _library(request).Response(
            response.status_code,
            headers=headers,
            content=body.encode("utf-8"),
            request=request,
            extensions=response.extensions,
        ),
        True,
    )


def _reply(text: str) -> Literal["result", "error"] | None:
    """Whether the JSON text is a JSON-RPC response with a result or an error:
    an object without ``method``, nested at most ``_DEPTH`` deep, as the A2A
    adapters read an answer. None for anything else."""
    try:
        message = json.loads(
            text,
            object_pairs_hook=_object,
            parse_constant=_constant,
            parse_int=_integer,
            parse_float=_real,
        )
    except (ValueError, RecursionError):
        return None
    if not _within(message, _DEPTH):
        return None
    if not isinstance(message, dict) or "method" in message:
        return None
    if "result" in message:
        return "result"
    return "error" if "error" in message else None


def _swapped(text: str, error: str) -> str | None:
    """The event stream with the data of its first JSON-RPC response swapped for
    ``error``, or None when that response is an error or the stream holds none.
    Events whose data is not a JSON-RPC response are kept as they are."""
    start = 1 if text.startswith("\ufeff") else 0
    for event in _EVENT.finditer(text, start):
        lines = _LINE.findall(event.group(1))
        data = [
            line[5:].removeprefix(" ")
            for line in lines
            if line == "data" or line.startswith("data:")
        ]
        reply = _reply("\n".join(data)) if data else None
        if reply is None:
            continue
        if reply == "error":
            return None
        kept: list[str] = []
        placed = False
        for line in lines:
            if line == "data" or line.startswith("data:"):
                if not placed:
                    kept.append("data: " + error)
                    placed = True
            else:
                kept.append(line)
        return text[: event.start()] + "\n".join(kept) + "\n" + text[event.end(1) :]
    return None

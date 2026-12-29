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

import asyncio
import importlib
import inspect
import ipaddress
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Generic, Literal, Protocol, TypeVar, cast
from urllib.parse import urlsplit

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

# The adapters do not depend on each other, so these repeat those of the tool and
# HTTP adapters.
Probe = Callable[[], object]
Fixture = Callable[[str, Mapping[str, Any]], object]


def operations(
    tools: object, *, registered: Mapping[str, Capability] | None = None
) -> dict[str, Capability]:
    """The operations for ``tools``, after those in ``registered``: ``read`` for a
    tool annotated ``readOnlyHint: true`` and ``write`` for any other.

    ``tools`` is a ``tools/list`` result or its list of tools, as wire JSON or as
    the ``mcp`` package's objects. A result with a ``nextCursor`` is one page of
    several and is refused; pass every page's tools. Each tool's name must be an
    operation name, a letter followed by up to 63 letters, digits, ``_``, ``.``
    or ``-``, and appear once; rename a tool on the client otherwise. A tool that
    ``registered`` names as a ``call`` stays one, as for a write whose effect the
    host cannot observe; one that it names as the other of ``read`` and ``write``
    is refused, because the host and the server disagree about whether it writes.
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


def _tools(tools: object) -> list[object]:
    if isinstance(tools, Mapping):
        cursor, listed = tools.get("nextCursor"), tools.get("tools")
    elif hasattr(tools, "tools"):
        cursor, listed = getattr(tools, "next_cursor", None), tools.tools
        cursor = cursor if cursor is not None else getattr(tools, "nextCursor", None)
    else:
        cursor, listed = None, tools
    if cursor is not None:
        raise ValueError("A tools/list result with nextCursor is one page of several")
    if isinstance(listed, (str, bytes, Mapping)) or not isinstance(listed, Iterable):
        raise ValueError("Expected a tools/list result or a list of MCP tools")
    return list(listed)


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


# A session belongs to its endpoint. Both SDKs compute the endpoint by the same
# steps, so that they agree on which URLs are one endpoint whatever their URL
# libraries keep or rewrite.
_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)
_PATH_CHARACTERS = _UNRESERVED | frozenset("!$&'()*+,;=:@/")
_HEX = frozenset("0123456789abcdefABCDEF")
_IPV4_PART = {
    16: re.compile(r"[0-9a-f]+"),
    8: re.compile(r"[0-7]+"),
    10: re.compile(r"[0-9]+"),
}


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 section 5.2.4 dot-segment removal."""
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


def _path(path: str) -> str:
    """A path normalized as RFC 3986 section 6.2.2 says: an escape of an
    unreserved character decoded and every other escape in upper case, every
    other character outside the path's set escaped as UTF-8, and the dot
    segments removed; then without a trailing slash."""
    out: list[str] = []
    i = 0
    while i < len(path):
        c = path[i]
        if c == "%" and i + 2 < len(path) and set(path[i + 1 : i + 3]) <= _HEX:
            byte = int(path[i + 1 : i + 3], 16)
            if chr(byte) in _UNRESERVED:
                out.append(chr(byte))
            else:
                out.append(path[i : i + 3].upper())
            i += 3
            continue
        if c in _PATH_CHARACTERS:
            out.append(c)
        else:
            out.append("".join(f"%{b:02X}" for b in c.encode("utf-8", "surrogatepass")))
        i += 1
    return _remove_dot_segments("".join(out)).rstrip("/")


def _ipv4(host: str) -> str | None:
    """The dotted address that a host of one to four parts denotes, read as
    .NET's ``Uri`` reads it: each part decimal, octal after a leading zero or
    hexadecimal after ``0x``, every part but the last at most 255 and the last
    filling the bytes that remain; otherwise None, for a name."""
    pieces = host.split(".")
    if not 1 <= len(pieces) <= 4:
        return None
    numbers: list[int] = []
    for piece in pieces:
        if piece.startswith("0x"):
            digits, base = piece[2:], 16
        elif len(piece) > 1 and piece.startswith("0"):
            digits, base = piece[1:], 8
        else:
            digits, base = piece, 10
        # More than 10 decimal digits exceed any address, and CPython refuses
        # to convert more than 4,300.
        if not _IPV4_PART[base].fullmatch(digits) or (base == 10 and len(digits) > 10):
            return None
        numbers.append(int(digits, base))
    *head, last = numbers
    if any(n > 255 for n in head) or last >= 256 ** (5 - len(numbers)):
        return None
    value = sum(n << (8 * (3 - i)) for i, n in enumerate(head)) + last
    return str(ipaddress.IPv4Address(value))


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


async def _settled(probe: Probe, before: object) -> bool | None:
    """Whether a write whose action raised changed state, or None when the
    probe cannot tell, for example because the system it reads is down too."""
    try:
        after = probe()
        if inspect.isawaitable(after):
            after = await after
        return bool(after != before)
    except Exception:
        return None


# The tool call in flight in this async context. The session_lost handler marks
# it with the injection's attempt and rule, and the transport answers it after
# the server has run it.
class _Call:
    __slots__ = ("lost", "operation")

    def __init__(self, operation: str) -> None:
        self.operation = operation
        self.lost: tuple[int, int] | None = None


_CALLING: ContextVar[_Call | None] = ContextVar("perturb_mcp_call", default=None)


async def _lose(context: FaultContext) -> Literal["continue", "fail"]:
    call = _CALLING.get()
    if call is None or call.operation != context.fault.operation:
        raise RuntimeError(
            "Fault kind 'session_lost' acts on an MCP tool call over HTTP, so "
            f"{context.fault.operation!r} must be a tool called through a "
            "WireTransport"
        )
    call.lost = (context.attempt, context.rule)
    return "continue"


INTERVENTIONS: Mapping[str, Intervention] = {"session_lost": phased("dispatch", _lose)}
"""Pass to ``run(interventions=...)``, with any others, to enable ``session_lost``."""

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
    stream that the client opened before stays open.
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
                # A later rule or the exchange ended the call before the 404.
                if flight.lost is not None:
                    self._session.expose(*flight.lost, False)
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
            # the session is lost from then on.
            gone = _library(request).Response(404, request=request)
            self._session.expose(*flight.lost, True)
            if named is not None:
                self._lost.add(named)
            return cast(Resp, gone)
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

            async def write() -> Receipt[Resp]:
                before = await _observe(port, probe)
                try:
                    response = await send()
                except Exception as error:
                    return Receipt.failed(error, await _settled(probe, before))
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
                answer = fault if fixture is None else fixture(fault, arguments)
                return cast(Resp, _answer(request, rpc_id, answer))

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


def _method(message: object) -> str | None:
    """The method of a JSON-RPC request, when it is a string."""
    method = message.get("method") if isinstance(message, Mapping) else None
    return method if isinstance(method, str) else None


async def _body(request: Any) -> object:
    """The JSON body of a POST request, read as .NET reads it: UTF-8 without a
    byte order mark, any byte that is not UTF-8 standing for a lone surrogate,
    without NaN or Infinity, at most ``_DEPTH`` deep, the last value of a repeated
    property counting; otherwise None."""
    if getattr(request, "method", None) != "POST":
        return None
    try:
        body = json.loads(
            (await request.aread()).decode("utf-8", "surrogateescape"),
            object_pairs_hook=_object,
            parse_constant=_constant,
            parse_int=_integer,
            parse_float=_real,
        )
    except (ValueError, RecursionError):
        return None
    return body if _within(body, _DEPTH) else None


def _constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


# A request nested deeper than this is not read, in either SDK, as in the A2A
# adapter.
_DEPTH = 64


class _Object(dict[str, object]):
    """A JSON object that states a property more than once. Its last value counts,
    in its first place, as in both SDKs' readers; ``shadowed`` keeps the earlier
    values, which .NET's reader also checks for depth and writing."""

    __slots__ = ("shadowed",)

    def __init__(self, pairs: list[tuple[str, object]]) -> None:
        super().__init__(pairs)
        last = {key: i for i, (key, _) in enumerate(pairs)}
        self.shadowed = [v for i, (key, v) in enumerate(pairs) if last[key] != i]


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    return value if len(value) == len(pairs) else _Object(pairs)


def _stated(item: dict[str, object]) -> Iterable[object]:
    """Every value that a JSON object states, those that a repeated property hides
    too."""
    if isinstance(item, _Object):
        return [*item.values(), *item.shadowed]
    return item.values()


def _within(value: object, depth: int) -> bool:
    """Whether the JSON value nests at most ``depth`` arrays and objects, counting
    the values that a repeated property hides."""
    pending = [(value, 1)]
    while pending:
        item, level = pending.pop()
        if isinstance(item, dict):
            children: Iterable[object] = _stated(item)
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
    Unicode text, and every number one that Python reads exactly or finitely,
    counting the values that a repeated property hides."""
    pending = [value]
    while pending:
        item = pending.pop()
        if item is _UNWRITABLE or (isinstance(item, str) and not _scalars(item)):
            return False
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(_stated(item))
        elif isinstance(item, list):
            pending.extend(item)
    return True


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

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
import json
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Generic, Literal, Protocol, TypeVar, cast

from ..engine import (
    ExperimentStopped,
    FaultContext,
    Injected,
    Intervention,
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
    the session-based protocol reads that its session ended.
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
        self._inner = inner
        self._commits = commits
        self._fixtures = fixtures
        self._agent = label(agent)

    async def handle_async_request(self, request: Req) -> Resp:
        call = await _tool_call(request)
        if call is None:
            return await self._inner.handle_async_request(request)
        if call == "batch":
            raise self._session._fail(
                ValueError("A JSON-RPC batch that calls a tool is not supported")
            )
        rpc_id, name, arguments = call
        capability = self._session.operations.get(name)
        if capability is None:
            raise self._session._fail(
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
            self._session.expose(*flight.lost, True)
            return cast(Resp, _library(request).Response(404, request=request))
        return response

    async def _dispatch(
        self,
        request: Req,
        rpc_id: object,
        name: str,
        capability: Capability,
        arguments: dict[str, Any],
    ) -> Resp:
        session, agent = self._session, self._agent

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
                answer = fault if fixture is None else fixture(fault, arguments)
                return cast(Resp, _answer(request, rpc_id, answer))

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


async def _tool_call(
    request: Any,
) -> tuple[object, str, dict[str, Any]] | Literal["batch"] | None:
    """The id, tool name and arguments of a ``tools/call`` request, or None."""
    if getattr(request, "method", None) != "POST":
        return None
    try:
        message = json.loads(await request.aread())
    except ValueError:
        return None
    if isinstance(message, list):
        calls = any(
            isinstance(m, Mapping) and m.get("method") == "tools/call" for m in message
        )
        return "batch" if calls else None
    if not isinstance(message, Mapping) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    name = params.get("name") if isinstance(params, Mapping) else None
    if "id" not in message or not isinstance(name, str):
        return None
    arguments = params.get("arguments") if isinstance(params, Mapping) else None
    return (
        message["id"],
        name,
        dict(arguments) if isinstance(arguments, Mapping) else {},
    )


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

"""Model-call faults at the HTTP layer for httpx-compatible clients (``httpx``, ``httpx2``).

Faults surface as real HTTP responses or transport errors, so the client SDK's own
exception types and retry policy run. Every attempt, including SDK retries, is one
invocation of the operation.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from contextvars import ContextVar
from types import TracebackType
from typing import Any, Generic, Literal, Protocol, TypeVar, cast

from ..engine import FaultContext, Injected, Intervention, Session
from ..model import label

STATUS: Mapping[str, int] = {
    "fail": 500,
    "server_error": 500,
    "rate_limit": 429,
    "overloaded": 503,
}


# The request in flight in this async context: its operation, and whether its
# fault cuts the response body. A fault handler marks the cut on this object.
class _Flight:
    __slots__ = ("cut", "operation")

    def __init__(self, operation: str) -> None:
        self.operation = operation
        self.cut = False


_SENDING: ContextVar[_Flight | None] = ContextVar("perturb_http_flight", default=None)


async def _signal(context: FaultContext) -> Literal["continue", "fail"]:
    flight = _SENDING.get()
    if flight is None or flight.operation != context.fault.operation:
        raise RuntimeError(
            f"Fault kind {context.fault.kind!r} acts on an HTTP response, so "
            f"{context.fault.operation!r} must be the operation of a FaultTransport"
        )
    if context.fault.kind == "cut":
        flight.cut = True
        return "continue"
    return "fail"


INTERVENTIONS: Mapping[str, Intervention] = {
    kind: _signal for kind in ("rate_limit", "server_error", "overloaded", "cut")
}
"""Pass to ``run(interventions=...)`` to enable the custom HTTP fault kinds."""

# Exploration tries these kinds at every request of a FaultTransport. The status
# kinds are left to the fail signal, which returns 500 at the same place.
_OFFERS = frozenset({"cut"})


RequestT = TypeVar("RequestT", contravariant=True)
ResponseT = TypeVar("ResponseT", covariant=True)
Req = TypeVar("Req")
Resp = TypeVar("Resp")


class AsyncTransport(Protocol[RequestT, ResponseT]):
    async def handle_async_request(self, request: RequestT) -> ResponseT: ...

    async def aclose(self) -> None: ...


class FaultTransport(Generic[Req, Resp]):
    """Wrap an async httpx-compatible transport; register ``operation`` as ``call``.

    ``timeout`` raises the library's ``ReadTimeout``. ``fail`` and
    ``server_error`` return 500, ``rate_limit`` 429 and ``overloaded`` 503, each
    with ``retry-after: 0``. ``delay`` waits and then sends the real request.
    ``cut`` sends the real request and returns the real status and headers, but
    the body stops after the first half of its bytes with the library's
    ``RemoteProtocolError``, as when a proxy drops the connection: a stream
    yields its first events and then fails, and a client that reads the whole
    body fails as on a lost connection.
    With ``error_note``, a real response with status 400 or above, or a real
    transport exception, records that note; injected faults never do. Notes do
    not affect rules or checks, so a report can show the provider's own failures
    without the observation changing a verdict.
    The class has no httpx dependency, so a typed client that expects the
    library's ``AsyncBaseTransport`` needs ``typing.cast`` at that boundary.
    """

    def __init__(
        self,
        session: Session,
        inner: AsyncTransport[Req, Resp],
        *,
        operation: str = "model",
        agent: str = "agent",
        error_note: str | None = None,
    ):
        if session.operations.get(operation) != "call":
            raise ValueError(f"Register {operation!r} as a call operation")
        self._session = session
        self._inner = inner
        self._operation = operation
        self._agent = agent
        self._error_note = None if error_note is None else label(error_note)

    async def _send(self, request: Req) -> Resp:
        try:
            response = await self._inner.handle_async_request(request)
        except Exception:
            if self._error_note is not None:
                self._session.note(self._error_note, agent=self._agent)
            raise
        status = getattr(response, "status_code", 200)
        if self._error_note is not None and isinstance(status, int) and status >= 400:
            self._session.note(self._error_note, agent=self._agent)
        return response

    async def handle_async_request(self, request: Req) -> Resp:
        flight = _Flight(self._operation)
        token = _SENDING.set(flight)
        try:
            response = await self._session._dispatch(
                self._operation,
                self._agent,
                lambda: self._send(request),
                "call",
                offers=_OFFERS,
            )
            return await _cut(request, response) if flight.cut else response
        except Injected as fault:
            lib = _library(request)
            if fault.kind == "timeout":
                raise lib.ReadTimeout(
                    "Perturb injected a read timeout", request=request
                ) from None
            status = STATUS.get(fault.kind, 500)
            return cast(
                Resp,
                lib.Response(
                    status,
                    headers={"retry-after": "0", "retry-after-ms": "0"},
                    json={
                        "error": {
                            "message": f"Perturb injected {fault.kind}",
                            "type": fault.kind,
                            "code": str(status),
                        }
                    },
                    request=request,
                ),
            )
        finally:
            _SENDING.reset(token)

    async def __aenter__(self) -> FaultTransport[Req, Resp]:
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


def _library(request: object) -> Any:
    # The request type belongs to the client library (httpx or httpx2), even
    # when the inner transport is a wrapper defined elsewhere.
    return importlib.import_module(type(request).__module__.partition(".")[0])


async def _cut(request: object, response: Resp) -> Resp:
    """The real response, whose raw body stops halfway with a dropped connection."""
    lib = _library(request)
    real: Any = response
    body = b"".join([chunk async for chunk in real.stream])
    await real.aclose()
    kept = body[: len(body) // 2]

    class Cut(lib.AsyncByteStream):  # type: ignore[misc,name-defined]
        async def __aiter__(self) -> Any:
            if kept:
                yield kept
            raise lib.RemoteProtocolError(
                "Perturb cut the response body: the connection closed early",
                request=request,
            )

    return cast(
        Resp,
        lib.Response(
            real.status_code,
            headers=real.headers,
            stream=Cut(),
            request=request,
            extensions=real.extensions,
        ),
    )

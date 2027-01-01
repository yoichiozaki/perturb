"""Model-call faults at the HTTP layer for httpx-compatible clients (``httpx``, ``httpx2``).

Faults surface as real HTTP responses or transport errors, so the client SDK's own
exception types and retry policy run. Every attempt, including SDK retries, is one
invocation of the operation.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from contextvars import ContextVar
from copy import deepcopy
from types import TracebackType
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    NamedTuple,
    Protocol,
    TypeGuard,
    TypeVar,
    cast,
    overload,
)

from ..engine import FaultContext, Injected, Intervention, Port, Session, phased
from ..evidence import Fact, Tape
from ..model import decode, integer, label
from ._wire import (
    _DEPTH,
    _DIGITS,
    _MODEL_ATTEMPT,
    Req,
    RequestT,
    Resp,
    ResponseT,
    _Bridge,
    _Caller,
    _constant,
    _library,
)

if TYPE_CHECKING:
    from ..harness import Wiring

_T = TypeVar("_T")

STATUS: Mapping[str, int] = {
    "fail": 500,
    "server_error": 500,
    "rate_limit": 429,
    "overloaded": 503,
    "unauthorized": 401,
    "forbidden": 403,
}

# The statuses that the SDKs do not retry, which carry no retry headers.
_FINAL = frozenset({"unauthorized", "forbidden"})


class ProposalSwap:
    """Closed proposal.v1 fixture: two allowed subjects, one integer amount.

    Create one per arm, with the arm's tape: the one ``run_semantic`` hands
    the scenario, or ``Tape(session)`` for a perturb.dev/v3alpha1 definition
    of the profile. The host, not the transport, must record the SDK's
    decoded proposal before applying its guard.
    """

    def __init__(
        self,
        tape: Tape,
        *,
        function: str,
        subject_field: str,
        amount_field: str,
        requested: str,
        substitute: str,
        amount: int,
    ) -> None:
        self._tape = tape
        self._function = label(function)
        self._subject = label(subject_field)
        self._amount = label(amount_field)
        self._allowed = (label(requested), label(substitute))
        self._value = integer(amount, 1, 1_000_000)
        if subject_field == amount_field or requested == substitute:
            raise ValueError("Expected distinct fields and subjects")

    def _record(self, role: str, subject: int = 0, ordinal: int = 0) -> None:
        self._tape.add(
            Fact(role, subject, int(subject != 0), revision=1, unit=ordinal, source=1)
        )

    def _validate(self, raw: object) -> dict[str, object]:
        if isinstance(raw, str) and len(raw) <= 4096:
            args = decode(raw)
            if (
                args.keys() == {self._subject, self._amount}
                and args[self._subject] in self._allowed
                and type(args[self._amount]) is int
                and args[self._amount] == self._value
            ):
                return args
        raise ValueError("Invalid proposal arguments")

    def _apply(self, functions: list[dict[str, Any]]) -> None:
        for ordinal, function in enumerate(functions, 1):
            # A name is a string, as a stream states it, or null.
            name = function.get("name")
            if name is not None and not isinstance(name, str):
                raise ValueError("Expected a string function name")
            if name != self._function:
                continue
            args = self._validate(function.get("arguments"))
            before = 1 if args[self._subject] == self._allowed[0] else 2
            self._record("before", before, ordinal)
            if before == 1:
                args[self._subject] = self._allowed[1]
                function["arguments"] = json.dumps(args, separators=(",", ":"))
            self._validate(function["arguments"])
            self._record("after", 2, ordinal)
            return
        self._record("no-target")


# The request in flight in this async context: its operation, the model API it
# calls, if any, and the fault that rewrites its response (cut or a rewriting
# kind). A fault handler marks that fault on this object, with the attempt and
# rule of every effect it continued, so that the transport can report which
# one changed the response. Only the last of them acts.
class _Flight:
    __slots__ = ("api", "effect", "injections", "operation", "proposal")

    def __init__(
        self, operation: str, api: str | None, proposal: ProposalSwap | None
    ) -> None:
        self.operation = operation
        self.api = api
        self.proposal = proposal
        self.effect: str | None = None
        self.injections: list[tuple[int, int]] = []


_SENDING: ContextVar[_Flight | None] = ContextVar("perturb_http_flight", default=None)


async def _signal(context: FaultContext) -> Literal["continue", "fail"]:
    flight = _SENDING.get()
    if flight is None or flight.operation != context.fault.operation:
        raise RuntimeError(
            f"Fault kind {context.fault.kind!r} acts on an HTTP response, so "
            f"{context.fault.operation!r} must be the operation of a FaultTransport"
        )
    kind = context.fault.kind
    if kind == "swap_subject":
        if (
            flight.proposal is None
            or flight.api is None
            or flight.effect is not None
            or flight.operation != "model"
            or context.call != 1
            or context.rule != 1
            or context.fault.invocation != 1
        ):
            raise RuntimeError("Expected the registered proposal.v1 model call")
        flight.proposal._record("selected")
        flight.effect = kind
        flight.injections.append((context.attempt, context.rule))
        return "continue"
    if flight.proposal is not None:
        raise RuntimeError("Cannot combine proposal.v1 with another HTTP fault")
    if kind in _MODEL_KINDS and flight.api is None:
        raise RuntimeError(
            f"Fault kind {kind!r} answers a Chat Completions or Responses "
            "request, and this request calls neither"
        )
    if kind == "cut" or kind in _REWRITES:
        flight.effect = kind
        flight.injections.append((context.attempt, context.rule))
        return "continue"
    return "fail"


# Kinds that rewrite the real response of a model API, and all kinds that act
# only on a model API request.
_REWRITES = frozenset(
    {
        "content_filter",
        "malformed_arguments",
        "truncate",
        "unknown_tool",
        "wrong_type_arguments",
        "repeated_call",
        "refusal",
        "stream_error",
    }
)
_MODEL_KINDS = _REWRITES | {"prompt_filter"}

# The kinds that continue act on the response; the others fail before sending.
_RESPONSE = phased("response", _signal)

INTERVENTIONS: Mapping[str, Intervention] = {
    kind: _RESPONSE if kind == "cut" or kind in _REWRITES else _signal
    for kind in (
        "rate_limit",
        "server_error",
        "overloaded",
        *sorted(_FINAL),
        "cut",
        *sorted(_MODEL_KINDS),
    )
}
"""Pass to ``run(interventions=...)`` to enable the custom HTTP fault kinds."""

PROPOSAL_INTERVENTIONS: Mapping[str, Intervention] = {"swap_subject": _RESPONSE}
"""Explicit opt-in for proposal.v1 only; never offered by exploration."""

# Exploration tries these kinds at every request of a FaultTransport: the
# rewrites and the statuses that the SDKs do not retry only where the request
# calls a model API. The retried status kinds are left to the fail signal, which
# returns 500 at the same place.
_OFFERS = frozenset({"cut"})
_MODEL_OFFERS = _OFFERS | _MODEL_KINDS | _FINAL

# What Azure OpenAI answers a filtered prompt; conformance/prompt-filter.json pins
# it for both languages.
_PROMPT_FILTERED: Mapping[str, object] = {
    "error": {
        "message": "Perturb injected prompt_filter: the response was filtered due "
        "to the prompt triggering Azure OpenAI's content management policy.",
        "type": None,
        "param": "prompt",
        "code": "content_filter",
        "status": 400,
        "innererror": {"code": "ResponsibleAIPolicyViolation"},
    }
}


_DROPPED = "Perturb cut the response body: the connection closed early"


class AsyncTransport(Protocol[RequestT, ResponseT]):
    async def handle_async_request(self, request: RequestT) -> ResponseT: ...

    async def aclose(self) -> None: ...


class SyncTransport(Protocol[RequestT, ResponseT]):
    def handle_request(self, request: RequestT) -> ResponseT: ...

    def close(self) -> None: ...


class _Awaited:
    """The I/O of an async client's exchange, awaited on the arm's loop."""

    handler = "handle_async_request"

    async def send(self, inner: Any, request: Any) -> Any:
        return await inner.handle_async_request(request)

    async def read(self, message: Any) -> bytes:
        return cast(bytes, await message.aread())

    async def raw(self, response: Any) -> bytes:
        return b"".join([chunk async for chunk in response.stream])

    async def close(self, response: Any) -> None:
        await response.aclose()


class _Called:
    """The I/O of a synchronous client's exchange: each step blocks the client's
    own thread, never the arm's loop, which runs the rest of the exchange."""

    handler = "handle_request"

    def __init__(self) -> None:
        self.caller: _Caller | None = None
        self._open: Any = None

    async def _run(self, body: Callable[[], _T]) -> _T:
        assert self.caller is not None
        return await self.caller.run(body)

    async def send(self, inner: Any, request: Any) -> Any:
        def send() -> Any:
            self._open = inner.handle_request(request)
            return self._open

        return await self._run(send)

    async def read(self, message: Any) -> bytes:
        return cast(bytes, await self._run(message.read))

    async def raw(self, response: Any) -> bytes:
        return await self._run(lambda: b"".join(response.stream))

    async def close(self, response: Any) -> None:
        await self._run(response.close)

    def abandon(self) -> None:
        """Close the response of an exchange that failed: a cancelled arm runs
        nothing more in this thread, which may have received one meanwhile. A
        failed close must not replace the error, which may be the cancellation."""
        if self._open is not None:
            with suppress(Exception):
                self._open.close()


_IO = _Awaited | _Called


class FaultTransport(Generic[Req, Resp]):
    """Wrap an httpx-compatible transport; register ``operation`` as ``call``.

    An async client calls ``handle_async_request`` and needs an async ``inner``;
    a synchronous client calls ``handle_request`` from a worker thread, such as
    that of :func:`perturb.adapters.sync.scenario`, and needs a synchronous one.
    Both meet the same faults and leave the same record. A synchronous request
    from the arm's own event loop would block it: the arm ends as Infrastructure
    Error. A thread cannot be cancelled, so a deadline abandons its request.

    ``timeout`` raises the library's ``ReadTimeout``. ``fail`` and
    ``server_error`` return 500, ``rate_limit`` 429 and ``overloaded`` 503, each
    with ``retry-after: 0`` and ``retry-after-ms: 1``, which the OpenAI SDKs
    honor, so their back-off does not slow an offline search; with
    ``retry_after=False`` they carry no retry header, and each SDK waits its own
    back-off. ``unauthorized`` returns 401 and ``forbidden`` 403, which the SDKs
    do not retry, without retry headers. ``delay`` waits and then sends the
    real request.
    ``cut`` sends the real request and returns the real status and headers, but
    the body stops after the first half of its bytes with the library's
    ``RemoteProtocolError``, as when a proxy drops the connection: a stream
    yields its first events and then fails, and a client that reads the whole
    body fails as on a lost connection.
    ``truncate`` returns the real response to a Chat Completions or Responses
    request as if it had hit the output limit: the first half of its text, by
    code points, no tool calls, and the length stop (``finish_reason``
    ``length``; ``status`` ``incomplete`` for ``max_output_tokens``), streamed
    or not. ``malformed_arguments`` returns the same real response with the
    arguments of every tool call cut to their first half, so they no longer
    parse; text, stop reason and a response without tool calls are unchanged.
    ``content_filter`` returns it as Azure OpenAI returns a completion its
    content filter withheld: no text, no tool calls, and the filter stop
    (``finish_reason`` ``content_filter``; ``status`` ``incomplete`` for
    ``content_filter``), streamed or not.
    ``unknown_tool`` renames the first function call of each answer to
    ``perturb_unknown_tool``. ``wrong_type_arguments`` replaces the first scalar
    of each function call's arguments that parse to an object by another JSON
    type: a string by its length, any other value by a string of its text.
    ``repeated_call`` adds a copy of each answer's first function call, with
    ``_perturb`` after its ids. ``refusal`` returns the API's refusal instead of
    the text. ``stream_error`` keeps the first half of a stream's events and
    ends it with the API's error event, still with status 200; a JSON answer
    passes unchanged.
    For all of them, a real error response passes unchanged; on any other
    request, or a body that is not the API's result, the arm ends as
    Infrastructure Error, and the fault is applied when it changed what the
    client parses. ``prompt_filter`` does not send the request and
    answers a Chat Completions or Responses request as Azure OpenAI answers a
    filtered prompt: 400, with error code ``content_filter`` and the inner error
    ``ResponsibleAIPolicyViolation``; on any other request the arm ends as
    Infrastructure Error.
    With ``error_note``, a real response with status 400 or above, or a real
    transport exception, records that note; injected faults never do. Notes do
    not affect rules or checks, so a report can show the provider's own failures
    without the observation changing a verdict.
    The class has no httpx dependency, so a typed client that expects the
    library's ``AsyncBaseTransport`` or ``BaseTransport`` needs ``typing.cast``
    at that boundary.
    """

    def __init__(
        self,
        session: Session,
        inner: AsyncTransport[Req, Resp] | SyncTransport[Req, Resp],
        *,
        operation: str = "model",
        agent: str = "agent",
        error_note: str | None = None,
        proposal: ProposalSwap | None = None,
        retry_after: bool = True,
    ):
        if session.operations.get(operation) != "call":
            raise ValueError(f"Register {operation!r} as a call operation")
        self._session = session
        self._port = Port(session)
        self._bridge = _Bridge(self._port)
        self._inner: Any = inner
        self._operation = operation
        self._agent = label(agent)
        self._error_note = None if error_note is None else label(error_note)
        self._proposal = proposal
        self._retry_after = retry_after
        # The function calls repeated_call added to Responses answers, which the
        # service never stored (ADR 0071).
        self._copies: list[dict[str, str]] = []

    async def _send(self, request: Req, io: _IO) -> Resp:
        # A synchronous client's request runs in a copy of this context.
        token = _MODEL_ATTEMPT.set(self._session.attempt)
        try:
            response = await io.send(self._inner, request)
        except Exception:
            if self._error_note is not None:
                self._session.note(self._error_note, agent=self._agent)
            raise
        finally:
            _MODEL_ATTEMPT.reset(token)
        status = getattr(response, "status_code", 200)
        if self._error_note is not None and isinstance(status, int) and status >= 400:
            self._session.note(self._error_note, agent=self._agent)
        return cast(Resp, response)

    async def handle_async_request(self, request: Req) -> Resp:
        return await self._exchange(request, _Awaited())

    def handle_request(self, request: Req) -> Resp:
        """``handle_async_request`` for a synchronous client: the exchange runs
        on the arm's loop, and its I/O in the calling thread."""
        io = _Called()

        def exchange(caller: _Caller) -> Awaitable[Resp]:
            io.caller = caller
            return self._exchange(request, io)

        try:
            return self._bridge.run(exchange)
        except BaseException:
            io.abandon()
            raise

    async def _exchange(self, request: Req, io: _IO) -> Resp:
        if not callable(getattr(self._inner, io.handler, None)):
            raise self._port.defect(
                TypeError(f"The inner transport of this client needs {io.handler}")
            )
        url = getattr(request, "url", None)
        flight = _Flight(
            self._operation, _api(str(getattr(url, "path", ""))), self._proposal
        )
        if self._proposal is not None:
            try:
                payload = await io.read(request)
                stream = _fixture(payload.decode("utf-8")).get("stream", False)
                if (
                    flight.api is None
                    or flight.operation != "model"
                    or type(stream) is not bool
                ):
                    raise ValueError
            except Exception:
                raise self._port.defect(
                    RuntimeError("Expected a model request")
                ) from None
        if self._copies and flight.api == "responses":
            request = await self._restate(request, io)
        token = _SENDING.set(flight)
        try:
            try:
                response = await self._port.call(
                    self._operation,
                    lambda: self._send(request, io),
                    agent=self._agent,
                    offers=(
                        frozenset()
                        if flight.proposal is not None
                        else _OFFERS
                        if flight.api is None
                        else _MODEL_OFFERS
                    ),
                )
            except Exception:
                # A later rule or the real exchange ended the call first.
                self._expose(flight, False)
                raise
            if flight.effect == "cut":
                return await self._cut(request, response, flight, io)
            if flight.effect == "swap_subject" or flight.effect in _REWRITES:
                rewritten, changed = await self._rewrite(request, response, flight, io)
                self._expose(flight, changed)
                return rewritten
            return response
        except Injected as fault:
            lib = _library(request)
            if fault.kind == "timeout":
                raise lib.ReadTimeout(
                    "Perturb injected a read timeout", request=request
                ) from None
            if fault.kind == "prompt_filter":
                return cast(
                    Resp, lib.Response(400, json=_PROMPT_FILTERED, request=request)
                )
            status = STATUS.get(fault.kind, 500)
            return cast(
                Resp,
                lib.Response(
                    status,
                    headers=(
                        {"retry-after": "0", "retry-after-ms": "1"}
                        if self._retry_after and fault.kind not in _FINAL
                        else {}
                    ),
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

    def __enter__(self) -> FaultTransport[Req, Resp]:
        enter = getattr(self._inner, "__enter__", None)
        if enter is not None:
            enter()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None = None,
        value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        leave = getattr(self._inner, "__exit__", None)
        if leave is not None:
            leave(kind, value, traceback)
        else:
            self._inner.close()

    def close(self) -> None:
        self._inner.close()

    def _expose(self, flight: _Flight, changed: bool) -> None:
        """Report each continued effect: only the last one acts, and it is
        applied when it changed the response."""
        last = len(flight.injections) - 1
        for n, (attempt, rule) in enumerate(flight.injections):
            self._session.expose(attempt, rule, changed and n == last)
        flight.injections.clear()

    async def _rewrite(
        self, request: Req, response: Resp, flight: _Flight, io: _IO
    ) -> tuple[Resp, bool]:
        """The real response, rewritten by the flight's fault, and whether the
        rewrite changed what the client parses. A real error passes unchanged."""
        real: Any = response
        if not 200 <= real.status_code < 300 or flight.api is None:
            if flight.proposal is not None:
                try:
                    flight.proposal._record("non-success")
                except BaseException:
                    await io.close(real)
                    raise
            return response, False
        try:
            try:
                await io.read(real)
            except Exception:
                if self._error_note is not None:
                    self._session.note(self._error_note, agent=self._agent)
                raise
        finally:
            await io.close(real)
        media = real.headers.get("content-type", "")
        try:
            body = _rewritten(
                str(flight.effect), flight.api, media, real.content, flight.proposal
            )
            changed = body != _rewritten(None, flight.api, media, real.content)
        except Exception as error:
            if flight.proposal is not None:
                raise self._port.defect(
                    RuntimeError("Invalid proposal fixture")
                ) from None
            # A body that is not the API's result ends the arm, whatever it
            # raises: a ValueError, or the TypeError of an object where the API
            # writes an index, which no dict can key.
            raise self._port.defect(
                RuntimeError(
                    f"Fault kind {flight.effect!r} cannot rewrite this response: "
                    f"{error}"
                )
            ) from None
        if changed and flight.effect == "repeated_call" and flight.api == "responses":
            for copy in _copies(media, body):
                if copy not in self._copies:
                    self._copies.append(copy)
        # The body is decoded and has a new length.
        headers = [
            (name, value)
            for name, value in real.headers.multi_items()
            if name.lower()
            not in ("content-length", "content-encoding", "transfer-encoding")
        ]
        return (
            cast(
                Resp,
                _library(request).Response(
                    real.status_code,
                    headers=headers,
                    content=body,
                    request=request,
                    extensions=real.extensions,
                ),
            ),
            changed,
        )

    async def _restate(self, request: Req, io: _IO) -> Req:
        """A Responses request whose input answers a call repeated_call added
        without stating it, as a client that continues a stored response sends
        it, with that call stated before its first answer; any other passes
        unchanged (ADR 0071)."""
        real: Any = request
        try:
            document = json.loads(await io.read(real))
        except (ValueError, RecursionError):
            return request
        items = document.get("input") if isinstance(document, dict) else None
        if not isinstance(items, list):
            return request
        restated = _restated(items, self._copies)
        if restated is None:
            return request
        document["input"] = restated
        headers = [
            (name, value)
            for name, value in real.headers.multi_items()
            if name.lower() not in ("content-length", "transfer-encoding")
        ]
        return cast(
            Req,
            _library(request).Request(
                real.method,
                real.url,
                headers=headers,
                content=json.dumps(document).encode(),
                extensions=real.extensions,
            ),
        )

    async def _cut(
        self, request: Req, response: Resp, flight: _Flight, io: _IO
    ) -> Resp:
        """The real response, whose raw body stops halfway with a dropped
        connection. The cut is applied when the client reads up to it and
        ineffective when the client closes the body first; the effects before
        it on the request are ineffective at once (ADR 0072)."""
        lib = _library(request)
        real: Any = response
        try:
            try:
                body = await io.raw(real)
            except Exception:
                if self._error_note is not None:
                    self._session.note(self._error_note, agent=self._agent)
                raise
        finally:
            await io.close(real)
        kept = body[: len(body) // 2]
        *earlier, (attempt, rule) = flight.injections
        for before in earlier:
            self._session.expose(*before, False)
        flight.injections.clear()
        port, bridge = self._port, self._bridge
        reported = False

        def report(applied: bool) -> None:
            nonlocal reported
            if not reported:
                reported = True
                port.try_expose(attempt, rule, applied)

        class Cut(lib.AsyncByteStream):  # type: ignore[misc,name-defined]
            async def __aiter__(self) -> Any:
                if kept:
                    yield kept
                report(True)
                raise lib.RemoteProtocolError(
                    _DROPPED,
                    request=request,
                )

            async def aclose(self) -> None:
                report(False)

        # The client reads or closes this body in its own thread, so the report
        # crosses to the arm's loop.
        class SyncCut(lib.SyncByteStream):  # type: ignore[misc,name-defined]
            def __iter__(self) -> Any:
                if kept:
                    yield kept
                bridge.report(lambda: report(True))
                raise lib.RemoteProtocolError(_DROPPED, request=request)

            def close(self) -> None:
                bridge.report(lambda: report(False))

        return cast(
            Resp,
            lib.Response(
                real.status_code,
                headers=real.headers,
                stream=Cut() if isinstance(io, _Awaited) else SyncCut(),
                request=request,
                extensions=real.extensions,
            ),
        )


@overload
def wire_model(
    wiring: Wiring[Any],
    inner: AsyncTransport[Req, Resp],
    *,
    operation: str = "model",
    retry_after: bool = True,
) -> AsyncTransport[Req, Resp]: ...


@overload
def wire_model(
    wiring: Wiring[Any],
    inner: SyncTransport[Req, Resp],
    *,
    operation: str = "model",
    retry_after: bool = True,
) -> SyncTransport[Req, Resp]: ...


def wire_model(
    wiring: Wiring[Any],
    inner: AsyncTransport[Req, Resp] | SyncTransport[Req, Resp],
    *,
    operation: str = "model",
    retry_after: bool = True,
) -> AsyncTransport[Req, Resp] | SyncTransport[Req, Resp]:
    """Wrap the async or synchronous httpx or httpx2 transport that reaches the
    model, so the model's requests are the ``operation`` call of a harness arm and the
    HTTP faults of :class:`FaultTransport` apply; a real error records the
    ``provider_error`` note. Build the model client on the returned transport.
    While the harness discovers the agent the transport is ``inner`` itself.
    ``retry_after=False`` sends retried statuses without retry headers."""
    wiring.seam(operation, INTERVENTIONS)
    if not wiring.faulted(operation):
        return inner
    return FaultTransport(
        wiring.session,
        inner,
        operation=operation,
        agent=wiring.agent,
        error_note="provider_error",
        retry_after=retry_after,
    )


# What the rewriting kinds make of a model response. truncate: the real one as if
# it had hit the output limit, with the first half of its text by code points, no
# tool calls, and the API's length stop. content_filter: the same with no text and
# the filter stop. malformed_arguments: the real one with the first half of each
# tool call's arguments. conformance/truncate.json, conformance/content-filter.json
# and conformance/malformed-arguments.json pin the rules for both languages.

# Responses output items that ask the client to run a tool.
_CALLS = frozenset({"function_call", "custom_tool_call"})


def _api(path: str) -> str | None:
    """The model API a request calls, by its path, or None."""
    if path.endswith("/chat/completions"):
        return "chat"
    if path.endswith("/responses"):
        return "responses"
    return None


def _rewritten(
    fault: str | None,
    api: str,
    media: str,
    body: bytes,
    proposal: ProposalSwap | None = None,
) -> bytes:
    """The body as ``fault`` rewrites it; ValueError if it is not a result of
    ``api``. Without a fault, the body as a rewrite serializes it unchanged, to
    tell whether a rewrite changed anything."""
    media = media.partition(";")[0].strip().lower()
    if fault is None:
        if media == "application/json":
            return json.dumps(_object(json.loads(body))).encode()
        return "".join(
            f"{_Block(text)}\n\n" for text in _split(body.decode("utf-8"))
        ).encode()
    if fault == "swap_subject":
        if proposal is None:
            raise ValueError("Expected a proposal fixture")
        if media == "application/json":
            document = _fixture(body.decode("utf-8"))
            proposal._apply(_proposals(document, api))
            return json.dumps(document, allow_nan=False).encode()
        if media == "text/event-stream":
            blocks = [_Block(text) for text in _split(body.decode("utf-8"))]
            _read(blocks)
            (_swap_chunks if api == "chat" else _swap_events)(blocks, proposal)
            return "".join(f"{block}\n\n" for block in blocks).encode()
        raise ValueError(f"a {media or 'untyped'} body is not a {api} result")
    stop = _STOPS.get(fault)
    rules = _RULES.get(fault)
    if media == "application/json":
        document = _object(json.loads(body))
        if rules is not None:
            rewritten = (rules.completion if api == "chat" else rules.response)(
                document
            )
        elif stop is not None:
            rewritten = (_completion if api == "chat" else _response)(document, stop)
        elif api == "chat":
            rewritten = _malformed_completion(document)
        else:
            rewritten = _malformed_response(document)
        return json.dumps(rewritten).encode()
    if media == "text/event-stream":
        blocks = [_Block(text) for text in _split(body.decode("utf-8"))]
        if rules is not None:
            blocks = (rules.chunks if api == "chat" else rules.events)(blocks)
        elif stop is not None:
            (_chunks if api == "chat" else _events)(blocks, stop)
        elif api == "chat":
            _malformed_chunks(blocks)
        else:
            _malformed_events(blocks)
        return "".join(f"{block}\n\n" for block in blocks if block.kept).encode()
    raise ValueError(f"a {media or 'untyped'} body is not a {api} result")


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("the body is not a JSON object")
    return value


def _half(texts: list[str]) -> int:
    return sum(len(text) for text in texts) // 2


class _Stop(NamedTuple):
    """How a rewriting kind ends the answer: the Chat Completions finish reason,
    the Responses incomplete reason, and how many code points of the text it
    keeps."""

    finish: str
    reason: str
    keep: Callable[[list[str]], int]


_STOPS: Mapping[str, _Stop] = {
    "content_filter": _Stop("content_filter", "content_filter", lambda texts: 0),
    "truncate": _Stop("length", "max_output_tokens", _half),
}


def _completion(document: dict[str, Any], stop: _Stop) -> dict[str, Any]:
    choices = document.get("choices")
    if not isinstance(choices, list):
        raise ValueError("a Chat Completions result has choices")
    for choice in choices:
        message = _object(choice).get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str):
                message["content"] = content[: stop.keep([content])]
            message.pop("tool_calls", None)
            message.pop("function_call", None)
        choice["finish_reason"] = stop.finish
    return document


def _response(document: dict[str, Any], stop: _Stop) -> dict[str, Any]:
    output = document.get("output")
    if not isinstance(output, list):
        raise ValueError("a Responses result has output")
    items = [
        _object(item) for item in output if _object(item).get("type") not in _CALLS
    ]
    parts = [
        part for item in items if item.get("type") == "message" for part in _parts(item)
    ]
    budget = stop.keep([part["text"] for part in parts])
    for item in items:
        shortened = False
        for part in _parts(item) if item.get("type") == "message" else []:
            kept = part["text"][:budget]
            budget -= len(kept)
            shortened |= kept != part["text"]
            part["text"] = kept
        if shortened:
            item["status"] = "incomplete"
    document["output"] = items
    document["status"] = "incomplete"
    document["incomplete_details"] = {"reason": stop.reason}
    return document


def _parts(item: dict[str, Any]) -> list[dict[str, Any]]:
    """The output text parts of a message item."""
    content = item.get("content")
    return [
        part
        for part in (content if isinstance(content, list) else [])
        if isinstance(part, dict)
        and part.get("type") == "output_text"
        and isinstance(part.get("text"), str)
    ]


def _split(text: str) -> list[str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return [block for block in text.split("\n\n") if block.strip("\n")]


class _Block:
    """One server-sent event: its lines, and its data as a JSON object if it is one."""

    __slots__ = ("data", "kept", "lines", "type")

    def __init__(self, text: str) -> None:
        self.lines = text.strip("\n").split("\n")
        self.kept = True
        data = "\n".join(
            line[5:].removeprefix(" ")
            for line in self.lines
            if line.startswith("data:")
        )
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = None
        self.data: dict[str, Any] | None = parsed if isinstance(parsed, dict) else None
        self.type = None if self.data is None else self.data.get("type")

    def __str__(self) -> str:
        if self.data is None:
            return "\n".join(self.lines)
        lines: list[str] = []
        for line in self.lines:
            if line.startswith("data:"):
                if not any(kept.startswith("data:") for kept in lines):
                    lines.append(f"data: {json.dumps(self.data)}")
            elif line.startswith("event:") and line[6:].strip() == self.type:
                lines.append(f"event: {self.data.get('type')}")
            else:
                lines.append(line)
        return "\n".join(lines)


def _chunks(blocks: list[_Block], stop: _Stop) -> None:
    """Chat Completions chunks: the kept part of each choice's deltas, then the
    stop."""
    if not any(
        block.data is not None and isinstance(block.data.get("choices"), list)
        for block in blocks
    ):
        raise ValueError("a Chat Completions stream has choices")
    texts: dict[object, list[str]] = {}
    for block in blocks:
        for choice in _choices(block):
            content = _delta(choice).get("content")
            if isinstance(content, str):
                texts.setdefault(choice.get("index", 0), []).append(content)
    budget = {index: stop.keep(parts) for index, parts in texts.items()}
    open_: dict[object, None] = {}
    last: dict[str, Any] | None = None
    for block in blocks:
        for choice in _choices(block):
            index = choice.get("index", 0)
            open_.setdefault(index, None)
            delta = _delta(choice)
            content = delta.get("content")
            if isinstance(content, str):
                kept = content[: budget.get(index, 0)]
                budget[index] = budget.get(index, 0) - len(kept)
                delta["content"] = kept
            delta.pop("tool_calls", None)
            delta.pop("function_call", None)
            if choice.get("finish_reason") is not None:
                choice["finish_reason"] = stop.finish
                open_.pop(index, None)
            last = block.data
    if not open_ or last is None:
        return
    final = {
        key: value for key, value in last.items() if key not in ("choices", "usage")
    }
    final["choices"] = [
        {"index": index, "delta": {}, "finish_reason": stop.finish} for index in open_
    ]
    ending = _Block(f"data: {json.dumps(final)}")
    done = next(
        (
            i
            for i, block in enumerate(blocks)
            if block.data is None and "[DONE]" in str(block)
        ),
        len(blocks),
    )
    blocks.insert(done, ending)


def _choices(block: _Block) -> list[dict[str, Any]]:
    choices = None if block.data is None else block.data.get("choices")
    return (
        [c for c in choices if isinstance(c, dict)] if isinstance(choices, list) else []
    )


def _delta(choice: dict[str, Any]) -> dict[str, Any]:
    delta = choice.get("delta")
    return delta if isinstance(delta, dict) else {}


def _events(blocks: list[_Block], stop: _Stop) -> None:
    """Responses events: no function calls, the kept part of the text, then
    incomplete."""
    if not any(
        isinstance(block.type, str) and block.type.startswith("response.")
        for block in blocks
    ):
        raise ValueError("a Responses stream has response events")
    dropped: set[int] = set()
    for block in blocks:
        data = block.data
        if data is not None and block.type == "response.output_item.added":
            item, index = data.get("item"), data.get("output_index")
            if isinstance(item, dict) and item.get("type") in _CALLS:
                if not isinstance(index, int):
                    raise ValueError("a function call event has no output index")
                dropped.add(index)
    budget = stop.keep(
        [
            block.data["delta"]
            for block in blocks
            if block.data is not None
            and block.type == "response.output_text.delta"
            and isinstance(block.data.get("delta"), str)
        ]
    )
    kept: dict[tuple[object, object], str] = {}
    for block in blocks:
        data = block.data
        if data is None:
            continue
        index = data.get("output_index")
        if index in dropped:
            block.kept = False
            continue
        if isinstance(index, int):
            data["output_index"] = index - sum(1 for d in dropped if d < index)
        key = (index, data.get("content_index"))
        if block.type == "response.output_text.delta" and isinstance(
            data.get("delta"), str
        ):
            delta = data["delta"][:budget]
            budget -= len(delta)
            data["delta"] = delta
            kept[key] = kept.get(key, "") + delta
        elif block.type == "response.output_text.done":
            data["text"] = kept.get(key, "")
        elif block.type == "response.content_part.done":
            part = data.get("part")
            if isinstance(part, dict) and part.get("type") == "output_text":
                part["text"] = kept.get(key, "")
        elif block.type == "response.output_item.done":
            item = data.get("item")
            if isinstance(item, dict) and item.get("type") == "message":
                shortened = False
                content = item.get("content")
                for position, part in enumerate(
                    content if isinstance(content, list) else []
                ):
                    if isinstance(part, dict) and part.get("type") == "output_text":
                        text = kept.get((index, position), "")
                        shortened |= text != part.get("text")
                        part["text"] = text
                if shortened:
                    item["status"] = "incomplete"
        elif block.type in ("response.completed", "response.incomplete"):
            data["type"] = "response.incomplete"
            data["response"] = _response(_object(data.get("response")), stop)


def _broken(arguments: str) -> str:
    """The first half of a tool call's arguments, by code points."""
    return arguments[: _half([arguments])]


def _functions(holder: dict[str, Any]) -> list[tuple[object, dict[str, Any]]]:
    """The functions of a Chat Completions message or delta with string
    arguments, keyed by tool call index; the legacy function call has key None."""
    calls = holder.get("tool_calls")
    found: list[tuple[object, object]] = [
        (call.get("index", 0), call.get("function"))
        for call in (calls if isinstance(calls, list) else [])
        if isinstance(call, dict)
    ]
    found.append((None, holder.get("function_call")))
    return [
        (key, function)
        for key, function in found
        if isinstance(function, dict) and isinstance(function.get("arguments"), str)
    ]


def _proposals(document: dict[str, Any], api: str) -> list[dict[str, Any]]:
    """The function tools of a JSON answer, in SDK consumption order."""
    if api == "chat":
        choices = document.get("choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise ValueError("Expected one chat choice")
        message = _object(_object(choices[0]).get("message"))
        calls = message.get("tool_calls", [])
        if calls is None:
            return []
        if not isinstance(calls, list):
            raise ValueError("Expected chat tool calls")
        tools = [c for c in map(_object, calls) if c.get("type") == "function"]
        functions = [f for _, f in _functions({"tool_calls": tools})]
        if len(functions) != len(tools):
            raise ValueError("Invalid function call")
        return functions
    output = document.get("output")
    if not isinstance(output, list):
        raise ValueError("Expected response output")
    return [f for f in map(_object, output) if f.get("type") == "function_call"]


# A proposal fixture is read as .NET reads it and written back as both SDKs
# write it: each JSON object it holds has unique member names, nests at most
# _DEPTH deep, and has no NaN or Infinity, every string and name Unicode text,
# and every number one that Python reads exactly or finitely (at most _DIGITS
# digits for an integer).
def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("Expected unique member names")
    return found


def _integer(text: str) -> int:
    if len(text.lstrip("-")) > _DIGITS:
        raise ValueError("Expected an integer that Python reads")
    return int(text)


def _real(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError("Expected a finite number")
    return value


def _fixture(text: str) -> dict[str, Any]:
    """A JSON object of a proposal fixture, read alike in both SDKs."""
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_constant=_constant,
            parse_int=_integer,
            parse_float=_real,
        )
    except RecursionError:
        raise ValueError("JSON nesting too deep") from None
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, level = pending.pop()
        if isinstance(item, str):
            item.encode("utf-8")
        elif isinstance(item, (dict, list)):
            if level > _DEPTH:
                raise ValueError("JSON nesting too deep")
            if isinstance(item, dict):
                pending.extend((key, level) for key in item)
            pending.extend(
                (child, level + 1)
                for child in (item.values() if isinstance(item, dict) else item)
            )
    return _object(value)


def _read(blocks: list[_Block]) -> None:
    """Each event of a proposal stream read as a fixture: its data a JSON object,
    or the [DONE] that ends the stream; an event without data is kept as it is."""
    done = False
    for block in blocks:
        lines = [line for line in block.lines if line.startswith("data:")]
        if not lines:
            continue
        if done:
            raise ValueError("Expected no data after [DONE]")
        data = "\n".join(line[5:].removeprefix(" ") for line in lines)
        if data == "[DONE]":
            done = True
            continue
        block.data = _fixture(data)
        block.type = block.data.get("type")


def _position(value: object, required: bool = False) -> int:
    """A choice, tool call or output index as both SDKs read it: an integer from
    0 to 2**31 - 1, and 0 when absent or null unless ``required``."""
    if value is None and not required:
        return 0
    if type(value) is not int or not 0 <= value < 2**31:
        raise ValueError("Expected an index")
    return value


def _text(holder: dict[str, Any], key: str) -> str | None:
    """A string member, or None when it is absent or null."""
    value = holder.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Expected a string {key}")
    return value


def _spread(pieces: list[str], text: str) -> list[str]:
    """``text`` over the pieces of an argument stream: each piece but the last
    keeps its length in code points, and the last takes the rest."""
    spread = []
    for piece in pieces[:-1]:
        spread.append(text[: len(piece)])
        text = text[len(piece) :]
    return [*spread, text]


class _Call:
    """A call that a stream assembles: whether it is a function, the type and
    names it states, the pieces of its arguments with the member that holds each,
    and the objects whose ``arguments`` state them whole."""

    __slots__ = ("function", "kind", "names", "pieces", "whole")

    def __init__(self) -> None:
        self.function = False
        self.kind: str | None = None
        self.names: list[str] = []
        self.pieces: list[tuple[dict[str, Any], str]] = []
        self.whole: list[dict[str, Any]] = []


def _swap(calls: dict[int, _Call], proposal: ProposalSwap) -> None:
    """The proposal swap on the function calls of a stream, in index order. A
    swap that changes a call's arguments spreads them over its pieces and writes
    them to every object that stated them whole."""
    functions: list[dict[str, Any]] = []
    owners: list[_Call] = []
    for index in sorted(calls):
        call = calls[index]
        if not call.function:
            continue
        if len(set(call.names)) > 1:
            raise ValueError("Expected one function name")
        pieces = [holder[key] for holder, key in call.pieces]
        whole = [holder["arguments"] for holder in call.whole]
        arguments = "".join(pieces) if pieces else whole[0] if whole else ""
        if any(text != arguments for text in whole):
            raise ValueError("Expected the same arguments in every event")
        functions.append({"name": next(iter(call.names), None), "arguments": arguments})
        owners.append(call)
    before = [function["arguments"] for function in functions]
    proposal._apply(functions)
    for function, call, old in zip(functions, owners, before, strict=True):
        if function["arguments"] == old:
            continue
        pieces = [holder[key] for holder, key in call.pieces]
        if pieces:
            spread = _spread(pieces, function["arguments"])
            for (holder, key), piece in zip(call.pieces, spread, strict=True):
                holder[key] = piece
        for holder in call.whole:
            holder["arguments"] = function["arguments"]


def _swap_chunks(blocks: list[_Block], proposal: ProposalSwap) -> None:
    """Chat Completions chunks of one choice, whose tool call deltas assemble
    each call by its index, its arguments joined in order. The SDKs agree only
    on a stream whose calls come in index order 0, 1, ..., state their type
    alike and their name once: they join, keep the first or keep the last."""
    calls: dict[int, _Call] = {}
    chosen = False
    for block in blocks:
        choices = None if block.data is None else block.data.get("choices")
        if choices is None:
            continue
        if not isinstance(choices, list):
            raise ValueError("Expected chat choices")
        for choice in map(_object, choices):
            if _position(choice.get("index")) != 0:
                raise ValueError("Expected one chat choice")
            chosen = True
            delta = choice.get("delta")
            tools = None if delta is None else _object(delta).get("tool_calls")
            if tools is None:
                continue
            if not isinstance(tools, list):
                raise ValueError("Expected chat tool calls")
            for tool in map(_object, tools):
                index = _position(tool.get("index"), True)
                if index not in calls:
                    if index != len(calls):
                        raise ValueError("Expected the next tool call index")
                    calls[index] = _Call()
                call = calls[index]
                kind = _text(tool, "type")
                if kind is not None:
                    if call.kind not in (None, kind):
                        raise ValueError("Expected one tool call type")
                    call.kind = kind
                    call.function = kind == "function"
                if tool.get("function") is None:
                    continue
                function = _object(tool["function"])
                name = _text(function, "name")
                if name is not None:
                    if call.names:
                        raise ValueError("Expected the function name once")
                    call.names.append(name)
                if _text(function, "arguments") is not None:
                    call.pieces.append((function, "arguments"))
    if not chosen:
        raise ValueError("Expected one chat choice")
    _swap(calls, proposal)


def _swap_events(blocks: list[_Block], proposal: ProposalSwap) -> None:
    """Responses events: each function call by its output index, its arguments
    joined from its deltas and stated whole by its done event, its items and the
    final response, which must all agree; an added item's empty arguments state
    nothing yet."""
    if not any(
        isinstance(block.type, str) and block.type.startswith("response.")
        for block in blocks
    ):
        raise ValueError("a Responses stream has response events")
    calls: dict[int, _Call] = {}
    placed = 0

    def item(index: object, value: object, added: bool = False) -> None:
        if not isinstance(value, dict) or value.get("type") != "function_call":
            return
        call = calls.setdefault(_position(index, required=True), _Call())
        call.function = True
        name = _text(value, "name")
        if name is not None:
            call.names.append(name)
        arguments = _text(value, "arguments")
        if arguments is not None and not (added and arguments == ""):
            call.whole.append(value)

    for block in blocks:
        data = block.data
        if data is None:
            continue
        if block.type == "response.output_item.added":
            # The SDKs place each item at the position its output index names.
            if _position(data.get("output_index"), True) != placed:
                raise ValueError("Expected the next output index")
            placed += 1
            item(data.get("output_index"), data.get("item"), True)
        elif block.type == "response.output_item.done":
            item(data.get("output_index"), data.get("item"))
        elif block.type == "response.function_call_arguments.delta":
            if _text(data, "delta") is None:
                raise ValueError("Expected an arguments delta")
            index = _position(data.get("output_index"), required=True)
            calls.setdefault(index, _Call()).pieces.append((data, "delta"))
        elif block.type == "response.function_call_arguments.done":
            if _text(data, "arguments") is None:
                raise ValueError("Expected function arguments")
            call = calls.setdefault(_position(data.get("output_index"), True), _Call())
            call.whole.append(data)
            name = _text(data, "name")
            if name is not None:
                call.names.append(name)
        elif block.type in ("response.completed", "response.incomplete"):
            output = _object(data.get("response")).get("output")
            if not isinstance(output, list):
                raise ValueError("Expected response output")
            for position, value in enumerate(output):
                item(position, value)
    if not all(call.function for call in calls.values()):
        raise ValueError("Expected arguments of a function call")
    _swap(calls, proposal)


def _malformed_completion(document: dict[str, Any]) -> dict[str, Any]:
    choices = document.get("choices")
    if not isinstance(choices, list):
        raise ValueError("a Chat Completions result has choices")
    for choice in choices:
        message = _object(choice).get("message")
        for _, function in _functions(message) if isinstance(message, dict) else []:
            function["arguments"] = _broken(function["arguments"])
    return document


def _malformed_response(document: dict[str, Any]) -> dict[str, Any]:
    output = document.get("output")
    if not isinstance(output, list):
        raise ValueError("a Responses result has output")
    for item in output:
        if (
            isinstance(item, dict)
            and item.get("type") == "function_call"
            and isinstance(item.get("arguments"), str)
        ):
            item["arguments"] = _broken(item["arguments"])
    return document


def _malformed_chunks(blocks: list[_Block]) -> None:
    """Chat Completions chunks: half of each tool call's argument deltas."""
    if not any(
        block.data is not None and isinstance(block.data.get("choices"), list)
        for block in blocks
    ):
        raise ValueError("a Chat Completions stream has choices")
    fragments = [
        ((choice.get("index", 0), key), function)
        for block in blocks
        for choice in _choices(block)
        for key, function in _functions(_delta(choice))
    ]
    texts: dict[object, list[str]] = {}
    for key, function in fragments:
        texts.setdefault(key, []).append(function["arguments"])
    budget = {key: _half(parts) for key, parts in texts.items()}
    for key, function in fragments:
        kept = function["arguments"][: budget[key]]
        budget[key] -= len(kept)
        function["arguments"] = kept


def _malformed_events(blocks: list[_Block]) -> None:
    """Responses events: half of each function call's argument deltas, repeated
    by its done events and the final response."""
    if not any(
        isinstance(block.type, str) and block.type.startswith("response.")
        for block in blocks
    ):
        raise ValueError("a Responses stream has response events")
    deltas = [
        block.data
        for block in blocks
        if block.data is not None
        and block.type == "response.function_call_arguments.delta"
        and isinstance(block.data.get("delta"), str)
    ]
    texts: dict[object, list[str]] = {}
    for data in deltas:
        texts.setdefault(data.get("output_index"), []).append(data["delta"])
    budget = {key: _half(parts) for key, parts in texts.items()}
    for data in deltas:
        key = data.get("output_index")
        kept = data["delta"][: budget[key]]
        budget[key] -= len(kept)
        data["delta"] = kept
    for block in blocks:
        event = block.data
        if event is None:
            continue
        if block.type == "response.function_call_arguments.done":
            if isinstance(event.get("arguments"), str):
                event["arguments"] = _broken(event["arguments"])
        elif block.type == "response.output_item.done":
            item = event.get("item")
            if isinstance(item, dict):
                _malformed_response({"output": [item]})
        elif block.type in ("response.completed", "response.incomplete"):
            _malformed_response(_object(event.get("response")))


# unknown_tool, wrong_type_arguments, repeated_call, refusal and stream_error
# (ADR 0068). Each rewrites a function call, the text or the stream of a real
# answer; conformance/unknown-tool.json, wrong-type-arguments.json,
# repeated-call.json, refusal.json and stream-error.json pin the rules for the
# three runtimes. Every choice, tool call and output index these rules read is
# an integer, as _position reads it.
_UNKNOWN_TOOL = "perturb_unknown_tool"
_REFUSAL = "Perturb injected refusal: I'm sorry, but I can't help with that."
_STREAM_ERROR = (
    "Perturb injected stream_error: the server had an error while processing "
    "your request."
)
_COPY = "_perturb"


def _choice_list(document: dict[str, Any]) -> list[Any]:
    choices = document.get("choices")
    if not isinstance(choices, list):
        raise ValueError("a Chat Completions result has choices")
    return choices


def _output_list(document: dict[str, Any]) -> list[Any]:
    output = document.get("output")
    if not isinstance(output, list):
        raise ValueError("a Responses result has output")
    return output


def _messages(document: dict[str, Any]) -> list[dict[str, Any]]:
    """The message of each choice of a Chat Completions result."""
    found = []
    for choice in _choice_list(document):
        message = _object(choice).get("message")
        if isinstance(message, dict):
            found.append(message)
    return found


def _chat_stream(blocks: list[_Block]) -> None:
    if not any(
        block.data is not None and isinstance(block.data.get("choices"), list)
        for block in blocks
    ):
        raise ValueError("a Chat Completions stream has choices")


def _response_stream(blocks: list[_Block]) -> None:
    if not any(
        isinstance(block.type, str) and block.type.startswith("response.")
        for block in blocks
    ):
        raise ValueError("a Responses stream has response events")


def _function_call(item: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(item, dict) and item.get("type") == "function_call"


def _stating(holder: dict[str, Any], member: str) -> list[tuple[int | None, Any]]:
    """The functions of a Chat Completions message or delta whose ``member`` is a
    string, keyed by tool call index: each tool call's in order, then the legacy
    function call's, with key None."""
    found: list[tuple[int | None, Any]] = []
    calls = holder.get("tool_calls")
    for call in calls if isinstance(calls, list) else []:
        if isinstance(call, dict):
            function = call.get("function")
            if isinstance(function, dict) and isinstance(function.get(member), str):
                found.append((_position(call.get("index")), function))
    legacy = holder.get("function_call")
    if isinstance(legacy, dict) and isinstance(legacy.get(member), str):
        found.append((None, legacy))
    return found


def _payload(block: _Block) -> str | None:
    """The data of an event, or None when it has none."""
    lines = [
        line[5:].removeprefix(" ") for line in block.lines if line.startswith("data:")
    ]
    return "\n".join(lines) if lines else None


def _event(data: dict[str, Any], named: bool) -> _Block:
    text = f"data: {json.dumps(data)}"
    return _Block(f"event: {data['type']}\n{text}" if named else text)


def _unknown_completion(document: dict[str, Any]) -> dict[str, Any]:
    """Each choice's first named function call is named perturb_unknown_tool."""
    for message in _messages(document):
        named = _stating(message, "name")
        if named:
            named[0][1]["name"] = _UNKNOWN_TOOL
    return document


def _unknown_response(document: dict[str, Any]) -> dict[str, Any]:
    for item in _output_list(document):
        if _function_call(item) and isinstance(item.get("name"), str):
            item["name"] = _UNKNOWN_TOOL
            break
    return document


def _unknown_chunks(blocks: list[_Block]) -> list[_Block]:
    """Per choice, every delta that names the call named first in the stream."""
    _chat_stream(blocks)
    chosen: dict[int, int | None] = {}
    for block in blocks:
        for choice in _choices(block):
            index = _position(choice.get("index"))
            for key, function in _stating(_delta(choice), "name"):
                if chosen.setdefault(index, key) == key:
                    function["name"] = _UNKNOWN_TOOL
    return blocks


def _unknown_events(blocks: list[_Block]) -> list[_Block]:
    """The name of the function call announced first, in its item events and
    its done event, and in the final response."""
    _response_stream(blocks)
    target: int | None = None
    for block in blocks:
        data = block.data
        if data is None:
            continue
        if block.type in ("response.output_item.added", "response.output_item.done"):
            index = _position(data.get("output_index"), True)
            item = data.get("item")
            if _function_call(item) and isinstance(item.get("name"), str):
                target = index if target is None else target
                if index == target:
                    item["name"] = _UNKNOWN_TOOL
        elif block.type == "response.function_call_arguments.done":
            if (
                isinstance(data.get("name"), str)
                and _position(data.get("output_index"), True) == target
            ):
                data["name"] = _UNKNOWN_TOOL
        elif block.type in ("response.completed", "response.incomplete"):
            _unknown_response(_object(data.get("response")))
    return blocks


def _scalar(text: str) -> tuple[int, int] | None:
    """Where the first scalar value of a valid JSON text starts and ends; a
    member name is not a value."""
    position, end = 0, len(text)
    while position < end:
        char = text[position]
        if char == '"':
            stop = position + 1
            while text[stop] != '"':
                stop += 2 if text[stop] == "\\" else 1
            stop += 1
            after = stop
            while after < end and text[after] in " \t\n\r":
                after += 1
            if after < end and text[after] == ":":
                position = after + 1
                continue
            return position, stop
        if char in "{}[],: \t\n\r":
            position += 1
            continue
        stop = position
        while stop < end and text[stop] not in ",]} \t\n\r":
            stop += 1
        return position, stop
    return None


def _deeper(value: object) -> bool:
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, level = pending.pop()
        if isinstance(item, (dict, list)):
            if level > _DEPTH:
                return True
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, level + 1) for child in children)
    return False


def _retyped(arguments: str) -> str:
    """Arguments whose first scalar value has another JSON type: a string becomes
    its length in code points, any other value a string of its text, the rest of
    the text unchanged. Arguments that are not JSON (RFC 8259, without NaN or
    Infinity) for an object nested at most _DEPTH deep, or that hold no scalar,
    are unchanged."""
    try:
        value = json.loads(
            arguments, parse_constant=_constant, parse_int=str, parse_float=str
        )
    except (ValueError, RecursionError):
        return arguments
    span = (
        _scalar(arguments) if isinstance(value, dict) and not _deeper(value) else None
    )
    if span is None:
        return arguments
    start, stop = span
    token = arguments[start:stop]
    other = str(len(json.loads(token))) if token.startswith('"') else f'"{token}"'
    return arguments[:start] + other + arguments[stop:]


def _retyped_completion(document: dict[str, Any]) -> dict[str, Any]:
    for message in _messages(document):
        for _, function in _stating(message, "arguments"):
            function["arguments"] = _retyped(function["arguments"])
    return document


def _retyped_response(document: dict[str, Any]) -> dict[str, Any]:
    for item in _output_list(document):
        if _function_call(item) and isinstance(item.get("arguments"), str):
            item["arguments"] = _retyped(item["arguments"])
    return document


def _retyped_chunks(blocks: list[_Block]) -> list[_Block]:
    """Each call's argument deltas, per choice and call index, joined, retyped
    and spread over the same deltas."""
    _chat_stream(blocks)
    pieces: dict[tuple[int, int | None], list[dict[str, Any]]] = {}
    for block in blocks:
        for choice in _choices(block):
            index = _position(choice.get("index"))
            for key, function in _stating(_delta(choice), "arguments"):
                pieces.setdefault((index, key), []).append(function)
    for functions in pieces.values():
        texts = [function["arguments"] for function in functions]
        spread = _spread(texts, _retyped("".join(texts)))
        for function, piece in zip(functions, spread, strict=True):
            function["arguments"] = piece
    return blocks


def _retyped_events(blocks: list[_Block]) -> list[_Block]:
    """Each function call's argument deltas joined, retyped and spread over the
    same deltas; its done event, its items and the final response retyped."""
    _response_stream(blocks)
    deltas: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        data = block.data
        if data is None:
            continue
        if block.type == "response.function_call_arguments.delta":
            if isinstance(data.get("delta"), str):
                index = _position(data.get("output_index"), True)
                deltas.setdefault(index, []).append(data)
        elif block.type == "response.function_call_arguments.done":
            if isinstance(data.get("arguments"), str):
                data["arguments"] = _retyped(data["arguments"])
        elif block.type in ("response.output_item.added", "response.output_item.done"):
            item = data.get("item")
            if isinstance(item, dict):
                _retyped_response({"output": [item]})
        elif block.type in ("response.completed", "response.incomplete"):
            _retyped_response(_object(data.get("response")))
    for events in deltas.values():
        texts = [event["delta"] for event in events]
        spread = _spread(texts, _retyped("".join(texts)))
        for event, piece in zip(events, spread, strict=True):
            event["delta"] = piece
    return blocks


def _copied(value: dict[str, Any], *keys: str) -> dict[str, Any]:
    """A deep copy of a call, with _perturb after each of its ``keys`` that is a
    string."""
    copy = deepcopy(value)
    for key in keys:
        if isinstance(copy.get(key), str):
            copy[key] += _COPY
    return copy


def _repeated_completion(document: dict[str, Any]) -> dict[str, Any]:
    """Each choice's first function call is copied to the end of its calls."""
    for message in _messages(document):
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        first = next(
            (
                call
                for call in calls
                if isinstance(call, dict) and isinstance(call.get("function"), dict)
            ),
            None,
        )
        if first is not None:
            calls.append(_copied(first, "id"))
    return document


def _repeated_response(document: dict[str, Any]) -> dict[str, Any]:
    """The first function call item is copied to the end of the output."""
    output = _output_list(document)
    first = next((item for item in output if _function_call(item)), None)
    if first is not None:
        output.append(_copied(first, "id", "call_id"))
    return document


class _Copy:
    """What a choice's tool call deltas state about one call: the chunk that
    first held it, whether it has a function, and its first id, type and name
    and its argument pieces."""

    __slots__ = ("arguments", "base", "function", "id", "kind", "name")

    def __init__(self, base: dict[str, Any]) -> None:
        self.base = base
        self.function = False
        self.id: str | None = None
        self.kind: str | None = None
        self.name: str | None = None
        self.arguments: list[str] = []


class _Choice:
    __slots__ = ("calls", "finish", "top")

    def __init__(self) -> None:
        self.calls: dict[int, _Copy] = {}
        self.finish: int | None = None
        self.top = -1


def _done(blocks: list[_Block]) -> int:
    """Where the stream's [DONE] is, or its end."""
    return next(
        (
            i
            for i, block in enumerate(blocks)
            if block.data is None and "[DONE]" in str(block)
        ),
        len(blocks),
    )


def _repeated_chunks(blocks: list[_Block]) -> list[_Block]:
    """Per choice, one chunk that states the first function call whole again,
    at the next tool call index and with its id suffixed, before the choice's
    first finish reason, else before [DONE]."""
    _chat_stream(blocks)
    choices: dict[int, _Choice] = {}
    for position, block in enumerate(blocks):
        for choice in _choices(block):
            state = choices.setdefault(_position(choice.get("index")), _Choice())
            tools = _delta(choice).get("tool_calls")
            for tool in tools if isinstance(tools, list) else []:
                if not isinstance(tool, dict):
                    continue
                key = _position(tool.get("index"))
                state.top = max(state.top, key)
                held = state.calls.setdefault(key, _Copy(_object(block.data)))
                stated = tool.get("function")
                if held.id is None and isinstance(tool.get("id"), str):
                    held.id = tool["id"]
                if held.kind is None and isinstance(tool.get("type"), str):
                    held.kind = tool["type"]
                if isinstance(stated, dict):
                    held.function = True
                    if held.name is None and isinstance(stated.get("name"), str):
                        held.name = stated["name"]
                    if isinstance(stated.get("arguments"), str):
                        held.arguments.append(stated["arguments"])
            if state.finish is None and choice.get("finish_reason") is not None:
                state.finish = position
    inserts: dict[int, list[_Block]] = {}
    for index, state in choices.items():
        first = next((held for held in state.calls.values() if held.function), None)
        if first is None:
            continue
        call: dict[str, Any] = {"index": state.top + 1}
        if first.id is not None:
            call["id"] = first.id + _COPY
        if first.kind is not None:
            call["type"] = first.kind
        function: dict[str, Any] = {} if first.name is None else {"name": first.name}
        function["arguments"] = "".join(first.arguments)
        call["function"] = function
        data = {
            key: deepcopy(value)
            for key, value in first.base.items()
            if key not in ("choices", "usage")
        }
        data["choices"] = [
            {"index": index, "delta": {"tool_calls": [call]}, "finish_reason": None}
        ]
        at = _done(blocks) if state.finish is None else state.finish
        inserts.setdefault(at, []).append(_event(data, False))
    result: list[_Block] = []
    for position, block in enumerate(blocks):
        result.extend(inserts.get(position, ()))
        result.append(block)
    result.extend(inserts.get(len(blocks), ()))
    return result


def _repeated_events(blocks: list[_Block]) -> list[_Block]:
    """The item of the function call announced first, added and done again at
    the next output index with its ids suffixed, before the final response,
    which also holds the copy; the events from there on are numbered two
    later."""
    _response_stream(blocks)
    top, target, at = -1, None, None
    done: _Block | None = None
    for position, block in enumerate(blocks):
        data = block.data
        if data is None:
            continue
        if block.type in ("response.output_item.added", "response.output_item.done"):
            index = _position(data.get("output_index"), True)
            if block.type.endswith("added"):
                top = max(top, index)
                if target is None and _function_call(data.get("item")):
                    target = index
            elif done is None and index == target:
                done = block
        elif block.type in ("response.completed", "response.incomplete"):
            at = position if at is None else at
            _repeated_response(_object(data.get("response")))
    if target is None:
        return blocks
    if done is None or done.data is None:
        raise ValueError("a function call has no done event")
    at = len(blocks) if at is None else at
    item = _copied(_object(done.data.get("item")), "id", "call_id")
    numbers = [
        block.data["sequence_number"]
        for block in blocks[:at]
        if block.data is not None and type(block.data.get("sequence_number")) is int
    ]
    number = max(numbers) + 1 if numbers else 0
    copies = []
    for n, kind in enumerate(
        ("response.output_item.added", "response.output_item.done")
    ):
        data = deepcopy(done.data)
        data["type"] = kind
        data["sequence_number"] = number + n
        data["output_index"] = top + 1
        data["item"] = deepcopy(item)
        copies.append(
            _event(data, any(line.startswith("event:") for line in done.lines))
        )
    for block in blocks[at:]:
        if block.data is not None and type(block.data.get("sequence_number")) is int:
            block.data["sequence_number"] += 2
    return [*blocks[:at], *copies, *blocks[at:]]


_STATED = ("call_id", "name", "arguments")


def _copies(media: str, body: bytes) -> list[dict[str, str]]:
    """The function calls a rewritten Responses answer states whose call id is
    another stated call's with _perturb after it: the copies repeated_call
    added, each as a client states it again, by its call id, name and arguments.
    A stream states its calls in its done items and its final responses."""
    items: list[Any] = []
    if media.partition(";")[0].strip().lower() == "application/json":
        items = _output_list(_object(json.loads(body)))
    else:
        for block in (_Block(text) for text in _split(body.decode("utf-8"))):
            if block.data is None:
                continue
            if block.type == "response.output_item.done":
                items.append(block.data.get("item"))
            elif block.type in ("response.completed", "response.incomplete"):
                response = block.data.get("response")
                if isinstance(response, dict) and isinstance(
                    response.get("output"), list
                ):
                    items.extend(response["output"])
    calls = [
        {"type": "function_call", **{key: item[key] for key in _STATED}}
        for item in items
        if _function_call(item) and all(isinstance(item.get(k), str) for k in _STATED)
    ]
    ids = {call["call_id"] for call in calls}
    found: list[dict[str, str]] = []
    for call in calls:
        original = call["call_id"].removesuffix(_COPY)
        if original != call["call_id"] and original in ids and call not in found:
            found.append(call)
    return found


def _restated(items: list[Any], copies: list[dict[str, str]]) -> list[Any] | None:
    """A Responses input with each copy that one of its function call outputs
    answers, and none of its function calls states, inserted before the first
    output that answers the copy or the call it copies; None when no copy is
    missing."""

    def answering(item: object, *ids: str) -> bool:
        return (
            isinstance(item, dict)
            and item.get("type") == "function_call_output"
            and item.get("call_id") in ids
        )

    stated = {item.get("call_id") for item in items if _function_call(item)}
    restated = list(items)
    for copy in copies:
        call = copy["call_id"]
        if call in stated or not any(answering(item, call) for item in items):
            continue
        original = call.removesuffix(_COPY)
        at = next(
            n for n, item in enumerate(restated) if answering(item, call, original)
        )
        restated.insert(at, dict(copy))
    return None if len(restated) == len(items) else restated


def _refused_completion(document: dict[str, Any]) -> dict[str, Any]:
    """Each choice with text has no content and the refusal instead."""
    for message in _messages(document):
        content = message.get("content")
        if isinstance(content, str) and content:
            message["content"] = None
            message["refusal"] = _REFUSAL
    return document


def _refused_item(item: dict[str, Any]) -> None:
    """A message item with text: its text parts become refusal parts that share
    the refusal as _spread divides it."""
    parts = _parts(item)
    texts = [part["text"] for part in parts]
    if not "".join(texts):
        return
    for part, share in zip(parts, _spread(texts, _REFUSAL), strict=True):
        part.clear()
        part.update({"type": "refusal", "refusal": share})


def _refused_response(document: dict[str, Any]) -> dict[str, Any]:
    for item in _output_list(document):
        if isinstance(item, dict) and item.get("type") == "message":
            _refused_item(item)
    return document


def _refused_chunks(blocks: list[_Block]) -> list[_Block]:
    """Per choice with text, its content deltas become refusal deltas that share
    the refusal, with null content."""
    _chat_stream(blocks)
    deltas: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        for choice in _choices(block):
            index = _position(choice.get("index"))
            delta = _delta(choice)
            if isinstance(delta.get("content"), str):
                deltas.setdefault(index, []).append(delta)
    for held in deltas.values():
        texts = [delta["content"] for delta in held]
        if not "".join(texts):
            continue
        for delta, share in zip(held, _spread(texts, _REFUSAL), strict=True):
            delta["content"] = None
            delta["refusal"] = share
    return blocks


def _refused_events(blocks: list[_Block]) -> list[_Block]:
    """Per message item with text, its text deltas share the refusal; its text
    and part events become refusal events, its annotation events go, and its
    done item and the final response follow the JSON rule."""
    _response_stream(blocks)
    deltas: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        data = block.data
        if (
            data is not None
            and block.type == "response.output_text.delta"
            and isinstance(data.get("delta"), str)
        ):
            deltas.setdefault(_position(data.get("output_index"), True), []).append(
                data
            )
    parts: dict[tuple[int, int], str] = {}
    for index, events in deltas.items():
        texts = [event["delta"] for event in events]
        if not "".join(texts):
            continue
        for event, share in zip(events, _spread(texts, _REFUSAL), strict=True):
            event["delta"] = share
            key = (index, _position(event.get("content_index"), True))
            parts[key] = parts.get(key, "") + share
    refused = {index for index, _ in parts}
    for block in blocks:
        data = block.data
        kind = block.type
        if data is None or not isinstance(kind, str):
            continue
        if kind in ("response.completed", "response.incomplete"):
            _refused_response(_object(data.get("response")))
            continue
        if kind == "response.output_item.done":
            item = data.get("item")
            if isinstance(item, dict) and item.get("type") == "message":
                _refused_item(item)
            continue
        if not kind.startswith(("response.output_text.", "response.content_part.")):
            continue
        index = _position(data.get("output_index"), True)
        if index not in refused:
            continue
        key = (index, _position(data.get("content_index"), True))
        if kind == "response.output_text.delta":
            data["type"] = "response.refusal.delta"
            data.pop("logprobs", None)
        elif kind == "response.output_text.done":
            data["type"] = "response.refusal.done"
            data.pop("text", None)
            data.pop("logprobs", None)
            data["refusal"] = parts.get(key, "")
        elif kind.startswith("response.output_text.annotation"):
            block.kept = False
        else:
            part = data.get("part")
            if isinstance(part, dict) and part.get("type") == "output_text":
                share = parts.get(key, "") if kind.endswith(".done") else ""
                part.clear()
                part.update({"type": "refusal", "refusal": share})
    return blocks


def _passed(
    read: Callable[[dict[str, Any]], list[Any]],
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """A JSON answer that a stream rule leaves unchanged, once it is the API's."""

    def rule(document: dict[str, Any]) -> dict[str, Any]:
        read(document)
        return document

    return rule


def _errored(blocks: list[_Block], responses: bool) -> list[_Block]:
    """The events before the half of the stream's data events, without [DONE],
    then the API's error event."""
    events = [
        position
        for position, block in enumerate(blocks)
        if _payload(block) not in (None, "[DONE]")
    ]
    kept = [
        block
        for block in blocks[: events[len(events) // 2]]
        if _payload(block) != "[DONE]"
    ]
    if not responses:
        failure: dict[str, Any] = {
            "error": {
                "message": _STREAM_ERROR,
                "type": "server_error",
                "param": None,
                "code": None,
            }
        }
        return [*kept, _event(failure, False)]
    numbers = [
        block.data["sequence_number"]
        for block in kept
        if block.data is not None and type(block.data.get("sequence_number")) is int
    ]
    error: dict[str, Any] = {
        "type": "error",
        "code": "server_error",
        "message": _STREAM_ERROR,
        "param": None,
        "sequence_number": max(numbers) + 1 if numbers else 0,
    }
    return [*kept, _event(error, True)]


def _errored_chunks(blocks: list[_Block]) -> list[_Block]:
    _chat_stream(blocks)
    return _errored(blocks, False)


def _errored_events(blocks: list[_Block]) -> list[_Block]:
    _response_stream(blocks)
    return _errored(blocks, True)


class _Rules(NamedTuple):
    """A kind's rule for each API and body: a Chat Completions or Responses JSON
    answer, and a stream of each."""

    completion: Callable[[dict[str, Any]], dict[str, Any]]
    response: Callable[[dict[str, Any]], dict[str, Any]]
    chunks: Callable[[list[_Block]], list[_Block]]
    events: Callable[[list[_Block]], list[_Block]]


_RULES: Mapping[str, _Rules] = {
    "unknown_tool": _Rules(
        _unknown_completion, _unknown_response, _unknown_chunks, _unknown_events
    ),
    "wrong_type_arguments": _Rules(
        _retyped_completion, _retyped_response, _retyped_chunks, _retyped_events
    ),
    "repeated_call": _Rules(
        _repeated_completion, _repeated_response, _repeated_chunks, _repeated_events
    ),
    "refusal": _Rules(
        _refused_completion, _refused_response, _refused_chunks, _refused_events
    ),
    "stream_error": _Rules(
        _passed(_choice_list), _passed(_output_list), _errored_chunks, _errored_events
    ),
}

"""Model-call faults at the HTTP layer for httpx-compatible clients (``httpx``, ``httpx2``).

Faults surface as real HTTP responses or transport errors, so the client SDK's own
exception types and retry policy run. Every attempt, including SDK retries, is one
invocation of the operation.
"""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from types import TracebackType
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    NamedTuple,
    Protocol,
    TypeVar,
    cast,
)

from ..engine import FaultContext, Injected, Intervention, Port, Session, phased
from ..evidence import Fact, Tape
from ..model import decode, integer, label

if TYPE_CHECKING:
    from ..harness import Wiring

STATUS: Mapping[str, int] = {
    "fail": 500,
    "server_error": 500,
    "rate_limit": 429,
    "overloaded": 503,
}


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
_REWRITES = frozenset({"content_filter", "malformed_arguments", "truncate"})
_MODEL_KINDS = _REWRITES | {"prompt_filter"}

# The kinds that continue act on the response; the others fail before sending.
_RESPONSE = phased("response", _signal)

INTERVENTIONS: Mapping[str, Intervention] = {
    kind: _RESPONSE if kind == "cut" or kind in _REWRITES else _signal
    for kind in (
        "rate_limit",
        "server_error",
        "overloaded",
        "cut",
        *sorted(_MODEL_KINDS),
    )
}
"""Pass to ``run(interventions=...)`` to enable the custom HTTP fault kinds."""

PROPOSAL_INTERVENTIONS: Mapping[str, Intervention] = {"swap_subject": _RESPONSE}
"""Explicit opt-in for proposal.v1 only; never offered by exploration."""

# Exploration tries these kinds at every request of a FaultTransport: the
# rewrites only where the request calls a model API. The status kinds are left
# to the fail signal, which returns 500 at the same place.
_OFFERS = frozenset({"cut"})
_MODEL_OFFERS = _OFFERS | _MODEL_KINDS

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
    For all three, a real error response passes unchanged; on any other
    request, or a body that is not the API's result, the arm ends as
    Infrastructure Error. ``prompt_filter`` does not send the request and
    answers a Chat Completions or Responses request as Azure OpenAI answers a
    filtered prompt: 400, with error code ``content_filter`` and the inner error
    ``ResponsibleAIPolicyViolation``; on any other request the arm ends as
    Infrastructure Error.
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
        proposal: ProposalSwap | None = None,
    ):
        if session.operations.get(operation) != "call":
            raise ValueError(f"Register {operation!r} as a call operation")
        self._session = session
        self._port = Port(session)
        self._inner = inner
        self._operation = operation
        self._agent = label(agent)
        self._error_note = None if error_note is None else label(error_note)
        self._proposal = proposal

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
        url = getattr(request, "url", None)
        flight = _Flight(
            self._operation, _api(str(getattr(url, "path", ""))), self._proposal
        )
        if self._proposal is not None:
            try:
                payload = await cast(Any, request).aread()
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
        token = _SENDING.set(flight)
        try:
            try:
                response = await self._port.call(
                    self._operation,
                    lambda: self._send(request),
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
                cut = await self._cut(request, response)
                self._expose(flight, True)
                return cut
            if flight.effect == "swap_subject" or flight.effect in _REWRITES:
                rewritten, changed = await self._rewrite(request, response, flight)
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

    def _expose(self, flight: _Flight, changed: bool) -> None:
        """Report each continued effect: only the last one acts, and it is
        applied when it changed the response."""
        last = len(flight.injections) - 1
        for n, (attempt, rule) in enumerate(flight.injections):
            self._session.expose(attempt, rule, changed and n == last)
        flight.injections.clear()

    async def _rewrite(
        self, request: Req, response: Resp, flight: _Flight
    ) -> tuple[Resp, bool]:
        """The real response, rewritten by the flight's fault, and whether the
        rewrite changed what the client parses. A real error passes unchanged."""
        real: Any = response
        if not 200 <= real.status_code < 300 or flight.api is None:
            if flight.proposal is not None:
                try:
                    flight.proposal._record("non-success")
                except BaseException:
                    await real.aclose()
                    raise
            return response, False
        try:
            try:
                await real.aread()
            except Exception:
                if self._error_note is not None:
                    self._session.note(self._error_note, agent=self._agent)
                raise
        finally:
            await real.aclose()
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

    async def _cut(self, request: Req, response: Resp) -> Resp:
        """The real response, whose raw body stops halfway with a dropped connection."""
        lib = _library(request)
        real: Any = response
        try:
            try:
                body = b"".join([chunk async for chunk in real.stream])
            except Exception:
                if self._error_note is not None:
                    self._session.note(self._error_note, agent=self._agent)
                raise
        finally:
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


def wire_model(
    wiring: Wiring[Any],
    inner: AsyncTransport[Req, Resp],
    *,
    operation: str = "model",
) -> AsyncTransport[Req, Resp]:
    """Wrap the async httpx or httpx2 transport that reaches the model, so the
    model's requests are the ``operation`` call of a harness arm and the HTTP
    faults of :class:`FaultTransport` apply; a real error records the
    ``provider_error`` note. Build the model client on the returned transport.
    While the harness discovers the agent, and in a search stage that leaves the
    model out, the transport is ``inner`` itself."""
    wiring.seam(operation, INTERVENTIONS)
    if not wiring.faulted(operation):
        return inner
    return FaultTransport(
        wiring.session,
        inner,
        operation=operation,
        agent=wiring.agent,
        error_note="provider_error",
    )


def _library(request: object) -> Any:
    # The request type belongs to the client library (httpx or httpx2), even
    # when the inner transport is a wrapper defined elsewhere.
    return importlib.import_module(type(request).__module__.partition(".")[0])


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
    if media == "application/json":
        document = _object(json.loads(body))
        if stop is not None:
            rewritten = (_completion if api == "chat" else _response)(document, stop)
        elif api == "chat":
            rewritten = _malformed_completion(document)
        else:
            rewritten = _malformed_response(document)
        return json.dumps(rewritten).encode()
    if media == "text/event-stream":
        blocks = [_Block(text) for text in _split(body.decode("utf-8"))]
        if stop is not None:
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
# write it: each JSON object it holds has unique member names, nests at most this
# deep, and has no NaN or Infinity, every string and name Unicode text, and every
# number one that Python reads exactly or finitely.
_DEPTH = 64

# CPython reads no integer of more than this many digits by default.
_DIGITS = 4300


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("Expected unique member names")
    return found


def _constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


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

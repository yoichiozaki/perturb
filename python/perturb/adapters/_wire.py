"""What the wire adapters share: endpoints, JSON-RPC bodies, the probes of a
write (ADR 0051) and the bridge from a worker thread to the arm's event loop
(ADR 0076).

The MCP, A2A, HTTP, tool and synchronous adapters import these helpers and nothing from each
other. This module imports only the standard library and the core, so it adds
no vendor package to any adapter, and it is private: it is not part of the API.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib
import inspect
import ipaddress
import json
import math
import queue
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextvars import ContextVar, copy_context
from typing import Any, Generic, Protocol, TypeVar, cast

from ..engine import (
    _ARM,
    ExperimentStopped,
    Port,
    _Arm,
    _deadline,
    _running_arm,
    _stall,
)

# A probe reads the state an operation changes; a fixture answers a call that
# the host does not want to reach its system.
Probe = Callable[[], object]
Fixture = Callable[[str, Mapping[str, Any]], object]

T = TypeVar("T")
Req = TypeVar("Req")
Resp = TypeVar("Resp")
RequestT = TypeVar("RequestT", contravariant=True)
ResponseT = TypeVar("ResponseT", covariant=True)

# Each monitored HTTP attempt is its own model invocation (ADR 0006), even
# when the SDK retries. An unmonitored SDK call has no such inner boundary.
_MODEL_ATTEMPT: ContextVar[int | None] = ContextVar("model_attempt", default=None)


class _AsyncTransport(Protocol[RequestT, ResponseT]):
    async def handle_async_request(self, request: RequestT) -> ResponseT: ...

    async def aclose(self) -> None: ...


def _library(request: object) -> Any:
    # The request type belongs to the client library (httpx or httpx2), even
    # when the inner transport is a wrapper defined elsewhere.
    return importlib.import_module(type(request).__module__.partition(".")[0])


# The pieces of an endpoint. A session belongs to its endpoint, and every
# runtime computes it by the same steps, so that they agree on which URLs are
# one endpoint whatever their URL libraries keep or rewrite.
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


# A request or answer nested deeper than this is not read, in any runtime. A
# failed A2A task's history holds the message two levels deeper than the request
# does, so every runtime parses and writes each echo with its defaults.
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


# The fields that belong to one connection (RFC 9110, section 7.6.1, and the
# hop-by-hop fields of RFC 2616, section 13.5.1), and the length, which a copy's
# content states again.
_HOP = frozenset(
    {
        "connection",
        "content-length",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def _detached(request: Req) -> Req:
    """A copy of a request whose body the adapter read, for the completion of a
    ``late`` write (ADR 0064): the same method, URL, fields and bytes, without
    the fields that belong to one connection or that its ``Connection`` field
    names. The client stopped waiting for the request long ago, so the copy goes
    apart from the exchange that the client ended."""
    real: Any = request
    named = {
        token.strip().lower()
        for value in real.headers.get_list("connection")
        for token in value.split(",")
    }
    headers = [
        (name, value)
        for name, value in real.headers.multi_items()
        if name.lower() not in _HOP and name.lower() not in named
    ]
    return cast(
        Req,
        _library(request).Request(
            real.method, real.url, headers=headers, content=real.content
        ),
    )


def _outcome(body: Callable[[], T]) -> tuple[BaseException | None, T | None]:
    try:
        return None, body()
    except BaseException as error:
        return error, None


def _result(outcome: tuple[BaseException | None, T | None]) -> T:
    error, value = outcome
    if error is not None:
        raise error
    return cast(T, value)


class _Job(Generic[T]):
    """A blocking body for a thread to run, and the future of its outcome."""

    def __init__(self, body: Callable[[], T], loop: asyncio.AbstractEventLoop) -> None:
        self._body = body
        self._loop = loop
        # The operation's own context, so that a call inside the body is seen as
        # nested and refused, where it would wait for the operation forever.
        self._context = copy_context()
        self.answer: asyncio.Future[tuple[BaseException | None, T | None]] = (
            loop.create_future()
        )

    def run(self) -> None:
        if self.answer.done():
            # The arm was cancelled before the body started.
            return
        before = dict(self._context.items())
        outcome = self._context.run(_outcome, self._body)
        # What the body set stays set for its caller, as in a plain call.
        for variable, value in self._context.items():
            if variable not in before or before[variable] is not value:
                variable.set(value)
        try:
            self._loop.call_soon_threadsafe(self._deliver, outcome)
        except RuntimeError:
            # The loop closed, so nobody waits for the outcome.
            pass

    def _deliver(self, outcome: tuple[BaseException | None, T | None]) -> None:
        if not self.answer.done():
            self.answer.set_result(outcome)


# The least time a callback must have waited, at the deadline, to call its loop
# blocked: a loop that runs can be a moment late.
_GRACE = 1.0


class _Pulse:
    """Whether a loop is blocked, asked by a thread that waits for it.

    The thread asks from the start of its wait, and again after each answer. A
    busy loop answers late and a long call is no fault, so silence counts only
    once the arm's deadline has passed, which a blocked loop cannot act on."""

    def __init__(self, loop: asyncio.AbstractEventLoop, deadline: float | None) -> None:
        self._loop = loop
        self._deadline = deadline
        self._ask()

    def _ask(self) -> None:
        self._beat = threading.Event()
        self._asked = time.monotonic()
        try:
            self._loop.call_soon_threadsafe(self._beat.set)
        except RuntimeError:
            # The loop closed, which the waiting thread checks itself.
            pass

    def timeout(self) -> float:
        """How long to wait for an answer before the next look at the loop."""
        if self._deadline is None:
            return 1.0
        left = self._deadline - time.monotonic()
        return min(1.0, max(left, 0.01)) if left > 0 else 0.1

    def blocked(self) -> bool:
        if self._beat.is_set():
            self._ask()
            return False
        now = time.monotonic()
        return (
            self._deadline is not None
            and now >= self._deadline
            and now - self._asked >= _GRACE
        )


class _Caller:
    """The thread that waits in :meth:`_Bridge.run`, as the operation sees it."""

    def __init__(self, arm: _Arm) -> None:
        self._arm = arm
        self._waiting = True
        # Set by the waiting thread when it gives up on a blocked loop.
        self.abandoned = False
        self.jobs: queue.SimpleQueue[_Job[Any] | None] = queue.SimpleQueue()

    def _cancelled(self) -> bool:
        return self.abandoned or (
            self._arm.task is not None and self._arm.task.cancelling() > 0
        )

    async def run(self, body: Callable[[], T]) -> T:
        """Run ``body`` in the waiting thread, each time it is called. A request
        that a ``late`` fault held outlives the wait, so its body runs in a
        thread of its own: the pool's threads can all be waiting for it."""
        if self._cancelled():
            raise asyncio.CancelledError
        job = _Job(body, self._arm.loop)
        if self._waiting:
            self.jobs.put(job)
        else:
            threading.Thread(target=job.run, name="perturb-late", daemon=True).start()
        return _result(await job.answer)

    async def serve(
        self, work: Callable[[_Caller], Awaitable[T]]
    ) -> tuple[BaseException | None, T | None]:
        """Run ``work`` on the loop until it ends or the arm is cancelled. This
        task is not the arm's, so nothing else would cancel it at a deadline."""
        if self.abandoned:
            # The thread left before the loop came to the call: record nothing.
            return asyncio.CancelledError(), None
        task = asyncio.current_task()
        assert task is not None
        timer: asyncio.TimerHandle | None = None

        def watch() -> None:
            nonlocal timer
            if self._cancelled():
                task.cancel()
            else:
                timer = self._arm.loop.call_later(0.05, watch)

        watch()
        try:
            return None, await work(self)
        except BaseException as error:
            return error, None
        finally:
            self._waiting = False
            if timer is not None:
                timer.cancel()


class _Bridge:
    """Runs a port's operations for blocking code in a worker thread (ADR 0076).

    The engine names the arm in the context of its scenario, which
    ``asyncio.to_thread`` copies, so a bridge can be made on the loop or in a
    worker. One made in a context without an arm looks again at the call."""

    def __init__(self, port: Port) -> None:
        self._port = port
        self._arm = _ARM.get() or _running_arm()

    def _found(self) -> _Arm:
        arm = self._arm or _ARM.get()
        if arm is None:
            raise self._port.defect(
                RuntimeError(
                    "A synchronous call found no event loop of its arm; build the "
                    "agent on the loop, or run it with "
                    "perturb.adapters.sync.scenario or perturb.adapters.sync.send, "
                    "which copy the context"
                )
            )
        return arm

    def _pulse(self, arm: _Arm) -> _Pulse:
        return _Pulse(arm.loop, _deadline(self._port))

    def _blocked(self) -> BaseException | None:
        """Latch that the loop is blocked, before this thread's end can release
        it, and return the cancellation to raise here, which a framework that
        retries every error does not catch; None when the arm has ended."""
        defect = RuntimeError(
            "The event loop was blocked past the arm's deadline while a "
            "synchronous call waited for it; await worker threads, for example "
            "with asyncio.to_thread, instead of joining them on the loop"
        )
        if not _stall(self._port, defect):
            return None
        cancelled = asyncio.CancelledError(str(defect))
        cancelled.__cause__ = defect
        return cancelled

    def report(self, fn: Callable[[], T]) -> T | None:
        """Run a short ``fn`` on the arm's loop and return its result, or None
        when the loop closed, or is blocked after the arm ended. On the loop's
        own thread it runs at once."""
        arm = self._found()
        here = _running_arm()
        if here is not None and here.loop is arm.loop:
            return fn()
        answer: concurrent.futures.Future[tuple[BaseException | None, T | None]] = (
            concurrent.futures.Future()
        )

        def deliver() -> None:
            # Not when the thread gave up: it was told that nothing ran.
            if answer.set_running_or_notify_cancel():
                answer.set_result(_outcome(fn))

        try:
            arm.loop.call_soon_threadsafe(deliver)
        except RuntimeError:
            return None
        pulse = self._pulse(arm)
        while True:
            done, _ = concurrent.futures.wait([answer], timeout=pulse.timeout())
            if done:
                return _result(answer.result())
            if arm.loop.is_closed():
                return None
            if pulse.blocked() and answer.cancel():
                blocked = self._blocked()
                if blocked is None:
                    return None
                raise blocked

    def run(self, work: Callable[[_Caller], Awaitable[T]]) -> T:
        """Await ``work(caller)`` on the arm's loop and return its result or
        raise its exception here. ``await caller.run(body)`` inside it runs a
        blocking body in this thread, which waits meanwhile."""
        arm = self._found()
        here = _running_arm()
        if here is not None and here.loop is arm.loop:
            raise self._port.defect(
                RuntimeError(
                    "A synchronous call on the event loop's own thread would block "
                    "the arm; run the agent with perturb.adapters.sync.scenario or "
                    "perturb.adapters.sync.send, or make the tool or client asynchronous"
                )
            )
        caller = _Caller(arm)
        served = caller.serve(work)
        try:
            future = asyncio.run_coroutine_threadsafe(served, arm.loop)
        except RuntimeError:
            served.close()
            raise
        future.add_done_callback(lambda _: caller.jobs.put(None))
        pulse = self._pulse(arm)
        try:
            while True:
                try:
                    job = caller.jobs.get(timeout=pulse.timeout())
                except queue.Empty:
                    if arm.loop.is_closed():
                        raise RuntimeError(
                            "The event loop closed during a synchronous call"
                        ) from None
                    if pulse.blocked():
                        caller.abandoned = True
                        stalled = self._blocked() or asyncio.CancelledError()
                        raise stalled from stalled.__cause__
                    continue
                if job is None:
                    break
                job.run()
            outcome = future.result()
        except concurrent.futures.CancelledError:
            raise asyncio.CancelledError from None
        except BaseException:
            future.cancel()
            raise
        return _result(outcome)

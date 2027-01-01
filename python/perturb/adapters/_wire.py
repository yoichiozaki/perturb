"""What the wire adapters share: endpoints, JSON-RPC bodies and the probes of
a write (ADR 0051).

The MCP, A2A and HTTP adapters import these helpers and nothing from each
other. This module imports only the standard library and the core, so it adds
no vendor package to any adapter, and it is private: it is not part of the API.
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
from typing import Any, Protocol, TypeVar, cast

from ..engine import ExperimentStopped, Port

# A probe reads the state an operation changes; a fixture answers a call that
# the host does not want to reach its system.
Probe = Callable[[], object]
Fixture = Callable[[str, Mapping[str, Any]], object]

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

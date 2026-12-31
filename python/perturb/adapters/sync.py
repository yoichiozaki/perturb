"""Run a synchronous scenario or request without blocking the experiment's event
loop (ADR 0076)."""

from __future__ import annotations

import asyncio
import inspect
import threading
from collections.abc import Awaitable, Callable
from typing import TypeVar

from ..engine import Scenario, Session
from ..harness import HarnessError
from ._wire import _Job, _result

AgentT = TypeVar("AgentT")
ResultT = TypeVar("ResultT")


def scenario(fn: Callable[[Session], dict[str, int]]) -> Scenario:
    """Run a plain scenario in a worker thread with the caller's context.

    Each arm has a daemon thread of its own. Cancellation cannot stop it: a
    deadline abandons it, so the host must ensure any external effects remain
    isolated to the abandoned arm.
    """
    _plain(fn, "scenario")

    async def execute(session: Session) -> dict[str, int]:
        result = await _work(lambda: fn(session))
        if _unfinished(result):
            raise TypeError("scenario requires a synchronous function")
        return result

    return execute


def send(
    fn: Callable[[AgentT, str], object],
) -> Callable[[AgentT, str], Awaitable[object]]:
    """Run a plain ``send(agent, prompt)`` of :func:`perturb.attach` in a worker
    thread, under the rules of :func:`scenario`: ``attach(..., send=send(fn))``.

    ``attach`` itself calls ``send`` on the event loop, where blocking code holds
    up the deadline and a synchronous tool or client is refused. A result whose
    work has not run, an awaitable or a generator, ends the arm as
    Infrastructure Error.
    """
    _plain(fn, "send")

    async def execute(agent: AgentT, prompt: str) -> object:
        result = await _work(lambda: fn(agent, prompt))
        if _unfinished(result):
            raise HarnessError(
                "sync.send requires a synchronous function that runs the request "
                "to its end; it returned an awaitable or a generator"
            )
        return result

    return execute


def _plain(fn: object, what: str) -> None:
    if not callable(fn) or any(
        test(f)
        for f in (fn, type(fn).__call__)
        for test in (
            inspect.iscoroutinefunction,
            inspect.isgeneratorfunction,
            inspect.isasyncgenfunction,
        )
    ):
        raise TypeError(f"{what} requires a synchronous function")


def _unfinished(result: object) -> bool:
    """Whether the function returned before its work ran."""
    if inspect.iscoroutine(result):
        result.close()  # Never awaited, by design.
    return (
        inspect.isawaitable(result)
        or inspect.isgenerator(result)
        or inspect.isasyncgen(result)
    )


async def _work(body: Callable[[], ResultT]) -> ResultT:
    """Run ``body`` in a new daemon thread. The loop's shared executor would let
    abandoned arms take the threads that later arms need, and the end of
    ``asyncio.run`` and of the process would wait for them."""
    job = _Job(body, asyncio.get_running_loop())
    threading.Thread(target=job.run, name="perturb-sync", daemon=True).start()
    return _result(await job.answer)

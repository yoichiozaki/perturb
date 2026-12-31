"""Run a synchronous scenario without blocking the experiment's event loop."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable

from ..engine import Scenario, Session


def scenario(fn: Callable[[Session], dict[str, int]]) -> Scenario:
    """Run a plain scenario in a worker thread with the caller's context.

    Cancellation cannot stop the worker. A deadline abandons it, so the host
    must ensure any external effects remain isolated to the abandoned arm.
    """
    if (
        not callable(fn)
        or inspect.iscoroutinefunction(fn)
        or inspect.iscoroutinefunction(type(fn).__call__)
    ):
        raise TypeError("scenario requires a synchronous function")

    async def execute(session: Session) -> dict[str, int]:
        result = await asyncio.to_thread(fn, session)
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError("scenario requires a synchronous function")
        return result

    return execute

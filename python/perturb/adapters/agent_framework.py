"""Microsoft Agent Framework tool middleware. Requires ``perturb-agents[agent-framework]``."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping

from agent_framework import FunctionInvocationContext, FunctionMiddleware

from ..engine import Receipt, Session

Probe = Callable[[], object]


class PerturbMiddleware(FunctionMiddleware):
    """Route each tool invocation of an agent through a Perturb session.

    Register every tool name as an operation; an unregistered tool fails the run
    closed rather than escaping observation. ``read`` tools accept ``replace``
    faults. A ``write`` tool needs a commit probe returning the current version of
    the system of record (for example a ledger length); a write commits only when
    that version changes during the call. An injected fault reaches the model as an
    ordinary tool error, the way the framework reports any failed tool.
    """

    def __init__(
        self,
        session: Session,
        *,
        commits: Mapping[str, Probe] | None = None,
        agent: str = "agent",
    ):
        self._session = session
        self._commits = dict(commits or {})
        self._agent = agent
        missing = sorted(
            name
            for name, kind in session.operations.items()
            if kind == "write" and name not in self._commits
        )
        if missing:
            raise ValueError(f"Provide a commit probe for {', '.join(missing)}")

    async def process(
        self,
        context: FunctionInvocationContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        name = context.function.name
        kind = self._session.operations.get(name)

        async def invoke() -> object:
            await call_next()
            return context.result

        if kind is None or kind == "call":
            # The session rejects an unregistered tool and latches the defect, so
            # the arm fails closed even if the framework turns it into a tool error.
            context.result = await self._session.call(name, invoke, agent=self._agent)
        elif kind == "read":
            context.result = await self._session.read(name, invoke, agent=self._agent)
        else:
            probe = self._commits[name]

            async def write() -> Receipt[object]:
                before = await _observe(probe)
                result = await invoke()
                return Receipt(result, await _observe(probe) != before)

            context.result = await self._session.write(name, write, agent=self._agent)


async def _observe(probe: Probe) -> object:
    value = probe()
    if inspect.isawaitable(value):
        return await value
    return value

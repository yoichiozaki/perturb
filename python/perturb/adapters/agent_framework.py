"""Microsoft Agent Framework tool middleware. Requires ``perturb-agents[agent-framework]``."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, TypeVar

from agent_framework import (
    Agent,
    ChatContext,
    ChatMiddleware,
    ChatResponse,
    FunctionInvocationContext,
    FunctionMiddleware,
    FunctionTool,
)

from ..engine import ExperimentStopped, Port, Receipt, Session
from ..harness import Factory, Harness, Tool, Wiring
from ..harness import attach as _attach
from ..model import label

Probe = Callable[[], object]
Fixture = Callable[[str, Mapping[str, Any]], object]
EnvT = TypeVar("EnvT")
AgentT = TypeVar("AgentT", bound=Agent)


def attach(
    agent: Factory[EnvT, AgentT],
    *,
    environment: Callable[[], object],
    send: Callable[[AgentT, str], Awaitable[object]] | None = None,
    name: str = "agent",
    reads: Iterable[str] = (),
    commits: Mapping[str, Callable[[EnvT], object]] | None = None,
    stale: Mapping[str, Callable[[EnvT, Mapping[str, Any]], object]] | None = None,
    calls: Iterable[str] = (),
    trials: int = 1,
    seed: int = 0,
    max_calls: int = 64,
    deadline_ms: int = 300_000,
    answers: bool = True,
    workload: str | None = None,
) -> Harness[EnvT, AgentT]:
    """Attach Perturb to an Agent Framework agent that production code builds.

    ``agent(environment, wiring)`` builds the agent, with its model client on
    ``wire_model(wiring, transport)`` from :mod:`perturb.adapters.transport`. The
    harness reads the function tools the agent
    offers, adds a :class:`PerturbMiddleware` to ``agent.middleware`` in each arm,
    and runs ``send(agent, prompt)``, by default ``agent.run(prompt)``, such as
    the production host's own request handler; the agent's code is not changed.
    The tool calls of one model answer that the framework runs at once are one
    gather, whose order a search can change (ADR 0067).
    See :func:`perturb.attach` for the other arguments."""
    return _attach(
        agent,
        environment=environment,
        send=send or _send,
        instrument=_instrument,
        name=name,
        framework="Microsoft Agent Framework",
        reads=reads,
        commits=commits,
        stale=stale,
        calls=calls,
        trials=trials,
        seed=seed,
        max_calls=max_calls,
        deadline_ms=deadline_ms,
        answers=answers,
        workload=workload,
    )


async def _send(agent: Agent, prompt: str) -> object:
    return (await agent.run(prompt)).text


def _instrument(agent: Agent, wiring: Wiring[Any]) -> None:
    if not isinstance(agent, Agent):
        raise TypeError(
            f"The factory must return an agent_framework.Agent, not {type(agent).__name__}"
        )
    if agent.mcp_tools:
        raise ValueError(
            "An MCP server's tools are known only once it connects; give the agent "
            "the server's tools as function tools, or use perturb.adapters.mcp"
        )
    tools = [
        t
        for t in agent.default_options.get("tools") or []
        if isinstance(t, FunctionTool)
    ]
    wiring.offer(Tool(t.name, t.description or "", t.parameters()) for t in tools)
    wiring.gather()
    if wiring.discovering:
        return
    middleware = PerturbMiddleware(
        wiring.session,
        commits=wiring.probes(),
        fixtures=wiring.fixtures(),
        agent=wiring.agent,
    )
    agent.middleware = [*(agent.middleware or []), middleware, middleware.answers]


class PerturbMiddleware(FunctionMiddleware):
    """Route each tool invocation of an agent through a Perturb session.

    Register every tool name as an operation; an unregistered tool fails the run
    closed rather than escaping observation. ``read`` tools accept ``replace``
    faults. A ``write`` tool needs a commit probe returning the current version of
    the system of record (for example a ledger length); a write commits only when
    that version changes during the call. An injected fault reaches the model as an
    ordinary tool error, the way the framework reports any failed tool.

    A ``replace`` fault returns its label as the tool result, unless ``fixtures``
    names the tool. A fixture receives the label and the call's arguments and
    returns the wrong answer in the tool's own shape; the middleware parses it
    with the tool's result parser, as it would parse a real return value, so the
    model sees a realistic stale or wrong result. A fixture that raises is a host
    defect: the arm ends as Infrastructure Error.

    Add :attr:`answers` to the agent's middleware too, as :func:`attach` does:
    the framework then runs the tool calls of one model answer that it runs at
    once as one gather, through :meth:`Port.member`, so a ``defer`` can change
    their order (ADR 0067). Without it, the calls run unordered.
    """

    def __init__(
        self,
        session: Session,
        *,
        commits: Mapping[str, Probe] | None = None,
        agent: str = "agent",
        fixtures: Mapping[str, Fixture] | None = None,
    ):
        self._session = session
        self._port = Port(session)
        self._commits = dict(commits or {})
        self._fixtures = dict(fixtures or {})
        self._agent = label(agent)
        self._answers = _Answers()
        missing = sorted(
            name
            for name, kind in session.operations.items()
            if kind == "write" and name not in self._commits
        )
        if missing:
            raise ValueError(f"Provide a commit probe for {', '.join(missing)}")
        for name in sorted(self._fixtures):
            kind = session.operations.get(name)
            if kind != "read":
                state = "is not registered" if kind is None else f"is a {kind}"
                raise ValueError(f"A fixture needs a read operation; {name!r} {state}")

    @property
    def answers(self) -> ChatMiddleware:
        """The chat middleware that numbers the model's answers and places each
        tool call among the calls of its answer that the framework runs at once."""
        return self._answers

    async def process(
        self,
        context: FunctionInvocationContext,
        call_next: Callable[[], Awaitable[None]],
    ) -> None:
        place = self._answers.placed.pop(str(context.metadata.get("call_id")), None)
        if place is None:
            await self._route(context, call_next)
        else:
            turn, index, count = place
            await self._port.member(
                turn, index, count, lambda: self._route(context, call_next)
            )

    async def _route(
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
            fixture = self._fixtures.get(name)
            if fixture is None:
                context.result = await self._session.read(
                    name, invoke, agent=self._agent
                )
            else:
                tool = context.function
                arguments = _arguments(context.arguments)

                def replacement(label: str) -> object:
                    return _parse(tool, fixture(label, arguments))

                context.result = await self._session.read(
                    name, invoke, agent=self._agent, replacement=replacement
                )
        else:
            probe = self._commits[name]

            async def write() -> Receipt[object]:
                before = await _observe(self._port, probe)
                try:
                    result = await invoke()
                except Exception as error:
                    return Receipt.failed(error, await _settled(probe, before))
                committed = await _changed(self._port, probe, before)
                return Receipt(result, committed)

            context.result = await self._session.write(name, write, agent=self._agent)


class _Answers(ChatMiddleware):
    """Number each answer of the model that asks for tool calls, and place each
    call that the framework will run among them: (turn, index, count), by its
    call id (ADR 0067). The framework runs a call when it is a function call
    the client runs itself and names a function tool of the request that needs
    no approval. A client whose ``allow_concurrent_invocation`` is off starts
    each call once the one before has finished, so each runs alone."""

    def __init__(self) -> None:
        self._turn = -1
        self.placed: dict[str, tuple[int, int, int]] = {}

    async def process(
        self, context: ChatContext, call_next: Callable[[], Awaitable[None]]
    ) -> None:
        await call_next()
        if context.stream:

            def place(response: ChatResponse[Any]) -> None:
                self._place(context, response)

            context.stream_result_hooks.append(place)
        elif isinstance(context.result, ChatResponse):
            self._place(context, context.result)

    def _place(self, context: ChatContext, response: ChatResponse[Any]) -> None:
        tools = {
            t.name
            for t in (context.options or {}).get("tools") or ()
            if isinstance(t, FunctionTool)
            and not t.declaration_only
            and t.approval_mode != "always_require"
        }
        calls = [
            c.call_id
            for message in response.messages
            for c in message.contents
            if c.type == "function_call"
            and not c.informational_only
            and not c.hosted
            and c.name in tools
            and c.call_id is not None
        ]
        if not calls:
            return
        self._turn += 1
        for index, call in enumerate(calls):
            self.placed[call] = (self._turn, index, len(calls))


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


def _arguments(arguments: Any) -> Mapping[str, Any]:
    # The framework passes a validated pydantic model or, before validation, the
    # raw mapping.
    if isinstance(arguments, Mapping):
        return dict(arguments)
    return dict(arguments.model_dump())


def _parse(tool: FunctionTool, value: object) -> object:
    """Shape a fixture's payload the way ``FunctionTool.invoke`` shapes a return value."""
    parser = tool.result_parser
    if parser is None:
        return FunctionTool.parse_result(value)
    if callable(parser):
        return parser(value)
    return value  # SKIP_PARSING: the framework passes raw values through.

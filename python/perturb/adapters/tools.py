"""Framework-neutral tool wrapping for agents whose tools are plain functions.

LangGraph and LangChain (``@tool``, ``StructuredTool``), the OpenAI Agents SDK
(``function_tool``) and hand-written function-calling loops build a tool from a
function's name, signature, type hints and docstring. :func:`instrument` returns
functions with the same metadata, so each framework builds the same tool, and every
call becomes a Perturb operation named after the tool. It is the Python counterpart
of the C# ``trial.Instrument`` and follows the rules of the Agent Framework
middleware.

An ``async def`` tool stays one, and a ``def`` tool stays a ``def``: its wrapper
waits in the calling thread, where the body also runs, while the arm's event loop
decides the operation (ADR 0076).
"""

from __future__ import annotations

import asyncio
import functools
import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

from ..engine import ExperimentStopped, Port, Receipt, Session, _Pending
from ..harness import Tool as Offered
from ..harness import Wiring
from ..model import label
from ._wire import _Bridge, _Caller

Probe = Callable[[], object]
Fixture = Callable[[str, Mapping[str, Any]], object]
Tool = Callable[..., Any]


def wire_tools(
    wiring: Wiring[Any], functions: Iterable[Tool], *, agent: str | None = None
) -> list[Tool]:
    """Offer plain tool functions, ``async def`` or ``def``, to a harness arm and
    return them wired through it with :func:`instrument`, with their names, signatures and
    docstrings, for frameworks that build tools from functions. The arm's commit
    probes and stale fixtures apply. ``agent`` names the agent of a multi-agent
    system that calls these tools, when it is not the harness's agent; the
    capabilities show it and each call records it. While the harness discovers
    the agent, the tools are the functions themselves."""
    functions = list(functions)
    for function in functions:
        _blocking(function)
    wiring.offer(
        Offered(getattr(f, "__name__", ""), inspect.getdoc(f) or "", agent=agent)
        for f in functions
    )
    if wiring.discovering:
        return functions
    return instrument(
        wiring.session,
        functions,
        commits=wiring.probes(),
        fixtures=wiring.fixtures(),
        agent=wiring.agent if agent is None else agent,
    )


def instrument(
    session: Session,
    tools: Iterable[Tool],
    *,
    commits: Mapping[str, Probe] | None = None,
    fixtures: Mapping[str, Fixture] | None = None,
    agent: str = "agent",
) -> list[Tool]:
    """Wrap each tool function so its calls become operations of ``session``.

    An ``async def`` tool gets an async wrapper. A ``def`` tool gets a ``def``
    wrapper that the agent calls from a worker thread, such as that of
    ``perturb.adapters.sync.scenario`` or of a ``perturb.adapters.sync.send``;
    the body, its commit probe and its fixture run in that thread, so they can
    share what belongs to it, such as a ``sqlite3`` connection; an awaitable that
    the probe or fixture returns is awaited on the loop. A call on the event loop's
    own thread would block the arm and ends it as Infrastructure Error. A thread
    cannot be cancelled: a deadline abandons a body, probe or fixture that is
    running, and its result is dropped. The body and the probes of a request that
    a ``late`` fault held each run in a thread of their own. A ``def`` tool that
    returns an awaitable or a generator, whose work would run unobserved, ends
    the arm as Infrastructure Error.

    A tool's operation is its ``__name__``, and every tool must be registered; an
    unregistered tool is refused here rather than run unobserved. Every registered
    ``write`` operation needs a commit probe returning the current version of the
    system of record; a write commits only when that version changes during the
    call. ``read`` tools accept ``replace`` faults: the tool returns the fault's
    label, or, for a tool named in ``fixtures``, the fixture's answer for the label
    and the call's arguments, in the tool's own shape. A fixture that raises ends the
    arm as Infrastructure Error.

    An injected fault raises :class:`perturb.Injected` from the tool, so the
    framework reports it the way it reports any failing tool. Configure the
    framework to return tool errors to the model where that is not the default,
    for example ``ToolNode(tools, handle_tool_errors=True)`` in LangGraph.
    """
    commits = dict(commits or {})
    fixtures = dict(fixtures or {})
    agent = label(agent)
    for name in sorted(commits):
        kind = session.operations.get(name)
        if kind != "write":
            state = "is not registered" if kind is None else f"is a {kind}"
            raise ValueError(
                f"A commit probe needs a write operation; {name!r} {state}"
            )
    for name in sorted(fixtures):
        kind = session.operations.get(name)
        if kind != "read":
            state = "is not registered" if kind is None else f"is a {kind}"
            raise ValueError(f"A fixture needs a read operation; {name!r} {state}")
    tool_list = list(tools)
    names: list[str] = []
    for tool in tool_list:
        _blocking(tool)
        name = tool.__name__
        if name not in session.operations:
            raise ValueError(f"Register tool {name!r} with the Perturb scenario")
        names.append(name)
    missing = sorted(
        {
            name
            for name in names
            if session.operations[name] == "write" and name not in commits
        }
    )
    if missing:
        raise ValueError(f"Provide a commit probe for {', '.join(missing)}")
    return [
        _wrap(
            session,
            tool,
            commits.get(tool.__name__),
            fixtures.get(tool.__name__),
            agent,
        )
        for tool in tool_list
    ]


def _blocking(tool: Tool) -> bool:
    """Whether the tool is a ``def`` function. A tool whose call does not run its
    body to the end, or that is not callable, is refused."""
    if inspect.iscoroutinefunction(tool):
        return False
    if (
        not callable(tool)
        or inspect.isgeneratorfunction(tool)
        or inspect.isasyncgenfunction(tool)
        or inspect.iscoroutinefunction(type(tool).__call__)
    ):
        name = getattr(tool, "__name__", type(tool).__name__)
        raise TypeError(f"Tool {name!r} must be a def or async def function")
    return True


def _wrap(
    session: Session,
    tool: Tool,
    probe: Probe | None,
    fixture: Fixture | None,
    agent: str,
) -> Tool:
    name = tool.__name__
    kind = session.operations[name]
    port = Port(session)
    signature = inspect.signature(tool)

    async def operate(
        invoke: Callable[[], Awaitable[Any]],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        caller: _Caller | None = None,
    ) -> Any:
        if kind == "call":
            return await session.call(name, invoke, agent=agent)
        if kind == "read":
            replacement = None
            bad_arguments = False
            if fixture is not None:

                def replacement(label: str) -> Any:
                    nonlocal bad_arguments
                    try:
                        bound = signature.bind(*args, **kwargs)
                    except TypeError:
                        bad_arguments = True
                        return None
                    bound.apply_defaults()
                    arguments = dict(bound.arguments)
                    if caller is None:
                        return fixture(label, arguments)
                    return _Pending(_hosted(caller, lambda: fixture(label, arguments)))

            result = await session.read(
                name, invoke, agent=agent, replacement=replacement
            )
            if bad_arguments:
                return await invoke()
            return result
        assert probe is not None
        observed = probe if caller is None else lambda: _hosted(caller, probe)

        async def write() -> Receipt[Any]:
            before = await _observe(port, observed)
            try:
                result = await invoke()
            except Exception as error:
                return Receipt.failed(error, await _settled(observed, before))
            committed = await _changed(port, observed, before)
            return Receipt(result, committed)

        return await session.write(name, write, agent=agent)

    if _blocking(tool):
        bridge = _Bridge(port)

        @functools.wraps(tool)
        def wait(*args: Any, **kwargs: Any) -> Any:
            async def invoke(caller: _Caller) -> Any:
                result = await caller.run(lambda: tool(*args, **kwargs))
                if (
                    inspect.isawaitable(result)
                    or inspect.isgenerator(result)
                    or inspect.isasyncgen(result)
                ):
                    if inspect.iscoroutine(result):
                        result.close()
                    raise port.defect(
                        TypeError(f"Tool {name!r} returned work it had not done")
                    )
                return result

            return bridge.run(
                lambda caller: operate(lambda: invoke(caller), args, kwargs, caller)
            )

        return wait

    @functools.wraps(tool)
    async def call(*args: Any, **kwargs: Any) -> Any:
        async def invoke() -> Any:
            return await tool(*args, **kwargs)

        return await operate(invoke, args, kwargs)

    return call


async def _hosted(caller: _Caller, body: Callable[[], object]) -> Any:
    """Run a probe or fixture of a ``def`` tool where the tool's body runs, and
    await on the loop what it returns when that is awaitable."""
    value = await caller.run(body)
    return await value if inspect.isawaitable(value) else value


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

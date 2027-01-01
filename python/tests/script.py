"""Run a conformance/scripts workload through the Python SDK (#32).

The reference interpreter, conformance/oracle.py, defines the script language;
this module performs each step with the public session API, so a record shows
what the SDK did rather than what the oracle expects.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from perturb import Fact, Injected, Receipt, Session, Unchanged, phased

_SLOTS = ("subject", "value", "revision", "actor", "unit", "source")


class _State:
    def __init__(self) -> None:
        self.ledger: set[str] = set()
        self.vars: dict[str, str] = {}
        self.counters: dict[str, int] = {}
        self.omitted: set[str] = set()
        self.pending_exposures: list[tuple[int, int]] = []
        # The arm's session, which a custom handler is not given.
        self.session: Session | None = None
        self.tasks: dict[str, tuple[asyncio.Event, asyncio.Task[None]]] = {}

    def reset(self, session: Session) -> None:
        self.ledger.clear()
        self.vars.clear()
        self.counters.clear()
        self.omitted.clear()
        self.pending_exposures.clear()
        self.session = session
        self.tasks.clear()


def scenario(
    script: dict[str, Any], interventions: dict[str, Any] | None = None
) -> Callable[[Session], Awaitable[dict[str, int]]]:
    if set(script) - {"name", "operations", "steps", "metrics", "handlers"} or not {
        "name",
        "operations",
        "steps",
        "metrics",
    } <= set(script):
        raise ValueError("Invalid script fields")
    if any(
        value not in ("read", "write", "call")
        for value in script["operations"].values()
    ):
        raise ValueError("Unknown capability")
    for spec in script["metrics"].values():
        if not (
            spec == {"size": "ledger"}
            or (set(spec) == {"count"} and isinstance(spec["count"], str))
        ):
            raise ValueError("Unknown metric")
    for name, spec in script.get("handlers", {}).items():
        if (
            not isinstance(name, str)
            or name
            in (
                "fail",
                "timeout",
                "delay",
                "defer",
                "replace",
                "response_loss",
                "outage",
                "late",
                "redeliver",
            )
            or set(spec) - {"effect", "phase", "inside"}
            or spec.get("effect") not in ("fail", "continue")
            or spec.get("phase", "admit") not in ("admit", "dispatch", "response")
        ):
            raise ValueError("Invalid custom handler")
        _validate_inside(spec.get("inside", []), {"observe"})
    _validate_steps(script["steps"])
    state = _State()
    for name, spec in script.get("handlers", {}).items():

        async def handle(context, handler_spec=spec):
            for step in handler_spec.get("inside", []):
                _observe(state.session, step)
            if handler_spec["effect"] == "fail":
                return "fail"
            state.vars[context.fault.kind] = "yes"
            state.pending_exposures.append((context.attempt, context.rule))
            return "continue"

        handler = handle
        if spec.get("phase", "admit") != "admit":
            handler = phased(spec["phase"], handler)
        if interventions is not None:
            interventions[name] = handler

    async def body(s: Session) -> dict[str, int]:
        state.reset(s)
        await _block(s, state, script["steps"])
        return {
            name: len(state.ledger)
            if "size" in spec
            else state.counters.get(spec["count"], 0)
            for name, spec in script["metrics"].items()
            if name not in state.omitted
        }

    return body


_SHAPES = {
    "mark": ({"mark"}, {"agent"}),
    "note": ({"note"}, {"agent"}),
    "read": ({"read"}, {"value", "posted", "into", "agent", "unchanged", "inside"}),
    "write": ({"write", "key", "commit"}, {"agent", "inside", "again", "into"}),
    "settle": ({"settle"}, set()),
    "call": ({"call"}, {"agent", "inside"}),
    "observe": ({"observe"}, {*_SLOTS, "complete", "times", "states"}),
    "spawn": ({"spawn", "steps"}, set()),
    "join": ({"join"}, set()),
    "attempt": ({"attempt"}, set()),
    "omit": ({"omit"}, set()),
    "set": ({"set", "to"}, set()),
    "count": ({"count"}, set()),
    "if": ({"if", "is", "then"}, {"else"}),
    "try": ({"try", "catch"}, {"kind", "all"}),
    "gather": ({"gather"}, set()),
    "wait": ({"wait"}, set()),
    "expose": ({"expose"}, set()),
}


def _validate_steps(steps: list[dict[str, Any]]) -> None:
    for step in steps:
        heads = [name for name in _SHAPES if name in step]
        if len(heads) != 1:
            raise ValueError(f"Unknown or ambiguous step {step}")
        kind = heads[0]
        required, optional = _SHAPES[kind]
        if not required <= step.keys() or step.keys() - required - optional:
            raise ValueError(f"Invalid fields in step {step}")
        if kind == "read" and ("value" in step) == ("posted" in step):
            raise ValueError("A read requires exactly one of value and posted")
        if (
            kind == "read"
            and "unchanged" in step
            and not isinstance(step["unchanged"], bool)
        ):
            raise ValueError("unchanged is boolean")
        if kind == "write" and step["commit"] not in ("fresh", "never", "unknown"):
            raise ValueError("A write commits fresh, never or unknown")
        if kind == "write" and "again" in step:
            again = step["again"]
            if (
                not isinstance(again, dict)
                or again.keys() - {"key", "commit", "when"}
                or not isinstance(again.get("key"), str)
                or again.get("commit") not in ("fresh", "never", "unknown", "raise")
                or not isinstance(again.get("when", ""), str)
            ):
                raise ValueError("Invalid second delivery")
        if kind == "settle" and step["settle"] is not True:
            raise ValueError("A settle step states true")
        if kind == "wait" and (
            not isinstance(step["wait"], int)
            or isinstance(step["wait"], bool)
            or step["wait"] < 0
        ):
            raise ValueError("A wait needs a nonnegative integer duration")
        if kind == "expose" and step["expose"] not in ("applied", "ineffective"):
            raise ValueError("An exposure report is applied or ineffective")
        if kind in ("attempt", "omit") and not isinstance(step[kind], str):
            raise ValueError(f"{kind} names a counter or a metric")
        if kind == "read" and "inside" in step and "unchanged" in step:
            raise ValueError("An unchanged read has no inside")
        if kind in ("read", "write", "call"):
            more = set() if kind == "read" else {"attempt", "spawn", "join", "settle"}
            _validate_inside(step.get("inside", []), {"observe", *more})
        elif kind == "spawn":
            _validate_inside(step["steps"], {"observe", "settle"})
        elif kind == "observe" and (
            not isinstance(step["observe"], str)
            or any(type(step.get(slot, 0)) is not int for slot in _SLOTS)
            or type(step.get("complete", True)) is not bool
            or type(step.get("times", 1)) is not int
            or not 1 <= step.get("times", 1) <= 64
            or step.get("states", "call") not in ("anchor", "call")
        ):
            raise ValueError(f"Invalid fact in step {step}")
        if kind == "if":
            _validate_steps(step["then"])
            _validate_steps(step.get("else", []))
        elif kind == "try":
            _validate_steps(step["try"])
            _validate_steps(step["catch"])
        elif kind == "gather":
            for body in step["gather"]:
                if not body or not _starts(body[0]):
                    raise ValueError("A member starts with an operation")
                _validate_steps(body)


def _validate_inside(steps: list[dict[str, Any]], allowed: set[str]) -> None:
    if any(not allowed & step.keys() for step in steps):
        raise ValueError(f"Only {sorted(allowed)} steps can run here")
    _validate_steps(steps)


def _starts(step: dict[str, Any]) -> bool:
    if any(name in step for name in ("read", "write", "call")):
        return True
    return (
        "wait" in step
        or "try" in step
        and bool(step["try"])
        and _starts(step["try"][0])
    )


async def _block(s: Session, state: _State, steps: list[dict[str, Any]]) -> None:
    for step in steps:
        await _step(s, state, step)


async def _step(s: Session, state: _State, step: dict[str, Any]) -> None:
    agent = step.get("agent", "agent")
    if "mark" in step:
        s.mark(step["mark"], agent=agent)
    elif "note" in step:
        s.note(step["note"], agent=agent)
    elif "read" in step:

        async def read() -> str:
            posted = "yes" if step.get("posted") in state.ledger else "no"
            await _block(s, state, step.get("inside", []))
            return posted if "posted" in step else str(step["value"])

        def replacement(value: str) -> str:
            for inner in step.get("inside", []):
                _observe(s, inner)
            if step.get("unchanged") and value == str(step.get("value")):
                raise Unchanged()
            return value

        result = await s.read(
            step["read"],
            read,
            agent=agent,
            replacement=replacement
            if step.get("unchanged") or "inside" in step
            else None,
        )
        if "into" in step:
            state.vars[step["into"]] = result
    elif "write" in step:
        delivered = False

        async def post() -> Receipt[str]:
            nonlocal delivered
            write = step.get("again", step) if delivered else step
            delivered = True
            if "when" in write and state.vars.get(write["when"]) != "yes":
                write = step
            if write["commit"] == "raise":
                raise RuntimeError("The duplicate failed")
            committed = False
            if write["commit"] != "never":
                committed = write["key"] not in state.ledger
                state.ledger.add(write["key"])
            await _block(s, state, step.get("inside", []))
            if write["commit"] == "unknown":
                return Receipt.unknown(write["key"])
            return Receipt(write["key"], committed)

        result = await s.write(step["write"], post, agent=agent)
        if "into" in step:
            state.vars[step["into"]] = result
    elif "settle" in step:
        await s.settle()
    elif "call" in step:

        async def call() -> None:
            await _block(s, state, step.get("inside", []))

        await s.call(step["call"], call, agent=agent)
    elif "observe" in step:
        _observe(s, step)
    elif "spawn" in step:
        released = asyncio.Event()

        async def work() -> None:
            await released.wait()
            await _block(s, state, step["steps"])

        state.tasks[step["spawn"]] = released, s.spawn(work)
    elif "join" in step:
        if step["join"] in state.tasks:
            release, task = state.tasks.pop(step["join"])
            release.set()
            await task
    elif "attempt" in step:
        state.counters[step["attempt"]] = s.attempt or 0
    elif "omit" in step:
        state.omitted.add(step["omit"])
    elif "set" in step:
        state.vars[step["set"]] = step["to"]
    elif "count" in step:
        state.counters[step["count"]] = state.counters.get(step["count"], 0) + 1
    elif "if" in step:
        chosen = (
            step["then"]
            if state.vars.get(step["if"]) == step["is"]
            else step.get("else", [])
        )
        await _block(s, state, chosen)
    elif "try" in step:
        try:
            await _block(s, state, step["try"])
        except Injected as signal:
            if "kind" in step:
                state.vars[step["kind"]] = signal.kind
            await _block(s, state, step["catch"])
        except Exception:
            if not step.get("all"):
                raise
            await _block(s, state, step["catch"])
    elif "gather" in step:
        await s.gather(*[_member(s, state, body) for body in step["gather"]])
    elif "wait" in step:
        await s.clock.sleep(step["wait"])
    elif "expose" in step:
        if not state.pending_exposures:
            raise ValueError("No custom exposure is pending")
        attempt, rule = state.pending_exposures.pop(0)
        s.expose(attempt, rule, step["expose"] == "applied")
    else:
        raise ValueError(f"Unknown step {step}")


def _observe(s: Session, step: dict[str, Any]) -> None:
    fact = Fact(
        step["observe"],
        **{slot: step[slot] for slot in _SLOTS if slot in step},
        complete=step.get("complete", True),
        **({step["states"]: 1} if "states" in step else {}),
    )
    for _ in range(step.get("times", 1)):
        s.observe(fact)


def _member(
    s: Session, state: _State, body: list[dict[str, Any]]
) -> Callable[[], Awaitable[None]]:
    return lambda: _block(s, state, body)

"""Facts a host reports and the closed operators that decide obligations over
them (ADR 0026). No expressions, arithmetic or free text: a definition names
roles and slots, and both readers recompute every decision."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .model import _PROFILES, SLOTS, Check, Experiment, _fields, integer, label

# Facts an arm can report, and the checks that read them.
LIMIT = 64
KINDS = ("count", "permits", "reconciled")


@dataclass(frozen=True, slots=True)
class Fact:
    role: str
    subject: int = 0
    value: int = 0
    revision: int = 0
    actor: int = 0
    unit: int = 0
    source: int = 0
    complete: bool = True
    anchor: int = 0
    # The call whose operation was running when the host reported the fact:
    # the seq of its call event, or 0 outside any call (#78). The runtime
    # records it, as it records the anchor.
    call: int = 0

    def _validate(self, validate: Callable[["Fact"], None]) -> None:
        label(self.role)
        for slot in (self.subject, self.revision, self.actor, self.unit, self.source):
            integer(slot, 0, 255)
        integer(self.value, 0, 1_000_000)
        integer(self.anchor, 0, 2048)
        integer(self.call, 0, 2048)
        if type(self.complete) is not bool:
            raise ValueError("Expected a completeness flag")
        validate(self)


@dataclass(frozen=True, slots=True)
class Decision:
    passed: bool | None
    reason: str
    fact: int = 0
    reference: int = 0


_OK = Decision(True, "ok")


def _closers(plan: Experiment) -> Mapping[str, frozenset[str]]:
    """The roles each seal closes: those of the checks it closes."""
    closes: dict[str, set[str]] = {}
    for c in plan.checks:
        if c.closed is not None:
            closes.setdefault(c.closed, set()).update(c.roles)
    return {seal: frozenset(roles) for seal, roles in closes.items()}


def admit(plan: Experiment, facts: Sequence[Fact], fact: Fact) -> None:
    """Refuse ``fact`` after ``facts`` unless the definition allows it: a
    declared role with its slots in range, complete unless it is a seal, at most
    one seal of a role, nothing that a reported seal closes, and at most
    ``LIMIT`` facts in an arm."""
    if plan.profile is not None:
        # A profile's SDK evaluator owns its roles and their slots (ADR 0028).
        fact._validate(_PROFILES[plan.profile.name].validate)
        if len(facts) >= LIMIT:
            raise ValueError(f"An arm reports at most {LIMIT} facts")
        return
    fact._validate(lambda _: None)
    declared = next((d for d in plan.facts if d.role == fact.role), None)
    if declared is None:
        raise ValueError(f"The definition declares no fact role {fact.role!r}")
    if len(facts) >= LIMIT:
        raise ValueError(f"An arm reports at most {LIMIT} facts")
    if declared.seal:
        if any(getattr(fact, slot) for slot in SLOTS):
            raise ValueError(f"The seal {fact.role!r} has no slots")
        if any(f.role == fact.role for f in facts):
            raise ValueError(f"The seal {fact.role!r} was already reported")
        return
    if fact.complete is not True:
        raise ValueError(f"Only a seal can be incomplete, not {fact.role!r}")
    for slot in SLOTS:
        bounds, value = getattr(declared, slot), getattr(fact, slot)
        if not (bounds[0] <= value <= bounds[1] if bounds else value == 0):
            raise ValueError(
                f"Fact {fact.role!r} states {slot} {value}, outside its declaration"
            )
    sealed = {f.role for f in facts}
    if any(
        seal in sealed and fact.role in roles for seal, roles in _closers(plan).items()
    ):
        raise ValueError(f"A fact of {fact.role!r} follows the seal that closes it")


def _closure(c: Check, facts: Sequence[Fact]) -> tuple[bool, int]:
    """Whether the history ``c`` reads is complete, and the seal's index."""
    if c.closed is None:
        return True, 0
    for index, f in enumerate(facts, 1):
        if f.role == c.closed:
            return f.complete, index
    return False, 0


def _key(fact: Fact, slots: tuple[str, ...] | None) -> tuple[int, ...]:
    return tuple(getattr(fact, slot) for slot in slots or ())


def _count(c: Check, facts: Sequence[Fact]) -> Decision:
    closed, seal = _closure(c, facts)
    groups: dict[tuple[int, ...], tuple[int, int]] = {}
    total = 0
    for index, f in enumerate(facts, 1):
        if f.role != c.role:
            continue
        total += 1
        key = _key(f, c.per)
        seen, first = groups.get(key, (0, index))
        groups[key] = seen + 1, first
        # More facts only add to a count: an excess holds even if open.
        if c.max is not None and seen + 1 > c.max:
            return Decision(False, "excess", index, first if first < index else 0)
    if not closed:
        if c.max is None and total >= (c.min or 0):
            return _OK
        return Decision(None, "open", seal)
    if c.min is not None and total < c.min:
        return Decision(False, "short", seal)
    return _OK


def _permits(c: Check, facts: Sequence[Fact]) -> Decision:
    closed, seal = _closure(c, facts)
    grant, consume = set(c.grant or ()), set(c.consume or ())
    revoke = set(c.revoke or ())
    available: dict[tuple[int, ...], int] = {}
    last: dict[tuple[int, ...], tuple[str, int]] = {}
    for index, f in enumerate(facts, 1):
        key = _key(f, c.scope)
        if f.role in grant:
            available[key] = available.get(key, 0) + 1
            last[key] = "grant", index
        elif f.role in revoke:
            available[key] = 0
            last[key] = "revoke", index
        elif f.role in consume:
            if available.get(key, 0):
                available[key] -= 1
                last[key] = "consume", index
                continue
            # A permit the projection missed could have covered this use.
            if not closed:
                return Decision(None, "open", index)
            cause, at = last.get(key, ("", 0))
            reason = (
                "revoked"
                if cause == "revoke"
                else "exhausted"
                if cause
                else "unauthorized"
            )
            return Decision(False, reason, index, at)
    return _OK if closed else Decision(None, "open", seal)


def _reconciled(c: Check, facts: Sequence[Fact], events: Sequence[Any]) -> Decision:
    """Whether the facts of ``c.role`` and the commits of ``c.operation`` match
    one to one by call (#78). A fact that names no call, another operation's
    call or a call that committed nothing fails at once, since more facts
    cannot undo it. A commit without a fact fails once the history is
    complete. An unknown effect of the operation, or an open history, leaves
    the decision unknown."""
    closed, seal = _closure(c, facts)
    committed: set[int] = set()
    unknown: set[int] = set()
    for e in events:
        if e.kind in ("commit", "unknown") and e.name == c.operation:
            (committed if e.kind == "commit" else unknown).add(e.call)
    named: set[int] = set()
    for index, f in enumerate(facts, 1):
        if f.role != c.role:
            continue
        if not f.call:
            return Decision(False, "unobserved", index)
        if events[f.call - 1].name != c.operation:
            return Decision(False, "foreign", index)
        if f.call not in committed and f.call not in unknown:
            return Decision(False, "uncommitted", index)
        named.add(f.call)
    if closed and committed - named:
        return Decision(False, "unposted", seal)
    if unknown or not closed:
        return Decision(None, "open", seal)
    return _OK


def decide(
    plan: Experiment,
    facts: Sequence[Fact],
    control: Sequence[Fact] | None = None,
    events: Sequence[Any] = (),
) -> tuple[Decision, ...]:
    """One decision for each fact check, in check order. A profile's SDK
    evaluator decides its attested checks from the arm's facts, the facts of
    the same trial's control when the arm is a treatment, and the arm's events;
    it refuses facts that its operations do not bind (ADR 0028)."""
    if plan.profile is not None:
        spec = _PROFILES[plan.profile.name]
        # The evaluators bind facts by anchor, as in v2, which names no calls.
        return tuple(
            spec.decide(
                plan.profile.case,
                tuple(replace(f, call=0) for f in facts),
                None if control is None else tuple(replace(f, call=0) for f in control),
                tuple(events),
            )
        )
    return tuple(
        _count(c, facts)
        if c.kind == "count"
        else _permits(c, facts)
        if c.kind == "permits"
        else _reconciled(c, facts, events)
        for c in plan.checks
        if c.kind in KINDS
    )


def fact_document(fact: Fact) -> dict[str, object]:
    return {
        "role": fact.role,
        "subject": fact.subject,
        "value": fact.value,
        "revision": fact.revision,
        "actor": fact.actor,
        "unit": fact.unit,
        "source": fact.source,
        "complete": fact.complete,
        "anchor": fact.anchor,
        "call": fact.call,
    }


def decision_document(decision: Decision) -> dict[str, object]:
    # A record never writes null: an unknown decision states no passed.
    doc: dict[str, object] = {}
    if decision.passed is not None:
        doc["passed"] = decision.passed
    doc.update(reason=decision.reason, fact=decision.fact, reference=decision.reference)
    return doc


def read_facts(plan: Experiment, raw: object, events: int) -> tuple[Fact, ...]:
    """The facts of a recorded row, admitted as the runtime admits them, with
    anchors that never decrease and never pass the row's ``events``, and calls
    at or before their anchors. Which call could run at an anchor is the
    replay's to check."""
    if not isinstance(raw, list) or len(raw) > LIMIT:
        raise ValueError(f"A row holds at most {LIMIT} facts")
    facts: list[Fact] = []
    anchor = 0
    for item in raw:
        obj = _fields(
            item, "role subject value revision actor unit source complete anchor call"
        )
        complete = obj["complete"]
        if type(complete) is not bool:
            raise ValueError("A fact states whether it is complete")
        anchor = integer(obj["anchor"], anchor, events)
        call = integer(obj["call"], 0, anchor)
        fact = Fact(
            label(obj["role"]),
            integer(obj["subject"], 0, 255),
            integer(obj["value"], 0, 1_000_000),
            integer(obj["revision"], 0, 255),
            integer(obj["actor"], 0, 255),
            integer(obj["unit"], 0, 255),
            integer(obj["source"], 0, 255),
            complete,
        )
        admit(plan, facts, fact)
        facts.append(replace(fact, anchor=anchor, call=call))
    return tuple(facts)


def read_decisions(raw: object, count: int) -> tuple[Decision, ...]:
    if not isinstance(raw, list) or len(raw) != count:
        raise ValueError("A row decides each fact check once")
    decisions = []
    for item in raw:
        obj = _fields(item, "reason fact reference", "passed")
        passed = obj.get("passed")
        if "passed" in obj and type(passed) is not bool:
            raise ValueError("A decision passed or failed; an unknown one says neither")
        decisions.append(
            Decision(
                passed if isinstance(passed, bool) else None,
                label(obj["reason"]),
                integer(obj["fact"], 0, LIMIT),
                integer(obj["reference"], 0, LIMIT),
            )
        )
    return tuple(decisions)

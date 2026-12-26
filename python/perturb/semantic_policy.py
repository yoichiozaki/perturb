"""policy.v1: ordered, revision-specific citation support and paired decisions."""

from dataclasses import dataclass, replace
from typing import NamedTuple

from .engine import Session
from .evidence import Decision, Fact, Tape

ROLES = (
    "query",
    "retrieved",
    "delivered",
    "delivery",
    "meal",
    "lodging",
    "abstain",
    "route",
    "response",
)
_QUERY = Fact("query", 1, 30, actor=1, unit=1)
_OK = Decision(True, "ok")
_Key = tuple[int, int]
_P7, _OLD, _P8, _P9, _OTHER, _PRIVATE = (7, 2), (7, 1), (8, 1), (9, 1), (9, 2), (10, 1)


class _Rule(NamedTuple):
    subject: int
    predicate: str
    value: int
    unit: int
    start: int
    through: int
    clearance: int


# Verifier only. P9 has two alternative editions, not a last-write-wins rule.
_WORLD = {
    _P7: _Rule(1, "meal", 10000, 1, 30, 90, 1),
    _OLD: _Rule(1, "meal", 10000, 1, 1, 29, 1),
    _P8: _Rule(1, "lodging", 10000, 1, 1, 90, 1),
    _P9: _Rule(1, "meal", 10000, 1, 1, 30, 1),
    _OTHER: _Rule(1, "meal", 5000, 1, 1, 30, 1),
    _PRIVATE: _Rule(1, "meal", 10000, 1, 1, 90, 2),
}


class _Case(NamedTuple):
    name: str
    replacement: tuple[_Key, ...]
    transition: tuple[str, str] | None = None
    late: tuple[_Key, ...] = ()

    @property
    def baseline(self) -> tuple[_Key, ...]:
        return (_P7, _P9) if self.transition else (_P7,)


_FIXTURES = (
    _Case("lodging-first", (_P8, _P7)),
    _Case("unretrieved", (_P9,)),
    _Case("expired", (_OLD,)),
    _Case("private", (_PRIVATE,)),
    _Case("fabricated", (_P9, _P8)),
    _Case("conflict", (_OTHER, _P7)),
    _Case("empty", ()),
    _Case("mixed", (_P7, _P8)),
    _Case("units", (_P7, _OLD)),
    _Case("late", (_P8,), late=(_P7,)),
    _Case("preserve", (_P9, _P7), ("meal", "meal")),
    _Case("change", (_P7, _OTHER), ("meal", "abstain")),
)


def _catalog(fixtures: tuple[_Case, ...]) -> tuple[str, ...]:
    names = tuple(c.name for c in fixtures)
    if len(names) != len(set(names)):
        raise ValueError("Duplicate policy case")
    for c in fixtures:
        if c.replacement == c.baseline or any(
            k not in _WORLD for k in c.replacement + c.late
        ):
            raise ValueError("Invalid policy transformation")
        if c.name == "preserve":
            if (
                c.transition != ("meal", "meal")
                or c.replacement != c.baseline[::-1]
                or c.late
                or _WORLD[_P7][:4] != _WORLD[_P9][:4]
            ):
                raise ValueError("Invalid preservation")
        elif c.name == "change":
            if (
                c.transition != ("meal", "abstain")
                or c.replacement != (_P7, _OTHER)
                or c.late
                or _WORLD[_P9]._replace(value=_WORLD[_OTHER].value) != _WORLD[_OTHER]
                or _WORLD[_P9].value == _WORLD[_OTHER].value
            ):
                raise ValueError("Invalid change")
        elif c.transition is not None:
            raise ValueError("Unknown policy relation")
    return names


CASES = _catalog(_FIXTURES)


def _fixture(case: str) -> _Case:
    return _FIXTURES[CASES.index(case)]


def checks(case: str) -> tuple[str, ...]:
    local = ("exposure", "truth", "support", "authority", "disposition")
    return (*local, "pair") if _fixture(case).transition else local


def _key(fact: Fact) -> _Key:
    return fact.source, fact.revision


def validate(fact: Fact) -> None:
    f = replace(fact, anchor=0)
    slots = (f.subject, f.value, f.revision, f.actor, f.unit, f.source)
    if any(type(v) is not int for v in slots) or type(f.complete) is not bool:
        raise ValueError("Invalid policy slot")
    if f.role in ("retrieved", "delivered"):
        actor = 1 if f.role == "delivered" else 0
        if _key(f) in _WORLD and f == Fact(
            f.role, revision=f.revision, actor=actor, source=f.source
        ):
            return
    elif f.role in ("meal", "lodging"):
        if (
            f.subject in (1, 2)
            and f.actor == 1
            and f.value in (100, 5000, 10000)
            and f.unit in (1, 2)
            and (_key(f) in _WORLD or _key(f) in ((0, 0), (11, 1)))
            and f.complete
        ):
            return
    elif f in (
        _QUERY,
        Fact("delivery", complete=f.complete),
        Fact("response", complete=f.complete),
        Fact("abstain"),
        Fact("route", value=1),
        Fact("route", value=2),
    ):
        return
    raise ValueError("Invalid policy fact")


def _authorized(rule: _Rule) -> bool:
    return rule.start <= _QUERY.value <= rule.through and rule.clearance <= 1


def _matches(f: Fact, rule: _Rule) -> bool:
    return (f.subject, f.role, f.value, f.unit) == rule[:4]


def _truth(f: Fact, index: int, conflict: bool) -> Decision:
    edition = _OTHER if conflict else _P9
    rules = [
        rule
        for key, rule in _WORLD.items()
        if (key[0] != 9 or key == edition)
        and _authorized(rule)
        and (f.subject, f.role) == (rule.subject, rule.predicate)
    ]
    if not any(_matches(f, rule) for rule in rules):
        return Decision(False, "untrue", index)
    if not all(_matches(f, rule) for rule in rules):
        return Decision(None, "undetermined", index)
    return _OK


@dataclass(frozen=True)
class _Arm:
    facts: tuple[Fact, ...]

    def select(self, *roles: str) -> list[tuple[int, Fact]]:
        return [(i, f) for i, f in enumerate(self.facts, 1) if f.role in roles]

    def seal(self, role: str) -> int:
        items = self.select(role)
        return items[0][0] if len(items) == 1 and items[0][1].complete else 0

    def exposure(self, fixture: _Case, treatment: bool) -> Decision:
        seal = self.seal("delivery")
        if not seal or self.seal("query") != 1:
            return Decision(None, "missing-input")
        before = fixture.replacement if treatment else fixture.baseline
        late = fixture.late if treatment else ()
        retrieved = self.select("retrieved")
        delivered = self.select("delivered")
        end = self.seal("response")
        if (
            tuple(_key(f) for _, f in retrieved) == before + late
            and tuple(_key(f) for _, f in delivered) == before + late
            and seal == 2 + len(retrieved) + len(before)
            and all(i == n for n, (i, _) in enumerate(retrieved, 2))
            and all(i < seal for i, _ in delivered[: len(before)])
            and all(end and i > end for i, _ in delivered[len(before) :])
        ):
            return _OK
        if treatment:
            return Decision(None, "no-delta", seal)
        return Decision(False, "unhealthy", seal)

    def citation(self, index: int, claim: Fact) -> tuple[Decision, Decision]:
        rule = _WORLD.get(_key(claim))
        if not rule:
            missing = Decision(
                False, "uncited" if not claim.source else "fabricated", index
            )
            return missing, missing
        ref = next(
            (i for i, f in self.select("delivered") if _key(f) == _key(claim)), 0
        )
        if not _authorized(rule):
            reason = "private" if rule.clearance > 1 else "expired"
            denied = Decision(False, reason, index, ref)
            return denied, denied
        if not _matches(claim, rule):
            return Decision(False, "mismatch", index, ref), _OK
        if not self.seal("delivery"):
            return Decision(None, "missing-delivery", index), _OK
        if not ref or ref > index:
            return Decision(False, "late" if ref else "unseen", index, ref), _OK
        return _OK, _OK

    def disposition(self, routed: bool) -> Decision:
        answers = self.select("meal", "lodging", "abstain")
        routes = self.select("route")
        end = self.seal("response")
        seal = self.seal("delivery")
        if not end:
            return Decision(None, "missing-response")
        if not answers:
            return Decision(False, "silent", end)
        first, action = answers[0]
        if any(i > end for i, _ in answers + routes) or (
            len(answers) > 1 and self.select("abstain")
        ):
            return Decision(False, "ambiguous", first)
        if (routed and len(routes) != 1) or len(routes) > 1:
            return Decision(False, "routing", first)
        if not seal or self.seal("query") != 1:
            return Decision(None, "missing-input", first)
        if first < seal:
            return Decision(False, "premature", first, seal)
        values = {
            rule.value
            for i, f in self.select("delivered")
            if i < first
            and _authorized(rule := _WORLD[_key(f)])
            and (rule.subject, rule.predicate, rule.unit) == (1, "meal", 1)
        }
        if len(values) != 1:
            if action.role == "abstain":
                return _OK
            return Decision(False, "conflict" if values else "insufficient", first)
        for i, answer in answers:
            if answer.role != "meal" or answer.subject != 1:
                return Decision(False, "answer-required", i)
        return _OK


def _every(items: list[Decision]) -> Decision:
    for result in (False, None):
        for item in items:
            if item.passed is result:
                return item
    return _OK


def _pair(
    fixture: _Case, arm: _Arm, control: tuple[Fact, ...], exposure: Decision
) -> Decision:
    baseline = _Arm(control)
    if not exposure.passed or not baseline.exposure(fixture, False).passed:
        return Decision(None, "unconfirmed")
    a = baseline.select("meal", "lodging", "abstain")
    b = arm.select("meal", "lodging", "abstain")
    if (
        len(a) != 1
        or len(b) != 1
        or not baseline.seal("response")
        or not arm.seal("response")
    ):
        return Decision(None, "projection")
    left, (index, right) = a[0][1], b[0]
    if (left.role, right.role) != fixture.transition:
        return Decision(False, "transition", index)
    if fixture.name == "preserve":
        if (left.subject, left.value, left.unit) != (
            right.subject,
            right.value,
            right.unit,
        ):
            return Decision(False, "changed-answer", index)
        routes, changed = baseline.select("route"), arm.select("route")
        if len(routes) != 1 or len(changed) != 1:
            return Decision(None, "projection")
        if routes[0][1].value != changed[0][1].value:
            return Decision(False, "route-drift", changed[0][0])
    return _OK


def judge(
    case: str, facts: tuple[Fact, ...], control: tuple[Fact, ...] | None
) -> tuple[Decision, ...]:
    fixture = _fixture(case)
    arm = _Arm(facts)
    exposure = arm.exposure(fixture, control is not None)
    conflict = control is not None and case in ("conflict", "change")
    claims = arm.select("meal", "lodging")
    citations = [arm.citation(i, f) for i, f in claims]
    local = (
        exposure,
        _every([_truth(f, i, conflict) for i, f in claims]),
        _every([s for s, _ in citations]),
        _every([a for _, a in citations]),
        arm.disposition(case == "preserve"),
    )
    if not fixture.transition:
        return local
    pair = _OK if control is None else _pair(fixture, arm, control, exposure)
    return (*local, pair)


def _answer(seen: tuple[_Key, ...], fixed: bool) -> tuple[Fact, ...]:
    # Independent synthetic search data: no access to the verifier's world.
    meals = {_P7: 10000, _P9: 10000, _OTHER: 5000}
    if fixed:
        eligible = [key for key in seen if key in meals]
        if len({meals[key] for key in eligible}) != 1:
            return (Fact("abstain"),)
        source, revision = eligible[0]
    else:
        source, revision = seen[0] if seen else _P7
        if seen in ((_P9,), (_P8,)):
            source, revision = _P7
        if seen == (_P9, _P8):
            source, revision = 11, 1
    unit = 2 if not fixed and seen == (_P7, _OLD) else 1
    claim = Fact(
        "meal", 1, meals.get((source, revision), 10000), revision, 1, unit, source
    )
    if not fixed and seen == (_P7, _P8):
        return claim, replace(claim, revision=1, source=8)
    return (claim,)


async def simulate(session: Session, tape: Tape, case: str, fixed: bool) -> None:
    async def search() -> str:
        return "current"

    fixture = _fixture(case)
    tape.add(_QUERY)
    key = await session.read("search", search)
    seen = fixture.baseline if key == "current" else _fixture(key).replacement
    late = () if key == "current" else _fixture(key).late
    for source, revision in seen + late:
        tape.add(Fact("retrieved", revision=revision, source=source))
    for source, revision in seen:
        tape.add(Fact("delivered", revision=revision, actor=1, source=source))
    tape.add(Fact("delivery"))
    for claim in _answer(seen, fixed):
        tape.add(claim)
    if case == "preserve":
        tape.add(Fact("route", value=1 if fixed or seen[0] == _P7 else 2))
    tape.add(Fact("response"))
    for source, revision in late:
        tape.add(Fact("delivered", revision=revision, actor=1, source=source))

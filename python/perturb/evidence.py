"""Bounded, arm-local projections. No model output is accepted as a payload."""

from collections.abc import Callable
from dataclasses import dataclass, replace

from .engine import Session
from .model import integer, label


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

    def _validate(self, validate: Callable[["Fact"], None]) -> None:
        label(self.role)
        for slot in (self.subject, self.revision, self.actor, self.unit, self.source):
            integer(slot, 0, 255)
        integer(self.value, 0, 1_000_000)
        integer(self.anchor, 0, 2048)
        if type(self.complete) is not bool:
            raise ValueError("Expected a completeness flag")
        validate(self)


@dataclass(frozen=True, slots=True)
class Decision:
    passed: bool | None
    reason: str
    fact: int = 0
    reference: int = 0


class Tape:
    def __init__(self, session: Session, validate: Callable[[Fact], None]):
        self._session = session
        self._validate = validate
        self._items: list[Fact] = []

    def add(self, fact: Fact) -> None:
        self._session._guard()
        try:
            if type(fact) is not Fact or fact.anchor != 0 or len(self._items) >= 64:
                raise ValueError("Expected at most 64 unanchored facts per arm")
            fact._validate(self._validate)
            self._items.append(replace(fact, anchor=len(self._session._events)))
        except ValueError as error:
            self._session._fail(error)
            raise

"""Bounded, arm-local projections. No model output is accepted as a payload."""

from collections.abc import Callable
from dataclasses import replace

from .engine import Session
from .obligations import Decision, Fact

__all__ = ["Decision", "Fact", "Tape"]


class Tape:
    """Where a host reports the projections of one arm.

    ``Tape(session)`` reports each fact to the arm's row, as
    ``session.observe`` does, for a perturb.dev/v3alpha1 definition that names
    a profile (ADR 0028): the profile's evaluator decides its attested checks
    over them. ``run_semantic`` hands a perturb.dev/v2 scenario a tape of its
    own. An adapter that takes a tape, such as ``ProposalSwap``, serves both."""

    def __init__(
        self, session: Session, validate: Callable[[Fact], None] | None = None
    ):
        self._session = session
        self._validate = validate
        self._items: list[Fact] = []

    def add(self, fact: Fact) -> None:
        if self._validate is None:
            self._session.observe(fact)
            return
        session = self._session
        session._guard()
        try:
            if type(fact) is not Fact or fact.anchor != 0 or fact.call != 0:
                raise ValueError("Expected at most 64 unanchored facts per arm")
            # The caller's validator can wait for a thread that records, so it
            # runs without the ledger.
            fact._validate(self._validate)
            with session._ledger:
                session._check_active()
                if len(self._items) >= 64:
                    raise ValueError("Expected at most 64 unanchored facts per arm")
                self._items.append(replace(fact, anchor=len(session._events)))
        except ValueError as error:
            session._fail(error)
            raise

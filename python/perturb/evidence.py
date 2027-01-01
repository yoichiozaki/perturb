"""Bounded, arm-local projections. No model output is accepted as a payload."""

from .engine import Session
from .obligations import Decision, Fact

__all__ = ["Decision", "Fact", "Tape"]


class Tape:
    """Where a host reports the projections of one arm.

    ``Tape(session)`` reports each fact to the arm's row, as
    ``session.observe`` does, for a perturb.dev/v3 definition that names
    a profile (ADR 0028): the profile's evaluator decides its attested checks
    over them. An adapter that takes a tape, such as ``ProposalSwap``, serves
    any host."""

    def __init__(self, session: Session):
        self._session = session

    def add(self, fact: Fact) -> None:
        self._session.observe(fact)

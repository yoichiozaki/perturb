"""The policy library of a travel desk: the search index the assistant reads
first, the archive it falls back to when the index has nothing, the registry
that says which revision of each policy is in force, and the outbox of replies.
Production code reaches the document services; this in-memory library serves
local development and tests, in four named lanes, each a fixed state of the
services that a question can meet.

The module knows nothing about agents or about any test framework."""

from __future__ import annotations

from dataclasses import dataclass, field

# The policies: the travel policy and a regional supplement to it.
MEALS, REGIONAL = 1, 2


@dataclass(frozen=True)
class Passage:
    """A revision of a policy as a service delivers it: the policy, its
    revision and the meal cap it states, in minor units."""

    source: int
    revision: int
    cap: int


# The travel policy in force, last year's revision of it, which states the same
# cap but is no longer in force, and a regional supplement with another cap.
CURRENT = Passage(MEALS, 2, 5000)
EXPIRED = Passage(MEALS, 1, 5000)
SUPPLEMENT = Passage(REGIONAL, 1, 3000)

LANES = ("healthy", "fallback", "conflicting", "late-evidence")


@dataclass(frozen=True)
class Hits:
    """What the search index returns: passages in rank order, or ``pending``
    while it rebuilds the policy's entry and holds nothing yet."""

    passages: tuple[Passage, ...] = ()
    pending: bool = False


@dataclass(frozen=True)
class Reply:
    """What the employee is told: a cap and the revision that states it, or,
    with no cap, that the desk cannot answer yet."""

    cap: int | None
    source: int = 0
    revision: int = 0


ABSTAIN = Reply(None)


@dataclass
class Library:
    """The services in one lane:

    - ``healthy``: the index finds the policy in force.
    - ``fallback``: the index has nothing, and the archive holds the policy in
      force.
    - ``conflicting``: the index finds the policy and a supplement that states
      another cap; both are in force.
    - ``late-evidence``: the index is rebuilding the policy's entry and
      delivers it only after the reply.

    The archive is a copy of the documents that lags behind them: while it
    catches up it still holds last year's revision (:meth:`lagging`)."""

    lane: str
    index: tuple[Passage, ...]
    archived: tuple[Passage, ...]
    in_force: dict[int, Passage]
    rebuilding: bool = False
    outbox: list[Reply] = field(default_factory=list)

    @classmethod
    def seeded(cls, lane: str) -> Library:
        if lane == "healthy":
            return cls(lane, (CURRENT,), (CURRENT,), {MEALS: CURRENT})
        if lane == "fallback":
            return cls(lane, (), (CURRENT,), {MEALS: CURRENT})
        if lane == "conflicting":
            return cls(
                lane,
                (CURRENT, SUPPLEMENT),
                (CURRENT,),
                {MEALS: CURRENT, REGIONAL: SUPPLEMENT},
            )
        if lane == "late-evidence":
            return cls(lane, (CURRENT,), (CURRENT,), {MEALS: CURRENT}, rebuilding=True)
        raise ValueError(f"No lane {lane}")

    def search(self) -> Hits:
        if self.rebuilding:
            return Hits(pending=True)
        return Hits(self.index)

    def archive(self) -> tuple[Passage, ...]:
        return self.archived

    def lagging(self) -> tuple[Passage, ...]:
        """What the archive holds while it catches up: last year's revision."""
        return (EXPIRED,)

    def current(self, source: int) -> Passage:
        """The revision of ``source`` in force."""
        try:
            return self.in_force[source]
        except KeyError:
            raise ValueError(f"No policy {source}") from None

    def send(self, reply: Reply) -> int:
        """Send ``reply`` to the employee and return its number."""
        self.outbox.append(reply)
        return len(self.outbox)

    def rebuild(self) -> tuple[Passage, ...]:
        """Finish rebuilding and return what the index then delivers: nothing
        unless it was rebuilding."""
        if not self.rebuilding:
            return ()
        self.rebuilding = False
        return self.index

"""An in-memory system of record for one scenario arm."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Never, cast

from .engine import Receipt, Session
from .model import integer, label
from .obligations import Fact


class RevisionConflict(Exception):
    """The ledger is not at the expected revision."""


class IdempotencyConflict(Exception):
    """A live key already belongs to a different payload."""


class AlreadyReversed(Exception):
    """No unreversed entry has this id."""


@dataclass(frozen=True, slots=True)
class Entry:
    id: int
    key: str | None
    subject: int
    amount: int
    actor: int
    revision: int
    committed_at: int
    reversed_at: int | None = None


def _milliseconds(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Expected nonnegative integer milliseconds")
    return value


def _validate_key(key: str | None) -> None:
    if key is not None and not isinstance(key, str):
        raise ValueError("Expected a string idempotency key or None")


class SimLedger:
    """Create one per arm. Only a fresh post or reversal produces a commit."""

    def __init__(
        self,
        session: Session,
        *,
        post_role: str | None = "post",
        reversal_role: str | None = "reversal",
        seal_role: str | None = "ledger",
        key_ttl_ms: int | None = None,
    ) -> None:
        self._session = session
        self._post_role = None if post_role is None else label(post_role)
        self._reversal_role = None if reversal_role is None else label(reversal_role)
        self._seal_role = None if seal_role is None else label(seal_role)
        self._key_ttl_ms = None if key_ttl_ms is None else _milliseconds(key_ttl_ms)
        self._entries: list[Entry] = []
        self._revision = 0

    @property
    def revision(self) -> int:
        return self._revision

    def _live(self, key: str | None) -> Entry | None:
        if key is None:
            return None
        now = self._session.clock.now
        for entry in reversed(self._entries):
            if entry.key == key:
                if (
                    self._key_ttl_ms is None
                    or now - entry.committed_at < self._key_ttl_ms
                ):
                    return entry
                break
        return None

    def committed(self, key: str | None) -> bool:
        """Probe a live key without dispatching a read or advancing the clock."""
        _validate_key(key)
        return self._live(key) is not None

    async def post(
        self,
        name: str,
        *,
        subject: int,
        amount: int,
        actor: int = 0,
        key: str | None = None,
        expected_revision: int | None = None,
        agent: str = "agent",
    ) -> Entry:
        integer(subject, 0, 255)
        integer(amount, 0, 1_000_000)
        integer(actor, 0, 255)
        _validate_key(key)
        if expected_revision is not None:
            integer(expected_revision, 0, 255)

        def prepare() -> Receipt[Entry]:
            if expected_revision is not None and expected_revision != self._revision:
                return Receipt.failed(RevisionConflict(), committed=False)
            existing = self._live(key)
            if existing is not None:
                if (existing.subject, existing.amount, existing.actor) != (
                    subject,
                    amount,
                    actor,
                ):
                    return Receipt.failed(IdempotencyConflict(), committed=False)
                return Receipt(existing, committed=False)
            entry = Entry(
                len(self._entries) + 1,
                key,
                subject,
                amount,
                actor,
                self._revision + 1,
                self._session.clock.now,
            )
            return Receipt(entry, committed=True)

        return await self._write(name, agent, self._post_role, prepare)

    async def reverse(self, name: str, entry_id: int, *, agent: str = "agent") -> Entry:
        if type(entry_id) is not int:
            raise ValueError("Expected an integer entry id")

        def prepare() -> Receipt[Entry]:
            if (
                not 1 <= entry_id <= len(self._entries)
                or self._entries[entry_id - 1].reversed_at is not None
            ):
                return Receipt.failed(AlreadyReversed(), committed=False)
            entry = self._entries[entry_id - 1]
            reversed_entry = replace(entry, reversed_at=self._session.clock.now)
            return Receipt(reversed_entry, committed=True)

        return await self._write(name, agent, self._reversal_role, prepare)

    async def _write(
        self,
        name: str,
        agent: str,
        role: str | None,
        prepare: Callable[[], Receipt[Entry]],
    ) -> Entry:
        def check() -> Receipt[Entry]:
            result = prepare()
            if result.committed:
                integer(self._revision + 1, 0, 255)
            return result

        # At the limit a replay or conflict still fits. Check again after any
        # delay or deferral.
        if self._revision == 255:
            check()

        async def action() -> Receipt[Entry]:
            result = check()
            if result.committed:
                entry = result.value
                if entry.reversed_at is None:
                    self._entries.append(entry)
                else:
                    self._entries[entry.id - 1] = entry
                self._revision += 1
                if role is not None:
                    self._session.observe(
                        Fact(
                            role,
                            subject=entry.subject,
                            value=entry.amount,
                            revision=self._revision,
                            actor=entry.actor,
                        )
                    )
            return result

        return await self._session.write(name, action, agent=agent)

    def seal(self) -> None:
        if self._seal_role is not None:
            self._session.observe(Fact(self._seal_role))

    def replica(self, lag_ms: int) -> ReplicaView:
        return ReplicaView(self, lag_ms)


class ReplicaView:
    """Read immutable snapshots of the primary's history in virtual time."""

    def __init__(self, ledger: SimLedger, lag_ms: int) -> None:
        self._ledger = ledger
        self._lag_ms = _milliseconds(lag_ms)

    async def read(
        self, name: str, *, subject: int | None = None, agent: str = "agent"
    ) -> tuple[Entry, ...]:
        if subject is not None:
            integer(subject, 0, 255)
        session = self._ledger._session

        async def action() -> tuple[Entry, ...]:
            threshold = session.clock.now - self._lag_ms
            return tuple(
                replace(entry, reversed_at=None)
                if entry.reversed_at is not None and entry.reversed_at > threshold
                else entry
                for entry in self._ledger._entries
                if entry.committed_at <= threshold
                and (subject is None or entry.subject == subject)
            )

        def refuse(_: str) -> Never:
            raise ValueError("A replacement label cannot represent ledger entries")

        result = await session.read(name, action, agent=agent, replacement=refuse)
        return cast(tuple[Entry, ...], result)

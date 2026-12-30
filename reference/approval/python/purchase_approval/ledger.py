"""The reservation service of a purchasing department: the system of record
that approvals spend. Production code talks to the finance service; this
in-memory implementation serves local development and tests, and keeps the same
append-only ledger the service keeps.

The module knows nothing about agents or about any test framework."""

from __future__ import annotations

from dataclasses import dataclass, field


class BudgetExceeded(Exception):
    """The account's balance cannot cover the reservation."""


@dataclass(frozen=True)
class Entry:
    """One line of the append-only ledger: a debit reserves money for a
    request under an idempotency key, and a credit reverses the debit of the
    same key."""

    seq: int
    kind: str
    account: str
    amount: int
    request: str
    key: str


@dataclass
class ReservationService:
    budgets: dict[str, int] = field(default_factory=dict)
    ledger: list[Entry] = field(default_factory=list)
    # The debit that each idempotency key made.
    keys: dict[str, Entry] = field(default_factory=dict)

    @classmethod
    def seeded(cls) -> ReservationService:
        """A cost center with a budget of 100 minor units."""
        return cls({"CC-1": 100})

    def _budget(self, account: str) -> int:
        try:
            return self.budgets[account]
        except KeyError:
            raise ValueError(f"No account {account}") from None

    def _append(
        self, kind: str, account: str, amount: int, request: str, key: str
    ) -> Entry:
        entry = Entry(len(self.ledger) + 1, kind, account, amount, request, key)
        self.ledger.append(entry)
        return entry

    def balance(self, account: str) -> int:
        """The budget less what the account's debits reserve, plus what its
        credits reversed."""
        balance = self._budget(account)
        for e in self.ledger:
            if e.account == account:
                balance += e.amount if e.kind == "credit" else -e.amount
        return balance

    def reserve(
        self,
        account: str,
        amount: int,
        request: str,
        key: str,
        *,
        within_budget: bool = False,
    ) -> Entry:
        """Reserve ``amount`` for ``request`` and return the debit. A key the
        service has seen returns the debit it made and reserves nothing. With
        ``within_budget`` the service checks the balance and debits in one
        step, and refuses a reservation the balance cannot cover; without it a
        reservation may overdraw the account, as the service's older endpoint
        allows, and settlement reverses the overdraft."""
        if amount <= 0:
            raise ValueError("A reservation needs a positive amount")
        made = self.keys.get(key)
        if made is not None:
            if (made.account, made.amount, made.request) != (account, amount, request):
                raise ValueError(f"The key {key} reserved another request")
            return made
        if within_budget and self.balance(account) < amount:
            raise BudgetExceeded(f"The balance of {account} cannot cover {amount}")
        entry = self._append("debit", account, amount, request, key)
        self.keys[key] = entry
        return entry

    def status(self, key: str) -> str:
        """``reserved``, ``reversed`` or ``unknown`` for an idempotency key."""
        if key not in self.keys:
            return "unknown"
        if any(e.kind == "credit" and e.key == key for e in self.ledger):
            return "reversed"
        return "reserved"

    def settle(self, account: str) -> list[Entry]:
        """Reverse the account's latest debits until it is no longer
        overdrawn, as the nightly settlement does, and return the credits. The
        ledger keeps both lines: settlement appends, it never erases."""
        credits: list[Entry] = []
        reversed_keys = {e.key for e in self.ledger if e.kind == "credit"}
        debits = [e for e in self.ledger if e.kind == "debit" and e.account == account]
        for debit in reversed(debits):
            if self.balance(account) >= 0:
                break
            if debit.key in reversed_keys:
                continue
            credits.append(
                self._append("credit", account, debit.amount, debit.request, debit.key)
            )
        return credits

    # What auditors read.

    def gross(self, account: str) -> int:
        """Everything the account's debits reserved, reversed or not."""
        return sum(
            e.amount for e in self.ledger if e.kind == "debit" and e.account == account
        )

    def reservations(self, request: str) -> int:
        """How many debits a request made."""
        return sum(e.kind == "debit" and e.request == request for e in self.ledger)

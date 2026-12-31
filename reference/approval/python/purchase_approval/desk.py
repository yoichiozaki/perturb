"""Purchase approval with two agents. The buyer prices an item and opens a
purchase request; the approver reserves the request's money against the cost
center's budget; and the desk settles the account after every request.
Production code calls :func:`create_desk` with the tools and
:meth:`Desk.handle` for each purchase.

Three policies show where the budget rule can live:

- ``naive``: when a reservation fails, the approver tries again under a new
  key.
- ``guarded``: it tries again only when the balance still appears to cover the
  request.
- ``enforced``: the reservation's key is the request's alias, so a retry is the
  same reservation, and the service checks the budget in the same step as the
  debit.

Settlement reverses an overdraft, so the balance at the end of the day is
covered whichever policy ran. The module knows nothing about any test
framework."""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from .ledger import BudgetExceeded, ReservationService

Policy = Literal["naive", "guarded", "enforced"]


@dataclass(frozen=True)
class PurchaseRequest:
    """What the buyer asks for. Its alias is given once, when the request is
    opened, and never changes."""

    alias: str
    account: str
    item: str
    amount: int


@dataclass(frozen=True)
class Outcome:
    """What the approver decided, and what it read afterwards."""

    request: str
    decision: str
    status: str
    balance: int


class Tools(Protocol):
    """What the agents can do. Production code reaches the catalog and the
    reservation service; a test can reach the same service another way."""

    async def quote(self, item: str) -> int: ...

    async def balance(self, account: str) -> int: ...

    async def reserve(
        self, account: str, amount: int, request: str, key: str, *, within_budget: bool
    ) -> int: ...

    async def status(self, key: str) -> str: ...

    async def settle(self, account: str) -> int: ...


class ServiceTools:
    """The tools over a catalog of prices and the reservation service."""

    def __init__(self, service: ReservationService, catalog: Mapping[str, int]):
        self.service = service
        self.catalog = dict(catalog)

    async def quote(self, item: str) -> int:
        try:
            return self.catalog[item]
        except KeyError:
            raise ValueError(f"No price for {item}") from None

    async def balance(self, account: str) -> int:
        return self.service.balance(account)

    async def reserve(
        self, account: str, amount: int, request: str, key: str, *, within_budget: bool
    ) -> int:
        entry = self.service.reserve(
            account, amount, request, key, within_budget=within_budget
        )
        return entry.seq

    async def status(self, key: str) -> str:
        return self.service.status(key)

    async def settle(self, account: str) -> int:
        return len(self.service.settle(account))


class Buyer:
    """Prices an item and opens a purchase request under a new alias."""

    def __init__(self, tools: Tools, aliases: Callable[[], str]):
        self.tools = tools
        self.aliases = aliases

    async def open(self, item: str, account: str) -> PurchaseRequest:
        amount = await self.tools.quote(item)
        return PurchaseRequest(self.aliases(), account, item, amount)


class Approver:
    """Reserves a request's money if the balance covers it. The workflow
    reads the balance, reserves, and after the result reads the reservation's
    status and the balance again."""

    def __init__(self, tools: Tools, policy: Policy, keys: Callable[[], str]):
        self.tools = tools
        self.policy = policy
        self.keys = keys

    async def approve(self, request: PurchaseRequest) -> Outcome:
        account, amount = request.account, request.amount
        if await self.tools.balance(account) < amount:
            return Outcome(request.alias, "declined", "unknown", 0)
        enforced = self.policy == "enforced"
        # The enforced approver names the reservation by the request, so the
        # service takes a retry for the reservation it already made.
        key = request.alias if enforced else self.keys()
        decision = "pending"
        for attempt in range(2):
            try:
                await self.tools.reserve(
                    account, amount, request.alias, key, within_budget=enforced
                )
                decision = "approved"
                break
            except BudgetExceeded:
                decision = "declined"
                break
            except Exception:
                # The reply did not arrive: the reservation may exist or not.
                if attempt == 1:
                    break
                if (
                    self.policy == "guarded"
                    and await self.tools.balance(account) < amount
                ):
                    break
                if not enforced:
                    key = self.keys()
        status = await self.tools.status(key)
        if decision == "pending" and status == "reserved":
            decision = "approved"
        return Outcome(
            request.alias, decision, status, await self.tools.balance(account)
        )


class Desk:
    """A purchase from request to settlement."""

    def __init__(self, tools: Tools, buyer: Buyer, approver: Approver):
        self.tools = tools
        self.buyer = buyer
        self.approver = approver

    async def handle(self, item: str, account: str) -> Outcome:
        request = await self.buyer.open(item, account)
        outcome = await self.approver.approve(request)
        await self.tools.settle(account)
        return outcome


def create_desk(
    tools: Tools,
    policy: Policy = "naive",
    *,
    aliases: Callable[[], str] | None = None,
    keys: Callable[[], str] | None = None,
) -> Desk:
    """The desk on the given tools. Requests are named PR-1, PR-2, ... and
    reservation keys are random unless the caller supplies its own."""
    numbers = itertools.count(1)

    def numbered() -> str:
        return f"PR-{next(numbers)}"

    def random() -> str:
        return uuid.uuid4().hex

    return Desk(
        tools,
        Buyer(tools, aliases or numbered),
        Approver(tools, policy, keys or random),
    )

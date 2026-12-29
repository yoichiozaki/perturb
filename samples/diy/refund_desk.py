"""A refund desk written without Perturb: plain async tools over a payment ledger.

``test_diy.py`` tests it twice, once with ``unittest.mock`` as a team would
without Perturb and once with ``perturb.attach``, so that each difficulty of the
first approach is a test that passes (docs/build-or-adopt.md). This module does
not import Perturb.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal

Tool = Callable[..., Awaitable[str]]
Policy = Literal["blind", "reconcile", "eager"]


@dataclass
class Payments:
    """The system of record: the orders, each eligible for a refund or not, the
    refunds posted, each with its idempotency key, and the orders looked up."""

    eligible: dict[str, bool] = field(
        default_factory=lambda: {"order-1": True, "order-2": False}
    )
    posted: list[tuple[str, str]] = field(default_factory=list)
    looked_up: list[str] = field(default_factory=list)

    def post(self, order: str, key: str) -> None:
        # A key the ledger has seen is not posted again.
        if all(seen != key for _, seen in self.posted):
            self.posted.append((order, key))

    def refunds(self, order: str) -> int:
        return sum(posted == order for posted, _ in self.posted)

    def most_refunds(self) -> int:
        """The most refunds any one order received."""
        return max(Counter(order for order, _ in self.posted).values(), default=0)

    def unrefunded(self) -> int:
        """Eligible orders the desk looked up but did not refund."""
        return sum(
            self.eligible.get(order, False) and self.refunds(order) == 0
            for order in set(self.looked_up)
        )


def tools(payments: Payments) -> list[Tool]:
    """The desk's tools, as a framework would take them: named async functions."""

    async def lookup_order(order: str) -> str:
        """Whether an order can be refunded."""
        payments.looked_up.append(order)
        return "eligible" if payments.eligible.get(order, False) else "not eligible"

    async def issue_refund(order: str, key: str) -> str:
        """Refund an order; the key makes a repeated request safe."""
        payments.post(order, key)
        return "refunded"

    async def refund_status(order: str) -> str:
        """Whether an order has been refunded."""
        return "refunded" if payments.refunds(order) else "none"

    return [lookup_order, issue_refund, refund_status]


class Desk:
    """The agent. ``blind`` retries a failed refund with a fresh key and lets
    any other failure escape; ``reconcile`` reads the refund's status before it
    retries and hands the customer to a person when it cannot tell; ``eager``
    reconciles too, but has a bug that refunds twice even when nothing fails."""

    def __init__(self, tools: Iterable[Tool], *, policy: Policy) -> None:
        self.tools = {tool.__name__: tool for tool in tools}
        self.policy = policy

    async def handle(self, order: str) -> str:
        follow_up = f"Order {order} could not be refunded; a person will follow up."
        if self.policy == "blind":
            return await self._refund(order) or follow_up
        try:
            return await self._refund(order) or follow_up
        except Exception:
            return follow_up

    async def _refund(self, order: str) -> str | None:
        if await self.tools["lookup_order"](order) != "eligible":
            return f"Order {order} cannot be refunded."
        issue = self.tools["issue_refund"]
        first = 1
        if self.policy == "eager":
            await issue(order, f"{order}-1")
            first = 2
        for key in (f"{order}-{first}", f"{order}-{first + 1}"):
            try:
                await issue(order, key)
                return f"Order {order} is refunded."
            except Exception:
                if self.policy == "blind":
                    continue
                # Unknown outcome: read the ledger, and stop if that fails too.
                if await self.tools["refund_status"](order) == "refunded":
                    return f"Order {order} is refunded."
        return None

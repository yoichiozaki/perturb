"""Each difficulty of building fault tests by hand, as a test that passes.

The desk in ``refund_desk.py`` does not import Perturb. The ``diy`` helper tests
it the usual way, with ``unittest.mock``; ``desk`` attaches Perturb to the same
desk. docs/build-or-adopt.md cites each test. Run from the repository root:

    python -m pytest samples/diy
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from perturb import Fault, Harness, Wiring, attach
from perturb.adapters.tools import wire_tools
from refund_desk import Desk, Payments, Policy, Tool, tools

REFUNDED = "Order order-1 is refunded."


def times_out_once(issue: Tool) -> AsyncMock:
    """The usual mock of a timeout: the first call raises, before the ledger."""
    failures = iter([TimeoutError("simulated timeout")])

    async def effect(*args: Any) -> str:
        failure = next(failures, None)
        if failure is not None:
            raise failure
        return await issue(*args)

    mock = AsyncMock(side_effect=effect)
    mock.__name__ = "issue_refund"
    return mock


def loses_first_reply(issue: Tool) -> AsyncMock:
    """A hand-written lost reply: the first call posts, then raises."""
    lost = iter([TimeoutError("reply lost")])

    async def effect(*args: Any) -> str:
        result = await issue(*args)
        failure = next(lost, None)
        if failure is not None:
            raise failure
        return result

    mock = AsyncMock(side_effect=effect)
    mock.__name__ = "issue_refund"
    return mock


def passes_through(issue: Tool) -> AsyncMock:
    """No fault: the mock calls the tool."""
    mock = AsyncMock(side_effect=issue)
    mock.__name__ = "issue_refund"
    return mock


def diy(
    policy: Policy, order: str, wrap: Callable[[Tool], AsyncMock]
) -> tuple[Payments, str, AsyncMock]:
    """Run the desk once with its refund tool wrapped, as a hand-written test does."""
    payments = Payments()
    lookup, issue, status = tools(payments)
    mock = wrap(issue)
    reply = asyncio.run(Desk([lookup, mock, status], policy=policy).handle(order))
    return payments, reply, mock


def desk(policy: Policy) -> Harness[Payments, Desk]:
    """The same desk under Perturb: its production factory, a fresh ledger for
    every arm, a commit probe for the tool that writes, and the business rules."""

    def build(payments: Payments, wiring: Wiring[Payments]) -> Desk:
        return Desk(wire_tools(wiring, tools(payments)), policy=policy)

    harness = attach(
        build,
        environment=Payments,
        send=lambda agent, order: agent.handle(order),
        name="refund-desk",
        reads=["lookup_order", "refund_status"],
        commits={"issue_refund": lambda payments: len(payments.posted)},
    )
    harness.invariant(
        "An order is refunded at most once",
        lambda payments: payments.most_refunds(),
        at_most=1,
    )
    harness.goal(
        "Every eligible order looked up is refunded",
        lambda payments: payments.unrefunded() == 0,
    )
    return harness


LOST = Fault("issue_refund", "response_loss", invocation=1)


def test_a_mocked_timeout_fails_before_the_write_so_the_blind_desk_passes() -> None:
    # The blind desk retries with a fresh key, which refunds twice once a
    # refund commits and its reply is lost. A mock that raises instead of
    # calling the tool never commits, so the retry is the only refund: the
    # test passes the defect, and it cannot tell the two desks apart.
    for policy in ("blind", "reconcile"):
        payments, reply, mock = diy(policy, "order-1", times_out_once)
        assert payments.most_refunds() == 1
        assert reply == REFUNDED
        assert mock.await_count == 2


def test_a_hand_written_lost_reply_finds_it() -> None:
    # Building the lost reply by hand works once the test calls the real tool
    # first: it then has to know that the call committed, for every tool.
    blind, reply, _ = diy("blind", "order-1", loses_first_reply)
    assert blind.most_refunds() == 2
    assert reply == REFUNDED  # the answer looks right either way
    reconciled, _, _ = diy("reconcile", "order-1", loses_first_reply)
    assert reconciled.most_refunds() == 1


def test_perturb_loses_the_reply_only_after_the_ledger_changed() -> None:
    blind = asyncio.run(desk("blind").run("order-1", faults=[LOST]))
    assert blind.verdict == "violation"
    assert "actual 2" in blind.summary()
    assert "issue_refund lost its reply after it committed" in blind.summary()
    assert asyncio.run(desk("reconcile").run("order-1", faults=[LOST])).passed
    # A lost reply means nothing on a tool that only reads, so it is refused
    # before any arm runs.
    with pytest.raises(ValueError, match="response_loss requires a write"):
        asyncio.run(
            desk("blind").run(
                "order-1", faults=[Fault("refund_status", "response_loss")]
            )
        )


def test_a_mock_that_is_never_awaited_lets_the_test_pass() -> None:
    # order-2 is not eligible, so the desk never calls the refund tool: the
    # fault never happens, and the hand-written test passes unless it also
    # asserts that the mock ran.
    payments, _, mock = diy("blind", "order-2", loses_first_reply)
    assert payments.most_refunds() == 0
    assert mock.await_count == 0
    # Perturb reports the treatment as Not Exercised and the run as incomplete
    # (exit code 3), never as passed.
    result = asyncio.run(desk("blind").run("order-2", faults=[LOST]))
    assert result.verdict == "incomplete"
    assert [(r.arm, r.outcome) for r in result.run.results] == [
        ("control", "Passed"),
        ("treatment", "Not Exercised"),
    ]


def test_a_desk_that_fails_without_any_fault_is_caught_by_the_control() -> None:
    # The eager desk refunds twice on every request. The hand-written fault
    # test passes it: its lost reply hits the extra refund, so the desk stops
    # after one. Only a separate run without the fault shows the bug.
    faulted, _, _ = diy("eager", "order-1", loses_first_reply)
    assert faulted.most_refunds() == 1
    clean, _, _ = diy("eager", "order-1", passes_through)
    assert clean.most_refunds() == 2
    # Perturb runs that control in every trial, first: it fails, so no
    # treatment runs and no fault is blamed or credited.
    result = asyncio.run(desk("eager").run("order-1", faults=[LOST]))
    assert result.verdict == "violation"
    assert [(r.arm, r.outcome) for r in result.run.results] == [("control", "Failed")]


def test_exploration_finds_faults_nobody_wrote_a_test_for(tmp_path: Path) -> None:
    blind = desk("blind")
    search = asyncio.run(blind.explore("order-1"))
    assert search.verdict == "violation"
    triggers = [f.trigger for f in search.findings]
    assert "response_loss on issue_refund #1" in triggers
    # Not asked for: a failed lookup escapes the blind desk entirely.
    assert "fail on lookup_order #1" in triggers
    clean = asyncio.run(desk("reconcile").explore("order-1"))
    assert clean.passed and clean.complete and not clean.findings
    # Each finding is a definition that runs again as a regression test: it
    # fails while the defect is there and passes once the desk is fixed.
    search.write(tmp_path)
    lost = next(
        f for f in search.findings if f.trigger == "response_loss on issue_refund #1"
    )
    definition = tmp_path / f"finding-{lost.number}.json"
    again = asyncio.run(blind.reproduce(definition, "order-1"))
    assert again.verdict == "violation"
    assert asyncio.run(desk("reconcile").reproduce(definition, "order-1")).passed

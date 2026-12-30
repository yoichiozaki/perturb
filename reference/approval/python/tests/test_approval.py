"""Perturb tests of purchase approval. Everything Perturb needs is in this file:
the application under ``purchase_approval`` does not import Perturb.

Run from the repository root:

    python -m pytest reference/approval/python/tests
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import pytest
from perturb import Capability, Experiment, Fact, Receipt, Run, Session, Trial, run
from perturb.reporting import explain, read_record, report
from purchase_approval import (
    BudgetExceeded,
    Policy,
    ReservationService,
    ServiceTools,
    create_desk,
)

HERE = Path(__file__).resolve().parents[2]
# The definitions that every language runs, and the summaries all print.
EXPERIMENTS = HERE / "experiments"
EXPECTED = HERE / "expected"
# Where the records are also written, for the command lines to replay and
# compare across the languages (reference/approval/check.py).
OUT = os.environ.get("PERTURB_REFERENCE_OUT")

ACCOUNT, ITEM, PRICE = "CC-1", "laptop", 70
# The host reports the ledger in tens of minor units: one fact per ten.
UNIT = 10
OPERATIONS: dict[str, Capability] = {
    "quote": "read",
    "balance": "read",
    "reserve": "write",
    "status": "read",
    "settle": "write",
}
POLICIES: tuple[Policy, ...] = ("naive", "guarded", "enforced")


class Probed:
    """The application's tools over the same service, each a Perturb
    operation. Inside each write the host reads what the ledger gained and
    reports it as facts, so every fact names the call that posted it."""

    def __init__(self, session: Session, service: ReservationService):
        self.session = session
        self.service = service
        self.tools = ServiceTools(service, {ITEM: PRICE})
        # What the approver read first: a replace fault returns this balance.
        self.opening = service.balance(ACCOUNT)

    def report(self, before: int) -> None:
        for e in self.service.ledger[before:]:
            if e.kind == "debit":
                self.session.observe(
                    Fact("reservation", subject=_number(e.request), value=e.amount)
                )
            for _ in range(e.amount // UNIT):
                self.session.observe(Fact(e.kind, subject=1))

    async def quote(self, item: str) -> int:
        return cast(
            int,
            await self.session.read(
                "quote", lambda: self.tools.quote(item), agent="buyer"
            ),
        )

    async def balance(self, account: str) -> int:
        return cast(
            int,
            await self.session.read(
                "balance",
                lambda: self.tools.balance(account),
                agent="approver",
                replacement=lambda _: self.opening,
            ),
        )

    async def reserve(
        self, account: str, amount: int, request: str, key: str, *, within_budget: bool
    ) -> int:
        async def act() -> Receipt[int]:
            before = len(self.service.ledger)
            try:
                seq = await self.tools.reserve(
                    account, amount, request, key, within_budget=within_budget
                )
            except BudgetExceeded as error:
                return Receipt.failed(error, committed=False)
            self.report(before)
            return Receipt(seq, len(self.service.ledger) > before)

        return await self.session.write("reserve", act, agent="approver")

    async def status(self, key: str) -> str:
        return await self.session.read(
            "status", lambda: self.tools.status(key), agent="approver"
        )

    async def settle(self, account: str) -> int:
        async def act() -> Receipt[int]:
            before = len(self.service.ledger)
            credits = await self.tools.settle(account)
            self.report(before)
            return Receipt(credits, credits > 0)

        return await self.session.write("settle", act, agent="finance")


def _number(alias: str) -> int:
    return int(alias.removeprefix("PR-"))


def approval(policy: Policy) -> Callable[[Session], Awaitable[dict[str, int]]]:
    """One purchase of 70 against a budget of 100, through the production
    desk, on a fresh service for every arm."""

    async def scenario(session: Session) -> dict[str, int]:
        service = ReservationService.seeded()
        tools = Probed(session, service)
        for _ in range(service.balance(ACCOUNT) // UNIT):
            session.observe(Fact("budget", subject=1))
        outcome = await create_desk(tools, policy).handle(ITEM, ACCOUNT)
        session.mark(outcome.decision, agent="approver")
        session.observe(Fact("ledger"))
        return {
            "balance": service.balance(ACCOUNT),
            "gross": service.gross(ACCOUNT),
            "reservations": service.reservations(outcome.request),
        }

    return scenario


@functools.cache
def ran(name: str, policy: Policy) -> Run:
    """Each definition's run with each policy, once for every test."""
    plan = Experiment.parse(json.loads((EXPERIMENTS / f"{name}.json").read_bytes()))
    return asyncio.run(
        run(
            plan,
            approval(policy),
            target="approval",
            operations=OPERATIONS,
            variant=policy,
        )
    )


def ledger(row: Trial) -> str:
    """The arm's facts, each run of one role from one call on one line: what
    the ledger gained in which attempt."""
    parts: list[str] = []
    runs: list[tuple[Fact, int]] = []
    for f in row.facts:
        if runs and (runs[-1][0].role, runs[-1][0].call) == (f.role, f.call):
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((f, 1))
    for f, n in runs:
        if f.role == "ledger":
            continue
        amount = f.value if f.role == "reservation" else n * UNIT
        where = f" by {row.events[f.call - 1].name} call {f.call}" if f.call else ""
        parts.append(f"{f.role} {amount}{where}")
    return "; ".join(parts)


def summary(result: Run) -> str:
    """What every language prints for a run, word for word."""
    lines = [f"{result.name} {result.variant}: {result.verdict}"]
    for row in result.results:
        lines.append(f"  {explain(row, result.design)}")
        if row.facts:
            lines.append(f"    ledger: {ledger(row)}")
        metrics = ", ".join(f"{k} {row.metrics[k]}" for k in sorted(row.metrics))
        lines.append(f"    metrics: {metrics}")
    return "\n".join(lines) + "\n"


VERDICTS = {
    "approval": {"naive": "violation", "guarded": "violation", "enforced": "passed"},
    "approval-loss": {"naive": "violation", "guarded": "passed", "enforced": "passed"},
    "approval-v1": {"naive": "passed", "guarded": "passed", "enforced": "passed"},
}


@pytest.mark.parametrize("name", sorted(VERDICTS))
def test_summaries(name: str, tmp_path: Path) -> None:
    printed = ""
    for policy in POLICIES:
        result = ran(name, policy)
        assert result.verdict == VERDICTS[name][policy], (name, policy)
        report(result, tmp_path / policy)
        # Readers recompute every decision from the record.
        assert read_record(tmp_path / policy / "run.json") == result
        if OUT is not None:
            report(result, Path(OUT) / "python" / f"{name}-{policy}")
        printed += summary(result)
    # The C# and TypeScript reference applications print the same, word for word.
    assert printed == (EXPECTED / f"{name}.txt").read_text(encoding="utf-8")


def treatment(name: str, policy: Policy) -> Trial:
    (row,) = [r for r in ran(name, policy).results if r.arm == "treatment"]
    return row


def test_a_lost_reply_and_a_stale_balance_spend_the_budget_twice() -> None:
    for policy in ("naive", "guarded"):
        row = treatment("approval", policy)
        assert row.metrics["gross"] == 140
        assert row.metrics["reservations"] == 2
        # Settlement reversed the second reservation: the end looks right.
        assert row.metrics["balance"] == 30
        assert row.issues == ("check-1", "check-2")
        assert [d.reason for d in row.decisions] == ["exhausted", "excess", "ok"]
    row = treatment("approval", "enforced")
    assert (row.metrics["gross"], row.metrics["reservations"]) == (70, 1)
    assert row.outcome == "Passed"


def test_every_approver_approves_the_purchase() -> None:
    # The decision is right in every arm: what goes wrong is the money. The
    # enforced approver's retry finds the reservation its lost reply made, and
    # the guarded one that stopped reads the status of the first attempt.
    for name in ("approval", "approval-loss"):
        for policy in POLICIES:
            for row in ran(name, policy).results:
                marks = [e.name for e in row.events if e.kind == "mark"]
                assert marks == ["approved"], (name, policy, row.arm)


def test_both_injections_applied() -> None:
    for policy in POLICIES:
        injected = [
            (e.name, e.exposure)
            for e in treatment("approval", policy).events
            if e.kind == "inject"
        ]
        assert injected == [("response_loss", "applied"), ("replace", "applied")]


def test_each_debit_names_the_attempt_that_posted_it() -> None:
    row = treatment("approval", "naive")
    calls = {f.call for f in row.facts if f.role == "debit"}
    assert len(calls) == 2
    assert all(row.events[c - 1].name == "reserve" for c in calls)
    # The settlement's credits name the settlement.
    (settled,) = {f.call for f in row.facts if f.role == "credit"}
    assert row.events[settled - 1].name == "settle"
    # The budget was reported before any call.
    assert {f.call for f in row.facts if f.role == "budget"} == {0}


def test_a_lost_reply_alone_defeats_only_the_naive_approver() -> None:
    assert treatment("approval-loss", "naive").metrics["gross"] == 140
    # The guarded approver reads the balance the first reservation left, 30,
    # and does not try again.
    row = treatment("approval-loss", "guarded")
    assert (row.metrics["gross"], row.outcome) == (70, "Passed")
    assert [e.name for e in row.events if e.kind == "call"].count("reserve") == 1


def test_the_balance_after_settlement_passes_the_broken_approvers() -> None:
    # Negative control: judged by the final balance alone, the approvers that
    # spent 140 of a budget of 100 pass, because settlement reversed 70.
    for policy in ("naive", "guarded"):
        row = treatment("approval-v1", policy)
        assert row.outcome == "Passed"
        assert (row.metrics["balance"], row.metrics["gross"]) == (30, 140)


def test_the_service_reserves_once_per_key_and_within_budget() -> None:
    service = ReservationService.seeded()
    first = service.reserve(ACCOUNT, 70, "PR-1", "PR-1", within_budget=True)
    assert service.reserve(ACCOUNT, 70, "PR-1", "PR-1", within_budget=True) == first
    with pytest.raises(ValueError, match="reserved another request"):
        service.reserve(ACCOUNT, 70, "PR-2", "PR-1")
    with pytest.raises(BudgetExceeded):
        service.reserve(ACCOUNT, 70, "PR-2", "PR-2", within_budget=True)
    # The older endpoint overdraws; settlement reverses the latest debit.
    service.reserve(ACCOUNT, 70, "PR-2", "PR-2")
    assert service.balance(ACCOUNT) == -40
    (credit,) = service.settle(ACCOUNT)
    assert (credit.kind, credit.key, service.balance(ACCOUNT)) == ("credit", "PR-2", 30)
    assert (service.status("PR-1"), service.status("PR-2")) == ("reserved", "reversed")
    assert service.settle(ACCOUNT) == []
    assert service.gross(ACCOUNT) == 140


def test_the_application_does_not_import_perturb() -> None:
    import purchase_approval

    for module in Path(purchase_approval.__file__).parent.glob("*.py"):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not any(n.split(".")[0] == "perturb" for n in names), module

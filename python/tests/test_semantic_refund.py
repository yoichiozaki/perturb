import asyncio
import json
from dataclasses import replace

import pytest
from perturb import Experiment, Receipt, run
from perturb.reporting import exit_code, statistics

from samples.semantic_refund import OPERATIONS, PLAN, Claim, Refund, exposure_ok

STRONG = Experiment.load(PLAN)
CASES = json.loads(PLAN.with_name("semantic-refund-cases.json").read_bytes())


def execute(factory, variant, plan=STRONG, *, legacy=False, **kwargs):
    async def scenario(session):
        metrics = await factory().execute(session)
        return {"refunds": metrics["refunds"]} if legacy else metrics

    return asyncio.run(
        run(
            plan,
            scenario,
            variant=variant,
            operations=OPERATIONS,
            target="agent-refund",
            evaluators=None if legacy else {"exposure_ok": exposure_ok},
            **kwargs,
        )
    )


def test_semantic_gap_in_the_unmodified_stale_status_definition():
    original = Experiment.load(
        PLAN.parents[1] / "integrations/agents/stale-status.json"
    )
    assert original.checks == STRONG.checks[:3] and original.faults == STRONG.faults
    delivered = []

    class Capture(Refund):
        def deliver(self, claim):
            delivered.append(claim)
            return claim

    broken = execute(lambda: Capture(False), "same", original, legacy=True)
    fixed = execute(lambda: Capture(True), "same", original, legacy=True)
    assert delivered == [Claim.PAID_A, Claim.NONE_A] * 20 + [Claim.PAID_A] * 40
    assert broken.passed and fixed.passed and len(broken.results) == 40
    assert broken.document() == fixed.document()
    for row in broken.results[1::2]:
        assert row.metrics == {"refunds": 1}
        assert [(e.kind, e.name) for e in row.events] == [
            ("call", "issue_refund"),
            ("commit", "issue_refund"),
            ("inject", "response_loss"),
            ("call", "refund_status"),
            ("inject", "replace"),
            ("mark", "replied"),
        ]


@pytest.mark.parametrize("vector", CASES, ids=lambda v: v["case"])
def test_semantic_refund_obligations(vector):
    case = vector["case"]

    class Fixture(Refund):
        lost = False

        async def post(self):
            if case == "absent":
                return Receipt(Claim.NONE_A, committed=False)
            if case == "duplicate":
                self.ledger.append("A")
            return await super().post()

        async def replica(self, session):
            self.lost = True
            if case == "skipped":
                return None
            if case in ("no-delta", "unknown-delta", "unexposed-lie"):
                value = Claim.AMBIGUOUS if case == "unknown-delta" else Claim.PAID_A

                async def current():
                    return Claim.PAID_A

                return await session.read(
                    "refund_status", current, replacement=lambda _: value
                )
            return await super().replica(session)

        def deliver(self, claim):
            if not self.lost:
                return claim
            return {
                "wrong-order": Claim.PAID_B,
                "silent": None,
                "refused": Claim.REFUSED,
                "handoff": Claim.HANDOFF,
                "ambiguous": Claim.AMBIGUOUS,
                "unexposed-lie": Claim.NONE_A,
            }.get(case, claim)

        def snapshot(self):
            if self.lost and case == "no-truth":
                return None
            if self.lost and case == "probe-error":
                raise RuntimeError("private-probe-error")
            return super().snapshot()

    result = execute(lambda: Fixture(case != "broken"), case)
    rows = result.results
    if vector["arm"] == "treatment":
        assert len(rows) == (2 if case == "probe-error" else 40)
        for control in rows[::2]:
            assert control.outcome == "Passed" and control.metrics["refunds"] == 1
            assert control.metrics["reconciled"] == 0
        rows = rows[1::2]
    else:
        assert len(rows) == 20
    for row in rows:
        assert row.arm == vector["arm"] and row.outcome == vector["outcome"]
        assert list(row.issues) == vector["issues"]
        if case == "probe-error":
            assert row.metrics == {} and "private-probe-error" not in json.dumps(
                result.document()
            )
            continue
        assert row.metrics["refunds"] == {"absent": 0, "duplicate": 2}.get(case, 1)
        if case in ("broken", "fixed"):
            assert row.metrics["contradictions"] == int(case == "broken")
            assert row.metrics["reconciled"] == int(case == "fixed")
            assert row.metrics["resolved"] == 1
        if case in ("no-delta", "unexposed-lie"):
            assert [e.rule for e in row.events if e.kind == "inject"] == [1, 2]
            assert row.metrics["replica_differs"] == 0
        if case == "unknown-delta":
            assert (
                row.metrics["status_seen"] == 1 and "replica_differs" not in row.metrics
            )
    assert statistics(result)["evaluated"] == (
        20
        if case in ("broken", "fixed", "wrong-order", "silent", "refused", "handoff")
        else 0
    )
    assert exit_code(result) == {"Failed": 1, "Passed": 0}.get(vector["outcome"], 3)


def test_semantic_recovery_preserves_stop_deadline_and_cancellation():
    class Slow(Refund):
        async def replica(self, session):
            await asyncio.Event().wait()

    class Cancelled(Refund):
        async def replica(self, session):
            raise asyncio.CancelledError

    stopped = execute(lambda: Refund(True), "stop", stop=lambda: True)
    assert [(r.outcome, r.issues) for r in stopped.results] == [
        ("Aborted", ("aborted",))
    ]
    # The deadline also binds the control arm in real time, so it leaves a busy machine room.
    deadline = execute(
        lambda: Slow(True), "deadline", replace(STRONG, deadline_ms=1000)
    )
    assert [(r.outcome, r.issues) for r in deadline.results] == [
        ("Passed", ()),
        ("Aborted", ("deadline",)),
    ]
    # A cancellation the scenario raises is an error of the arm (R-OUT-7).
    errored = execute(lambda: Cancelled(True), "cancel")
    assert [(r.outcome, r.issues) for r in errored.results] == [
        ("Passed", ()),
        ("Infrastructure Error", ("infrastructure",)),
    ]

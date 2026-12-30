"""A lost refund reply with stale status, and the ledger's shared vectors (#92)."""

import asyncio
import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from perturb import (
    AlreadyReversed,
    Entry,
    Experiment,
    Fact,
    IdempotencyConflict,
    Injected,
    Receipt,
    RevisionConflict,
    SimLedger,
    run,
)

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/sim-ledger.json").read_bytes())


def _refund(scenario, variant):
    return asyncio.run(
        run(
            Experiment.parse(VECTORS["refund"]),
            scenario,
            target="payments",
            operations={"issue_refund": "write", "refund_status": "read"},
            variant=variant,
        )
    )


@pytest.mark.parametrize("case", VECTORS["refunds"], ids=lambda c: c["variant"])
def test_lost_refund_reply(case):
    variant = case["variant"]

    async def scenario(session):
        ledger = None if variant == "dict" else SimLedger(session)
        key = "order-1" if variant == "fixed" else None
        counts = {}

        # Negative control: immediately visible state hides the unsafe retry.
        async def post():
            counts[1] = counts.get(1, 0) + 1
            session.observe(Fact("post", 1, 3500, counts[1]))
            return Receipt(None, committed=True)

        async def status():
            return counts.get(1, 0)

        async def issue():
            if ledger is None:
                await session.write("issue_refund", post)
            else:
                await ledger.post("issue_refund", subject=1, amount=3500, key=key)

        try:
            await issue()
        except Injected as fault:
            assert fault.kind == "response_loss"
            visible = (
                await session.read("refund_status", status)
                if ledger is None
                else await ledger.replica(lag_ms=5000).read("refund_status", subject=1)
            )
            if not visible:
                await issue()
        if ledger is None:
            session.observe(Fact("ledger"))
            return {"refunds": counts[1]}
        ledger.seal()
        return {"refunds": ledger.revision}

    result = _refund(scenario, variant)
    assert result.verdict == case["verdict"], result.results[0].error
    control, treatment = result.results
    assert control.outcome == "Passed" and control.metrics == {"refunds": 1}
    assert treatment.metrics == {"refunds": case["posts"]}
    assert treatment.issues == (("check-1",) if variant == "broken" else ())
    assert [f.role for f in treatment.facts] == ["post"] * case["posts"] + ["ledger"]
    assert [(e.kind, e.name) for e in treatment.events] == [
        ("call", "issue_refund"),
        ("commit", "issue_refund"),
        ("inject", "response_loss"),
        ("call", "refund_status"),
    ] + [("call", "issue_refund")] * (case["attempts"] - 1) + [
        ("commit", "issue_refund")
    ] * (case["posts"] - 1)


@pytest.mark.parametrize("defect", ["post", "seal"])
def test_swallowed_fact_error_still_ends_the_arm(defect):
    async def scenario(session):
        ledger = SimLedger(session)
        with pytest.raises(ValueError):
            if defect == "post":
                # A valid slot, but this definition declares only subject 1.
                await ledger.post("issue_refund", subject=2, amount=3500)
            else:
                ledger.seal()
                ledger.seal()
        return {"refunds": ledger.revision}

    result = _refund(scenario, defect)
    (row,) = result.results
    assert result.verdict == "incomplete" and row.outcome == "Infrastructure Error"
    assert not row.metrics and not row.facts


def _sequence(scenario):
    result = asyncio.run(
        run(
            Experiment.parse(VECTORS["sequence"]),
            scenario,
            target="payments",
            operations={
                "post": "write",
                "reverse": "write",
                "status": "read",
                "audit": "read",
            },
        )
    )
    for row in result.results:
        if row.error is not None:
            raise row.error
    assert result.verdict == "passed"
    return result.results


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_ledger_history(case):
    entries = {k: Entry(**v) for k, v in case["entries"].items()}

    async def scenario(session):
        ledger = SimLedger(session, **case["options"])
        assert ledger.revision == 0
        snapshots = []
        for step in case["steps"]:
            if "advance" in step:
                await session.clock.sleep(step["advance"])
            elif "probe" in step:
                assert ledger.committed(step["probe"]) is step["live"]
            elif "read" in step:
                view = ledger.replica(step["read"])
                seen = await view.read("status", subject=step.get("subject"), agent="R")
                snapshots.append((seen, step["entries"]))
            else:
                operation = (
                    ledger.post("post", **step["post"], agent="W")
                    if "post" in step
                    else ledger.reverse("reverse", step["reverse"], agent="W")
                )
                try:
                    entry = await operation
                except (
                    AlreadyReversed,
                    IdempotencyConflict,
                    RevisionConflict,
                ) as error:
                    assert type(error).__name__ == step.get("error")
                else:
                    assert "entry" in step and entry == entries[step["entry"]]
                assert ledger.revision == step["revision"]
        ledger.seal()
        snapshots.append((await ledger.replica(0).read("audit"), case["primary"]))
        # Compare after all changes: an earlier snapshot must not show a later reversal.
        for seen, names in snapshots:
            assert seen == tuple(entries[k] for k in names)
        return {}

    for row in _sequence(scenario):
        assert row.facts == tuple(Fact(**item) for item in case["facts"])
        assert [e.call for e in row.events if e.kind == "commit"] == case["commits"]
        assert all(e.kind != "unknown" for e in row.events)
        for event in row.events:
            if event.name in ("post", "reverse", "status"):
                assert event.agent == ("R" if event.name == "status" else "W")


def test_bad_inputs_and_revision_overflow_do_not_dispatch():
    async def scenario(session):
        ledger = SimLedger(session, post_role=None, reversal_role=None)
        for value in (-1, True, 0.5, "0"):
            with pytest.raises(ValueError):
                SimLedger(session, key_ttl_ms=value)
            with pytest.raises(ValueError):
                ledger.replica(value)
        for field in ("subject", "amount", "actor", "expected_revision"):
            for value in (-1, False, 1.5, 1_000_001 if field == "amount" else 256):
                payload = {"subject": 1, "amount": 1, field: value}
                with pytest.raises(ValueError):
                    await ledger.post("post", **payload)
        with pytest.raises(ValueError):
            await ledger.post("post", subject=1, amount=1, key=True)
        with pytest.raises(ValueError):
            await ledger.reverse("reverse", True)
        with pytest.raises(ValueError):
            await ledger.replica(0).read("status", subject=256)

        for n in range(255):
            entry = await ledger.post("post", subject=n, amount=1, expected_revision=n)
        with pytest.raises(FrozenInstanceError):
            entry.reversed_at = 1
        with pytest.raises(ValueError):
            await ledger.post("post", subject=0, amount=0)
        with pytest.raises(ValueError):
            await ledger.reverse("reverse", 1)
        assert ledger.revision == 255
        primary = await ledger.replica(0).read("audit")
        assert len(primary) == 255 and all(e.reversed_at is None for e in primary)
        return {}

    for row in _sequence(scenario):
        assert sum(e.kind == "call" for e in row.events) == 256

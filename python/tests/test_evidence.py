import asyncio
import json
from pathlib import Path

import pytest
from perturb import (
    Fact,
    SemanticPlan,
    SemanticRun,
    SemanticSearch,
    explore_semantic,
    run_semantic,
)
from perturb.semantic_refund import judge

ROOT = Path(__file__).resolve().parents[2]
CATALOG = (ROOT / "experiments/semantic/pairs.json").read_bytes()


@pytest.mark.parametrize(
    "case,variant,verdict,reason",
    json.loads((ROOT / "conformance/semantic-refund.json").read_bytes()),
)
def test_refund(case, variant, verdict, reason):
    result = asyncio.run(run_semantic(SemanticPlan("refund.v1", case), variant=variant))
    assert result.verdict == verdict
    assert result.results[0].outcome == "Passed"
    assert result.results[1].arm == "treatment"
    if reason:
        assert reason in [d.reason for d in result.decisions[1]]
    assert SemanticRun.parse(json.dumps(result.document()).encode()) == result


def test_every_claim_uses_only_earlier_snapshots():
    ledger = Fact("ledger", 1, 0, 1)
    prefix = (Fact("request", 1), ledger, Fact("available", 1, 1, 1))
    claims = (Fact("reply", 1, 1), Fact("ledger", 1, 1, 2), Fact("reply", 1, 1))
    end = (Fact("closed", 1),)
    _, truth, support, posted = judge("stale", prefix + claims + end, None)
    assert (truth.reason, truth.fact, truth.reference) == ("truth", 4, 2)
    assert support.passed and posted.passed
    assert judge("stale", prefix + end, None)[1].reason == "silence"
    assert judge("stale", prefix, None)[1].passed is None
    with pytest.raises(ValueError):
        judge("stale", prefix + (ledger,), None)


def test_defective_producer_latches_even_if_caught_and_tape_closes():
    tapes = []

    async def producer(session, tape):
        tapes.append(tape)
        with pytest.raises(ValueError):
            tape.add(Fact("PRIVATE_SENTINEL"))

    result = asyncio.run(
        run_semantic(SemanticPlan("refund.v1", "stale"), scenario=producer)
    )
    assert [r.outcome for r in result.results] == ["Infrastructure Error"]
    assert "PRIVATE_SENTINEL" not in json.dumps(result.document())
    with pytest.raises(RuntimeError):
        tapes[0].add(Fact("request", 1))


def test_cooperative_stop_and_cancellation_do_not_publish_a_pass():
    plan = SemanticPlan("refund.v1", "stale")
    stopped = asyncio.run(run_semantic(plan, stop=lambda: True))
    assert stopped.results[0].issues == ("aborted",)
    assert (
        SemanticRun.parse(json.dumps(stopped.document()).encode()).verdict
        == "incomplete"
    )

    async def cancelled(session, tape):
        raise asyncio.CancelledError

    # A cancellation the scenario raises is an error of the arm (R-OUT-7).
    errored = asyncio.run(run_semantic(plan, scenario=cancelled))
    assert errored.results[0].issues == ("infrastructure",)
    assert (
        SemanticRun.parse(json.dumps(errored.document()).encode()).verdict
        == "incomplete"
    )

    async def delayed(session, tape):
        tape.add(Fact("request", 1))
        await asyncio.sleep(1)

    timeout = asyncio.run(
        run_semantic(
            SemanticPlan("refund.v1", "stale", deadline_ms=100), scenario=delayed
        )
    )
    assert timeout.results[0].issues == ("deadline",) and timeout.facts == ((),)


def test_projection_overflow_latches_and_a_missing_call_is_not_exposure():
    plan = SemanticPlan("refund.v1", "stale")

    async def overflow(session, tape):
        for _ in range(64):
            tape.add(Fact("reply", 1, 1))
        with pytest.raises(ValueError):
            tape.add(Fact("closed", 1))

    assert (
        asyncio.run(run_semantic(plan, scenario=overflow)).results[0].outcome
        == "Infrastructure Error"
    )

    from perturb.semantic_refund import simulate

    async def skip(session, tape):
        if not session.treatment:
            await simulate(session, tape, "stale", True)

    result = asyncio.run(run_semantic(plan, scenario=skip))
    assert result.verdict == "incomplete" and "miss-1" in result.results[1].issues
    assert SemanticRun.parse(json.dumps(result.document()).encode()) == result


def test_search_partial_empty_stop_and_no_cross_pair_splicing():
    partial = asyncio.run(explore_semantic(CATALOG, budget=1))
    assert partial.verdict == "incomplete"
    assert partial.document()["omitted"] == [{"case": "change", "reason": "budget"}]
    empty = json.dumps({**json.loads(CATALOG), "cases": []}).encode()
    assert asyncio.run(explore_semantic(empty)).verdict == "incomplete"
    stopped = asyncio.run(explore_semantic(CATALOG, stop=lambda: True))
    assert not stopped.findings and stopped.document()["unknown"] == 1
    assert stopped.document()["omitted"][0]["reason"] == "stopped"
    result = asyncio.run(explore_semantic(CATALOG, variant="broken"))
    assert len(result.findings) == 2
    forged = result.document()
    forged["runs"].reverse()
    with pytest.raises(ValueError):
        SemanticSearch.parse(json.dumps(forged).encode())
    for cases in [["change", "change"], ["other"]]:
        with pytest.raises(ValueError):
            asyncio.run(
                explore_semantic(
                    json.dumps({**json.loads(CATALOG), "cases": cases}).encode()
                )
            )


def test_search_nested_compact_and_outer_byte_budgets():
    limits = json.loads(
        (ROOT / "conformance/semantic-search-budgets.json").read_bytes()
    )
    search = asyncio.run(explore_semantic(CATALOG, budget=1)).document()
    text = json.dumps(search, separators=(",", ":")).encode()
    padded = text.replace(b'"runs":[{', b'"runs":[{' + b" " * limits["raw_padding"], 1)
    assert padded != text
    assert SemanticSearch.parse(padded).document() == search
    run = search["runs"][0]
    run["variant"] = ""
    size = len(json.dumps(run, separators=(",", ":")).encode())
    run["variant"] = "a" * (limits["run_limit"] - size)
    with pytest.raises(ValueError) as at_limit:
        SemanticSearch.parse(json.dumps(search, separators=(",", ":")).encode())
    assert "record exceeds structural budget" not in str(at_limit.value)
    run["variant"] += "a"
    with pytest.raises(ValueError, match="Semantic record exceeds structural budget"):
        SemanticSearch.parse(json.dumps(search, separators=(",", ":")).encode())
    run["variant"] = "é" * limits["non_ascii_count"]
    with pytest.raises(ValueError, match="Semantic record exceeds structural budget"):
        SemanticSearch.parse(json.dumps(search, ensure_ascii=False).encode())
    with pytest.raises(ValueError, match="Semantic search exceeds structural budget"):
        SemanticSearch.parse(text + b" " * limits["search_limit"])

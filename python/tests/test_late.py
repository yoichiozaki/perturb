"""Requests that complete after the agent moved on (``late``, ADR 0064, #80):
the shared vectors of conformance/late.json and the late-refund target."""

import asyncio
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from perturb import Experiment, Fact, Injected, Receipt, explore, run
from perturb.reporting import explain, read_record
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/late.json").read_bytes())
RUNS = {r["name"]: r for r in VECTORS["runs"]}
SCHEMA = Draft202012Validator(
    json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
)


def workload(steps):
    """The scripted agent of the vectors. ``pay:KEY`` writes pay once with the
    key; a key the ledger holds posts nothing, and a new one posts a payment
    that records the attempt that made it and reports a payment fact.
    ``pay?:KEY`` posts likewise but cannot tell whether it did, and
    ``pay-settle:KEY`` settles inside the write. An injected signal is caught
    and its kind marked. ``status`` reads whether any payment posted and marks
    the answer, ``wait:MS`` waits on the arm's clock and ``settle`` settles.
    Then the ledger's seal is reported."""

    async def scenario(s):
        ledger: list[tuple[str, int]] = []

        def pay(key, verb):
            async def post():
                if verb == "pay-settle":
                    await s.settle()
                if any(k == key for k, _ in ledger):
                    return Receipt(True, False)
                ledger.append((key, s.attempt))
                s.observe(Fact("payment", subject=1, value=100))
                return Receipt.unknown(True) if verb == "pay?" else Receipt(True, True)

            return post

        async def status():
            return "paid" if ledger else "missing"

        for step in steps:
            verb, _, arg = step.partition(":")
            if verb in ("pay", "pay?", "pay-settle"):
                try:
                    await s.write("pay", pay(arg, verb))
                except Injected as error:
                    s.mark(error.kind)
            elif verb == "status":
                s.mark(await s.read("status", status))
            elif verb == "wait":
                await s.clock.sleep(int(arg))
            else:
                await s.settle()
        s.observe(Fact("ledger"))
        return {"payments": len(ledger), "first": ledger[0][1] if ledger else 0}

    return scenario


def definition(changes):
    """The base definition with the changes applied; a null value removes the field."""
    document = {**VECTORS["base"], **changes}
    for key, value in changes.items():
        if value is None:
            del document[key]
    return document


def record(case):
    plan = Experiment.parse(definition(case["changes"]))
    return asyncio.run(
        run(
            plan,
            workload(case["steps"]),
            target="pay",
            operations=VECTORS["operations"],
        )
    )


def _refusal(read):
    try:
        read()
    except ValueError as error:
        return str(error)
    return None


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_a_late_request_completes_as_its_call(case, tmp_path):
    result = record(case)
    document = json.loads(json.dumps(result.document()))
    assert document["results"] == case["results"]
    assert document["verdict"] == case["verdict"]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _refusal(lambda: read_record(path)) is None
    assert read_record(path).verdict == case["verdict"]


@pytest.mark.parametrize("forgery", VECTORS["forgeries"], ids=lambda f: f["name"])
def test_a_forged_completion_is_refused(forgery, tmp_path):
    document = json.loads(json.dumps(record(RUNS[forgery["run"]]).document()))
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _refusal(lambda: read_record(path)) is None
    *parents, last = forgery["path"]
    node = document
    for key in parents:
        node = node[key]
    node[last] = forgery["value"]
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _refusal(lambda: read_record(path)) is not None


@pytest.mark.parametrize("case", VECTORS["definitions"], ids=lambda c: c["name"])
def test_a_late_definition_writes_its_canonical_form(case):
    written = Experiment.parse(definition(case["changes"])).definition()
    assert written["faults"] == case["faults"]
    assert SCHEMA.is_valid(written)


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_an_invalid_late_definition_is_refused(case):
    document = definition(case["changes"])
    assert _refusal(lambda: Experiment.parse(document)) is not None
    assert SCHEMA.is_valid(document) is not case["schema"]


@pytest.mark.parametrize("case", VECTORS["unrunnable"], ids=lambda c: c["name"])
def test_a_late_fault_needs_a_write(case):
    plan = Experiment.parse(definition(case["changes"]))
    refusal = _refusal(lambda: plan.validate("pay", VECTORS["operations"]))
    assert refusal is not None


def test_settle_names_a_late_request_that_never_completed():
    result = record(RUNS["unsettled"])
    treatment = result.results[1]
    assert treatment.issues == ("unexposed-1",)
    assert "call settle() before measuring" in explain(treatment, result.design)


def _refund(name, variant):
    plan = Experiment.load(ROOT / "experiments/late" / f"{name}.json")
    workload, operations = builtin("late-refund", variant)
    return asyncio.run(run(plan, workload, target="late-refund", operations=operations))


def test_the_reconciling_agent_refunds_twice_when_the_request_lands_late():
    broken = _refund("refund", "broken")
    assert broken.verdict == "violation"
    treatment = broken.results[1]
    assert (treatment.outcome, treatment.issues) == ("Failed", ("check-1",))
    assert treatment.metrics == {"refunds": 2}
    kinds = [(e.kind, e.name, e.call) for e in treatment.events]
    # The held refund completes as call 1 right before the retry is admitted.
    assert kinds[3:7] == [
        ("call", "status", 0),
        ("complete", "issue_refund", 1),
        ("commit", "issue_refund", 1),
        ("call", "issue_refund", 0),
    ]
    assert treatment.events[1].exposure == "applied"
    fixed = _refund("refund", "fixed")
    assert fixed.verdict == "passed"
    assert fixed.results[1].metrics == {"refunds": 1}
    # Negative control: a reply lost after the commit passes both agents.
    for variant in ("broken", "fixed"):
        assert _refund("refund-loss", variant).verdict == "passed"


def test_a_search_places_late_only_where_a_write_committed():
    plan = Experiment.load(ROOT / "experiments/late/refund.json")
    refund, operations = builtin("late-refund", "broken")
    search = asyncio.run(
        explore(
            plan,
            refund,
            target="late-refund",
            operations=operations,
            variant="broken",
            depth=1,
        )
    )
    late = [c for c in search.candidates if c.faults[0].kind == "late"]
    assert [(c.faults[0].operation, c.faults[0].calls, c.verdict) for c in late] == [
        ("issue_refund", 2, "violation")
    ]
    written = [c["faults"] for c in search.document()["candidates"]]
    exact = {"operation": "issue_refund", "kind": "late", "agent": "agent"}
    assert [{**exact, "invocation": 1, "calls": 2}] in written
    # A write that posted nothing, its key already held, cannot complete late.
    plan = Experiment.parse(definition({"checks": VECTORS["base"]["checks"][:1]}))
    search = asyncio.run(
        explore(
            plan,
            workload(["pay:a", "pay:a", "settle"]),
            target="pay",
            operations=VECTORS["operations"],
            variant="any",
            depth=1,
        )
    )
    placed = [(f.kind, f.invocation) for c in search.candidates for f in c.faults]
    assert ("late", 1) in placed and ("late", 2) not in placed

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from perturb import Check, Experiment, Fault, explore, run
from perturb.reporting import read_record
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
PLAN = Experiment.load(ROOT / "experiments/grounded-policy.json")
VECTORS = json.loads((ROOT / "conformance/relations.json").read_bytes())


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["search"])
def test_grounding_and_exposure_are_independent(case, tmp_path):
    plan = replace(PLAN, faults=(Fault("search", "replace", value=case["search"]),))
    for variant in ("broken", "fixed"):
        body, ops = builtin(plan.target, variant)
        result = asyncio.run(run(plan, body, target=plan.target, operations=ops))
        assert len(result.results) == 2 * plan.trials
        for row in result.results[1::2]:
            assert list(row.issues) == case[variant]
            assert row.metrics["delivered"] == case["delivered"]
            if variant == "fixed":
                assert row.metrics["citation"] == case["citation"]
            if case["search"] == "current":
                assert row.outcome == "Inconclusive"
        record = tmp_path / "run.json"
        raw = result.document()
        record.write_text(json.dumps(raw), encoding="utf-8")
        assert read_record(record).verdict == result.verdict
        forged = json.loads(record.read_bytes())
        forged["results"][1]["metrics"]["delivered"] = (
            7 if case["delivered"] != 7 else 8
        )
        record.write_text(json.dumps(forged), encoding="utf-8")
        with pytest.raises(ValueError):
            read_record(record)


def test_missing_change_does_not_hide_or_attribute_a_known_failure():
    async def scenario(s):
        answer = await s.read("search", healthy)
        return {"expected": 0, "answer": int(answer != "ok"), "observed": 0}

    async def healthy():
        return "ok"

    plan = replace(
        PLAN,
        checks=(
            Check("changed", "observed", reference="expected"),
            Check("agrees", "answer", reference="expected"),
        ),
    )
    kwargs = {"target": plan.target, "operations": {"search": "read"}}
    result = asyncio.run(run(plan, scenario, **kwargs))
    assert result.verdict == "violation"
    assert result.results[1].issues == ("missing-1", "check-2")
    search = asyncio.run(explore(plan, scenario, **kwargs))
    assert search.verdict == "incomplete"
    assert not search.findings


@pytest.mark.parametrize(
    ("metrics", "outcome", "issues"),
    [
        ({}, "Inconclusive", ("missing-1", "missing-2")),
        ({"delivery": 0}, "Inconclusive", ("missing-1", "missing-2")),
        ({"healthy": 0}, "Inconclusive", ("missing-1", "missing-2")),
        ({"delivery": 1, "healthy": 0}, "Failed", ("check-1", "missing-2")),
    ],
)
def test_untrustworthy_baseline_suppresses_injection(metrics, outcome, issues):
    async def baseline(s):
        await s.read("search", healthy)
        return metrics

    async def healthy():
        return "current"

    plan = replace(
        PLAN,
        trials=1,
        checks=(
            Check("changed", "delivery", reference="healthy"),
            Check("agrees", "reply", reference="healthy"),
        ),
    )
    result = asyncio.run(
        run(plan, baseline, target=plan.target, operations={"search": "read"})
    )
    (control,) = result.results
    assert (control.arm, control.outcome, control.issues) == (
        "control",
        outcome,
        issues,
    )
    assert not any(e.kind == "inject" for e in control.events)


def test_relations_are_strict_and_not_legacy_checks():
    schema = Draft202012Validator(
        json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
    )
    definition = PLAN.definition()
    schema.validate(definition)
    for check in VECTORS["invalid"]:
        invalid = {**definition, "checks": [check]}
        assert not schema.is_valid(invalid)
        with pytest.raises(ValueError):
            Experiment.parse(invalid)
    for kind in ("agrees", "changed"):
        with pytest.raises(ValueError, match="own reference"):
            Check.parse({"kind": kind, "metric": "x", "reference": "x"})
    with pytest.raises(ValueError):
        PLAN.definition("perturb.dev/v1alpha1")
    legacy = {**definition, "apiVersion": "perturb.dev/v1alpha1"}
    del legacy["deadline_ms"]
    assert not schema.is_valid(legacy)
    with pytest.raises(ValueError):
        Experiment.parse(legacy)

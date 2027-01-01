"""Checks that judge only controls (ADR 0053, #72): the shared vectors of
conformance/goals.json."""

import asyncio
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from perturb import Experiment, Injected, run
from perturb.reporting import read_record

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/goals.json").read_bytes())
PLAN = Experiment.parse(VECTORS["definition"])
CASES = {c["name"]: c for c in VECTORS["cases"]}
SCHEMA = Draft202012Validator(
    json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
)


def _record(case):
    async def scenario(session):
        try:
            await session.call("step", _step)
        except Injected:
            return dict(case["treatment"])
        return dict(case["control"])

    return asyncio.run(
        run(PLAN, scenario, target="goal", operations=VECTORS["operations"])
    )


async def _step():
    return "ok"


def _refusal(read):
    try:
        read()
    except ValueError as error:
        return str(error)
    return None


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_a_goal_judges_only_the_controls(case, tmp_path):
    result = _record(case)
    assert [r.outcome for r in result.results] == case["outcomes"]
    assert [list(r.issues) for r in result.results] == case["issues"]
    assert result.verdict == case["verdict"]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(result.document()), encoding="utf-8")
    assert read_record(path).verdict == case["verdict"]


@pytest.mark.parametrize("forgery", VECTORS["forged"], ids=lambda f: f["name"])
def test_a_forged_goal_is_refused(forgery, tmp_path):
    document = _record(CASES[forgery["case"]]).document()
    *parents, last = forgery["path"]
    node = document
    for key in parents:
        node = node[key]
    if forgery["value"] is None:
        del node[last]
    else:
        node[last] = forgery["value"]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _refusal(lambda: read_record(path)) is not None


@pytest.mark.parametrize("invalid", VECTORS["invalid"], ids=lambda i: i["name"])
def test_an_invalid_goal_is_refused(invalid):
    definition = {
        **VECTORS["definition"],
        "apiVersion": invalid.get("apiVersion", VECTORS["definition"]["apiVersion"]),
        "checks": [invalid["check"]],
    }
    if invalid.get("sampling", "") is None:
        del definition["sampling"]
    assert _refusal(lambda: Experiment.parse(definition)) is not None
    assert not SCHEMA.is_valid(definition)


def test_the_definition_writes_the_arm_after_the_limit():
    written = PLAN.definition()
    assert SCHEMA.is_valid(written)
    assert SCHEMA.is_valid(VECTORS["command"]["definition"])
    assert written["checks"] == VECTORS["definition"]["checks"]
    assert list(written["checks"][0]) == ["kind", "metric", "limit", "arm"]

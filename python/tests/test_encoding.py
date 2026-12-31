import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from perturb import Experiment, run
from perturb._encoding import canonical_json
from perturb.reporting import _finding, report, report_pool, statistics
from perturb.scenarios import builtin

VECTORS = json.loads(
    (Path(__file__).resolve().parents[2] / "conformance" / "encoding.json").read_bytes()
)


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda case: case["name"])
def test_canonical_encoding(case):
    assert canonical_json(case["value"]).encode("utf-8", "surrogatepass") == case[
        "expected"
    ].encode("ascii")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_encoding_refused(value):
    with pytest.raises(ValueError, match="finite"):
        canonical_json({"metrics": {"value": value}})


def test_escaping_negative_control():
    case = next(case for case in VECTORS["cases"] if case["name"] == "ascii-escaping")
    value = case["value"]
    assert (
        json.dumps(value, ensure_ascii=False, separators=(",", ":")) != case["expected"]
    )


def test_number_negative_control():
    assert canonical_json([1.0, -0.0, 1e-6]) == "[1,0,0.000001]"
    assert json.dumps([1.0, -0.0, 1e-6], separators=(",", ":")) != "[1,0,0.000001]"


def test_native_v3_report_and_pool_bytes(tmp_path):
    root = Path(__file__).resolve().parents[2]
    plan = replace(Experiment.load(root / "experiments/stock/hold.json"), trials=1)
    workload, operations = builtin(plan.target, "fixed")
    result = asyncio.run(
        run(
            plan,
            workload,
            target=plan.target,
            operations=operations,
            manifest={"z": '"} ,"manifest":', "a": "first"},
        )
    )
    document = result.document()
    assert next(iter(document["design"])) == "apiVersion"
    assert list(document)[-1] == "manifest"
    report(result, tmp_path / "report")
    assert (tmp_path / "report/run.json").read_bytes() == canonical_json(
        document
    ).encode("ascii")
    assert (tmp_path / "report/stats.json").read_bytes() == canonical_json(
        statistics(result)
    ).encode("ascii")
    summary = report_pool([result], tmp_path / "pool")
    assert (tmp_path / "pool/pool.json").read_bytes() == canonical_json(summary).encode(
        "ascii"
    )
    assert _finding(plan, 1) == canonical_json(plan.definition())


def test_v1_finding_layout_unchanged():
    root = Path(__file__).resolve().parents[2]
    plan = Experiment.load(root / "experiments/refund.json")
    assert "\n" in _finding(plan, 1)
    assert ".0" in json.dumps([1.0], separators=(",", ":"))


def test_integer_literals_are_not_rounded():
    assert canonical_json([9007199254740993, -9007199254740993]) == (
        "[9007199254740993,-9007199254740993]"
    )

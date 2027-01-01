"""Both SDKs against the reference interpreter (#32).

conformance/oracle.json holds the record that conformance/oracle.py computes
for each script and definition. The SDK must write exactly that record, its
reader must accept it, and its reader must refuse every mutant record the
oracle marks as a forgery.
"""

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from perturb import Experiment, run
from perturb.model import V3
from perturb.reporting import _read_document
from script import scenario

from conformance.oracle import Oracle, validate

ROOT = Path(__file__).resolve().parents[2]
# generate.py --sweep points the tests at more sampled cases.
VECTORS = Path(os.environ.get("PERTURB_ORACLE", ROOT / "conformance" / "oracle.json"))
CASES = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]
FACT = (
    "role",
    "subject",
    "value",
    "revision",
    "actor",
    "unit",
    "source",
    "complete",
    "anchor",
    "call",
)
ASSURANCE = (
    "bound",
    "confidence",
    "evaluated",
    "failed",
    "required",
    "verdict",
    "reason",
)
SCRIPTS = {
    script["name"]: script
    for script in (
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((ROOT / "conformance" / "scripts").glob("*.json"))
    )
}
FORGERIES = [(case, rule) for case in CASES for rule in case["forgeries"]]


@pytest.mark.parametrize(
    "step",
    [
        {"unknown": "x"},
        {"mark": "x", "extra": True},
        {"mark": "x", "note": "y"},
        {"read": "x", "value": "a", "posted": "b"},
        {"write": "x", "key": "k", "commit": "maybe"},
        {"write": "x", "key": "k", "commit": "fresh", "again": {"key": "x"}},
        {
            "write": "x",
            "key": "k",
            "commit": "fresh",
            "again": {"key": "x", "commit": "fresh", "extra": True},
        },
        {"settle": False},
        {"settle": 1},
        {"wait": -1},
        {"expose": "unknown"},
        {"if": "x", "is": "y", "then": [], "else": [{"count": "x", "extra": 1}]},
        {"try": [], "catch": [{"unknown": "x"}]},
        {"gather": [[{"call": "x", "extra": 1}]]},
        {"observe": "x", "color": 1},
        {"observe": 1},
        {"observe": "x", "subject": "1"},
        {"observe": "x", "subject": True},
        {"observe": "x", "complete": 1},
        {"observe": "x", "times": 0},
        {"observe": "x", "states": "subject"},
        {"gather": [[{"observe": "x"}]]},
        {"call": "x", "inside": [{"mark": "y"}]},
        {"call": "x", "inside": [{"observe": "y", "extra": 1}]},
        {"read": "x", "value": "a", "inside": [{"join": "y"}]},
        {"read": "x", "value": "a", "unchanged": True, "inside": []},
        {"spawn": "x"},
        {"spawn": "x", "steps": [{"call": "y"}]},
        {"attempt": 1},
        {"attempt": "x", "agent": "y"},
        {"omit": ["x"]},
        {"read": "x", "value": "a", "inside": [{"attempt": "y"}]},
        {"call": "x", "inside": [{"omit": "y"}]},
    ],
)
def test_script_rejects_invalid_steps_before_running(step):
    script = {"name": "test", "operations": {}, "steps": [step], "metrics": {}}
    with pytest.raises(ValueError):
        scenario(script)
    with pytest.raises(ValueError):
        validate(script)


def test_oracle_rejects_unknown_script_fields():
    script = {
        "name": "test",
        "operations": {},
        "steps": [],
        "metrics": {},
        "extra": True,
    }
    with pytest.raises(ValueError):
        validate(script)
    with pytest.raises(ValueError):
        scenario(script)


def test_script_rejects_builtin_custom_handlers():
    script = {
        "name": "test",
        "operations": {},
        "steps": [],
        "metrics": {},
        "handlers": {"outage": {"effect": "continue"}},
    }
    with pytest.raises(ValueError):
        validate(script)
    with pytest.raises(ValueError):
        scenario(script)


@pytest.mark.parametrize(
    "steps",
    [
        [{"join": "x"}],
        [{"spawn": "x", "steps": []}, {"spawn": "x", "steps": []}],
        [{"spawn": "x", "steps": []}, {"wait": 1}, {"join": "x"}],
        [{"omit": "x"}],
    ],
)
def test_the_oracle_rejects_tasks_and_metrics_it_cannot_place(steps):
    script = {"name": "test", "operations": {}, "steps": steps, "metrics": {}}
    with pytest.raises(ValueError):
        validate(script)


def test_the_oracle_rejects_checks_it_does_not_decide():
    definition = {
        "apiVersion": V3,
        "sampling": "scripted",
        "trials": 1,
        "seed": 0,
        "faults": [],
        "checks": [{"kind": "evaluator", "name": "bounded"}],
    }
    with pytest.raises(ValueError, match="evaluator"):
        Oracle(definition)


def _record(definition: dict[str, Any], name: str) -> dict[str, Any]:
    script = SCRIPTS[name]
    interventions: dict[str, Any] = {}
    scenario_fn = scenario(script, interventions)
    result = asyncio.run(
        run(
            Experiment.parse(definition, custom=frozenset(interventions)),
            scenario_fn,
            target=name,
            operations=script["operations"],
            interventions=interventions,
        )
    )
    return json.loads(json.dumps(result.document()))


def _compact(document: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for row in document["results"]:
        events = []
        for e in row["events"]:
            item = [e["kind"], e["name"], e["agent"], e["rule"]]
            if "call" in e:
                item.append(e["call"])
            if "stop" in e:
                item += [e["stop"], e["exposure"]]
            if "time" in e:
                item.append(["time", e["time"]])
            if e.get("gather"):
                item.append("gather")
            events.append(item)
        compact = {
            **{k: row[k] for k in ("trial", "arm", "outcome", "issues", "metrics")},
            "events": events,
        }
        if "facts" in row:
            compact["facts"] = [[fact[k] for k in FACT] for fact in row["facts"]]
        if "decisions" in row:
            compact["decisions"] = [
                [d.get("passed"), d["reason"], d["fact"], d["reference"]]
                for d in row["decisions"]
            ]
        rows.append(compact)
    stated = document.get("assurance")
    return {
        "verdict": document["verdict"],
        **({} if stated is None else {"assurance": [stated[k] for k in ASSURANCE]}),
        "results": rows,
    }


def _expand(document: dict[str, Any], forged: dict[str, Any]) -> dict[str, Any]:
    v3 = document["apiVersion"] == V3
    rows = []
    for row in forged["results"]:
        events = []
        for seq, item in enumerate(row["events"], 1):
            kind, name, agent, rule, *rest = item
            event: dict[str, Any] = {
                "seq": seq,
                "kind": kind,
                "name": name,
                "agent": agent,
                "rule": rule,
            }
            if rest and rest[-1] == "gather":
                rest.pop()
                event["gather"] = True
            if rest and isinstance(rest[-1], list) and rest[-1][0] == "time":
                event["time"] = rest.pop()[1]
            if v3 and kind in ("inject", "commit", "unknown", "complete"):
                event["call"] = rest[0]
                if kind == "inject":
                    event["stop"], event["exposure"] = rest[1], rest[2]
            events.append(event)
        expanded = {**row, "events": events}
        if "facts" in row:
            expanded["facts"] = [
                dict(zip(FACT, fact, strict=True)) for fact in row["facts"]
            ]
            expanded["decisions"] = [
                {
                    **({} if passed is None else {"passed": passed}),
                    "reason": reason,
                    "fact": fact,
                    "reference": reference,
                }
                for passed, reason, fact, reference in row["decisions"]
            ]
        rows.append(expanded)
    expected = {**document, "verdict": forged["verdict"], "results": rows}
    expected.pop("assurance", None)
    if "assurance" in forged:
        expected["assurance"] = dict(zip(ASSURANCE, forged["assurance"], strict=True))
    return expected


def _accepted(document: dict[str, Any]) -> bool:
    try:
        _read_document(document)
    except ValueError:
        return False
    return True


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_sdk_writes_the_record_the_oracle_computes(case):
    document = _record(case["definition"], case["script"])
    assert _compact(document) == case["expected"]
    assert _accepted(document)


@pytest.mark.parametrize(
    ("case", "rule"), FORGERIES, ids=[f"{c['name']}:{r}" for c, r in FORGERIES]
)
def test_the_reader_refuses_a_record_that_breaks_a_rule(case, rule):
    document = _record(case["definition"], case["script"])
    assert _accepted(document)
    forged = _expand(document, case["forgeries"][rule])
    assert _compact(forged) == case["forgeries"][rule]
    assert not _accepted(forged), f"the reader accepted a record that breaks {rule}"


def test_the_refund_scripts_reproduce_the_golden_trace():
    golden = json.loads(
        (ROOT / "conformance" / "refund.golden.json").read_text(encoding="utf-8")
    )
    definition = json.loads(
        (ROOT / "experiments" / "refund.json").read_text(encoding="utf-8")
    )
    for variant in ("broken", "fixed"):
        document = _record(
            {**definition, "target": f"refund-{variant}"}, f"refund-{variant}"
        )
        treatments = [r for r in document["results"] if r["arm"] == "treatment"]
        assert len(treatments) == definition["trials"]
        for row in treatments:
            assert [[e["kind"], e["name"]] for e in row["events"]] == golden[variant]
        assert document["verdict"] == ("violation" if variant == "broken" else "passed")

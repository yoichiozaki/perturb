"""Facts and the closed fact checks count and permits (ADR 0026, #35)."""

import asyncio
import contextlib
import copy
import json
from functools import cache
from pathlib import Path

import pytest
from perturb import Experiment, Fact, explore, run
from perturb.obligations import admit, decide, decision_document
from perturb.reporting import read_exploration, read_record, report_exploration
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/facts.json").read_bytes())


def _definition(checks):
    return {**VECTORS["base"], "checks": checks, "facts": VECTORS["declarations"]}


def _facts(items):
    facts = []
    for item in items:
        fields = {k: v for k, v in item.items() if k != "repeat"}
        facts += [Fact(**fields)] * item.get("repeat", 1)
    return facts


@pytest.mark.parametrize("case", VECTORS["operators"], ids=lambda c: c["name"])
def test_operator_vectors(case):
    plan = Experiment.parse(_definition(case["checks"]))
    facts = _facts(case["observed"])
    admitted = []
    for fact in facts:
        admit(plan, admitted, fact)
        admitted.append(fact)
    assert [decision_document(d) for d in decide(plan, facts)] == case["decisions"]


@pytest.mark.parametrize("case", VECTORS["admission"], ids=lambda c: c["name"])
def test_admission_vectors(case):
    plan = Experiment.parse(_definition(VECTORS["admission_checks"]))
    facts = _facts(case["observed"])
    *head, last = facts
    admitted: list[Fact] = []
    for fact in head:
        admit(plan, admitted, fact)
        admitted.append(fact)
    if case["admitted"]:
        admit(plan, admitted, last)
    else:
        with pytest.raises(ValueError):
            admit(plan, admitted, last)


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_invalid_definitions(case):
    definition = _definition([{"kind": "max", "metric": "short", "limit": 0}])
    definition.update(case["definition"])
    for name in case.get("remove", ()):
        del definition[name]
    with pytest.raises(ValueError):
        Experiment.parse(definition)


@cache
def _run(name):
    case = next(r for r in VECTORS["runs"] if r["name"] == name)
    plan = Experiment.load(ROOT / case["definition"])
    workload, ops = builtin(plan.target, case["variant"])
    return asyncio.run(
        run(plan, workload, target=plan.target, operations=ops, variant=case["variant"])
    )


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_stock_runs(case, tmp_path):
    result = _run(case["name"])
    assert result.verdict == case["verdict"]
    document = result.document()
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert read_record(path) == result
    rows = document["results"]
    if "treatment" not in case:
        # Negative control: the same fault, judged by its end state alone,
        # passes the agent that sold the last unit twice. v1 rows keep no facts.
        assert all("facts" not in row and "decisions" not in row for row in rows)
        assert all(not row.facts for row in result.results)
        return
    expected = case["treatment"]
    for row in rows:
        if row["arm"] == "treatment":
            assert row["issues"] == expected["issues"]
            assert [f["role"] for f in row["facts"]] == expected["roles"]
            assert [f["anchor"] for f in row["facts"]] == expected["anchors"]
            assert row["decisions"] == expected["decisions"]
        else:
            # Without a fault the orders run one after the other: one hold.
            assert [f["role"] for f in row["facts"]] == ["unit", "hold", "ledger"]
            assert [f["anchor"] for f in row["facts"]] == [0, 2, len(row["events"])]
            assert all(d["passed"] for d in row["decisions"])


def _edit(document, edits):
    for edit in edits:
        *parents, last = edit["path"]
        node = document
        for key in parents:
            node = node[key]
        if "move" in edit:
            source, target = edit["move"]
            node[last].insert(target, node[last].pop(source))
        elif edit.get("remove"):
            del node[last]
        else:
            node[last] = copy.deepcopy(edit["value"])
    return document


@pytest.mark.parametrize("case", VECTORS["forgeries"], ids=lambda c: c["name"])
def test_forgeries(case, tmp_path):
    document = _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    try:
        found = read_record(path)
    except ValueError as error:
        assert "accepted" not in case, f"refused {case['name']}: {error}"
        return
    assert "accepted" in case, f"accepted the forgery {case['name']}"
    assert found.verdict == case["accepted"]["verdict"]
    assert found.document() == document


# Rules that relate fields or roles to each other, which JSON Schema cannot
# state; the parsers enforce them.
CROSS_FIELD = {
    "count-min-over-max",
    "count-reads-seal",
    "count-reads-undeclared",
    "closed-by-a-role",
    "closed-by-undeclared",
    "permits-role-twice",
    "permits-revoke-overlap",
    "permits-reads-seal",
    "declared-twice",
    "range-reversed",
}


def test_the_schemas_describe_facts():
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    plan = json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
    schema = json.loads((ROOT / "spec/run.schema.json").read_bytes())
    definitions = Draft202012Validator(plan)
    records = Draft202012Validator(
        schema,
        registry=Registry().with_resource(
            "experiment.schema.json", Resource.from_contents(plan)
        ),
    )
    for path in ("experiments/stock/hold.json", "experiments/stock/hold-v1.json"):
        assert not list(definitions.iter_errors(json.loads((ROOT / path).read_bytes())))
    for case in VECTORS["operators"]:
        assert not list(definitions.iter_errors(_definition(case["checks"]))), case
    accepted = set()
    for case in VECTORS["invalid"]:
        definition = _definition([{"kind": "max", "metric": "short", "limit": 0}])
        definition.update(case["definition"])
        for name in case.get("remove", ()):
            del definition[name]
        if definitions.is_valid(definition):
            accepted.add(case["name"])
    assert accepted == CROSS_FIELD
    for case in VECTORS["runs"]:
        assert not list(records.iter_errors(_run(case["name"]).document())), case
    # Negative controls: a decision that states passed while open, an open one
    # that passes, and facts in a v1 record.
    document = _run("broken").document()
    for edit in (
        [{"path": ["results", 1, "decisions", 0, "reason"], "value": "open"}],
        [{"path": ["results", 1, "decisions", 1, "passed"], "value": False}],
        [{"path": ["results", 1, "decisions"], "remove": True}],
    ):
        assert not records.is_valid(_edit(copy.deepcopy(document), edit)), edit
    v1 = _run("v1-broken").document()
    v1["results"][0]["facts"] = v1["results"][0]["decisions"] = []
    assert not records.is_valid(v1)


def _session_run(scenario, definition="experiments/stock/hold.json"):
    plan = Experiment.load(ROOT / definition)
    _, ops = builtin(plan.target, "fixed")
    return asyncio.run(run(plan, scenario, target=plan.target, operations=ops))


def test_a_fact_the_definition_does_not_allow_is_a_host_defect(tmp_path):
    async def ghost(s):
        s.observe(Fact("unit", subject=1))
        # A framework may swallow the error; the defect still ends the arm.
        with contextlib.suppress(ValueError):
            s.observe(Fact("ghost"))
        return {"short": 0}

    result = _session_run(ghost)
    (row,) = result.results
    # The admitted fact before the defect is not kept: the row has no decision.
    assert (row.outcome, row.issues, row.facts, row.decisions) == (
        "Infrastructure Error",
        ("infrastructure",),
        (),
        (),
    )
    path = tmp_path / "run.json"
    path.write_text(json.dumps(result.document()), encoding="utf-8")
    assert read_record(path) == result
    # Negative control: a declared fact in range is recorded.

    async def unit(s):
        s.observe(Fact("unit", subject=1))
        s.observe(Fact("ledger"))
        return {"short": 0}

    row = _session_run(unit).results[0]
    assert [f.role for f in row.facts] == ["unit", "ledger"]
    assert row.outcome == "Passed"


def test_an_anchored_fact_is_refused():
    async def anchored(s):
        s.observe(Fact("unit", subject=1, anchor=1))
        return {"short": 0}

    assert _session_run(anchored).results[0].outcome == "Infrastructure Error"


def test_a_definition_without_declarations_records_no_facts():
    async def reports(s):
        s.observe(Fact("anything", subject=200))
        return {"short": 0}

    result = _session_run(reports, "experiments/stock/hold-v1.json")
    assert all(not row.facts for row in result.results)
    assert result.results[0].outcome == "Passed"


def test_a_definition_round_trips_its_facts():
    plan = Experiment.load(ROOT / "experiments/stock/hold.json")
    definition = plan.definition()
    assert list(definition)[list(definition).index("checks") + 1] == "facts"
    assert Experiment.parse(definition) == plan
    assert definition["checks"][0] == {
        "kind": "permits",
        "grant": ["unit", "release"],
        "consume": ["hold"],
        "scope": ["subject"],
        "closed": "ledger",
    }


@pytest.mark.parametrize("variant", ["broken", "fixed"])
def test_exploring_finds_the_oversold_unit(variant, tmp_path):
    plan = Experiment.load(ROOT / "experiments/stock/hold.json")
    workload, ops = builtin(plan.target, variant)
    found = asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=variant,
            depth=2,
        )
    )
    findings = [c for c in found.candidates if c.verdict == "violation"]
    if variant == "broken":
        (finding,) = findings
        assert [(f.kind, f.operation, f.invocation) for f in finding.faults] == [
            ("defer", "hold", 1)
        ]
        assert finding.issues == ("check-1",)
    else:
        assert findings == []
    report_exploration(found, tmp_path)
    assert read_exploration(tmp_path / "explore.json").document() == found.document()

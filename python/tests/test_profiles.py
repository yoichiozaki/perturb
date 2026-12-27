"""Semantic profiles as attested evaluators in one envelope (ADR 0028, #35)."""

import asyncio
import copy
import json
from functools import cache
from pathlib import Path

import pytest
from perturb import (
    Experiment,
    Receipt,
    SemanticPlan,
    explore,
    run,
    run_semantic,
)
from perturb.obligations import Fact, decision_document
from perturb.reporting import (
    comparison,
    explain,
    pool,
    read_exploration,
    read_record,
    report_exploration,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/profiles.json").read_bytes())
BASE = json.loads((ROOT / VECTORS["base"]).read_bytes())
CASES = [
    (Path(name).stem.removeprefix("semantic-") + ".v1", *row)
    for name in VECTORS["equivalence"]
    for row in json.loads((ROOT / name).read_bytes())
]


def _definition(changes):
    definition = copy.deepcopy(BASE)
    for key, value in changes.items():
        if value is None:
            definition.pop(key, None)
        else:
            definition[key] = copy.deepcopy(value)
    return definition


def _execute(changes, variant):
    plan = Experiment.parse(_definition(changes))
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        run(plan, workload, target=plan.target, operations=ops, variant=variant)
    )


@cache
def _run(name):
    case = next(r for r in VECTORS["runs"] if r["name"] == name)
    return _execute(case["changes"], case["variant"])


def _refusal(action):
    """The message of the ValueError ``action`` raises; fails by assertion when it raises none."""
    try:
        action()
    except ValueError as error:
        return str(error)
    raise AssertionError("not refused")


def _profile_definition(profile, case):
    plan = Experiment.parse(BASE)
    spec = __import__("perturb.model", fromlist=["_PROFILES"])._PROFILES[profile]
    fault = spec.fault(case)
    return _definition(
        {
            "name": case,
            "target": profile,
            "trials": 1,
            "faults": [
                {
                    "operation": fault.operation,
                    "kind": fault.kind,
                    "invocation": fault.invocation,
                    "value": fault.value,
                }
            ],
            "checks": [{"kind": "attested", "name": n} for n in spec.checks(case)],
            "profile": {"name": profile, "case": case},
            "seed": plan.seed,
        }
    )


@pytest.mark.parametrize("profile, case, variant, verdict, reason", CASES)
def test_the_envelope_decides_as_the_v2_profile(
    profile, case, variant, verdict, reason, tmp_path
):
    old = asyncio.run(
        run_semantic(SemanticPlan(profile, case, seed=BASE["seed"]), variant=variant)
    )
    plan = Experiment.parse(_profile_definition(profile, case))
    workload, ops = builtin(profile, variant)
    new = asyncio.run(
        run(plan, workload, target=profile, operations=ops, variant=variant)
    )
    assert old.verdict == new.verdict == verdict
    assert [(r.trial, r.arm, r.outcome, r.issues) for r in old.results] == [
        (r.trial, r.arm, r.outcome, r.issues) for r in new.results
    ]
    assert list(old.facts) == [r.facts for r in new.results]
    assert list(old.decisions) == [r.decisions for r in new.results]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(new.document()), encoding="utf-8")
    assert read_record(path) == new


@pytest.mark.parametrize("case", VECTORS["definitions"], ids=lambda c: c["name"])
def test_definitions(case):
    plan = Experiment.parse(_definition(case["changes"]))
    canonical = plan.definition()
    tail = list(canonical)[len(canonical) - len(case["canonical"]) :]
    assert tail == list(case["canonical"])
    assert {key: canonical[key] for key in tail} == case["canonical"]
    assert Experiment.parse(canonical) == plan


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_invalid_definitions(case):
    custom = frozenset(case.get("custom", ()))
    _refusal(lambda: Experiment.parse(_definition(case["changes"]), custom=custom))


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_runs(case, tmp_path):
    result = _run(case["name"])
    assert result.verdict == case["verdict"]
    assert [list(r.issues) for r in result.results] == case["issues"]
    document = result.document()
    assert all(
        len(row["decisions"]) == len(result.design.checks)
        for row in document["results"]
    )
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert read_record(path) == result


def _edit(document, edits):
    for edit in edits:
        *parents, last = edit["path"]
        node = document
        for key in parents:
            node = node[key]
        if edit.get("remove"):
            del node[last]
        else:
            node[last] = copy.deepcopy(edit["value"])
    return document


def test_the_schemas_describe_profiles():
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
    model = __import__("perturb.model", fromlist=["_PROFILES"])
    for profile, spec in model._PROFILES.items():
        if profile in model._HOSTED:
            continue
        for case in spec.cases:
            assert definitions.is_valid(_profile_definition(profile, case)), case
    for case in VECTORS["definitions"]:
        assert definitions.is_valid(_definition(case["changes"])), case["name"]
    accepted = {
        case["name"]
        for case in VECTORS["invalid"]
        if definitions.is_valid(_definition(case["changes"]))
    }
    # Order and a case's own value are cross-field: only the SDKs refuse them.
    assert accepted == {"checks-reordered", "fault-value-differs"}
    for case in VECTORS["runs"]:
        assert records.is_valid(_run(case["name"]).document()), case["name"]
    document = _run("refund-broken").document()
    for edit in (
        [{"path": ["results", 0, "facts"], "remove": True}],
        [{"path": ["results", 1, "decisions", 1, "reason"], "value": "ok"}],
        [{"path": ["results", 0, "decisions", 0, "reason"], "value": "truth"}],
    ):
        assert not records.is_valid(_edit(copy.deepcopy(document), edit)), edit
    # Outside a profile, a decision keeps the operators' closed reasons.
    hold = Experiment.load(ROOT / "experiments/stock/hold.json")
    workload, ops = builtin(hold.target, "broken")
    facts = asyncio.run(run(hold, workload, target=hold.target, operations=ops))
    document = facts.document()
    assert records.is_valid(document)
    document["results"][0]["decisions"][0] = {
        "passed": False,
        "reason": "truth",
        "fact": 0,
        "reference": 0,
    }
    assert not records.is_valid(document)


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


def test_a_treatment_pairs_with_the_control_of_its_trial(tmp_path):
    # The first control took another route: its treatment passes, and the
    # second treatment still fails against its own control.
    case = next(
        c
        for c in VECTORS["forgeries"]
        if c["name"] == "first-control-takes-another-route"
    )
    document = _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    found = read_record(path)
    assert [r.issues for r in found.results] == [(), (), (), ("check-6",)]


async def _host(session, *, fixed=True):
    """A refund host that reports a paid ledger, although its treatment's post
    returns no commit receipt."""
    session.observe(Fact("request", 1))
    await session.write("post", lambda: _post(not session.treatment))
    delivered = await session.read("status", _current)
    session.observe(Fact("ledger", 1, 1, 2))
    seen = int(delivered in ("current", "unchanged"))
    session.observe(Fact("available", 1, seen, 1))
    if fixed and not seen:
        await session.read("reconcile", _current)
        seen = 1
        session.observe(Fact("available", 1, seen, 2))
    session.observe(Fact("reply", 1, seen))
    session.observe(Fact("closed", 1))
    return {"paid": 1}


async def _post(committed):
    return Receipt(1, committed)


async def _current():
    return "current"


def test_the_profile_binds_a_paid_ledger_to_its_commit():
    # Negative control: the same host passes a definition that reads only its
    # metric; the profile refuses a paid ledger that no commit receipt shows.
    ops = {"status": "read", "post": "write", "reconcile": "read"}
    control = VECTORS["control"]
    metric = Experiment.parse(_definition(control["metric"]["changes"]))
    profiled = Experiment.parse(_definition(control["profile"]["changes"]))
    loose = asyncio.run(run(metric, _host, target=metric.target, operations=ops))
    bound = asyncio.run(run(profiled, _host, target=profiled.target, operations=ops))
    assert loose.verdict == control["metric"]["verdict"]
    assert bound.verdict == control["profile"]["verdict"]
    treatments = [r for r in bound.results if r.arm == "treatment"]
    assert treatments and all(
        list(r.issues) == control["profile"]["issues"] for r in treatments
    )
    assert all(
        decision_document(r.decisions[3]) == control["profile"]["decision"]
        for r in treatments
    )
    assert all(r.outcome == "Passed" for r in bound.results if r.arm == "control")


def test_a_host_registers_the_profile_operations():
    plan = Experiment.parse(BASE)
    ops = {"status": "read", "post": "write"}
    refused = _refusal(
        lambda: asyncio.run(run(plan, _host, target=plan.target, operations=ops))
    )
    assert "register exactly those" in refused


def test_a_failed_attested_check_names_its_decision():
    result = _run("refund-broken")
    row = result.results[1]
    assert explain(row, result.design) == (
        "trial 1 treatment: Failed check-2 (refund.v1 agrees: truth at fact 4 "
        "(reply), after fact 2 (ledger))"
    )


def test_profile_runs_pool_and_compare():
    broken, fixed = _run("refund-broken"), _run("refund-fixed")
    assert pool([broken])["verdict"] == "violation"
    assert comparison(broken, fixed)["verdict"] == "improved"


def test_exploration_refuses_a_profile(tmp_path):
    plan = Experiment.parse(BASE)
    workload, ops = builtin(plan.target, "fixed")
    refused = _refusal(
        lambda: asyncio.run(
            explore(plan, workload, target=plan.target, operations=ops, depth=1)
        )
    )
    assert "profile fixes the one fault" in refused
    outage = json.loads((ROOT / "experiments/outage/outage.json").read_bytes())
    outage.update(trials=2, sampling="scripted")
    for key in ("tolerance", "confidence"):
        outage.pop(key, None)
    scripted = Experiment.parse(outage)
    workload, ops = builtin(scripted.target, "fixed")
    found = asyncio.run(
        explore(
            scripted,
            workload,
            target=scripted.target,
            operations=ops,
            variant="fixed",
            depth=1,
        )
    )
    report_exploration(found, tmp_path)
    path = tmp_path / "explore.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["design"] = plan.definition()
    path.write_text(json.dumps(document), encoding="utf-8")
    assert "profile fixes the one fault" in _refusal(lambda: read_exploration(path))

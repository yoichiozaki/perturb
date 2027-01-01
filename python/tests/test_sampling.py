"""Sampling and tolerance in definitions (ADR 0027, #36)."""

import asyncio
import copy
import json
from dataclasses import replace
from functools import cache
from pathlib import Path

import pytest
from perturb import Experiment, Injected, explore, run
from perturb.reporting import (
    comparison,
    pool,
    read_exploration,
    read_record,
    report,
    report_exploration,
    statistics,
)
from perturb.scenarios import _misreads, builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/sampling.json").read_bytes())
BASE = json.loads((ROOT / VECTORS["base"]).read_bytes())
FIELDS = ("sampling", "tolerance", "confidence")


def _definition(changes):
    definition = copy.deepcopy(BASE)
    for key, value in changes.items():
        if value is None:
            definition.pop(key, None)
        else:
            definition[key] = value
    return definition


def _execute(changes, variant, seed=None):
    if seed is not None:
        changes = {**changes, "seed": seed}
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


@pytest.mark.parametrize("case", VECTORS["definitions"], ids=lambda c: c["name"])
def test_definitions(case):
    plan = Experiment.parse(_definition(case["changes"]))
    canonical = plan.definition()
    declared = [key for key in canonical if key in FIELDS]
    # The declaration closes the canonical definition, in a fixed order.
    assert (
        declared
        == list(case["canonical"])
        == list(canonical)[len(canonical) - len(declared) :]
    )
    assert {key: canonical[key] for key in declared} == case["canonical"]
    assert Experiment.parse(canonical) == plan


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_invalid_definitions(case):
    refused = _refusal(lambda: Experiment.parse(_definition(case["changes"])))
    assert refused == case.get("error", refused)


def test_the_stand_in_misreads_about_one_trial_in_ten():
    for seed, trials in VECTORS["misreads"].items():
        assert [n for n in range(1, 101) if _misreads(int(seed), n)] == trials
    assert sum(_misreads(s, n) for s in range(1, 101) for n in range(1, 101)) == 983


@pytest.mark.parametrize("seed", sorted(VECTORS["misreads"]))
@pytest.mark.parametrize("variant", ["broken", "fixed"])
def test_a_misread_retries_the_refund(seed, variant):
    result = _execute({"trials": 100}, variant, int(seed))
    treatments = [r for r in result.results if r.arm == "treatment"]
    retried = [r.trial for r in treatments if r.metrics["retries"]]
    assert retried == VECTORS["misreads"][seed]
    assert all(
        r.metrics == {"refunds": 1, "retries": 0}
        for r in result.results
        if r.arm == "control"
    )
    # Without an idempotency key the retry posts a second refund.
    twice = [r.trial for r in treatments if r.metrics["refunds"] == 2]
    assert twice == (retried if variant == "broken" else [])
    assert all(r.metrics["refunds"] in (1, 2) for r in treatments)


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_runs(case, tmp_path):
    result = _run(case["name"])
    assert result.verdict == case["verdict"]
    assert result.passed == (case["verdict"] == "passed")
    document = result.document()
    assert document.get("assurance", "absent") == (
        "absent" if case["assurance"] is None else case["assurance"]
    )
    failed = [r.trial for r in result.results if r.outcome == "Failed"]
    assert failed == case["failed"]
    assert all(r.arm == "treatment" for r in result.results if r.outcome == "Failed")
    assert (statistics(result)["wilson95"] is not None) == case["wilson"]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert read_record(path) == result


def test_the_same_evidence_without_a_declaration_passes():
    # Negative control: 20 clean treatments pass a v1 definition, which claims
    # nothing about a rate; declared with a tolerance they are too few.
    old, new = _run("v1-broken"), _run("20-broken")
    assert (old.verdict, new.verdict) == ("passed", "incomplete")
    assert [(r.trial, r.arm, r.outcome, r.metrics) for r in old.results] == [
        (r.trial, r.arm, r.outcome, r.metrics) for r in new.results
    ]
    with pytest.raises(AssertionError, match="too_few"):
        new.assert_passed()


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


@pytest.mark.parametrize("case", VECTORS["pools"], ids=lambda c: c["name"])
def test_pools(case):
    runs = [_execute(case["changes"], case["variant"], seed) for seed in case["seeds"]]
    if case.get("refused"):
        assert "without a bound" in _refusal(lambda: pool(runs, bound=case["bound"]))
        return
    result = pool(runs)
    assert result["verdict"] == case["verdict"]
    assert result.get("assurance", "absent") == (
        "absent" if case["assurance"] is None else case["assurance"]
    )


@pytest.mark.parametrize("case", VECTORS["comparisons"], ids=lambda c: c["name"])
def test_comparisons(case):
    before = _execute(case["changes"], "broken")
    after = _execute(case["changes"], "fixed")
    change = comparison(before, after)
    assert change["method"] == case["method"]
    assert change["verdict"] == case["verdict"]
    assert change["paired"]["verdict"] == case["paired"]


def test_attrition_blocks_an_improvement():
    changes = {"sampling": "scripted", "tolerance": None, "confidence": None}
    before = _execute(changes, "broken")
    after = _execute(changes, "fixed")
    change = comparison(before, after)
    assert (change["verdict"], change["paired"]["verdict"]) == ("improved", "improved")
    # The last treatment of the fixed run never ran.
    short = replace(after, results=after.results[:-1])
    change = comparison(before, short)
    assert "attrition" in change["warnings"]
    assert (change["verdict"], change["paired"]["verdict"]) == (
        "insufficient",
        "insufficient",
    )
    # Attrition never hides a regression.
    change = comparison(short, before)
    assert (change["verdict"], change["paired"]["verdict"]) == (
        "regressed",
        "regressed",
    )


CRASHES = VECTORS["crashes"]


@cache
def _crashing(name, side):
    """The case's definition run with the probe acting as ``side`` says."""
    case = next(c for c in CRASHES["cases"] if c["name"] == name)
    definition = {**CRASHES["definition"], **case["changes"]}
    plan = Experiment.parse({k: v for k, v in definition.items() if v is not None})
    acts = CRASHES[side]

    async def fetch():
        return 1

    async def scenario(session):
        act = acts[session.number - 1] if session.treatment else "p"
        try:
            await session.read("get", fetch)
        except Injected:
            if act == "c":
                raise
        try:
            await session.call("put", fetch)
        except Injected:
            pass
        return {"ok": int(act != "v")}

    return asyncio.run(
        run(plan, scenario, target="probe", operations={"get": "read", "put": "call"})
    )


@pytest.mark.parametrize("case", CRASHES["cases"], ids=lambda c: c["name"])
def test_a_crash_on_the_fault_is_a_failure_in_v3(case, tmp_path):
    before, after = (_crashing(case["name"], side) for side in ("before", "after"))
    counts = [
        [statistics(r)["evaluated"], statistics(r)["failed"]] for r in (before, after)
    ]
    assert counts == [case["before"], case["after"]]
    change = comparison(before, after)
    assert [
        change["method"],
        change["verdict"],
        change["paired"]["verdict"],
        change["paired"]["pairs"],
        change["warnings"],
    ] == [
        case["method"],
        case["verdict"],
        case["paired"],
        case["pairs"],
        case["warnings"],
    ]
    assurance = case.get("assurance")
    assert after.document().get("assurance") == assurance
    assert pool([after]).get("assurance") == assurance
    # A reader recomputes the assurance from the rows and refuses one that differs.
    path = tmp_path / "run.json"
    path.write_text(json.dumps(after.document()), encoding="utf-8")
    assert read_record(path) == after


def test_exploration_refuses_independent_sampling(tmp_path):
    def search(plan):
        workload, ops = builtin(plan.target, "fixed")
        return asyncio.run(
            explore(
                plan,
                workload,
                target=plan.target,
                operations=ops,
                variant="fixed",
                depth=1,
            )
        )

    independent = Experiment.parse(_definition({}))
    assert "cannot sample independent trials" in _refusal(lambda: search(independent))
    scripted = Experiment.parse(
        _definition(
            {"trials": 2, "sampling": "scripted", "tolerance": None, "confidence": None}
        )
    )
    report_exploration(search(scripted), tmp_path)
    path = tmp_path / "explore.json"
    assert read_exploration(path).design.sampling == "scripted"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["design"]["sampling"] = "independent"
    path.write_text(json.dumps(document), encoding="utf-8")
    refused = _refusal(lambda: read_exploration(path))
    assert "cannot sample independent trials" in refused


@pytest.mark.parametrize(
    "name, element, message",
    [
        ("fixed", None, None),
        ("20-broken", "error", "too_few"),
        ("no-tolerance", "error", "no_tolerance"),
        ("broken", "skipped", "failure"),
        ("v1-broken", "absent", None),
        ("scripted-broken", "absent", None),
    ],
)
def test_junit_states_the_assurance(name, element, message, tmp_path):
    report(_run(name), tmp_path)
    junit = (tmp_path / "junit.xml").read_text(encoding="utf-8")
    head = junit[
        junit.index("<testsuite") : junit.index(">", junit.index("<testsuite"))
    ]
    case = junit.rfind('<testcase classname="outage" name="assurance"')
    if element == "absent":
        assert case < 0 and "skipped=" not in head
        return
    assert ('skipped="1"' in head) == (element == "skipped")
    tail = junit[case:]
    if element is None:
        assert tail.startswith('<testcase classname="outage" name="assurance" />')
    else:
        assert f'<{element} message="{message}">Assurance: ' in tail
    errors = sum(r.outcome not in ("Passed", "Failed") for r in _run(name).results)
    assert f'errors="{errors + (element == "error")}"' in head


# Forgeries the record schema accepts: they relate the assurance to the rows or
# the design, or state 20.0, which JSON Schema counts as an integer; the
# readers refuse them all.
CROSS_FIELD = {
    "assurance-claims-pass",
    "assurance-count-fraction",
    "tolerance-loosened",
    "verdict-claims-pass",
    "assurance-keys-reordered",
}


def test_the_schemas_describe_sampling():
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
    for path in sorted((ROOT / "experiments/outage").glob("*.json")):
        assert not list(definitions.iter_errors(json.loads(path.read_bytes()))), path
    for case in VECTORS["definitions"]:
        definition = _definition(case["changes"])
        assert definitions.is_valid(definition), case
        assert definitions.is_valid(Experiment.parse(definition).definition()), case
    for case in VECTORS["invalid"]:
        assert not definitions.is_valid(_definition(case["changes"])), case
    for case in VECTORS["runs"]:
        assert not list(records.iter_errors(_run(case["name"]).document())), case
    accepted = set()
    for case in VECTORS["forgeries"]:
        document = _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
        if records.is_valid(document):
            accepted.add(case["name"])
    assert accepted == CROSS_FIELD


def test_a_definition_built_in_code_runs_in_its_parsed_form(tmp_path):
    # Built without parse, independent sampling with a tolerance still states
    # the default confidence, and a legacy definition records v1, so the run
    # has a verdict and its record reads back.
    from perturb.model import LEGACY, V3, Check, Fault

    async def scenario(session):
        session.note("checked")
        try:
            await session.call("op", lambda: asyncio.sleep(0))
        except Exception:
            pass
        return {"m": 0}

    faults, checks = (Fault("op", "fail"),), (Check("max", "m", 1),)
    sampled = Experiment(
        "t",
        "tgt",
        "hyp",
        faults,
        checks,
        api_version=V3,
        sampling="independent",
        tolerance=500,
    )
    legacy = Experiment("t", "tgt", "hyp", faults, checks, api_version=LEGACY)
    for plan, version, confidence in (
        (sampled, V3, 9500),
        (legacy, "perturb.dev/v1", None),
    ):
        result = asyncio.run(
            run(plan, scenario, target="tgt", operations={"op": "call"})
        )
        assert (result.api_version, result.design.confidence) == (version, confidence)
        assert result.verdict in ("passed", "incomplete")
        path = tmp_path / "run.json"
        path.write_text(json.dumps(result.document()), encoding="utf-8")
        assert read_record(path) == result

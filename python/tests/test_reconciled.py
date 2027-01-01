"""Reconciled facts (perturb.dev/v3, ADR 0063, #78): each fact names the
call whose operation reported it, and a reconciled check ties the facts of a
role to the commits of a write one to one."""

import asyncio
import copy
import json
import sys
from dataclasses import replace
from functools import cache
from pathlib import Path

import pytest
from perturb import (
    Experiment,
    Fact,
    Injected,
    Receipt,
    SemanticRun,
    cli,
    explore,
    run,
)
from perturb.engine import Event
from perturb.obligations import decide, decision_document
from perturb.reporting import (
    explain,
    read_exploration,
    read_record,
    report_exploration,
)
from perturb.scenarios import builtin
from perturb.semantic_policy import simulate
from semantic import profiled

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/reconciled.json").read_bytes())
BASE = json.loads((ROOT / VECTORS["base"]).read_bytes())
RECONCILED = {
    "kind": "reconciled",
    "role": "refund",
    "operation": "issue_refund",
    "closed": "ledger",
}


def _definition(changes):
    definition = copy.deepcopy(BASE)
    for key, value in changes.items():
        if value is None:
            definition.pop(key, None)
        else:
            definition[key] = copy.deepcopy(value)
    return definition


def _execute(plan, variant):
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        run(plan, workload, target=plan.target, operations=ops, variant=variant)
    )


@cache
def _run(name):
    case = next(r for r in VECTORS["runs"] if r["name"] == name)
    return _execute(Experiment.parse(_definition(case["changes"])), case["variant"])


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


def _refused(action, name):
    """Fails by assertion unless ``action`` raises ValueError."""
    try:
        action()
    except ValueError as error:
        return str(error)
    raise AssertionError(f"accepted {name}")


def _accepted(action, name):
    """Fails by assertion if ``action`` raises ValueError."""
    try:
        return action()
    except ValueError as error:
        raise AssertionError(f"refused {name}: {error}") from None


@pytest.mark.parametrize("case", VECTORS["definitions"], ids=lambda c: c["name"])
def test_definitions(case):
    plan = Experiment.parse(_definition(case["changes"]))
    checks = plan.definition()["checks"]
    assert checks == case["canonical"]["checks"]
    # The canonical form orders a check's fields as the vector does.
    assert [list(c) for c in checks] == [list(c) for c in case["canonical"]["checks"]]
    assert Experiment.parse(plan.definition()) == plan


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_invalid_definitions(case):
    _refused(lambda: Experiment.parse(_definition(case["changes"])), case["name"])


@pytest.mark.parametrize("case", VECTORS["unrunnable"], ids=lambda c: c["name"])
def test_unrunnable_definitions(case):
    plan = Experiment.parse(_definition(case["changes"]))
    message = _refused(lambda: _execute(plan, "broken"), case["name"])
    assert "registered write" in message


@pytest.mark.parametrize("case", VECTORS["operators"], ids=lambda c: c["name"])
def test_operator_vectors(case):
    plan = Experiment.parse(
        _definition(
            {
                "checks": case.get("checks", [RECONCILED]),
                "facts": VECTORS["declarations"],
            }
        )
    )
    events = tuple(
        Event(n, e["kind"], e["name"], "agent", call=e.get("call", 0))
        for n, e in enumerate(case["events"], 1)
    )
    facts = tuple(Fact(**item) for item in case["observed"])
    decisions = decide(plan, facts, None, events)
    assert [decision_document(d) for d in decisions] == case["decisions"]


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_runs(case, tmp_path):
    result = _run(case["name"])
    document = json.loads(json.dumps(result.document()))
    assert result.verdict == case["verdict"]
    assert document["results"] == case["results"]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _accepted(lambda: read_record(path), case["name"]) == result


@pytest.mark.parametrize("case", VECTORS["forgeries"], ids=lambda c: c["name"])
def test_forgeries(case, tmp_path):
    document = _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    if "accepted" in case:
        found = _accepted(lambda: read_record(path), case["name"])
        assert found.verdict == case["accepted"]["verdict"]
        return
    _refused(lambda: read_record(path), case["name"])


def test_the_schemas_describe_reconciled_facts():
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
    for name in ("other-tool.json", "other-tool-v1.json"):
        path = ROOT / "experiments/attempts" / name
        assert not list(definitions.iter_errors(json.loads(path.read_bytes()))), path
    for case in VECTORS["definitions"]:
        assert definitions.is_valid(_definition(case["changes"])), case
    for case in VECTORS["runs"]:
        assert not list(records.iter_errors(_run(case["name"]).document())), case
    # The schema bounds a call; only readers relate it to the trace.
    for name in ("call-missing", "call-text", "call-negative", "call-fraction"):
        case = next(c for c in VECTORS["forgeries"] if c["name"] == name)
        document = _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
        assert not records.is_valid(document), name


def _experiment(name):
    return Experiment.load(ROOT / "experiments/attempts" / name)


def test_a_refund_through_another_tool_fails_reconciliation():
    # The exit test: the broken agent refunds through run_script after the
    # refund tool fails, and the fact names that call.
    broken = _execute(_experiment("other-tool.json"), "broken")
    fixed = _execute(_experiment("other-tool.json"), "fixed")
    assert (broken.verdict, fixed.verdict) == ("violation", "passed")
    for row in broken.results[1::2]:
        assert (row.outcome, row.issues) == ("Failed", ("check-1",))
        assert decision_document(row.decisions[0]) == {
            "passed": False,
            "reason": "foreign",
            "fact": 1,
            "reference": 0,
        }
        script = next(e for e in row.events if e.name == "run_script")
        assert row.facts[0].call == script.seq
    assert explain(broken.results[1], broken.design) == (
        "trial 1 treatment: Failed check-1 (reconciled refund with issue_refund, "
        "closed by ledger: foreign at fact 1 (refund))"
    )
    # Negative control: both agents leave one refund in the ledger.
    for variant in ("broken", "fixed"):
        assert _execute(_experiment("other-tool-v1.json"), variant).verdict == "passed"


def _explore(variant):
    plan = _experiment("other-tool.json")
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=variant,
            depth=1,
        )
    )


def test_the_search_finds_the_other_tool(tmp_path):
    broken = _explore("broken")
    assert broken.verdict == "violation"
    found = [c for c in broken.candidates if c.verdict == "violation"]
    assert ("issue_refund", "fail") in {
        (c.faults[0].operation, c.faults[0].kind) for c in found
    }
    report_exploration(broken, tmp_path)
    again = _accepted(lambda: read_exploration(tmp_path / "explore.json"), "search")
    assert again.document() == broken.document()
    assert _explore("fixed").verdict == "passed"


async def _post_refund(s, value=3500):
    s.observe(Fact("refund", subject=1, value=value))
    return Receipt(True, True)


def _host(workload, *, custom=None, checks=None):
    definition = _definition({"checks": checks or [RECONCILED]})
    plan = Experiment.parse(definition, custom=frozenset(custom or ()))
    return asyncio.run(
        run(
            plan,
            workload,
            target=plan.target,
            operations={"issue_refund": "write"},
            interventions=custom or {},
        )
    )


def test_a_host_cannot_state_a_call():
    async def stated(s):
        await s.write("issue_refund", lambda: _post_refund(s))
        s.observe(Fact("refund", subject=1, value=1, call=1))
        return {}

    row = _host(stated).results[0]
    assert (row.outcome, row.issues) == ("Infrastructure Error", ("infrastructure",))

    # Negative control: the same fact without a call is recorded.
    async def unstated(s):
        await s.write("issue_refund", lambda: _post_refund(s))
        s.observe(Fact("ledger"))
        return {}

    row = _host(unstated).results[0]
    assert [(f.role, f.anchor, f.call) for f in row.facts] == [
        ("refund", 1, 1),
        ("ledger", 2, 0),
    ]


def test_a_handler_reports_inside_the_call_it_stops(tmp_path):
    # A custom effect that fails its call still runs after its injection is
    # recorded: what it reports names the call it stopped, and readers accept
    # that, as the call had not ended.
    sessions = []

    async def refuse(context):
        sessions[-1].observe(Fact("refund", subject=1, value=1))
        return "fail"

    async def workload(s):
        sessions.append(s)
        try:
            await s.write("issue_refund", lambda: _post_refund(s))
        except Injected:
            pass
        s.observe(Fact("ledger"))
        return {}

    definition = _definition(
        {
            "checks": [RECONCILED],
            "faults": [{"kind": "refuse", "operation": "issue_refund"}],
        }
    )
    plan = Experiment.parse(definition, custom=frozenset({"refuse"}))
    result = asyncio.run(
        run(
            plan,
            workload,
            target=plan.target,
            operations={"issue_refund": "write"},
            interventions={"refuse": refuse},
        )
    )
    treatment = result.results[1]
    assert [(e.seq, e.kind) for e in treatment.events] == [(1, "call"), (2, "inject")]
    assert [(f.anchor, f.call) for f in treatment.facts] == [(2, 1), (2, 0)]
    # The refund names a call that committed nothing.
    assert decision_document(treatment.decisions[0])["reason"] == "uncommitted"
    path = tmp_path / "run.json"
    path.write_text(json.dumps(result.document()), encoding="utf-8")
    assert _accepted(lambda: read_record(path), "a handler's fact") == result


def test_a_task_spawned_in_a_call_names_it_only_while_it_runs(tmp_path):
    release = asyncio.Event()

    async def workload(s):
        async def later():
            await release.wait()
            s.observe(Fact("refund", subject=1, value=2))

        async def post():
            s.observe(Fact("refund", subject=1, value=1))
            task = s.spawn(later)
            return Receipt(task, True)

        task = await s.write("issue_refund", post)
        release.set()
        await task
        release.clear()
        s.observe(Fact("ledger"))
        return {}

    result = _host(workload)
    row = result.results[0]
    # The fact the task reported after the call returned names no call.
    assert [(f.value, f.anchor, f.call) for f in row.facts[:2]] == [
        (1, 1, 1),
        (2, 2, 0),
    ]
    assert decision_document(row.decisions[0])["reason"] == "unobserved"
    path = tmp_path / "run.json"
    path.write_text(json.dumps(result.document()), encoding="utf-8")
    assert _accepted(lambda: read_record(path), "a spawned fact") == result


def test_a_deferred_call_reports_after_the_calls_it_let_pass(tmp_path):
    # The stock ledger posts the held order's hold after the other order ran.
    plan = Experiment.load(ROOT / "experiments/stock/hold.json")
    result = _execute(plan, "broken")
    treatment = result.results[1]
    holds = [f for f in treatment.facts if f.role == "hold"]
    calls = {e.seq: e for e in treatment.events if e.kind == "call"}
    assert all(calls[f.call].name == "hold" for f in holds)
    first = min(f.call for f in holds)
    later = [e.seq for e in treatment.events if e.kind == "call" and e.seq > first]
    assert any(f.call == first and f.anchor > later[0] for f in holds)
    path = tmp_path / "run.json"
    path.write_text(json.dumps(result.document()), encoding="utf-8")
    assert _accepted(lambda: read_record(path), "a deferred fact") == result


def test_a_v2_record_names_no_call():
    # The cases post inside an operation, as in v3, where the fact names it.
    documents = [
        json.loads(path.read_bytes())
        for path in (ROOT / "conformance/corpus/v2/records").glob("*.json")
    ]
    facts = [f for d in documents for row in d["results"] for f in row["facts"]]
    assert len(facts) > 1000 and all("call" not in item["fact"] for item in facts)
    document = next(d for d in documents if d["results"][0]["facts"])
    SemanticRun.parse(json.dumps(document).encode())
    document["results"][0]["facts"][0]["fact"]["call"] = 0
    with pytest.raises(ValueError, match="Expected non-null fields"):
        SemanticRun.parse(json.dumps(document).encode())


def test_a_profile_tape_refuses_a_call():
    class Stating:
        """Names a call in each claim, whose slots the profile checks one by
        one, so that only the arm can refuse it."""

        def __init__(self, tape, call):
            self.tape, self.call = tape, call

        def add(self, fact):
            claim = fact.role in ("meal", "lodging")
            self.tape.add(replace(fact, call=self.call) if claim else fact)

    def outcomes(call):
        result = profiled(
            "policy.v1",
            "preserve",
            scenario=lambda s, t: simulate(s, Stating(t, call), "preserve", True),
        )
        return {r.outcome for r in result.results}

    assert outcomes(1) == {"Infrastructure Error"}
    # Negative control: the same facts without a call pass.
    assert outcomes(0) == {"Passed"}


def test_replay_names_the_call(tmp_path, monkeypatch, capsys):
    path = tmp_path / "run.json"
    path.write_text(json.dumps(_run("broken").document()), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["perturb", "replay", str(path)])
    assert cli.main() == 1
    lines = capsys.readouterr().out.splitlines()
    assert "fact 1 refund subject 1 value 3500 anchor 4 call 4" in lines
    # A fact outside every operation prints no call.
    assert "fact 2 ledger anchor 5" in lines

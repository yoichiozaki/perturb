"""Call budgets (perturb.dev/v3alpha1, ADR 0062, #77): a calls check bounds the
calls of an operation, and an agent that loops until the call cap stops it
fails that check instead of ending the run."""

import asyncio
import copy
import json
from functools import cache
from pathlib import Path

import pytest
from perturb import Experiment, Fact, Fault, Injected, attach, explore, run
from perturb.adapters.tools import wire_tools
from perturb.exploration import _blockers, _failed, _missed
from perturb.reporting import (
    explain,
    read_exploration,
    read_record,
    report_exploration,
    statistics,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/budgets.json").read_bytes())
BASE = json.loads((ROOT / VECTORS["base"]).read_bytes())


def _definition(changes):
    definition = copy.deepcopy(BASE)
    for key, value in changes.items():
        if value is None:
            definition.pop(key, None)
        else:
            definition[key] = value
    return definition


def _execute(plan, variant):
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        run(plan, workload, target=plan.target, operations=ops, variant=variant)
    )


@cache
def _run(name):
    case = next(r for r in VECTORS["runs"] if r["name"] == name)
    plan = Experiment.parse(_definition(case["changes"]))
    return _execute(plan, case["variant"])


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
    assert "register" in message


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_runs(case, tmp_path):
    result = _run(case["name"])
    document = json.loads(json.dumps(result.document()))
    assert result.verdict == case["verdict"]
    assert document["results"] == case["results"]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    try:
        found = read_record(path)
    except ValueError as error:
        raise AssertionError(f"refused its own record: {error}") from error
    assert found == result


@pytest.mark.parametrize("case", VECTORS["forgeries"], ids=lambda c: c["name"])
def test_forgeries(case, tmp_path):
    document = _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    _refused(lambda: read_record(path), case["name"])


def test_the_schemas_describe_call_budgets():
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
    for path in sorted((ROOT / "experiments/budget").glob("*.json")):
        assert not list(definitions.iter_errors(json.loads(path.read_bytes()))), path
    for case in VECTORS["definitions"]:
        assert definitions.is_valid(_definition(case["changes"])), case
    for case in VECTORS["invalid"]:
        assert not definitions.is_valid(_definition(case["changes"])), case
    for case in VECTORS["runs"]:
        assert not list(records.iter_errors(_run(case["name"]).document())), case
    # Only readers relate an exhausted row to its calls checks and its trace.
    accepted = {
        case["name"]
        for case in VECTORS["forgeries"]
        if records.is_valid(
            _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
        )
    }
    assert accepted == {c["name"] for c in VECTORS["forgeries"]}


def _experiment(name):
    return Experiment.load(ROOT / "experiments/budget" / name)


def test_a_loop_fails_the_budget_instead_of_ending_the_run():
    # The exit test: the broken agent searches until the call cap stops it and
    # fails the calls check; the fixed one tries three times and hands off.
    broken = _execute(_experiment("search-down.json"), "broken")
    fixed = _execute(_experiment("search-down.json"), "fixed")
    assert (broken.verdict, fixed.verdict) == ("violation", "passed")
    treatment = broken.results[-1]
    assert (treatment.outcome, treatment.issues, treatment.metrics) == (
        "Failed",
        ("check-1", "exhausted"),
        {},
    )
    assert sum(e.kind == "call" for e in treatment.events) == 64
    searches = [e for e in fixed.results[-1].events if e.kind == "call"]
    assert len(searches) == 3
    assert fixed.results[-1].events[-1].name == "handoff"
    # Negative control: the bound stated as a metric cannot see the loop,
    # which the cap aborts before any metric exists.
    old = _execute(_experiment("search-down-v1.json"), "broken")
    assert old.verdict == "incomplete"
    assert (old.results[-1].outcome, old.results[-1].issues) == (
        "Aborted",
        ("aborted",),
    )
    assert _execute(_experiment("search-down-v1.json"), "fixed").verdict == "passed"


def _search(name, variant, depth):
    plan = _experiment(name)
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=variant,
            depth=depth,
        )
    )


def test_the_search_counts_an_exhausted_treatment_as_failed(tmp_path):
    # The failure that lasts from the first search is a candidate (#76), and
    # the loop it causes is a finding.
    broken = _search("search-down.json", "broken", 1)
    assert broken.verdict == "violation"
    found = [c for c in broken.candidates if c.verdict == "violation"]
    assert [(c.faults[0].kind, c.faults[0].limit) for c in found] == [("fail", 256)]
    assert found[0].evidence[-1].issues == ("check-1", "exhausted")
    assert (found[0].treatments.failed, found[0].treatments.missed) == (1, 0)
    # Readers take the finding back as the search recorded it.
    report_exploration(broken, tmp_path)
    again = _accepted(lambda: read_exploration(tmp_path / "explore.json"), "the search")
    assert again.document() == broken.document()
    assert _search("search-down.json", "fixed", 2).verdict == "passed"
    # Negative control: one failure per call never makes the broken agent
    # retry more than three times within three faults.
    assert _search("search-down-v1.json", "broken", 3).verdict == "passed"


def test_statistics_count_an_exhausted_treatment_as_a_failure():
    stats = statistics(_run("broken"))
    assert (stats["evaluated"], stats["failed"]) == (2, 2)
    # Negative control: the same loop stopped without a calls check is not
    # evaluable.
    assert statistics(_run("v1-broken"))["evaluated"] == 0


class Searcher:
    """Searches until a search answers, or with ``tries`` that many times."""

    def __init__(self, tools, tries):
        self.search = tools[0]
        self.tries = tries

    async def ask(self, prompt):
        made = 0
        while self.tries is None or made < self.tries:
            made += 1
            try:
                return await self.search(query=prompt)
            except Injected:
                continue
        return "handed off"


class Catalog:
    """A fresh environment for every arm."""


def _limited(tries):
    async def search(query: str) -> str:
        """Search the catalog."""
        return "results"

    harness = attach(
        lambda env, wiring: Searcher(wire_tools(wiring, [search]), tries),
        environment=Catalog,
        send=lambda agent, prompt: agent.ask(prompt),
        name="searcher",
        reads=["search"],
    )
    harness.limit("search", at_most=3)
    return harness


def test_a_harness_limit_fails_an_agent_that_loops():
    lasting = [Fault("search", "fail", limit=256)]
    result = asyncio.run(_limited(None).run("find", faults=lasting))
    assert result.verdict == "violation"
    row, violations = result.violations[-1]
    assert row.issues == ("check-1", "exhausted")
    assert [(v.rule, v.expected, v.actual) for v in violations] == [
        ("search is called at most 3 times", "at most 3", "64")
    ]
    assert "issues: check-1, exhausted" in result.summary()
    assert asyncio.run(_limited(3).run("find", faults=lasting)).passed


def test_a_saved_definition_must_judge_the_limit_as_the_harness_does(tmp_path):
    harness = _limited(3)
    plan = harness._plan((Fault("search", "fail", limit=256),), None)
    document = plan.definition()
    document["checks"][0]["max"] = 5
    path = tmp_path / "finding.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    message = _refused(
        lambda: asyncio.run(harness.reproduce(path, "find")), "a weaker limit"
    )
    assert message.startswith(
        "The definition judges the limit 'search is called at most 3 times' as "
        "at most 5 calls of search"
    )
    with pytest.raises(ValueError, match="at_most is an integer from 0 to 256"):
        harness.limit("other", at_most=257)
    with pytest.raises(ValueError, match="search already has a limit"):
        harness.limit("search", at_most=1)


async def _answer() -> str:
    return "results"


def _looper(*, defect=False):
    """Searches until a search answers; with ``defect``, a treatment first calls
    an operation nobody registered, which latches a host defect."""

    async def workload(s):
        s.observe(Fact("seen"))
        if defect and s.treatment:
            try:
                await s.read("nowhere", _answer)
            except Exception:
                pass
        while True:
            try:
                await s.read("search", _answer)
                break
            except Injected:
                pass
        s.mark("handoff")
        return {}

    return workload


def _looped(*, defect=False):
    plan = Experiment.parse(
        {**BASE, "max_calls": 8, "facts": [{"role": "seen"}], "checks": [CALLS]}
    )
    return asyncio.run(
        run(
            plan,
            _looper(defect=defect),
            target="search",
            operations={"search": "read"},
        )
    )


CALLS = {"kind": "calls", "operation": "search", "max": 3}


def test_an_exhausted_arm_keeps_no_facts(tmp_path):
    result = _looped()
    control, treatment = result.results
    assert (treatment.outcome, treatment.issues) == ("Failed", ("check-1", "exhausted"))
    assert (treatment.facts, treatment.decisions) == ((), ())
    # Negative control: the control reported the same fact and keeps it.
    assert [f.role for f in control.facts] == ["seen"]
    document = json.loads(json.dumps(result.document()))
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert read_record(path) == result
    # Readers refuse the fact the arm would have kept.
    document["results"][1]["facts"] = document["results"][0]["facts"]
    path.write_text(json.dumps(document), encoding="utf-8")
    _refused(lambda: read_record(path), "an exhausted arm with facts")


def test_a_latched_defect_keeps_the_stopped_arm_aborted():
    # The loop breaks the calls check, but the host's defect makes the arm's
    # evidence untrustworthy, so the cap's stop ends the run as before.
    result = _looped(defect=True)
    assert [(r.outcome, r.issues) for r in result.results] == [
        ("Passed", ()),
        ("Aborted", ("aborted",)),
    ]
    assert result.verdict == "incomplete"


def test_the_search_credits_an_exhausted_treatment_only_when_every_rule_applied():
    row = _run("broken").results[1]
    assert _failed(row, 1, frozenset())
    # A second rule that never applied leaves the failure unattributed.
    assert _missed(row, 2)
    assert not _failed(row, 2, frozenset())
    # A declared change was never confirmed, as after an unhandled signal.
    changed = Experiment.parse(
        {
            **BASE,
            "checks": [CALLS, {"kind": "changed", "metric": "a", "reference": "b"}],
        }
    )
    assert "exhausted" in _blockers(changed)
    assert not _failed(row, 1, _blockers(changed))


def test_the_command_line_explains_a_broken_budget():
    record = _run("broken")
    assert explain(record.results[1], record.design) == (
        "trial 1 treatment: Failed check-1 (calls search max 3, observed 8) exhausted"
    )

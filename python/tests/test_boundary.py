"""The search boundary of a perturb.dev/v3alpha1 exploration (#38)."""

import asyncio
import copy
import json
from functools import cache
from pathlib import Path

import pytest
from perturb import Experiment, explore
from perturb.reporting import read_exploration, report_exploration
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/boundary.json").read_bytes())


@cache
def _search(name):
    settings = VECTORS["searches"][name]
    definition = json.loads(
        (ROOT / settings.get("definition", VECTORS["definition"])).read_bytes()
    )
    definition.update({k: settings[k] for k in ("trials", "faults") if k in settings})
    plan = Experiment.parse(definition)
    workload, ops = builtin(plan.target, settings["variant"])
    return asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=settings["variant"],
            depth=settings["depth"],
            budget=settings["budget"],
        )
    )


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


def _read(document, tmp_path):
    path = tmp_path / "explore.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return read_exploration(path)


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_boundary_vectors(case, tmp_path):
    document = _edit(copy.deepcopy(_search(case["search"]).document()), case["edits"])
    try:
        found = _read(document, tmp_path)
    except ValueError as error:
        assert "accepted" not in case, f"refused {case['name']}: {error}"
        return
    assert "accepted" in case, f"accepted the forgery {case['name']}"
    expected = case["accepted"]
    assert found.document() == document
    boundary = document["boundary"]
    assert (found.verdict, found.complete) == (
        expected["verdict"],
        expected["complete"],
    )
    assert {k: boundary[k] for k in expected if k in boundary} == {
        k: v for k, v in expected.items() if k not in ("verdict", "complete")
    }


def test_a_budget_cut_search_reports_what_it_left_unrun(tmp_path):
    cut, full = _search("cut"), _search("full")
    assert cut.boundary is not None and full.boundary is not None
    # The cut search found the same eligible sets the full search ran, and
    # says that the budget left all but two of them unrun.
    assert cut.boundary.eligible == full.boundary.attempted == 9
    assert (cut.boundary.attempted, cut.boundary.budget, cut.complete) == (2, 7, False)
    assert cut.verdict == "incomplete"
    # Negative control: a budget the search does not reach omits nothing.
    assert (full.boundary.budget, full.boundary.stopped, full.complete) == (0, 0, True)
    report_exploration(cut, tmp_path)
    assert read_exploration(tmp_path / "explore.json").boundary == cut.boundary


def test_a_v1_search_records_no_boundary():
    plan = Experiment.load(ROOT / "experiments/attempts/inflight-v1.json")
    workload, ops = builtin(plan.target, "fixed")
    found = asyncio.run(
        explore(plan, workload, target=plan.target, operations=ops, depth=1)
    )
    assert found.boundary is None
    assert all(c.exposed == 0 for c in found.candidates)
    document = found.document()
    assert "boundary" not in document
    assert all("exposed" not in c for c in document["candidates"])
    # The refunds are made inside a gather, which only a v3alpha1 record states.
    events = [
        e
        for c in document["candidates"]
        for row in c["evidence"]
        for e in row["events"]
    ]
    assert events and not any("gather" in e for e in events)
    baseline = _search("full").document()["boundary"]["baseline"]
    stated = {e["name"] for row in baseline for e in row["events"] if e.get("gather")}
    assert stated == {"refund"}

"""What a perturb.dev/v3 record registered (ADR 0052, #71)."""

import asyncio
import copy
import json
from dataclasses import replace
from functools import cache
from pathlib import Path

import pytest
from contract import contract
from perturb import Experiment, Registered, explore, run
from perturb.reporting import (
    _read_document,
    _read_exploration,
    compare_searches,
    comparison,
    search_lines,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/registered.json").read_bytes())
RENAME = VECTORS["rename"]


@cache
def _record(name: str) -> str:
    settings = VECTORS["runs"][name]
    plan = Experiment.load(ROOT / settings["definition"])
    workload, ops = builtin(plan.target, settings["variant"])
    result = asyncio.run(
        run(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=settings["variant"],
        )
    )
    return json.dumps(result.document())


@cache
def _searched(name: str, manifest: tuple[tuple[str, str], ...] = ()) -> str:
    settings = VECTORS["searches"][name]
    plan = Experiment.load(ROOT / settings["definition"])
    workload, ops = builtin(plan.target, settings["variant"])
    found = asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=settings["variant"],
            depth=settings["depth"],
            budget=settings["budget"],
            manifest=dict(manifest),
        )
    )
    return json.dumps(found.document())


def _refusal(action):
    """The message of the ValueError ``action`` raises; fails by assertion when it raises none."""
    try:
        action()
    except ValueError as error:
        return str(error)
    raise AssertionError("not refused")


def _accepted(document: dict, search: bool) -> bool:
    try:
        (_read_exploration if search else _read_document)(document)
    except ValueError:
        return False
    return True


def _rows(document: dict, search: bool) -> list[dict]:
    if not search:
        return document["results"]
    boundary = document["boundary"]
    return [
        *boundary["baseline"],
        *(row for x in boundary["extended"] for row in x["rows"]),
        *(row for c in document["candidates"] for row in c["evidence"]),
    ]


def _renamed(document: dict, search: bool):
    """Each document with one call, commit or unknown effect, or one listed
    call, renamed to an operation that was not registered."""
    for r, row in enumerate(_rows(document, search)):
        for n, event in enumerate(row["events"]):
            if event["kind"] in ("call", "commit", "unknown"):
                copied = copy.deepcopy(document)
                _rows(copied, search)[r]["events"][n]["name"] = RENAME
                yield copied
    if search:
        for n in range(len(document["boundary"]["calls"])):
            copied = copy.deepcopy(document)
            copied["boundary"]["calls"][n]["operation"] = RENAME
            yield copied


SOURCES = [(name, False) for name in VECTORS["runs"]] + [
    (name, True) for name in VECTORS["searches"]
]


@pytest.mark.parametrize("name,search", SOURCES)
def test_a_record_states_what_was_registered_and_refuses_a_renamed_operation(
    name, search
):
    settings = VECTORS["searches" if search else "runs"][name]
    document = json.loads(_searched(name) if search else _record(name))
    assert document["registered"] == settings["registered"]
    assert list(document) == settings["keys"]
    assert _accepted(document, search)
    renamed = list(_renamed(document, search))
    assert len(renamed) == settings["renamed"]
    assert [d for d in renamed if _accepted(d, search)] == []


@pytest.mark.parametrize("name", VECTORS["runs"])
def test_an_agent_renamed_in_every_event_stays_undetectable(name):
    document = json.loads(_record(name))
    for row in document["results"]:
        for event in row["events"]:
            event["agent"] += "x"
    assert _accepted(document, False)


def _edit(document: dict, edits: list[dict]) -> dict:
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


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_registered_vectors(case):
    search = "search" in case
    document = json.loads(_searched(case["search"]) if search else _record(case["run"]))
    document = _edit(document, case.get("edits", []))
    if "operations" in case:
        operations = dict(document["registered"]["operations"])
        n = 0
        while len(operations) < case["operations"]:
            operations[f"o{n:03}"] = "call"
            n += 1
        document["registered"]["operations"] = dict(sorted(operations.items()))
    assert _accepted(document, search) == case.get("accepted", False)


@pytest.mark.parametrize("case", VECTORS["comparisons"], ids=lambda c: c["name"])
def test_two_searches_compare_by_their_findings_and_name_what_differs(case):
    def side(stated: dict):
        manifest = tuple(sorted(stated["manifest"].items()))
        found = _read_exploration(json.loads(_searched(case["search"], manifest)))
        if "registered" in stated:
            found = replace(
                found,
                registered=Registered(
                    stated["registered"]["operations"], stated["registered"]["kinds"]
                ),
            )
        if "environment" in stated:
            found = replace(found, manifest={**found.manifest, **stated["environment"]})
        return found

    change = compare_searches(side(case["before"]), side(case["after"]))
    assert change["verdict"] == case["verdict"]
    assert change["registered"] == case["registered"]
    assert change["manifest"] == case["manifest"]
    lines = search_lines(change)
    assert lines[len(lines) - len(case["lines"]) :] == case["lines"]


def test_a_comparison_of_two_runs_names_what_their_hosts_registered():
    before = _read_document(json.loads(_record("hold")))
    after = replace(
        before,
        registered=Registered({**before.registered.operations, "audit": "call"}, {}),
    )
    assert comparison(before, after)["registered"] == {
        "added": {"operations": {"audit": "call"}, "kinds": {}},
        "removed": {"operations": {}, "kinds": {}},
    }
    assert "registrations differ" in _refusal(
        lambda: comparison([before, after], [before])
    )


def test_a_v3_run_registers_at_most_256_operations():
    plan = Experiment.load(ROOT / VECTORS["runs"]["inflight"]["definition"])
    workload, ops = builtin(plan.target, "fixed")
    many = {**ops, **{f"o{n:03}": "call" for n in range(257 - len(ops))}}
    assert "at most 256 operations" in _refusal(
        lambda: asyncio.run(run(plan, workload, target=plan.target, operations=many))
    )
    # v1 records list no registrations, so the bound does not apply there.
    v1 = replace(
        plan,
        **contract("perturb.dev/v1"),
        checks=tuple(c for c in plan.checks if c.kind != "committed"),
    )
    assert asyncio.run(run(v1, workload, target=plan.target, operations=many))


def test_only_a_v3_search_records_a_manifest():
    plan = Experiment.load(ROOT / VECTORS["runs"]["hold"]["definition"])
    workload, ops = builtin(plan.target, "fixed")
    v1 = replace(plan, api_version="perturb.dev/v1")
    assert "records a manifest" in _refusal(
        lambda: asyncio.run(
            explore(
                v1,
                workload,
                target=plan.target,
                operations=ops,
                manifest={"model": "m"},
            )
        )
    )
    assert "credential" in _refusal(
        lambda: asyncio.run(
            explore(
                plan,
                workload,
                target=plan.target,
                operations=ops,
                manifest={"token": "x"},
            )
        )
    )

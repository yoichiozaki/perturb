"""A replacement that changed nothing (ADR 0073, #84)."""

import asyncio
import copy
import json
from functools import cache
from pathlib import Path

import pytest
from perturb import Experiment, Injected, Session, Unchanged, run
from perturb.reporting import read_record

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/unchanged.json").read_bytes())


def _definition(changes):
    definition = copy.deepcopy(VECTORS["definition"])
    for key, value in changes.items():
        if value is None:
            definition.pop(key, None)
        else:
            definition[key] = value
    return definition


def _host(members):
    async def answer() -> str:
        return "ok"

    def replacement(label: str) -> str:
        if label == "same":
            raise Unchanged()
        return label

    async def workload(s: Session) -> dict[str, int]:
        calls = stale = 0

        def member(index, script):
            async def work() -> None:
                nonlocal calls, stale
                agent = f"m{index + 1}"
                for step, argument in script:
                    calls += 1
                    try:
                        if step == "read":
                            value = await s.read(
                                argument, answer, agent=agent, replacement=replacement
                            )
                            stale += value != "ok"
                        else:
                            await s.call(argument, answer, agent=agent)
                    except Injected:
                        pass

            return work

        await s.gather(*(member(i, m) for i, m in enumerate(members)))
        return {"calls": calls, "stale": stale}

    return workload


@cache
def _run(name):
    case = next(r for r in VECTORS["runs"] if r["name"] == name)
    plan = Experiment.parse(_definition(case["changes"]))
    result = asyncio.run(
        run(
            plan,
            _host(case["members"]),
            target=plan.target,
            operations=VECTORS["operations"],
        )
    )
    return json.loads(json.dumps(result.document()))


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


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_an_unchanged_replacement_is_ineffective(case, tmp_path):
    document = _run(case["name"])
    assert (document["verdict"], document["results"]) == (
        case["verdict"],
        case["results"],
    )
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    try:
        verdict = read_record(path).verdict
    except ValueError as error:
        raise AssertionError(f"refused: {error}") from None
    assert verdict == case["verdict"]


@pytest.mark.parametrize("case", VECTORS["forgeries"], ids=lambda c: c["name"])
def test_forgeries_of_an_unchanged_replacement(case, tmp_path):
    document = _edit(copy.deepcopy(_run(case["run"])), case["edits"])
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    try:
        read_record(path)
    except ValueError:
        return
    raise AssertionError(f"accepted {case['name']}")

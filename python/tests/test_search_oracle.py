"""The native search and verify-search reader against R-SEARCH (#94)."""

import asyncio
import json
from pathlib import Path

import perturb.exploration as engine
import pytest
from perturb import Experiment
from perturb.reporting import _read_exploration
from script import scenario

ROOT = Path(__file__).resolve().parents[2] / "conformance"
CASES = {
    c["name"]: c
    for c in json.loads((ROOT / "search-oracle.json").read_bytes())["cases"]
}
SCRIPTS = {
    path.stem: json.loads(path.read_bytes())
    for path in (ROOT / "scripts").glob("*.json")
}


@pytest.mark.parametrize("name", CASES)
def test_the_search_writes_the_oracle_record(name, monkeypatch):
    case = CASES[name]
    script = SCRIPTS[case["script"]]
    options = dict(case["options"])
    if "limit" in options:
        monkeypatch.setattr(engine, "RECORD_LIMIT", options.pop("limit"))
    stop_at, stop_poll = options.pop("stop", None), options.pop("stopPoll", None)
    progress = []
    polls = arms = 0

    def stop():
        nonlocal polls
        if progress:
            polls += 1
        return (progress[-1] if progress else 0) == stop_at or polls == stop_poll

    handlers = {}
    action = scenario(script, handlers)
    assert not handlers or options.get("parallel", 1) == 1

    async def play(session):
        nonlocal arms
        arms += 1
        if handlers:
            return await action(session)
        chosen = (
            case["second"]
            if session.number == 2 and "second" in case
            else case["script"]
        )
        return await scenario(SCRIPTS[chosen])(session)

    saved = (
        _read_exploration(CASES[case["resume"]]["expected"])
        if "resume" in case
        else None
    )
    plan = Experiment.parse(case["definition"], custom=frozenset(handlers))
    found = asyncio.run(
        engine.explore(
            plan,
            play,
            target=plan.target,
            operations=script["operations"],
            interventions=handlers,
            manifest={"workload": script["name"]},
            progress=progress.append,
            stop=stop,
            _resume=saved,
            **options,
        )
    )
    document = found.document()
    document["manifest"] = {
        k: v for k, v in document["manifest"].items() if not k.startswith("perturb.")
    }
    assert document == case["expected"]
    assert _read_exploration(document).document() == document
    if "arms" in case:
        assert arms == case["arms"]


@pytest.mark.parametrize(
    ("name", "rule"),
    [(name, rule) for name, case in CASES.items() for rule in case["forgeries"]],
)
def test_the_search_reader_refuses_a_forgery(name, rule):
    case = CASES[name]
    assert _read_exploration(case["expected"]).document() == case["expected"]
    with pytest.raises(ValueError):
        _read_exploration(case["forgeries"][rule])

"""perturb.dev/v3alpha1: every injection and commit names the attempt it belongs to."""

import asyncio
import json
from pathlib import Path

import pytest
from perturb import Experiment, Injected, Receipt, explore, run
from perturb.model import V3, VERSION
from perturb.reporting import _read_document

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((ROOT / "conformance/attempts.json").read_bytes())["cases"]
VALID = [c for c in CASES if c["valid"]]
FORGED = [c for c in CASES if not c["valid"]]


def _workload(commits: set[int]):
    # Two writers in one gather; each posting records the attempt that made it.
    async def workload(s):
        postings: list[int] = []

        async def attempt(n: int) -> None:
            async def post():
                if n not in commits:
                    return Receipt(False, False)
                postings.append(s.attempt)
                return Receipt(True, True)

            try:
                await s.write("post", post, agent="worker")
            except Injected:
                pass

        await s.gather(lambda: attempt(1), lambda: attempt(2))
        return {"postings": len(postings), "first": postings[0] if postings else 0}

    return workload


def _execute(definition: dict, commits: list[int], effect: str | None) -> dict:
    async def throttle(_context):
        return effect

    plan = Experiment.parse(
        definition, custom=frozenset({"throttle"}) if effect else frozenset()
    )
    result = asyncio.run(
        run(
            plan,
            _workload(set(commits)),
            target="ledger",
            operations={"post": "write"},
            interventions={"throttle": throttle} if effect else None,
        )
    )
    return json.loads(json.dumps(result.document()))


def _accepted(document: dict) -> bool:
    try:
        _read_document(document)
    except ValueError:
        return False
    return True


@pytest.mark.parametrize("case", VALID, ids=[c["name"] for c in VALID])
def test_the_runtime_writes_the_shared_record_and_the_reader_accepts_it(case):
    document = _execute(case["definition"], case["commits"], case["handler"])
    assert document["apiVersion"] == V3
    assert document["design"] == case["record"]["design"]
    assert document["results"] == case["record"]["results"]
    assert _read_document(case["record"]).api_version == V3
    # Negative control: the same definition under v1 loses a reply past the
    # rule's limit or writes a record its own reader refuses.
    old = _execute(
        {**case["definition"], "apiVersion": VERSION},
        case["commits"],
        case["handler"],
    )
    losses = sum(e["name"] == "response_loss" for e in old["results"][-1]["events"])
    assert (losses, _accepted(old)) == (
        case["v1"]["losses"],
        case["v1"]["accepted"],
    )


@pytest.mark.parametrize("case", FORGED, ids=[c["name"] for c in FORGED])
def test_the_reader_refuses_forged_attempts(case):
    assert not _accepted(case["record"])


def test_the_schemas_state_which_events_name_their_call():
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    plan = json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
    schema = json.loads((ROOT / "spec/run.schema.json").read_bytes())
    registry = Registry().with_resource(
        "experiment.schema.json", Resource.from_contents(plan)
    )
    records = Draft202012Validator(schema, registry=registry)
    for case in VALID:
        assert not list(Draft202012Validator(plan).iter_errors(case["definition"]))
        assert not list(records.iter_errors(case["record"])), case["name"]
    shapes = {"v1-record-with-call-fields", "commit-without-a-call", "call-with-a-stop"}
    for case in FORGED:
        if case["name"] in shapes:
            assert list(records.iter_errors(case["record"])), case["name"]


def test_a_definition_keeps_its_contract():
    definition = VALID[0]["definition"]
    plan = Experiment.parse(definition)
    assert plan.api_version == V3
    assert plan.definition() == Experiment.parse(plan.definition()).definition()
    assert plan.definition()["apiVersion"] == V3
    with pytest.raises(ValueError):
        plan.definition(VERSION)
    with pytest.raises(ValueError):
        Experiment.parse({**definition, "apiVersion": VERSION}).definition(V3)


def test_exploration_refuses_v3alpha1_for_now():
    plan = Experiment.parse(VALID[0]["definition"])
    with pytest.raises(ValueError, match="v3alpha1"):
        asyncio.run(
            explore(
                plan,
                _workload({1, 2}),
                target="ledger",
                operations={"post": "write"},
            )
        )


def test_attempt_names_the_running_call_only():
    seen: list[int | None] = []

    async def workload(s):
        seen.append(s.attempt)

        async def post():
            seen.append(s.attempt)
            return Receipt(None, True)

        s.mark("ready")
        await s.write("post", post, agent="worker")
        seen.append(s.attempt)
        return {"postings": 1, "first": 0}

    plan = Experiment.parse(VALID[-1]["definition"])
    result = asyncio.run(
        run(plan, workload, target="ledger", operations={"post": "write"})
    )
    assert result.results[0].events[1].kind == "call"
    assert seen[:3] == [None, 2, None]

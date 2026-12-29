"""A request cancelled while its call owes an injection ends its arm as
Infrastructure Error (#48), with the shared cases of
conformance/cancellation.json."""

import asyncio
import json
from pathlib import Path

import pytest
from perturb import Experiment, run
from perturb.reporting import _read_document

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/cancellation.json").read_bytes())
OPERATIONS = {"x": "call", "y": "call"}


async def _ok():
    return "ok"


async def _hang(context):
    await asyncio.Event().wait()
    return "continue"


def _scenario(steps):
    async def scenario(s):
        errors = 0

        async def call(step):
            nonlocal errors
            try:
                work = s.call(step["call"], _ok)
                if "bound" in step:
                    await asyncio.wait_for(work, step["bound"] / 1000)
                else:
                    await work
            except Exception:
                errors += 1

        for step in steps:
            if "gather" in step:
                await s.gather(*(lambda m=m: call(m) for m in step["gather"]))
            else:
                await call(step)
        return {"errors": errors}

    return scenario


def _event(e) -> str:
    return " ".join([e.kind, e.name] + ([e.exposure] if e.exposure is not None else []))


@pytest.mark.parametrize(
    "case", VECTORS["cases"], ids=[c["name"] for c in VECTORS["cases"]]
)
def test_a_cancelled_request_that_owes_an_injection_ends_its_arm(case):
    plan = Experiment.parse(case["definition"], custom=frozenset(case["kinds"]))
    result = asyncio.run(
        run(
            plan,
            _scenario(case["steps"]),
            target="cancel",
            operations=OPERATIONS,
            interventions={kind: _hang for kind in case["kinds"]},
        )
    )
    assert [r.outcome for r in result.results] == case["rows"]
    assert [_event(e) for e in result.results[-1].events] == case["events"]
    # The runtime's own reader accepts every record it writes, and refuses a
    # completed arm that ended before its selected injections.
    document = json.loads(json.dumps(result.document()))
    _read_document(document)
    forged = case.get("forged")
    if forged is not None:
        row = document["results"][-1]
        row.update({k: v for k, v in forged.items() if k != "events"})
        if "events" in forged:
            row["events"] = row["events"][: forged["events"]]
        with pytest.raises(ValueError):
            _read_document(document)


def test_a_cancelled_run_propagates_without_a_verdict():
    """The caller's cancellation of the run is no request's: it propagates and
    writes no record, even while a call owes an injection."""
    plan = Experiment.parse(VECTORS["cases"][0]["definition"])

    async def scenario(s):
        await s.call("x", _ok)
        return {"errors": 0}

    async def cancelled():
        task = asyncio.ensure_future(
            run(plan, scenario, target="cancel", operations=OPERATIONS)
        )
        await asyncio.sleep(0.2)
        task.cancel()
        await task

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancelled())


def test_the_callers_cancellation_wins_over_an_arm_that_stopped():
    plan = Experiment.parse(
        {
            "apiVersion": "perturb.dev/v1",
            "name": "cancel-stopped",
            "target": "cancel",
            "hypothesis": "The caller's cancellation wins over an arm that stopped.",
            "trials": 1,
            "seed": 0,
            "faults": [{"operation": "x", "kind": "fail"}],
            "checks": [{"kind": "max", "metric": "errors", "limit": 0}],
        }
    )
    tasks = []

    async def scenario(s):
        if s.treatment:
            tasks[0].cancel()
            s.stop()
        return {"errors": 0}

    async def cancelled():
        tasks.append(
            asyncio.ensure_future(
                run(plan, scenario, target="cancel", operations=OPERATIONS)
            )
        )
        await tasks[0]

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancelled())


CHILD = Experiment.parse(
    {
        "apiVersion": "perturb.dev/v1",
        "name": "cancel-child",
        "target": "cancel",
        "hypothesis": "A child that its arm cancels is joined before the arm is judged.",
        "trials": 2,
        "seed": 0,
        "faults": [{"operation": "x", "kind": "fail"}],
        "checks": [{"kind": "max", "metric": "errors", "limit": 0}],
    }
)


def _children(stops, cleaned, seen):
    """The scenario spawns a child that waits for the scenario's release, then
    calls x: in a treatment the fail escapes, the arm cancels the child, and
    the child cleans up for 10 ms and, with stops, stops the arm."""

    async def scenario(s):
        seen.append(len(cleaned))
        release, started = asyncio.Event(), asyncio.Event()

        async def child():
            try:
                started.set()
                await release.wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.01)
                cleaned.append(s.number)
                if stops:
                    s.stop()
                raise

        task = s.spawn(child)
        await started.wait()
        await s.call("x", _ok)
        release.set()
        await task
        return {"errors": 0}

    return scenario


def test_a_child_that_stops_when_its_arm_cancels_it_aborts_the_arm():
    cleaned, seen = [], []
    result = asyncio.run(
        run(
            CHILD,
            _children(True, cleaned, seen),
            target="cancel",
            operations=OPERATIONS,
        )
    )
    assert [r.outcome for r in result.results] == ["Passed", "Aborted"]
    assert result.results[-1].issues == ("aborted",)
    assert cleaned == [1]


def test_a_child_that_the_arm_cancels_cleans_up_before_the_next_arm():
    cleaned, seen = [], []
    result = asyncio.run(
        run(
            CHILD,
            _children(False, cleaned, seen),
            target="cancel",
            operations=OPERATIONS,
        )
    )
    assert [r.outcome for r in result.results] == [
        "Passed",
        "Failed",
        "Passed",
        "Failed",
    ]
    assert result.results[-1].issues == ("unhandled",)
    assert seen == [0, 0, 1, 1]
    assert cleaned == [1, 2]


def test_the_callers_cancellation_in_a_judgment_wins_over_a_latched_defect():
    plan = Experiment.parse(
        {
            "apiVersion": "perturb.dev/v1",
            "name": "cancel-latched",
            "target": "cancel",
            "hypothesis": "The caller's cancellation wins over an arm that a defect ends.",
            "trials": 1,
            "seed": 0,
            "faults": [{"operation": "x", "kind": "delay", "ms": 1}],
            "checks": [{"kind": "evaluator", "name": "judge"}],
        }
    )
    tasks = []

    async def scenario(s):
        await s.call("x", _ok)
        if s.treatment:
            # The defect latches although the scenario catches it.
            try:
                await s.call("unregistered", _ok)
            except Exception:
                pass
        return {"errors": 0}

    def judge(observation):
        if observation.treatment:
            tasks[0].cancel()
        return True

    async def cancelled():
        tasks.append(
            asyncio.ensure_future(
                run(
                    plan,
                    scenario,
                    target="cancel",
                    operations=OPERATIONS,
                    evaluators={"judge": judge},
                )
            )
        )
        await tasks[0]

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancelled())

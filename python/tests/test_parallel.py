"""Parallel tool calls run as a gather (ADR 0067, #83)."""

import asyncio
import copy
import json
from functools import cache
from pathlib import Path

import pytest
from perturb import Experiment, Injected, Port, Receipt, Session, run, scenarios
from perturb.exploration import explore
from perturb.reporting import read_record
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/parallel.json").read_bytes())


def _read(path):
    """The verdict a reader gives the record; a refusal fails by assertion."""
    try:
        return read_record(path).verdict
    except ValueError as error:
        raise AssertionError(f"refused: {error}") from None


def _definition(changes):
    definition = copy.deepcopy(VECTORS["definition"])
    for key, value in changes.items():
        if value is None:
            definition.pop(key, None)
        else:
            definition[key] = value
    return definition


def _host(answers):
    """A framework's tool loop: each answer of the model in turn, its calls
    started in the order listed, each in a task of its own, through one port.
    A serial answer runs each call after the one before has finished; an
    answer in a gather runs as the one member of a session.gather. Each
    action yields once, so calls that run at once overlap."""

    async def answer() -> str:
        await asyncio.sleep(0)
        return "ok"

    async def commit() -> Receipt[bool]:
        await asyncio.sleep(0)
        return Receipt(True, True)

    async def workload(s: Session) -> dict[str, int]:
        port = Port(s)
        calls = 0

        def tool(steps):
            async def work() -> None:
                nonlocal calls
                for step, argument in steps:
                    if step == "sleep":
                        await s.clock.sleep(argument)
                        continue
                    calls += 1
                    try:
                        if step == "call":
                            await s.call(argument, answer)
                        else:
                            await s.write(argument, commit)
                    except Injected:
                        pass

            return work

        async def run_answer(spec) -> None:
            def member(call):
                count = call.get("count", spec["count"])
                return port.member(
                    spec["turn"], call["index"], count, tool(call["steps"])
                )

            if spec.get("serial"):
                for call in spec["calls"]:
                    await member(call)
                return
            tasks = [asyncio.create_task(member(call)) for call in spec["calls"]]
            done = await asyncio.gather(*tasks, return_exceptions=True)
            for result in done:
                if isinstance(result, BaseException):
                    raise result

        for spec in answers:
            if spec.get("gather"):
                await s.gather(lambda spec=spec: run_answer(spec))
            else:
                await run_answer(spec)
        return {"calls": calls}

    return workload


@cache
def _run(name):
    case = next(r for r in VECTORS["runs"] if r["name"] == name)
    plan = Experiment.parse(_definition(case["changes"]))
    result = asyncio.run(
        run(
            plan,
            _host(case["answers"]),
            target=plan.target,
            operations=VECTORS["operations"],
        )
    )
    return json.loads(json.dumps(result.document()))


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_the_calls_of_one_answer_run_as_a_gather(case, tmp_path):
    document = _run(case["name"])
    assert (document["verdict"], document["results"]) == (
        case["verdict"],
        case["results"],
    )
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _read(path) == case["verdict"]


def _hold(variant, **changes):
    definition = json.loads((ROOT / "experiments/parallel/hold.json").read_bytes())
    definition.update(changes)
    plan = Experiment.parse(definition)
    scenario, operations = builtin("parallel", variant)
    return plan, scenario, operations


def test_a_deferred_hold_oversells_through_the_broken_ledger():
    for variant, outcome, held in (("broken", "Failed", 2), ("fixed", "Passed", 1)):
        plan, scenario, operations = _hold(variant)
        result = asyncio.run(
            run(plan, scenario, target="parallel", operations=operations)
        )
        control, treatment = result.results[0], result.results[1]
        assert control.outcome == "Passed", control
        assert all(e.gather for e in control.events if e.kind == "call"), control
        assert (treatment.outcome, treatment.metrics["held"]) == (outcome, held)
        assert [e.kind for e in treatment.events if e.kind != "mark"][:3] == [
            "call",
            "call",
            "inject",
        ]


def test_a_search_finds_the_deferred_hold_only_in_the_broken_ledger():
    plan, scenario, operations = _hold("broken")
    found = asyncio.run(
        explore(plan, scenario, target="parallel", operations=operations, depth=1)
    )
    violations = [c for c in found.candidates if c.verdict == "violation"]
    assert [
        [(f.kind, f.operation, f.invocation) for f in c.faults] for c in violations
    ] == [[("defer", "hold", 1)]]
    plan, scenario, operations = _hold("fixed")
    found = asyncio.run(
        explore(plan, scenario, target="parallel", operations=operations, depth=1)
    )
    assert found.verdict == "passed"


def test_without_the_answer_a_search_offers_no_defer_and_passes_the_broken_ledger(
    monkeypatch,
):
    # The negative control: a framework that runs the calls of an answer one
    # after another gives each a count of 1; the calls are no gather, so
    # nothing reorders them and the broken ledger never oversells.
    async def serial(port, turn, calls):
        return [await port.member(turn, 0, 1, call) for call in calls]

    monkeypatch.setattr(scenarios, "_answer", serial)
    plan, scenario, operations = _hold("broken")
    found = asyncio.run(
        explore(plan, scenario, target="parallel", operations=operations, depth=1)
    )
    assert found.verdict == "passed"
    assert not any(f.kind == "defer" for c in found.candidates for f in c.faults)


def _plan(**extra):
    return Experiment.parse(
        {
            "apiVersion": "perturb.dev/v3",
            "sampling": "scripted",
            "name": "member",
            "target": "member",
            "hypothesis": "h",
            "trials": 1,
            "seed": 0,
            "faults": [{"operation": "never", "kind": "fail"}],
            "checks": [{"kind": "max", "metric": "calls", "limit": 64}],
            **extra,
        }
    )


def _go(workload):
    return asyncio.run(
        run(
            _plan(),
            workload,
            target="member",
            operations={"a": "call", "never": "call"},
        )
    )


@pytest.mark.parametrize(
    ("turn", "index", "count", "message"),
    [
        (True, 0, 2, "A tool call's turn is an integer"),
        (0, 0, "2", "A tool call's count is an integer"),
        (0, 0, 0, "A tool call's count is 1 to 256, not 0"),
        (0, 0, 257, "A tool call's count is 1 to 256, not 257"),
        (-1, 0, 2, "A tool call's turn is 0 to 2147483647, not -1"),
        (0, -1, 2, "A tool call's index is 0 to 1, not -1"),
        (0, 1.0, 2, "A tool call's index is an integer"),
    ],
)
def test_a_turn_index_or_count_out_of_range_is_an_adapter_defect(
    turn, index, count, message
):
    seen = []

    async def workload(s: Session) -> dict[str, int]:
        async def work() -> None:
            return None

        try:
            await Port(s).member(turn, index, count, work)
        except (TypeError, ValueError) as error:
            seen.append(str(error))
        return {"calls": 0}

    result = _go(workload)
    assert seen == [message]
    assert result.results[0].outcome == "Infrastructure Error"


async def _bounded(awaitable):
    # A call that waits for a member that never goes fails the test instead of
    # hanging it.
    try:
        async with asyncio.timeout(5):
            return await awaitable
    except TimeoutError:
        raise AssertionError("A tool call waited for ever") from None


def test_a_call_cancelled_while_its_answer_waits_leaves_the_answer():
    order = []

    async def workload(s: Session) -> dict[str, int]:
        port = Port(s)

        async def answer() -> str:
            return "ok"

        async def call() -> None:
            order.append("a")
            await s.call("a", answer)

        # Call 1 of 3 arrives and is cancelled while it waits for the others,
        # which leaves no batch: a call of 2 for the same turn then waits for
        # its own answer, whose other call never comes, and runs alone.
        waiting = asyncio.create_task(port.member(0, 1, 3, call))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        await _bounded(port.member(0, 0, 2, call))
        return {"calls": len(order)}

    result = _go(workload)
    control = result.results[0]
    assert control.outcome == "Passed", control
    assert [(e.name, e.gather) for e in control.events] == [("a", False)]


def test_a_call_cancelled_once_its_answer_started_lets_the_other_go():
    async def workload(s: Session) -> dict[str, int]:
        port = Port(s)

        async def answer() -> str:
            return "ok"

        async def first() -> None:
            await s.call("never", answer)

        async def second() -> None:
            await s.call("a", answer)

        # Call 0 waits for the others; call 1 arrives last and starts the
        # answer, whose turn goes to call 0 first. Call 0 is cancelled before it
        # runs, so call 1 goes alone, still as a member of the gather.
        tasks = [
            asyncio.create_task(port.member(0, 0, 2, first)),
            asyncio.create_task(port.member(0, 1, 2, second)),
        ]
        await asyncio.sleep(0)
        tasks[0].cancel()
        done = await _bounded(asyncio.gather(*tasks, return_exceptions=True))
        assert isinstance(done[0], asyncio.CancelledError) and done[1] is None
        return {"calls": 1}

    result = _go(workload)
    control = result.results[0]
    assert control.outcome == "Passed", control
    assert [(e.name, e.gather) for e in control.events] == [("a", True)]


def test_a_member_cancelled_after_its_answer_started_lets_the_other_go():
    async def workload(s: Session) -> dict[str, int]:
        port = Port(s)
        started = asyncio.Event()

        async def answer() -> str:
            return "ok"

        async def first() -> None:
            started.set()
            await asyncio.Event().wait()

        async def second() -> None:
            await s.call("a", answer)

        tasks = [
            asyncio.create_task(port.member(0, 0, 2, first)),
            asyncio.create_task(port.member(0, 1, 2, second)),
        ]
        await started.wait()
        tasks[0].cancel()
        done = await _bounded(asyncio.gather(*tasks, return_exceptions=True))
        assert isinstance(done[0], asyncio.CancelledError) and done[1] is None
        return {"calls": 1}

    result = _go(workload)
    control = result.results[0]
    assert control.outcome == "Passed", control
    assert [(e.name, e.gather) for e in control.events] == [("a", True)]

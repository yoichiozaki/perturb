"""Virtual time for the members of a gather (ADR 0065, #81)."""

import asyncio
import copy
import json
from functools import cache
from pathlib import Path

import pytest
from perturb import Experiment, Injected, Receipt, Session, run
from perturb.reporting import read_record
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/concurrent.json").read_bytes())


def _refused(action, name):
    """Fails by assertion unless ``action`` raises ValueError."""
    try:
        action()
    except ValueError as error:
        return str(error)
    raise AssertionError(f"accepted {name}")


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


def _host(members):
    async def answer() -> str:
        return "ok"

    async def commit() -> Receipt[bool]:
        return Receipt(True, True)

    async def workload(s: Session) -> dict[str, int]:
        calls = 0

        def member(index, script):
            async def work() -> None:
                nonlocal calls
                agent = f"m{index + 1}"
                for step, argument in script:
                    if step == "sleep":
                        await s.clock.sleep(argument)
                        continue
                    if step == "mark":
                        s.mark(argument, agent=agent)
                        continue
                    if step == "loop":
                        for _ in range(argument):
                            await s.clock.sleep(1)
                        continue
                    calls += 1
                    try:
                        if step in ("call", "escape"):
                            await s.call(argument, answer, agent=agent)
                        elif step == "write":
                            await s.write(argument, commit, agent=agent)
                        else:

                            async def slow(ms: int = argument) -> str:
                                await s.clock.sleep(ms)
                                return "ok"

                            await s.call("slow", slow, agent=agent)
                    except Injected:
                        if step == "escape":
                            raise

            return work

        await s.gather(*(member(i, m) for i, m in enumerate(members)))
        return {"calls": calls}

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
def test_members_share_the_clock(case, tmp_path):
    document = _run(case["name"])
    assert (document["verdict"], document["results"]) == (
        case["verdict"],
        case["results"],
    )
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _read(path) == case["verdict"]


@pytest.mark.parametrize("case", VECTORS["forgeries"], ids=lambda c: c["name"])
def test_forgeries(case, tmp_path):
    document = _edit(copy.deepcopy(_run(case["run"])), case["edits"])
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    error = _refused(lambda: read_record(path), case["name"])
    if "error" in case:
        assert error == case["error"]
    if "control" in case:
        path.write_bytes(json.dumps(_edit(document, case["control"])).encode())
        assert _read(path) == _run(case["run"])["verdict"]


def _lease(name, variant, **changes):
    definition = json.loads((ROOT / f"experiments/domains/{name}.json").read_bytes())
    definition.update(changes)
    plan = Experiment.parse({k: v for k, v in definition.items() if v is not None})
    workload, ops = builtin("lease", variant)
    return asyncio.run(
        run(plan, workload, target="lease", operations=ops, variant=variant)
    )


def test_a_stalled_lease_holder_refunds_twice_without_fencing(tmp_path):
    # Worker 1's refund stalls for 15,000 ms; worker 2 wakes at 12,000 ms,
    # takes the expired lease and refunds; worker 1's refund lands at 15,000.
    broken = _lease("lease-expiry", "broken")
    treated = broken.results[1]
    assert (broken.verdict, treated.outcome, treated.issues, treated.metrics) == (
        "violation",
        "Failed",
        ("check-1", "check-3"),
        {"refunds": 2},
    )
    times = [
        (e.name, e.agent, e.time)
        for e in treated.events
        if e.kind == "commit" and e.name == "issue_refund"
    ]
    assert times == [
        ("issue_refund", "worker-2", 12_000),
        ("issue_refund", "worker-1", 15_000),
    ]
    # The late refund's fact names the call that slept, after worker 2's events.
    slept = next(
        e.seq
        for e in treated.events
        if (e.kind, e.name, e.agent) == ("call", "issue_refund", "worker-1")
    )
    assert [(f.value, f.call) for f in treated.facts] == [(2, slept + 5), (1, slept)]
    assert treated.facts[1].anchor > slept + 5
    fixed = _lease("lease-expiry", "fixed")
    assert (fixed.verdict, fixed.results[1].metrics) == ("passed", {"refunds": 1})
    assert ("fenced", "worker-1", 15_000) in [
        (e.name, e.agent, e.time) for e in fixed.results[1].events
    ]
    for result in (broken, fixed):
        path = tmp_path / "run.json"
        path.write_text(json.dumps(result.document()), encoding="utf-8")
        assert _read(path) == result.verdict


def test_a_stall_inside_the_lease_passes_both():
    # Negative control: a stall that ends before the lease does lets worker 2
    # find the refund posted, so neither variant refunds twice.
    for variant in ("broken", "fixed"):
        result = _lease("lease-short", variant)
        assert (result.verdict, result.results[1].metrics) == (
            "passed",
            {"refunds": 1},
        )


def test_without_domains_the_standby_cannot_wait():
    # Negative control: without domains the members do not share a clock, so
    # the standby's wait is refused rather than run in an order timing chose.
    result = _lease(
        "lease-expiry",
        "broken",
        domains=None,
        faults=[{"kind": "fail", "operation": "status", "agent": "worker-2"}],
    )
    assert [(r.outcome, r.issues) for r in result.results] == [
        ("Infrastructure Error", ("infrastructure",))
    ]


def _plan(**extra):
    return Experiment.parse(_definition(extra))


def _go(plan, workload, **options):
    return asyncio.run(
        run(
            plan,
            workload,
            target="concurrent",
            operations=VECTORS["operations"],
            **options,
        )
    )


async def _answer() -> str:
    return "ok"


@pytest.mark.parametrize("gathered", [False, True])
def test_an_escaping_signal_can_interrupt_a_separate_child_delay(tmp_path, gathered):
    started = asyncio.Event()

    async def notice(_):
        started.set()
        return "continue"

    async def workload(s: Session) -> dict[str, int]:
        try:
            await s.call("a", _answer)
        except Injected:

            async def delayed() -> None:
                await s.call("b", _answer)

            async def child() -> None:
                if gathered:
                    await s.gather(delayed, lambda: s.call("c", _answer))
                else:
                    await delayed()

            s.spawn(child)
            async with asyncio.timeout(5):
                await started.wait()
            raise
        return {"calls": 1}

    plan = Experiment.parse(
        _definition(
            {
                "faults": [
                    {"operation": "a", "kind": "timeout"},
                    {"operation": "b", "kind": "notice"},
                    {"operation": "b", "kind": "delay", "ms": 5},
                    {"operation": "b", "kind": "fail"},
                ]
            }
        ),
        custom=frozenset({"notice"}),
    )
    result = _go(plan, workload, interventions={"notice": notice})
    row = result.results[-1]
    assert row.issues == ("unhandled",)
    assert [e.name for e in row.events] == ["a", "timeout", "b", "notice", "delay"]
    assert row.events[2].gather is gathered
    path = tmp_path / "run.json"
    path.write_bytes(json.dumps(result.document()).encode())
    assert _read(path) == "violation"


def test_a_member_cannot_sleep_beside_a_spawned_task():
    async def workload(s: Session) -> dict[str, int]:
        async def child() -> None:
            await asyncio.sleep(0.05)

        task = s.spawn(child)

        async def member() -> None:
            await s.clock.sleep(1)

        await s.gather(member)
        await task
        return {"calls": 0}

    result = _go(_plan(), workload)
    assert [(r.outcome, r.issues) for r in result.results] == [
        ("Infrastructure Error", ("infrastructure",))
    ]


def test_the_scenario_cannot_sleep_while_a_member_runs():
    async def workload(s: Session) -> dict[str, int]:
        async def member() -> None:
            await s.clock.sleep(5)

        async def scenario_sleeps() -> None:
            await asyncio.sleep(0)

        gathered = asyncio.ensure_future(s.gather(member, scenario_sleeps))
        await asyncio.sleep(0)
        await s.clock.sleep(1)
        await gathered
        return {"calls": 0}

    result = _go(_plan(), workload)
    assert [(r.outcome, r.issues) for r in result.results] == [
        ("Infrastructure Error", ("infrastructure",))
    ]


def test_a_member_that_waits_on_another_holds_time_until_the_deadline():
    # A wait the engine cannot see is a cycle: the member waiting on the event
    # runs as far as the scheduler knows, so the sleeper never wakes, and the
    # real deadline ends the arm instead of a spin.
    async def workload(s: Session) -> dict[str, int]:
        ready = asyncio.Event()

        async def waits() -> None:
            await ready.wait()

        async def sleeps() -> None:
            await s.clock.sleep(100)
            ready.set()

        await s.gather(waits, sleeps)
        return {"calls": 0}

    result = _go(_plan(deadline_ms=300), workload)
    assert [(r.outcome, r.issues) for r in result.results] == [
        ("Aborted", ("deadline",))
    ]


def test_a_stop_while_members_sleep_records_no_later_time():
    async def workload(s: Session) -> dict[str, int]:
        async def stops() -> None:
            await s.call("b", _answer)
            if s.treatment:
                s.stop()

        async def sleeps() -> None:
            await s.clock.sleep(500)
            await s.call("a", _answer)

        await s.gather(sleeps, stops)
        return {"calls": 0}

    plan = _plan(faults=[{"kind": "outage", "domain": "service", "ms": 100}])
    control, treated = _go(plan, workload).results
    assert [(e.name, e.time) for e in control.events if e.kind == "call"] == [
        ("b", 0),
        ("a", 500),
    ]
    assert (treated.outcome, treated.issues) == ("Aborted", ("aborted",))
    # The release at 100 would be recorded only if the clock moved.
    assert [e.kind for e in treated.events] == ["outage", "call"]
    assert all(e.time == 0 for e in treated.events)


def test_a_deferral_that_only_a_sleeper_passes_is_ineffective():
    # R-ATTEMPT-2 (#106): the sleeping member has not finished, so the deferred
    # call lets it go first, but it records only a note before it finishes. A
    # note never counts, so the deferral changed nothing.
    async def workload(s: Session) -> dict[str, int]:
        async def defers() -> None:
            await s.call("a", _answer)

        async def sleeps() -> None:
            await s.clock.sleep(100)
            s.note("woke")

        await s.gather(defers, sleeps)
        return {"calls": 1}

    plan = _plan(faults=[{"operation": "a", "kind": "defer"}])
    control, treated = _go(plan, workload).results
    assert [(e.kind, e.name, e.exposure) for e in treated.events] == [
        ("call", "a", None),
        ("inject", "defer", "ineffective"),
        ("note", "woke", None),
    ]
    assert (treated.outcome, treated.issues) == ("Not Exercised", ("unexposed-1",))

import asyncio
import contextlib
import contextvars
import subprocess
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest
from perturb import (
    Check,
    Experiment,
    Fact,
    Fault,
    HarnessError,
    Injected,
    Receipt,
    Tool,
    attach,
    engine,
    run,
)
from perturb.adapters import _wire, sync
from perturb.adapters.sync import scenario
from perturb.adapters.tools import instrument
from perturb.engine import Port, _Schedule
from perturb.evidence import Tape
from perturb.reporting import read_record, report


def test_attach_runs_synchronous_send_in_worker_with_context():
    marker = contextvars.ContextVar("send-marker")
    seen = []

    class Environment:
        def __init__(self):
            self.count = 0

    class Agent:
        def __init__(self, env):
            self.env = env

    def send(agent, prompt):
        seen.append((threading.get_ident(), marker.get(), prompt))
        agent.env.count += 1

    def build(env, wiring):
        wiring.offer([Tool("unused")])
        return Agent(env)

    async def exercise():
        marker.set("visible")
        loop_thread = threading.get_ident()
        harness = attach(
            build,
            environment=Environment,
            send=sync.send(send),
            name="sync",
        )
        harness.invariant("One send", lambda env: env.count, at_most=1)
        result = await harness.run("hello", faults=(Fault("unused", "timeout"),))
        assert [row.outcome for row in result.run.results] == [
            "Passed",
            "Not Exercised",
        ]
        assert seen and all(thread != loop_thread for thread, _, _ in seen)

    asyncio.run(exercise())
    assert all(value == "visible" and prompt == "hello" for _, value, prompt in seen)


def test_attach_deadline_abandons_a_blocking_send():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    class Environment:
        pass

    class Agent:
        pass

    def build(env, wiring):
        wiring.offer([Tool("unused")])
        return Agent()

    def send(agent, prompt):
        started.set()
        try:
            release.wait(10)
        finally:
            finished.set()

    async def exercise():
        harness = attach(
            build,
            environment=Environment,
            send=sync.send(send),
            name="sync",
            deadline_ms=100,
        )
        harness.invariant("Nothing changed", lambda env: True)
        try:
            result = await asyncio.wait_for(
                harness.run("hello", faults=(Fault("unused", "timeout"),)), timeout=2
            )
            assert started.is_set() and not finished.is_set()
            assert result.run.results[0].outcome == "Aborted"
            assert result.run.results[0].issues == ("deadline",)
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 2)

    asyncio.run(exercise())


def test_attach_sync_send_observes_injection_and_effect():
    class Environment:
        def __init__(self):
            self.writes = 0

    class Agent:
        def __init__(self, tool):
            self.tool = tool

    def build(env, wiring):
        wiring.offer([Tool("write")])

        async def write():
            if wiring.discovering:
                return

            async def action():
                from perturb import Receipt

                env.writes += 1
                return Receipt(None, committed=True)

            await wiring.session.write("write", action)

        return Agent(write)

    def send(agent, prompt):
        try:
            asyncio.run_coroutine_threadsafe(agent.tool(), loop).result(timeout=2)
        except Injected:
            pass

    async def exercise():
        nonlocal loop
        loop = asyncio.get_running_loop()
        harness = attach(
            build,
            environment=Environment,
            send=sync.send(send),
            commits={"write": lambda env: env.writes},
        )
        harness.invariant("One write", lambda env: env.writes, at_most=1)
        result = await harness.run("write", faults=(Fault("write", "response_loss"),))
        assert [row.outcome for row in result.run.results] == ["Passed", "Passed"]
        events = result.run.results[1].events
        assert any(e.kind == "commit" and e.name == "write" for e in events)
        assert any(e.kind == "inject" and e.name == "response_loss" for e in events)
        assert result.run.results[1].metrics["one-write"] == 1

    loop = None
    asyncio.run(exercise())


class World:
    def __init__(self):
        self.writes = 0


class Handler:
    def __init__(self, env):
        self.env = env


def attached(send, **options):
    def build(env, wiring):
        wiring.offer([Tool("unused")])
        return Handler(env)

    harness = attach(build, environment=World, send=send, **options)
    harness.invariant("One write", lambda env: env.writes, at_most=1)
    return harness


def rows(harness):
    result = asyncio.run(harness.run("hello", faults=(Fault("unused", "timeout"),)))
    return result.run.results


def test_attach_calls_an_unwrapped_send_on_the_loop():
    threads = []

    async def work(agent):
        threads.append(threading.get_ident())
        agent.env.writes += 1

    def send(agent, prompt):
        threads.append(threading.get_ident())
        # Needs the running loop, which a worker thread does not have.
        return asyncio.get_running_loop().create_task(work(agent))

    results = rows(attached(send))
    assert [row.outcome for row in results] == ["Passed", "Not Exercised"]
    assert [row.metrics["one-write"] for row in results] == [1, 1]
    assert threads == [threading.get_ident()] * 4


def test_attach_accepts_a_generator_based_coroutine():
    @types.coroutine
    def send(agent, prompt):
        agent.env.writes += 1
        yield

    row = rows(attached(send))[0]
    assert row.outcome == "Passed"
    assert row.metrics["one-write"] == 1


def generator(agent, prompt):
    agent.env.writes += 1
    yield


async def async_generator(agent, prompt):
    agent.env.writes += 1
    yield


async def coroutine(agent, prompt):
    agent.env.writes += 1


@pytest.mark.parametrize(
    ("lazy", "how"),
    [
        (generator, "plain"),
        (async_generator, "plain"),
        (generator, "wrapped"),
        (async_generator, "wrapped"),
        (coroutine, "wrapped"),
        (generator, "async"),
        (async_generator, "async"),
        (coroutine, "async"),
    ],
)
def test_a_send_that_never_ran_the_request_does_not_pass(lazy, how):
    def send(agent, prompt):
        return lazy(agent, prompt)

    async def asynchronous(agent, prompt):
        return lazy(agent, prompt)

    chosen = {"plain": send, "wrapped": sync.send(send), "async": asynchronous}
    # Without the rule that the request gets an answer, the invariants of a
    # request that never ran are all satisfied.
    row = rows(attached(chosen[how], answers=False))[0]
    assert row.outcome == "Infrastructure Error"
    assert isinstance(row.error, HarnessError)
    assert ("never ran" if how == "async" else "sync.send") in str(row.error)


@pytest.mark.parametrize("answer", [None, "Done."])
@pytest.mark.parametrize("answers", [False, True])
def test_a_synchronous_send_must_opt_in(answer, answers):
    def send(agent, prompt):
        agent.env.writes += 1
        return answer

    row = rows(attached(send, answers=answers))[0]
    assert row.outcome == "Infrastructure Error"
    assert isinstance(row.error, HarnessError)
    assert "sync.send" in str(row.error)
    row = rows(attached(sync.send(send), answers=answers))[0]
    assert row.outcome == "Passed"
    assert row.metrics["one-write"] == 1


@pytest.mark.parametrize("wrapper", [scenario, sync.send])
def test_the_wrappers_refuse_functions_that_are_not_synchronous(wrapper):
    class Lazy:
        async def __call__(self, *args):
            pass

    class Streaming:
        def __call__(self, *args):
            yield

    accepted = []
    for fn in (generator, async_generator, coroutine, Lazy(), Streaming(), None):
        try:
            wrapper(fn)
        except TypeError as error:
            assert "synchronous" in str(error)
        else:
            accepted.append(fn)
    assert accepted == []


@pytest.mark.parametrize("lazy", [generator, async_generator])
def test_scenario_refuses_a_function_returning_a_generator(lazy):
    plan = Experiment(
        "lazy",
        "lazy",
        "A scenario that never ran does not pass.",
        (Fault("unused", "timeout"),),
        (Check("min", "done", 1),),
    )
    work = scenario(lambda session: lazy(None, ""))
    result = asyncio.run(run(plan, work, target="lazy", operations={"unused": "call"}))
    row = result.results[0]
    assert row.outcome == "Infrastructure Error"
    assert "synchronous function" in str(row.error)


@pytest.mark.parametrize("way", ["scenario", "send"])
def test_abandoned_workers_do_not_hold_up_later_arms_or_the_loops_end(way):
    release = threading.Event()
    started, finished = [], []

    def block(*args):
        started.append(threading.current_thread())
        release.wait(10)
        finished.append(True)
        return {"done": 1}

    async def exercise():
        # The loop's shared executor has one thread, and it is busy.
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(1))
        gate = threading.Event()
        held = loop.run_in_executor(None, gate.wait, 10)
        faults = (Fault("unused", "fail"),)
        try:
            if way == "send":
                harness = attached(sync.send(block), deadline_ms=200, trials=2)
                return (await harness.run("hello", faults=faults)).run
            plan = Experiment(
                "abandoned",
                "abandoned",
                "Every arm starts.",
                faults,
                (Check("min", "done", 1),),
                deadline_ms=200,
                trials=2,
            )
            operations = {"unused": "call"}
            return await run(
                plan, scenario(block), target="abandoned", operations=operations
            )
        finally:
            gate.set()
            await held

    try:
        result = asyncio.run(exercise())
        assert not finished
        assert {row.outcome for row in result.results} == {"Aborted"}
        assert len(set(started)) == len(started)
        assert len(started) == sum(
            row.issues == ("deadline",) for row in result.results
        )
        assert started
    finally:
        release.set()
    for thread in started:
        thread.join(5)
    assert len(finished) == len(started)


ABANDON = """
import asyncio, sys, threading
from perturb.adapters import sync

started = threading.Event()

def block(*args):
    started.set()
    threading.Event().wait()

async def main():
    way = sys.argv[1]
    arm = getattr(sync, way)(block)(*[None] * (2 if way == "send" else 1))
    task = asyncio.ensure_future(arm)
    while not started.is_set():
        await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.wait([task])
    print("cancelled", task.cancelled())

asyncio.run(main())
"""


@pytest.mark.parametrize("way", ["scenario", "send"])
def test_an_abandoned_worker_does_not_keep_the_process_alive(way):
    try:
        done = subprocess.run(
            [sys.executable, "-c", ABANDON, way],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except subprocess.TimeoutExpired:
        done = None
    assert done is not None, "The abandoned worker kept the process alive"
    assert (done.returncode, done.stdout.strip()) == (0, "cancelled True"), done.stderr


def test_scenario_runs_in_a_worker_with_a_copy_of_the_context():
    marker = contextvars.ContextVar("marker")
    threads = []
    seen = []
    effects = []

    def plain(session):
        threads.append(threading.get_ident())
        seen.append(marker.get())

        async def action():
            effects.append("called")

        try:
            asyncio.run_coroutine_threadsafe(session.call("ping", action), loop).result(
                timeout=2
            )
        except Injected:
            pass
        return {"done": 1}

    async def exercise():
        nonlocal loop
        loop = asyncio.get_running_loop()
        marker.set("arm")
        loop_thread = threading.get_ident()
        plan = Experiment(
            "sync",
            "sync",
            "A result is measured.",
            (Fault("ping", "timeout"),),
            (Check("min", "done", 1),),
        )
        result = await run(
            plan, scenario(plain), target="sync", operations={"ping": "call"}
        )
        assert all(row.outcome == "Passed" for row in result.results)
        assert threads and all(thread != loop_thread for thread in threads)
        assert any(e.kind == "inject" for e in result.results[1].events)

    loop = None
    asyncio.run(exercise())
    assert seen == ["arm", "arm"]
    assert effects == ["called"]


def test_scenario_refuses_async_and_non_callable_inputs():
    async def asynchronous(session):
        return {}

    with pytest.raises(TypeError, match="synchronous"):
        scenario(asynchronous)
    with pytest.raises(TypeError, match="synchronous"):
        scenario(None)


def test_scenario_refuses_a_function_returning_an_awaitable():
    async def asynchronous():
        return {"done": 1}

    def plain(session):
        return asynchronous()

    with pytest.raises(TypeError, match="synchronous"):
        asyncio.run(scenario(plain)(None))


def test_deadline_abandons_a_blocked_scenario_without_passing():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    effects = []
    errors = []

    def blocked(session):
        started.set()
        release.wait(10)

        async def action():
            effects.append("called")

        try:
            asyncio.run_coroutine_threadsafe(
                session.call("unused", action), loop
            ).result(timeout=2)
        except Exception as error:
            errors.append(error)
        finally:
            finished.set()
        return {"done": 1}

    async def exercise():
        nonlocal loop
        loop = asyncio.get_running_loop()
        plan = Experiment(
            "sync-deadline",
            "sync",
            "A blocked scenario must not pass.",
            (Fault("unused", "timeout"),),
            (Check("min", "done", 1),),
            deadline_ms=100,
        )
        try:
            result = await asyncio.wait_for(
                run(
                    plan,
                    scenario(blocked),
                    target="sync",
                    operations={"unused": "call"},
                ),
                timeout=2,
            )
            assert started.is_set()
            assert all(row.outcome == "Aborted" for row in result.results)
            assert all(row.issues == ("deadline",) for row in result.results)
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 2)
        assert not effects
        assert len(errors) == 1
        assert "Session ended" in str(errors[0])

    loop = None
    asyncio.run(exercise())


def joined(work, deadline_ms):
    """The control of a scenario that joins a worker thread on the event loop.
    The join is bounded, so a worker that is never told fails the test instead
    of hanging it."""
    plan = Experiment(
        "joined",
        "joined",
        "A worker that the loop joins cannot use the loop.",
        (Fault("spare", "timeout"),),
        (Check("min", "done", 1),),
        deadline_ms=deadline_ms,
    )
    operations = {"echo": "call", "spare": "call"}
    result = asyncio.run(run(plan, work, target="joined", operations=operations))
    return result.results[0]


@pytest.mark.parametrize("where", ["submitted", "accepted", "report"])
def test_a_loop_blocked_by_its_worker_is_a_defect_at_the_deadline(where, monkeypatch):
    monkeypatch.setattr(_wire, "_GRACE", 0.2)
    ran, raised, ended = [], [], []
    begun, blocking = threading.Event(), threading.Event()

    def echo(text: str) -> str:
        begun.set()
        blocking.wait(5)
        ran.append(text)
        return text

    async def work(session):
        bridge = _wire._Bridge(Port(session))
        (tool,) = instrument(session, [echo])

        def agent():
            # A pool keeps whatever its worker raises, so nobody sees it.
            try:
                if where == "report":
                    bridge.report(lambda: ran.append("report"))
                else:
                    tool("hello")
            except BaseException as error:
                raised.append(error)

        worker = threading.Thread(target=agent, daemon=True)
        worker.start()
        if where == "accepted":
            assert await asyncio.to_thread(begun.wait, 5)
        blocking.set()
        worker.join(6)
        ended.append(not worker.is_alive())
        # What the worker had asked for must not run now that it has given up.
        await asyncio.sleep(0.2)
        return {"done": 1}

    row = joined(work, 500)
    assert ended == [True], "The worker waited for the loop that waited for it"
    assert [type(error) for error in raised] == [asyncio.CancelledError]
    assert (row.outcome, row.issues) == ("Infrastructure Error", ("infrastructure",))
    assert "event loop was blocked" in str(row.error)
    assert row.error is raised[0].__cause__
    accepted = where == "accepted"
    assert ran == (["hello"] if accepted else [])
    assert [e.kind for e in row.events] == (["call"] if accepted else [])


def test_def_tools_a_pool_maps_from_the_loop_are_a_defect_at_the_deadline(
    monkeypatch,
):
    monkeypatch.setattr(_wire, "_GRACE", 0.2)
    raised = []

    def echo(text: str) -> str:
        return text

    async def work(session):
        (tool,) = instrument(session, [echo])
        # A tool node that maps its def tool calls over a pool and waits for
        # them on the loop's thread, as LangGraph's does. The wait is bounded,
        # so a loop nobody unblocks fails the test instead of hanging it.
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            list(pool.map(tool, ["hello", "again"], timeout=5))
        except BaseException as error:
            raised.append(error)
        finally:
            pool.shutdown(wait=False)
        return {"done": 1}

    started = time.monotonic()
    row = joined(work, 500)
    assert time.monotonic() - started < 5
    assert [type(error) for error in raised] == [asyncio.CancelledError]
    assert (row.outcome, row.issues) == ("Infrastructure Error", ("infrastructure",))
    assert "event loop was blocked" in str(row.error)
    assert row.events == ()


@pytest.mark.parametrize("busy", ["loop", "tool"])
def test_a_long_wait_before_the_deadline_is_no_defect(busy, monkeypatch):
    monkeypatch.setattr(_wire, "_GRACE", 0.1)
    begun = threading.Event()

    def echo(text: str) -> str:
        begun.set()
        if busy == "tool":
            time.sleep(1.5)
        return text

    async def work(session):
        (tool,) = instrument(session, [echo])
        call = asyncio.create_task(asyncio.to_thread(tool, "hello"))
        assert await asyncio.to_thread(begun.wait, 5)
        if busy == "loop":
            # Longer than two looks at the loop, so one question goes unanswered.
            time.sleep(2.5)  # noqa: ASYNC251
        assert await call == "hello"
        return {"done": 1}

    row = joined(work, 20000)
    assert row.outcome == "Passed", row.error


def test_a_report_to_a_blocked_loop_is_dropped_once_the_arm_ended(monkeypatch):
    monkeypatch.setattr(_wire, "_GRACE", 0.1)
    bridges, answers = [], []

    async def work(session):
        bridges.append(_wire._Bridge(Port(session)))
        return {"done": 1}

    async def exercise():
        plan = Experiment(
            "ended",
            "ended",
            "A body closed after its arm says nothing.",
            (Fault("spare", "timeout"),),
            (Check("min", "done", 1),),
            deadline_ms=300,
        )
        result = await run(plan, work, target="ended", operations={"spare": "call"})
        assert result.results[0].outcome == "Passed"

        def close():
            try:
                answers.append(bridges[0].report(lambda: "ran"))
            except BaseException as error:
                answers.append(error)

        worker = threading.Thread(target=close, daemon=True)
        worker.start()
        worker.join(5)

    asyncio.run(exercise())
    assert answers == [None]


def test_a_loop_that_answers_after_the_deadline_is_not_blocked(monkeypatch):
    monkeypatch.setattr(_wire, "_GRACE", 0.5)

    async def exercise():
        pulse = _wire._Pulse(asyncio.get_running_loop(), time.monotonic() - 1)

        def watch():
            until = time.monotonic() + 1.2
            while time.monotonic() < until:
                if pulse.blocked():
                    return True
                time.sleep(pulse.timeout())
            return False

        return await asyncio.to_thread(watch)

    assert asyncio.run(exercise()) is False, "A loop that runs was called blocked"


def _ledger_plan(**fields):
    return Experiment.parse(
        {
            "apiVersion": "perturb.dev/v3",
            "sampling": "scripted",
            "name": "ledger",
            "target": "ledger",
            "hypothesis": "Each step of the record is recorded whole.",
            "trials": 1,
            "seed": 1,
            "faults": [{"kind": "delay", "operation": "pay", "ms": 1}],
            "checks": [{"kind": "max", "metric": "wrong", "limit": 0}],
            **fields,
        }
    )


def _ledger_run(plan, work, **options):
    return asyncio.run(
        run(plan, work, target="ledger", operations={"pay": "write"}, **options)
    )


class _Rival:
    """A thread that reports to ``session`` in the middle of a step. ``start``
    returns once the report has ended or waits for the ledger, whichever the
    engine makes it do, so no test depends on how fast the thread runs."""

    def __init__(self, session, report):
        self._ledger, self._report = session._ledger, report
        self._settled = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        session._ledger = self

    def _run(self):
        try:
            self._report()
        finally:
            self._settled.set()

    def start(self):
        self._thread.start()
        assert self._settled.wait(10), "The rival neither reported nor waited"

    def join(self):
        self._thread.join(10)
        assert not self._thread.is_alive(), "The rival never ended"

    def __enter__(self):
        acquire = getattr(self._ledger, "acquire", None)
        if threading.current_thread() is not self._thread or acquire is None:
            self._ledger.__enter__()
        elif not acquire(blocking=False):
            self._settled.set()
            assert acquire(timeout=10), "The ledger was never released"

    def __exit__(self, *error):
        self._ledger.__exit__(*error)


@pytest.mark.parametrize(
    ("step", "fault", "expected"),
    [
        (
            "marked",
            {"kind": "outage", "domain": "d", "after": "go", "ms": 5},
            ["mark", "outage"],
        ),
        (
            "entering",
            {"kind": "outage", "domain": "d", "start": 2, "ms": 5},
            ["outage", "call", "inject"],
        ),
        (
            "due",
            {"kind": "delay", "operation": "pay", "invocation": 2, "ms": 5},
            ["call", "inject"],
        ),
        (
            "lost",
            {"kind": "response_loss", "operation": "pay", "invocation": 2},
            ["commit", "inject"],
        ),
    ],
)
def test_a_note_from_another_thread_never_splits_a_recorded_step(
    monkeypatch, tmp_path, step, fault, expected
):
    real = getattr(_Schedule, step)
    armed, rivals = [], []

    def paused(schedule, *args):
        made = real(schedule, *args)
        if armed:
            rivals.append(armed.pop())
            rivals[0].start()
        return made

    monkeypatch.setattr(_Schedule, step, paused)

    async def work(session):
        async def pay():
            return Receipt("paid", True)

        await session.write("pay", pay)
        if session.treatment:
            armed.append(_Rival(session, lambda: session.note("rival")))
        session.mark("go")
        with contextlib.suppress(Injected):
            await session.write("pay", pay)
        for rival in rivals:
            await asyncio.to_thread(rival.join)
        return {"wrong": 0}

    result = _ledger_run(_ledger_plan(faults=[fault], domains={"d": ["pay"]}), work)
    row = result.results[-1]
    kinds = [e.kind for e in row.events]
    assert row.outcome == "Passed" and rivals, (row.outcome, row.issues, row.error)
    # The note may come before or after the step, as the threads happen to run.
    steps = [kinds[i : i + len(expected)] for i in range(len(kinds))]
    assert "note" in kinds and expected in steps, kinds
    report(result, tmp_path / "record")
    read_record(tmp_path / "record" / "run.json")


@pytest.mark.parametrize("name", ["mark", "note", "observe"])
def test_a_report_that_the_end_of_the_arm_overtakes_is_a_defect(name):
    """The host's stop callback holds the worker's report between its check and
    its record until the arm has ended."""
    paused, release = threading.Event(), threading.Event()
    workers, errors = [], []

    def stop():
        if threading.current_thread() in workers:
            paused.set()
            release.wait(5)
        elif paused.is_set() and returned:
            # The arm's last check, after it closed: let the report go on.
            release.set()
            workers[0].join(5)
        return False

    returned = []

    async def work(session):
        def late():
            try:
                getattr(session, name)(Fact("seal") if name == "observe" else "late")
            except RuntimeError as error:
                errors.append(str(error))

        workers.append(threading.Thread(target=late))
        workers[0].start()
        assert await asyncio.to_thread(paused.wait, 5)
        returned.append(True)
        return {"wrong": 0}

    plan = _ledger_plan(facts=[{"role": "seal", "seal": True}])
    row = _ledger_run(plan, work, stop=stop).results[0]
    assert row.outcome == "Infrastructure Error", (row.outcome, errors)
    assert errors and "Session ended" in errors[0], errors
    assert not row.events and not row.facts


def test_two_threads_cannot_both_report_a_seal(monkeypatch):
    real = engine.admit
    armed, rivals, refused = [], [], []

    def admit(*args):
        real(*args)
        if armed:
            rivals.append(armed.pop())
            rivals[0].start()

    monkeypatch.setattr(engine, "admit", admit)

    async def work(session):
        def second():
            try:
                session.observe(Fact("seal"))
            except ValueError as error:
                refused.append(str(error))

        armed.append(_Rival(session, second))
        session.observe(Fact("seal"))
        await asyncio.to_thread(rivals[0].join)
        return {"wrong": 0}

    plan = _ledger_plan(facts=[{"role": "seal", "seal": True}])
    row = _ledger_run(plan, work).results[0]
    assert refused == ["The seal 'seal' was already reported"], refused
    assert row.outcome == "Infrastructure Error", row.outcome


def test_a_tape_validator_can_wait_for_a_thread_that_records():
    async def work(session):
        joined = []

        def validate(fact):
            rival = threading.Thread(target=session.note, args=("rival",))
            rival.start()
            rival.join(5)
            joined.append(not rival.is_alive())

        Tape(session, validate).add(Fact("seal"))
        assert joined == [True], "The validator ran under the ledger"
        return {"wrong": 0}

    row = _ledger_run(_ledger_plan(), work).results[0]
    assert row.outcome == "Passed", row.error


def test_a_stop_from_a_worker_cancels_children_on_the_loop():
    cancelled = []

    class Watched(asyncio.Task):
        def cancel(self, msg=None):
            cancelled.append(threading.get_ident())
            return super().cancel(msg)

    async def work(session):
        session.spawn(asyncio.Event().wait)
        await asyncio.sleep(0)
        await asyncio.to_thread(session.stop)
        return {"wrong": 0}

    async def exercise():
        asyncio.get_running_loop().set_task_factory(
            lambda loop, coro, **options: Watched(coro, loop=loop, **options)
        )
        return await run(
            _ledger_plan(), work, target="ledger", operations={"pay": "write"}
        )

    (row,) = asyncio.run(exercise()).results
    assert row.outcome == "Aborted", row.error
    # Cancelling a task from another thread is not safe.
    assert cancelled and set(cancelled) == {threading.get_ident()}, (
        "A task was cancelled off its loop"
    )

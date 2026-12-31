import asyncio
import contextvars
import threading

import pytest
from perturb import Check, Experiment, Fault, Injected, run
from perturb.adapters.sync import scenario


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
        release.wait()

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

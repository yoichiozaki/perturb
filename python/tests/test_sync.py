import asyncio
import contextvars
import threading

import pytest
from perturb import Check, Experiment, Fault, Injected, Tool, attach, run
from perturb.adapters.sync import scenario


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
            send=send,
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
            release.wait()
        finally:
            finished.set()

    async def exercise():
        harness = attach(
            build, environment=Environment, send=send, name="sync", deadline_ms=100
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
            send=send,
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


def test_attach_awaits_a_coroutine_returned_by_a_plain_send():
    marker = []

    class Environment:
        pass

    class Agent:
        async def send(self):
            marker.append("called")

    def build(env, wiring):
        wiring.offer([Tool("unused")])
        return Agent()

    async def exercise():
        harness = attach(
            build, environment=Environment, send=lambda agent, _: agent.send()
        )
        harness.invariant("Sent", lambda env: True)
        result = await harness.run("hello", faults=(Fault("unused", "timeout"),))
        assert result.run.results[0].outcome == "Passed"

    asyncio.run(exercise())
    assert marker == ["called", "called"]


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

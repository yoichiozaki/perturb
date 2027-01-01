import asyncio
import contextlib
import contextvars
import inspect
import sqlite3
import threading

import http_double as http
import pytest
from contract import contract
from perturb import Check, Experiment, Fault, Injected, Tool, Unchanged, attach, run
from perturb.adapters import sync
from perturb.adapters._wire import _Bridge
from perturb.adapters.tools import instrument, wire_tools
from perturb.adapters.transport import wire_model
from perturb.engine import _ARM, Port
from perturb.model import V3, VERSION

OPERATIONS = {"lookup": "read", "pay": "write", "notify": "call"}


def execute(faults, scenario):
    plan = Experiment(
        "tools",
        "tools",
        "Tools are observed.",
        faults,
        (Check("min", "done", 1),),
        deadline_ms=5000,
    )
    return asyncio.run(run(plan, scenario, target="tools", operations=OPERATIONS))


def toolbox(ledger):
    async def lookup(order_id: str, detail: bool = False) -> dict[str, object]:
        """Look up an order."""
        return {"order_id": order_id, "status": "paid" if ledger else "open"}

    async def pay(order_id: str, amount: int) -> str:
        """Pay an order."""
        ledger.append(order_id)
        return f"receipt-{len(ledger)}"

    async def notify(text: str) -> str:
        """Notify the customer."""
        return "sent"

    return [lookup, pay, notify]


def test_wrapped_tools_keep_their_metadata_and_observe_each_call():
    seen = []

    async def scenario(session):
        ledger: list[str] = []
        originals = toolbox(ledger)
        lookup, pay, notify = instrument(
            session,
            originals,
            commits={"pay": lambda: len(ledger)},
            fixtures={"lookup": lambda label, args: {**args, "status": label}},
        )
        for original, wrapped in zip(originals, (lookup, pay, notify), strict=True):
            assert wrapped.__name__ == original.__name__
            assert wrapped.__doc__ == original.__doc__
            assert inspect.signature(wrapped) == inspect.signature(original)
            assert inspect.iscoroutinefunction(wrapped)
        seen.append(await lookup("order-1"))
        try:
            seen.append(await pay("order-1", amount=5))
        except Injected as error:
            seen.append(error.kind)
        seen.append(await notify(text="done"))
        return {"done": len(ledger)}

    result = execute(
        (
            Fault("lookup", "replace", value="stale"),
            Fault("pay", "response_loss"),
        ),
        scenario,
    )
    assert result.passed
    # The fixture receives every argument, defaults included.
    assert seen == [
        {"order_id": "order-1", "status": "open"},
        "receipt-1",
        "sent",
        {"order_id": "order-1", "detail": False, "status": "stale"},
        "response_loss",
        "sent",
    ]
    kinds = [(e.kind, e.name) for e in result.results[1].events]
    assert ("commit", "pay") in kinds and ("inject", "response_loss") in kinds


def refused(operations, scenario):
    # A definition needs a fault; the spare operation carries it.
    plan = Experiment(
        "tools",
        "tools",
        "Refused.",
        (Fault("spare", "timeout"),),
        (Check("min", "done", 1),),
        deadline_ms=5000,
    )
    return asyncio.run(
        run(plan, scenario, target="tools", operations={**operations, "spare": "call"})
    ).results[0]


@pytest.mark.parametrize(
    ("operations", "commits", "fixtures", "problem"),
    [
        ({"pay": "write"}, {}, {}, "commit probe for pay"),
        ({"lookup": "read"}, {}, {"pay": None}, "'pay' is not registered"),
        ({"notify": "call"}, {}, {"notify": None}, "'notify' is a call"),
        ({"lookup": "read"}, {}, {}, "Register tool 'notify'"),
    ],
)
def test_instrument_refuses_what_it_cannot_observe(
    operations, commits, fixtures, problem
):
    async def notify(text: str) -> str:
        return text

    async def pay(text: str) -> str:
        return text

    async def scenario(session):
        target_tools = [pay] if "pay" in operations else [notify]
        instrument(session, target_tools, commits=commits, fixtures=fixtures)
        return {"done": 1}

    row = refused(operations, scenario)
    assert row.outcome == "Infrastructure Error"
    assert problem in str(row.error)


def test_raising_fixtures_fail_closed():
    def broken(label, arguments):
        raise LookupError(label)

    async def scenario(session):
        (lookup,) = instrument(
            session,
            toolbox([])[:1],
            commits={"pay": lambda: 0},
            fixtures={"lookup": broken},
        )
        try:
            await lookup("order-1")
        except LookupError:
            pass
        return {"done": 1}

    rows = execute((Fault("lookup", "replace", value="stale"),), scenario).results
    assert [(r.arm, r.outcome) for r in rows] == [
        ("control", "Passed"),
        ("treatment", "Infrastructure Error"),
    ]


@pytest.mark.parametrize("kind", ["fail", "timeout"])
@pytest.mark.parametrize("with_fixture", [False, True])
def test_a_bad_argument_is_observed_with_and_without_a_fixture(kind, with_fixture):
    observed = []
    fixture_calls = []

    async def status(order_id: str) -> str:
        return order_id

    async def scenario(session):
        fixtures = {"status": lambda label, args: fixture_calls.append(args)}
        (wrapped,) = instrument(
            session, [status], fixtures=fixtures if with_fixture else None
        )
        try:
            await wrapped(wrong=1)
        except (TypeError, Injected) as error:
            observed.append(error)
        return {"done": 1}

    plan = Experiment(
        "tools",
        "tools",
        "Observe a bad call.",
        (Fault("status", kind),),
        (Check("min", "done", 1),),
    )
    rows = asyncio.run(
        run(plan, scenario, target="tools", operations={"status": "read"})
    ).results
    assert [row.outcome for row in rows] == ["Passed", "Passed"]
    assert isinstance(observed[0], TypeError)
    with pytest.raises(TypeError) as direct:
        status(wrong=1)
    assert str(observed[0]) == str(direct.value)
    assert isinstance(observed[1], Injected) and observed[1].kind == kind
    assert [[(event.kind, event.name) for event in row.events] for row in rows] == [
        [("call", "status")],
        [("call", "status"), ("inject", kind)],
    ]
    assert fixture_calls == []


def test_a_bad_argument_on_replacement_raises_the_tool_error():
    observed = []
    fixture_calls = []

    async def status(order_id: str) -> str:
        return order_id

    async def scenario(session):
        (wrapped,) = instrument(
            session,
            [status],
            fixtures={"status": lambda label, args: fixture_calls.append(args)},
        )
        try:
            await wrapped(wrong=1)
        except TypeError as error:
            observed.append(str(error))
        return {"done": 1}

    plan = Experiment(
        "tools",
        "tools",
        "Observe a bad replacement.",
        (Fault("status", "replace", value="stale"),),
        (Check("min", "done", 1),),
    )
    rows = asyncio.run(
        run(plan, scenario, target="tools", operations={"status": "read"})
    ).results
    assert [row.outcome for row in rows] == ["Passed", "Passed"]
    assert len(observed) == 2 and observed[0] == observed[1]
    assert [[(event.kind, event.name) for event in row.events] for row in rows] == [
        [("call", "status")],
        [("call", "status"), ("inject", "replace")],
    ]
    assert fixture_calls == []


class Gateway(Exception):
    """The payment gateway answered 502."""


@pytest.mark.parametrize(
    ("mode", "effect"),
    [("after", "commit"), ("before", None), ("down", "unknown")],
)
def test_a_tool_that_raises_keeps_what_it_did(mode, effect):
    # The gateway posts and then raises, raises before posting, or posts and
    # takes the ledger down with it, so the second probe cannot read it.
    async def scenario(session):
        ledger: list[str] = []

        async def pay(order_id: str) -> str:
            """Pay an order."""
            if mode != "before":
                ledger.append(order_id)
            raise Gateway("502")

        def probe() -> int:
            if mode == "down" and ledger:
                raise ConnectionError("the ledger is down")
            return len(ledger)

        (wrapped,) = instrument(session, [pay], commits={"pay": probe})
        try:
            await wrapped("order-1")
        except Gateway:
            return {"done": 1, "lost": 0}
        except Injected:
            return {"done": 1, "lost": 1}
        return {"done": 0, "lost": 0}

    def outcome(version):
        plan = Experiment(
            "tools",
            "tools",
            "A failed payment keeps its commit.",
            (Fault("pay", "response_loss"),),
            (Check("min", "done", 1),),
            **contract(version),
        )
        rows = asyncio.run(
            run(plan, scenario, target="tools", operations={"pay": "write"})
        ).results
        return [
            (r.outcome, r.metrics["lost"], [(e.kind, e.name) for e in r.events])
            for r in rows
        ]

    events = [("call", "pay")] + ([(effect, "pay")] if effect else [])
    # After a commit the loss applies and replaces the gateway's error.
    treatment = (
        ("Passed", 1, [*events, ("inject", "response_loss")])
        if effect == "commit"
        else ("Not Exercised", 0, events)
    )
    assert outcome(V3) == [("Passed", 0, events), treatment]
    # Negative control: v1 cannot say what a failed write did, so the call only
    # raises; no commit is recorded and the loss never applies.
    assert outcome(VERSION) == [
        ("Passed", 0, [("call", "pay")]),
        ("Not Exercised", 0, [("call", "pay")]),
    ]


def blocking_toolbox(ledger, threads=None):
    def lookup(order_id: str, detail: bool = False) -> dict[str, object]:
        """Look up an order."""
        return {"order_id": order_id, "status": "paid" if ledger else "open"}

    def pay(order_id: str, amount: int) -> str:
        """Pay an order."""
        if threads is not None:
            threads.append(threading.get_ident())
        ledger.append(order_id)
        return f"receipt-{len(ledger)}"

    def notify(text: str) -> str:
        """Notify the customer."""
        return "sent"

    return [lookup, pay, notify]


@pytest.mark.parametrize(
    "faults",
    [
        (Fault("lookup", "replace", value="stale"), Fault("pay", "response_loss")),
        (Fault("pay", "timeout"), Fault("notify", "delay", ms=1)),
    ],
)
def test_def_tools_record_what_async_tools_record(faults):
    ledgers = []

    def wired(session, make):
        ledger = []
        ledgers.append(ledger)
        return ledger, instrument(
            session,
            make(ledger),
            commits={"pay": lambda: len(ledger)},
            fixtures={"lookup": lambda label, args: {**args, "status": label}},
        )

    async def asynchronous(session):
        _, (lookup, pay, notify) = wired(session, toolbox)
        seen.append(await lookup("order-1"))
        try:
            seen.append(await pay("order-1", amount=5))
        except Injected as error:
            seen.append(error.kind)
        seen.append(await notify(text="done"))
        return {"done": 1}

    def synchronous(session):
        _, (lookup, pay, notify) = wired(session, blocking_toolbox)
        seen.append(lookup("order-1"))
        try:
            seen.append(pay("order-1", amount=5))
        except Injected as error:
            seen.append(error.kind)
        seen.append(notify(text="done"))
        return {"done": 1}

    seen = []
    expected = execute(faults, asynchronous)
    answers, seen = seen, []
    actual = execute(faults, sync.scenario(synchronous))
    assert expected.passed and seen == answers
    assert ledgers[2:] == ledgers[:2]
    assert [(r.outcome, r.metrics, r.events) for r in actual.results] == [
        (r.outcome, r.metrics, r.events) for r in expected.results
    ]


def test_a_def_wrapper_keeps_its_metadata_thread_and_context():
    marker = contextvars.ContextVar("marker", default="unset")
    seen = []

    def notify(text: str, *, loud: bool = False) -> str:
        """Notify the customer."""
        seen.append((threading.get_ident(), marker.get()))
        marker.set("tool")
        return text

    def scenario(session):
        (wrapped,) = instrument(session, [notify])
        assert wrapped.__name__ == "notify" and wrapped.__doc__ == notify.__doc__
        assert inspect.signature(wrapped) == inspect.signature(notify)
        assert not inspect.iscoroutinefunction(wrapped)
        marker.set("agent")
        assert wrapped("hello") == "hello"
        assert seen[-1] == (threading.get_ident(), "agent")
        assert marker.get() == "tool"
        return {"done": 1}

    row = refused({"notify": "call"}, sync.scenario(scenario))
    assert row.outcome == "Passed", row.error
    assert len(seen) == 2


@pytest.mark.parametrize("where", ["loop", "nested", "lazy"])
def test_a_def_tool_that_cannot_be_observed_ends_the_arm(where):
    ran = []

    def inner(text: str) -> str:
        ran.append(text)
        return text

    def outer(text: str) -> object:
        if where == "nested":
            return tools[0](text)
        return (ran.append(c) for c in text)

    def agent():
        # A framework that turns every tool error into an answer.
        try:
            tools[0 if where == "loop" else 1]("hello")
        except Exception as error:
            errors.append(str(error))

    async def scenario(session):
        tools[:] = instrument(session, [inner, outer])
        if where == "loop":
            agent()
        else:
            await asyncio.to_thread(agent)
        return {"done": 1}

    tools, errors = [], []
    # A call that waited on the loop's own thread would never end, nor would the
    # deadline, which needs that loop: only another thread can see it hang.
    rows = []
    operations = {"inner": "call", "outer": "call"}
    arm = threading.Thread(
        target=lambda: rows.append(refused(operations, scenario)), daemon=True
    )
    arm.start()
    arm.join(20)
    assert not arm.is_alive(), "The call blocked the event loop"
    (row,) = rows
    assert row.outcome == "Infrastructure Error"
    problem = {"loop": "own thread", "nested": "inside another", "lazy": "had not done"}
    assert problem[where] in str(row.error) and problem[where] in errors[0]
    assert ran == []


def test_tools_that_are_not_plain_functions_are_refused():
    def lazy(text: str):
        yield text

    async def stream(text: str):
        yield text

    class Callable:
        __name__ = "tool"

        async def __call__(self, text: str) -> str:
            return text

    class Constant:
        __name__ = "tool"

    for tool in (lazy, stream, Callable(), Constant(), None):

        async def scenario(session, tool=tool):
            instrument(session, [tool])
            return {"done": 1}

        row = refused(dict.fromkeys(("lazy", "stream", "tool"), "call"), scenario)
        assert isinstance(row.error, TypeError), tool


@pytest.mark.parametrize("way", ["scenario", "attach", "async attach"])
def test_a_deadline_abandons_a_blocked_def_tool(way):
    class Environment:
        pass

    class Agent:
        def __init__(self, tools):
            self.tools = tools

    async def send(agent_, prompt):
        await asyncio.to_thread(agent, agent_.tools)

    started, release, finished = (threading.Event() for _ in range(3))
    raised, ran = [], []

    def block(text: str) -> str:
        ran.append(text)
        started.set()
        release.wait(10)
        return text

    def agent(tools):
        try:
            tools[0]("hello")
        except BaseException as error:
            raised.append(error)
        try:
            tools[0]("again")
        except BaseException as error:
            raised.append(error)
        finally:
            finished.set()

    def scenario(session):
        agent(instrument(session, [block]))
        return {"done": 1}

    async def exercise():
        if way != "scenario":
            harness = attach(
                lambda env, wiring: Agent(wire_tools(wiring, [block])),
                environment=Environment,
                send=send
                if way == "async attach"
                else sync.send(lambda agent_, prompt: agent(agent_.tools)),
                deadline_ms=500,
            )
            harness.invariant("Nothing changed", lambda env: True)
            result = (await harness.run("go", faults=(Fault("block", "fail"),))).run
        else:
            plan = Experiment(
                "tools",
                "tools",
                "A blocked tool does not pass.",
                (Fault("block", "fail"),),
                (Check("min", "done", 1),),
                deadline_ms=500,
            )
            result = await run(
                plan,
                sync.scenario(scenario),
                target="tools",
                operations={"block": "call"},
            )
        assert started.is_set() and not finished.is_set()
        row = result.results[0]
        assert (row.outcome, row.issues) == ("Aborted", ("deadline",))
        release.set()
        assert await asyncio.to_thread(finished.wait, 5)

    try:
        asyncio.run(exercise())
    finally:
        release.set()
    # A retry loop that catches Exception ends too, and the retry never runs.
    assert [type(error) for error in raised] == [asyncio.CancelledError] * 2
    assert ran == ["hello"]


@pytest.mark.parametrize("kind", ["late", "redeliver"])
def test_a_def_write_is_delivered_late_or_twice(kind):
    plan = Experiment(
        "tools",
        "tools",
        "A request can land late or twice.",
        (Fault("pay", kind, calls=1 if kind == "late" else None),),
        (Check("min", "done", 1),),
        **contract(V3),
        deadline_ms=5000,
    )
    threads, callers, ledgers = [], [], []

    def scenario(session):
        ledger = []
        ledgers.append(ledger)
        threads.clear()
        callers[:] = [threading.get_ident()]
        _, pay, notify = instrument(
            session, blocking_toolbox(ledger, threads), commits={"pay": ledger.__len__}
        )
        try:
            answers.append(pay("order-1", 5))
        except Injected as error:
            answers.append(error.kind)
        notify("next")
        return {"done": len(ledger)}

    answers = []
    result = asyncio.run(
        run(plan, sync.scenario(scenario), target="tools", operations=OPERATIONS)
    )
    assert [r.outcome for r in result.results] == ["Passed", "Passed"], [
        r.error for r in result.results
    ]
    kinds = [e.kind for e in result.results[1].events if e.name != "notify"]
    if kind == "late":
        assert answers == ["receipt-1", "timeout"]
        assert ledgers[1] == ["order-1"] and threads != callers
        assert kinds.index("complete") < kinds.index("commit")
    else:
        assert answers == ["receipt-1", "receipt-1"]
        assert ledgers[1] == ["order-1"] * 2 and threads == callers * 2
        assert kinds.count("commit") == 2


def test_late_def_writes_complete_while_every_pool_thread_waits():
    from concurrent.futures import ThreadPoolExecutor

    plan = Experiment(
        "tools",
        "tools",
        "A late request needs no pool thread.",
        (Fault("pay", "late", calls=1),),
        (Check("min", "done", 1),),
        **contract(V3),
        deadline_ms=3000,
    )

    def scenario(session):
        ledger = []
        _, pay, notify = instrument(
            session, blocking_toolbox(ledger), commits={"pay": ledger.__len__}
        )
        try:
            pay("order-1", 5)
        except Injected:
            pass
        notify("next")
        return {"done": len(ledger)}

    async def exercise():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        return await run(
            plan, sync.scenario(scenario), target="tools", operations=OPERATIONS
        )

    assert asyncio.run(exercise()).passed


def test_a_bridge_reports_on_the_loop_and_keeps_an_exception():
    error = LookupError("mine")

    def fail():
        raise error

    async def scenario(session):
        bridge = _Bridge(Port(session))
        loop_thread = threading.get_ident()
        assert bridge.report(threading.get_ident) == loop_thread
        assert await asyncio.to_thread(bridge.report, threading.get_ident) == (
            loop_thread
        )
        for call in (
            lambda: bridge.report(fail),
            lambda: bridge.run(lambda caller: caller.run(fail)),
        ):
            with pytest.raises(LookupError) as caught:
                await asyncio.to_thread(call)
            assert caught.value is error
        bridges.append(bridge)
        return {"done": 1}

    bridges = []
    row = refused({}, scenario)
    assert row.outcome == "Passed", row.error
    # The loop has closed.
    assert bridges[0].report(threading.get_ident) is None


class Shop:
    def __init__(self):
        self.paid = []


class Late:
    """An agent that builds its tools and its client while it handles a request."""

    def __init__(self, shop, wiring):
        self.shop = shop
        self.wiring = wiring
        self.built = []

    def build(self):
        def pay(order_id: str) -> str:
            self.shop.paid.append(order_id)
            return "receipt"

        class Inner:
            def handle_request(self, request):
                return http.Response(200, json={}, request=request)

            def close(self):
                pass

        self.built[:] = [
            wire_tools(self.wiring, [pay])[0],
            wire_model(self.wiring, Inner()),
        ]
        return self.built


def attached(send, **options):
    def late(shop, wiring):
        agent = Late(shop, wiring)
        if wiring.discovering:  # Declares the tools; an arm wires them in send.
            agent.build()
        return agent

    harness = attach(
        late,
        environment=Shop,
        send=send,
        commits={"pay": lambda shop: len(shop.paid)},
        **options,
    )
    harness.invariant("Paid at most once", lambda shop: len(shop.paid), at_most=1)
    return harness


@pytest.mark.parametrize("fault", [("pay", "response_loss"), ("model", "server_error")])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_tools_and_clients_first_built_in_a_worker_find_their_arm(fault, asynchronous):
    statuses, threads = [], []

    def work(agent, prompt):
        threads.append(threading.get_ident())
        pay, client = agent.build()
        request = http.Request("POST", "/v1/chat/completions", content=b"{}")
        statuses.append(client.handle_request(request).status_code)
        try:
            pay("order-1")
        except Injected:
            pass

    async def send(agent, prompt):
        await asyncio.to_thread(work, agent, prompt)

    async def exercise():
        harness = attached(send if asynchronous else sync.send(work), deadline_ms=5000)
        # Two runs at once: each arm keeps its own session and ledger.
        return threading.get_ident(), await asyncio.gather(
            *(harness.run("go", faults=(Fault(*fault),)) for _ in range(2))
        )

    loop_thread, results = asyncio.run(exercise())
    assert loop_thread not in threads
    for result in results:
        rows = result.run.results
        assert [r.outcome for r in rows] == ["Passed", "Passed"], [
            r.error for r in rows
        ]
        for row in rows:
            assert [e.name for e in row.events if e.kind == "call"] == ["model", "pay"]
            assert sum(e.kind == "commit" for e in row.events) == 1
        assert [e.name for e in rows[1].events if e.kind == "inject"] == [fault[1]]
    failed = 2 if fault[0] == "model" else 0
    assert sorted(statuses) == [200] * (len(statuses) - failed) + [500] * failed


@pytest.mark.parametrize("seam", [0, 1])
def test_a_worker_without_the_arms_context_ends_the_arm(seam):
    def use(agent):
        built = agent.build()[seam]
        try:
            if seam:
                built.handle_request(http.Request("POST", "/", content=b"{}"))
            else:
                built("order-1")
        except Exception as error:
            swallowed.append(error)

    def send(agent, prompt):
        contextvars.Context().run(use, agent)

    swallowed = []
    fault = Fault("model", "server_error") if seam else Fault("pay", "fail")
    row = asyncio.run(attached(sync.send(send)).run("go", faults=(fault,))).run.results[
        0
    ]
    assert row.outcome == "Infrastructure Error"
    assert "found no event loop" in str(row.error)
    assert len(swallowed) == 1
    assert not any(e.kind in ("call", "commit") for e in row.events)


def test_a_deadline_cancels_a_call_of_a_tool_first_built_in_send():
    release, finished = threading.Event(), threading.Event()
    raised = []

    def send(agent, prompt):
        def block() -> None:
            release.wait(10)

        (blocked,) = instrument(agent.wiring.session, [block])
        try:
            blocked()
        except BaseException as error:
            raised.append(type(error))
        finally:
            finished.set()

    def build(shop, wiring):
        wiring.offer([Tool("block")])
        return Late(shop, wiring)

    async def exercise():
        harness = attach(build, environment=Shop, send=sync.send(send), deadline_ms=500)
        harness.invariant("Nothing is paid", lambda shop: len(shop.paid), at_most=0)
        result = await harness.run("go", faults=(Fault("block", "fail"),))
        release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        return result.run.results[0]

    try:
        row = asyncio.run(exercise())
    finally:
        release.set()
    assert (row.outcome, row.issues) == ("Aborted", ("deadline",))
    assert raised == [asyncio.CancelledError]


def test_a_tool_built_in_a_child_task_ends_with_its_arm():
    release, finished = threading.Event(), threading.Event()
    raised = []

    async def scenario(session):
        def notify() -> None:
            release.wait(10)

        async def build():
            return instrument(session, [notify])

        (tool,) = await asyncio.create_task(build())

        def work():
            try:
                tool()
            except BaseException as error:
                raised.append(type(error))
            finally:
                finished.set()

        await asyncio.to_thread(work)
        return {"done": 1}

    async def exercise():
        plan = Experiment(
            "child",
            "child",
            "The arm's deadline ends the call.",
            (Fault("notify", "fail"),),
            (Check("min", "done", 1),),
            deadline_ms=300,
        )
        result = await run(plan, scenario, target="child", operations=OPERATIONS)
        release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        return result.results[0]

    try:
        row = asyncio.run(exercise())
    finally:
        release.set()
    assert (row.outcome, row.issues) == ("Aborted", ("deadline",))
    assert raised == [asyncio.CancelledError]


def test_nested_and_successive_arms_each_name_their_own_loop_and_task():
    def experiment(scenario):
        plan = Experiment(
            "nested",
            "nested",
            "Each arm observes its own tools.",
            (Fault("pay", "response_loss"),),
            (Check("min", "done", 1),),
            deadline_ms=5000,
        )
        return run(plan, scenario, target="nested", operations=OPERATIONS)

    def scenario(before=lambda: None):
        def use(session):
            arm = _ARM.get()
            before()
            assert _ARM.get() is arm
            paid = []
            # Built only after the nested run, so a leaked arm would be found here.
            (pay,) = instrument(
                session,
                [payment(paid)],
                commits={"pay": lambda: len(paid)},
            )
            try:
                pay()
            except Injected:
                pass
            arms.append(arm)
            return {"done": len(paid)}

        return sync.scenario(use)

    def payment(paid):
        def pay() -> None:
            paid.append(1)

        return pay

    def nested():
        inner.append(asyncio.run(experiment(scenario())))

    async def exercise():
        assert _ARM.get() is None
        first = await experiment(scenario(nested))
        assert _ARM.get() is None
        second = await experiment(scenario())
        assert _ARM.get() is None
        return first, second

    arms, inner = [], []
    results = (*asyncio.run(exercise()), *inner)
    assert len(results) == 4
    for result in results:
        assert [r.outcome for r in result.results] == ["Passed", "Passed"]
        for row in result.results:
            assert sum(e.kind == "commit" for e in row.events) == 1
    # Two loops of nested runs and the one that ran both outer experiments.
    assert len({id(arm.task) for arm in arms}) == len(arms) == 8
    assert len({id(arm.loop) for arm in arms}) == 3


@pytest.mark.parametrize("fault", ["replace", "response_loss"])
def test_a_def_tool_shares_a_sqlite_connection_with_its_probe_and_fixture(fault):
    faults = {
        "replace": Fault("lookup", "replace", value="stale"),
        "response_loss": Fault("pay", "response_loss"),
    }
    answers = []

    def scenario(session):
        # sqlite3 refuses a connection outside the thread that opened it.
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.execute("create table payments (order_id text)")

            def count():
                return db.execute("select count(*) from payments").fetchone()[0]

            def lookup(order_id: str) -> str:
                return f"{count()} paid"

            def pay(order_id: str) -> str:
                db.execute("insert into payments values (?)", (order_id,))
                return "paid"

            lookup, pay = instrument(
                session,
                [lookup, pay],
                commits={"pay": count},
                fixtures={"lookup": lambda label, args: f"{label}: {count() - 1} paid"},
            )
            try:
                pay("order-1")
            except Injected as error:
                answers.append(error.kind)
            answers.append(lookup("order-1"))
            return {"done": count()}

    result = execute((faults[fault],), sync.scenario(scenario))
    assert [r.outcome for r in result.results] == ["Passed", "Passed"], [
        r.error for r in result.results
    ]
    assert all(
        [e.name for e in r.events if e.kind == "commit"] == ["pay"]
        for r in result.results
    )
    assert (
        answers
        == {
            "replace": ["1 paid", "stale: 0 paid"],
            "response_loss": ["1 paid", "response_loss", "1 paid"],
        }[fault]
    )


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("awaitable", [False, True])
def test_probes_and_fixtures_run_where_their_tool_does(asynchronous, awaitable):
    ran = []

    def seen(name, value):
        ran.append((name, "start", threading.get_ident()))
        if not awaitable:
            return value

        async def answer():
            await asyncio.sleep(0)
            ran.append((name, "await", threading.get_ident()))
            return value

        return answer()

    def wired(session):
        ledger = []
        make = toolbox if asynchronous else blocking_toolbox
        return instrument(
            session,
            make(ledger),
            commits={"pay": lambda: seen("probe", len(ledger))},
            # An async tool's fixture answers at once; it is never awaited.
            fixtures={
                "lookup": lambda label, args: (
                    seen("fixture", label)
                    if not (asynchronous and awaitable)
                    else label
                )
            },
        )

    async def on_loop(session):
        lookup, pay, _ = wired(session)
        await pay("order-1", 5)
        answers.append(await lookup("order-1"))
        return {"done": 1}

    def in_worker(session):
        workers.add(threading.get_ident())
        lookup, pay, _ = wired(session)
        pay("order-1", 5)
        answers.append(lookup("order-1"))
        return {"done": 1}

    answers, workers = [], set()
    result = execute(
        (Fault("lookup", "replace", value="stale"),),
        on_loop if asynchronous else sync.scenario(in_worker),
    )
    assert result.passed, [r.error for r in result.results]
    assert [sum(e.kind == "commit" for e in r.events) for r in result.results] == [1, 1]
    assert answers == [{"order_id": "order-1", "status": "paid"}, "stale"]
    loop = {threading.get_ident()}
    assert {t for _, phase, t in ran if phase == "start"} == (
        loop if asynchronous else workers
    )
    assert workers.isdisjoint(loop)
    awaited = [(name, t) for name, phase, t in ran if phase == "await"]
    assert {t for _, t in awaited} == (loop if awaitable else set())
    assert [name for name, _ in awaited] == (
        ["probe"] * 4 + ["fixture"] * (not asynchronous) if awaitable else []
    )


@pytest.mark.parametrize("seam", ["before", "after", "settled", "fixture"])
def test_a_deadline_abandons_a_blocked_probe_or_fixture(seam):
    started, release, finished, returned = (threading.Event() for _ in range(4))
    raised, ran = [], []

    def block():
        started.set()
        release.wait(5)
        finished.set()
        return 0

    def probe():
        return block() if seam == "before" or ran else 0

    def lookup() -> str:
        ran.append("lookup")
        return "real"

    def pay() -> str:
        ran.append("pay")
        if seam == "settled":
            raise Gateway("502")
        return "paid"

    def scenario(session):
        lookup_, pay_ = instrument(
            session,
            [lookup, pay],
            commits={"pay": probe},
            fixtures={"lookup": lambda label, args: block()},
        )
        try:
            (lookup_ if seam == "fixture" else pay_)()
        except BaseException as error:
            raised.append(error)
            raise
        finally:
            # Only the call that blocked: a fixture's control arm returns first.
            if started.is_set():
                returned.set()
        return {"done": 1}

    async def exercise():
        plan = Experiment(
            "tools",
            "tools",
            "A blocked probe or fixture does not pass.",
            (Fault("lookup", "replace", value="stale"),),
            (Check("min", "done", 1),),
            deadline_ms=300,
        )
        result = await run(
            plan, sync.scenario(scenario), target="tools", operations=OPERATIONS
        )
        # The loop kept running: the arm ended while the thread was blocked.
        assert started.is_set() and not finished.is_set()
        row = result.results[1 if seam == "fixture" else 0]
        assert (row.outcome, row.issues) == ("Aborted", ("deadline",))
        release.set()
        assert await asyncio.to_thread(finished.wait, 5)

    try:
        asyncio.run(exercise())
    finally:
        release.set()
    # The blocked call's thread outlives the loop: wait until the call has ended.
    assert returned.wait(5)
    assert [type(error) for error in raised] == [asyncio.CancelledError]
    assert ran == {"before": [], "fixture": ["lookup"]}.get(seam, ["pay"])


@pytest.mark.parametrize("awaitable", [False, True])
@pytest.mark.parametrize("seam", ["probe", "fixture", "unchanged"])
def test_a_def_tools_failing_probe_or_fixture_is_not_hidden(seam, awaitable):
    error = Unchanged() if seam == "unchanged" else LookupError("mine")

    def fail(*_):
        async def later():
            raise error

        if awaitable:
            return later()
        raise error

    def scenario(session):
        lookup, pay, _ = instrument(
            session,
            blocking_toolbox([]),
            commits={"pay": fail},
            fixtures={"lookup": fail},
        )
        try:
            answers.append(pay("order-1", 5) if seam == "probe" else lookup("order-1"))
        except LookupError as caught:
            answers.append(caught)
        return {"done": 1}

    answers = []
    plan = Experiment(
        "tools",
        "tools",
        "A failing probe or fixture does not pass.",
        (Fault("lookup", "replace", value="stale"),),
        (Check("min", "done", 1),),
        **contract(V3),
        deadline_ms=5000,
    )
    row = asyncio.run(
        run(plan, sync.scenario(scenario), target="tools", operations=OPERATIONS)
    ).results[0 if seam == "probe" else 1]
    if seam == "unchanged":
        # The replacement changed nothing, so the real read answered.
        assert row.outcome == "Not Exercised"
        assert answers[1] == answers[0] == {"order_id": "order-1", "status": "open"}
        assert [e.exposure for e in row.events if e.kind == "inject"] == ["ineffective"]
    else:
        assert row.outcome == "Infrastructure Error"
        assert row.error is error and answers[-1] is error

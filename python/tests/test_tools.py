import asyncio
import inspect

import pytest
from perturb import Check, Experiment, Fault, Injected, run
from perturb.adapters.tools import instrument
from perturb.model import V3, VERSION

OPERATIONS = {"lookup": "read", "pay": "write", "notify": "call"}


def execute(faults, scenario):
    plan = Experiment(
        "tools", "tools", "Tools are observed.", faults, (Check("min", "done", 1),)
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


def test_synchronous_tools_and_raising_fixtures_fail_closed():
    def blocking(text: str) -> str:
        return text

    async def sync(session):
        instrument(session, [blocking])
        return {"done": 1}

    assert isinstance(refused({"blocking": "call"}, sync).error, TypeError)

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
            api_version=version,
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

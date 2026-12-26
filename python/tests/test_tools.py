import asyncio
import inspect

import pytest
from perturb import Check, Experiment, Fault, Injected, run
from perturb.adapters.tools import instrument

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

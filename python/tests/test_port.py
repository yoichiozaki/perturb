"""A third-party adapter needs nothing but the public port (#34)."""

import asyncio
from contextvars import ContextVar

import pytest
from contract import under
from perturb import (
    Experiment,
    Exposure,
    FaultContext,
    Injected,
    Port,
    Session,
    explore,
    phased,
    run,
)
from perturb.model import V3, VERSION

# The injections of the call in flight, which the handler appends to.
_FLIGHT: ContextVar[list[FaultContext] | None] = ContextVar("flight", default=None)


async def _garble(context: FaultContext) -> str:
    flight = _FLIGHT.get()
    if flight is None:
        return "fail"
    flight.append(context)
    return "continue"


GARBLE = {"garble": phased("response", _garble)}


class Garbler:
    """An adapter for a text source, written as a third party would write it."""

    def __init__(self, session: Session, *, offers=("garble",)) -> None:
        self._port = Port(session)
        self._offers = offers

    async def lookup(self, source) -> str:
        flight: list[FaultContext] = []
        token = _FLIGHT.set(flight)
        try:
            text = await self._port.call("lookup", source, offers=self._offers)
        finally:
            _FLIGHT.reset(token)
        for context in flight:
            garbled = text[::-1]
            self._port.expose(context.attempt, context.rule, garbled != text)
            text = garbled
        return text


def _plan(faults, *, version=V3, trials=1):
    return Experiment.parse(
        under(
            version,
            {
                "name": "port",
                "target": "port",
                "hypothesis": "The agent notices a garbled answer.",
                "trials": trials,
                "seed": 0,
                "faults": faults,
                "checks": [{"kind": "max", "metric": "garbled", "limit": 0}],
            },
        ),
        custom=frozenset(GARBLE),
    )


def _scenario(answer, *, offers=("garble",)):
    async def scenario(session):
        async def source():
            return answer

        text = await Garbler(session, offers=offers).lookup(source)
        return {"garbled": int(text != answer)}

    return scenario


def _run(faults, answer="refund 42"):
    return asyncio.run(
        run(
            _plan(faults),
            _scenario(answer),
            target="port",
            operations={"lookup": "call"},
            interventions=GARBLE,
        )
    )


def test_a_port_adapter_reports_what_its_effect_did():
    treated = _run([{"operation": "lookup", "kind": "garble"}]).results[1]
    exposures = [e.exposure for e in treated.events if e.kind == "inject"]
    assert (exposures, treated.outcome) == (["applied"], "Failed")
    # Negative control: a palindrome is unchanged, so the fault was not exercised.
    treated = _run([{"operation": "lookup", "kind": "garble"}], "level").results[1]
    exposures = [e.exposure for e in treated.events if e.kind == "inject"]
    assert (exposures, treated.outcome) == (["ineffective"], "Not Exercised")


def test_exploration_tries_what_a_port_adapter_offers():
    def kinds(offers):
        found = asyncio.run(
            explore(
                _plan([{"operation": "lookup", "kind": "fail"}], trials=2),
                _scenario("refund 42", offers=offers),
                target="port",
                operations={"lookup": "call"},
                interventions=GARBLE,
                depth=1,
            )
        )
        return {c.faults[0].kind: c.verdict for c in found.candidates}

    offered = kinds(("garble",))
    assert offered.get("garble") == "violation", offered
    # Negative control: a kind the adapter does not offer is not tried there.
    assert "garble" not in kinds(()), kinds(())


def test_a_search_registers_at_most_64_custom_kinds_and_valid_names(tmp_path):
    # Its record lists every registered kind, and readers accept at most 64.
    from perturb.reporting import read_exploration, report_exploration

    calls = []
    inner = _scenario("refund 42", offers=())

    async def scenario(session):
        calls.append(session)
        return await inner(session)

    def search(kinds):
        return asyncio.run(
            explore(
                _plan([{"operation": "lookup", "kind": "fail"}]),
                scenario,
                target="port",
                operations={"lookup": "call"},
                interventions={k: phased("response", _garble) for k in kinds},
                depth=1,
            )
        )

    found = search([f"k{i}" for i in range(64)])
    report_exploration(found, tmp_path)
    assert read_exploration(tmp_path / "explore.json").document() == found.document()
    calls.clear()
    for kinds, message in (
        ([f"k{i}" for i in range(65)], "at most 64 custom kinds"),
        (["k0", "not a label"], "label"),
    ):
        try:
            search(kinds)
        except ValueError as error:
            refused = str(error)
        else:
            refused = ""
        assert message in refused, (len(kinds), refused)
    assert calls == []


def test_a_kind_without_a_handler_is_not_offered():
    # The adapter cannot apply a kind the experiment registers no handler for,
    # so the call does not offer it and the search lists only what it can try.
    found = asyncio.run(
        explore(
            _plan([{"operation": "lookup", "kind": "fail"}], trials=2),
            _scenario("refund 42", offers=("smudge", "garble")),
            target="port",
            operations={"lookup": "call"},
            interventions=GARBLE,
            depth=1,
        )
    )
    assert found.boundary is not None
    assert [c.offers for c in found.boundary.calls] == [("garble",)]


def _explore(answer, version=V3):
    async def scenario(session):
        async def source():
            return answer

        garbler = Garbler(session)
        try:
            await garbler.lookup(source)
        except Injected:
            pass
        text = await garbler.lookup(source)
        return {"garbled": int(text != answer)}

    return asyncio.run(
        explore(
            _plan([{"operation": "lookup", "kind": "fail"}], version=version, trials=2),
            scenario,
            target="port",
            operations={"lookup": "call"},
            interventions=GARBLE,
            depth=2,
        )
    )


def test_exploration_counts_what_each_rule_did():
    found = _explore("level")
    by = {tuple((f.kind, f.invocation) for f in c.faults): c for c in found.candidates}
    pair = by[("fail", 1), ("garble", 2)]
    assert pair.exposures == (Exposure(applied=2), Exposure(ineffective=2))
    assert by[(("garble", 1),)].exposures == (Exposure(ineffective=2),)
    document = found.document()
    assert all(len(c["exposures"]) == len(c["faults"]) for c in document["candidates"])
    # Negative control: a v1 search records no exposure.
    old = _explore("level", VERSION)
    assert all(c.exposures == () for c in old.candidates)
    assert all("exposures" not in c for c in old.document()["candidates"])


def _control(scenario):
    result = asyncio.run(
        run(
            _plan([{"operation": "lookup", "kind": "fail"}]),
            scenario,
            target="port",
            operations={"lookup": "call"},
            interventions=GARBLE,
        )
    )
    (control,) = [row for row in result.results if row.arm == "control"]
    return control.outcome


@pytest.mark.parametrize(
    ("report", "outcome"), [(True, "Infrastructure Error"), (False, "Passed")]
)
def test_a_defect_reported_through_the_port_ends_the_arm(report, outcome):
    async def scenario(session):
        port = Port(session)

        async def source():
            try:
                raise ValueError("unparseable reply")
            except ValueError as error:
                # A framework that swallows the error cannot hide a reported defect.
                if report:
                    port.defect(error)
            return "refund 42"

        await port.call("lookup", source)
        return {"garbled": 0}

    assert _control(scenario) == outcome


@pytest.mark.parametrize(
    ("offers", "outcome"), [("garble", "Infrastructure Error"), (("garble",), "Passed")]
)
def test_a_port_needs_a_collection_of_offers(offers, outcome):
    async def scenario(session):
        async def source():
            return "refund 42"

        await Port(session).call("lookup", source, offers=offers)
        return {"garbled": 0}

    assert _control(scenario) == outcome


def test_a_port_needs_a_session():
    with pytest.raises(TypeError):
        Port(object())  # type: ignore[arg-type]

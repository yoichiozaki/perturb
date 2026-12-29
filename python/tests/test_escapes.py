"""An exception that leaves the scenario decides its arm by the signal's identity
(R-OUT-6, R-OUT-7), with the shared cases of conformance/escapes.json."""

import asyncio
import json
from pathlib import Path

import pytest
from perturb import Experiment, Injected, explore, run
from perturb.reporting import _read_document

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/escapes.json").read_bytes())
PLAN = Experiment.parse(VECTORS["definition"])
CASES = [c for c in VECTORS["cases"] if "python" not in c.get("skip", {})]


async def _ok():
    return "ok"


def _stale() -> Injected:
    """A signal that an earlier run raised and the host kept."""
    kept: list[Injected] = []

    async def keep(s):
        try:
            await s.read("get", _ok)
        except Injected as signal:
            kept.append(signal)
        return {"ok": 1}

    asyncio.run(run(PLAN, keep, target="probe", operations={"get": "read"}))
    return kept[0]


def _build(shape, signal: Injected, stale: Injected) -> BaseException:
    if isinstance(shape, dict):
        return BaseExceptionGroup(
            "members", [_build(s, signal, stale) for s in shape["group"]]
        )
    return {
        "signal": lambda: signal,
        "stale": lambda: stale,
        "constructed": lambda: Injected("fail"),
        "error": lambda: KeyError("the host's own error"),
        "cancel": asyncio.CancelledError,
    }[shape]()


def _escaping(shape):
    stale = _stale()

    async def scenario(s):
        try:
            await s.read("get", _ok)
        except Injected as signal:
            raise _build(shape, signal, stale) from None
        return {"ok": 1}

    return scenario


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_an_escaped_exception_decides_its_arm(case):
    try:
        result = asyncio.run(
            run(
                PLAN,
                _escaping(case["raise"]),
                target="probe",
                operations={"get": "read"},
            )
        )
    except asyncio.CancelledError as error:
        raise AssertionError(
            "A cancellation no caller requested ended the run"
        ) from error
    assert len(result.results) == case["rows"]
    treatment = result.results[1]
    assert (treatment.outcome, treatment.issues) == (
        case["outcome"],
        tuple(case["issues"]),
    )
    assert treatment.error is not None
    assert result.verdict == case["verdict"]
    # The runtime's own reader accepts every record it writes.
    _read_document(json.loads(json.dumps(result.document())))


def test_a_cancellation_inside_the_scenario_does_not_end_an_exploration():
    # One trial: with two, the baseline's own treatment would end it (#54).
    plan = Experiment.parse({**VECTORS["definition"], "trials": 1})
    found = asyncio.run(
        explore(
            plan,
            _escaping("cancel"),
            target="probe",
            operations={"get": "read"},
            depth=1,
        )
    )
    assert found.control == "passed"
    assert [c.outcome for c in found.candidates[0].evidence] == [
        "Passed",
        "Infrastructure Error",
    ]


def test_a_failing_scenario_keeps_its_own_exception_when_its_work_is_unjoined():
    async def scenario(s):
        s.spawn(lambda: asyncio.sleep(1))
        raise KeyError("the real cause")

    result = asyncio.run(
        run(PLAN, scenario, target="probe", operations={"get": "read"})
    )
    control = result.results[0]
    assert control.outcome == "Infrastructure Error"
    assert isinstance(control.error, KeyError)
    assert getattr(control.error, "__notes__", None) == [
        "Perturb: Await successful session children before returning"
    ]

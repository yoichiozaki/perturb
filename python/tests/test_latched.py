"""A host defect that the scenario swallows still decides its arm (R-OUT-7),
with the shared cases of conformance/latched.json."""

import asyncio
import json
from pathlib import Path

import pytest
from perturb import Experiment, Injected, Receipt, run
from perturb.reporting import _read_document

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/latched.json").read_bytes())
PLAN = Experiment.parse(VECTORS["definition"])
OPERATIONS = {"get": "read", "look": "read", "post": "write", "ask": "call"}


async def _ok():
    return "ok"


async def _posted():
    return Receipt("posted", True)


async def _probe(s, case) -> None:
    agent = case.get("agent", "agent")
    name = case.get("label", "probe")
    match case["probe"]:
        case "read":
            await s.read("look", _ok, agent=agent)
        case "write":
            await s.write("post", _posted, agent=agent)
        case "call":
            await s.call("ask", _ok, agent=agent)
        case "mark":
            s.mark(name, agent=agent)
        case "note":
            s.note(name, agent=agent)


def _scenario(case):
    async def scenario(s):
        if not case.get("ended"):
            try:
                await _probe(s, case)
            except Exception:
                pass
        try:
            await s.read("get", _ok)
        except Injected:
            if case.get("ended"):
                started = asyncio.Event()

                async def late():
                    try:
                        started.set()
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        try:
                            await _probe(s, case)
                        except Exception:
                            pass
                        raise

                s.spawn(late)
                await started.wait()
                raise
        return {"ok": 1}

    return scenario


@pytest.mark.parametrize(
    "case", VECTORS["cases"], ids=[c["name"] for c in VECTORS["cases"]]
)
def test_a_swallowed_defect_decides_its_arm(case):
    result = asyncio.run(
        run(PLAN, _scenario(case), target="probe", operations=OPERATIONS)
    )
    assert [r.outcome for r in result.results] == case["rows"]
    assert result.verdict == case["verdict"]
    # The runtime's own reader accepts every record it writes.
    _read_document(json.loads(json.dumps(result.document())))

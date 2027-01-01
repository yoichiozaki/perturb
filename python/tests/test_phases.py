"""perturb.dev/v3: two effects never act in one later phase of one call."""

import asyncio
import json
from pathlib import Path

import pytest
from contract import under
from perturb import Experiment, explore, phase_of, phased, run
from perturb.model import V3, VERSION

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/phases.json").read_bytes())
CASES = VECTORS["cases"]


async def _continue(_context):
    return "continue"


HANDLERS = {kind: phased(phase, _continue) for kind, phase in VECTORS["phases"].items()}


def _plan(faults: list[dict], version: str = V3) -> Experiment:
    return Experiment.parse(
        under(
            version,
            {
                "name": "phases",
                "target": "phases",
                "hypothesis": "Every rule's effect reaches the agent.",
                "trials": 1,
                "seed": 0,
                "max_calls": VECTORS["max_calls"],
                "faults": faults,
                "checks": [{"kind": "max", "metric": "done", "limit": 1}],
            },
        ),
        custom=frozenset(HANDLERS),
    )


def _message(case: dict) -> str:
    i, j = case["refused"]["rules"]
    faults = case["faults"]
    return (
        f"Faults {i} ({faults[i - 1]['kind']}) and {j} ({faults[j - 1]['kind']}) "
        f"can act in the {case['refused']['phase']} phase of one call of "
        f"{faults[i - 1]['operation']!r}, where only one effect can"
    )


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_runtime_refuses_two_effects_in_one_phase_of_one_call(case):
    started: list[bool] = []

    async def scenario(_session):
        started.append(True)
        return {"done": 1}

    def execute(plan: Experiment):
        return asyncio.run(
            run(
                plan,
                scenario,
                target="phases",
                operations=VECTORS["operations"],
                interventions=HANDLERS,
            )
        )

    try:
        execute(_plan(case["faults"]))
    except ValueError as error:
        refusal: str | None = str(error)
    else:
        refusal = None
    if case["refused"] is None:
        assert refusal is None and started, refusal
    else:
        assert refusal is not None and refusal.startswith(_message(case)), refusal
        assert not started
    # Negative control: v1 keeps the last effect and accepts every case.
    started.clear()
    execute(_plan(case["faults"], VERSION))
    assert started


def test_exploration_refuses_before_its_first_run():
    started: list[bool] = []

    async def scenario(_session):
        started.append(True)
        return {"done": 1}

    case = next(c for c in CASES if c["name"] == "cut-then-truncate")
    with pytest.raises(ValueError, match="Faults 1 \\(cut\\) and 2 \\(truncate\\)"):
        asyncio.run(
            explore(
                _plan(case["faults"]),
                scenario,
                target="phases",
                operations=VECTORS["operations"],
                interventions=HANDLERS,
            )
        )
    assert not started


def test_a_phase_travels_with_its_handler():
    merged = {**HANDLERS, "plain": _continue}
    assert {k: phase_of(v) for k, v in merged.items()} == {
        **VECTORS["phases"],
        "plain": "admit",
    }
    # Without the declaration both rules are admit effects, so nothing is refused.
    plan = _plan([{"operation": "model", "kind": "cut"}] * 2)
    plan.validate("phases", VECTORS["operations"], custom=frozenset(HANDLERS))
    with pytest.raises(ValueError, match="acknowledge belongs to response_loss"):
        phased("acknowledge", _continue)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        phased("response", None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="has a phase but is not a custom kind"):
        plan.validate(
            "phases",
            VECTORS["operations"],
            custom=frozenset(HANDLERS),
            phases={"replace": "dispatch"},
        )
    with pytest.raises(ValueError, match="must act in admit, dispatch or response"):
        plan.validate(
            "phases",
            VECTORS["operations"],
            custom=frozenset(HANDLERS),
            phases={"cut": "acknowledge"},
        )

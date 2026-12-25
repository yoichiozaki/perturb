import asyncio
from pathlib import Path

import pytest
from perturb import Experiment, run
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("variant", "count"), [("broken", 2), ("fixed", 1)])
def test_actual_ledger(variant, count):
    plan = Experiment.load(ROOT / "experiments/refund.json")
    scenario, ops = builtin(plan.target, variant)
    result = asyncio.run(
        run(plan, scenario, target="refund", operations=ops, variant=variant)
    )
    assert len(result.results) == plan.trials * 2
    for control, treatment in zip(
        result.results[::2], result.results[1::2], strict=True
    ):
        assert control.outcome == "Passed" and control.metrics["refunds"] == 1
        assert treatment.metrics["refunds"] == count
        assert treatment.outcome == ("Passed" if count == 1 else "Failed")
        assert treatment.issues == (() if count == 1 else ("check-1",))
        assert [e.kind for e in treatment.events][4:7] == ["commit", "inject", "mark"]
    if count == 1:
        result.assert_passed()
    else:
        with pytest.raises(AssertionError):
            result.assert_passed()

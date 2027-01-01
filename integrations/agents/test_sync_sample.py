"""samples/first_agent_sync.py behind the real synchronous OpenAI client (#90).

A scripted model answers every request; nothing reaches the network.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from perturb import Fault, run
from perturb.adapters.transport import INTERVENTIONS, FaultTransport
from perturb.reporting import report

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from samples import first_agent, first_agent_sync  # noqa: E402

PLAN = first_agent.PLAN
VARIANTS = pytest.mark.parametrize(
    ("variant", "fixed"), [("broken", False), ("fixed", True)]
)


def execute(body, variant, *, plan=PLAN, registered=False):
    operations = dict(first_agent.OPERATIONS)
    if registered:
        operations["model"] = "call"
    return asyncio.run(
        asyncio.wait_for(
            run(
                plan,
                body,
                target="refund-agent",
                operations=operations,
                variant=variant,
                interventions=INTERVENTIONS if registered else None,
            ),
            timeout=60,
        )
    )


def recording(models, wrap=None):
    def connect(session, model):
        models.append(model)
        return model if wrap is None else wrap(session, model)

    return connect


def assert_effects(result, fixed):
    assert result.passed is fixed
    assert len(result.results) == 2 * PLAN.trials
    for row in result.results:
        treated = row.arm == "treatment"
        refunds = 2 if treated and not fixed else 1
        assert row.outcome == ("Passed" if refunds == 1 else "Failed")
        assert row.metrics == {"refunds": refunds}
        assert sum(e.kind == "commit" for e in row.events) == refunds
        injected = [e.name for e in row.events if e.kind == "inject"]
        assert injected.count("response_loss") == int(treated)


@VARIANTS
def test_the_scripted_client_keeps_the_asynchronous_record(tmp_path, variant, fixed):
    models = []
    expected = execute(first_agent.refund_agent(fixed), variant)
    actual = execute(first_agent_sync.model_agent(fixed, recording(models)), variant)
    assert_effects(actual, fixed)
    # The model made the decisions: one more request where the refund was lost.
    assert [m.requests for m in models] == [
        3 if row.arm == "treatment" else 2 for row in actual.results
    ]
    report(expected, tmp_path / "async")
    report(actual, tmp_path / "sync")
    assert (tmp_path / "sync/run.json").read_bytes() == (
        tmp_path / "async/run.json"
    ).read_bytes()


@VARIANTS
def test_registered_model_calls_are_recorded_beside_the_same_effects(variant, fixed):
    models = []
    actual = execute(
        first_agent_sync.model_agent(fixed, recording(models, FaultTransport)),
        variant,
        registered=True,
    )
    assert_effects(actual, fixed)
    for row, model in zip(actual.results, models, strict=True):
        calls = [e for e in row.events if e.kind == "call" and e.name == "model"]
        assert len(calls) == model.requests == (3 if row.arm == "treatment" else 2)


@VARIANTS
def test_the_client_retries_an_injected_rate_limit(variant, fixed):
    models = []
    plan = replace(
        PLAN, faults=(*PLAN.faults, Fault("model", "rate_limit", invocation=1))
    )
    actual = execute(
        first_agent_sync.model_agent(fixed, recording(models, FaultTransport)),
        variant,
        plan=plan,
        registered=True,
    )
    assert_effects(actual, fixed)
    for row, model in zip(actual.results, models, strict=True):
        treated = row.arm == "treatment"
        injected = [e.name for e in row.events if e.kind == "inject"]
        assert injected == (["rate_limit", "response_loss"] if treated else [])
        calls = [e for e in row.events if e.kind == "call" and e.name == "model"]
        # The rejected attempt never reached the model; the SDK sent it again.
        assert len(calls) == model.requests + int(treated)

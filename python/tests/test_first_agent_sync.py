"""The synchronous own-agent sample leaves the records of the asynchronous one (#90)."""

import asyncio

import pytest
from perturb import run
from perturb.reporting import report

from samples import first_agent, first_agent_sync

PLAN = first_agent.PLAN


def execute(body, variant):
    return asyncio.run(
        asyncio.wait_for(
            run(
                PLAN,
                body,
                target="refund-agent",
                operations=first_agent.OPERATIONS,
                variant=variant,
            ),
            timeout=30,
        )
    )


def record(result, directory):
    report(result, directory)
    return (directory / "run.json").read_bytes()


def assert_evidence(result, fixed):
    """Judge the injection and the ledger, not the agent's return alone."""
    assert result.passed is fixed
    assert len(result.results) == 2 * PLAN.trials
    for row in result.results:
        treated = row.arm == "treatment"
        refunds = 2 if treated and not fixed else 1
        assert row.outcome == ("Passed" if refunds == 1 else "Failed")
        assert row.metrics == {"refunds": refunds}
        injected = [e.name for e in row.events if e.kind == "inject"]
        assert injected == (["response_loss"] if treated else [])
        assert sum(e.kind == "commit" for e in row.events) == refunds


@pytest.mark.parametrize(("variant", "fixed"), [("broken", False), ("fixed", True)])
def test_the_synchronous_twin_writes_the_same_record(tmp_path, variant, fixed):
    assert first_agent_sync.PLAN == PLAN
    assert first_agent_sync.OPERATIONS == first_agent.OPERATIONS
    expected = execute(first_agent.refund_agent(fixed), variant)
    actual = execute(first_agent_sync.refund_agent(fixed), variant)
    assert_evidence(expected, fixed)
    assert_evidence(actual, fixed)
    assert record(actual, tmp_path / "sync") == record(expected, tmp_path / "async")


def test_the_synchronous_twin_prints_the_same_lines(capsys):
    asyncio.run(first_agent.main())
    expected = capsys.readouterr().out
    asyncio.run(first_agent_sync.main())
    assert capsys.readouterr().out == expected
    assert expected.startswith("broken failed\n")
    assert expected.endswith("fixed passed\n")

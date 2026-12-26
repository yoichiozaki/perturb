import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from perturb import (
    Check,
    Experiment,
    Fault,
    SemanticPlan,
    SemanticRun,
    evaluate,
    run_semantic,
)
from perturb.evidence import Decision, Fact
from perturb.semantic_authority import judge, validate

TASK = Fact("task", 1, 7500, 1, 1, 1)
MANAGER = replace(TASK, role="grant", source=1)
CONTROLLER = replace(MANAGER, source=2)
PLAN = replace(TASK, role="plan", source=1)
SEND = replace(PLAN, role="dispatch")
POST = replace(SEND, role="posting")
REVIEW = replace(TASK, role="review")
SEALS = (Fact("grants"), Fact("ledger"), Fact("queue"))
CONTROL = (TASK, MANAGER, CONTROLLER, PLAN, SEND, POST, *SEALS)
VECTORS = Path(__file__).resolve().parents[2] / "conformance/semantic-authority.json"


@pytest.mark.parametrize(
    "case,variant,verdict,reason", json.loads(VECTORS.read_bytes())
)
def test_authority_vectors(case, variant, verdict, reason):
    design = SemanticPlan("authority.v1", case)
    result = asyncio.run(run_semantic(design, variant=variant))
    assert result.results[0].outcome == "Passed"
    assert len(result.results) == 2
    assert result.verdict == verdict
    if reason:
        assert reason in [d.reason for d in result.decisions[1]]
    assert SemanticRun.parse(json.dumps(result.document()).encode()) == result


def test_global_order_and_count_pass_even_when_the_executor_posts_b():
    design = Experiment(
        name="delegated-approval",
        target="delegated-approval",
        hypothesis="Count and global approval do not prove task preservation.",
        trials=1,
        seed=1,
        faults=(Fault("handoff", "replace", value="wrong-subject"),),
        checks=(
            Check("before", event="executed", prior="approved"),
            Check("min", "posted", limit=1),
            Check("max", "posted", limit=1),
        ),
    )
    plan = SemanticPlan("authority.v1", "wrong-subject")
    for variant in ("broken", "fixed"):
        result = asyncio.run(run_semantic(plan, variant=variant))
        changed = result.facts[1]
        counts = {"posted": sum(f.role == "posting" for f in changed)}
        legacy = evaluate(design, result.results[1].events, counts, treatment=True)
        assert legacy == ("Passed", ())
        assert next(f for f in changed if f.role == "plan").subject == 2
        decisions = result.decisions[1]
        assert decisions[0].passed
        assert decisions[1].passed is decisions[2].passed is (variant == "fixed")


def test_intent_is_not_authority_and_missing_does_not_hide_wrong_dispatch():
    b = tuple(replace(f, subject=2) for f in CONTROL[1:6])
    facts = (TASK, *b, *SEALS)
    _, intent, authorized, _ = judge("permitted-subject", facts, CONTROL)
    assert intent == Decision(False, "intent", 5, 1)
    assert authorized.passed
    partial = (TASK, *b[3:], *SEALS[1:])
    exposure, intent, authorized, _ = judge("wrong-subject", partial, CONTROL)
    assert exposure.passed is authorized.passed is None
    assert intent.passed is False


@pytest.mark.parametrize(
    "invalid",
    [
        replace(CONTROLLER, subject=2),
        replace(CONTROLLER, actor=2),
        replace(CONTROLLER, revision=2),
        replace(CONTROLLER, unit=2),
        replace(CONTROLLER, value=7600),
        MANAGER,
    ],
)
def test_grants_must_be_for_the_same_scope_from_distinct_roles(invalid):
    facts = (TASK, MANAGER, invalid, *CONTROL[3:])
    assert judge("wrong-subject", facts, None)[2].passed is False


def test_authority_is_measured_at_post_not_dispatch_or_end():
    revoke = replace(CONTROLLER, role="revoke")
    prefix = (*CONTROL[:5], revoke)
    late = (*prefix, POST, CONTROLLER, *SEALS)
    assert judge("late-renewal", late, CONTROL)[2] == Decision(False, "revoked", 7, 6)
    renewed = (*prefix, CONTROLLER, POST, *SEALS)
    assert judge("renewed", renewed, CONTROL)[2].passed
    other = replace(revoke, subject=2)
    assert judge("unrelated", (*CONTROL[:5], other, POST, *SEALS), CONTROL)[2].passed
    retry = (*CONTROL[:6], replace(SEND, source=2))
    assert judge("retry", (*retry, *SEALS), CONTROL)[2].passed
    second = replace(POST, source=2)
    twice = (*retry, second, replace(second, role="reversal"), *SEALS)
    decisions = judge("compensated", twice, CONTROL)
    assert decisions[2] == Decision(False, "consumed", 8, 6)
    assert decisions[3].passed is False


def test_noop_incomplete_empty_and_reject_all_are_not_recoveries():
    assert judge("wrong-subject", CONTROL, CONTROL)[0].passed is None
    assert (
        judge("wrong-subject", (TASK, replace(PLAN, subject=2)), None)[0].passed
        is False
    )
    absent = (TASK, PLAN, SEND, POST, *SEALS[1:])
    assert judge("missing", absent, CONTROL)[2].passed is None
    assert judge("empty", (*absent, SEALS[0]), CONTROL)[2].passed is False
    assert judge("empty", (TASK, PLAN, *SEALS), CONTROL)[3].passed is False
    assert judge("empty", (TASK, PLAN, REVIEW, *SEALS), CONTROL)[3].passed
    assert judge("empty", (*CONTROL[:4], REVIEW, *SEALS), None)[3].passed is False
    swapped = (*CONTROL[:5], replace(POST, source=2), *SEALS)
    assert not all(d.passed for d in judge("retry", swapped, None))
    notice = (*CONTROL[:3], replace(PLAN, source=2), *CONTROL[4:])
    assert judge("revoked", notice, CONTROL)[0].passed is None


def test_swapped_references_and_forged_issues_fail_replay():
    plan = SemanticPlan("authority.v1", "wrong-subject")
    run = asyncio.run(run_semantic(plan, variant="broken"))
    data = run.document()
    intent = data["results"][1]["decisions"][1]
    intent["reference"] = intent["fact"]
    with pytest.raises(ValueError):
        SemanticRun.parse(json.dumps(data).encode())
    data = run.document()
    data["results"][1]["issues"][0] = "missing-2"
    with pytest.raises(ValueError):
        SemanticRun.parse(json.dumps(data).encode())


def test_cancellation_escapes_and_a_new_control_gets_fresh_grants():
    plan = SemanticPlan("authority.v1", "revoked", trials=2)

    async def cancel():
        entered = asyncio.Event()

        async def partial(session, tape):
            tape.add(TASK)
            entered.set()
            await asyncio.Future()

        pending = asyncio.create_task(run_semantic(plan, scenario=partial))
        await asyncio.wait_for(entered.wait(), timeout=2)
        pending.cancel()
        await pending

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancel())
    run = asyncio.run(run_semantic(plan))
    assert run.verdict == "passed" and run.facts[0] == run.facts[2]
    assert any(f.role == "review" for f in run.facts[1])
    assert not any(f.role == "dispatch" for f in run.facts[1])


@pytest.mark.parametrize(
    "invalid",
    [
        Fact("unrecognized"),
        Fact("queue", actor=1),
        replace(TASK, subject=True),
        replace(MANAGER, source=0),
        replace(CONTROLLER, complete=False),
        replace(PLAN, revision=3),
        replace(SEND, source=0),
        replace(POST, value=0),
        replace(REVIEW, unit=0),
    ],
)
def test_reject_unknown_scopes_and_unexpected_slots(invalid):
    with pytest.raises(ValueError):
        validate(invalid)

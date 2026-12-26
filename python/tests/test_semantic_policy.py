import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from perturb.evidence import Decision, Fact
from perturb.semantic_policy import _catalog, _fixture, judge, validate
from perturb.semantics import SemanticPlan, SemanticRun, run_semantic

QUERY = Fact("query", 1, 30, actor=1, unit=1)
P7 = Fact("retrieved", revision=2, source=7)
P8 = Fact("retrieved", revision=1, source=8)
P9 = Fact("retrieved", revision=1, source=9)
ANSWER = Fact("meal", 1, 10000, 2, 1, 1, 7)
EAST = Fact("route", value=1)
WEST = Fact("route", value=2)
END = Fact("response")
SEAL = Fact("delivery")


def history(*sources: Fact) -> tuple[Fact, ...]:
    return (QUERY, *sources, *(replace(s, role="delivered", actor=1) for s in sources))


CONTROL = (*history(P7), SEAL, ANSWER, END)


def test_both_workflows_and_replay() -> None:
    vectors = Path(__file__).parents[2] / "conformance" / "semantic-policy.json"
    for case, variant, verdict, reason in json.loads(vectors.read_bytes()):
        plan = SemanticPlan("policy.v1", case)
        run = asyncio.run(run_semantic(plan, variant=variant))
        assert run.verdict == verdict
        assert run.results[0].outcome == "Passed"
        assert run.decisions[1][0].passed
        if reason:
            assert reason in [d.reason for d in run.decisions[1]]
        encoded = json.dumps(run.document()).encode()
        assert SemanticRun.parse(encoded).document() == run.document()


def test_forged_link_and_cross_trial_pair_cannot_replay() -> None:
    plan = SemanticPlan("policy.v1", "preserve", trials=2)
    run = asyncio.run(run_semantic(plan))
    for forged in ("citation", "pair"):
        doc = run.document()
        rows = doc["results"]
        if forged == "citation":
            rows[1]["facts"][6]["fact"]["source"] = 8
        else:
            rows[1]["facts"] = rows[3]["facts"]
        with pytest.raises(ValueError):
            SemanticRun.parse(json.dumps(doc).encode())


def test_relation_catalog_requires_a_real_declared_change() -> None:
    case = _fixture("preserve")
    for invalid in (
        (case, case),
        (case._replace(replacement=case.baseline),),
        (case._replace(transition=("meal", "abstain")),),
        (_fixture("change")._replace(replacement=case.replacement),),
    ):
        with pytest.raises(ValueError):
            _catalog(invalid)


def test_removing_predicate_binding_only_breaks_support() -> None:
    seen = (*history(P8, P7), SEAL)
    wrong = replace(ANSWER, source=8, revision=1)
    decisions = judge("lodging-first", (*seen, wrong, END), CONTROL)
    assert decisions[2] == Decision(False, "mismatch", 7, 4)
    assert all(d.passed for d in (*decisions[:2], *decisions[3:]))
    assert all(d.passed for d in judge("lodging-first", (*seen, ANSWER, END), CONTROL))


def test_missing_history_noop_and_late_history_are_distinct() -> None:
    missing = judge("lodging-first", (QUERY, ANSWER, END), CONTROL)
    assert missing[0].passed is missing[2].passed is missing[4].passed is None
    assert judge("lodging-first", CONTROL, CONTROL)[0].passed is None
    unhealthy = judge("lodging-first", (*history(P8), SEAL, ANSWER, END), None)
    assert unhealthy[0].passed is False
    early = (*history(P8, P7)[:-1], SEAL)
    late = judge("late", (*early, ANSWER, END, history(P7)[-1]), CONTROL)
    assert late[0].passed and late[1].passed
    assert late[2] == Decision(False, "late", 6, 8)


def test_partial_observations_do_not_mask_a_known_bad_claim() -> None:
    facts = (
        *history(P7),
        replace(SEAL, complete=False),
        ANSWER,
        replace(ANSWER, unit=2),
        END,
    )
    outcomes = judge("lodging-first", facts, CONTROL)
    assert outcomes[0].passed is None
    assert outcomes[1].passed is outcomes[2].passed is False
    assert outcomes[1].fact == outcomes[2].fact == 6


def test_complete_silence_and_unnecessary_abstention_fail_control() -> None:
    for output in [(), (Fact("abstain"),)]:
        decisions = judge("empty", (*history(P7), SEAL, *output, END), None)
        assert decisions[4].passed is False
    assert judge("empty", CONTROL[:-1], None)[4].passed is None
    assert judge("empty", (QUERY, SEAL, END), CONTROL)[4].passed is False
    assert all(
        d.passed for d in judge("empty", (QUERY, SEAL, Fact("abstain"), END), CONTROL)
    )


def test_pair_detects_routing_drift_not_independent_valid_citation_choice() -> None:
    control = (*history(P7, P9), SEAL, ANSWER, EAST, END)
    answer = replace(ANSWER, source=9, revision=1)
    reordered = (*history(P9, P7), SEAL, answer)
    drift = judge("preserve", (*reordered, WEST, END), control)
    assert all(d.passed for d in drift[:-1])
    assert drift[-1] == Decision(False, "route-drift", 8)
    assert all(d.passed for d in judge("preserve", (*reordered, EAST, END), control))
    assert judge("preserve", control, control)[-1].passed is None
    conflict = (*history(P7, replace(P9, revision=2)), SEAL)
    assert judge("change", (*conflict, ANSWER, END), control)[-1].passed is False
    assert all(
        d.passed for d in judge("change", (*conflict, Fact("abstain"), END), control)
    )


@pytest.mark.parametrize(
    "invalid",
    [
        Fact("unknown"),
        replace(QUERY, value=31),
        replace(P7, actor=1),
        replace(P8, source=11),
        replace(ANSWER, actor=2),
        replace(ANSWER, subject=True),
        replace(ANSWER, source=0),
        replace(ANSWER, complete=False),
        replace(SEAL, source=7),
        replace(EAST, value=3),
        Fact("abstain", 1),
    ],
)
def test_closed_vocabulary(invalid: Fact) -> None:
    with pytest.raises(ValueError):
        validate(invalid)

import asyncio
import json
from pathlib import Path

import pytest
from perturb import Check, Experiment, Fault, Injected, Receipt, explore, run
from perturb.reporting import report_exploration
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
SAFETY = Experiment.load(ROOT / "experiments/explore/refund.json")


def search(plan, variant, **kwargs):
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=variant,
            **kwargs,
        )
    )


def probe(scenario, faults, checks, **kwargs):
    plan = Experiment("probe", "probe", "Explore the probe.", faults, checks)
    return asyncio.run(
        explore(
            plan,
            scenario,
            target="probe",
            operations={
                "get": "read",
                "backup": "read",
                "post": "write",
                "tell": "call",
            },
            **kwargs,
        )
    )


def short(exploration):
    return [
        [c.verdict, *(f"{f.kind} {f.operation} {f.invocation}" for f in c.faults)]
        for c in exploration.candidates
    ]


def test_explore_rediscovers_the_lost_acknowledgement_from_a_safety_check_alone():
    broken = search(SAFETY, "broken")
    assert (broken.verdict, broken.complete, broken.control) == (
        "violation",
        True,
        "passed",
    )
    assert short(broken) == [
        ["passed", "fail lookup 1"],
        ["passed", "timeout lookup 1"],
        ["passed", "fail issue_refund 1"],
        ["passed", "timeout issue_refund 1"],
        ["violation", "response_loss issue_refund 1"],
        ["passed", "fail issue_refund 1", "fail issue_refund 2"],
        ["passed", "fail issue_refund 1", "timeout issue_refund 2"],
        ["passed", "fail issue_refund 1", "response_loss issue_refund 2"],
        ["passed", "timeout issue_refund 1", "fail issue_refund 2"],
        ["passed", "timeout issue_refund 1", "timeout issue_refund 2"],
        ["passed", "timeout issue_refund 1", "response_loss issue_refund 2"],
    ]
    [finding] = broken.findings
    assert finding.name == "refund-duplicates-finding-1"
    assert finding.faults == (
        Fault("issue_refund", "response_loss", agent="agent", invocation=1),
    )
    assert (finding.checks, finding.hypothesis) == (SAFETY.checks, SAFETY.hypothesis)
    assert broken.candidates[4].issues == ("check-1",)
    # The evidence shows the retry that refunded twice, and how a pass recovered.
    control, treatment = broken.candidates[4].evidence
    assert (control.outcome, treatment.outcome) == ("Passed", "Failed")
    assert (control.metrics["refunds"], treatment.metrics["refunds"]) == (1, 2)
    assert [e.kind for e in treatment.events].count("inject") == 1
    assert [(r.trial, r.arm, r.outcome) for r in broken.candidates[0].evidence] == [
        (1, "control", "Passed"),
        (1, "treatment", "Passed"),
    ]
    # The finding reproduces on its own, and the reconciling agent passes it.
    for variant, verdict in (("broken", "violation"), ("fixed", "passed")):
        workload, ops = builtin("refund", variant)
        result = asyncio.run(run(finding, workload, target="refund", operations=ops))
        assert result.verdict == verdict
    fixed = search(SAFETY, "fixed")
    assert (fixed.verdict, fixed.complete, len(fixed.candidates)) == (
        "passed",
        True,
        17,
    )
    assert fixed.findings == ()


def test_a_finding_needs_the_depth_that_reveals_it():
    async def fallback(s):
        async def value():
            return "ok"

        try:
            await s.read("get", value)
        except Injected:
            try:
                await s.read("backup", value)
            except Injected:
                return {"served": 0}
        return {"served": 1}

    faults = (Fault("get", "fail"),)
    checks = (Check("min", "served", 1),)
    shallow = probe(fallback, faults, checks, depth=1)
    assert (shallow.verdict, short(shallow)) == (
        "passed",
        [["passed", "fail get 1"], ["passed", "timeout get 1"]],
    )
    deep = probe(fallback, faults, checks)
    assert deep.verdict == "violation"
    assert short(deep)[2:] == [
        ["violation", "fail get 1", "fail backup 1"],
        ["violation", "fail get 1", "timeout backup 1"],
        ["violation", "timeout get 1", "fail backup 1"],
        ["violation", "timeout get 1", "timeout backup 1"],
    ]
    assert [len(f.faults) for f in deep.findings] == [2, 2, 2, 2]


def test_findings_are_minimal_so_a_superset_never_runs():
    async def notify(s):
        async def value():
            return "ok"

        try:
            await s.read("get", value)
        except Injected:
            s.mark("degraded")
        await s.call("tell", value)
        return {"count": 0}

    found = probe(notify, (Fault("get", "fail"),), (Check("max", "count", 0),))
    # Fail or time out the unguarded call: each is a finding on its own, so the
    # pairs that add a handled lookup failure to it are not minimal and never run.
    assert short(found) == [
        ["passed", "fail get 1"],
        ["passed", "timeout get 1"],
        ["violation", "fail tell 1"],
        ["violation", "timeout tell 1"],
    ]
    assert found.complete and found.candidates[2].issues == ("unhandled",)


def test_each_effect_goes_only_where_it_can_fire():
    async def mixed(s):
        async def value():
            return "ok"

        async def committed():
            return Receipt(True, True)

        async def refused():
            return Receipt(True, False)

        for op, action in (
            ("get", lambda: s.read("get", value)),
            ("post", lambda: s.write("post", committed)),
            ("post", lambda: s.write("post", refused)),
        ):
            try:
                await action()
            except Injected:
                s.mark(f"lost-{op}")
        return {"count": 0}

    found = probe(
        mixed,
        (Fault("get", "replace", value="stale"), Fault("post", "delay", ms=5)),
        (Check("max", "count", 0),),
        depth=1,
    )
    # Signals go everywhere they can fire; the definition's effects keep their
    # operation, and response_loss needs a commit.
    assert [
        (c.faults[0].kind, c.faults[0].operation, c.faults[0].invocation)
        for c in found.candidates
    ] == [
        ("fail", "get", 1),
        ("timeout", "get", 1),
        ("replace", "get", 1),
        ("fail", "post", 1),
        ("timeout", "post", 1),
        ("response_loss", "post", 1),
        ("delay", "post", 1),
        ("fail", "post", 2),
        ("timeout", "post", 2),
        ("delay", "post", 2),
    ]
    # Every fault fired: none of the candidates is incomplete.
    assert found.verdict == "passed" and found.complete


def test_a_custom_fault_is_explored_on_its_own_operation():
    async def stale(ctx):
        return "fail"

    async def scenario(s):
        async def value():
            return "ok"

        for op in ("get", "backup"):
            try:
                await s.read(op, value)
            except Injected:
                s.mark("lost")
        return {"count": 0}

    found = probe(
        scenario,
        (Fault("get", "stale"),),
        (Check("max", "count", 0),),
        depth=1,
        interventions={"stale": stale},
    )
    assert short(found) == [
        ["passed", "fail get 1"],
        ["passed", "timeout get 1"],
        ["passed", "stale get 1"],
        ["passed", "fail backup 1"],
        ["passed", "timeout backup 1"],
    ]


def test_the_budget_bounds_the_runs_and_leaves_the_search_incomplete():
    short_budget = search(SAFETY, "broken", budget=4)
    assert (len(short_budget.candidates), short_budget.complete) == (4, False)
    assert short_budget.verdict == "incomplete"
    found = search(SAFETY, "broken", budget=5)
    assert (found.verdict, found.complete) == ("violation", False)


def test_a_failing_control_ends_the_search_before_any_fault():
    async def over(s):
        return {"count": 2}

    found = probe(over, (Fault("get", "fail"),), (Check("max", "count", 1),))
    assert (found.control, found.verdict, found.candidates) == (
        "violation",
        "violation",
        (),
    )


def test_evidence_is_the_first_trial_that_shows_the_verdict():
    async def value():
        return "ok"

    async def late(s):
        try:
            await s.read("get", value)
        except Injected:
            if s.number == 1:
                s.mark("degraded")
            else:
                return {"zeta": 1, "count": 1}
        return {"zeta": 1, "count": 0}

    plan = Experiment(
        "probe",
        "probe",
        "Explore the probe.",
        (Fault("get", "fail"),),
        (Check("max", "count", 0),),
        trials=3,
    )
    found = asyncio.run(
        explore(plan, late, target="probe", operations={"get": "read"}, depth=1)
    )
    assert [(r.trial, r.arm, r.outcome) for r in found.candidates[0].evidence] == [
        (2, "control", "Passed"),
        (2, "treatment", "Failed"),
    ]
    row = found.document()["candidates"][0]["evidence"][1]
    assert list(row) == ["trial", "arm", "outcome", "issues", "metrics", "events"]
    assert list(row["metrics"]) == ["count", "zeta"]
    assert row["events"][1] == {
        "seq": 2,
        "kind": "inject",
        "name": "fail",
        "agent": "agent",
        "rule": 1,
    }

    async def avoids(s):
        # The treatment takes another path, so a fault on the lookup misses.
        if not s.treatment:
            await s.read("get", value)
        return {"count": 0}

    missed = probe(avoids, (Fault("get", "fail"),), (Check("max", "count", 0),))
    first = missed.candidates[0]
    assert (first.verdict, first.issues) == ("incomplete", ("miss-1",))
    assert [(r.arm, r.outcome) for r in first.evidence] == [
        ("control", "Passed"),
        ("treatment", "Not Exercised"),
    ]


@pytest.mark.parametrize("bad", [{"depth": 0}, {"depth": 17}, {"budget": 0}])
def test_depth_and_budget_are_bounded(bad):
    with pytest.raises(ValueError):
        search(SAFETY, "fixed", **bad)


def test_writing_an_exploration_replaces_its_findings_and_refuses_other_evidence(
    tmp_path,
):
    plan = Experiment.load(ROOT / "experiments/refund.json")
    report_exploration(search(plan, "fixed"), tmp_path)
    assert len(list(tmp_path.glob("finding-*.json"))) == 14
    finding = Experiment.load(tmp_path / "finding-14.json")
    assert finding.name == "refund-acknowledgement-loss-finding-14"
    report_exploration(search(plan, "fixed", depth=1), tmp_path)
    assert sorted(p.name for p in tmp_path.glob("finding-*.json")) == [
        "finding-1.json",
        "finding-2.json",
    ]
    document = json.loads((tmp_path / "explore.json").read_text(encoding="utf-8"))
    assert document["findings"] == [1, 2]
    # The report embeds the same document, with "<" escaped for the script element.
    page = (tmp_path / "explore.html").read_text(encoding="utf-8")
    embedded = page.split('id="perturb-data">', 1)[1].split("</script>", 1)[0]
    assert "<" not in embedded and json.loads(embedded) == document
    (tmp_path / "pool.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="pool.json"):
        report_exploration(search(plan, "fixed", depth=1), tmp_path)

import asyncio
import json
from dataclasses import astuple, replace
from pathlib import Path

import pytest
from contract import contract
from perturb import (
    Check,
    Experiment,
    Fault,
    Injected,
    Receipt,
    Treatments,
    VariedCall,
    explore,
    run,
)
from perturb.reporting import exit_code, read_exploration, report_exploration
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
SAFETY = Experiment.load(ROOT / "experiments/explore/refund.json")
ORDERS = Experiment.load(ROOT / "experiments/explore/cart.json")
# The exploration of the varying agent below; the .NET tests compare theirs to it.
VARIED = ROOT / "conformance/explore-varied.json"
PARALLEL_SEARCH = ROOT / "conformance/parallel-search.json"
HALT = json.loads((ROOT / "conformance/search-halt.json").read_bytes())


def test_parallel_search_halt(tmp_path, monkeypatch):
    import perturb.exploration as implementation

    plan = Experiment.load(ROOT / HALT["plan"])
    limit = implementation.RECORD_LIMIT
    documents = {}

    def run_case(case, parallel):
        recorded = []
        polls = 0

        def stop():
            nonlocal polls
            if recorded:
                polls += 1
            return len(recorded) == case.get("stop") or polls == case.get("stopPoll")

        return search(
            plan,
            "fixed",
            depth=HALT["depth"],
            budget=case.get("budget", 256),
            work=case.get("work"),
            parallel=parallel,
            progress=recorded.append,
            stop=stop,
        )

    whole = search(plan, "fixed", depth=1, work=8)
    for case in HALT["cases"]:
        name = case["name"]
        monkeypatch.setattr(implementation, "RECORD_LIMIT", case.get("limit", limit))
        serial, found = (run_case(case, n) for n in (1, 8))
        assert found.document() == serial.document(), name
        doc = documents[name] = found.document()
        assert doc.get("halt") == case.get("halt"), name
        assert found.complete == ("halt" not in case)
        assert found.work == case.get("work")
        assert found.stopped_at == case.get("stoppedAt")
        b = found.boundary
        assert (b.attempted, b.incompatible) == (
            case["attempted"],
            case["incompatible"],
        )
        pending = case["pending"]
        assert (b.budget, b.size, b.stopped) == (
            pending if "budget" in case else 0,
            pending if "limit" in case else 0,
            pending if "stop" in case else 0,
        )
        assert b.eligible == b.attempted + pending
        path = tmp_path / name / "explore.json"
        report_exploration(found, path.parent)
        saved = read_exploration(path)
        assert saved.document() == doc
        assert saved.examined == found.examined
        monkeypatch.setattr(implementation, "RECORD_LIMIT", limit)
        if not found.complete:
            resumed = search(
                plan,
                "fixed",
                depth=1,
                parallel=8,
                resume=path,
                work=None if found.work == 8 else 8,
            )
            assert resumed.document() == whole.document(), name
        if name == "work":
            assert search(plan, "fixed", depth=1, resume=path).document() == doc
            try:
                search(plan, "fixed", depth=1, resume=path, work=3)
            except ValueError as error:
                assert str(error) == HALT["resumeError"]
            else:
                raise AssertionError("Resumed below the verified proposal count")

    def refused(document, message):
        path = tmp_path / "edited.json"
        path.write_bytes(json.dumps(document).encode())
        try:
            read_exploration(path)
        except ValueError as error:
            assert str(error) == message
        else:
            raise AssertionError(f"Accepted a forged {document.get('halt')} cut")

    for edit in HALT["forgeries"]:
        document = {**documents[edit["case"]], **edit.get("set", {})}
        if "remove" in edit:
            del document[edit["remove"]]
        refused(document, HALT["haltError"])
    for invalid in HALT["invalidWork"]:
        refused({**documents["exact"], "work": invalid}, HALT["rangeError"])
        if invalid is not None:
            with pytest.raises(ValueError) as error:
                search(plan, "fixed", work=invalid)
            assert str(error.value) == HALT["rangeError"]
    with pytest.raises(ValueError, match="Only a perturb.dev/v3 exploration"):
        search(SAFETY, "fixed", work=1)


def test_parallel_search_halt_does_not_hide_a_duplicate_refund():
    plan = Experiment.load(ROOT / HALT["plan"])
    for variant, refunds in (("broken", 2), ("fixed", 1)):
        early = search(plan, variant, depth=1, work=6)
        assert (early.halt, early.verdict, early.findings) == ("work", "incomplete", ())
        found = search(plan, variant, depth=1, work=7, parallel=8)
        last = found.candidates[-1]
        assert last.faults[0].kind == "response_loss" and last.exposed == 1
        assert last.evidence[-1].metrics["refunds"] == refunds
        assert found.halt == "work"
        assert found.verdict == ("violation" if refunds == 2 else "incomplete")
        assert search(plan, variant, depth=1, work=8).verdict == (
            "violation" if refunds == 2 else "passed"
        )


def test_parallel_search_halt_bounds_an_already_stopped_drain(tmp_path):
    case = HALT["longStop"]

    async def reads(s):
        for _ in range(case["reads"]):
            try:
                await s.read("get", lambda: asyncio.sleep(0, "ok"))
            except Injected:
                pass
        return {"count": 0}

    def stopped(parallel):
        seen = []
        return asyncio.run(
            v3_search(
                reads,
                plan=replace(V3_READS, max_calls=64),
                depth=1,
                parallel=parallel,
                progress=seen.append,
                stop=lambda: bool(seen),
            )
        )

    found = stopped(8)
    assert found.document() == stopped(1).document()
    assert (found.halt, found.stopped_at) == ("stop", case["stoppedAt"])
    assert (found.boundary.stopped, found.boundary.incompatible) == (
        case["pending"],
        case["incompatible"],
    )
    report_exploration(found, tmp_path)
    assert read_exploration(tmp_path / "explore.json").document() == found.document()


def test_changed_requires_observation_even_for_a_failed_treatment():
    async def scenario(s):
        seen = await s.read("get", _healthy, replacement=lambda _: "healthy")
        return {"observed": int(seen == "healthy"), "reference": 1}

    async def _healthy():
        return "healthy"

    result = probe(
        scenario,
        (Fault("get", "replace", value="identical"),),
        (Check("changed", "observed", reference="reference"),),
    )
    assert result.verdict == "incomplete"
    assert [c.issues for c in result.candidates] == [
        ("unhandled",),
        ("unhandled",),
        ("missing-1",),
    ]
    assert all(c.treatments.failed == 0 for c in result.candidates)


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


def probe(scenario, faults, checks, trials=1, **kwargs):
    plan = Experiment(
        "probe", "probe", "Explore the probe.", faults, checks, trials=trials
    )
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


def named(exploration, verdict="violation"):
    return [
        [f"{f.kind} {f.operation} {f.agent} {f.invocation}" for f in c.faults]
        for c in exploration.candidates
        if c.verdict == verdict
    ]


def test_explore_finds_the_lost_update_by_holding_calls_inside_a_gather():
    broken = search(ORDERS, "broken")
    assert (broken.verdict, broken.complete, len(broken.candidates)) == (
        "violation",
        True,
        123,
    )
    assert named(broken) == [
        ["defer save add_tea 1"],
        # Two holds make an order that one cannot: tea loads after milk loads.
        ["defer load add_tea 1", "defer save add_milk 1"],
        ["fail save add_tea 1", "defer save add_tea 2"],
        ["timeout save add_tea 1", "defer save add_tea 2"],
    ]
    _, treatment = broken.candidates[6].evidence
    assert [
        (e.kind, e.name, e.agent) for e in treatment.events if e.kind != "mark"
    ] == [
        ("call", "load", "add_tea"),
        ("call", "save", "add_tea"),
        ("inject", "defer", "add_tea"),
        ("call", "load", "add_milk"),
        ("call", "save", "add_milk"),
        ("commit", "save", "add_milk"),
        ("commit", "save", "add_tea"),
    ]
    assert treatment.metrics == {"items": 1}
    # The first finding is the hand-written experiment: it fails the blind save
    # and the conditional save passes it.
    assert broken.findings[0].faults == (
        Fault("save", "defer", agent="add_tea", invocation=1),
    )
    for variant, verdict in (("broken", "violation"), ("fixed", "passed")):
        workload, ops = builtin("cart", variant)
        finding = broken.findings[0]
        result = asyncio.run(run(finding, workload, target="cart", operations=ops))
        assert result.verdict == verdict
    fixed = search(ORDERS, "fixed")
    assert (fixed.verdict, fixed.complete, len(fixed.candidates)) == (
        "passed",
        True,
        140,
    )


def test_defer_goes_only_where_another_member_could_go_first():
    async def scenario(s):
        async def tell():
            try:
                await s.call("tell", lambda: asyncio.sleep(0))
            except Injected:
                pass

        await tell()
        await s.gather(tell)
        await s.gather(tell, tell)
        return {"done": 1}

    # The definition's own defer adds nothing: exploration places defer itself.
    found = probe(
        scenario, (Fault("tell", "defer"),), (Check("min", "done", 1),), depth=1
    )
    assert short(found) == [
        ["passed", "fail tell 1"],
        ["passed", "timeout tell 1"],
        ["passed", "fail tell 2"],
        ["passed", "timeout tell 2"],
        ["passed", "fail tell 3"],
        ["passed", "timeout tell 3"],
        ["passed", "defer tell 3"],
        ["passed", "fail tell 4"],
        ["passed", "timeout tell 4"],
        ["passed", "defer tell 4"],
    ]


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


def test_unhandled_first_signal_cannot_implicate_an_unreached_fallback():
    failures = 0

    async def fallback(s):
        nonlocal failures

        async def value():
            return "ok"

        try:
            await s.read("get", value)
        except Injected as exc:
            if exc.kind == "fail":
                failures += 1
                # A varying agent tries the fallback once, then stops at the first fault.
                if failures > 1:
                    raise
                await s.read("backup", value)
        return {"served": 1}

    found = probe(fallback, (Fault("get", "timeout"),), (Check("min", "served", 1),))
    assert found.verdict == "incomplete" and not found.findings
    pairs = [c for c in found.candidates if len(c.faults) == 2]
    assert len(pairs) == 2
    for c in pairs:
        assert c.treatments == Treatments(0, 0, 1)
        assert c.evidence[1].issues == ("unhandled",)
        assert [e.rule for e in c.evidence[1].events if e.rule] == [1]


@pytest.mark.parametrize("varied", [False, True])
def test_exploration_without_a_common_site_is_not_a_pass(varied):
    async def scenario(s):
        if varied and s.number == 1:
            await s.call("tell", lambda: asyncio.sleep(0))
        return {"count": 0}

    found = probe(
        scenario, (Fault("tell", "fail"),), (Check("max", "count", 0),), trials=2
    )
    assert found.complete and found.control == "passed" and not found.candidates
    assert bool(found.varied) == varied
    assert (found.verdict, exit_code(found)) == ("incomplete", 3)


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
    assert (short_budget.verdict, exit_code(short_budget)) == ("incomplete", 3)
    found = search(SAFETY, "broken", budget=5)
    assert (found.verdict, found.complete, exit_code(found)) == ("violation", False, 1)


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


async def varies(s):
    """A scripted model that takes another path in some trials. It checks the
    policy (tell) in trial 2; it answers from memory, without the lookup (get),
    in the treatment of trial 2, as a sampled model may in any run; and when a
    refund (post) has no answer it reads the status (backup) before trying
    again, except in trial 3, where it retries blindly."""
    refunds = 0

    async def value():
        return "ok"

    async def refund():
        nonlocal refunds
        refunds += 1
        return Receipt(True, True)

    async def status():
        return "paid" if refunds else "missing"

    try:
        if not (s.treatment and s.number == 2):
            await s.read("get", value)
        if s.number == 2:
            await s.call("tell", value)
        try:
            await s.write("post", refund)
        except Injected:
            if s.number == 3 or await s.read("backup", status) == "missing":
                await s.write("post", refund)
    except Injected:
        s.mark("handoff")
    return {"count": refunds}


def test_an_agent_that_varies_is_explored_only_where_every_trial_goes():
    found = probe(
        varies,
        (Fault("post", "response_loss"),),
        (Check("max", "count", 1),),
        trials=3,
    )
    assert (found.verdict, found.complete) == ("violation", True)
    assert short(found) == [
        ["incomplete", "fail get 1"],
        ["incomplete", "timeout get 1"],
        ["passed", "fail post 1"],
        ["passed", "timeout post 1"],
        ["violation", "response_loss post 1"],
        ["passed", "fail post 1", "fail post 2"],
        ["passed", "fail post 1", "timeout post 2"],
        ["passed", "fail post 1", "response_loss post 2"],
        ["passed", "timeout post 1", "fail post 2"],
        ["passed", "timeout post 1", "timeout post 2"],
        ["passed", "timeout post 1", "response_loss post 2"],
    ]
    # The finding failed in one trial of three. The lookup's faults missed the
    # treatment that skipped it: counted as missed, not as passed, and the
    # candidates are incomplete and never extended.
    assert [astuple(c.treatments) for c in found.candidates[:5]] == [
        (2, 0, 1),
        (2, 0, 1),
        (3, 0, 0),
        (3, 0, 0),
        (2, 1, 0),
    ]
    assert [(r.trial, r.outcome) for r in found.candidates[4].evidence] == [
        (3, "Passed"),
        (3, "Failed"),
    ]
    # Calls only some trials made are listed, not explored: trial 2's policy
    # check, and the status read that trial 3 skips after each passing fault.
    assert found.varied == (
        VariedCall(0, "tell", "agent", 1, 1),
        VariedCall(3, "backup", "agent", 1, 2),
        VariedCall(4, "backup", "agent", 1, 2),
    )
    document = json.dumps(found.document(), indent=2) + "\n"
    assert document == VARIED.read_text(encoding="utf-8")


def test_a_control_that_fails_during_the_search_is_not_a_finding():
    controls = iter(range(1, 100))

    async def drifts(s):
        async def value():
            return "ok"

        try:
            await s.read("get", value)
        except Injected:
            s.mark("degraded")
        # Like a sampled model, it breaks the check once with no fault at all:
        # in the second control it runs, the first candidate's.
        if not s.treatment and next(controls) == 2:
            return {"count": 1}
        return {"count": 0}

    found = probe(drifts, (Fault("get", "fail"),), (Check("max", "count", 0),))
    assert short(found) == [["incomplete", "fail get 1"], ["passed", "timeout get 1"]]
    first = found.candidates[0]
    assert (first.issues, first.treatments) == (("check-1",), Treatments(0, 0, 0))
    assert [(r.arm, r.outcome) for r in first.evidence] == [("control", "Failed")]
    assert (found.verdict, found.findings) == ("incomplete", ())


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


def test_the_baseline_runs_only_the_definitions_controls():
    # The definition's own treatment would abort, which ends a run: the
    # baseline must not run it, or the second control never runs (#54).
    async def aborts_on_treatment(s):
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            await s.call("tell", lambda: asyncio.sleep(0, "ok"))
        return {"count": 0}

    async def fails(s):
        await s.read("get", lambda: asyncio.sleep(0, "ok"))
        return {"count": 1}

    plan = Experiment(
        "partial-baseline",
        "probe",
        "All planned controls must run before candidates are queued.",
        (Fault("get", "fail"),),
        (Check("max", "count", 0),),
        trials=2,
        max_calls=1,
    )

    def search(scenario):
        return asyncio.run(
            explore(
                plan,
                scenario,
                target="probe",
                operations={"get": "read", "tell": "call"},
                depth=1,
            )
        )

    found = search(aborts_on_treatment)
    assert [(r.trial, r.arm, r.outcome) for r in found.baseline] == [
        (1, "control", "Passed"),
        (2, "control", "Passed"),
    ]
    assert (found.control, found.verdict, found.complete) == (
        "passed",
        "incomplete",
        True,
    )
    assert [(c.faults[0].kind, c.verdict, c.issues) for c in found.candidates] == [
        ("fail", "incomplete", ("aborted",)),
        ("timeout", "incomplete", ("aborted",)),
    ]
    # Negative control: a control that fails still stops the search.
    failed = search(fails)
    assert (failed.control, failed.verdict, failed.candidates) == (
        "violation",
        "violation",
        (),
    )


def test_exploration_honors_perturb_stop_env(monkeypatch):
    monkeypatch.delenv("PERTURB_STOP", raising=False)
    calls = 0

    async def stop_after_first_candidate(s):
        nonlocal calls
        calls += 1
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
            await s.read("backup", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            pass
        if calls >= 4:
            monkeypatch.setenv("PERTURB_STOP", "1")
        return {"count": 0}

    found = probe(
        stop_after_first_candidate,
        (Fault("get", "fail"),),
        (Check("max", "count", 0),),
        depth=1,
    )
    assert found.control == "passed"
    assert not found.complete
    assert found.verdict == "incomplete"
    assert 1 <= len(found.candidates) < 4


def test_exploration_lazy_frontier_bounds_work_and_documents_incomplete_prefix():
    async def incomplete_prefix(s):
        failed_a = False
        missed_b = False
        failed_c = False
        for op in ("get", "backup", "tell"):
            try:
                if op == "tell":
                    await s.call(op, lambda: asyncio.sleep(0, "ok"))
                else:
                    await s.read(op, lambda: asyncio.sleep(0, "ok"))
            except Injected:
                if op == "get":
                    failed_a = True
                elif op == "backup":
                    missed_b = True
                elif op == "tell":
                    failed_c = True
        if missed_b and failed_c:
            return {"count": 2}
        if missed_b and not failed_a:
            return {}
        return {"count": 0}

    found = probe(
        incomplete_prefix,
        (Fault("get", "fail"),),
        (Check("max", "count", 0),),
        depth=3,
    )
    assert found.verdict == "violation"
    assert found.complete
    assert any(len(c.faults) == 3 for c in found.candidates if c.verdict == "violation")

    async def many_reads(s):
        for _ in range(32):
            try:
                await s.read("get", lambda: asyncio.sleep(0, "ok"))
            except Injected:
                pass
        return {"count": 0}

    bounded = probe(
        many_reads,
        (Fault("get", "replace", value="a"), Fault("get", "replace", value="b")),
        (Check("max", "count", 0),),
        depth=2,
        budget=16,
    )
    assert (len(bounded.candidates), bounded.complete, bounded.verdict) == (
        16,
        False,
        "incomplete",
    )


@pytest.mark.parametrize("parallel", [0, 65, -1, 1.5, True])
def test_parallel_must_be_an_integer_from_one_to_sixty_four(parallel):
    async def scenario(s):
        return {"count": 0}

    try:
        probe(
            scenario,
            (Fault("get", "fail"),),
            (Check("max", "count", 0),),
            parallel=parallel,
        )
    except ValueError as error:
        assert "parallel must be from 1 to 64" in str(error)
    else:
        raise AssertionError(f"Accepted invalid parallel setting {parallel!r}")


def test_parallel_overlaps_candidates_but_commits_in_proposal_order():
    async def scenario(s):
        nonlocal active, overlap
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        except Injected as injected:
            active += 1
            overlap = max(overlap, active)
            await asyncio.sleep(0.05 if injected.kind == "fail" else 0.001)
            completed.append(injected.kind)
            active -= 1
        return {"count": 0}

    active, overlap = 0, 0
    completed: list[str] = []
    found = probe(
        scenario,
        (Fault("get", "fail"),),
        (Check("max", "count", 0),),
        depth=1,
        parallel=2,
    )
    assert overlap == 2
    assert completed == ["timeout", "fail"]
    assert [candidate.faults[0].kind for candidate in found.candidates] == [
        "fail",
        "timeout",
    ]


def test_parallel_awaits_cancelled_siblings_after_candidate_error(monkeypatch):
    import perturb.exploration as implementation

    original = implementation._run
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def failing_run(design, *args, **kwargs):
        if kwargs.get("controls"):
            return await original(design, *args, **kwargs)
        if design.faults[0].kind == "fail":
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        await started.wait()
        raise RuntimeError("candidate worker failed")

    monkeypatch.setattr(implementation, "_run", failing_run)

    async def scenario(s):
        await s.read("get", lambda: asyncio.sleep(0, "ok"))
        return {"count": 0}

    with pytest.raises(RuntimeError, match="candidate worker failed"):
        probe(
            scenario,
            (Fault("get", "fail"),),
            (Check("max", "count", 0),),
            depth=1,
            parallel=2,
        )
    assert cancelled.is_set()


def test_parallel_revives_a_frontier_after_the_proposal_iterator_is_exhausted():
    async def scenario(s):
        for _ in range(2):
            try:
                await s.read("get", lambda: asyncio.sleep(0, "ok"))
            except Injected:
                pass
        return {"count": 0}

    found = probe(
        scenario,
        (Fault("get", "fail"),),
        (Check("max", "count", 0),),
        depth=2,
        parallel=64,
    )
    assert found.complete
    assert any(len(candidate.faults) == 2 for candidate in found.candidates)


@pytest.mark.parametrize("parallel", [5, 8])
def test_parallel_discards_a_prefetched_superset_at_commit_time(
    parallel, tmp_path, monkeypatch
):
    import perturb.exploration as implementation

    async def scenario(s):
        ledger: set[str] = set()

        async def first_write():
            ledger.add("first")
            return Receipt(len(ledger), True)

        async def second_write():
            ledger.add(f"second-{len(ledger)}")
            return Receipt(len(ledger), True)

        try:
            await s.write("post", first_write)
        except Injected:
            try:
                await s.write("post", first_write)
            except Injected:
                pass
        try:
            await s.write("post", second_write)
        except Injected:
            try:
                await s.write("post", second_write)
            except Injected:
                pass
        return {"posts": len(ledger)}

    plan = Experiment(
        "commit-superset",
        "probe",
        "The second write is not duplicated after a lost reply.",
        (Fault("post", "fail"),),
        (Check("max", "posts", 2),),
        **contract("perturb.dev/v3"),
    )

    def run_search(workers, **kwargs):
        return asyncio.run(
            explore(
                plan,
                scenario,
                target="probe",
                operations={"post": "write"},
                depth=2,
                parallel=workers,
                **kwargs,
            )
        )

    def compare(name, stop_at=None, **kwargs):
        def run(workers):
            if stop_at is None:
                return run_search(workers, **kwargs)
            progress = []
            result = run_search(
                workers,
                progress=progress.append,
                stop=lambda: len(progress) >= stop_at,
                **kwargs,
            )
            assert progress == list(range(1, stop_at + 1))
            return result

        serial = run(1)
        found = run(parallel)
        report_exploration(serial, tmp_path / name / "serial")
        report_exploration(found, tmp_path / name / "parallel")
        path = tmp_path / name / "parallel" / "explore.json"
        assert (
            path.read_bytes()
            == (tmp_path / name / "serial" / "explore.json").read_bytes()
        )
        assert read_exploration(path).boundary == found.boundary
        return found

    found = compare("full")
    assert found.verdict == "violation"
    assert found.boundary is not None and found.boundary.superset >= 1
    assert any(
        c.faults == (Fault("post", "response_loss", agent="agent", invocation=2),)
        for c in found.candidates
        if c.verdict == "violation"
    )
    assert not any(
        {f.kind for f in c.faults} == {"fail", "response_loss"}
        and any(f.invocation == 1 and f.kind == "fail" for f in c.faults)
        and any(f.invocation == 2 and f.kind == "response_loss" for f in c.faults)
        for c in found.candidates
    )

    # #6 is the finding. With five workers, its superset is already in
    # flight. Before #6 commits, neither outcome may affect the cut.
    for n in (5, 6, 7):
        budget = compare(f"budget-{n}", budget=n)
        assert budget.boundary.budget > 0
        assert budget.candidates == found.candidates[:n]
        assert (budget.boundary.superset > 0) == (n >= 6)
        stopped = compare(f"stop-{n}", stop_at=n)
        assert stopped.boundary.stopped == budget.boundary.budget
        assert stopped.boundary.superset == budget.boundary.superset

    both = compare("both", budget=6, stop_at=6)
    assert both.document() == run_search(1, budget=6).document()
    # Leave room for the fixed-width counts but not another candidate.
    limit = len(json.dumps(both.document(), separators=(",", ":"))) + 256
    monkeypatch.setattr(implementation, "RECORD_LIMIT", limit)
    sized = compare("size")
    assert len(sized.candidates) == 6
    assert sized.boundary.size == both.boundary.budget
    assert sized.boundary.superset == both.boundary.superset


def test_verified_parallel_resume_reuses_recorded_candidates_and_matches_bytes(
    tmp_path,
):
    vector = json.loads(PARALLEL_SEARCH.read_text(encoding="utf-8"))
    plan = Experiment.load(ROOT / vector["plan"])
    workload, operations = builtin(plan.target, vector["variant"])
    calls = [0]

    def counted(scenario):
        async def run(s):
            calls[0] += 1
            return await scenario(s)

        return run

    cut = asyncio.run(
        explore(
            plan,
            counted(workload),
            target=plan.target,
            operations=operations,
            variant=vector["variant"],
            depth=vector["depth"],
            budget=vector["cutBudget"],
            parallel=vector["serial"],
        )
    )
    assert len(cut.candidates) == vector["cutBudget"]
    cut_path = tmp_path / "cut" / "explore.json"
    report_exploration(cut, cut_path.parent)
    assert len(read_exploration(cut_path).candidates) == vector["cutBudget"]

    before_resume = calls[0]
    try:
        asyncio.run(
            explore(
                plan,
                counted(workload),
                target=plan.target,
                operations=operations,
                variant="broken",
                depth=vector["depth"],
                budget=vector["budget"],
                resume=cut_path,
            )
        )
    except ValueError as error:
        assert "variant differs" in str(error)
    else:
        raise AssertionError("Resumed another variant's search")
    assert calls[0] == before_resume

    resumed = asyncio.run(
        explore(
            plan,
            counted(workload),
            target=plan.target,
            operations=operations,
            variant=vector["variant"],
            depth=vector["depth"],
            budget=vector["budget"],
            parallel=vector["parallel"],
            resume=cut_path,
        )
    )
    assert len(resumed.candidates) == vector["candidates"]
    assert (
        calls[0] - before_resume
        == (vector["candidates"] - vector["cutBudget"]) * 2 * plan.trials
    )

    serial = asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=operations,
            variant=vector["variant"],
            depth=vector["depth"],
            budget=vector["budget"],
            parallel=vector["serial"],
        )
    )
    assert len(serial.candidates) == vector["candidates"]
    report_exploration(resumed, tmp_path / "resumed")
    report_exploration(serial, tmp_path / "serial")
    assert (tmp_path / "resumed" / "explore.json").read_bytes() == (
        tmp_path / "serial" / "explore.json"
    ).read_bytes()


V3_READS = Experiment(
    "reads",
    "probe",
    "Failed reads are handled.",
    (Fault("get", "fail"),),
    (Check("max", "count", 0),),
    **contract("perturb.dev/v3"),
)


async def four_reads(s):
    for _ in range(4):
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            pass
    return {"count": 0}


def v3_search(scenario=four_reads, plan=V3_READS, **kwargs):
    return explore(plan, scenario, target="probe", operations={"get": "read"}, **kwargs)


def place(fault):
    return (fault.kind, fault.invocation)


def hooked(monkeypatch, hook):
    """Run ``hook(fault)`` before each candidate's arms, outside its session."""
    import perturb.exploration as implementation

    original = implementation._run

    async def patched(design, *args, **kwargs):
        if not kwargs.get("controls"):
            await hook(place(design.faults[0]))
        return await original(design, *args, **kwargs)

    monkeypatch.setattr(implementation, "_run", patched)


@pytest.mark.parametrize("env", [False, True])
def test_a_stop_keeps_the_candidates_recorded_before_it_and_no_aborted_one(
    monkeypatch, env
):
    monkeypatch.delenv("PERTURB_STOP", raising=False)
    started: list = []
    recorded: list[int] = []
    stopping = False

    async def main():
        nonlocal stopping
        third, waiting = asyncio.Event(), asyncio.Event()

        def check():
            if len(recorded) == 2 and len(started) == 5:
                waiting.set()

        async def hook(fault):
            started.append(fault)
            check()
            if fault == ("fail", 2):
                await third.wait()

        def progress(count):
            recorded.append(count)
            check()

        hooked(monkeypatch, hook)
        search = asyncio.create_task(
            v3_search(depth=1, parallel=3, stop=lambda: stopping, progress=progress)
        )
        # The third candidate still runs, so only a search without a barrier
        # records the two before it.
        async with asyncio.timeout(5):
            await waiting.wait()
        if env:
            monkeypatch.setenv("PERTURB_STOP", "1")
        else:
            stopping = True
        third.set()
        return await search

    found = asyncio.run(main())
    assert [place(c.faults[0]) for c in found.candidates] == [
        ("fail", 1),
        ("timeout", 1),
    ]
    assert all(c.verdict == "passed" for c in found.candidates)
    assert len(started) == 5
    assert (found.complete, found.boundary.stopped) == (False, 6)


def test_a_stop_is_latched_and_starts_no_more_work():
    seen: list[int] = []
    asked = False

    def once():
        nonlocal asked
        if len(seen) == 1 and not asked:
            asked = True
            return True
        return False

    found = asyncio.run(v3_search(depth=1, stop=once, progress=seen.append))
    assert asked and seen == [1]
    assert (len(found.candidates), found.boundary.stopped) == (1, 7)


@pytest.mark.parametrize("parallel", [1, 3])
def test_a_stop_seen_once_by_a_running_candidate_stops_the_search(tmp_path, parallel):
    armed = True
    halt = False

    def once():
        nonlocal halt
        seen, halt = halt, False
        return seen

    async def scenario(s):
        nonlocal halt
        for _ in range(2):
            try:
                await s.read("get", lambda: asyncio.sleep(0, "ok"))
            except Injected:
                halt = halt or armed
        return {"count": 0}

    cut = asyncio.run(v3_search(scenario, depth=1, parallel=parallel, stop=once))
    assert not any("aborted" in c.issues for c in cut.candidates)
    assert cut.control == "passed" and not cut.complete
    armed = False
    report_exploration(cut, tmp_path / "cut")
    resumed = asyncio.run(
        v3_search(
            scenario,
            depth=1,
            parallel=parallel,
            resume=tmp_path / "cut" / "explore.json",
        )
    )
    whole = asyncio.run(v3_search(scenario, depth=1))
    assert whole.complete
    assert resumed.document() == whole.document()


@pytest.mark.parametrize("parallel", [1, 3])
def test_an_arm_the_scenario_aborts_is_recorded_when_nothing_stopped_the_search(
    parallel,
):
    async def scenario(s):
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            s.stop()
        return {"count": 0}

    found = asyncio.run(v3_search(scenario, depth=1, parallel=parallel))
    assert found.complete
    assert [(c.verdict, c.issues) for c in found.candidates] == [
        ("incomplete", ("aborted",)),
        ("incomplete", ("aborted",)),
    ]


@pytest.mark.parametrize("parallel", [1, 3])
@pytest.mark.parametrize("env", [False, True])
@pytest.mark.parametrize(
    ("ends", "late", "issue"),
    [
        ("defect", True, "infrastructure"),
        ("deadline", False, "deadline"),
        ("deadline", True, "deadline"),
        # The engine lets an abort win over an error raised while a stop holds.
        ("defect", False, None),
        ("read", False, None),
    ],
)
def test_only_an_arm_that_the_stop_aborted_is_dropped(
    monkeypatch, ends, late, issue, env, parallel
):
    """``late`` stops the search once the arm has ended, before its turn is over."""
    import perturb.exploration as implementation

    monkeypatch.delenv("PERTURB_STOP", raising=False)
    original = implementation._run
    stopping = False

    def halt():
        nonlocal stopping
        if env:
            monkeypatch.setenv("PERTURB_STOP", "1")
        else:
            stopping = True

    async def scenario(s):
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            if not late:
                halt()
            if ends == "deadline":
                await asyncio.sleep(5)
            if ends == "defect":
                raise RuntimeError("host defect") from None
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        return {"count": 0}

    async def patched(design, *args, **kwargs):
        if kwargs.get("controls"):
            return await original(design, *args, **kwargs)
        # Only the first candidate gets as far as its arms.
        if place(design.faults[0]) != ("fail", 1):
            await asyncio.Future()
        result = await original(design, *args, **kwargs)
        if late:
            halt()
        return result

    monkeypatch.setattr(implementation, "_run", patched)
    found = asyncio.run(
        v3_search(
            scenario,
            replace(V3_READS, deadline_ms=200),
            depth=1,
            parallel=parallel,
            stop=lambda: stopping,
        )
    )
    assert found.control == "passed" and not found.complete
    assert [(c.verdict, c.issues) for c in found.candidates] == (
        [] if issue is None else [("incomplete", (issue,))]
    )
    assert found.boundary is not None
    assert found.boundary.stopped == 2 - len(found.candidates)
    assert found.boundary.budget == found.boundary.size == 0


@pytest.mark.parametrize("cancels", [1, 2])
def test_cancelling_a_search_cancels_each_candidate_once_and_awaits_them(
    monkeypatch, cancels
):
    running: set = set()
    received: list = []
    cleaned: list = []

    async def main():
        ready = asyncio.Event()

        async def hook(fault):
            running.add(fault)
            if len(running) == 3:
                ready.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                received.append(fault)
                # A second cancel would end this cleanup early.
                await asyncio.sleep(0.03)
                cleaned.append(fault)
                raise

        hooked(monkeypatch, hook)
        search = asyncio.create_task(v3_search(depth=1, parallel=3))
        async with asyncio.timeout(5):
            await ready.wait()
        for _ in range(cancels):
            search.cancel()
            await asyncio.sleep(0.005)
            assert not search.done()
        with pytest.raises(asyncio.CancelledError):
            await search
        assert set(cleaned) == running
        assert len(asyncio.all_tasks()) == 1

    asyncio.run(main())
    assert len(received) == len(cleaned) == 3


def test_resume_restarts_a_baseline_that_a_stop_ended(tmp_path):
    cut = asyncio.run(v3_search(depth=1, stop=lambda: True))
    assert (cut.control, cut.candidates) == ("incomplete", ())
    report_exploration(cut, tmp_path / "cut")
    resumed = asyncio.run(
        v3_search(depth=1, parallel=3, resume=tmp_path / "cut" / "explore.json")
    )
    whole = asyncio.run(v3_search(depth=1))
    assert whole.verdict == "passed"
    assert resumed.document() == whole.document()


@pytest.mark.parametrize(
    ("ends", "control", "issues"),
    [
        ("violated", "violation", ("check-1",)),
        ("missing", "incomplete", ("missing-1",)),
        ("defect", "incomplete", ("infrastructure",)),
        ("deadline", "incomplete", ("deadline",)),
    ],
)
def test_resume_does_not_rerun_a_baseline_that_no_stop_ended(
    tmp_path, ends, control, issues
):
    arms = 0

    async def scenario(s):
        nonlocal arms
        arms += 1
        if ends == "defect":
            raise RuntimeError("host defect")
        if ends == "deadline":
            await asyncio.sleep(5)
        return {} if ends == "missing" else {"count": 1}

    plan = replace(V3_READS, deadline_ms=100) if ends == "deadline" else V3_READS
    saved = asyncio.run(v3_search(scenario, plan))
    assert (saved.control, arms) == (control, 1)
    assert saved.baseline[0].issues == issues
    report_exploration(saved, tmp_path / "saved")
    resumed = asyncio.run(
        v3_search(
            scenario, plan, budget=300, resume=tmp_path / "saved" / "explore.json"
        )
    )
    assert arms == 1
    assert resumed.document() == saved.document()


@pytest.mark.parametrize("room", [0, 1])
def test_resume_with_a_longer_budget_cuts_where_a_whole_search_would(
    tmp_path, monkeypatch, room
):
    import perturb.exploration as implementation

    def compact(found):
        return len(json.dumps(found.document(), separators=(",", ":")))

    async def two_trials(s):
        if s.number == 2:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        return await four_reads(s)

    plan = replace(V3_READS, trials=2)

    def run_search(**kwargs):
        return asyncio.run(v3_search(two_trials, plan, **kwargs))

    # Find the least limit at which a one-digit budget records five candidates.
    full = run_search(budget=5)
    low, high = compact(full), compact(full) + 1024
    while low < high:
        middle = (low + high) // 2
        monkeypatch.setattr(implementation, "RECORD_LIMIT", middle)
        if len(run_search(budget=5).candidates) == 5:
            high = middle
        else:
            low = middle + 1
    # A two-digit budget takes one byte more.
    monkeypatch.setattr(implementation, "RECORD_LIMIT", low + room)
    cut = run_search(budget=5)
    assert (len(cut.candidates), cut.boundary.size) == (5, 0)
    report_exploration(cut, tmp_path / "cut")
    whole = run_search(budget=10)
    assert len(whole.candidates) == 4 + room
    assert whole.boundary.size > 0
    resumed = run_search(budget=10, resume=tmp_path / "cut" / "explore.json")
    assert resumed.document() == whole.document()
    report_exploration(resumed, tmp_path / "resumed")
    assert (
        read_exploration(tmp_path / "resumed" / "explore.json").boundary
        == whole.boundary
    )

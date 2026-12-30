"""Comparing the findings of two explorations of one definition (ADR 0039)."""

import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from functools import cache
from pathlib import Path
from xml.etree import ElementTree as ET

from perturb import Check, Experiment, Fault, Injected, explore
from perturb.exploration import Candidate, VariedCall
from perturb.model import V3
from perturb.reporting import (
    _exploration_junit,
    compare_searches,
    read_exploration,
    report_exploration,
    report_search_comparison,
    search_lines,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "experiments/explore/refund-gate.json"
INFLIGHT = ROOT / "experiments/attempts/inflight.json"
CANARY = ROOT / "experiments/compare/canary.json"
ROLLOUT = ROOT / "experiments/compare/canary-rollout.json"
LOST = {
    "operation": "issue_refund",
    "kind": "response_loss",
    "agent": "agent",
    "invocation": 1,
}


@cache
def _search(variant, budget=256, plan=None, depth=2):
    plan = plan or Experiment.load(GATE)
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=variant,
            budget=budget,
            depth=depth,
        )
    )


def _sets(changes):
    """Each change's faults, briefly."""
    return [
        " + ".join(
            f"{f['kind']} {f['operation']} {f['invocation']}" for f in c["faults"]
        )
        for c in changes
    ]


def _edited(search, edit):
    """The search with ``edit`` applied to each candidate, in memory."""
    return replace(search, candidates=tuple(edit(c) for c in search.candidates))


def _named(candidate):
    return " + ".join(
        f"{f.kind} {f.operation} {f.invocation}" for f in candidate.faults
    )


def _verified(tmp_path, name, exploration):
    """The exploration as a reader verifies it from its explore.json."""
    report_exploration(exploration, tmp_path / name)
    return read_exploration(tmp_path / name / "explore.json")


def test_a_new_finding_fails_and_a_fixed_one_passes(tmp_path):
    fixed, broken = _search("fixed"), _search("broken")
    assert (fixed.verdict, broken.verdict) == ("passed", "violation")
    # One side as written and verified, the other in memory: the redacted
    # hypothesis of a written exploration still matches.
    regressed = compare_searches(fixed, _verified(tmp_path, "broken", broken))
    assert regressed["verdict"] == "violation"
    assert regressed["new"] == [
        {
            "finding": 1,
            "faults": [LOST],
            "issues": ["check-1"],
            "before": "passed",
            "after": "violation",
        }
    ]
    assert regressed["persisting"] == regressed["fixed"] == []
    improved = compare_searches(broken, _verified(tmp_path, "fixed", fixed))
    assert improved["verdict"] == "passed"
    assert improved["new"] == []
    assert [(c["faults"], c["before"], c["after"]) for c in improved["fixed"]] == [
        ([LOST], "violation", "passed")
    ]


def test_a_known_finding_does_not_fail_the_comparison():
    broken = _search("broken")
    known = compare_searches(broken, broken)
    assert (known["verdict"], known["new"], known["fixed"]) == ("passed", [], [])
    assert [c["faults"] for c in known["persisting"]] == [[LOST]]
    # The later search still fails on its own.
    assert known["after"]["verdict"] == "violation"


def test_a_finding_a_cut_earlier_search_never_ran_is_unsearched():
    # A budget of 2 stops the earlier search before the lost reply, so it
    # cannot say whether the later finding is new.
    early = _search("fixed", budget=2)
    assert not early.complete and len(early.candidates) == 2
    change = compare_searches(early, _search("broken"))
    assert change["verdict"] == "incomplete"
    assert change["new"] == []
    assert [c["before"] for c in change["unsearched"]] == ["not run"]
    assert change["reasons"] == [
        "the earlier search could not cover 1 later finding: explore the baseline "
        "again with the same depth, budget and kinds"
    ]
    # Negative control: the complete earlier search calls it new.
    assert compare_searches(_search("fixed"), _search("broken"))["verdict"] == (
        "violation"
    )


def test_a_superset_of_an_earlier_finding_is_masked_not_new():
    # The fixed agent retries a failed notification once. Two failures in a row
    # still break check-1, which the broken agent's search never ran: each pair
    # contains one of its findings.
    plan = Experiment.load(CANARY)
    broken, fixed = _search("broken", plan=plan), _search("fixed", plan=plan)
    change = compare_searches(broken, fixed)
    assert change["verdict"] == "passed"
    assert change["new"] == change["unsearched"] == change["lost"] == []
    assert [(m["by"], m["before"], m["issues"]) for m in change["masked"]] == [
        ([1], "not run", ["check-1"]),
        ([1], "not run", ["check-1"]),
        ([2], "not run", ["check-1"]),
        ([2], "not run", ["check-1"]),
    ]
    assert _sets(change["fixed"]) == ["fail notify 1", "timeout notify 1"]
    assert search_lines(change)[1] == (
        "  masked finding-1: fail on notify #1 by agent then fail on notify #2 "
        "by agent (by finding-1 before): check-1"
    )
    # A masked finding that breaks a check none of its earlier findings broke
    # leaves the comparison incomplete.
    first = next(c for c in fixed.candidates if c.verdict == "violation")
    other = _edited(
        fixed, lambda c: replace(c, issues=("check-2",)) if c is first else c
    )
    hidden = compare_searches(broken, other)
    assert hidden["verdict"] == "incomplete"
    assert hidden["reasons"] == [
        "1 later finding breaks another check than the findings that hid it"
    ]
    # Every earlier finding inside the set counts: one on the second call that
    # broke check-2 explains it.
    second = Candidate(
        (Fault("notify", "fail", agent="agent", invocation=2),),
        "violation",
        ("check-2",),
    )
    both = replace(broken, candidates=(*broken.candidates, second))
    explained = compare_searches(both, other)
    assert explained["masked"][0]["by"] == [1, 3]
    assert (explained["verdict"], explained["reasons"]) == ("passed", [])


def test_a_masked_finding_of_another_check_is_a_reason_but_a_new_one_fails():
    # The issue's example: fixing the in-flight agent exposes four pairs the
    # broken agent's search skipped, which break check-1 where its findings
    # broke check-4, and two findings on a call it never made.
    plan = Experiment.load(INFLIGHT)
    change = compare_searches(_search("broken", plan=plan), _search("fixed", plan=plan))
    assert change["verdict"] == "violation"
    assert _sets(change["new"]) == ["fail refund_status 1", "timeout refund_status 1"]
    assert [m["by"] for m in change["masked"]] == [[1], [1], [2], [2]]
    assert change["reasons"] == [
        "4 later findings break another check than the findings that hid them"
    ]


def test_a_known_fault_set_that_breaks_another_check_is_new():
    broken = _search("broken", plan=Experiment.load(CANARY))
    first = next(c for c in broken.candidates if c.verdict == "violation")
    more = _edited(
        broken,
        lambda c: replace(c, issues=("check-1", "check-2")) if c is first else c,
    )
    change = compare_searches(broken, more)
    assert change["verdict"] == "violation"
    assert [(c["before"], c["issues"]) for c in change["new"]] == [
        ("violation", ["check-1", "check-2"])
    ]
    assert len(change["persisting"]) == 1
    # Negative control: breaking fewer checks is still the known finding.
    fewer = compare_searches(more, broken)
    assert (fewer["verdict"], len(fewer["persisting"]), fewer["new"]) == (
        "passed",
        2,
        [],
    )


def test_a_finding_the_earlier_search_could_not_reach_is_unsearched():
    plan = Experiment.load(INFLIGHT)
    shallow, deep = _search("fixed", plan=plan, depth=1), _search("fixed", plan=plan)
    change = compare_searches(shallow, deep)
    assert change["verdict"] == "incomplete"
    assert _sets(change["unsearched"]) == [
        "fail refund 1 + fail refund 2",
        "fail refund 1 + timeout refund 2",
        "timeout refund 1 + fail refund 2",
        "timeout refund 1 + timeout refund 2",
    ]
    assert (change["new"], len(change["persisting"])) == ([], 2)
    assert change["reasons"] == [
        "the earlier search could not cover 4 later findings: explore the baseline "
        "again with the same depth, budget and kinds"
    ]
    # Negative control: had the earlier search gone as deep, they are new.
    deeper = replace(shallow, depth=2)
    assert len(compare_searches(deeper, deep)["new"]) == 4
    # An earlier candidate that did not finish could not be extended: the
    # findings that contain it are unsearched, the others stay new.
    stalled = _edited(
        deeper,
        lambda c: (
            replace(c, verdict="incomplete") if _named(c) == "fail refund 1" else c
        ),
    )
    split = compare_searches(stalled, deep)
    assert _sets(split["unsearched"]) == [
        "fail refund 1 + fail refund 2",
        "fail refund 1 + timeout refund 2",
    ]
    assert len(split["new"]) == 2
    # So is a finding whose own set the earlier search left incomplete.
    pair = next(c for c in deep.candidates if len(c.faults) == 2)
    ran = replace(
        deeper,
        candidates=(*deeper.candidates, Candidate(pair.faults, "incomplete", ())),
    )
    assert [c["before"] for c in compare_searches(ran, deep)["unsearched"]] == [
        "incomplete"
    ]
    # And one with a kind the earlier search had not registered.
    assert deep.boundary is not None and deeper.boundary is not None
    cut = replace(
        deep,
        candidates=tuple(
            replace(c, faults=(c.faults[0], replace(c.faults[1], kind="cut")))
            if c is pair
            else c
            for c in deep.candidates
        ),
        registered=replace(deep.registered, kinds={"cut": "response"}),
    )
    assert _sets(compare_searches(deeper, cut)["unsearched"]) == [
        "fail refund 1 + cut refund 2"
    ]
    known = replace(
        deeper, registered=replace(deeper.registered, kinds={"cut": "response"})
    )
    assert compare_searches(known, cut)["unsearched"] == []


def test_a_call_the_later_search_makes_only_sometimes_is_lost(tmp_path):
    # Every second request of the fixed agent goes to the new payments API, so
    # the refund the broken agent's search placed faults on varies.
    plan = Experiment.load(ROLLOUT)
    broken, fixed = _search("broken", plan=plan), _search("fixed", plan=plan)
    change = report_search_comparison(broken, fixed, tmp_path / "changes")
    assert change["verdict"] == "incomplete"
    assert change["lost"] == [
        {
            "faults": [],
            "operation": "issue_refund",
            "agent": "agent",
            "invocation": 1,
            "trials": 1,
        }
    ]
    assert change["reasons"] == ["1 call that the earlier search covered now varies"]
    assert search_lines(change)[-2:] == [
        "  lost: issue_refund #1 by agent (made in only 1 later trial)",
        "  1 call that the earlier search covered now varies",
    ]
    suite = ET.parse(tmp_path / "changes" / "changes.xml").getroot()
    assert [suite.get(k) for k in ("tests", "failures", "errors", "skipped")] == [
        "8",
        "0",
        "2",
        "4",
    ]
    assert [e.get("message") for e in suite.iter() if e.tag != "testcase"][1:] == [
        "incomplete",
        "masked",
        "masked",
        "masked",
        "masked",
        "lost",
    ]
    # A call counts after the same fault set: one the earlier search extended,
    # not one it found.
    assert broken.boundary is not None
    after = {_named(c): n for n, c in enumerate(broken.candidates, 1)}
    extended = replace(
        broken,
        varied=(VariedCall(after["fail issue_refund 1"], "notify", "agent", 1, 1),),
    )
    assert compare_searches(broken, extended)["lost"] == [
        {
            "faults": [
                {
                    "operation": "issue_refund",
                    "kind": "fail",
                    "agent": "agent",
                    "invocation": 1,
                }
            ],
            "operation": "notify",
            "agent": "agent",
            "invocation": 1,
            "trials": 1,
        }
    ]
    found = replace(
        broken, varied=(VariedCall(after["fail notify 1"], "notify", "agent", 2, 1),)
    )
    assert compare_searches(broken, found)["lost"] == []


def test_a_call_the_later_agent_no_longer_makes_is_not_lost():
    # The v1 checks judge the end state, which the broken in-flight agent keeps
    # without its status read; its findings on that read are unresolved.
    source = json.loads(INFLIGHT.with_name("inflight-v1.json").read_bytes())
    plan = Experiment.parse({**source, "apiVersion": "perturb.dev/v3alpha1"})
    change = compare_searches(
        _search("fixed", plan=plan, depth=1), _search("broken", plan=plan, depth=1)
    )
    assert (change["verdict"], change["lost"], change["new"]) == ("passed", [], [])
    assert [
        (c["faults"][0]["operation"], c["after"]) for c in change["unresolved"]
    ] == [
        ("refund_status", "not run"),
        ("refund_status", "not run"),
    ]


def test_a_cut_later_search_cannot_vouch_for_what_it_did_not_run():
    cut = _search("broken", budget=2)
    change = compare_searches(_search("broken"), cut)
    assert change["verdict"] == "incomplete"
    assert change["new"] == change["persisting"] == []
    assert [(c["faults"], c["after"]) for c in change["unresolved"]] == [
        ([LOST], "not run")
    ]
    assert change["reasons"] == ["the budget or a stop ended the later search"]
    # Negative control: the same search with the budget it needs is complete.
    assert compare_searches(_search("broken"), _search("fixed"))["reasons"] == []


def test_a_later_control_that_fails_fails_the_comparison():
    strict = replace(Experiment.load(GATE), checks=(Check("max", "refunds", limit=0),))
    failing = _search("fixed", plan=strict)
    assert (failing.control, failing.candidates) == ("violation", ())
    change = compare_searches(failing, failing)
    assert change["verdict"] == "violation"
    assert change["reasons"] == [
        "the later control is violation: the control must pass to explore"
    ]


def _refused(call, text):
    """The ValueError message of a call that must refuse its input."""
    try:
        call()
    except ValueError as error:
        assert text in str(error), error
        return
    raise AssertionError(f"accepted what it must refuse: {text}")


def test_searches_of_different_definitions_are_refused():
    other = replace(Experiment.load(GATE), seed=43)
    _refused(
        lambda: compare_searches(_search("fixed"), _search("fixed", plan=other)),
        "same executable experiment definition",
    )


def test_the_report_fails_a_new_finding_in_junit_and_never_mixes_folders(tmp_path):
    change = report_search_comparison(
        _search("fixed"), _search("broken"), tmp_path / "changes"
    )
    written = json.loads((tmp_path / "changes" / "changes.json").read_bytes())
    assert written == json.loads(json.dumps(change))
    suite = ET.parse(tmp_path / "changes" / "changes.xml").getroot()
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == (
        "2",
        "1",
        "0",
    )
    [failed] = suite.findall("testcase/failure/..")
    assert failed.get("name") == "response_loss on issue_refund #1 by agent"
    assert search_lines(change)[1:] == [
        "  new finding-1: response_loss on issue_refund #1 by agent "
        "(before: passed): check-1"
    ]
    report_exploration(_search("broken"), tmp_path / "search")
    _refused(
        lambda: report_search_comparison(
            _search("fixed"), _search("broken"), tmp_path / "search"
        ),
        "holds explore.json",
    )
    # Another kind of output in a reused folder removes the stale comparison.
    report_exploration(_search("broken"), tmp_path / "changes")
    assert not (tmp_path / "changes" / "changes.json").exists()
    assert not (tmp_path / "changes" / "changes.xml").exists()
    assert not (tmp_path / "changes" / "changes.html").exists()


def _suite(text):
    """A JUnit report's counts, then each testcase's name and outcome."""
    suite = ET.fromstring(text.encode("utf-8"))
    counts = tuple(suite.get(k) for k in ("tests", "failures", "errors", "skipped"))
    cases = [
        (case.get("name"), *((o.tag, o.get("message"), o.text) for o in case))
        for case in suite.findall("testcase")
    ]
    return counts, cases


def test_an_exploration_report_fails_each_finding_in_junit(tmp_path):
    report_exploration(_search("broken"), tmp_path / "broken")
    written = tmp_path / "broken" / "junit.xml"
    assert written.exists()
    assert _suite(written.read_text(encoding="utf-8")) == (
        ("2", "1", "0", "0"),
        [
            ("search",),
            (
                "response_loss on issue_refund #1 by agent",
                ("failure", "finding-1.json", "check-1"),
            ),
        ],
    )
    # Negative control: the fixed agent passes every candidate, and nothing fails.
    report_exploration(_search("fixed"), tmp_path / "fixed")
    written = tmp_path / "fixed" / "junit.xml"
    assert written.exists()
    assert _suite(written.read_text(encoding="utf-8")) == (
        ("1", "0", "0", "0"),
        [("search",)],
    )


def test_an_exploration_junit_errs_when_the_search_cannot_vouch():
    def search(e):
        (_, failures, errors, _), cases = _suite(_exploration_junit(e))
        return failures, errors, cases[0]

    fixed = _search("fixed")
    cut = _search("broken", budget=2)
    assert search(cut) == (
        "0",
        "1",
        ("search", ("error", "incomplete", "the budget or a stop ended the search")),
    )
    assert fixed.boundary is not None
    sized = replace(fixed, complete=False, boundary=replace(fixed.boundary, size=1))
    still = _edited(fixed, lambda c: replace(c, verdict="ineffective"))
    stalled = _edited(fixed, lambda c: replace(c, verdict="incomplete"))
    empty = replace(fixed, candidates=())
    count = len(fixed.candidates)
    for e, reason in (
        (sized, "the size of explore.json ended the search"),
        (still, "every candidate changed nothing"),
        (stalled, f"{count} candidates did not finish with evidence"),
        (empty, "the search ran no candidate"),
    ):
        assert search(e) == ("0", "1", ("search", ("error", "incomplete", reason)))
    strict = replace(Experiment.load(GATE), checks=(Check("max", "refunds", limit=0),))
    failing = _search("fixed", plan=strict)
    assert search(failing) == (
        "1",
        "0",
        (
            "search",
            (
                "failure",
                "violation",
                "the control is violation: the control must pass to explore",
            ),
        ),
    )
    # Negative control: a complete search vouches, and the report fails exactly
    # when the command lines exit 1 and errs whenever they exit 3.
    assert search(fixed) == ("0", "0", ("search",))
    for e in (_search("broken"), fixed, cut, sized, still, stalled, empty, failing):
        _, failures, errors, _ = _suite(_exploration_junit(e))[0]
        assert (failures != "0") == (e.verdict == "violation"), e.verdict
        assert (errors != "0") == (e.verdict == "incomplete"), e.verdict


def test_the_comparison_page_embeds_the_document_it_states(tmp_path):
    change = report_search_comparison(
        _search("fixed"), _search("broken"), tmp_path / "changes"
    )
    written = tmp_path / "changes" / "changes.html"
    assert written.exists()
    page = written.read_text(encoding="utf-8")
    marker = '<script type="application/json" id="perturb-data">'
    assert page.count(marker) == 1 and "__PERTURB_DATA__" not in page
    start = page.index(marker) + len(marker)
    embedded = json.loads(page[start : page.index("</script>", start)])
    assert embedded == json.loads(json.dumps(change))
    # Negative control: another comparison embeds another document.
    other = report_search_comparison(
        _search("broken"), _search("fixed"), tmp_path / "other"
    )
    assert other != change
    page = (tmp_path / "other" / "changes.html").read_text(encoding="utf-8")
    start = page.index(marker) + len(marker)
    assert json.loads(page[start : page.index("</script>", start)]) == json.loads(
        json.dumps(other)
    )


def test_the_command_line_exits_by_the_comparison(tmp_path):
    for variant in ("broken", "fixed"):
        report_exploration(_search(variant), tmp_path / variant)

    def compare(before, after):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "perturb.cli",
                "compare-search",
                tmp_path / before / "explore.json",
                tmp_path / after / "explore.json",
                "--out",
                tmp_path / f"{before}-{after}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    assert compare("fixed", "broken").returncode == 1
    assert compare("broken", "fixed").returncode == 0
    assert compare("broken", "broken").returncode == 0


_LOOK = {"operation": "look", "kind": "fail", "agent": "agent", "invocation": 1}


def _told(looks, retries, shaken=None):
    """A search of an agent that looks ``looks`` times, then tells, and tells
    again up to ``retries`` times while telling fails, or ``shaken`` times once
    a look failed, for a definition whose fail on tell lasts two calls."""

    async def scenario(s):
        tries = retries
        for _ in range(looks):
            try:
                await s.call("look", lambda: asyncio.sleep(0))
            except Injected:
                tries = retries if shaken is None else shaken
        for _ in range(tries + 1):
            try:
                await s.call("tell", lambda: asyncio.sleep(0))
                return {"told": 1}
            except Injected:
                pass
        return {"told": 0}

    plan = Experiment(
        "told",
        "probe",
        "A failed tell is told again.",
        (Fault("look", "fail"), Fault("tell", "fail", limit=2)),
        (Check("min", "told", 1),),
        trials=1,
        api_version=V3,
    )
    operations = {"look": "call", "tell": "call"}
    return asyncio.run(explore(plan, scenario, target="probe", operations=operations))


def test_a_failure_that_lasts_is_masked_by_the_fail_it_contains():
    """#76: the agent that never tells again fails the fail at its tell, so
    its search skips the failure that lasts from that call; the agent that
    tells again passes that fail and fails the failure that lasts, which the
    comparison takes as masked, not new."""
    lasting = [
        {"operation": "tell", "kind": "fail", "agent": "agent", "start": 1, "limit": 2}
    ]
    change = compare_searches(_told(0, 0), _told(0, 1))
    assert [
        (m["faults"], m["by"]) for m in change["masked"] if m["faults"] == lasting
    ] == [(lasting, [1])]
    assert change["new"] == []
    assert change["verdict"] == "passed"
    # Negative control: an earlier agent that looked first listed its tell at
    # call 2, so it never skipped a failure that lasts from call 1.
    moved = compare_searches(_told(1, 0), _told(0, 1))
    assert [n["faults"] for n in moved["new"]] == [lasting]
    assert moved["verdict"] == "violation"


def test_a_failure_that_lasts_after_a_fault_is_masked_by_the_fail_it_contains():
    """#76: after a failed look the earlier agent never tells again, so its
    search finds the fail at its tell there and skips the failure that lasts
    from that call; the later agent tells once more and fails only the failure
    that lasts, found after the same look."""
    change = compare_searches(_told(1, 2, 0), _told(1, 2, 1))
    lasting = {
        "operation": "tell",
        "kind": "fail",
        "agent": "agent",
        "start": 2,
        "limit": 2,
    }
    assert [(m["faults"], m["by"]) for m in change["masked"]] == [
        ([{**_LOOK, "kind": kind}, lasting], [by])
        for kind, by in (("fail", 1), ("timeout", 3))
    ]
    assert change["new"] == []
    assert change["verdict"] == "passed"

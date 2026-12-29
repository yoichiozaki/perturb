"""Comparing the findings of two explorations of one definition (ADR 0039)."""

import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from functools import cache
from pathlib import Path
from xml.etree import ElementTree as ET

from perturb import Check, Experiment, explore
from perturb.reporting import (
    compare_searches,
    read_exploration,
    report_exploration,
    report_search_comparison,
    search_lines,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "experiments/explore/refund-gate.json"
LOST = {
    "operation": "issue_refund",
    "kind": "response_loss",
    "agent": "agent",
    "invocation": 1,
}


@cache
def _search(variant, budget=256, plan=None):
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
        )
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


def test_a_finding_the_earlier_search_never_ran_is_new():
    # A budget of 2 stops the earlier search before the lost reply.
    early = _search("fixed", budget=2)
    assert not early.complete and len(early.candidates) == 2
    change = compare_searches(early, _search("broken"))
    assert change["verdict"] == "violation"
    assert [c["before"] for c in change["new"]] == ["not run"]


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

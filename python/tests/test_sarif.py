"""SARIF 2.1.0 beside junit.xml and changes.xml (ADR 0082)."""

import asyncio
import json
import subprocess
import sys
from dataclasses import replace

import pytest
from contract import under
from perturb import Check, Experiment, run
from perturb.reporting import (
    _artifact_uri,
    report,
    report_exploration,
    report_search_comparison,
)
from perturb.scenarios import builtin
from test_compare_search import GATE, INFLIGHT, ROLLOUT, ROOT, _search
from test_sampling import _run

REFUND = ROOT / "experiments/refund.json"
RULES = [
    "violation",
    "finding",
    "new",
    "incomplete",
    "unsearched",
    "lost",
    "unresolved",
    "persisting",
    "masked",
    "assurance",
    "moved",
]


def _refund(variant):
    plan = Experiment.load(REFUND)
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        run(plan, workload, target=plan.target, operations=ops, variant=variant)
    )


def _results(path, uri="experiments/refund.json"):
    """Each result of a SARIF log as rule, level and message, after checking
    the log's frame, its fixed rules and that every result is located at
    ``uri``."""
    log = json.loads(path.read_bytes())
    assert (log["$schema"], log["version"]) == (
        "https://json.schemastore.org/sarif-2.1.0.json",
        "2.1.0",
    )
    [only] = log["runs"]
    driver = only["tool"]["driver"]
    assert driver["name"] == "Perturb"
    assert [r["id"] for r in driver["rules"]] == RULES
    for result in only["results"]:
        assert result["ruleIndex"] == RULES.index(result["ruleId"])
        [location] = result["locations"]
        assert location["physicalLocation"] == {
            "artifactLocation": {"uri": uri},
            "region": {"startLine": 1},
        }
    return [(r["ruleId"], r["level"], r["message"]["text"]) for r in only["results"]]


def test_a_failed_arm_is_an_error_and_a_passing_run_has_no_result(tmp_path):
    report(_refund("broken"), tmp_path / "broken", sarif="experiments/refund.json")
    assert _results(tmp_path / "broken" / "report.sarif") == [
        (
            "violation",
            "error",
            f"refund-acknowledgement-loss: trial {n} treatment: Failed check-1 "
            "(max refunds 1, observed 2)",
        )
        for n in (1, 2, 3)
    ]
    report(_refund("fixed"), tmp_path / "fixed", sarif="experiments/refund.json")
    assert _results(tmp_path / "fixed" / "report.sarif") == []
    # Without a path nothing is written, and a reused folder loses its old log.
    report(_refund("broken"), tmp_path / "fixed")
    assert not (tmp_path / "fixed" / "report.sarif").exists()


@pytest.mark.parametrize(
    "name, expected",
    [
        ("fixed", []),
        ("20-broken", ["warning"]),
        ("no-tolerance", ["warning"]),
        ("broken", ["note"]),
        ("v1-broken", []),
    ],
)
def test_the_assurance_is_a_warning_only_where_it_is_a_gate(name, expected, tmp_path):
    result = _run(name)
    report(result, tmp_path, sarif="outage.json")
    entries = _results(tmp_path / "report.sarif", "outage.json")
    arms = [e for e in entries if e[0] != "assurance"]
    assert [e[1] for e in entries if e[0] == "assurance"] == expected
    # Every arm that did not pass is a result, an error exactly when it failed.
    assert [(rule, level) for rule, level, _ in arms] == [
        ("violation", "error") if r.outcome == "Failed" else ("incomplete", "warning")
        for r in result.results
        if r.outcome != "Passed"
    ]


def test_an_exploration_states_its_findings_and_what_it_cannot_vouch_for(tmp_path):
    report_exploration(_search("broken"), tmp_path / "broken", sarif=GATE)
    uri = _artifact_uri(GATE)
    assert _results(tmp_path / "broken" / "explore.sarif", uri) == [
        (
            "finding",
            "error",
            "refund-gate: finding-1.json: response_loss on issue_refund #1 by agent: "
            "check-1",
        )
    ]
    report_exploration(_search("fixed"), tmp_path / "fixed", sarif=GATE)
    assert _results(tmp_path / "fixed" / "explore.sarif", uri) == []
    report_exploration(_search("broken", budget=2), tmp_path / "cut", sarif=GATE)
    assert _results(tmp_path / "cut" / "explore.sarif", uri) == [
        (
            "incomplete",
            "warning",
            "refund-gate: the budget or a stop ended the search",
        )
    ]


def test_a_comparison_fails_a_new_finding_and_warns_of_what_it_lost(tmp_path):
    report_search_comparison(
        _search("fixed"), _search("broken"), tmp_path / "new", sarif="after.json"
    )
    assert _results(tmp_path / "new" / "changes.sarif", "after.json") == [
        (
            "new",
            "error",
            "refund-gate: new finding-1: response_loss on issue_refund #1 by agent "
            "(before: passed): check-1",
        )
    ]
    # A fixed finding is no result; the reverse comparison has none.
    report_search_comparison(
        _search("broken"), _search("fixed"), tmp_path / "fixed", sarif="after.json"
    )
    assert _results(tmp_path / "fixed" / "changes.sarif", "after.json") == []
    plan = Experiment.load(ROLLOUT)
    report_search_comparison(
        _search("broken", plan=plan),
        _search("fixed", plan=plan),
        tmp_path / "lost",
        sarif="after.json",
    )
    entries = _results(tmp_path / "lost" / "changes.sarif", "after.json")
    assert [(rule, level) for rule, level, _ in entries] == [
        ("incomplete", "warning"),
        *[("masked", "note")] * 4,
        ("lost", "warning"),
    ]
    assert entries[-1][2] == (
        "canary-rollout: lost: issue_refund #1 by agent (made in only 1 later trial)"
    )


def test_an_unresolved_finding_is_a_warning_though_the_comparison_passes(tmp_path):
    source = json.loads(INFLIGHT.with_name("inflight-v1.json").read_bytes())
    plan = Experiment.parse(under("perturb.dev/v3", source))
    change = report_search_comparison(
        _search("fixed", plan=plan, depth=1),
        _search("broken", plan=plan, depth=1),
        tmp_path,
        sarif="after.json",
    )
    assert change["verdict"] == "passed"
    assert [
        (rule, level)
        for rule, level, _ in _results(tmp_path / "changes.sarif", "after.json")
    ] == [("unresolved", "warning")] * 2


@pytest.mark.parametrize(
    "path, uri",
    [
        ("experiments/refund.json", "experiments/refund.json"),
        ("./experiments\\.\\refund.json", "experiments/refund.json"),
        ("a//b/", "a/b"),
        ("/srv/repo/x.json", "/srv/repo/x.json"),
        ("\\\\host\\share\\x.json", "/host/share/x.json"),
        ("C:\\work\\x.json", "C%3A/work/x.json"),
        ("a b/ü+%~.json", "a%20b/%C3%BC%2B%25~.json"),
    ],
)
def test_the_location_is_the_given_path_normalized_and_encoded(path, uri):
    assert _artifact_uri(path) == uri


def test_the_command_lines_write_sarif_only_when_asked(tmp_path):
    def perturb(*args):
        return subprocess.run(
            [
                sys.executable,
                "-c",
                "from perturb.cli import main; raise SystemExit(main())",
                *args,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )

    out = tmp_path / "run"
    done = perturb(
        "run",
        "experiments/refund.json",
        "--variant",
        "broken",
        "--out",
        str(out),
        "--sarif",
    )
    assert done.returncode == 1, done.stderr
    assert (out / "report.sarif").is_file()
    assert [r[0] for r in _results(out / "report.sarif")] == ["violation"] * 3
    again = perturb(
        "run", "experiments/refund.json", "--out", str(out), "--sarif", "--sarif"
    )
    assert again.returncode == 2
    assert "option --sarif specified more than once" in again.stderr
    done = perturb("run", "experiments/refund.json", "--out", str(out))
    assert done.returncode == 0, done.stderr
    assert not (out / "report.sarif").exists()


def test_a_search_whose_control_fails_is_itself_an_error(tmp_path):
    strict = replace(Experiment.load(GATE), checks=(Check("max", "refunds", limit=0),))
    report_exploration(_search("fixed", plan=strict), tmp_path, sarif="gate.json")
    assert _results(tmp_path / "explore.sarif", "gate.json") == [
        (
            "violation",
            "error",
            "refund-gate: the control is violation: the control must pass to explore",
        )
    ]

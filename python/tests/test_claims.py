"""Output folders (#57): each command claims its folder before it runs or reads
anything, with the shared cases of conformance/claims.json."""

import asyncio
import base64
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from perturb import Experiment, run
from perturb.reporting import (
    _REPLACE_WAITS,
    _publish,
    _replace_file,
    claim,
    read_record,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/claims.json").read_bytes())["cases"]
NOUN = {"semantic": "semantic result"}


def _prepare(folder: Path, files: list[dict[str, object]]) -> None:
    folder.mkdir()
    for f in files:
        path = folder / str(f["name"])
        if f.get("folder"):
            path.mkdir()
        elif "base64" in f:
            path.write_bytes(base64.b64decode(str(f["base64"])))
        else:
            text = str(f["text"]) + " " * int(f.get("pad", 0))  # type: ignore[call-overload]
            path.write_bytes(text.encode("utf-8"))


@pytest.mark.parametrize("case", VECTORS, ids=[c["name"] for c in VECTORS])
def test_claim_follows_the_shared_cases(tmp_path, case):
    folder = tmp_path / "out"
    _prepare(folder, case["files"])
    output = case["output"]
    try:
        claim(folder, output)
    except ValueError as error:
        message: str | None = str(error)
    else:
        message = None
    noun = NOUN.get(output, output)
    assert message == (
        None
        if case["refused"] is None
        else f"{folder} holds {case['refused']}; write the {noun} to another folder"
    )


def test_claim_refuses_an_unknown_output(tmp_path):
    with pytest.raises(ValueError, match="Unknown output"):
        claim(tmp_path, "stats")  # type: ignore[arg-type]


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(folder)): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def _perturb(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "perturb.cli", *args],
        capture_output=True,
        text=True,
        check=False,
    )


V1 = '{"apiVersion":"perturb.dev/v1"}'
V2 = '{"apiVersion":"perturb.dev/v2"}'


@pytest.mark.parametrize(
    ("held", "command", "message"),
    [
        (
            {"explore.json": "{}"},
            ["run", "{missing}"],
            "holds explore.json; write the report",
        ),
        (
            {"run.json": V2},
            ["report", "{missing}"],
            "holds a semantic run.json; write the report",
        ),
        (
            {"explore.json": "{}"},
            ["compare", "{missing}", "{missing}"],
            "holds explore.json; write the report",
        ),
        (
            {"run.json": V1},
            ["explore", "{missing}"],
            "holds run.json; write the exploration",
        ),
        (
            {"explore.json": V2},
            ["explore", "{missing}"],
            "holds a semantic explore.json; write the exploration",
        ),
        ({"run.json": V1}, ["pool", "{missing}"], "holds a run record; write the pool"),
        (
            {"pool.json": "{}"},
            ["compare-search", "{missing}", "{missing}"],
            "holds pool.json; write the comparison",
        ),
        (
            {"changes.xml": "saved comparison"},
            ["verify-campaign", "{missing}", "{missing}"],
            "holds changes.xml; write the campaign",
        ),
        (
            {"campaign.json": "{}"},
            ["run", "{missing}"],
            "holds campaign.json; write the report",
        ),
        (
            {"run.json": V1},
            ["semantic", "run", "{missing}"],
            "holds run.json of another command; write the semantic result",
        ),
        (
            {"explore.json": V1},
            ["semantic", "explore", "{missing}"],
            "holds explore.json of another command; write the semantic result",
        ),
    ],
)
def test_a_command_refuses_its_folder_before_reading_anything(
    tmp_path, held, command, message
):
    folder = tmp_path / "out"
    folder.mkdir()
    for name, text in held.items():
        (folder / name).write_text(text, encoding="utf-8")
    (folder / "notes.txt").write_text("mine", encoding="utf-8")
    before = _snapshot(folder)
    missing = str(tmp_path / "missing.json")
    args = [missing if a == "{missing}" else a for a in command]
    proc = _perturb(*args, "--out", str(folder))
    assert proc.returncode == 2, proc.stderr
    # The missing input was never read: the folder's message comes first.
    assert proc.stderr.strip() == f"perturb: {folder} {message} to another folder"
    assert _snapshot(folder) == before


def test_a_dry_run_claims_no_folder(tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "explore.json").write_text("{}", encoding="utf-8")
    refund = str(ROOT / "experiments/refund.json")
    proc = _perturb("run", refund, "--dry-run", "--out", str(folder))
    assert proc.returncode == 0, proc.stderr


def test_ordinary_and_semantic_results_never_touch_each_other(tmp_path):
    semantic = tmp_path / "semantic"
    sample = str(ROOT / "experiments/semantic/refund.json")
    proc = _perturb("semantic", "run", sample, "--out", str(semantic))
    assert proc.returncode in (0, 1), proc.stderr
    (semantic / "notes.txt").write_text("mine", encoding="utf-8")
    kept = _snapshot(semantic)
    refund = str(ROOT / "experiments/refund.json")
    for command, message in (
        (["run", refund], "holds a semantic run.json; write the report"),
        (["explore", refund], "holds run.json; write the exploration"),
    ):
        proc = _perturb(*command, "--out", str(semantic))
        assert proc.returncode == 2
        assert f"{message} to another folder" in proc.stderr
        assert _snapshot(semantic) == kept

    ordinary = tmp_path / "ordinary"
    proc = _perturb("explore", refund, "--variant", "broken", "--out", str(ordinary))
    assert proc.returncode == 1, proc.stderr
    (ordinary / "finding-3.json").write_text("{}", encoding="utf-8")
    (ordinary / "notes.txt").write_text("mine", encoding="utf-8")
    kept = _snapshot(ordinary)
    for action in ("run", "explore"):
        proc = _perturb("semantic", action, sample, "--out", str(ordinary))
        assert proc.returncode == 2
        assert "holds explore.json of another command" in proc.stderr
        assert _snapshot(ordinary) == kept


def test_a_semantic_result_removes_every_finding_of_its_earlier_search(tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "explore.json").write_text(V2, encoding="utf-8")
    for name in ("finding-1.json", "finding-3.json", "finding-12.json"):
        (folder / name).write_text("{}", encoding="utf-8")
    (folder / "finding-x.json").write_text("{}", encoding="utf-8")
    sample = str(ROOT / "experiments/semantic/refund.json")
    proc = _perturb("semantic", "run", sample, "--out", str(folder))
    assert proc.returncode in (0, 1), proc.stderr
    assert sorted(p.name for p in folder.iterdir()) == [
        "finding-x.json",
        "report.html",
        "run.json",
    ]


def test_the_pytest_plugin_keeps_every_report_of_a_test(perturb_report, request):
    refund = Experiment.load(ROOT / "experiments/refund.json")
    reports = []
    for variant in ("fixed", "broken"):
        agent, ops = builtin("refund", variant)
        reports.append(
            perturb_report(
                asyncio.run(
                    run(refund, agent, target="refund", operations=ops, variant=variant)
                )
            )
        )
    first, second = reports
    assert first != second
    assert first.parent == second.parent
    assert read_record(first / "run.json").passed
    assert not read_record(second / "run.json").passed
    properties = [v for k, v in request.node.user_properties if k == "perturb_report"]
    assert properties == [str(first / "report.html"), str(second / "report.html")]


def test_a_replace_waits_out_a_brief_hold_on_windows(tmp_path):
    # A virus scanner or an indexer may hold a new file for a moment, and
    # Windows then refuses to replace it. Each refusal waits longer; a hold
    # that outlasts the waits, or any other error, fails.
    def attempt(times, windows, error=PermissionError):
        calls, waits = [], []

        def move(source, target):
            calls.append(target)
            if len(calls) <= times:
                raise error(13, "The process cannot access the file")

        try:
            _replace_file(
                tmp_path / "a",
                tmp_path / "b",
                move=move,
                sleep=waits.append,
                windows=windows,
            )
        except OSError:
            return True, len(calls), waits
        return False, len(calls), waits

    assert attempt(2, True) == (False, 3, [0.01, 0.02])
    assert attempt(99, True) == (True, 8, list(_REPLACE_WAITS))
    assert attempt(1, True, FileNotFoundError) == (True, 1, [])
    # Elsewhere nothing holds a file this way, so the first refusal is final.
    assert attempt(1, False) == (True, 1, [])


@pytest.mark.skipif(
    os.name != "nt", reason="only Windows refuses to replace an open file"
)
def test_a_report_replaces_a_file_that_another_handle_holds_for_a_moment(tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    target = folder / "run.json"
    target.write_bytes(b"old")
    # Python opens a file without delete sharing, as such a scanner does.
    handle = open(target, "rb")  # noqa: SIM115
    release = threading.Timer(0.1, handle.close)
    release.start()
    try:
        _publish(folder, {"run.json": "new"})
    finally:
        release.join()
        handle.close()
    assert target.read_bytes() == b"new"
    assert [p.name for p in folder.iterdir()] == ["run.json"]

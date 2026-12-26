"""The live batch must distinguish a broken agent from a broken host, offline."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from integrations.agents import live, table


@pytest.mark.parametrize(
    ("options", "variable"),
    [
        ([], "PERTURB_AZURE_OPENAI_ENDPOINT"),
        (["--foundry-versions", "1", "2", "3"], "AZURE_AI_PROJECT_ENDPOINT"),
    ],
)
def test_missing_endpoint_stops_before_launch(
    monkeypatch, capsys, tmp_path, options, variable
):
    monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "live.py",
            "--language",
            "python",
            "--model",
            "test:responses",
            "--out",
            str(tmp_path),
            *options,
        ],
    )
    with pytest.raises(SystemExit) as error:
        live.main()
    assert error.value.code == 2 and variable in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "failure", ["crash", "wrong-commit", "wrong-exit", "unversioned", None]
)
def test_live_batch_verifies_the_record_before_logging(monkeypatch, tmp_path, failure):
    model = "gpt-6-luna"
    recorded = (
        live.HERE / "results" / "python" / model / "ack-loss" / "broken" / "run.json"
    )
    original = json.loads(recorded.read_bytes())
    commit = original["manifest"]["commit"]
    foundry = failure == "unversioned"
    output = tmp_path / ("foundry" if foundry else "python") / model
    options = []
    if foundry:
        monkeypatch.setenv(
            "AZURE_AI_PROJECT_ENDPOINT", "https://test.invalid/api/projects/test"
        )
        options = ["--foundry-versions", "7", "8", "9"]
    else:
        monkeypatch.setenv(
            "PERTURB_AZURE_OPENAI_ENDPOINT", "https://test.invalid/openai/v1/"
        )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "live.py",
            "--language",
            "python",
            "--model",
            f"{model}:responses",
            "--experiment",
            "ack-loss",
            "--out",
            str(tmp_path),
            *options,
        ],
    )
    monkeypatch.setattr(
        live, "git", lambda command, *_: commit if command == "rev-parse" else ""
    )
    monkeypatch.setattr(live.shutil, "which", lambda name: name)

    def launch(command, **kwargs):
        if command[0] == "az":
            return subprocess.CompletedProcess(command, 0)
        assert Path(command[2]).name == "ack-loss.json"
        variant = command[command.index("--variant") + 1]
        if foundry:
            assert Path(command[1]).name == "refund_foundry.py"
            assert command[command.index("--agent-version") + 1] == "7"
        if failure == "crash":
            return subprocess.CompletedProcess(command, 1)
        record = json.loads((recorded.parents[1] / variant / "run.json").read_bytes())
        if failure == "wrong-commit":
            record["manifest"]["commit"] = "other"
        out = Path(command[command.index("--out") + 1])
        (out / "run.json").write_text(json.dumps(record), encoding="utf-8")
        return subprocess.CompletedProcess(
            command, int(variant == "broken" and failure != "wrong-exit")
        )

    monkeypatch.setattr(live.subprocess, "run", launch)
    log = output / "runs.jsonl"
    if failure:
        assert live.main() == 2
        assert not output.exists()
    else:
        assert live.main() == 0
        assert [json.loads(line)["exit"] for line in log.read_text().splitlines()] == [
            1,
            0,
            0,
        ]
        assert "violation (1)" in table.block(tmp_path)
        with pytest.raises(SystemExit) as error:
            live.main()
        assert error.value.code == 2


def test_live_and_table_reject_wrong_design_relocated_records_and_bad_logs(
    monkeypatch, tmp_path
):
    model = "gpt-6-luna"
    recorded = (
        live.HERE / "results" / "python" / model / "ack-loss" / "broken" / "run.json"
    )
    original = json.loads(recorded.read_bytes())
    commit = original["manifest"]["commit"]

    # 1. live.py rejects a valid same-name record whose executable design differs (e.g., trials).
    monkeypatch.setenv(
        "PERTURB_AZURE_OPENAI_ENDPOINT", "https://test.invalid/openai/v1/"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "live.py",
            "--language",
            "python",
            "--model",
            f"{model}:responses",
            "--experiment",
            "ack-loss",
            "--out",
            str(tmp_path / "live"),
        ],
    )
    monkeypatch.setattr(
        live, "git", lambda command, *_: commit if command == "rev-parse" else ""
    )
    monkeypatch.setattr(live.shutil, "which", lambda name: name)

    def launch_wrong_design(command, **kwargs):
        if command[0] == "az":
            return subprocess.CompletedProcess(command, 0)
        record = json.loads(recorded.read_bytes())
        # Keep record internally valid for trials=1, but mismatched with ack-loss.json (trials=20).
        record["design"]["trials"] = 1
        record["results"] = record["results"][:2]
        out = Path(command[command.index("--out") + 1])
        (out / "run.json").write_text(json.dumps(record), encoding="utf-8")
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(live.subprocess, "run", launch_wrong_design)
    assert live.main() == 2

    # 2. table.py rejects relocated records, mismatched log exit codes, and duplicate log entries.
    base = tmp_path / "results"
    cell = base / "python" / model / "ack-loss" / "broken"
    cell.mkdir(parents=True)
    (cell / "run.json").write_bytes(recorded.read_bytes())
    log = base / "python" / model / "runs.jsonl"
    log.write_text(
        json.dumps(
            {"experiment": "ack-loss", "variant": "broken", "exit": 1, "seconds": 60}
        )
        + "\n",
        encoding="utf-8",
    )
    assert "violation (1)" in table.block(base)

    # Mismatched logged exit code fails.
    log.write_text(
        json.dumps(
            {"experiment": "ack-loss", "variant": "broken", "exit": 0, "seconds": 60}
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="logged exit"):
        table.block(base)

    # Duplicate log entry fails.
    line = json.dumps(
        {"experiment": "ack-loss", "variant": "broken", "exit": 1, "seconds": 60}
    )
    log.write_text(f"{line}\n{line}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate log entry"):
        table.block(base)

    # Relocated record (placed under wrong variant directory) fails.
    wrong = tmp_path / "relocated"
    wrong_cell = wrong / "python" / model / "ack-loss" / "fixed"
    wrong_cell.mkdir(parents=True)
    (wrong_cell / "run.json").write_bytes(recorded.read_bytes())
    (wrong / "python" / model / "runs.jsonl").write_text(
        json.dumps(
            {"experiment": "ack-loss", "variant": "fixed", "exit": 1, "seconds": 60}
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="directory path"):
        table.block(wrong)

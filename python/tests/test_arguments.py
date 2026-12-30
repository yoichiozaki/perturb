"""One command-line grammar in the three command lines (#58, ADR 0046)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from perturb import cli
from perturb.model import SDK_VERSION

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/arguments.json").read_bytes())
REFUND = ROOT / "experiments/refund.json"


def _main(
    args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[Any, str, str]:
    monkeypatch.setattr(sys, "argv", ["perturb", *args])
    try:
        code: Any = cli.main()
    except SystemExit as exit:
        # argparse exits 0 after help or the version and 2 on a usage error.
        code = exit.code
    out, err = capsys.readouterr()
    return code, out, err


@pytest.mark.parametrize(
    "case", VECTORS["cases"], ids=[c["name"] for c in VECTORS["cases"]]
)
def test_one_grammar(
    case: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    args = [a.replace("{refund}", str(REFUND)) for a in case["args"]]
    code, out, err = _main(args, monkeypatch, capsys)
    assert code == case["exit"], (code, out, err)
    if "stdout" in case:
        assert case["stdout"].replace("{version}", SDK_VERSION) in out, out
    if "error" in case:
        assert f"error: {case['error']}" in err, err
    if "parser" in case:
        assert err.splitlines()[-1] == f"{case['parser']}: error: {case['error']}", err
    # Each case refuses, prints or dry-runs: nothing is written.
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("args", [["--help"], ["run", "--help"], ["rn"]])
def test_no_color_when_the_environment_asks_for_it(
    args: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Python 3.14's argparse colors help and errors when PYTHON_COLORS or
    FORCE_COLOR is set; the .NET and TypeScript command lines never do."""
    monkeypatch.setenv("PYTHON_COLORS", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    _, out, err = _main(args, monkeypatch, capsys)
    assert "\x1b[" not in out + err, (out, err)
    assert "usage: perturb" in out + err


def test_validate_reads_files_in_code_point_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = VECTORS["validate"]
    for name in spec["files"]:
        if name.endswith("/"):
            (tmp_path / name[:-1]).mkdir()
        else:
            shutil.copyfile(REFUND, tmp_path / name)
    code, out, err = _main(["validate", str(tmp_path)], monkeypatch, capsys)
    assert code == 0, err
    lines = out.splitlines()
    assert len(lines) == len(spec["order"]), lines
    for line, name in zip(lines, spec["order"], strict=True):
        assert line == f"Valid: {tmp_path / name}", (line, name)


def test_explore_stops_on_a_stop_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stop = tmp_path / "stop"
    stop.touch()
    out = tmp_path / "found"
    code, printed, err = _main(
        [
            "explore",
            str(ROOT / "experiments/explore/refund.json"),
            "--stop-file",
            str(stop),
            "--out",
            str(out),
        ],
        monkeypatch,
        capsys,
    )
    assert code == 3, (printed, err)
    found = json.loads((out / "explore.json").read_bytes())
    assert found["complete"] is False and found["verdict"] == "incomplete", found


def test_explore_refuses_a_target_that_is_not_built_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A team's own agent runs through its host (ADR 0057); the command line runs
    # only the built-in simulations and loads nothing that a definition names.
    definition = json.loads((ROOT / "experiments/explore/refund.json").read_bytes())
    definition["target"] = "toy-agent"
    path = tmp_path / "toy.json"
    path.write_text(json.dumps(definition), encoding="utf-8")
    out = tmp_path / "found"
    code, _, err = _main(["explore", str(path), "--out", str(out)], monkeypatch, capsys)
    assert code == 2, err
    assert "Use a registered local target" in err
    assert not out.exists()


def test_a_pipe_gets_utf8_whatever_the_locale(tmp_path: Path) -> None:
    """ADR 0046: the bytes the .NET and TypeScript command lines write to a
    pipe, whatever encoding Python would otherwise choose for it."""
    shutil.copyfile(REFUND, tmp_path / "\U0001f600.json")
    # The child imports the package under test, a mutant's scratch copy included.
    package = str(Path(cli.__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONIOENCODING": "latin-1", "PYTHONUTF8": "0"}
    env["PYTHONPATH"] = package
    done = subprocess.run(
        [sys.executable, "-m", "perturb.cli", "validate", str(tmp_path)],
        capture_output=True,
        env=env,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    expected = f"Valid: {tmp_path / chr(0x1F600)}.json{os.linesep}"
    assert done.stdout.decode("utf-8") == expected, done.stdout


@pytest.mark.parametrize("agent", cli.SCAFFOLDS)
def test_init_writes_a_toy_agent_and_its_host(
    agent: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    code, out, err = _main(["init", "--agent", agent], monkeypatch, capsys)
    assert code == 0, err
    assert out == (
        "Created toy_agent.py\nCreated perturb_host.py\n"
        "Next: python perturb_host.py explore\n"
    )
    host = (tmp_path / "perturb_host.py").read_text(encoding="utf-8")
    assert 'main(support, variants=("main", "broken"))' in host
    toy = (tmp_path / "toy_agent.py").read_text(encoding="utf-8")
    assert f"perturb init --agent {agent}" in toy
    assert 'harness.case("refund", "Please refund order-1.")' in toy
    # Nothing is overwritten, and nothing is written when one file exists.
    (tmp_path / "toy_agent.py").unlink()
    code, _, err = _main(["init", "--agent", agent], monkeypatch, capsys)
    assert code == 2
    assert "perturb_host.py exists; run init --agent in another folder" in err
    assert not (tmp_path / "toy_agent.py").exists()


def test_the_plain_scaffold_gates_the_broken_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _main(["init", "--agent", "plain"], monkeypatch, capsys)
    host = [sys.executable, "perturb_host.py"]
    env = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1])}

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*host, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            cwd=tmp_path,
            check=False,
        )

    assert run("accept", "--baseline", "baseline").returncode == 0
    assert run("gate", "--baseline", "baseline").returncode == 0
    broken = run("gate", "--baseline", "baseline", "--variant", "broken")
    assert broken.returncode == 1, broken.stderr
    assert (
        "  new finding-1: response_loss on issue_refund #1 by refunds (before: passed)"
        in broken.stdout
    )

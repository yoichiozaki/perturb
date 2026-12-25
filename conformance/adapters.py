"""Install each optional Python stack separately and compare real SDK traces."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from perturb.reporting import read_record, report

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "artifacts/integrations"


def capture(command, expected, path):
    process = subprocess.run(command, stdout=subprocess.PIPE, timeout=120)
    if process.returncode != expected:
        raise RuntimeError(command, process.returncode, process.stdout)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(process.stdout)
    return read_record(path)


def environment(base, scratch):
    """A fresh interpreter with only the hash-locked stack and the built wheel."""
    subprocess.run([sys.executable, "-m", "venv", scratch], check=True)
    python = Path(scratch) / ("Scripts" if os.name == "nt" else "bin") / "python"
    pip = [python, "-m", "pip", "install", "--disable-pip-version-check", "-q"]
    subprocess.run(
        [
            *pip,
            "--only-binary=:all:",
            "--require-hashes",
            "-r",
            base / "requirements.lock",
        ],
        check=True,
    )
    (wheel,) = (ROOT / "dist").glob("perturb_agents-*.whl")
    subprocess.run([*pip, "--no-index", wheel], check=True)
    return python


def exercise(name, script, definition, project):
    base = ROOT / "integrations" / name
    with TemporaryDirectory() as scratch:
        python = environment(base, scratch)
        subprocess.run(["dotnet", "restore", base, "--locked-mode"], check=True)
        subprocess.run(
            ["dotnet", "build", base, "--no-restore", "-c", "Release"], check=True
        )
        native = base / "bin/Release/net10.0" / f"{project}.dll"
        before = None
        for variant in ["broken", "fixed"] if name == "protocols" else ["fixed"]:
            args = [variant] if name == "protocols" else []
            output = OUT / name / variant
            expected = int(variant == "broken")
            py = capture(
                [python, "-I", base / script, *args], expected, output / "python.json"
            )
            cs = capture(
                ["dotnet", native, base / definition, *args],
                expected,
                output / "dotnet.json",
            )
            assert py == cs and py.passed == (variant == "fixed")
            documents = [
                json.loads((output / f"{lang}.json").read_bytes())
                for lang in ("python", "dotnet")
            ]
            # The manifest records provenance, which legitimately differs by SDK.
            assert [d.pop("manifest")["perturb.sdk"] for d in documents] == [
                "python",
                "dotnet",
            ]
            assert documents[0] == documents[1]
            report(py, output, before)
            before = py
            print(name, variant, py.results[-1].outcome, "identical SDK evidence")


def agents():
    """LLM agent adapters over the real SDK stacks, with the scripted offline model.

    Python (Agent Framework + openai) and C# (Agent Framework + OpenAI .NET) hosts
    share the experiment files and must produce identical evidence.
    """
    base = ROOT / "integrations/agents"
    with TemporaryDirectory() as scratch:
        python = environment(base, scratch)
        # Type-check the optional adapters and the host against the real vendor packages.
        config = ["--config-file", ROOT / "python/pyproject.toml"]
        subprocess.run(
            [python, "-m", "mypy", *config, ROOT / "python/perturb"], check=True
        )
        subprocess.run(
            [python, "-m", "mypy", *config, "--strict", base / "refund_agent.py"],
            check=True,
        )
        subprocess.run(
            [
                python,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                base / "test_adapters.py",
            ],
            check=True,
        )
        tests = ROOT / "dotnet/Perturb.Extensions.AI.Tests"
        subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)
        subprocess.run(
            ["dotnet", "test", tests, "-c", "Release", "--no-restore"], check=True
        )
        subprocess.run(["dotnet", "restore", base, "--locked-mode"], check=True)
        subprocess.run(
            ["dotnet", "build", base, "--no-restore", "-c", "Release"], check=True
        )
        native = base / "bin/Release/net10.0/RefundAgent.dll"
        for experiment in ("ack-loss", "model-outage"):
            before = None
            for variant in ("broken", "fixed"):
                output = OUT / "agents" / experiment / variant
                records = {}
                for lang, host in (
                    ("python", [python, "-I", base / "refund_agent.py"]),
                    ("dotnet", ["dotnet", native]),
                ):
                    folder = output / lang
                    command = [
                        *host,
                        base / f"{experiment}.json",
                        "--variant",
                        variant,
                        "--out",
                        folder,
                    ]
                    process = subprocess.run(
                        command, stdout=subprocess.PIPE, timeout=300
                    )
                    if process.returncode != int(variant == "broken"):
                        raise RuntimeError(command, process.returncode, process.stdout)
                    records[lang] = json.loads((folder / "run.json").read_bytes())
                    assert records[lang].pop("manifest")["perturb.sdk"] == lang
                assert records["python"] == records["dotnet"], (experiment, variant)
                run = read_record(output / "python/run.json")
                assert run.passed == (variant == "fixed"), (experiment, variant)
                if before is not None:
                    report(run, output, before)
                    change = json.loads((output / "comparison.json").read_bytes())
                    assert change["verdict"] == "improved", change
                before = run
                print(
                    "agents",
                    experiment,
                    variant,
                    run.results[-1].outcome,
                    "identical SDK evidence",
                )


if __name__ == "__main__":
    exercise("maf", "workflow.py", "workflow.json", "Workflow")
    exercise("protocols", "probe.py", "experiment.json", "Protocols")
    agents()

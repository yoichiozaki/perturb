"""Run every qualification gate, in the same order on every OS (local, WSL and CI).

Usage: python scripts/qualify.py
Needs Python 3.11+ with pip and the .NET 10 SDK on PATH. The optional-stack checks
(conformance/adapters.py and the adapter package check in conformance/install.py)
download hash-locked packages from the configured feeds.
"""

import os
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
LINT = [
    "python/perturb",
    "python/tests",
    "conformance",
    "samples",
    "integrations",
    "benchmarks",
    "reference",
    "scripts",
]
PROJECTS = [
    "Perturb",
    "Perturb.Cli",
    "Perturb.Tests",
    "Perturb.Extensions.AI",
    "Perturb.Extensions.AI.Tests",
]
PIP = [PY, "-m", "pip", "install", "--disable-pip-version-check", "-q"]
CONFIG = ["--config", "python/pyproject.toml"]


def gates():
    yield [
        *PIP,
        "--require-hashes",
        "-r",
        "python/dev.lock",
        "-r",
        "python/build.lock",
    ]
    yield [PY, "scripts/workflows.py"]
    yield [*PIP, "--no-deps", "-e", "python"]
    yield [PY, "-m", "ruff", "check", *CONFIG, *LINT]
    yield [PY, "-m", "ruff", "format", "--check", *CONFIG, *LINT]
    # The agent_framework adapter is type-checked against its vendor in conformance/adapters.py.
    yield [
        PY,
        "-m",
        "mypy",
        "--config-file",
        "python/pyproject.toml",
        "python/perturb",
        "--exclude",
        r"adapters[\\/]agent_framework\.py$",
    ]
    yield [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "python/tests"]
    for project in PROJECTS:
        yield ["dotnet", "restore", f"dotnet/{project}", "--locked-mode"]
    yield ["dotnet", "test", "dotnet/Perturb.Tests", "-c", "Release", "--no-restore"]
    for project in PROJECTS:
        yield [
            "dotnet",
            "format",
            f"dotnet/{project}/{project}.csproj",
            "whitespace",
            "--verify-no-changes",
            "--no-restore",
        ]
    yield [PY, "conformance/fitness.py"]
    # The reference interpreter must still compute every vector; the suites
    # above already ran both SDKs against them.
    yield [PY, "conformance/generate.py", "--check", "--oracle-only"]
    # Both SDKs against the reference on 10,000 more sampled cases.
    yield [PY, "conformance/generate.py", "--sweep", "10000"]
    yield [
        PY,
        "integrations/agents/table.py",
        "--check",
        "README.md",
        "docs/integrations.md",
    ]
    # The benchmarks need a quiet machine, so they only have to build here.
    yield ["dotnet", "build", "dotnet/Bench", "-c", "Release"]
    yield ["dotnet", "restore", "benchmarks/AgentOverhead", "--locked-mode"]
    for project in (
        "dotnet/Bench/Bench.csproj",
        "benchmarks/AgentOverhead/AgentOverhead.csproj",
    ):
        yield [
            "dotnet",
            "format",
            project,
            "whitespace",
            "--verify-no-changes",
            "--no-restore",
        ]
    yield [
        "dotnet",
        "build",
        "benchmarks/AgentOverhead",
        "-c",
        "Release",
        "--no-restore",
    ]
    yield [PY, "conformance/compare.py"]
    yield [PY, "conformance/mutations.py"]
    # The memory, latency and leak budgets in miniature; run hours-long soaks with
    # --seconds on a quiet machine (docs/measurement.md).
    yield [PY, "conformance/soak.py"]
    yield [PY, "conformance/limits.py"]
    yield "clean-dist"
    # The hash-locked backend builds the wheel; isolation would fetch it unverified.
    yield [PY, "-m", "build", "--wheel", "--no-isolation", "--outdir", "dist", "python"]
    yield [
        "dotnet",
        "pack",
        "dotnet/Perturb",
        "-c",
        "Release",
        "--no-build",
        "-o",
        "dist",
    ]
    yield [
        "dotnet",
        "pack",
        "dotnet/Perturb.Cli",
        "-c",
        "Release",
        "--no-build",
        "-o",
        "dist",
    ]
    yield [
        "dotnet",
        "pack",
        "dotnet/Perturb.Extensions.AI",
        "-c",
        "Release",
        "--no-restore",
        "-o",
        "dist",
    ]
    yield [PY, "conformance/install.py"]
    yield [PY, "conformance/adapters.py"]


def main():
    started = time.monotonic()
    # uv_build finds its executable on PATH, next to this interpreter.
    env = {
        **os.environ,
        "PATH": sysconfig.get_path("scripts") + os.pathsep + os.environ["PATH"],
    }
    for tool in (["dotnet", "--version"], [PY, "--version"]):
        print(
            "Toolchain:",
            subprocess.run(
                tool, capture_output=True, text=True, env=env, check=False
            ).stdout.strip(),
            flush=True,
        )
    for gate in gates():
        if gate == "clean-dist":
            shutil.rmtree(ROOT / "dist", ignore_errors=True)
            continue
        print("==>", " ".join(str(part) for part in gate), flush=True)
        if subprocess.run(gate, cwd=ROOT, env=env, check=False).returncode:
            print("Gate failed:", " ".join(str(part) for part in gate), flush=True)
            return 1
    print(f"All qualification gates passed in {time.monotonic() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())

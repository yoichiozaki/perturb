"""Run every qualification gate, in the same order on every OS (local, WSL and CI).

Usage: python scripts/qualify.py [--job NAME | --quick | --gather]
Needs Python 3.11+ with pip and the .NET 10 SDK on PATH. The optional-stack checks
(conformance/adapters.py and the adapter package check in conformance/install.py)
download hash-locked packages from the configured feeds.

Without --job every gate runs, one after another: most of an hour on a workstation,
with every core busy. CI runs the gates as the jobs in JOBS, side by side on
separate runners: each job runs the setup gates and then its own, and together they
run every gate. The agent hosts are split over jobs, and --gather then checks what
their records show together. On a workstation run --quick, a minute or two of
lint, types and unit tests, and let scripts/cloud.py run every job on the hosted
CI. PERTURB_JOBS sets how many scratch trees the mutation gates run at once
(default 1).
"""

import argparse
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
# The hash-locked backend builds the wheel; isolation would fetch it unverified.
WHEEL = [PY, "-m", "build", "--wheel", "--no-isolation", "--outdir", "dist", "python"]
# Each CI job: its group of gates and, for the C# mutations, its shard of them.
# The CI matrix takes its jobs from scripts/scope.py, whose full set
# scripts/workflows.py requires to be exactly these jobs. They are
# in the order of their Windows durations, longest first: when the account's
# concurrent jobs run out, the runners take the waiting jobs in this order.
# The agent hosts run in HOST_SHARDS jobs; after every job, ci.yml's hosts job
# checks their records together on each system (--gather).
HOST_SHARDS = 2
JOBS = {
    **{
        f"adapter-hosts-{k}": ("adapter-hosts", f"{k}/{HOST_SHARDS}")
        for k in range(1, HOST_SHARDS + 1)
    },
    **{f"mutations-dotnet-{k}": ("mutations-dotnet", f"{k}/4") for k in range(1, 5)},
    "adapter-mutations": ("adapter-mutations", None),
    "compare": ("compare", None),
    "checks": ("checks", None),
    "adapter-tests": ("adapter-tests", None),
    "mutations-python": ("mutations-python", None),
}


def gates(job=None, quick=False, gather=False):
    """The gates of ``job``, or every gate in order. A gate split across jobs
    runs whole without a job. ``quick`` keeps the gates of checks that need
    neither a sampled sweep, a soak nor a package: lint, types, both SDKs' unit
    tests, formatting, dependency direction and the documents' live tables.
    ``gather`` checks the records that the adapter-hosts jobs left together."""
    group, shard = (
        ("checks", None)
        if quick
        else ("gather", None)
        if gather
        else JOBS[job]
        if job
        else (None, None)
    )

    def runs(*groups):
        return group is None or group in groups

    yield [
        *PIP,
        "--require-hashes",
        "-r",
        "python/dev.lock",
        "-r",
        "python/build.lock",
    ]
    if runs("checks"):
        yield [PY, "scripts/workflows.py"]
    yield [*PIP, "--no-deps", "-e", "python"]
    if not runs("checks"):
        yield from split(group, shard)
        return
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
    yield [
        PY,
        "integrations/agents/table.py",
        "--check",
        "README.md",
        "docs/integrations.md",
    ]
    if quick:
        return
    # Both SDKs against the reference on 10,000 more sampled cases.
    yield [PY, "conformance/generate.py", "--sweep", "10000"]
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
    if group is None:
        yield [PY, "conformance/compare.py"]
        yield [PY, "conformance/mutations.py"]
    # The memory, latency and leak budgets in miniature; run hours-long soaks with
    # --seconds on a quiet machine (docs/measurement.md).
    yield [PY, "conformance/soak.py"]
    yield [PY, "conformance/limits.py"]
    yield "clean-dist"
    yield [*WHEEL]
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
    if group is None:
        yield [PY, "conformance/adapters.py"]


def split(group, shard):
    """The gates of a job other than checks, after the setup gates."""
    if group == "compare":
        # Both CLIs on every experiment: the Release CLI, which in a full run the
        # C# test gate builds; compare.py builds the samples it runs itself.
        yield ["dotnet", "restore", "dotnet/Perturb.Cli", "--locked-mode"]
        yield ["dotnet", "build", "dotnet/Perturb.Cli", "-c", "Release", "--no-restore"]
        yield [PY, "conformance/compare.py"]
    elif group == "mutations-python":
        yield [PY, "conformance/mutations.py", "--part", "python"]
    elif group == "mutations-dotnet":
        yield [PY, "conformance/mutations.py", "--part", "dotnet", "--shard", shard]
    elif group == "gather":
        # The records only: the shards ran the hosts and checked each run.
        gathered = ["--gather", str(HOST_SHARDS)]
        yield [PY, "conformance/adapters.py", "--part", "hosts", *gathered]
    else:
        # The adapters install the wheel into their own environments.
        yield "clean-dist"
        yield [*WHEEL]
        part = group.removeprefix("adapter-")
        if part == "tests":
            # The proposal tests replay records with the Release CLI, which in a
            # full run the C# test gate builds.
            yield ["dotnet", "restore", "dotnet/Perturb.Cli", "--locked-mode"]
            yield [
                "dotnet",
                "build",
                "dotnet/Perturb.Cli",
                "-c",
                "Release",
                "--no-restore",
            ]
        yield [
            PY,
            "conformance/adapters.py",
            "--part",
            part,
            *(["--shard", shard] if shard else []),
        ]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--job", choices=JOBS)
    choice.add_argument(
        "--quick",
        action="store_true",
        help="the light gates for a workstation; scripts/cloud.py runs the rest",
    )
    choice.add_argument(
        "--gather",
        action="store_true",
        help="after the adapter-hosts jobs: check their records together",
    )
    arguments = parser.parse_args()
    job = arguments.job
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
    times = []
    for gate in gates(job, arguments.quick, arguments.gather):
        if gate == "clean-dist":
            shutil.rmtree(ROOT / "dist", ignore_errors=True)
            continue
        command = " ".join(str(part) for part in gate)
        print("==>", command, flush=True)
        begun = time.monotonic()
        failed = subprocess.run(gate, cwd=ROOT, env=env, check=False).returncode
        times.append((time.monotonic() - begun, command))
        print(f"<== {times[-1][0]:.0f} s", flush=True)
        if failed:
            print("Gate failed:", command, flush=True)
            return 1
    print("Slowest gates:")
    for seconds, command in sorted(times, reverse=True)[:8]:
        print(f"{seconds:7.0f} s  {command}")
    if arguments.quick:
        print(f"Quick gates passed in {time.monotonic() - started:.0f} s")
        print("Run every gate on the hosted CI: python scripts/cloud.py")
        return 0
    passed = (
        f"job {job}"
        if job
        else "The gathered host records"
        if arguments.gather
        else "All qualification gates"
    )
    print(f"{passed} passed in {time.monotonic() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())

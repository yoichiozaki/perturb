"""Run every qualification gate, in the same order on every OS (local, WSL and CI).

Usage: python scripts/qualify.py [--job NAME | --quick | --gather]
Needs Python 3.11+ with pip and the .NET 10 SDK on PATH, and for the checks gates
Node.js 22+ with npm, which build and test the TypeScript engine from its lock file.
The optional-stack checks
(conformance/adapters.py and the adapter package check in conformance/install.py)
download hash-locked packages from the configured feeds.

Without --job every gate runs, one after another: most of an hour on a workstation,
with every core busy. CI runs the gates as the jobs in JOBS, side by side on
separate runners: each job runs the setup gates and then its own, and together they
run every gate. The agent hosts are split over jobs, and --gather then checks what
their records show together. On macOS CI runs the same jobs as the four GROUPS. On
a workstation run --quick, a minute or two of
lint, types and unit tests, and let scripts/cloud.py run every job on the hosted
CI. PERTURB_JOBS sets how many scratch trees the mutation gates run at once:
default 1, and with --job the job's own count in TREES.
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
# npm is npm.cmd on Windows, which a command list cannot start by its bare name.
NPM = shutil.which("npm") or "npm"
# The TypeScript engine (ADR 0038): its lock file pins the compiler and the Node
# types, the only packages it has, and no package may run an install script.
TYPESCRIPT = [
    [
        NPM,
        "ci",
        "--prefix",
        "typescript",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
    ],
    [NPM, "run", "--prefix", "typescript", "build"],
    [NPM, "test", "--prefix", "typescript"],
]
CONFIG = ["--config", "python/pyproject.toml"]
# The hash-locked backend builds the wheel; isolation would fetch it unverified.
WHEEL = [PY, "-m", "build", "--wheel", "--no-isolation", "--outdir", "dist", "python"]
# Each CI job: its group of gates and, for the C# mutations, its shard of them.
# The CI matrix takes its jobs from scripts/scope.py, whose full set
# scripts/workflows.py requires to be exactly these jobs. They are
# in the order of their Windows durations, longest first: when the account's
# concurrent jobs run out, the runners take the waiting jobs in this order. With
# ten C# shards, checks (25 minutes on Windows) and compare (23) are as long as a
# mutation shard, and in push run 53176843220, where they came last, they waited
# in the queue for more than 90 minutes.
# The agent hosts run in HOST_SHARDS jobs; after every job, ci.yml's hosts job
# checks their records together on each system (--gather).
HOST_SHARDS = 2
# The TypeScript mutation controls in eight jobs; conformance/mutations.py runs a core
# mutation's likeliest suites first and the others only if they all pass. In two
# jobs, a Windows shard ran out of its 45 minutes at 757 controls, and in three, one
# took 42 of them. In four, the Windows shards took 23 to 34 minutes in push run
# 53042335360; by push run 53146645270 the controls had grown from about 1,000 to
# 1,364 and each took about half as long again, so every Windows shard ran out of
# its 45 minutes, the Linux shards took 36 to 45 and a macOS shard 48.
TYPESCRIPT_SHARDS = 8
# The Python core's mutation controls in eight jobs: each reruns the core's suite,
# which takes 32 s alone on a workstation. In two jobs a Windows shard of 513
# controls ran out of its 45 minutes; in four, with 722 controls, three of the
# Windows shards did in push run 53146645270, and the macOS shards took 37 to 39.
PYTHON_SHARDS = 8
# The C# mutation controls in ten jobs. Each mutant rebuilds the core and runs every
# test of conformance/mutations.py's ORACLE filter, which the reference rules of #94
# made about twice as long. In six jobs, the Windows shards took 24 to 32 minutes in
# push run 53042335360 and 28 to more than 45 in push run 53146645270, where the
# Linux shards took 31 to more than 45 and the macOS shards 40 to 48. Every shard
# also builds and checks its scratch trees for each group of controls, so ten
# shards take more than six tenths as long each.
DOTNET_SHARDS = 10
JOBS = {
    "checks": ("checks", None),
    "compare": ("compare", None),
    **{
        f"mutations-typescript-{k}": (
            "mutations-typescript",
            f"{k}/{TYPESCRIPT_SHARDS}",
        )
        for k in range(1, TYPESCRIPT_SHARDS + 1)
    },
    **{
        f"mutations-dotnet-{k}": ("mutations-dotnet", f"{k}/{DOTNET_SHARDS}")
        for k in range(1, DOTNET_SHARDS + 1)
    },
    **{
        f"mutations-python-{k}": ("mutations-python", f"{k}/{PYTHON_SHARDS}")
        for k in range(1, PYTHON_SHARDS + 1)
    },
    "adapter-mutations": ("adapter-mutations", None),
    "adapter-tests": ("adapter-tests", None),
    **{
        f"adapter-hosts-{k}": ("adapter-hosts", f"{k}/{HOST_SHARDS}")
        for k in range(1, HOST_SHARDS + 1)
    },
}
# On macOS, CI runs the jobs as these five groups, each on one runner, one job after
# another. An account runs at most five macOS jobs at once, shared with its other
# repositories, and GitHub cancels a job that no macOS runner took within 15 to 35
# minutes: of eleven macOS jobs of 4 to 9.5 minutes each, most waited and some never
# ran. A group has 240 minutes. In push run 53042335360 four groups took 91 to 102
# minutes; in push run 53146645270 all four ran out of 135, after C# shards of 40 to
# 48 minutes each of six, TypeScript shards of 48 each of four, Python shards of 37 to
# 39 each of four, compare 14 and the host shards 13 together, about 700 minutes in
# all. By those times, with ten C# shards of about 29 minutes, eight TypeScript shards
# of 26 and eight Python shards of 21, each group takes about 150 minutes; in push run
# 53184180925 they took 143 to 170, and the group with checks reached adapter-tests
# after 121. The group
# with every host shard gathers their records itself, so macOS needs no hosts job. A
# group runs each setup gate once and its jobs in the order given, except that checks
# comes last and its group's name ends with it: the group uploads the packages that
# checks built, and ci.yml prints their checksums. scripts/workflows.py requires both,
# and the groups to hold every job once.
GROUPS = {
    "adapter-hosts-tests-dotnet-9-10-python-7-8-checks": (
        *(f"adapter-hosts-{k}" for k in range(1, HOST_SHARDS + 1)),
        "mutations-dotnet-9",
        "mutations-dotnet-10",
        "mutations-python-7",
        "mutations-python-8",
        "adapter-tests",
        "checks",
    ),
    **{
        f"mutations-dotnet-{k}-{k + 1}-typescript-{k}-{k + 1}-python-{k}-{k + 1}": tuple(
            f"mutations-{part}-{n}"
            for part in ("dotnet", "typescript", "python")
            for n in (k, k + 1)
        )
        for k in (1, 3, 5)
    },
    "adapter-mutations-dotnet-7-8-typescript-7-8-compare": (
        "compare",
        "mutations-dotnet-7",
        "mutations-dotnet-8",
        "mutations-typescript-7",
        "mutations-typescript-8",
        "adapter-mutations",
    ),
}
# Scratch trees a job's mutation gates run side by side, unless PERTURB_JOBS is set:
# a pytest run uses one core, a dotnet test several. In adapter-mutations the C#
# half ended three minutes before the Python half with two each.
TREES = {
    **{f"mutations-python-{k}": "4" for k in range(1, PYTHON_SHARDS + 1)},
    "adapter-mutations": "3",
}
SETUP = (
    [*PIP, "--require-hashes", "-r", "python/dev.lock", "-r", "python/build.lock"],
    [*PIP, "--no-deps", "-e", "python"],
)


def steps(job=None, quick=False, gather=False):
    """Each gate of ``job`` with the scratch trees of its mutation gates (None for
    PERTURB_JOBS or the default). A group runs its jobs' gates in order, each setup
    gate and the TypeScript install once, and gathers the host shards' records
    after its last shard when it holds them all."""
    if job not in GROUPS or job in JOBS:
        trees = TREES.get(job, "2") if job else None
        for gate in gates(job, quick, gather):
            yield trees, gate
        return
    members = GROUPS[job]
    shards = [f"adapter-hosts-{k}" for k in range(1, HOST_SHARDS + 1)]
    ran = []
    for member in members:
        for gate in gates(member):
            if (gate in SETUP or gate == TYPESCRIPT[0]) and gate in ran:
                continue
            ran.append(gate)
            yield TREES.get(member, "2"), gate
        if set(shards) <= set(members) and member == max(shards, key=members.index):
            for gate in gates(gather=True):
                if gate not in SETUP:
                    yield None, gate


def gates(job=None, quick=False, gather=False):
    """The gates of ``job``, or every gate in order. A gate split across jobs
    runs whole without a job. ``quick`` keeps the gates of checks that need
    neither a sampled sweep, a soak nor a package: lint, types, both SDKs' unit
    tests, formatting, dependency direction and the documents' live tables.
    ``gather`` checks the records that the adapter-hosts jobs left together. A
    group's gates are those of its jobs (steps)."""
    if job in GROUPS and job not in JOBS:
        for _, gate in steps(job):
            yield gate
        return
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

    yield SETUP[0]
    if runs("checks"):
        yield [PY, "scripts/workflows.py"]
    yield SETUP[1]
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
    # The difficulties of hand-written fault tests that docs/build-or-adopt.md cites.
    yield [PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "samples/diy"]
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
    yield from TYPESCRIPT
    yield [PY, "conformance/fitness.py"]
    # The site's limit on paragraph length, which the Pages workflow enforces.
    yield [PY, "site/check.py", "--paragraphs"]
    # The reference interpreter must still compute every vector; the suites
    # above already ran the three SDKs against them.
    yield [PY, "conformance/generate.py", "--check", "--oracle-only"]
    if group == "checks" and not quick:
        yield [PY, "conformance/mutations.py", "--common-mode"]
    yield [
        PY,
        "integrations/agents/table.py",
        "--check",
        "README.md",
        "docs/integrations.md",
    ]
    if quick:
        return
    # The three SDKs against the reference on 10,000 more sampled cases.
    yield [PY, "conformance/generate.py", "--sweep", "10000"]
    # The three command lines' readers on edited records, searches and definitions.
    yield [PY, "conformance/readers.py"]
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
        yield [PY, "reference/approval/check.py"]
        yield [PY, "reference/retrieval/check.py"]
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
    # The TypeScript package that the TypeScript gates built, as npm would publish it.
    yield [
        NPM,
        "pack",
        "./typescript",
        "--pack-destination",
        "dist",
        "--ignore-scripts",
    ]
    # The same .nupkg bytes from a second checkout of the commit (#41).
    yield [PY, "conformance/reproducible.py"]
    yield [PY, "conformance/install.py"]
    if group is None:
        yield [PY, "conformance/adapters.py"]


def split(group, shard):
    """The gates of a job other than checks, after the setup gates."""
    if group == "compare":
        # The three CLIs on every experiment: the Release CLI, which in a full run
        # the C# test gate builds, and the TypeScript CLI, which the TypeScript
        # gates build; compare.py builds the samples it runs itself.
        yield ["dotnet", "restore", "dotnet/Perturb.Cli", "--locked-mode"]
        yield ["dotnet", "build", "dotnet/Perturb.Cli", "-c", "Release", "--no-restore"]
        yield from TYPESCRIPT[:2]
        yield [PY, "conformance/compare.py"]
        # Reference applications B and C in three languages, their records and
        # searches in three CLIs.
        yield [PY, "reference/approval/check.py"]
        yield [PY, "reference/retrieval/check.py"]
    elif group == "mutations-typescript":
        # Wrong rules in the TypeScript engine; each worker builds its own copy.
        yield TYPESCRIPT[0]
        yield [PY, "conformance/mutations.py", "--part", "typescript", "--shard", shard]
    elif group == "mutations-python":
        yield [PY, "conformance/mutations.py", "--part", "python", "--shard", shard]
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
            # full run the C# test gate builds, and the reference application's
            # searches are verified and compared in the three command lines.
            yield ["dotnet", "restore", "dotnet/Perturb.Cli", "--locked-mode"]
            yield [
                "dotnet",
                "build",
                "dotnet/Perturb.Cli",
                "-c",
                "Release",
                "--no-restore",
            ]
        if part in ("tests", "hosts"):
            # The tests run the TypeScript command line and harness, and the
            # hosts the Node.js host that its build compiles.
            yield from TYPESCRIPT[:2]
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
    choice.add_argument("--job", choices=[*JOBS, *GROUPS])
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
    for tool in (["dotnet", "--version"], [PY, "--version"], ["node", "--version"]):
        # A job whose gates need no Node.js may run where it is missing.
        found = shutil.which(tool[0], path=env["PATH"])
        print(
            "Toolchain:",
            subprocess.run(
                [found, *tool[1:]], capture_output=True, text=True, env=env, check=False
            ).stdout.strip()
            if found
            else f"{tool[0]} not found",
            flush=True,
        )
    times = []
    for trees, gate in steps(job, arguments.quick, arguments.gather):
        if gate == "clean-dist":
            shutil.rmtree(ROOT / "dist", ignore_errors=True)
            continue
        command = " ".join(str(part) for part in gate)
        print("==>", command, flush=True)
        begun = time.monotonic()
        scratch = {"PERTURB_JOBS": os.environ.get("PERTURB_JOBS") or trees}
        failed = subprocess.run(
            gate, cwd=ROOT, env={**env, **scratch} if trees else env, check=False
        ).returncode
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

"""Reference application B's tests in the three languages, and its records in
the three command lines.

Usage: python reference/approval/check.py

Run from the repository root after building the C# command line in Release
(``dotnet build dotnet/Perturb.Cli -c Release``) and the TypeScript package
(``npm run build --prefix typescript``), with Node.js 22.18 or later on the
path. Each language's tests print the summaries in ``expected`` and write the
files of every run into a scratch folder. The three languages must write the
same files, apart from the manifest, and each command line must replay every
record to its verdict's exit code.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "reference/approval"
NODE = shutil.which("node") or "node"
LANGUAGES = ("python", "dotnet", "typescript")
CLI = {
    "python": [sys.executable, "-m", "perturb.cli"],
    "dotnet": [
        "dotnet",
        ROOT / "dotnet/Perturb.Cli/bin/Release/net10.0/Perturb.Cli.dll",
    ],
    "typescript": [NODE, ROOT / "typescript/dist/src/cli.js"],
}
NAMES = ("approval", "approval-loss", "approval-v1")
POLICIES = ("naive", "guarded", "enforced")
EXIT = {"passed": 0, "violation": 1, "incomplete": 3}
# The manifest as run.json and report.html write it, without whitespace.
MANIFEST = re.compile(rb'"manifest":\{[^{}]*\}')
FILES = ("run.json", "stats.json", "junit.xml", "report.html")


def tested(out):
    """Each language's tests, writing their records under ``out``."""
    written = {**os.environ, "PERTURB_REFERENCE_OUT": str(out)}
    paths = os.pathsep.join(
        str(p) for p in (ROOT / "python", HERE / "python", HERE / "python/tests")
    )
    env = {**written, "PYTHONPATH": paths, "MYPYPATH": paths}
    python = HERE / "python"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--config-file",
            ROOT / "python/pyproject.toml",
            "--strict",
            python,
        ],
        env=env,
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            python,
            python / "tests",
        ],
        env=env,
        check=True,
        timeout=600,
    )
    tests = HERE / "dotnet/PurchaseApproval.Tests"
    subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)
    for project in (
        HERE / "dotnet/PurchaseApproval/PurchaseApproval.csproj",
        tests / "PurchaseApproval.Tests.csproj",
    ):
        subprocess.run(
            [
                "dotnet",
                "format",
                project,
                "whitespace",
                "--verify-no-changes",
                "--no-restore",
            ],
            check=True,
        )
    subprocess.run(
        ["dotnet", "test", tests, "-c", "Release", "--no-restore"],
        env=written,
        check=True,
        timeout=900,
    )
    compiler = ROOT / "typescript/node_modules/typescript/bin/tsc"
    subprocess.run([NODE, compiler, "-p", HERE / "typescript"], check=True)
    subprocess.run(
        [NODE, "--test", HERE / "typescript/test/approval.test.ts"],
        env=written,
        check=True,
        timeout=600,
    )


def compared(out):
    """The three languages' files of each run are the same apart from the
    manifest, and every command line replays every record to its verdict's
    exit code."""
    replays = 0
    for name in NAMES:
        for policy in POLICIES:
            folders = [out / lang / f"{name}-{policy}" for lang in LANGUAGES]
            for file in FILES:
                python, *others = (
                    MANIFEST.sub(b"", (folder / file).read_bytes())
                    for folder in folders
                )
                for folder, other in zip(folders[1:], others, strict=True):
                    assert other == python, (file, folder)
            for folder, lang in zip(folders, LANGUAGES, strict=True):
                record = json.loads((folder / "run.json").read_bytes())
                assert record["manifest"]["perturb.sdk"] == lang, folder
                for command in CLI.values():
                    process = subprocess.run(
                        [*command, "replay", folder / "run.json"],
                        capture_output=True,
                        timeout=120,
                    )
                    expected = EXIT[record["verdict"]]
                    assert process.returncode == expected, (
                        command[-1],
                        folder,
                        process.returncode,
                        process.stdout[-2000:],
                        process.stderr[-2000:],
                    )
                    replays += 1
    print(
        f"reference application B: {len(NAMES) * len(POLICIES)} runs written alike "
        f"in {len(LANGUAGES)} languages and {replays} replays in three command lines"
    )


def main():
    with TemporaryDirectory() as scratch:
        out = Path(scratch)
        tested(out)
        compared(out)


if __name__ == "__main__":
    main()

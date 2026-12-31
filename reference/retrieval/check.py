"""Reference application C's tests in the three languages, and its records and
searches in the three command lines.

Usage: python reference/retrieval/check.py

Run from the repository root after building the C# command line in Release
(``dotnet build dotnet/Perturb.Cli -c Release``) and the TypeScript package
(``npm run build --prefix typescript``), with Node.js 22.18 or later on the
path. Each language's tests print the summaries in ``expected`` and write the
files of every run and every search into a scratch folder. The three languages
must write the same files, apart from the manifest; each command line must
replay every record to its verdict's exit code, and verify every search to its
verdict's exit code with the same lines.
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
HERE = ROOT / "reference/retrieval"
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
RUNS = ("fallback", "fallback-v1")
SEARCHES = ("fallback", "lanes")
POLICIES = ("naive", "verified")
EXIT = {"passed": 0, "violation": 1, "incomplete": 3}
# The manifest as the records and pages write it, without whitespace.
MANIFEST = re.compile(rb'"manifest":\{[^{}]*\}')
RUN_FILES = ("run.json", "stats.json", "junit.xml", "report.html")
SEARCH_FILES = ("explore.json", "explore.html", "junit.xml")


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
    tests = HERE / "dotnet/TravelPolicy.Tests"
    subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)
    for project in (
        HERE / "dotnet/TravelPolicy/TravelPolicy.csproj",
        tests / "TravelPolicy.Tests.csproj",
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
        [NODE, "--test", HERE / "typescript/test/retrieval.test.ts"],
        env=written,
        check=True,
        timeout=600,
    )


def alike(folders, files):
    """The files of one run or search are the same in the three languages,
    apart from the manifest."""
    for file in files:
        python, *others = (
            MANIFEST.sub(b"", (folder / file).read_bytes()) for folder in folders
        )
        for folder, other in zip(folders[1:], others, strict=True):
            assert other == python, (file, folder)


def replayed(command, action, path, expected):
    """What one command line prints for one record, after checking its exit
    code."""
    process = subprocess.run([*command, action, path], capture_output=True, timeout=120)
    assert process.returncode == expected, (
        command[-1],
        path,
        process.returncode,
        process.stdout[-2000:],
        process.stderr[-2000:],
    )
    return process.stdout.replace(b"\r\n", b"\n")


def compared(out):
    """The three languages' files of each run and search are the same apart
    from the manifest; every command line replays every record and verifies
    every search to its verdict's exit code, and the three print the same
    lines for a search."""
    replays = 0
    for name in RUNS:
        for policy in POLICIES:
            folders = [out / lang / f"{name}-{policy}" for lang in LANGUAGES]
            alike(folders, RUN_FILES)
            for folder, lang in zip(folders, LANGUAGES, strict=True):
                record = json.loads((folder / "run.json").read_bytes())
                assert record["manifest"]["perturb.sdk"] == lang, folder
                for command in CLI.values():
                    replayed(
                        command, "replay", folder / "run.json", EXIT[record["verdict"]]
                    )
                    replays += 1
    verified = 0
    for name in SEARCHES:
        for policy in POLICIES:
            folders = [out / lang / f"search-{name}-{policy}" for lang in LANGUAGES]
            findings = sorted(p.name for p in folders[0].glob("finding-*.json"))
            for folder in folders[1:]:
                assert sorted(p.name for p in folder.glob("finding-*.json")) == (
                    findings
                ), folder
            alike(folders, (*SEARCH_FILES, *findings))
            printed = set()
            for folder, lang in zip(folders, LANGUAGES, strict=True):
                record = json.loads((folder / "explore.json").read_bytes())
                assert record["manifest"]["perturb.sdk"] == lang, folder
                for command in CLI.values():
                    printed.add(
                        replayed(
                            command,
                            "verify-search",
                            folder / "explore.json",
                            EXIT[record["verdict"]],
                        )
                    )
                    verified += 1
            assert len(printed) == 1, (name, policy, printed)
    print(
        f"reference application C: {len(RUNS) * len(POLICIES)} runs and "
        f"{len(SEARCHES) * len(POLICIES)} searches written alike in "
        f"{len(LANGUAGES)} languages, {replays} replays and {verified} "
        "verified searches in three command lines"
    )


def main():
    with TemporaryDirectory() as scratch:
        out = Path(scratch)
        tested(out)
        compared(out)


if __name__ == "__main__":
    main()

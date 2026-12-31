"""Pack the .NET packages again in a second checkout of the same commit and
require the bytes in dist (#41): one commit and SDK give the same .nupkg in any
checkout, at any time. The checkout holds the working tree's uncommitted
changes too, so a pack of a dirty tree is compared with its own sources."""

import hashlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from perturb.model import SDK_VERSION

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
PROJECTS = ("Perturb", "Perturb.Cli", "Perturb.Extensions.AI")


def git(*args: str, cwd: Path = ROOT) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True
    ).stdout


def overlay(checkout: Path) -> None:
    """Make the checkout of HEAD hold what the working tree holds: changed and
    untracked files copied, deleted ones removed."""
    changed = git("diff", "--name-only", "-z", "HEAD").split(b"\0")
    untracked = git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
    for name in filter(None, [*changed, *untracked]):
        relative = name.decode("utf-8")
        source, target = ROOT / relative, checkout / relative
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        elif target.is_file():
            target.unlink()


def entries(path: Path) -> dict[str, str]:
    with zipfile.ZipFile(path) as archive:
        return {
            info.filename: f"{hashlib.sha256(archive.read(info)).hexdigest()[:16]} "
            f"{info.date_time}"
            for info in archive.infolist()
        }


def main() -> None:
    with TemporaryDirectory() as scratch:
        checkout = Path(scratch) / "checkout"
        out = Path(scratch) / "out"
        git("worktree", "add", "--detach", str(checkout), "HEAD")
        try:
            overlay(checkout)
            for project in PROJECTS:
                subprocess.run(
                    [
                        "dotnet",
                        "pack",
                        checkout / "dotnet" / project,
                        "-c",
                        "Release",
                        "-o",
                        out,
                        "-nologo",
                        "-v",
                        "q",
                    ],
                    check=True,
                )
            # The negative control: with the files' own times and the checkout's
            # path in the assembly, the same sources pack to other bytes.
            subprocess.run(
                [
                    "dotnet",
                    "pack",
                    checkout / "dotnet" / "Perturb",
                    "-c",
                    "Release",
                    "-o",
                    out / "control",
                    "-nologo",
                    "-v",
                    "q",
                    "-p:DeterministicTimestamp=false",
                    "-p:ContinuousIntegrationBuild=false",
                ],
                check=True,
            )
        finally:
            git("worktree", "remove", "--force", str(checkout))
        control = out / "control" / f"Perturb.{SDK_VERSION}.nupkg"
        assert control.read_bytes() != (DIST / control.name).read_bytes(), (
            "The comparison cannot fail: a pack without fixed times and paths "
            "gave the same bytes"
        )
        differ = []
        for project in PROJECTS:
            name = f"{project}.{SDK_VERSION}.nupkg"
            first, second = DIST / name, out / name
            digests = [
                hashlib.sha256(p.read_bytes()).hexdigest() for p in (first, second)
            ]
            print(digests[0], name)
            if digests[0] != digests[1]:
                before, after = entries(first), entries(second)
                differ.append(
                    f"{name}: {digests[1]} from the second checkout; differing entries: "
                    + ", ".join(
                        sorted(
                            k
                            for k in before.keys() | after.keys()
                            if before.get(k) != after.get(k)
                        )
                    )
                )
    if differ:
        sys.exit("\n".join(differ))
    print(
        f"Reproducible: {len(PROJECTS)} .NET packages, the same bytes from a second checkout"
    )


if __name__ == "__main__":
    main()

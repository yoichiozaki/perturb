"""Pack the .NET packages again in a second checkout of the same commit and
require the bytes in dist (#41): one commit and SDK give the same .nupkg in any
checkout, at any time. The checkout holds the working tree's uncommitted
changes too, so a pack of a dirty tree is compared with its own sources."""

import difflib
import hashlib
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
VERSION = ET.parse(ROOT / "dotnet/Directory.Build.props").findtext(
    "PropertyGroup/Version"
)
PROJECTS = ("Perturb", "Perturb.Cli", "Perturb.Extensions.AI")
TEXT = (".nuspec", ".json", ".xml", ".rels", ".psmdcp", ".md", ".txt")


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


def explain(first: Path, second: Path, names: list[str], checkout: Path) -> list[str]:
    """Why each differing entry differs: a diff of a text entry, and whether a
    binary one names the second checkout's folder, which a source path that the
    build did not map to /_/ puts there."""
    lines = []
    with zipfile.ZipFile(first) as before, zipfile.ZipFile(second) as after:
        for name in names:
            if name not in before.namelist() or name not in after.namelist():
                lines.append(f"  {name}: in one package only")
                continue
            old, new = before.read(name), after.read(name)
            if name.endswith(TEXT):
                diff = difflib.unified_diff(
                    old.decode("utf-8", "replace").splitlines(),
                    new.decode("utf-8", "replace").splitlines(),
                    f"dist/{name}",
                    f"second/{name}",
                    lineterm="",
                    n=1,
                )
                lines += [f"  {line}" for line in list(diff)[:40]]
            else:
                named = any(
                    str(checkout).encode(encoding) in new
                    for encoding in ("utf-8", "utf-16-le")
                )
                lines.append(
                    f"  {name}: {len(old)} and {len(new)} bytes; "
                    + ("names" if named else "does not name")
                    + f" {checkout}"
                )
    return lines


def main() -> None:
    with TemporaryDirectory() as scratch:
        # The real path: macOS's temporary folder is a link (/var to
        # /private/var), and git names a worktree by its real path, so the build
        # would find its sources outside the repository root it maps to /_/.
        checkout = Path(scratch).resolve() / "checkout"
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
        control = out / "control" / f"Perturb.{VERSION}.nupkg"
        assert control.read_bytes() != (DIST / control.name).read_bytes(), (
            "The comparison cannot fail: a pack without fixed times and paths "
            "gave the same bytes"
        )
        differ = []
        for project in PROJECTS:
            name = f"{project}.{VERSION}.nupkg"
            first, second = DIST / name, out / name
            digests = [
                hashlib.sha256(p.read_bytes()).hexdigest() for p in (first, second)
            ]
            print(digests[0], name)
            if digests[0] != digests[1]:
                before, after = entries(first), entries(second)
                names = sorted(
                    k
                    for k in before.keys() | after.keys()
                    if before.get(k) != after.get(k)
                )
                differ.append(
                    f"{name}: {digests[1]} from the second checkout; differing entries: "
                    + ", ".join(names)
                )
                differ += explain(first, second, names, checkout)
    if differ:
        sys.exit("\n".join(differ))
    print(
        f"Reproducible: {len(PROJECTS)} .NET packages, the same bytes from a second checkout"
    )


if __name__ == "__main__":
    main()

"""Verify what .github/workflows/release.yml publishes (docs/releasing.md, #41).

Usage: python scripts/release.py RUN BUILT OUT

RUN is a run of ci.yml for HEAD, BUILT the dist folder of the artifact that its
Linux checks job uploaded, and OUT a folder to create. The run must serve as HEAD's
release receipt (scripts/cloud.py --receipt): a full run in which every planned job
passed on every system. BUILT must hold exactly the five packages of the versions
that HEAD names, each with the SHA-256 that the Linux checks job printed in its
"Package checksums" step. The packages are copied into OUT/pypi, OUT/nuget and
OUT/npm, one folder for each registry's job, and npm's dist-tag goes to
GITHUB_OUTPUT: next for a prerelease, latest otherwise. Nothing is published here.
"""

import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree as ET

import cloud

ROOT = Path(__file__).resolve().parents[1]
# The job whose packages are published, and the step in which it prints them.
BUILDER = "qualify (ubuntu-latest, checks)"
STEP = '##[group]Run python -c "import hashlib'
DIGEST = re.compile(r"([0-9a-f]{64}) (\S+)")


def packages(root=ROOT):
    """The file name of each package that the checks job builds, by registry, in
    the versions that the checkout at ``root`` names."""
    project = tomllib.loads((root / "python/pyproject.toml").read_text("utf-8"))
    wheel = re.sub(r"[-_.]+", "_", project["project"]["name"])
    version = ET.parse(root / "dotnet/Directory.Build.props").findtext(
        "PropertyGroup/Version"
    )
    npm = json.loads((root / "typescript/package.json").read_text("utf-8"))
    return {
        "pypi": [f"{wheel}-{project['project']['version']}-py3-none-any.whl"],
        "nuget": [
            f"{name}.{version}.nupkg"
            for name in ("Perturb", "Perturb.Cli", "Perturb.Extensions.AI")
        ],
        "npm": [f"{npm['name']}-{npm['version']}.tgz"],
    }


def printed(log):
    """The digests that the "Package checksums" step of a job's log printed, by
    file name; lines before or after that step do not count."""
    found = {}
    inside = False
    for raw in log.splitlines():
        line = cloud.STAMP.sub("", cloud.ESCAPE.sub("", raw)).rstrip()
        if line.startswith("##[group]"):
            inside = line.startswith(STEP)
            continue
        match = DIGEST.fullmatch(line)
        if inside and match:
            found.setdefault(match.group(2), set()).add(match.group(1))
    return found


def decide(expected, built, sums):
    """What stops ``built`` (file name to SHA-256) from being published, given the
    ``expected`` names (packages()) and the digests the checks job printed
    (printed()): a missing, extra or unprinted package, or one whose bytes differ."""
    wanted = [name for names in expected.values() for name in names]
    problems = [
        f"{name} is not in the artifact" for name in wanted if name not in built
    ]
    problems += [
        f"{name} is in the artifact but not a package of this commit's versions"
        for name in sorted(built)
        if name not in wanted
    ]
    for name in wanted:
        if name not in built:
            continue
        digests = sums.get(name, set())
        if not digests:
            problems.append(f"the checks job printed no digest for {name}")
        elif digests != {built[name]}:
            problems.append(
                f"{name} has SHA-256 {built[name]}, the checks job printed "
                f"{', '.join(sorted(digests))}"
            )
    return problems


def tag(version):
    """npm's dist-tag: a prerelease must not become latest."""
    return "next" if "-" in version else "latest"


def cases():
    """None when decide(), printed() and tag() refuse every known fault, else the
    problem: the real versions pass with their own digests, and a changed byte, a
    missing package, another version's package, an extra file and a digest printed
    before or after the step are each refused."""
    expected = packages()
    names = [name for group in expected.values() for name in group]
    built = {name: hashlib.sha256(name.encode()).hexdigest() for name in names}
    step = [
        '2027-01-02T00:55:00.0000000Z ##[group]Run python -c "import hashlib, pathlib; ..."',
        "2027-01-02T00:55:00.0000000Z ##[endgroup]",
        *(f"2027-01-02T00:55:01.0000000Z {built[n]} {n}" for n in names),
        "2027-01-02T00:55:02.0000000Z ##[group]Run mkdir perturb-host",
    ]
    log = "\n".join(step)
    if problems := decide(expected, built, printed(log)):
        return f"the real packages are refused: {problems}"
    first, last = names[0], names[-1]
    other = last.replace(".tgz", "-1.tgz")
    outside = f"2027-01-02T00:54:00.0000000Z {built[first]} {first}"
    faults = {
        "a changed byte": (built | {first: "0" * 64}, log),
        "a missing package": ({n: d for n, d in built.items() if n != first}, log),
        "another version's package": (
            {n: d for n, d in built.items() if n != last} | {other: built[last]},
            log,
        ),
        "an extra package": (built | {"notes.txt": built[first]}, log),
        # As reproducible.py prints digests before the step, and a later step might.
        "a digest printed outside the step": (
            built,
            "\n".join(
                [outside, *(line for line in step if first not in line), outside]
            ),
        ),
    }
    for fault, (files, text) in faults.items():
        if not decide(expected, files, printed(text)):
            return f"decide() accepts {fault}"
    if (tag("2.0.0-rc.1"), tag("2.0.0")) != ("next", "latest"):
        return "a prerelease would become npm's latest"
    return None


def main(argv):
    if len(argv) != 3:
        raise SystemExit(__doc__)
    identifier, built_dir, out = argv[0], Path(argv[1]), Path(argv[2])
    if not cloud.release(identifier):
        raise SystemExit(f"Run {identifier} is not a release receipt of HEAD")
    repository = cloud.run(
        "gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"
    ).stdout.strip()
    jobs = cloud.gh_json("run", "view", identifier, "--json", "jobs")["jobs"]
    (job,) = [j["databaseId"] for j in jobs if j["name"] == BUILDER]
    log = cloud.run(
        "gh",
        "api",
        "--allow-escape-sequences",
        f"repos/{repository}/actions/jobs/{job}/logs",
    ).stdout
    expected = packages()
    built = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(built_dir.iterdir())
        if path.is_file()
    }
    problems = decide(expected, built, printed(log))
    if problems:
        raise SystemExit("Not published:\n" + "\n".join(problems))
    for registry, names in expected.items():
        (out / registry).mkdir(parents=True)
        for name in names:
            shutil.copyfile(built_dir / name, out / registry / name)
            print(built[name], name)
    npm = json.loads((ROOT / "typescript/package.json").read_text("utf-8"))
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as file:
            file.write(f"npm-tag={tag(npm['version'])}\n")
    print(f"Verified: {len(built)} packages with the digests of run {identifier}")


if __name__ == "__main__":
    main(sys.argv[1:])

"""Choose the qualification jobs and systems of a hosted CI run.

Usage: python scripts/scope.py >> "$GITHUB_OUTPUT"
Reads the event from the environment that .github/workflows/ci.yml sets (EVENT,
BASE, HEAD, MACOS, GITHUB_REPOSITORY) and prints the outputs matrix (the qualify
jobs and their systems), hosts (the systems of the hosts job) and full.

A change set that touches only documentation runs the checks job alone, because it
holds every gate that reads documentation: the live tables of the README and
docs/integrations.md and the README's own-agent example. Any other change, a manual
run, and a change set this script cannot read in full run every job: the mutation
controls on Linux, the others on every system. A pull
request's change set runs from its base (BASE). A push's runs from the newest
commit on main whose push run passed every job, not from the previous push: GitHub
replaces a waiting run on main with a newer one, and a commit whose run failed or
never ran must not pass behind a documentation commit.
"""

import json
import os
import subprocess
import sys

from qualify import GROUPS, JOBS, MUTATIONS

SYSTEMS = ["windows-latest", "ubuntu-latest"]
MACOS = "macos-latest"
# Systems that run every job outside qualify.py's MUTATIONS as its GROUPS, which
# gather the host shards' records themselves; the other systems run each job alone
# and a hosts job.
GROUPED = (MACOS,)
# The one system that runs the jobs of qualify.py's MUTATIONS: whether a test catches
# a wrong rule does not depend on the system, and their shards are nine tenths of a
# run's work.
MUTATING = "ubuntu-latest"
# The compare API lists at most this many files; a longer list may be cut short.
LISTED = 300
# Push runs on main searched for the last one that passed every job.
SEARCHED = 30
# The gates that read documentation; scripts/workflows.py keeps them in checks.
READERS = ("integrations/agents/table.py", "conformance/install.py")
# The job of ci.yml that checks the agent host shards' records together.
GATHER = "hosts"


def documentation(path):
    """Whether no qualification gate outside the checks job reads ``path``. The
    package readmes (python/README.md, dotnet/*/README.md) and the contract in spec/
    are not documentation here: the packages and the conformance gates read them."""
    top = "/" not in path
    return (
        path.startswith("docs/")
        or (top and path.endswith(".md"))
        or (
            path.startswith(".github/")
            and path.count("/") == 1
            and path.endswith(".md")
        )
    )


def jobs(paths):
    """The jobs that ``paths`` need: every job unless all are documentation."""
    if paths and all(map(documentation, paths)):
        return ["checks"]
    return list(JOBS)


def matrix(selected, systems):
    """The qualify jobs of a run, as a matrix of (os, job) entries: every job of
    ``selected`` on every system, longest first, except that only MUTATING runs the
    jobs of MUTATIONS and a grouped system runs the others as the groups. The groups
    come first: macOS runners are the scarcest."""
    full = selected == list(JOBS)
    grouped = [s for s in systems if full and s in GROUPED]
    include = [{"os": s, "job": g} for g in GROUPS for s in grouped]
    include += [
        {"os": s, "job": j}
        for j in selected
        for s in systems
        if s not in grouped and (s == MUTATING or j not in MUTATIONS)
    ]
    return {"include": include}


def api(path):
    """GitHub's answer for ``path``, or None when gh fails or answers no object."""
    process = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, check=False
    )
    if process.returncode:
        print(f"scope: {path} failed: {process.stderr.strip()}", file=sys.stderr)
        return None
    try:
        answer = json.loads(process.stdout)
    except ValueError:
        print(f"scope: unreadable {path}: {process.stdout[:200]}", file=sys.stderr)
        return None
    return answer if isinstance(answer, dict) else None


def qualified(repository, head):
    """The newest commit other than ``head`` whose push run on main passed every
    job of qualify.py and the job that gathers the host shards, or None."""
    listing = api(
        f"repos/{repository}/actions/workflows/ci.yml/runs"
        f"?branch=main&event=push&status=success&per_page={SEARCHED}"
    )
    for run in (listing or {}).get("workflow_runs") or []:
        if run.get("head_sha") == head:
            continue
        answer = api(
            f"repos/{repository}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100"
        )
        passed = {
            job["name"]
            for job in (answer or {}).get("jobs") or []
            if job.get("conclusion") == "success"
        }
        if all(
            any(n.startswith("qualify (") and n.endswith(f", {j})") for n in passed)
            for j in JOBS
        ) and any(n.startswith(f"{GATHER} (") for n in passed):
            return run["head_sha"]
    return None


def changed(repository, base, head):
    """The files that differ between ``base`` and ``head``, renamed files under both
    names, or None when the comparison may be incomplete."""
    answer = api(f"repos/{repository}/compare/{base}...{head}")
    if answer is None:
        return None
    files = answer.get("files") or []
    if len(files) >= LISTED:
        print(f"scope: {len(files)} files listed, possibly more", file=sys.stderr)
        return None
    paths = []
    for entry in files:
        paths.append(entry["filename"])
        if entry.get("previous_filename"):
            paths.append(entry["previous_filename"])
    return paths


def main():
    event = os.environ.get("EVENT", "")
    head = os.environ.get("HEAD", "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    base = None
    if event == "pull_request":
        base = os.environ.get("BASE") or None
    elif event == "push" and head:
        base = qualified(repository, head)
    paths = changed(repository, base, head) if base and head else None
    selected = jobs(paths or [])
    # Pull requests skip macOS, whose minutes cost the most; a manual run may.
    macos = event != "pull_request" and os.environ.get("MACOS") != "false"
    systems = [*SYSTEMS, MACOS] if macos else SYSTEMS
    full = selected == list(JOBS)
    reason = (
        f"{len(paths)} files changed since {base[:12]}"
        if paths is not None
        else f"a {event} run without a readable base"
    )
    print(f"scope: {reason}: {selected} on {systems}", file=sys.stderr)
    print(f"matrix={json.dumps(matrix(selected, systems))}")
    print(f"hosts={json.dumps([s for s in systems if s not in GROUPED])}")
    print(f"full={str(full).lower()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

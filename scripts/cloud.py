"""Run the full qualification on the hosted CI for the current commit and wait for it.

Usage: python scripts/cloud.py [--macos] [--new] [--run ID]

A full run of scripts/qualify.py takes most of an hour on a workstation and keeps
every core busy; .github/workflows/ci.yml runs the same gates as parallel jobs in
about a quarter of an hour. This script finds or starts that run for HEAD and
follows it: it prints each job as it finishes, the end of the log of each job that
failed, and exits 0 only when every job passed.

The run it follows is, in order: the run given with --run; the newest run of the
workflow for HEAD, unless --new; the run of the open pull request of the current
branch after HEAD is pushed to it; or a manual run started on the current branch,
or on a branch of its own, cloud/<commit>, when HEAD is on main or detached. Pushes
never force. A manual run covers Windows and Linux, and macOS with --macos. Jobs
that failed only because no runner took them, which happens to macOS runners, run
again, up to twice; a job that ran and failed is never rerun. It then waits for the
commit's runs of the other workflows, such as the website build that a push to main
starts, and fails if one failed. Needs git, an
authenticated gh and a clean tree, because the run checks the commit, not the
working copy.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = "ci.yml"
# The job that only reports whether the others passed.
AGGREGATE = "qualified"
POLL = 30
RERUNS = 2
TAIL = 40
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")
ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


def run(*command, check=True):
    process = subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and process.returncode:
        detail = (process.stderr or process.stdout).strip()
        raise SystemExit(f"{' '.join(command)} failed: {detail}")
    return process


def gh_json(*command):
    return json.loads(run("gh", *command).stdout or "null")


def runs_for(commit, **filters):
    """The workflow's runs for ``commit``, newest first."""
    options = [f"--{key}={value}" for key, value in filters.items()]
    return gh_json(
        "run",
        "list",
        "--workflow",
        WORKFLOW,
        "--commit",
        commit,
        *options,
        "--json",
        "databaseId,event,createdAt",
        "--limit",
        "20",
    )


def appear(commit, known, attempts=30, **filters):
    """The id of the newest run for ``commit`` that is not in ``known``, waiting
    for it to appear."""
    for _ in range(attempts):
        found = [r for r in runs_for(commit, **filters) if r["databaseId"] not in known]
        if found:
            return found[0]["databaseId"]
        time.sleep(3)
    return None


def start(macos, new):
    """The id of the run to follow for HEAD, pushing and starting it if needed."""
    if run("git", "status", "--porcelain").stdout.strip():
        raise SystemExit("Commit or stash your changes: the run checks HEAD only.")
    commit = run("git", "rev-parse", "HEAD").stdout.strip()
    found = runs_for(commit)
    if found and not new:
        print(f"Following the {found[0]['event']} run of {commit[:12]}")
        return found[0]["databaseId"]
    known = {r["databaseId"] for r in found}
    branch = run("git", "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    branch = branch.stdout.strip()
    if branch in ("", "main"):
        branch = f"cloud/{commit[:12]}"
    print(f"Pushing {commit[:12]} to {branch}", flush=True)
    run("git", "push", "origin", f"{commit}:refs/heads/{branch}")
    pull = gh_json(
        "pr", "list", "--head", branch, "--state", "open", "--json", "number"
    )
    if pull and not new:
        found = appear(commit, known, event="pull_request")
        if found:
            print(f"Following the run of pull request #{pull[0]['number']}")
            return found
    print(f"Starting {WORKFLOW} on {branch}, macOS {'on' if macos else 'off'}")
    started = run(
        "gh",
        "workflow",
        "run",
        WORKFLOW,
        "--ref",
        branch,
        "-f",
        f"macos={str(macos).lower()}",
    )
    link = re.search(r"/actions/runs/(\d+)", started.stdout + started.stderr)
    if link:
        return int(link.group(1))
    found = appear(commit, known, branch=branch, event="workflow_dispatch")
    if not found:
        raise SystemExit(f"No run of {WORKFLOW} appeared for {commit[:12]}")
    return found


def minutes(job):
    try:
        began = datetime.fromisoformat(job["startedAt"])
        ended = datetime.fromisoformat(job["completedAt"])
    except (KeyError, TypeError, ValueError):
        return 0.0
    return max((ended - began).total_seconds(), 0.0) / 60


def tail(repository, job):
    """The end of a job's log, up to its last failed gate."""
    log = run(
        "gh",
        "api",
        "--allow-escape-sequences",
        f"repos/{repository}/actions/jobs/{job['databaseId']}/logs",
        check=False,
    )
    if log.returncode:
        return ["(no log: the job did not run)"]
    lines = [STAMP.sub("", ESCAPE.sub("", line)) for line in log.stdout.splitlines()]
    failed = [i for i, line in enumerate(lines) if line.startswith("Gate failed")]
    end = failed[-1] + 1 if failed else len(lines)
    return lines[max(end - TAIL, 0) : end]


def unstarted(job):
    """Whether a job failed without running a step, as when no runner took it."""
    return job["conclusion"] not in ("success", "skipped") and not job.get("steps")


def follow(identifier):
    """Print the run's jobs as they finish; True when every job passed."""
    repository = run(
        "gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"
    ).stdout.strip()
    fields = "status,conclusion,jobs,url,attempt,headSha"
    reported = set()
    counts = None
    reruns = 0
    while True:
        view = gh_json("run", "view", str(identifier), "--json", fields)
        if counts is None:
            print(f"Run {view['url']} of {view['headSha'][:12]}", flush=True)
        jobs = view["jobs"]
        for job in jobs:
            if job["status"] != "completed" or job["databaseId"] in reported:
                continue
            reported.add(job["databaseId"])
            print(f"{job['conclusion']:>10} {minutes(job):5.1f} min  {job['name']}")
            if job["conclusion"] not in ("success", "skipped") and job.get("steps"):
                if job["name"] != AGGREGATE:
                    print("\n".join(f"    {line}" for line in tail(repository, job)))
        now = (
            sum(job["status"] == "completed" for job in jobs),
            sum(job["status"] == "in_progress" for job in jobs),
            len(jobs),
        )
        if now != counts:
            counts = now
            print(f"{now[0]} of {now[2]} jobs done, {now[1]} running", flush=True)
        if view["status"] == "completed":
            if view["conclusion"] == "success":
                return True
            failed = [
                job
                for job in jobs
                if job["conclusion"] not in ("success", "skipped")
                and job["name"] != AGGREGATE
            ]
            if failed and all(map(unstarted, failed)) and reruns < RERUNS:
                reruns += 1
                print(f"{len(failed)} jobs never started; running them again")
                run("gh", "run", "rerun", str(identifier), "--failed")
                attempted(identifier, view["attempt"])
                continue
            print(f"The run failed: {view['url']}")
            return False
        time.sleep(POLL)


def attempted(identifier, attempt):
    """Wait until the run's next attempt has begun."""
    for _ in range(40):
        time.sleep(3)
        view = gh_json("run", "view", str(identifier), "--json", "attempt")
        if view["attempt"] > attempt:
            return
    raise SystemExit(f"Run {identifier} did not start attempt {attempt + 1}")


def others(identifier):
    """Wait for the newest run of each other workflow for the followed run's commit,
    such as the website build; True when none failed."""
    view = gh_json("run", "view", str(identifier), "--json", "headSha,workflowName")
    fields = "databaseId,workflowName,status,conclusion,url"
    while True:
        newest = {}
        for found in gh_json(
            "run",
            "list",
            "--commit",
            view["headSha"],
            "--json",
            fields,
            "--limit",
            "50",
        ):
            if found["workflowName"] != view["workflowName"]:
                newest.setdefault(found["workflowName"], found)
        if all(r["status"] == "completed" for r in newest.values()):
            break
        time.sleep(POLL)
    passed = True
    for name, found in sorted(newest.items()):
        print(f"{found['conclusion']:>10} workflow {name}: {found['url']}")
        passed &= found["conclusion"] in ("success", "skipped")
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--macos", action="store_true", help="also run on macOS")
    parser.add_argument(
        "--new", action="store_true", help="start a run even if HEAD has one"
    )
    parser.add_argument("--run", type=int, help="follow this run instead")
    arguments = parser.parse_args()
    sys.stdout.reconfigure(errors="replace")
    identifier = arguments.run or start(arguments.macos, arguments.new)
    try:
        passed = follow(identifier)
        # A push runs other workflows too; a qualification pass does not cover them.
        passed = others(identifier) and passed
    except KeyboardInterrupt:
        print(f"\nThe run goes on: python scripts/cloud.py --run {identifier}")
        return 130
    print("Every job passed" if passed else "The hosted qualification failed")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

"""Run the full qualification on the hosted CI for the current commit and wait for it.

Usage: python scripts/cloud.py [--macos] [--new] [--run ID]
       python scripts/cloud.py --receipt [--run ID]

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

With --receipt it starts nothing: it prints the release receipt of HEAD, from the
given run or else the newest run for HEAD that can serve as one. A receipt names
the commit, the workflow run, the jobs that ci.yml plans for a full run on every
system, macOS included, and the jobs the run shows, the scope (full or
documentation only), and the runner image and the CPython, .NET SDK and Node.js
versions that the logs of each system's checks job and of the version jobs state.
It refuses a run that was not full, did not finish, was cancelled, or has a job
that was missing, unplanned, skipped, cancelled or failed, and a log that does not
state its runner or a version job that set up another version. scripts/receipts.json
holds saved runs that scripts/workflows.py checks the decision on.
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
# Saved runs and the receipt each must yield.
RECEIPTS = ROOT / "scripts/receipts.json"
# What a job's log states, as actions/runner, setup-python, setup-dotnet's
# dotnet-install and setup-node print it.
RUNTIMES = {
    "CPython": re.compile(r"Successfully set up CPython \(([^)\s]+)\)"),
    ".NET SDK": re.compile(
        r"dotnet-install: (?:\.NET Core SDK with version '([^']+)' is already"
        r" installed|Installed version is ([\w.-]+))"
    ),
    "Node.js": re.compile(r"^node: v(\S+)$"),
}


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


def plan(workflow):
    """The jobs that a full run of ``workflow``, ci.yml's jobs, shows on every
    system scripts/scope.py knows, macOS included, and the jobs whose logs a receipt
    reads: each system's checks job, with no version to hold to, and each job of a
    literal matrix, with the version that its name gives."""
    import scope  # scripts/ is the first entry of sys.path

    systems = [*scope.SYSTEMS, scope.MACOS]
    names, logs = [], {}
    for key, job in workflow.items():
        matrix = (job.get("strategy") or {}).get("matrix")
        if key == "qualify":
            include = scope.matrix(list(scope.JOBS), systems)["include"]
            found = [f"qualify ({e['os']}, {e['job']})" for e in include]
            logs.update((n, None) for n in found if n.endswith("checks)"))
        elif key == scope.GATHER:
            found = [f"{key} ({s})" for s in systems if s not in scope.GROUPED]
        elif matrix:
            (values,) = matrix.values()
            found = [f"{key} ({v})" for v in values]
            logs.update((f"{key} ({v})", str(v)) for v in values)
        else:
            found = [job.get("name", key)]
        names += found
    return {"jobs": names, "logs": logs}


def stated(log):
    """The runner image and runtime versions that a job's log states."""
    lines = [STAMP.sub("", ESCAPE.sub("", line)).strip() for line in log.splitlines()]
    found = {}
    for i, line in enumerate(lines):
        follows = lines[i + 1] if i + 1 < len(lines) else ""
        if line.startswith("Image: ") and follows.startswith("Version: "):
            found["image"] = f"{line[7:]} {follows[9:]}"
        for name, pattern in RUNTIMES.items():
            match = pattern.search(line)
            if match:
                found.setdefault(name, next(g for g in match.groups() if g))
    return found


def receipt(run, planned, logs):
    """The receipt of ``run``, gh run view's fields, against ``planned`` (plan()),
    the run's scope, and the reasons it cannot serve as a release receipt; ``logs``
    maps a planned job's name to its log, and a full run needs every one. A full run
    shows every planned job; a documentation run ran checks alone, as
    scripts/scope.py chooses for a change of documentation."""
    shown = {job["name"]: job for job in run["jobs"]}
    expected = planned["jobs"]
    qualify = [n for n in shown if n.startswith("qualify (")]
    if set(expected) <= set(shown):
        scope = "full"
    elif qualify and all(n.endswith(", checks)") for n in qualify):
        scope = "documentation only"
    else:
        scope = "unknown"
    refused = []
    if run["status"] != "completed":
        refused.append(f"the run is {run['status']}")
    elif run["conclusion"] != "success":
        refused.append(f"the run ended {run['conclusion']}")
    if scope != "full":
        refused.append(f"the run's scope is {scope}, not full")
    missing = [n for n in expected if n not in shown]
    if missing:
        refused.append(f"{len(missing)} planned jobs are missing: {', '.join(missing)}")
    unplanned = [n for n in shown if n not in expected]
    if unplanned:
        refused.append(f"jobs ci.yml does not plan: {', '.join(unplanned)}")
    unpassed = [
        f"{n} ({job.get('conclusion') or job['status']})"
        for n, job in shown.items()
        if job.get("conclusion") != "success"
    ]
    if unpassed:
        refused.append(f"jobs that did not pass: {', '.join(unpassed)}")
    lines = [
        f"Commit:   {run['headSha']}",
        f"Workflow: {run['workflowName']}, {run['event']} run {run['url']},"
        f" attempt {run['attempt']}",
        f"Scope:    {scope}",
        f"Jobs:     {len(expected)} planned, {len(shown)} shown,"
        f" {len(shown) - len(unpassed)} passed",
    ]
    for name, version in planned["logs"].items():
        if shown.get(name, {}).get("conclusion") != "success":
            continue
        if name not in logs:
            if scope == "full":
                refused.append(f"the log of {name} was not read")
            continue
        facts = stated(logs[name])
        if version is None:
            system = name.split("(", 1)[1].split(",", 1)[0]
            if "image" not in facts:
                refused.append(f"the log of {name} states no runner image")
            runtimes = ", ".join(
                f"{runtime} {facts.get(runtime, 'not stated')}" for runtime in RUNTIMES
            )
            lines.append(f"{system}: {facts.get('image', 'no image')}; {runtimes}")
            continue
        found = [f"{r} {facts[r]}" for r in RUNTIMES if r in facts]
        if not any(f.split()[-1].startswith(f"{version}.") for f in found):
            refused.append(f"{name} set up {', '.join(found) or 'no runtime'}")
        lines.append(f"{name}: {', '.join(found) or 'no runtime stated'}")
    return {"scope": scope, "lines": lines, "refused": refused}


def cases():
    """None when every saved run in RECEIPTS yields its receipt, else the problem.
    A case's plan is the one of the workflow at the run's commit, or "current" for
    ci.yml at HEAD; a case "from" another is that one with its own plan or logs."""
    import yaml

    current = plan(
        yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))[
            "jobs"
        ]
    )
    saved = {}
    for case in json.loads(RECEIPTS.read_text(encoding="utf-8"))["cases"]:
        if "from" in case:
            base = saved[case["from"]]
            logs = {**base.get("logs", {}), **case.get("logs", {})}
            case = {**base, **case, "logs": logs}
        saved[case["name"]] = case
        planned = current if case["plan"] == "current" else case["plan"]
        logs = {name: "\n".join(lines) for name, lines in case.get("logs", {}).items()}
        found = receipt(case["run"], planned, logs)
        if found["scope"] != case["scope"]:
            return f"{case['name']}: scope {found['scope']}, not {case['scope']}"
        reasons = case["refused"]
        unmatched = [r for r in found["refused"] if not any(x in r for x in reasons)]
        unfound = [x for x in reasons if not any(x in r for r in found["refused"])]
        if unmatched or unfound:
            return f"{case['name']}: refused {found['refused']}, not {reasons}"
    return None


def release(identifier):
    """Print the release receipt of HEAD; True when a run serves as one."""
    if run("git", "status", "--porcelain").stdout.strip():
        raise SystemExit("Commit or stash your changes: the plan comes from HEAD.")
    import yaml

    commit = run("git", "rev-parse", "HEAD").stdout.strip()
    planned = plan(
        yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))[
            "jobs"
        ]
    )
    repository = run(
        "gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"
    ).stdout.strip()
    identifiers = (
        [identifier] if identifier else [r["databaseId"] for r in runs_for(commit)]
    )
    if not identifiers:
        print(f"No run of {WORKFLOW} checked {commit[:12]}")
        return False
    fields = "headSha,workflowName,event,url,attempt,status,conclusion,jobs"
    for found in identifiers:
        view = gh_json("run", "view", str(found), "--json", fields)
        if view["headSha"] != commit:
            print(f"Run {found} checked {view['headSha'][:12]}, not HEAD {commit[:12]}")
            return False
        ids = {job["name"]: job["databaseId"] for job in view["jobs"]}
        logs = {}
        for name in planned["logs"]:
            if name in ids:
                log = run(
                    "gh",
                    "api",
                    "--allow-escape-sequences",
                    f"repos/{repository}/actions/jobs/{ids[name]}/logs",
                    check=False,
                )
                logs[name] = log.stdout
        decided = receipt(view, planned, logs)
        print("\n".join(decided["lines"]))
        if not decided["refused"]:
            print("Receipt: every planned job passed on every system")
            return True
        print("\n".join(f"Refused: {reason}" for reason in decided["refused"]))
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--macos", action="store_true", help="also run on macOS")
    parser.add_argument(
        "--new", action="store_true", help="start a run even if HEAD has one"
    )
    parser.add_argument("--run", type=int, help="follow this run instead")
    parser.add_argument(
        "--receipt",
        action="store_true",
        help="print HEAD's release receipt instead of running anything",
    )
    arguments = parser.parse_args()
    sys.stdout.reconfigure(errors="replace")
    if arguments.receipt:
        return 0 if release(arguments.run) else 1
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

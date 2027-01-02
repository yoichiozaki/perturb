"""Reject GitHub workflow and Azure Pipelines YAML that a lenient parser would misread.

A duplicate key silently replaces the earlier value, as when two jobs merge into one.
The hosted CI matrix must run the jobs that scripts/scope.py chooses, every job of
scripts/qualify.py unless a change is documentation only, and those jobs, with the
job that checks the agent host shards' records together, must run every gate of a
full qualification. Only Linux runs the mutation controls, and their jobs hold
nothing else. qualify.py's groups run every other job on macOS and gather the host
shards themselves. The jobs that build the
TypeScript engine must set up the pinned Node.js. CI must run exactly the Python
minors that the package's classifiers name, from the floor of requires-python. Every
action that a workflow or one of this repository's composite actions uses is pinned to
a full commit. The release workflow starts only by hand, verifies the run with
scripts/release.py before anything is published, and publishes each registry from a
job that waits in the owner's environment of its name and reads no secret.
"""

import contextlib
import copy
import io
import json
import os
import re
import sys
import tomllib
from pathlib import Path

import cloud
import release
import scope
import yaml
from qualify import GROUPS, JOBS, MUTATIONS, SETUP, TYPESCRIPT, WHEEL, gates

ROOT = Path(__file__).resolve().parents[1]
MATRIX = "${{ fromJSON(needs.changes.outputs.matrix) }}"
HOSTS = {"os": "${{ fromJSON(needs.changes.outputs.hosts) }}"}
# The jobs that end with checks: checks, and the group that runs it last.
CHECKSUMS = "endsWith(matrix.job, 'checks')"
# The jobs that build the TypeScript engine: checks tests it, compare and
# adapter-tests run its command line beside the other two, the adapter-hosts
# shards run its Node.js agent host and the TypeScript mutation shards build a
# copy for each control.
NODE = (
    "endsWith(matrix.job, 'checks') || contains(matrix.job, 'compare') "
    "|| contains(matrix.job, 'typescript') || matrix.job == 'adapter-tests' "
    "|| startsWith(matrix.job, 'adapter-hosts')"
)
GATHER = scope.GATHER
# A Python minor as the package's classifiers name it, and as CI must quote it.
CLASSIFIER = re.compile(r"Programming Language :: Python :: (3\.[0-9]+)")
MINOR = re.compile(r"3\.[0-9]+")
LOOP = re.compile(r"for version in ([0-9. ]+); do")
# What conformance/compare.py copies for the runs that must pass.
PASSING = "artifacts/parity/passing/*.xml"


# What a step or job may use: an action in this repository, or another repository's
# action or workflow pinned to a full commit, so a moved tag cannot change what runs.
PINNED = re.compile(r"\./[\w./-]+|[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}")


def unpinned(document):
    """The ``uses`` values anywhere in a workflow or action that are not pinned."""
    if isinstance(document, dict):
        found = [
            str(v)
            for k, v in document.items()
            if k == "uses" and not PINNED.fullmatch(str(v))
        ]
        return found + [u for v in document.values() for u in unpinned(v)]
    if isinstance(document, list):
        return [u for v in document for u in unpinned(v)]
    return []


class Strict(yaml.SafeLoader):
    pass


def _mapping(loader: Strict, node: yaml.MappingNode) -> dict[object, object]:
    keys = [loader.construct_object(key) for key, _ in node.value]
    duplicates = sorted({str(k) for k in keys if keys.count(k) > 1})
    if duplicates:
        raise yaml.constructor.ConstructorError(
            None, None, f"duplicate keys {duplicates}", node.start_mark
        )
    return loader.construct_mapping(node)


Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def uncovered(grouped=False):
    """The gates of a full run that the jobs do not run, whole or in all parts:
    all three parts of adapters.py, the hosts in shards 1/N to N/N that the
    gathering job then checks together, and mutations.py's Python, C# and
    TypeScript shards 1/N to N/N. ``grouped`` checks the groups instead, which must
    run every gate of the jobs outside MUTATIONS and gather the host shards
    themselves."""

    def key(gate):
        return (gate,) if isinstance(gate, str) else tuple(map(str, gate))

    def complete(shards):
        count = len(shards)
        return count > 0 and sorted(shards) == sorted(
            f"{k}/{count}" for k in range(1, count + 1)
        )

    if grouped:
        ran = {key(g) for group in GROUPS for g in gates(group)}
        wanted = {key(g) for job in JOBS if job not in MUTATIONS for g in gates(job)}
        wanted |= {key(g) for g in gates(gather=True)}
        return sorted(" ".join(gate) for gate in wanted - ran)
    ran = {key(g) for job in JOBS for g in gates(job)}
    ran |= {key(g) for g in gates(gather=True)}
    missing = []
    for gate in map(key, gates()):
        if gate in ran:
            continue
        parts = {g[2:] for g in ran if g[:2] == gate}
        if gate[1:] == ("conformance/adapters.py",):
            hosts = [p[3] for p in parts if p[:3] == ("--part", "hosts", "--shard")]
            whole = (
                {("--part", p) for p in ("tests", "mutations")} <= parts
                and complete(hosts)
                and ("--part", "hosts", "--gather", str(len(hosts))) in parts
            )
        elif gate[1:] == ("conformance/mutations.py",):
            shards = [
                [p[3] for p in parts if p[:2] == ("--part", runtime)]
                for runtime in ("python", "dotnet", "typescript")
            ]
            whole = all(map(complete, shards))
        else:
            whole = False
        if not whole:
            missing.append(" ".join(gate))
    return missing


def controls(gate):
    """Whether ``gate`` runs a part of the mutation controls."""
    text = gate if isinstance(gate, str) else " ".join(map(str, gate))
    return "conformance/mutations.py --part " in text or (
        "conformance/adapters.py --part mutations" in text
    )


def prepares(gate):
    """Whether ``gate`` only prepares the mutation controls: the setup, the
    TypeScript install and the wheel that the adapters' controls install."""
    return gate in SETUP or gate in (TYPESCRIPT[0], "clean-dist", WHEEL)


def scoped():
    """What is wrong with the scope of a run: a gate that reads documentation
    outside checks, a path classified the wrong way, a job of MUTATIONS that runs
    another gate, groups that do not hold each other job once, or a matrix that does
    not run each selected job once per system, the jobs of MUTATIONS on Linux only."""
    problems = []
    checks = {" ".join(map(str, g)) for g in gates("checks") if not isinstance(g, str)}
    for reader in scope.READERS:
        if not any(reader in gate for gate in checks):
            problems.append(f"checks does not run {reader}")
    # Package readmes and the contract are read by the packages and other gates.
    for path, expected in {
        "docs/adr/0001-record.md": True,
        "README.md": True,
        ".github/copilot-instructions.md": True,
        "python/README.md": False,
        "dotnet/Perturb.Extensions.AI/README.md": False,
        "spec/contract.md": False,
        ".github/workflows/ci.yml": False,
    }.items():
        if scope.documentation(path) != expected:
            problems.append(f"{path} classified as documentation: {not expected}")
    if scope.jobs(["README.md", "docs/status.md"]) != ["checks"]:
        problems.append("a documentation change does not run checks alone")
    full = list(JOBS)
    if scope.jobs(["README.md", "python/README.md"]) != full or scope.jobs([]) != full:
        problems.append("a code or unread change does not run every job")
    # The controls run on one system only, so their jobs may run nothing else.
    for job in MUTATIONS:
        other = [g for g in gates(job) if not (controls(g) or prepares(g))]
        if other or not any(map(controls, gates(job))):
            problems.append(f"{job} runs {other} beside the mutation controls")
    if scope.MUTATING not in scope.SYSTEMS:
        problems.append(f"{scope.MUTATING}, which runs the controls, is not a system")
    # Each other job once in the groups, which a full run's matrix uses on grouped
    # systems.
    held = sorted(m for members in GROUPS.values() for m in members)
    if held != sorted(j for j in JOBS if j not in MUTATIONS) or set(GROUPS) & set(JOBS):
        problems.append(f"the groups {GROUPS} do not hold each other job once")
    for name, members in GROUPS.items():
        if "checks" in members and (members[-1], name[-6:]) != ("checks", "checks"):
            problems.append(f"{name} does not end with checks, whose packages it keeps")
    systems = [*scope.SYSTEMS, scope.MACOS]
    for selected in (full, ["checks"]):
        include = scope.matrix(selected, systems)["include"]
        for system in systems:
            names = [e["job"] for e in include if e["os"] == system]
            ran = sorted(m for n in names for m in GROUPS.get(n, (n,)))
            wanted = sorted(
                j for j in selected if system == scope.MUTATING or j not in MUTATIONS
            )
            if ran != wanted:
                problems.append(f"{system} runs {ran}, not {wanted}")
    return problems


def gathered(jobs):
    """What is wrong with the job that checks the host shards' records together:
    it must run qualify.py --gather after the qualify jobs, on every system of the
    run, on the records of that system's shards, and the one status to require must
    wait for it."""
    hosts = jobs.get(GATHER) or {}
    needs = hosts.get("needs") or []
    steps = hosts.get("steps") or []
    runs = [step.get("run", "") for step in steps]
    downloads = [
        step.get("with", {}).get("pattern", "")
        for step in steps
        if str(step.get("uses", "")).startswith("actions/download-artifact@")
    ]
    if "qualify" not in needs or not any(
        "scripts/qualify.py --gather" in r for r in runs
    ):
        return f"no {GATHER} job runs qualify.py --gather after the qualify jobs"
    if (hosts.get("strategy") or {}).get("matrix") != HOSTS:
        return f"the {GATHER} job does not run on the systems that need it"
    if downloads != ["perturb-${{ matrix.os }}-adapter-hosts-*"]:
        return f"the {GATHER} job does not read its system's shards: {downloads}"
    return None


def required(jobs):
    """What is wrong with the one status to require: it must wait for every other
    job, and its decision must fail closed. The decision runs here on synthetic
    results of those jobs, as GitHub passes them in toJSON(needs)."""
    status = jobs.get("qualified") or {}
    others = sorted(j for j in jobs if j != "qualified")
    if sorted(status.get("needs") or []) != others:
        return f"qualified needs {status.get('needs')}, not every job {others}"
    steps = status.get("steps") or []
    if len(steps) != 1 or steps[0].get("shell") != "python3 {0}":
        return "qualified does not decide in one Python step"
    code = compile(steps[0]["run"], "qualified", "exec")
    added = [j for j in others if j not in ("changes", "qualify")]

    def decide(read, full, results):
        needs = {"changes": {"result": read, "outputs": {"full": full}}}
        needs.update({j: {"result": r, "outputs": {}} for j, r in results.items()})
        os.environ["NEEDS"] = json.dumps(needs)
        try:
            exec(code, {"__name__": "__main__"})
        except SystemExit as stop:
            return stop.code in (None, 0)
        finally:
            del os.environ["NEEDS"]
        return True

    full = {"qualify": "success", **dict.fromkeys(added, "success")}
    docs = {"qualify": "success", **dict.fromkeys(added, "skipped")}
    cases = [("success", "true", full, True), ("success", "false", docs, True)]
    for read, value in (
        ("failure", ""),
        ("cancelled", ""),
        ("success", ""),
        ("success", "yes"),
    ):
        cases.append((read, value, docs, False))
    for job in ["qualify", *added]:
        for result in ("failure", "cancelled", "skipped", None):
            cases.append(("success", "true", {**full, job: result}, False))
        cases.append(
            ("success", "true", {k: v for k, v in full.items() if k != job}, False)
        )
    for job in added:
        cases.append(("success", "false", {**docs, job: "success"}, False))
    with contextlib.redirect_stdout(io.StringIO()):
        for read, value, results, expected in cases:
            if decide(read, value, results) != expected:
                return (
                    f"qualified decides {not expected} for {read}, {value!r}, {results}"
                )
    return None


def node(steps):
    """Why the qualify job's Node.js setup does not match the jobs that build the
    TypeScript engine, or None. Only adapter-tests, the adapter-hosts shards and
    the jobs whose names end with checks or contain compare or typescript run its
    gates, and each must get the pinned Node.js rather than the runner's own."""
    names = [*JOBS, *(g for g in GROUPS if g not in JOBS)]
    typed = {j for j in names if any(g in TYPESCRIPT for g in gates(j))}
    named = {
        j
        for j in names
        if j.endswith("checks")
        or "compare" in j
        or "typescript" in j
        or j == "adapter-tests"
        or j.startswith("adapter-hosts")
    }
    if typed != named:
        return f"the TypeScript gates run in {sorted(typed)}"
    setups = [
        step.get("if")
        for step in steps
        if str(step.get("uses", "")).startswith("actions/setup-node@")
    ]
    if setups != [NODE]:
        return f"Node.js is set up if {setups}, not {NODE}"
    return None


def published(steps):
    """Why Azure Pipelines would publish other test results than those of runs
    that must pass, or None: each PublishTestResults task must read only the
    JUnit files that conformance/compare.py copies for them, and fail on a
    failed test."""
    tasks = [
        s for s in steps if str(s.get("task", "")).startswith("PublishTestResults@")
    ]
    files = [(t.get("inputs") or {}).get("testResultsFiles") for t in tasks]
    if not tasks or files != [PASSING] * len(tasks):
        return f"the pipeline publishes {files}, not {PASSING}"
    if not all((t.get("inputs") or {}).get("failTaskOnFailedTests") for t in tasks):
        return "a published failure does not fail the pipeline"
    return None


# What marks a step list that publishes to each registry of release.yml.
REGISTRIES = {
    "pypi": "pypa/gh-action-pypi-publish@",
    "nuget": "NuGet/login@",
    "npm": "npm publish",
}


def released(document):
    """Why release.yml could publish without the owner or without a verified run,
    or None. It must start only by hand, read the repository only, by default, and
    read no secret. Its verify job must run scripts/release.py and publish nothing.
    Each registry is published from the job of its name alone, which runs only when
    its input is set, needs verify, waits in the environment of its name and may
    do nothing but request an OIDC token."""
    triggers = document.get("on", document.get(True)) or {}
    if set(triggers) != {"workflow_dispatch"}:
        return f"it starts on {sorted(map(str, triggers))}, not by hand alone"
    if document.get("permissions") != {"contents": "read"}:
        return f"its default permissions are {document.get('permissions')}"
    if "secrets." in json.dumps(document):
        return "it reads a secret"
    jobs = document.get("jobs") or {}
    if set(jobs) != {"verify", *REGISTRIES}:
        return f"its jobs are {sorted(jobs)}, not verify and {sorted(REGISTRIES)}"
    for name, job in jobs.items():
        steps = job.get("steps") or []
        text = json.dumps(steps)
        publishes = [r for r, marker in REGISTRIES.items() if marker in text]
        if name == "verify":
            if publishes:
                return f"verify publishes to {publishes}"
            if not any("scripts/release.py" in str(s.get("run", "")) for s in steps):
                return "verify does not run scripts/release.py"
            continue
        environment = job.get("environment")
        if isinstance(environment, dict):
            environment = environment.get("name")
        problems = {
            "publishes to": (publishes, [name]),
            "runs if": (job.get("if"), f"inputs.{name}"),
            "needs": (job.get("needs"), "verify"),
            "waits in": (environment, name),
            "may": (job.get("permissions"), {"id-token": "write"}),
        }
        for what, (found, wanted) in problems.items():
            if found != wanted:
                return f"job {name} {what} {found}, not {wanted}"
    return None


def released_refused(document):
    """Why released() misses a known fault, or None: release.yml passes, and a
    push trigger, write access by default, a stored token, a publish from verify,
    a job that does not wait for verify or for its environment, and a job that
    publishes to another registry each fail."""
    problem = released(document)
    if problem:
        return problem

    def changed(edit):
        copied = copy.deepcopy(document)
        edit(copied)
        return copied

    def trigger(d):
        d[True if True in d else "on"]["push"] = {"tags": ["v*"]}

    faults = {
        "a push trigger": trigger,
        "write access by default": lambda d: d.update(
            permissions={"contents": "write"}
        ),
        "a stored token": lambda d: d["jobs"]["npm"]["steps"][-1]["env"].update(
            NODE_AUTH_TOKEN="${{ secrets.NPM_TOKEN }}"
        ),
        "a publish from verify": lambda d: d["jobs"]["verify"]["steps"].append(
            {"run": "npm publish release/npm/*.tgz"}
        ),
        "a job that does not wait for verify": lambda d: d["jobs"]["nuget"].pop(
            "needs"
        ),
        "a job without its environment": lambda d: d["jobs"]["pypi"].pop("environment"),
        "a job that publishes to another registry": lambda d: d["jobs"]["pypi"][
            "steps"
        ].append({"run": "npm publish release/npm/*.tgz"}),
    }
    for name, edit in faults.items():
        if released(changed(edit)) is None:
            return f"released() accepts {name}"
    return None


def minors(project, jobs, hosted):
    """What is wrong with the Python minors that CI runs, or None. The
    python-versions jobs and the other jobs' setup-python together must run
    exactly the minors that the package's classifiers name, the lowest being
    the floor of requires-python; each must be a quoted version, which YAML
    would otherwise read as a number (3.10 as 3.1); and the self-hosted
    workflow's loop must run the python-versions minors."""
    declared = {
        m.group(1)
        for c in project.get("classifiers", [])
        if (m := CLASSIFIER.fullmatch(c))
    }
    matrix = jobs["python-versions"]["strategy"]["matrix"]["python"]
    setups = [
        step.get("with", {}).get("python-version")
        for name, job in jobs.items()
        if name != "python-versions"
        for step in job.get("steps") or []
        if str(step.get("uses", "")).startswith("actions/setup-python@")
    ]
    if not all(isinstance(v, str) and MINOR.fullmatch(v) for v in [*matrix, *setups]):
        return f"Python versions {matrix} and {setups} are not all quoted minors"
    tested = {*matrix, *setups}
    if tested != declared:
        return (
            f"the classifiers name {sorted(declared)}, CI runs {sorted(tested)}: "
            f"untested {sorted(declared - tested)}, undeclared {sorted(tested - declared)}"
        )
    floor = project.get("requires-python", "")
    lowest = min(declared, key=lambda v: tuple(map(int, v.split("."))))
    if floor != f">={lowest}":
        return f"requires-python is {floor!r}, not >={lowest}"
    loops = [
        m.group(1).split()
        for step in hosted.get("python-versions", {}).get("steps") or []
        if (m := LOOP.search(step.get("run", "")))
    ]
    if loops != [list(matrix)]:
        return f"the self-hosted Python loop runs {loops}, not {matrix}"
    return None


def minors_refused(project, jobs, hosted):
    """Why minors() misses a known fault, or None: the real files pass, and a
    matrix without a classifier's minor, an unquoted 3.10, an undeclared
    minor, a raised floor and a self-hosted loop that differs each fail."""
    problem = minors(project, jobs, hosted)
    if problem:
        return problem
    matrix = jobs["python-versions"]["strategy"]["matrix"]["python"]

    def ci(versions):
        changed = copy.deepcopy(jobs)
        changed["python-versions"]["strategy"]["matrix"]["python"] = versions
        return changed

    faults = {
        "a classifier's minor left out": (project, ci(matrix[:-1]), hosted),
        "an unquoted 3.10": (project, ci([*matrix, 3.1]), hosted),
        "an undeclared minor": (project, ci([*matrix, "3.99"]), hosted),
        "a raised floor": (
            {**project, "requires-python": ">=3.12"},
            jobs,
            hosted,
        ),
    }
    loop = copy.deepcopy(hosted)
    for step in loop["python-versions"]["steps"]:
        if "run" in step:
            step["run"] = LOOP.sub("for version in 3.11; do", step["run"])
    faults["a self-hosted loop that differs"] = (project, jobs, loop)
    for name, args in faults.items():
        if minors(*args) is None:
            return f"minors() accepts {name}"
    return None


def main() -> int:
    paths = sorted((ROOT / ".github/workflows").glob("*.yml"))
    paths += sorted(ROOT.glob("*pipelines*.yml"))
    actions = sorted((ROOT / ".github/actions").glob("*/action.yml"))
    for path in actions:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=Strict)
        runs = document.get("runs") or {}
        if runs.get("using") != "composite" or not runs.get("steps"):
            print(f"{path.relative_to(ROOT)}: not a composite action", file=sys.stderr)
            return 1
        loose = unpinned(document)
        if loose:
            print(f"{path.relative_to(ROOT)}: unpinned {loose}", file=sys.stderr)
            return 1
        print(f"{path.relative_to(ROOT)}: {len(runs['steps'])} steps")
    for path in paths:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=Strict)
        jobs = document.get("jobs") or document.get("stages") or document.get("steps")
        if not jobs:
            print(f"{path.name}: no jobs, stages or steps", file=sys.stderr)
            return 1
        loose = unpinned(document)
        if loose:
            print(f"{path.name}: unpinned {loose}", file=sys.stderr)
            return 1
        print(f"{path.relative_to(ROOT)}: {len(jobs)} jobs or stages")
        if path.name == "azure-pipelines.yml":
            old = [
                {
                    "task": "PublishTestResults@2",
                    "inputs": {
                        "testResultsFiles": "artifacts/parity/*/junit.xml",
                        "failTaskOnFailedTests": True,
                    },
                }
            ]
            problem = published(jobs) or (
                None if published(old) else "published() accepts every JUnit file"
            )
            if problem:
                print(f"{path.name}: {problem}", file=sys.stderr)
                return 1
        if path.name == "release.yml":
            problem = released_refused(document)
            if problem:
                print(f"{path.name}: {problem}", file=sys.stderr)
                return 1
        if path.name == "ci.yml":
            matrix = jobs["qualify"]["strategy"]["matrix"]
            steps = [step.get("run", "") for step in jobs["changes"]["steps"]]
            if matrix != MATRIX or not any("scripts/scope.py" in s for s in steps):
                print(f"ci.yml runs {matrix}, not scope.py's {MATRIX}", file=sys.stderr)
                return 1
            sums = [
                step.get("if")
                for step in jobs["qualify"].get("steps") or []
                if step.get("name") == "Package checksums"
            ]
            if sums != [CHECKSUMS]:
                print(f"ci.yml prints the checksums if {sums}", file=sys.stderr)
                return 1
            problem = node(jobs["qualify"].get("steps") or [])
            if problem:
                print(f"ci.yml: {problem}", file=sys.stderr)
                return 1
            problem = gathered(jobs) or required(jobs)
            if problem:
                print(f"ci.yml: {problem}", file=sys.stderr)
                return 1
    missing = uncovered()
    grouped = uncovered(grouped=True)
    if missing or grouped:
        print(f"No qualification job runs {missing}", file=sys.stderr)
        print(f"No group of jobs runs {grouped}", file=sys.stderr)
        return 1
    problem = minors_refused(
        tomllib.loads((ROOT / "python/pyproject.toml").read_text(encoding="utf-8"))[
            "project"
        ],
        *(
            yaml.load(
                (ROOT / ".github/workflows" / name).read_text(encoding="utf-8"),
                Loader=Strict,
            )["jobs"]
            for name in ("ci.yml", "self-hosted.yml")
        ),
    )
    if problem:
        print(f"Python minors: {problem}", file=sys.stderr)
        return 1
    problems = scoped()
    if problems:
        print(f"Wrong scope: {problems}", file=sys.stderr)
        return 1
    # The release receipt's decision on saved runs: full, documentation only,
    # cancelled, skipped, and controls on its plan, versions and runners.
    problem = cloud.cases()
    if problem:
        print(f"Release receipt: {problem}", file=sys.stderr)
        return 1
    # What the release workflow publishes: the packages of this commit's versions
    # with the digests that the receipt's Linux checks job printed.
    problem = release.cases()
    if problem:
        print(f"Release packages: {problem}", file=sys.stderr)
        return 1
    print(
        f"The {len(JOBS)} qualification jobs, {len(MUTATIONS)} of them on Linux "
        f"only, and the {len(GROUPS)} groups of the others, "
        "run every gate, and CI runs every Python minor the package names"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

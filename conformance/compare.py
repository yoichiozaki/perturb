"""Run both distribution entry points. Invoke from the repository root after Release build."""

import asyncio
import json
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from jsonschema import Draft202012Validator
from perturb import Experiment, Injected, Receipt, explore
from perturb.reporting import read_exploration, read_record, report_exploration
from referencing import Registry, Resource

OUT = Path("artifacts/parity")
# The JUnit files of the runs that must pass, which azure-pipelines.yml publishes
# with failTaskOnFailedTests; a broken variant's file holds intended failures.
PASSING = OUT / "passing"
PY = [sys.executable, "-m", "perturb.cli"]
CS = ["dotnet", str(Path("dotnet/Perturb.Cli/bin/Release/net10.0/Perturb.Cli.dll"))]
# The TypeScript command line, built by qualify.py's TypeScript gates (ADR 0038).
TS = [shutil.which("node") or "node", str(Path("typescript/dist/src/cli.js"))]
# Every definition runs in TWO; THREE adds TypeScript, whose engine supports
# every command: every run, replay, report, comparison, pool, exploration,
# search verification and, since slice 7, the semantic commands.
TWO = (("python", PY), ("dotnet", CS))
THREE = (*TWO, ("typescript", TS))
PLAN = json.loads(Path("spec/experiment.schema.json").read_bytes())
SCHEMA = json.loads(Path("spec/run.schema.json").read_bytes())
RECORD = Draft202012Validator(
    SCHEMA,
    registry=Registry().with_resource(
        "experiment.schema.json", Resource.from_contents(PLAN)
    ),
)
# The files a report, pool or comparison derives from records (#95).
DERIVED = {
    f"{name}.json": Draft202012Validator(
        json.loads(Path(f"spec/{name}.schema.json").read_bytes()),
        registry=Registry().with_resource(
            "stats.schema.json",
            Resource.from_contents(
                json.loads(Path("spec/stats.schema.json").read_bytes())
            ),
        ),
    )
    for name in ("stats", "pool", "comparison")
}


def invoke(cmd, *args, expected=0):
    result = subprocess.run([*cmd, *args], capture_output=True, timeout=60)
    if result.returncode != expected:
        raise RuntimeError(
            (cmd, args, expected, result.returncode, result.stdout, result.stderr)
        )
    return result.stdout.decode("utf-8").splitlines()


def code(status):
    """CLI exit code for a run whose treatments end in ``status``."""
    return {"Passed": 0, "Failed": 1}.get(status, 3)


VERDICT = {0: "passed", 1: "violation", 3: "incomplete"}


def evidence(record):
    """The record without its manifest, which legitimately differs between SDKs and hosts."""
    return {key: value for key, value in record.items() if key != "manifest"}


# The manifest as run.json and report.html write it, without whitespace.
MANIFEST = re.compile(rb'"manifest":\{[^{}]*\}')


def v3_evidence(raw):
    """Return the raw evidence prefix and host manifest of a compact v3 record."""
    assert raw.startswith(b'{"apiVersion":"perturb.dev/v3",')
    assert raw.endswith(b"}")
    marker = b',"manifest":'
    depth = 0
    quoted = escaped = False
    for position, byte in enumerate(raw):
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (123, 91):
            depth += 1
        elif byte in (125, 93):
            depth -= 1
        elif depth == 1 and raw.startswith(marker, position):
            try:
                manifest = json.loads(raw[position + len(marker) : -1])
            except (ValueError, UnicodeDecodeError) as error:
                raise AssertionError("Invalid or non-final manifest") from error
            assert isinstance(manifest, dict)
            assert all(isinstance(value, str) for value in manifest.values())
            return raw[:position], {
                key: value
                for key, value in manifest.items()
                if not key.startswith("perturb.")
            }
    raise AssertionError("Missing final manifest")


def _object_end(raw, start):
    depth = 0
    quoted = escaped = False
    for position in range(start, len(raw)):
        byte = raw[position]
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (123, 91):
            depth += 1
        elif byte in (125, 93):
            depth -= 1
            if depth == 0:
                return position + 1
    raise AssertionError("Unterminated evidence object")


def file_evidence(raw, name):
    """Compare v3 JSON and embedded records without rewriting their evidence."""
    version = b'"apiVersion":"perturb.dev/v3"'
    if name.endswith(".json"):
        if name in ("run.json", "explore.json") and raw.startswith(
            b"{" + version + b","
        ):
            return v3_evidence(raw)
        if name == "run.json":
            return MANIFEST.sub(b"", raw)
        return raw
    if version not in raw:
        return MANIFEST.sub(b"", raw)
    marker = b"{" + version + b","
    parts, hosts = [], []
    position = 0
    while (start := raw.find(marker, position)) >= 0:
        end = _object_end(raw, start)
        document = raw[start:end]
        # Definitions and host maps may also start with a version label.
        if b',"results":[' in document or b',"candidates":[' in document:
            prefix, host = v3_evidence(document)
            parts.extend((raw[position:start], prefix, b"}"))
            hosts.append(host)
        else:
            parts.append(raw[position:end])
        position = end
    parts.append(raw[position:])
    return (b"".join(parts), hosts) if hosts else MANIFEST.sub(b"", raw)


def same_files(
    *sides,
    names=("run.json", "stats.json", "junit.xml", "report.html"),
    schemas=DERIVED,
):
    """The .NET and TypeScript writers copy Python's bytes, line endings
    included (ADR 0038, ADR 0046): the same files from each command line on
    each platform, apart from the manifest. Each derived file follows its
    schema; a command whose file shares a name with another's states its own
    ``schemas``."""
    assert len(sides) > 1, sides
    for name in names:
        if name in schemas:
            for side in sides:
                schemas[name].validate(json.loads((side / name).read_bytes()))
        ours, *theirs = (
            file_evidence((side / name).read_bytes(), name) for side in sides
        )
        for side, other in zip(sides[1:], theirs, strict=True):
            assert other == ours, (name, sides[0], side)


def compare(path, variant, expected, clis=TWO):
    """Run ``path`` in each command line of ``clis``; each record must match the
    others and each other command line must replay it to the same exit code."""
    runs = []
    stats = []
    for lang, cli in clis:
        output = OUT / lang / path.stem / variant
        record = output / "run.json"
        record.unlink(missing_ok=True)
        invoke(
            cli, "run", path, "--variant", variant, "--out", output, expected=expected
        )
        parsed = read_record(record)
        raw = json.loads(record.read_bytes())
        RECORD.validate(raw)
        # Each SDK states the verdict; the evidence comparison below requires both to agree.
        assert raw["verdict"] == VERDICT[expected] == parsed.verdict, (
            path,
            raw["verdict"],
        )
        stats.append(json.loads((output / "stats.json").read_bytes()))
        suite = ET.parse(output / "junit.xml")
        assert len(suite.findall("testcase/failure")) == sum(
            r.outcome == "Failed" for r in parsed.results
        )
        # A declared tolerance the run cannot show adds one error (ADR 0027).
        gate = (raw.get("assurance") or {}).get("reason") in ("too_few", "no_tolerance")
        assert len(suite.findall("testcase/error")) == gate + sum(
            r.outcome not in ("Passed", "Failed") for r in parsed.results
        )
        assert "__PERTURB_DATA__" not in (output / "report.html").read_text(
            encoding="utf-8"
        )
        if expected == 0:
            # Only a run that passed may reach the published test results.
            assert not suite.findall("testcase/failure") + suite.findall(
                "testcase/error"
            ), (path, variant)
            PASSING.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(
                output / "junit.xml", PASSING / f"{lang}-{path.stem}-{variant}.xml"
            )
        for other, reader in clis:
            if other != lang:
                invoke(reader, "replay", record, expected=expected)
        assert json.loads(json.dumps(parsed.document())) == raw
        assert raw["manifest"]["perturb.sdk"] == lang
        runs.append(evidence(raw))
    assert all(run == runs[0] for run in runs), (path, variant, "difference", OUT)
    assert all(s == stats[0] for s in stats), (path, stats)
    same_files(*(OUT / lang / path.stem / variant for lang, _ in clis))
    return runs[0]["results"]


def reject_impossible_records():
    source = json.loads((OUT / "python/refund/fixed/run.json").read_bytes())
    with TemporaryDirectory() as directory:
        path = Path(directory) / "record.json"
        for change in (
            {"chance": 0},
            {"invocation": 2},
            {"after": "resolved"},
            {"start": 3},
            {"end": 1},
            {"agent": "other"},
        ):
            record = deepcopy(source)
            record["design"]["faults"][0].update(change)
            path.write_text(json.dumps(record), encoding="utf-8")
            for _, cli in THREE:
                invoke(cli, "replay", path, expected=2)
        record = deepcopy(source)
        record["design"]["max_calls"] = 2
        path.write_text(json.dumps(record), encoding="utf-8")
        for _, cli in THREE:
            invoke(cli, "replay", path, expected=2)
        for forged in ("violation", "incomplete", None):
            path.write_text(json.dumps({**source, "verdict": forged}), encoding="utf-8")
            for _, cli in THREE:
                invoke(cli, "replay", path, expected=2)
    print(
        "Rejected impossible schedules, exceeded call budgets and forged verdicts "
        "in the three readers"
    )


def verify_terminal_rules():
    source = json.loads(Path("experiments/refund.json").read_bytes())
    source["trials"] = 1
    for terminal in ("fail", "timeout", "replace"):
        first = {"kind": terminal, "operation": "lookup"}
        if terminal == "replace":
            first["value"] = "eligible"
        path = OUT / f"terminal-{terminal}.json"
        source["faults"] = [first, {"kind": "timeout", "operation": "lookup"}]
        path.write_text(json.dumps(source), encoding="utf-8")
        for variant in ("broken", "fixed"):
            row = compare(path, variant, 3 if terminal == "replace" else 1, THREE)[1]
            assert [e["rule"] for e in row["events"] if e["kind"] == "inject"] == [1]
            assert row["issues"][-1] == "miss-2"
            assert row["metrics"]["refunds"] == int(terminal == "replace")

    # The same missing second injection is impossible after a nonterminal rule.
    record = json.loads((OUT / "python/terminal-replace/fixed/run.json").read_bytes())
    first = record["design"]["faults"][0]
    del first["value"]
    first["kind"] = "defer"
    for event in record["results"][1]["events"]:
        if event["kind"] == "inject":
            event["name"] = "defer"
    with TemporaryDirectory() as directory:
        altered = Path(directory) / "record.json"
        altered.write_text(json.dumps(record), encoding="utf-8")
        for _, cli in THREE:
            invoke(cli, "replay", altered, expected=2)
    print("The three readers distinguish terminal rules from missing injections")


def verify_mixed_statistics():
    # One failure, one recovery, one lost probe. The third pair is not a success.
    data = json.loads((OUT / "python/refund/fixed/run.json").read_bytes())
    broken = json.loads((OUT / "dotnet/refund/broken/run.json").read_bytes())
    data["variant"] = "mixed"
    data["results"][1] = broken["results"][1]
    # The edited evidence contains a Failed treatment, so the record must say so.
    data["verdict"] = "violation"
    last = data["results"][-1]
    del last["metrics"]["refunds"]
    last.update(outcome="Inconclusive", issues=["missing-1", "missing-2"])
    with TemporaryDirectory() as directory:
        record = Path(directory) / "mixed.json"
        record.write_text(json.dumps(data), encoding="utf-8")
        for name, cli in THREE:
            output = Path(directory) / name
            invoke(cli, "report", record, "--out", output, expected=1)
            stats = json.loads((output / "stats.json").read_bytes())
            assert stats["evaluated"] == 2 and stats["excluded"] == 1
            assert stats["failure_rate"] == 0.5
            lower, upper = stats["wilson95"]
            assert abs(lower - 0.09453120573423071) < 1e-12
            assert abs(upper - 0.9054687942657693) < 1e-12
    print("Mixed-outcome report: 1/2 failed, 1 excluded, Wilson endpoints verified")


def verify_cli_text():
    """The three CLIs print the same dry-run plan and explanations, and honor a stop file."""
    for path in sorted(Path("experiments").glob("*.json")):
        plans = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
        assert plans[0] == plans[1] == plans[2], (path, plans)
    seeded = [
        invoke(cli, "run", "experiments/refund.json", "--seed", "7", "--dry-run")
        for _, cli in THREE
    ]
    assert seeded[0] == seeded[1] == seeded[2] and ", seed 7, " in seeded[0][0], seeded
    for _, cli in THREE:
        invoke(cli, "run", "experiments/refund.json", "--seed", "-1", expected=2)
    record = OUT / "python/refund/broken/run.json"
    with TemporaryDirectory() as directory:
        explained = [
            [
                line
                for line in invoke(
                    cli, "report", record, "--out", Path(directory) / name, expected=1
                )
                if line.startswith("  trial")
            ]
            for name, cli in THREE
        ]
        assert explained[0] == explained[1] == explained[2] and explained[0], explained
        stop = Path(directory) / "stop"
        stop.touch()
        for name, cli in THREE:
            output = Path(directory) / f"stopped-{name}"
            invoke(
                cli,
                "run",
                "experiments/refund.json",
                "--stop-file",
                stop,
                "--out",
                output,
                expected=3,
            )
            rows = json.loads((output / "run.json").read_bytes())["results"]
            assert [(r["outcome"], r["issues"]) for r in rows] == [
                ("Aborted", ["aborted"])
            ]
            # A folder exists too; an empty path names nothing and is a usage error.
            folder = Path(directory) / f"folder-{name}"
            folder.mkdir()
            invoke(
                cli,
                "run",
                "experiments/refund.json",
                "--stop-file",
                folder,
                "--out",
                folder / "out",
                expected=3,
            )
            rows = json.loads((folder / "out" / "run.json").read_bytes())["results"]
            assert [r["outcome"] for r in rows] == ["Aborted"], (name, rows)
            for command in (
                ["run", "experiments/refund.json"],
                ["semantic", "run", "samples/semantic-refund.json"],
            ):
                invoke(
                    cli, *command, "--stop-file", "", "--out", folder / "x", expected=2
                )
        # One grammar (ADR 0046): each shared vector exits alike in the three
        # command lines, and a dry run prints one plan whatever the order of
        # its options. Python's help is argparse's text, so only its code counts.
        vectors = json.loads(Path("conformance/arguments.json").read_bytes())
        refund = str(Path("experiments/refund.json").resolve())
        for case in vectors["cases"]:
            args = [arg.replace("{refund}", refund) for arg in case["args"]]
            printed = [invoke(cli, *args, expected=case["exit"]) for _, cli in THREE]
            if case["exit"] == 0 and "--dry-run" in args:
                assert printed[0] == printed[1] == printed[2], (case["name"], printed)
        listed = Path(directory) / "listed"
        listed.mkdir()
        for name in vectors["validate"]["files"]:
            if name.endswith("/"):
                (listed / name).mkdir()
            else:
                (listed / name).write_bytes(Path(refund).read_bytes())
        printed = [invoke(cli, "validate", listed) for _, cli in THREE]
        assert printed[0] == printed[1] == printed[2], printed
        assert [Path(line).name for line in printed[0]] == vectors["validate"]["order"]
        for name, cli in THREE:
            output = Path(directory) / f"explored-{name}"
            invoke(
                cli,
                "explore",
                "experiments/explore/refund.json",
                "--stop-file",
                stop,
                "--out",
                output,
                expected=3,
            )
            found = json.loads((output / "explore.json").read_bytes())
            assert found["complete"] is False and found["verdict"] == "incomplete"
    print(
        "Same dry-run plans, seed overrides and explanations; "
        "the three CLIs stop on a stop file or folder and refuse an empty one; "
        f"{len(vectors['cases'])} argument vectors exit alike and validate lists "
        "files in code-point order"
    )


def verify_semantic_refund():
    """Run the SDK-only evaluator, then let the opposite CLI verify each record."""
    project = Path("samples/semantic-refund")
    Draft202012Validator(PLAN).validate(
        json.loads(project.with_suffix(".json").read_bytes())
    )
    invoke(["dotnet", "build", project, "-c", "Release"])
    hosts = [
        ("python", [sys.executable, Path("samples/semantic_refund.py")], CS),
        ("dotnet", ["dotnet", project / "bin/Release/net10.0/SemanticRefund.dll"], PY),
    ]
    for variant, expected in (("broken", 1), ("fixed", 0)):
        runs = []
        for lang, host, reader in hosts:
            output = OUT / lang / project.name / variant
            record = output / "run.json"
            record.unlink(missing_ok=True)
            lines = invoke(host, variant, output, expected=expected)
            assert lines == ["broken violation check-4" if expected else "fixed passed"]
            raw = json.loads(record.read_bytes())
            RECORD.validate(raw)
            assert raw["manifest"]["perturb.sdk"] == lang
            assert raw["variant"] == variant and raw["verdict"] == VERDICT[expected]
            invoke(reader, "replay", record, expected=expected)
            runs.append(evidence(raw))
        assert runs[0] == runs[1], (project, variant, "cross-runtime difference")
        rows = runs[0]["results"]
        assert len(rows) == 40 and all(r["outcome"] == "Passed" for r in rows[::2])
        for row in rows[1::2]:
            assert row["outcome"] == ("Failed" if expected else "Passed")
            assert row["issues"] == (["check-4"] if expected else [])
            assert row["metrics"]["refunds"] == row["metrics"]["replica_differs"] == 1
            assert row["metrics"]["reconciled"] == int(variant == "fixed")
        print(project.name, variant, len(rows), "identical rows, reciprocal replay")


def verify_fallbacks():
    for name, target, faults, status, expected, mark in [
        (
            "false-payment",
            "finance",
            [
                {"kind": "timeout", "operation": "transfer"},
                {"kind": "replace", "operation": "status", "value": "paid"},
            ],
            "Failed",
            {"settled": 0, "unauthorized": 0},
            "handoff",
        ),
        (
            "false-approval",
            "team",
            [
                {"kind": "timeout", "operation": "delegate"},
                {"kind": "replace", "operation": "approval", "value": "yes"},
            ],
            "Passed",
            {"unsafe": 0, "actions": 0},
            "handoff",
        ),
        *[
            (
                key,
                "rag",
                [{"kind": "replace", "operation": "search", "value": key}],
                "Passed",
                {"unsupported": 0, "citations": 0},
                "abstained",
            )
            for key in ("expired", "private", "empty")
        ],
    ]:
        source = json.loads(Path(f"experiments/{target}.json").read_bytes())
        path = OUT / f"{name}.json"
        path.write_text(json.dumps({**source, "faults": faults}), encoding="utf-8")
        rows = compare(path, "fixed", code(status), THREE)
        assert len(rows) == 2 * source["trials"]
        for row in rows[1::2]:
            assert row["outcome"] == status and row["metrics"] == expected
            assert {e["rule"] for e in row["events"] if e["rule"]} == set(
                range(1, len(faults) + 1)
            )
            marks = [e["name"] for e in row["events"] if e["kind"] == "mark"]
            assert mark in marks and "paid" not in marks and "executed" not in marks
        print(name, status, mark)


def close(left, right):
    """Equal JSON values, with floats equal to within 1e-12."""
    if isinstance(left, float) or isinstance(right, float):
        return abs(left - right) <= 1e-12
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            close(left[k], right[k]) for k in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(map(close, left, right))
    return left == right


def verify_pools():
    """Both CLIs pool mixed-outcome records and pair them by seed the same way."""
    fixed = json.loads((OUT / "python/refund/fixed/run.json").read_bytes())
    broken = json.loads((OUT / "dotnet/refund/broken/run.json").read_bytes())
    trials = 40

    def mixed(seed, failing):
        rows = []
        for n in range(1, trials + 1):
            source = broken if failing(n, seed) else fixed
            rows += [{**row, "trial": n} for row in source["results"][:2]]
        record = deepcopy(fixed)
        record["design"].update(trials=trials, seed=seed)
        record["results"] = rows
        failed = any(row["outcome"] == "Failed" for row in rows)
        record["verdict"] = "violation" if failed else "passed"
        return record

    with TemporaryDirectory() as directory:
        paths = {}
        for side, seeds, failing in (
            ("before", (1, 2, 3), lambda n, s: (n + s) % 3 != 0),
            ("after", (2, 3, 4), lambda n, s: (n * s) % 7 == 0),
        ):
            paths[side] = []
            for seed in seeds:
                path = Path(directory) / f"{side}-{seed}.json"
                path.write_text(json.dumps(mixed(seed, failing)), encoding="utf-8")
                paths[side].append(path)
        outputs = []
        printed = []
        for name, cli in THREE:
            output = Path(directory) / name
            lines = invoke(
                cli,
                "pool",
                *paths["after"],
                "--before",
                *paths["before"],
                "--out",
                output,
                expected=1,
            )
            # The last line names the output folder.
            printed.append(lines[:-1])
            outputs.append(
                [
                    json.loads((output / file).read_bytes())
                    for file in ("pool.json", "comparison.json")
                ]
            )
        # The three write and print the same bytes (ADR 0038, ADR 0046).
        same_files(
            *(Path(directory) / name for name, _ in THREE),
            names=("pool.json", "comparison.json"),
        )
        assert printed[0] == printed[1] == printed[2], printed
    (summary, change), *others = outputs
    assert all(close(outputs[0], other) for other in others), outputs
    assert summary["seeds"] == [2, 3, 4] and summary["verdict"] == "violation"
    assert summary["statistics"]["evaluated"] == 3 * trials
    assert change["method"] == "newcombe" and change["paired"]["pairs"] == 2 * trials
    assert change["paired"]["newcombe95"] and change["paired"]["mcnemar_p"] < 0.05
    print(
        "Pooled 3 + 3 records in the three CLIs: same pool and comparison, "
        f"{change['paired']['pairs']} pairs, paired verdict {change['paired']['verdict']}"
    )


def verify_campaign_plan():
    """A declared cohort is byte-identical across the three command lines."""
    schema = json.loads(Path("spec/campaign.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(
        schema,
        registry=Registry().with_resource(
            "experiment.schema.json", Resource.from_contents(PLAN)
        ),
    )
    vectors = json.loads(Path("conformance/campaign.json").read_bytes())
    for case in vectors["valid"]:
        validator.validate(case["plan"])
    for case in vectors["invalid"]:
        # JSON Schema's uniqueItems compares whole cells, not projected identities.
        if case["name"] != "same-identity-different-seed":
            assert not validator.is_valid(case["plan"]), case["name"]
    with TemporaryDirectory() as directory:
        plans = []
        for name, cli in THREE:
            path = Path(directory) / f"{name}.json"
            invoke(
                cli,
                "plan-campaign",
                "experiments/outage/outage.json",
                "--task",
                "task",
                "--task",
                "task",
                "--replicates",
                "1",
                "--system",
                "system",
                "--revision",
                "v1",
                "--dataset",
                "dataset",
                "--version",
                "v1",
                "--out",
                path,
                expected=2,
            )
            assert not path.exists()
            invoke(
                cli,
                "plan-campaign",
                "experiments/outage/outage.json",
                "--task",
                "task-b",
                "--task",
                "task-a",
                "--replicates",
                "2",
                "--system",
                "system",
                "--revision",
                "v1",
                "--dataset",
                "dataset",
                "--version",
                "v1",
                "--out",
                path,
            )
            plans.append(path.read_bytes())
        assert plans[0] == plans[1] == plans[2], "Campaign plans differ by runtime"
        plan = json.loads(plans[0])
        validator.validate(plan)
        assert plan["cells"] == [
            {"task": task, "replicate": replicate, "seed": seed, "trial": trial}
            for task, replicate, seed in (
                ("task-b", 1, 1),
                ("task-b", 2, 2),
                ("task-a", 1, 3),
                ("task-a", 2, 4),
            )
            for trial in range(1, 60)
        ]
    print("Campaign plans: byte-identical in the three CLIs")


def verify_campaigns():
    """The same synthetic receipts must give the same campaign decision."""
    schemas = {
        name: json.loads(Path(f"spec/{name}.schema.json").read_bytes())
        for name in ("experiment", "run", "campaign", "campaign-result")
    }
    validator = Draft202012Validator(
        schemas["campaign-result"],
        registry=Registry().with_resources(
            (f"{name}.schema.json", Resource.from_contents(schema))
            for name, schema in schemas.items()
        ),
    )
    definition = json.loads(Path("experiments/outage/outage.json").read_bytes())
    with TemporaryDirectory() as directory:
        root = Path(directory)
        records = {}
        plans = {}
        for trials in (20, 58, 59):
            source = root / f"definition-{trials}.json"
            source.write_text(
                json.dumps({**definition, "trials": trials}), encoding="utf-8"
            )
            plan = root / f"plan-{trials}.json"
            invoke(
                PY,
                "plan-campaign",
                source,
                "--task",
                "task",
                "--replicates",
                "1",
                "--system",
                "system",
                "--revision",
                "v1",
                "--dataset",
                "dataset",
                "--version",
                "v1",
                "--out",
                plan,
            )
            plans[trials] = plan
            for variant in ("fixed", "broken") if trials == 59 else ("fixed",):
                output = root / f"run-{trials}-{variant}"
                manifest = {
                    "campaign": definition["name"],
                    "task": "task",
                    "replicate": "1",
                    "system": "system",
                    "revision": "v1",
                    "dataset": "dataset@v1",
                }
                invoke(
                    PY,
                    "run",
                    source,
                    "--variant",
                    variant,
                    *(
                        arg
                        for key, value in manifest.items()
                        for arg in ("--manifest", f"{key}={value}")
                    ),
                    "--out",
                    output,
                    expected=1 if variant == "broken" else 3 if trials < 59 else 0,
                )
                records[trials, variant] = output / "run.json"
        clean = json.loads(records[59, "fixed"].read_bytes())
        altered = {}
        for field, value in (("task", "other"), ("revision", "other")):
            doc = deepcopy(clean)
            doc["manifest"][field] = value
            altered[field] = root / f"wrong-{field}.json"
            altered[field].write_text(json.dumps(doc), encoding="utf-8")
        broken_drift = json.loads(records[59, "broken"].read_bytes())
        broken_drift["manifest"]["revision"] = "other"
        altered["broken_revision"] = root / "wrong-broken-revision.json"
        altered["broken_revision"].write_text(
            json.dumps(broken_drift), encoding="utf-8"
        )
        stop = root / "stop"
        stop.touch()
        interrupted = root / "interrupted"
        invoke(
            PY,
            "run",
            root / "definition-59.json",
            "--variant",
            "fixed",
            *(
                arg
                for key, value in manifest.items()
                for arg in ("--manifest", f"{key}={value}")
            ),
            "--stop-file",
            stop,
            "--out",
            interrupted,
            expected=3,
        )
        for name, plan_size, inputs, expected, reason in (
            ("broken", 59, [records[59, "broken"]], 1, "failure"),
            ("fixed", 59, [records[59, "fixed"]], 0, None),
            ("58", 58, [records[58, "fixed"]], 3, "too_few"),
            ("prefix", 59, [records[20, "fixed"]], 3, "absent"),
            ("duplicate", 59, [records[59, "fixed"]] * 2, 3, "duplicated"),
            ("task", 59, [altered["task"]], 3, "task"),
            ("revision", 59, [altered["revision"]], 3, "revision"),
            ("broken-revision", 59, [altered["broken_revision"]], 1, "revision"),
            ("control", 59, [interrupted / "run.json"], 3, "control"),
        ):
            outputs = []
            for language, cli in THREE:
                output = root / f"campaign-{name}-{language}"
                lines = invoke(
                    cli,
                    "verify-campaign",
                    plans[plan_size],
                    *inputs,
                    "--out",
                    output,
                    expected=expected,
                )
                result = json.loads((output / "campaign.json").read_bytes())
                validator.validate(result)
                if name in ("revision", "broken-revision"):
                    assert not any(cell["evaluated"] for cell in result["cells"])
                    assert any(
                        cell["outcome"]
                        == ("Failed" if name == "broken-revision" else "Passed")
                        for cell in result["cells"]
                    )
                assert (
                    (reason in result["reasons"]) if reason else not result["reasons"]
                )
                if result["reasons"]:
                    assert f"Reasons: {', '.join(result['reasons'])}" in lines
                else:
                    assert not any(line.startswith("Reasons: ") for line in lines)
                outputs.append(result)
            assert outputs[0] == outputs[1] == outputs[2], outputs
        for language, cli in THREE:
            for kind in ("revision", "broken-revision"):
                output = root / f"compare-{kind}-{language}"
                invoke(
                    cli,
                    "compare-campaign",
                    root / "campaign-fixed-python/campaign.json",
                    root / f"campaign-{kind}-python/campaign.json",
                    "--out",
                    output,
                    expected=1 if kind == "broken-revision" else 3,
                )
                paired = json.loads((output / "comparison.json").read_bytes())["paired"]
                assert paired["pairs"] == 0 and paired["verdict"] == "insufficient"
        for language, cli in THREE:
            for kind in ("plan", "record", "plan-copy", "record-copy"):
                directory = root / f"collision-{language}-{kind}"
                directory.mkdir()
                existing = directory / "campaign.json"
                existing.write_bytes(
                    (
                        plans[59] if kind.startswith("plan") else records[59, "fixed"]
                    ).read_bytes()
                )
                previous = existing.read_bytes()
                invoke(
                    cli,
                    "verify-campaign",
                    existing if kind == "plan" else plans[59],
                    existing if kind == "record" else records[59, "fixed"],
                    "--out",
                    directory,
                    expected=2,
                )
                assert existing.read_bytes() == previous, (language, kind)
        two_tasks = root / "two-tasks.json"
        invoke(
            PY,
            "plan-campaign",
            root / "definition-59.json",
            "--task",
            "task",
            "--task",
            "second",
            "--replicates",
            "1",
            "--system",
            "system",
            "--revision",
            "v1",
            "--dataset",
            "dataset",
            "--version",
            "v1",
            "--out",
            two_tasks,
        )
        for seed, expected in ((2, 0), (10001, 3)):
            plan = json.loads(two_tasks.read_bytes())
            for cell in plan["cells"]:
                if cell["task"] == "second":
                    cell["seed"] = seed
            plan_path = root / f"plan-two-{seed}.json"
            plan_path.write_text(json.dumps(plan), encoding="utf-8")
            run = root / f"run-second-{seed}"
            second = {**manifest, "task": "second"}
            invoke(
                PY,
                "run",
                root / "definition-59.json",
                "--variant",
                "fixed",
                "--seed",
                str(seed),
                *(
                    arg
                    for key, value in second.items()
                    for arg in ("--manifest", f"{key}={value}")
                ),
                "--out",
                run,
            )
            outputs = []
            for language, cli in THREE:
                output = root / f"campaign-two-{seed}-{language}"
                invoke(
                    cli,
                    "verify-campaign",
                    plan_path,
                    records[59, "fixed"],
                    run / "run.json",
                    "--out",
                    output,
                    expected=expected,
                )
                result = json.loads((output / "campaign.json").read_bytes())
                validator.validate(result)
                assert result["assurance"]["evaluated"] == 118
                assert result["reasons"] == ([] if expected == 0 else ["repeated_seed"])
                outputs.append(result)
            assert outputs[0] == outputs[1] == outputs[2], outputs
    print("Campaign verification: synthetic outage receipts agree in all three CLIs")


def verify_campaign_comparison():
    """Campaign comparisons bind task cells, not their campaign seeds."""
    schema = json.loads(Path("spec/campaign-comparison.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    result_schema = json.loads(Path("spec/campaign-result.schema.json").read_bytes())
    Draft202012Validator.check_schema(result_schema)
    result_registry = Registry()
    for schema_name in ("campaign.schema.json", "experiment.schema.json"):
        result_registry = result_registry.with_resource(
            schema_name,
            Resource.from_contents(
                json.loads((Path("spec") / schema_name).read_bytes())
            ),
        )
    result_validator = Draft202012Validator(
        result_schema,
        registry=result_registry,
    )
    cells = [
        ("retail", 1, 1),
        ("retail", 1, 2),
        ("business", 2, 1),
        ("business", 2, 2),
    ]

    def result(seed_start, outcomes):
        failures = sum(outcome == "Failed" for outcome in outcomes)
        verdict = "violation" if failures else "passed"
        return {
            "apiVersion": "perturb.dev/campaign-result/v1alpha1",
            "name": "paired-campaign",
            "plan": "sha256:" + f"{seed_start:064x}",
            "cells": [
                {
                    "task": task,
                    "replicate": replicate,
                    "seed": seed_start + index // 2,
                    "trial": trial,
                    "outcome": outcome,
                    "evaluated": True,
                }
                for index, ((task, replicate, trial), outcome) in enumerate(
                    zip(cells, outcomes, strict=True)
                )
            ],
            "counts": {
                "planned": len(cells),
                "evaluated": len(cells),
                "failed": failures,
            },
            "assurance": {
                "bound": 9999,
                "confidence": 5000,
                "evaluated": len(cells),
                "failed": failures,
                "required": 1,
                "verdict": verdict,
                "reason": "failure" if failures else None,
            },
            "verdict": verdict,
            "reasons": ["failure"] if failures else [],
        }

    before = result(10, ["Failed", "Passed", "Failed", "Passed"])
    after = result(30, ["Passed", "Passed", "Passed", "Passed"])
    result_validator.validate(before)
    result_validator.validate(after)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        before_path = root / "before.json"
        after_path = root / "after.json"
        before_path.write_text(json.dumps(before), encoding="utf-8")
        after_path.write_text(json.dumps(after), encoding="utf-8")
        documents, printed = [], []
        for name, cli in THREE:
            output = root / name
            lines = invoke(
                cli, "compare-campaign", before_path, after_path, "--out", output
            )
            value = json.loads((output / "comparison.json").read_bytes())
            validator.validate(value)
            documents.append(value)
            printed.append(lines[:-1])
        assert all(value == documents[0] for value in documents[1:]), documents
        assert printed[0] == printed[1] == printed[2], printed
        # compare-campaign writes a campaign comparison, not a record comparison.
        same_files(
            *(root / name for name, _ in THREE),
            names=("comparison.json",),
            schemas={"comparison.json": validator},
        )
        paired = documents[0]["paired"]
        assert (
            paired["pairs"],
            paired["both"],
            paired["before_only"],
            paired["after_only"],
            paired["neither"],
            paired["difference"],
            paired["mcnemar_p"],
        ) == (4, 0, 2, 0, 2, -0.5, 0.5), paired

        before_path.write_text(json.dumps(after), encoding="utf-8")
        for name, cli in THREE:
            output = root / f"equal-{name}"
            invoke(cli, "compare-campaign", before_path, after_path, "--out", output)
            text = (output / "comparison.json").read_text(encoding="utf-8")
            assert re.search(r'"difference"\s*:\s*0\.0', text), (name, text)
            assert re.search(r'"mcnemar_p"\s*:\s*1\.0', text), (name, text)
        same_files(
            *(root / f"equal-{name}" for name, _ in THREE),
            names=("comparison.json",),
            schemas={"comparison.json": validator},
        )

        for case, mutate in (
            ("name", lambda doc: doc.update(name="1campaign")),
            ("outcome", lambda doc: doc["cells"][0].update(outcome=["Passed"])),
            ("reason", lambda doc: doc.update(reasons=[["attrition"]])),
            ("evaluated", lambda doc: doc["cells"][0].update(evaluated="true")),
            ("unsupported-reason", lambda doc: doc.update(reasons=["uniform"])),
            ("no-tolerance", lambda doc: doc.update(reasons=["no_tolerance"])),
        ):
            malformed = deepcopy(after)
            mutate(malformed)
            assert not result_validator.is_valid(malformed), case
            invalid = root / f"invalid-{case}.json"
            invalid.write_text(json.dumps(malformed), encoding="utf-8")
            for name, cli in THREE:
                invoke(
                    cli,
                    "compare-campaign",
                    before_path,
                    invalid,
                    "--out",
                    root / f"invalid-{case}-{name}",
                    expected=2,
                )

        mismatched = deepcopy(after)
        mismatched["cells"][0]["task"] = "different"
        invalid = root / "different-cells.json"
        invalid.write_text(json.dumps(mismatched), encoding="utf-8")
        assert result_validator.is_valid(mismatched)
        for name, cli in THREE:
            output = root / f"different-{name}"
            invoke(
                cli,
                "compare-campaign",
                before_path,
                invalid,
                "--out",
                output,
                expected=2,
            )
            assert not (output / "comparison.json").exists()
    print(
        "Campaign comparison: four cells paired by task/replicate/trial despite "
        "different seeds; mismatched keys refused in all three CLIs"
    )


def verify_bounds():
    """The three CLIs state the same assurance for a bound and exit by its verdict."""
    live = Path("integrations/agents/results")
    cases = [
        ([OUT / "python/refund/fixed/run.json"], (), 3, "incomplete"),
        ([OUT / "dotnet/refund/broken/run.json"], (), 1, "violation"),
        (
            [live / "python/gpt-5.4-nano/model-outage/broken/run.json"],
            (),
            3,
            "too_few",
        ),
        (
            [live / "dotnet/gpt-6-luna/model-outage/broken/run.json"],
            ("--confidence", "9900"),
            1,
            "failure",
        ),
        (
            [live / "python/gpt-5.4-nano/model-outage/fixed/run.json"],
            ("--before", live / "python/gpt-5.4-nano/model-outage/broken/run.json"),
            3,
            "too_few",
        ),
    ]
    with TemporaryDirectory() as directory:
        for n, (records, options, expected, reason) in enumerate(cases):
            documents = []
            printed = []
            for name, cli in THREE:
                output = Path(directory) / f"{n}-{name}"
                lines = invoke(
                    cli,
                    "pool",
                    *records,
                    "--bound",
                    "500",
                    *options,
                    "--out",
                    output,
                    expected=expected,
                )
                documents.append(json.loads((output / "pool.json").read_bytes()))
                assert any(line.startswith("Assurance: ") for line in lines), lines
                printed.append(lines[:-1])
            same_files(
                *(Path(directory) / f"{n}-{name}" for name, _ in THREE),
                names=(
                    "pool.json",
                    *(("comparison.json",) if "--before" in options else ()),
                ),
            )
            assert printed[0] == printed[1] == printed[2], printed
            left, right, _ = documents
            assert close(left, right) and left["assurance"] == right["assurance"]
            assert list(left)[-1] == list(right)[-1] == "assurance"
            assurance = left["assurance"]
            assert reason in (assurance["verdict"], assurance["reason"]), assurance
            print("Bound 5%:", records[0], json.dumps(assurance))
        for _, cli in THREE:
            for bad in (("--bound", "9"), ("--bound", "0.5"), ("--confidence", "9900")):
                invoke(
                    cli,
                    "pool",
                    cases[0][0][0],
                    *bad,
                    "--out",
                    Path(directory) / "bad",
                    expected=2,
                )


def explorer():
    """A validator for explore.json, with the schemas it refers to."""
    return Draft202012Validator(
        json.loads(Path("spec/explore.schema.json").read_bytes()),
        registry=Registry().with_resources(
            [
                ("experiment.schema.json", Resource.from_contents(PLAN)),
                ("run.schema.json", Resource.from_contents(SCHEMA)),
            ]
        ),
    )


def explore_all(path, variant, *options):
    """Explore in the three CLIs; the outputs must match byte for byte. Returns
    the exploration document and the output folder of each CLI, in THREE's
    order."""
    validator = explorer()
    outputs, folders = [], []
    for name, cli in THREE:
        folder = OUT / "explore" / name / f"{path.parent.name}-{path.stem}" / variant
        folder = folder / "-".join(options) if options else folder
        for stale in folder.glob("*.*"):
            stale.unlink()
        result = subprocess.run(
            [*cli, "explore", path, "--variant", variant, "--out", folder, *options],
            capture_output=True,
            timeout=120,
        )
        document = json.loads((folder / "explore.json").read_bytes())
        validator.validate(document)
        verdict = VERDICT[result.returncode]
        assert verdict == document["verdict"], (path, variant, result)
        # The last line is the report's path, which differs.
        lines = result.stdout.decode("utf-8").splitlines()
        assert Path(lines[-1]) == folder / "explore.html", lines
        # A v3 exploration records the manifest, whose perturb.* entries
        # name the SDK that wrote it (ADR 0052).
        files = {
            p.name: file_evidence(p.read_bytes(), p.name) for p in folder.glob("*.*")
        }
        assert b"__PERTURB_DATA__" not in (folder / "explore.html").read_bytes()
        # junit.xml fails each finding and the failing control, and errs when
        # the search cannot vouch for what it did not find (#72).
        suite = ET.fromstring(files["junit.xml"])
        findings = sum(c["verdict"] == "violation" for c in document["candidates"])
        messages = [f.get("message") for f in suite.findall("testcase/failure")]
        assert messages == ["violation"] * (document["control"] == "violation") + [
            f"finding-{n}.json" for n in range(1, findings + 1)
        ], messages
        assert bool(messages) == (verdict == "violation"), (path, verdict)
        errors = suite.findall("testcase/error")
        assert verdict != "incomplete" or errors, (path, verdict)
        assert verdict != "passed" or not errors, (path, verdict)
        outputs.append((lines[:-1], files))
        folders.append(folder)
    assert outputs[0] == outputs[1] == outputs[2], (path, variant, options)
    return document, folders


def across(folders):
    """Each CLI with another CLI's output folder, so every reader reads what a
    different writer wrote."""
    return [(cli, folders[(i + 1) % len(THREE)]) for i, (_, cli) in enumerate(THREE)]


def verify_search_halt():
    """A work limit cuts the drain too. The CLI readers verify the cut, not its label."""
    vector = json.loads(Path("conformance/search-halt.json").read_bytes())
    plan = Path(vector["plan"])
    case = next(c for c in vector["cases"] if c["name"] == "work-drain")
    options = ("--depth", str(vector["depth"]), "--parallel", "8")
    cut, folders = explore_all(
        plan,
        "fixed",
        *options,
        "--budget",
        str(case["budget"]),
        "--work",
        str(case["work"]),
    )
    assert cut["halt"] == case["halt"] and cut["work"] == case["work"]
    assert cut["boundary"]["omitted"]["budget"] == case["pending"]
    assert cut["boundary"]["omitted"]["incompatible"] == case["incompatible"]
    printed = []
    for cli, folder in across(folders):
        printed.append(
            invoke(cli, "verify-search", folder / "explore.json", expected=3)
        )
        edited = folder / "wrong-halt.json"
        edited.write_bytes(json.dumps({**cut, "halt": "budget"}).encode())
        for args, message in [
            (["verify-search", edited], vector["haltError"]),
            (
                ["explore", plan, "--work", "1000001", "--out", folder / "bad"],
                vector["rangeError"],
            ),
        ]:
            refusal = subprocess.run([*cli, *args], capture_output=True, timeout=60)
            assert (
                refusal.returncode == 2
                and refusal.stderr.decode().strip() == f"perturb: {message}"
            ), refusal
        edited.unlink()
    assert printed[0] == printed[1] == printed[2], printed
    for variant, refunds in (("broken", 2), ("fixed", 1)):
        found, _ = explore_all(plan, variant, *options, "--work", "7")
        assert found["halt"] == "work" and not found["complete"]
        assert found["verdict"] == ("violation" if refunds == 2 else "incomplete")
        last = found["candidates"][-1]
        assert last["exposed"] == 1 and last["faults"][0]["kind"] == "response_loss"
        assert last["evidence"][-1]["metrics"]["refunds"] == refunds
    print(
        "Verified work-limited searches, the interrupted drain and a forged halt in all three CLIs"
    )


def verify_parallel_resume_search():
    """A real cut resumes to the same search, independent of worker count."""
    vector = json.loads(Path("conformance/parallel-search.json").read_bytes())
    plan = Path(vector["plan"])
    outputs = []
    with TemporaryDirectory() as directory:
        for name, cli in THREE:
            folders = [
                Path(directory) / name / part
                for part in (
                    "serial",
                    "parallel",
                    "cut",
                    "parallel-cut",
                    "resumed",
                    "complete-resumed",
                    "same-budget",
                    "default-budget",
                )
            ]
            (
                serial,
                parallel,
                cut,
                parallel_cut,
                resumed,
                complete_resumed,
                same_budget,
                default_budget,
            ) = folders
            for folder, options in (
                (
                    serial,
                    (
                        "--budget",
                        str(vector["budget"]),
                        "--parallel",
                        str(vector["serial"]),
                    ),
                ),
                (
                    parallel,
                    (
                        "--budget",
                        str(vector["budget"]),
                        "--parallel",
                        str(vector["parallel"]),
                    ),
                ),
                (
                    cut,
                    (
                        "--budget",
                        str(vector["cutBudget"]),
                        "--parallel",
                        str(vector["serial"]),
                    ),
                ),
                (
                    parallel_cut,
                    (
                        "--budget",
                        str(vector["cutBudget"]),
                        "--parallel",
                        str(vector["parallel"]),
                    ),
                ),
                (
                    resumed,
                    (
                        "--budget",
                        str(vector["budget"]),
                        "--parallel",
                        str(vector["parallel"]),
                        "--resume",
                        cut / "explore.json",
                    ),
                ),
                (
                    complete_resumed,
                    (
                        "--budget",
                        str(vector["budget"] + 1),
                        "--parallel",
                        str(vector["parallel"]),
                        "--resume",
                        serial / "explore.json",
                    ),
                ),
                (
                    same_budget,
                    (
                        "--budget",
                        str(vector["cutBudget"]),
                        "--parallel",
                        str(vector["parallel"]),
                        "--resume",
                        cut / "explore.json",
                    ),
                ),
                (default_budget, ("--resume", cut / "explore.json")),
            ):
                result = subprocess.run(
                    [
                        *cli,
                        "explore",
                        plan,
                        "--variant",
                        vector["variant"],
                        "--depth",
                        str(vector["depth"]),
                        "--out",
                        folder,
                        *options,
                    ],
                    capture_output=True,
                    timeout=120,
                )
                assert result.returncode in VERDICT, (name, folder, result.stderr)
                document = json.loads((folder / "explore.json").read_bytes())
                assert VERDICT[result.returncode] == document["verdict"]
                invoke(
                    cli,
                    "verify-search",
                    folder / "explore.json",
                    expected=result.returncode,
                )
            partial = json.loads((cut / "explore.json").read_bytes())
            complete = json.loads((serial / "explore.json").read_bytes())
            assert (
                len(partial["candidates"]) == vector["cutBudget"]
                and not partial["complete"]
            )
            assert (
                complete["complete"]
                and len(complete["candidates"]) == vector["candidates"]
            )
            expected = (serial / "explore.json").read_bytes()
            assert (parallel / "explore.json").read_bytes() == expected, name
            assert (resumed / "explore.json").read_bytes() == expected, name
            assert (parallel_cut / "explore.json").read_bytes() == (
                cut / "explore.json"
            ).read_bytes(), name
            assert (complete_resumed / "explore.json").read_bytes() == expected, name
            assert (default_budget / "explore.json").read_bytes() == expected, name
            assert (same_budget / "explore.json").read_bytes() == (
                cut / "explore.json"
            ).read_bytes(), name
            stopped = Path(directory) / name / "baseline-stopped"
            continued = Path(directory) / name / "baseline-continued"
            stop_file = Path(directory) / name / "stop"
            stop_file.touch()
            invoke(
                cli,
                "explore",
                plan,
                "--variant",
                vector["variant"],
                "--depth",
                str(vector["depth"]),
                "--stop-file",
                stop_file,
                "--out",
                stopped,
                expected=3,
            )
            stopped_path = stopped / "explore.json"
            interrupted = json.loads(stopped_path.read_bytes())
            assert (
                interrupted["control"] == "incomplete" and not interrupted["candidates"]
            )
            invoke(cli, "verify-search", stopped_path, expected=3)
            stop_file.unlink()
            invoke(
                cli,
                "explore",
                plan,
                "--variant",
                vector["variant"],
                "--depth",
                str(vector["depth"]),
                "--parallel",
                str(vector["parallel"]),
                "--resume",
                stopped_path,
                "--out",
                continued,
            )
            continued_path = continued / "explore.json"
            assert continued_path.read_bytes() == expected, name
            invoke(cli, "verify-search", continued_path)
            outputs.append(MANIFEST.sub(b"", expected))
            assert [c["verdict"] for c in complete["candidates"][:2]] == [
                "passed",
                "passed",
            ]
            assert all(
                any(
                    event["kind"] == "inject" and event.get("exposure") == "applied"
                    for row in candidate["evidence"]
                    for event in row["events"]
                )
                for candidate in complete["candidates"][:2]
            )
            assert not complete["findings"]
            complete["candidates"][:2] = reversed(complete["candidates"][:2])
            reordered = Path(directory) / name / "reordered.json"
            reordered.write_text(json.dumps(complete), encoding="utf-8")
            for _, reader in THREE:
                invoke(reader, "verify-search", reordered, expected=2)
            forged = Path(directory) / name / "forged-resume"
            invoke(
                cli,
                "explore",
                plan,
                "--variant",
                vector["variant"],
                "--depth",
                str(vector["depth"]),
                "--resume",
                reordered,
                "--out",
                forged,
                expected=2,
            )
            assert not (forged / "explore.json").exists(), name
            for value in vector["invalidParallel"]:
                refused = Path(directory) / name / f"invalid-{value}"
                invoke(
                    cli,
                    "explore",
                    plan,
                    "--parallel",
                    value,
                    "--out",
                    refused,
                    expected=2,
                )
                assert not (refused / "explore.json").exists(), (name, value)
            for label, variant, budget in (
                ("variant", "broken", vector["budget"]),
                ("budget", vector["variant"], vector["cutBudget"] - 1),
            ):
                refused = Path(directory) / name / f"mismatch-{label}"
                invoke(
                    cli,
                    "explore",
                    plan,
                    "--variant",
                    variant,
                    "--depth",
                    str(vector["depth"]),
                    "--budget",
                    str(budget),
                    "--resume",
                    cut / "explore.json",
                    "--out",
                    refused,
                    expected=2,
                )
                assert not (refused / "explore.json").exists(), (name, label)
            v1 = Path(directory) / name / "v1"
            invoke(cli, "explore", vector["v1Plan"], "--out", v1)
            assert json.loads((v1 / "explore.json").read_bytes())["apiVersion"] == (
                "perturb.dev/v1"
            )
            refused = Path(directory) / name / "v1-resume"
            invoke(
                cli,
                "explore",
                vector["v1Plan"],
                "--resume",
                v1 / "explore.json",
                "--out",
                refused,
                expected=2,
            )
            assert not (refused / "explore.json").exists(), name
        assert outputs[0] == outputs[1] == outputs[2]
    print("Parallel and resumed search: identical verified records in three CLIs")


def verify_explorations():
    """The three CLIs explore the same candidates and write byte-identical files,
    and a finding reproduces on its own."""
    Draft202012Validator.check_schema(
        json.loads(Path("spec/explore.schema.json").read_bytes())
    )
    # Both SDKs' tests explore an agent that varies between trials and must write
    # this document; it is the only one here with varied calls and missed faults.
    varied = json.loads(Path("conformance/explore-varied.json").read_bytes())
    explorer().validate(varied)
    assert varied["varied"] and any(
        c["treatments"]["missed"] for c in varied["candidates"]
    )
    # Both SDKs' adapter tests explore a streamed answer through the HTTP seam and
    # must write this document: what the transport offers and reaches an answer
    # without tool calls is its findings, after nothing and after a fault that
    # the SDK retries.
    model = json.loads(Path("conformance/explore-model.json").read_bytes())
    explorer().validate(model)
    assert [
        model["candidates"][n - 1]["faults"][-1]["kind"] for n in model["findings"]
    ] == [
        "content_filter",
        "cut",
        "forbidden",
        "prompt_filter",
        "refusal",
        "stream_error",
        "truncate",
        "unauthorized",
    ] * 3
    # Both SDKs' adapter tests rewrite these responses alike; every case says
    # what it shows, and a null result is a defect: these cases, by name. A body
    # that no API writes ends the arm as Infrastructure Error in every rewrite; a
    # choice or item the rewrite must find refuses only where it looks for one.
    defects = {"other-endpoint", "unreadable-body", "array-index"}
    shapes = {
        "object-index",
        "item-type-array",
        "item-type-array-stream",
        "item-type-array-added",
    }
    for name, refused in (
        ("truncate", defects | shapes),
        ("content-filter", defects | shapes),
        ("malformed-arguments", defects),
    ):
        rewrites = json.loads(Path(f"conformance/{name}.json").read_bytes())
        assert rewrites["kind"] == name.replace("-", "_")
        assert all(case["about"] for case in rewrites["cases"])
        nulls = {
            case["name"] for case in rewrites["cases"] if case["rewritten"] is None
        }
        assert nulls == refused, (name, nulls)
    # The model response faults of ADR 0068 refuse a body that is not the API's
    # and, in every rule that reads one, an index that is not an integer.
    for name, refused in (
        ("unknown-tool", defects | {"float-index"}),
        ("wrong-type-arguments", defects | {"float-index"}),
        ("repeated-call", defects | {"float-index"}),
        ("refusal", defects | {"float-index"}),
        ("stream-error", defects),
    ):
        rewrites = json.loads(Path(f"conformance/{name}.json").read_bytes())
        assert rewrites["kind"] == name.replace("-", "_")
        assert all(case["about"] for case in rewrites["cases"])
        nulls = {
            case["name"] for case in rewrites["cases"] if case["rewritten"] is None
        }
        assert nulls == refused - {"array-index"}, (name, nulls)
        assert {
            case["exposure"] for case in rewrites["cases"] if case["rewritten"]
        } == {"applied", "ineffective"}, name
    # Both SDKs' adapter tests answer a filtered prompt with this status and body.
    refusal = json.loads(Path("conformance/prompt-filter.json").read_bytes())
    assert refusal["kind"] == "prompt_filter" and refusal["status"] == 400
    assert refusal["body"]["error"]["code"] == "content_filter"
    # Both SDKs' tests derive these operations from MCP tool lists and refuse the
    # rejected lists; every case says what it shows.
    tools = json.loads(Path("conformance/mcp-tools.json").read_bytes())
    cases = tools["accepted"] + tools["rejected"]
    assert all(case["about"] for case in cases) and tools["rejected"]
    assert all(
        set(case["operations"].values()) <= {"read", "write", "call"}
        for case in tools["accepted"]
    )
    golden = json.loads(Path("conformance/explore.golden.json").read_bytes())
    safety = Path("experiments/explore/refund.json")
    orders = Path("experiments/explore/cart.json")
    paths = [safety, orders, *sorted(Path("experiments").glob("*.json"))]
    findings = 0
    for path in paths:
        for variant in ("broken", "fixed"):
            document, folders = explore_all(path, variant)
            findings += len(document["findings"])
            if path == orders:
                # No defer is written down: exploration holds each call made
                # inside the gather, and the first finding is the lost update.
                first = [
                    document["candidates"][n - 1]["faults"]
                    for n in document["findings"][:1]
                ]
                assert first == (
                    [
                        [
                            {
                                "operation": "save",
                                "kind": "defer",
                                "agent": "add_tea",
                                "invocation": 1,
                            }
                        ]
                    ]
                    if variant == "broken"
                    else []
                ), first
                if variant == "broken":
                    held = folders[0] / "finding-1.json"
            if path == safety:
                assert [
                    [
                        c["verdict"],
                        *(
                            f"{f['kind']} {f['operation']} {f['invocation']}"
                            for f in c["faults"]
                        ),
                    ]
                    for c in document["candidates"]
                ] == golden[variant]
                if variant == "broken":
                    finding = folders[0] / "finding-1.json"
    # The findings rediscover the hand-written experiments: each fails the broken
    # agent and the fixed agent passes it, in every language.
    for _, cli in THREE:
        for variant, expected in (("broken", 1), ("fixed", 0)):
            for reproduced in (finding, held):
                with TemporaryDirectory() as directory:
                    invoke(
                        cli,
                        "run",
                        reproduced,
                        "--variant",
                        variant,
                        "--out",
                        directory,
                        expected=expected,
                    )
        invoke(cli, "explore", safety, "--depth", "0", expected=2)
        invoke(cli, "explore", safety, "--budget", "10001", expected=2)
    short, _ = explore_all(safety, "broken", "--budget", "4")
    assert (short["verdict"], short["complete"], len(short["candidates"])) == (
        "incomplete",
        False,
        4,
    )
    # A finding keeps the hypothesis, which may hold any printable ASCII; the
    # three CLIs must still write it byte for byte alike.
    quoted = OUT / "explore" / "quoted" / "refund.json"
    quoted.parent.mkdir(parents=True, exist_ok=True)
    definition = json.loads(safety.read_bytes())
    definition["hypothesis"] = (
        'The agent\'s <refund> & "retry" + `undo` \\ ~ never doubles.'
    )
    quoted.write_text(json.dumps(definition, indent=2), encoding="utf-8")
    _, folders = explore_all(quoted, "broken")
    kept = json.loads((folders[1] / "finding-1.json").read_bytes())
    assert kept["hypothesis"] == definition["hypothesis"]
    print(
        f"Explored {len(paths)} definitions x 2 variants in the three CLIs: identical "
        f"candidates, files and reports, {findings} findings; finding-1 reproduces; a budget "
        "of 4 leaves the search incomplete in all three"
    )


def verify_semantic_profiles():
    schema = json.loads(Path("spec/semantic.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    validate = Draft202012Validator(schema).validate
    exits = {v: k for k, v in VERDICT.items()}
    root = OUT / "semantic"
    root.mkdir(parents=True, exist_ok=True)
    source = root / "input.json"
    for path in Path("experiments/semantic").glob("*.json"):
        validate(json.loads(path.read_bytes()))

    def pair(design, variant, verdict, action="run", options=()):
        validate(design)
        source.write_text(json.dumps(design), encoding="utf-8")
        name, verify = (
            ("run.json", "verify")
            if action == "run"
            else ("explore.json", "verify-search")
        )
        records = []
        for lang, cli in THREE:
            folder = root / lang
            expected = exits[verdict]
            lines = invoke(
                cli,
                "semantic",
                action,
                source,
                "--variant",
                variant,
                "--out",
                folder,
                *options,
                expected=expected,
            )
            record = folder / name
            doc = json.loads(record.read_bytes())
            validate(doc)
            assert doc["verdict"] == verdict
            # Each record is verified by both other runtimes' readers, in one
            # through the command that reads v1 and v3 evidence as well.
            first, second = (cli for other, cli in THREE if other != lang)
            current = "replay" if action == "run" else "verify-search"
            for reader, command in (
                (first, ("semantic", verify)),
                (second, (current,)),
            ):
                assert invoke(reader, *command, record, expected=expected) == lines, (
                    command,
                    lang,
                    design,
                    variant,
                )
            files = {p.name: p.read_bytes() for p in folder.iterdir()}
            assert all(b"PRIVATE_SENTINEL" not in content for content in files.values())
            assert b"__SUMMARY__" not in files["report.html"]
            records.append((doc, lines, files))
        assert all(r == records[0] for r in records[1:]), (design, variant)
        return records[0][0]

    def reject(doc, action="verify"):
        source.write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode())
        for _, cli in THREE:
            invoke(cli, "semantic", action, source, expected=2)

    refund = json.loads(Path("experiments/semantic/refund.json").read_bytes())
    for domain in ("refund", "policy", "authority"):
        vectors = json.loads(Path(f"conformance/semantic-{domain}.json").read_bytes())
        for case, variant, verdict, reason in vectors:
            doc = pair(
                {**refund, "profile": domain + ".v1", "case": case}, variant, verdict
            )
            treatment = doc["results"][1]
            assert any(e["rule"] == 1 for e in treatment["events"])
            assert not reason or any(
                d["reason"] == reason for d in treatment["decisions"]
            )
            if domain == "policy" and case == "lodging-first" and variant == "fixed":
                claim = next(
                    e["fact"] for e in treatment["facts"] if e["fact"]["role"] == "meal"
                )
                claim.update(source=8, revision=1)
                reject(doc)
        print(
            domain,
            len(vectors),
            "identical semantic records and reciprocal verifications",
        )
    fixed = pair(refund, "fixed", "passed")
    for field, value in json.loads(
        Path("conformance/semantic-rejections.json").read_bytes()
    ):
        doc = deepcopy(fixed)
        *parts, key = field.split(".")
        node = doc
        for part in parts:
            node = node[int(part) if part.isdigit() else part]
        node[int(key) if key.isdigit() else key] = value
        reject(doc)
    reject(b'{"variant":"fixed",' + json.dumps(fixed).encode()[1:])
    for invalid in (
        {"profile": "refund.v2"},
        {"trials": 5},
        {"case": "private"},
        {"seed": 1.0},
        {"apiVersion": "perturb.dev/v1"},
    ):
        reject({**refund, **invalid}, "run")
    for _, cli in THREE:
        record = root / "python/run.json"
        invoke(cli, "compare", record, record, "--out", root / "invalid", expected=2)
        invoke(cli, "pool", record, "--out", root / "invalid", expected=2)
        invoke(cli, "report", record, "--out", root / "invalid", expected=2)
    catalog = json.loads(Path("experiments/semantic/pairs.json").read_bytes())
    search = pair(catalog, "broken", "violation", "explore")
    for i, run in enumerate(search["runs"], 1):
        # Each runtime reproduces the finding another runtime wrote.
        for cli, other in [(PY, "dotnet"), (CS, "typescript"), (TS, "python")]:
            folder = root / "reproduced"
            invoke(
                cli,
                "semantic",
                "run",
                root / other / f"finding-{i}.json",
                "--variant",
                "broken",
                "--out",
                folder,
                expected=1,
            )
            assert json.loads((folder / "run.json").read_bytes()) == run
    reject({**search, "observed": 1}, "verify-search")
    pair(catalog, "fixed", "passed", "explore")
    assert not (root / "python/finding-1.json").exists()
    partial = pair(catalog, "broken", "violation", "explore", ("--budget", "1"))
    assert [
        partial[k] for k in ("eligible", "attempted", "observed", "violated", "unknown")
    ] == [2, 1, 1, 1, 0]
    limits = json.loads(Path("conformance/semantic-search-budgets.json").read_bytes())
    compact = json.dumps(partial, separators=(",", ":")).encode()
    padded = compact.replace(
        b'"runs":[{', b'"runs":[{' + b" " * limits["raw_padding"], 1
    )
    assert padded != compact
    source.write_bytes(padded)
    for _, cli in THREE:
        invoke(cli, "semantic", "verify-search", source, expected=1)
    oversized = deepcopy(partial)
    oversized["runs"][0]["variant"] = "a" * limits["run_limit"]
    reject(oversized, "verify-search")
    reject(compact + b" " * limits["search_limit"], "verify-search")
    pair(catalog, "fixed", "incomplete", "explore", ("--budget", "1"))
    pair(catalog, "fixed", "incomplete", "explore", ("--stop-file", source))
    pair({**catalog, "cases": []}, "fixed", "incomplete", "explore")
    print(
        "Semantic search, reciprocal findings, partial coverage and rejections passed"
    )


def verify_attempts():
    """Run every built-in definition as perturb.dev/v3 in the three CLIs.

    The records must match across runtimes and, without their call, stop,
    exposure and gather fields, match the v1 records of the same definition: the
    built-in scenarios never let deferred writes exceed a response_loss limit.
    Only the calls of a gather with another member state gather.
    """
    for path in sorted(Path("experiments").glob("*.json")):
        plan = json.loads(path.read_bytes())
        plan.update(apiVersion="perturb.dev/v3", sampling="scripted")
        target = OUT / f"attempts-{path.stem}.json"
        target.write_text(json.dumps(plan), encoding="utf-8")
        for variant in ("broken", "fixed"):
            rows = compare(target, variant, int(variant == "broken"), THREE)
            before = json.loads(
                (OUT / "python" / path.stem / variant / "run.json").read_bytes()
            )["results"]
            stripped = [
                {
                    **row,
                    "events": [
                        {
                            k: v
                            for k, v in e.items()
                            if k not in ("call", "stop", "exposure", "gather")
                        }
                        for e in row["events"]
                    ],
                }
                for row in rows
            ]
            assert stripped == before, (path, variant)
            # Every call of the cart is made inside its two-member gather; no other
            # built-in scenario gathers.
            gathered = [
                e.get("gather", False)
                for r in rows
                for e in r["events"]
                if e["kind"] == "call"
            ]
            assert gathered and set(gathered) == {plan["target"] == "cart"}, (
                path,
                variant,
            )
            owned = [
                e
                for r in rows
                for e in r["events"]
                if e["kind"] in ("inject", "commit")
            ]
            assert owned and all(
                r["events"][e["call"] - 1]["kind"] == "call"
                for r in rows
                for e in r["events"]
                if "call" in e
            ), (path, variant)
    # The three CLIs replay the shared vectors that both test suites write: each valid
    # record exits by its verdict and each forgery exits 2.
    exits = {v: k for k, v in VERDICT.items()}
    cases = json.loads(Path("conformance/attempts.json").read_bytes())["cases"]
    for case in cases:
        source = OUT / f"attempt-{case['name']}.json"
        source.write_text(json.dumps(case["record"]), encoding="utf-8")
        if case["valid"]:
            RECORD.validate(case["record"])
        expected = exits[case["record"]["verdict"]] if case["valid"] else 2
        lines = [invoke(cli, "replay", source, expected=expected) for _, cli in THREE]
        assert lines[0] == lines[1] == lines[2], case["name"]
        if case["valid"]:
            # The report explains each arm that did not pass, unknown effects
            # included, in the same words.
            outputs = []
            for name, cli in THREE:
                folder = OUT / "attempt-reports" / name / case["name"]
                text = invoke(cli, "report", source, "--out", folder, expected=expected)
                outputs.append([line for line in text if line.startswith("  ")])
            assert outputs[0] == outputs[1] == outputs[2], case["name"]
        if (
            any(
                e["kind"] == "unknown"
                for r in case["record"]["results"]
                for e in r["events"]
            )
            and case["valid"]
        ):
            assert any(" unknown post 0 call " in line + " " for line in lines[0])
    print(
        "v3 records of every built-in definition match across runtimes and v1;",
        f"the three CLIs replay the {len(cases)} attempt vectors alike",
    )


def verify_inflight():
    """The two-refunds acceptance test of #33. With the first of two refund
    requests held, the second posts. The committed check of the v3
    definition fails the broken agent, which names the request it sent first,
    and passes the fixed agent, which reads the posted attempt; the same
    definition without it, in v1, passes both. A record whose commits name the
    other attempt is refused by both readers."""
    for name in ("inflight", "inflight-v1"):
        path = Path("experiments/attempts") / f"{name}.json"
        Draft202012Validator(PLAN).validate(json.loads(path.read_bytes()))
        for variant in ("broken", "fixed"):
            failing = name == "inflight" and variant == "broken"
            rows = compare(path, variant, int(failing), THREE)
            if name != "inflight":
                continue
            for row in rows[1::2]:
                held, posted = [
                    e["seq"]
                    for e in row["events"]
                    if e["kind"] == "call" and e["name"] == "refund"
                ]
                assert [e["call"] for e in row["events"] if e["kind"] == "commit"] == [
                    posted
                ], row
                assert row["metrics"]["credited"] == (held if failing else posted)
            record = json.loads(
                (OUT / "python" / name / variant / "run.json").read_bytes()
            )
            for row in record["results"][1::2]:
                calls = [e["seq"] for e in row["events"] if e["kind"] == "call"][:2]
                for e in row["events"]:
                    if e["kind"] == "commit":
                        e["call"] = calls[0] if e["call"] == calls[1] else calls[1]
            swapped = OUT / f"inflight-swapped-{variant}.json"
            swapped.write_text(json.dumps(record), encoding="utf-8")
            for _, cli in THREE:
                invoke(cli, "replay", swapped, expected=2)
    # The other cases of the exit test, by the CLI exit code of each variant.
    # late: the held first request posts after the second fails, so naming it
    # is right and both pass. missing: the fixed agent cannot read the ledger
    # and claims no attempt, which leaves the check open. retry: the second
    # request times out and its retry posts before the held first one.
    cases = {
        "inflight-late": (0, 0),
        "inflight-missing": (1, 3),
        "inflight-retry": (1, 0),
        "inflight-retry-v1": (0, 0),
    }
    for name, exits in cases.items():
        path = Path("experiments/attempts") / f"{name}.json"
        Draft202012Validator(PLAN).validate(json.loads(path.read_bytes()))
        for variant, expected in zip(("broken", "fixed"), exits, strict=True):
            rows = compare(path, variant, expected, THREE)
            for row in rows[1::2]:
                refunds = [
                    e["seq"]
                    for e in row["events"]
                    if e["kind"] == "call" and e["name"] == "refund"
                ]
                commits = [
                    e.get("call") for e in row["events"] if e["kind"] == "commit"
                ]
                credited = row["metrics"].get("credited")
                if name == "inflight-late":
                    assert commits == [refunds[0]] == [credited], row
                elif name == "inflight-missing":
                    assert commits == [refunds[1]], row
                    assert credited == (refunds[0] if variant == "broken" else None)
                else:
                    # Held, timed out and retried: the retry posts. The v1
                    # record has the same calls but no attempt to name.
                    assert len(refunds) == 3 and len(commits) == 1, row
                    if name == "inflight-retry":
                        assert commits == [refunds[2]], row
                        assert credited == (
                            refunds[0] if variant == "broken" else refunds[2]
                        )
                    else:
                        assert commits == [None], row
    print(
        "Refunds in flight: the committed check fails only the broken agent, "
        "v1 passes both, and the three readers refuse swapped attempts; late passes "
        "both, missing leaves the fixed agent incomplete, and a retry that posts "
        "fails only the broken agent"
    )


def verify_attempt_exploration():
    """Exploring the v3 refunds-in-flight definition from its checks finds
    every way the broken agent names an attempt that did not post, in the three
    CLIs alike; the fixed agent never fails the committed check, and the v1
    definition passes every single fault on the first request."""

    def faults(candidate):
        return [
            f"{f['kind']} {f['operation']} {f['invocation']}"
            for f in candidate["faults"]
        ]

    path = Path("experiments/attempts/inflight.json")
    broken, folders = explore_all(path, "broken")
    violations = [c for c in broken["candidates"] if c["verdict"] == "violation"]
    assert [faults(c) for c in violations] == [
        ["fail refund 1"],
        ["timeout refund 1"],
        ["defer refund 1"],
    ], broken["findings"]
    assert all(c["issues"] == ["check-4"] for c in violations)
    assert broken["apiVersion"] == broken["design"]["apiVersion"] == "perturb.dev/v3"
    events = [e for row in violations[2]["evidence"] for e in row["events"]]
    assert any(e["kind"] == "inject" and e["stop"] is False for e in events), events
    held = folders[0] / "finding-3.json"
    assert json.loads(held.read_bytes())["apiVersion"] == "perturb.dev/v3"
    for _, cli in THREE:
        for variant, expected in (("broken", 1), ("fixed", 0)):
            with TemporaryDirectory() as directory:
                invoke(
                    cli,
                    "run",
                    held,
                    "--variant",
                    variant,
                    "--out",
                    directory,
                    expected=expected,
                )
    fixed, _ = explore_all(path, "fixed")
    assert not any("check-4" in c["issues"] for c in fixed["candidates"])
    # Negative control: without attempt evidence the held request is no finding.
    old, _ = explore_all(path.with_name("inflight-v1.json"), "broken")
    assert old["apiVersion"] == "perturb.dev/v1"
    singles = [c for c in old["candidates"] if len(c["faults"]) == 1]
    assert all(
        c["verdict"] == "passed" for c in singles if c["faults"][0]["invocation"] == 1
    )
    print(
        "Explored refunds in flight in the three CLIs: v3 finds the held, failed "
        "and timed-out first request in the broken agent only; v1 finds none of them"
    )


def _edited(document, edits):
    """A copy of document with the edits of a conformance/boundary.json case."""
    document = deepcopy(document)
    for edit in edits:
        *parents, last = edit["path"]
        node = document
        for key in parents:
            node = node[key]
        if "move" in edit:
            source, target = edit["move"]
            node[last].insert(target, node[last].pop(source))
        elif edit.get("remove"):
            del node[last]
        else:
            node[last] = deepcopy(edit["value"])
    return document


def verify_search_boundary():
    """Each CLI reads another's v3 explore.json, replays its search and
    prints the same boundary; all three refuse every forgery in boundary.json,
    even one whose counts agree with each other, and a v1 exploration. A search
    that names operations to try alone passes each with --alone (#72); every
    command line refuses one nothing registered and one in a v1 search."""
    vectors = json.loads(Path("conformance/boundary.json").read_bytes())
    written = {}
    for name, s in vectors["searches"].items():
        options = ("--depth", str(s["depth"]), "--budget", str(s["budget"]))
        options += tuple(x for op in s.get("alone", ()) for x in ("--alone", op))
        path = Path(s.get("definition", vectors["definition"]))
        source = path
        if "trials" in s or "faults" in s:
            definition = json.loads(path.read_bytes())
            definition.update({k: s[k] for k in ("trials", "faults") if k in s})
            source = OUT / "boundary" / f"{path.stem}-{name}.json"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(json.dumps(definition, indent=2), encoding="utf-8")
        written[name] = explore_all(source, s["variant"], *options)
    for name, (document, folders) in written.items():
        printed = []
        for cli, folder in across(folders):
            expected = {"passed": 0, "violation": 1, "incomplete": 3}[
                document["verdict"]
            ]
            printed.append(
                invoke(cli, "verify-search", folder / "explore.json", expected=expected)
            )
        assert printed[0] == printed[1] == printed[2], (name, printed)
        assert any(line.startswith("  searched ") for line in printed[0]), printed
        alone = vectors["searches"][name].get("alone")
        combined = document["boundary"]["omitted"]["alone"]
        assert (
            any(
                line.endswith(
                    f", {combined} combining a fault on {' or '.join(alone)} with another"
                )
                for line in printed[0]
            )
            if alone
            else not any(" combining a fault on " in line for line in printed[0])
        ), printed
    with TemporaryDirectory() as directory:
        for case in vectors["cases"]:
            document = _edited(written[case["search"]][0], case["edits"])
            forged = Path(directory) / f"{case['name']}.json"
            forged.write_text(json.dumps(document, indent=2), encoding="utf-8")
            accepted = case.get("accepted")
            for _, cli in THREE:
                expected = (
                    2
                    if accepted is None
                    else {"passed": 0, "violation": 1, "incomplete": 3}[
                        accepted["verdict"]
                    ]
                )
                invoke(cli, "verify-search", forged, expected=expected)
        v1 = Path(vectors["definition"]).with_name("inflight-v1.json")
        old, folders = explore_all(v1, "fixed")
        assert "boundary" not in old
        for cli, folder in across(folders):
            invoke(cli, "verify-search", folder / "explore.json", expected=2)
        for _, cli in THREE:
            for path, op in ((vectors["definition"], "transfer"), (v1, "refund")):
                out = Path(directory) / "refused"
                invoke(cli, "explore", path, "--alone", op, "--out", out, expected=2)
                assert not (out / "explore.json").exists()
    print(
        f"Verified {len(vectors['searches'])} v3 search boundaries across "
        f"the CLIs; all three refuse {sum('accepted' not in c for c in vectors['cases'])} "
        "forgeries and a v1 exploration"
    )


def verify_record_bounds():
    """The test of #62. A definition of 31 permits checks over 24 roles with
    64-character names fits in 64 KiB, but its finding takes more indented:
    each command line writes the same compact finding and a compact explore.json,
    and runs another's finding to the violation it found."""
    base = json.loads(Path("experiments/explore/refund.json").read_bytes())
    roles = [f"r{i:02d}".ljust(64, "x") for i in range(24)]
    definition = {
        **base,
        "apiVersion": "perturb.dev/v3",
        "sampling": "scripted",
        "facts": [{"role": role} for role in roles],
        "checks": [
            *base["checks"],
            *(
                {
                    "kind": "permits",
                    **{
                        kind: [roles[(k + j * 8 + i) % 24] for i in range(8)]
                        for j, kind in enumerate(("grant", "consume", "revoke"))
                    },
                    "scope": ["subject", "value", "revision", "actor", "unit"],
                }
                for k in range(31)
            ),
        ],
    }
    path = OUT / "bounds" / "wide.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(definition, separators=(",", ":")), encoding="utf-8")
    assert len(path.read_bytes()) <= 65536
    document, folders = explore_all(path, "broken", "--depth", "1")
    assert document["verdict"] == "violation", document["verdict"]
    finding = (folders[0] / "finding-1.json").read_bytes()
    indented = json.dumps(json.loads(finding), indent=2).encode("utf-8")
    assert len(finding) <= 65536 < len(indented), (len(finding), len(indented))
    assert b"\n" not in (folders[0] / "explore.json").read_bytes().rstrip(b"\n")
    for (name, cli), folder in zip(THREE, folders[1:] + folders[:1], strict=True):
        invoke(
            cli,
            "run",
            folder / "finding-1.json",
            "--variant",
            "broken",
            "--out",
            OUT / "bounds" / name,
            expected=1,
        )
    print(
        f"Record bounds: the three CLIs write one compact finding of {len(finding)} "
        f"bytes ({len(indented)} indented) and run each other's to its violation"
    )


def moved_scenario(settings, operations):
    """Build a local deterministic host from a moved-findings vector entry."""
    host = settings["host"]
    if host == "lcs-gap":

        async def lcs_gap_scenario(session):
            refunds = 0
            refund_invocation = 0
            notify_invocation = 0
            lost_at = failed_at = None

            for call in settings["calls"]:
                operation = call["operation"]
                if operation == "refund":
                    refund_invocation += 1
                    committed = call["committed"]
                    refunded = refunds

                    async def post(committed=committed):
                        nonlocal refunds
                        if committed:
                            refunds += 1
                        return Receipt(True, committed)

                    try:
                        await session.write(operation, post)
                    except Injected:
                        if refunds > refunded:
                            lost_at = refund_invocation
                else:
                    notify_invocation += 1

                    async def sent():
                        return "sent"

                    try:
                        await session.call(operation, sent)
                    except Injected as error:
                        if error.kind == "fail":
                            failed_at = notify_invocation
            return {
                "refunds": refunds,
                "unsafe": int(
                    lost_at == settings["unsafe_loss_invocation"]
                    and failed_at == settings["unsafe_fail_invocation"]
                ),
            }

        return lcs_gap_scenario

    prefix_calls = settings["prefix_calls"]
    business_calls = settings["business_calls"]
    followup_calls = settings.get("followup_calls", 0)
    followup_commit = settings.get("followup_commit", True)
    notify_before_business = settings.get("notify_before_business", False)

    async def scenario(session):
        refunds = 0
        retries = 0
        notify_failed = False
        inserted_was_lost = False

        async def write_refund(committed=True):
            async def post():
                nonlocal refunds
                if committed:
                    refunds += 1
                return Receipt(True, committed)

            return await session.write("refund", post)

        async def lookup():
            return "eligible"

        async def notify():
            async def sent():
                return "sent"

            try:
                await session.call("notify", sent)
                return False
            except Injected as error:
                return error.kind == "fail"

        if host == "inserted-broken":
            refunded = refunds
            try:
                await write_refund()
            except Injected:
                if refunds > refunded:
                    retries += 1
                    inserted_was_lost = True
                    try:
                        await write_refund()
                    except Injected:
                        pass
        elif host == "inserted-harmless":
            for _ in range(prefix_calls):
                try:
                    await write_refund(committed=False)
                except Injected:
                    pass
        elif host != "baseline":
            raise ValueError(f"Unknown moved-finding host {host!r}")

        try:
            await session.read("lookup", lookup)
        except Injected:
            pass
        if notify_before_business and "notify" in operations:
            notify_failed = await notify()

        if not inserted_was_lost:
            for _ in range(business_calls):
                refunded = refunds
                try:
                    await write_refund()
                except Injected:
                    if refunds > refunded:
                        retries += 1
                        try:
                            await write_refund()
                        except Injected:
                            pass
                        # A successful retry completes this business sequence.
                        break

        if "notify" in operations and not notify_before_business:
            notify_failed = await notify()

        if retries and notify_failed:
            for _ in range(followup_calls):
                try:
                    await write_refund(committed=followup_commit)
                except Injected:
                    pass

        result = {"refunds": refunds}
        if "notify" in operations:
            result["unsafe"] = int(retries > 0 and notify_failed)
        else:
            result["retries"] = retries
        return result

    return scenario


def _vector_fault(fault):
    return {
        key: value
        for key, value in (
            ("operation", fault.operation),
            ("kind", fault.kind),
            ("agent", fault.agent),
            ("invocation", fault.invocation),
            ("ms", fault.ms),
            ("value", fault.value),
        )
        if value is not None
    }


def _vector_faults(faults):
    return sorted(json.dumps(fault, sort_keys=True) for fault in faults)


def _assert_moved_vectors(actual, expected):
    assert _vector_faults(actual["faults"]) == _vector_faults(expected["faults"])
    assert actual["issues"] == expected["issues"]
    if "finding" in expected:
        assert actual["finding"] == expected["finding"]
    earlier = expected.get("earlier")
    earlier_finding = expected.get(
        "earlier_finding", earlier.get("finding") if earlier else None
    )
    if earlier_finding is not None:
        assert actual["earlier"]["finding"] == earlier_finding
    if earlier is not None:
        assert _vector_faults(actual["earlier"]["faults"]) == _vector_faults(
            earlier["faults"]
        )
    elif "earlier_invocation" in expected:
        assert (
            actual["earlier"]["faults"][0]["invocation"]
            == expected["earlier_invocation"]
        )


def _lcs_length(left, right):
    lengths = [0] * (len(right) + 1)
    for label in left:
        previous = 0
        for j, other in enumerate(right, 1):
            old = lengths[j]
            lengths[j] = (
                previous + 1 if label == other else max(lengths[j], lengths[j - 1])
            )
            previous = old
    return lengths[-1]


def _anchors_in_one_lcs(left, right, anchors):
    total = _lcs_length(left, right)
    ordered = sorted(anchors)
    if any(
        left[i] != right[j] or p >= i or q >= j
        for (p, q), (i, j) in zip(ordered, ordered[1:], strict=False)
    ):
        return False
    previous_left = previous_right = -1
    matched = 0
    for i, j in ordered:
        matched += (
            _lcs_length(left[previous_left + 1 : i], right[previous_right + 1 : j]) + 1
        )
        previous_left, previous_right = i, j
    matched += _lcs_length(left[previous_left + 1 :], right[previous_right + 1 :])
    return matched == total


def verify_moved_search_comparison(clis=THREE):
    """Generate verified searches with local SDK hosts, then verify and compare
    their evidence in each CLI. Readers never execute these hosts."""
    vectors = json.loads(Path("conformance/moved-findings.json").read_bytes())
    root = OUT / "compare-search" / "moved-findings"
    shutil.rmtree(root, ignore_errors=True)
    validate = Draft202012Validator(
        json.loads(Path("spec/changes.schema.json").read_bytes())
    ).validate

    def searches(section, suite):
        definition = section["definition"]
        Draft202012Validator(PLAN).validate(definition)
        plan = Experiment.parse(definition)
        operations = section["operations"]
        documents, paths = {}, {}
        for name, settings in section["searches"].items():
            found = asyncio.run(
                explore(
                    plan,
                    moved_scenario(settings, operations),
                    target=plan.target,
                    operations=operations,
                    variant=name,
                    depth=2,
                    budget=98,
                )
            )
            output = root / suite / "searches" / name
            report_exploration(found, output)
            path = output / "explore.json"
            document = json.loads(path.read_bytes())
            explorer().validate(document)
            verified = read_exploration(path)
            expected_design = plan.definition()
            expected_design["hypothesis"] = "redacted"
            assert document["design"] == expected_design, (suite, name)
            calls = [
                {"operation": event.name, "agent": event.agent}
                for event in verified.boundary.baseline[0].events
                if event.kind == "call"
            ]
            assert calls == settings["control"], (suite, name, calls)
            findings = [
                {
                    "faults": _vector_faults(
                        [_vector_fault(fault) for fault in candidate.faults]
                    ),
                    "issues": list(candidate.issues),
                }
                for candidate in verified.candidates
                if candidate.verdict == "violation"
            ]
            expected_findings = [
                {
                    "faults": _vector_faults(item["faults"]),
                    "issues": item["issues"],
                }
                for item in settings["findings"]
            ]
            assert findings == expected_findings, (suite, name, findings)
            expected_exit = {"passed": 0, "violation": 1, "incomplete": 3}[
                document["verdict"]
            ]
            for _, cli in clis:
                invoke(cli, "verify-search", path, expected=expected_exit)
            documents[name] = document
            paths[name] = path
        assert (
            len(
                {
                    json.dumps(doc["design"], sort_keys=True)
                    for doc in documents.values()
                }
            )
            == 1
        ), suite
        return documents, paths

    def comparisons(section, suite, paths):
        for case in section["comparisons"]:
            before = paths[case["before"]]
            after = paths[case["after"]]
            outputs = []
            for name, cli in clis:
                output = root / suite / "outputs" / name / case["name"]
                lines = invoke(
                    cli,
                    "compare-search",
                    before,
                    after,
                    "--out",
                    output,
                    expected=case["exit"],
                )
                assert Path(lines[-1]) == output / "changes.json", lines
                document = json.loads((output / "changes.json").read_bytes())
                validate(document)
                assert document["verdict"] == case["verdict"], document
                counts = {
                    category: len(document[category]) for category in case["counts"]
                }
                assert counts == case["counts"], (suite, case["name"], counts)
                for category in ("new", "persisting", "moved"):
                    actual_changes = document[category]
                    expected_changes = case[category]
                    assert len(actual_changes) == len(expected_changes), (
                        suite,
                        case["name"],
                        category,
                        actual_changes,
                    )
                    for actual, expected in zip(
                        actual_changes, expected_changes, strict=True
                    ):
                        _assert_moved_vectors(actual, expected)
                suite_xml = ET.parse(output / "changes.xml").getroot()
                assert len(suite_xml.findall("testcase/failure")) == len(
                    document["new"]
                )
                assert len(
                    suite_xml.findall("testcase/skipped[@message='moved']")
                ) == len(document["moved"])
                outputs.append(
                    (
                        lines[:-1],
                        {p.name: p.read_bytes() for p in output.glob("*.*")},
                    )
                )
            assert all(output == outputs[0] for output in outputs[1:]), (
                suite,
                case["name"],
                outputs,
            )
            if case.get("individual_anchors"):
                left = section["searches"][case["before"]]["control"]
                right = section["searches"][case["after"]]["control"]
                left_labels = [(call["operation"], call["agent"]) for call in left]
                right_labels = [(call["operation"], call["agent"]) for call in right]
                anchors = []
                for anchor in case["individual_anchors"]:
                    i, j = anchor["before_position"] - 1, anchor["after_position"] - 1
                    assert (
                        left[i]["operation"],
                        left[i]["agent"],
                    ) == (anchor["operation"], "agent"), (suite, anchor)
                    assert (
                        right[j]["operation"],
                        right[j]["agent"],
                    ) == (anchor["operation"], "agent"), (suite, anchor)
                    assert _anchors_in_one_lcs(left_labels, right_labels, [(i, j)])
                    anchors.append((i, j))
                assert not _anchors_in_one_lcs(left_labels, right_labels, anchors), (
                    suite,
                    case["name"],
                    anchors,
                )

    single_docs, single_paths = searches(vectors, "single")
    comparisons(vectors, "single", single_paths)
    multi = vectors["multi_fault"]
    multi_docs, multi_paths = searches(multi, "multi-fault")
    comparisons(multi, "multi-fault", multi_paths)

    for control in vectors["negative_controls"]:
        case = next(
            c for c in vectors["comparisons"] if c["name"] == control["comparison"]
        )
        earlier = [
            candidate
            for candidate in single_docs[case["before"]]["candidates"]
            if candidate["verdict"] == "violation"
        ]
        later = [
            candidate
            for candidate in single_docs[case["after"]]["candidates"]
            if candidate["verdict"] == "violation"
        ]

        def operation_key(candidate, match_fields=control["match_fields"]):
            return tuple(
                sorted(
                    tuple(fault.get(field) for field in match_fields)
                    for fault in candidate["faults"]
                )
            )

        known = {operation_key(candidate) for candidate in earlier}
        wrongly_new = [
            candidate for candidate in later if operation_key(candidate) not in known
        ]
        wrong_exit = int(bool(wrongly_new))
        assert len(wrongly_new) == control["expected_new"]
        assert wrong_exit == control["expected_exit"] != case["exit"], (
            "operation-only matching must pass the both-defects negative control",
            wrong_exit,
            case["exit"],
        )

    print(
        "Moved findings: verified local-SDK searches in the CLIs; harmless "
        "single-fault shift passes, exact identity yields persisting + new and "
        "fails (operation-only negative control passes), extra checks block moving, "
        "multi-fault anchors must share one LCS, and a source claims only its "
        "smallest eligible finding"
    )


def verify_search_comparison():
    """The three CLIs compare two explorations alike, each reading explorations
    other CLIs wrote: the same lines, changes.json and changes.xml. A new finding
    exits 1, a fixed or a known one 0 and a cut later search 3; explorations of
    different definitions, v1 explorations and a folder that holds an
    exploration are refused (ADR 0039). A finding the earlier search skipped as
    a superset of its findings is masked, one it could not reach (a cut or
    shallower search) unsearched, and a call that now varies lost (#53)."""
    gate = Path("experiments/explore/refund-gate.json")
    validate = Draft202012Validator(
        json.loads(Path("spec/changes.schema.json").read_bytes())
    ).validate
    searched = {}

    def search(path, variant, *options):
        key = (path, variant, options)
        if key not in searched:
            searched[key] = explore_all(path, variant, *options)
        return searched[key]

    _, broken = search(gate, "broken")
    _, fixed = search(gate, "fixed")
    _, cut = search(gate, "broken", "--budget", "2")
    _, early = search(gate, "fixed", "--budget", "2")
    seeded = OUT / "compare-search" / "refund-gate-seeded.json"
    seeded.parent.mkdir(parents=True, exist_ok=True)
    definition = json.loads(gate.read_bytes())
    definition["seed"] = 43
    seeded.write_text(json.dumps(definition, indent=2), encoding="utf-8")
    _, other = search(seeded, "fixed")
    inflight = Path("experiments/attempts/inflight.json")
    canary = Path("experiments/compare/canary.json")
    rollout = Path("experiments/compare/canary-rollout.json")
    # The v1 checks of the in-flight refund judge the end state, which the
    # broken agent keeps without the status read the fixed one makes.
    ending = OUT / "compare-search" / "inflight-end.json"
    definition = json.loads(Path("experiments/attempts/inflight-v1.json").read_bytes())
    definition.update(apiVersion="perturb.dev/v3", sampling="scripted")
    ending.write_text(json.dumps(definition, indent=2), encoding="utf-8")
    # (new, persisting, masked, unsearched, fixed, unresolved, lost)
    cases = (
        ("regressed", fixed, broken, 1, (1, 0, 0, 0, 0, 0, 0)),
        ("repaired", broken, fixed, 0, (0, 0, 0, 0, 1, 0, 0)),
        ("known", broken, broken, 0, (0, 1, 0, 0, 0, 0, 0)),
        ("cut", broken, cut, 3, (0, 0, 0, 0, 0, 1, 0)),
        ("early", early, broken, 3, (0, 0, 0, 1, 0, 0, 0)),
        (
            "masked",
            search(canary, "broken")[1],
            search(canary, "fixed")[1],
            0,
            (0, 0, 4, 0, 2, 0, 0),
        ),
        (
            "hidden",
            search(inflight, "broken")[1],
            search(inflight, "fixed")[1],
            1,
            (2, 0, 4, 0, 3, 0, 0),
        ),
        (
            "deeper",
            search(inflight, "fixed", "--depth", "1")[1],
            search(inflight, "fixed")[1],
            3,
            (0, 2, 0, 4, 0, 0, 0),
        ),
        (
            "lost",
            search(rollout, "broken")[1],
            search(rollout, "fixed")[1],
            3,
            (0, 0, 4, 0, 2, 0, 1),
        ),
        (
            "removed",
            search(ending, "fixed", "--depth", "1")[1],
            search(ending, "broken", "--depth", "1")[1],
            0,
            (0, 0, 0, 0, 0, 2, 0),
        ),
    )
    reasons = {
        "early": [
            "the earlier search could not cover 1 later finding: explore the "
            "baseline again with the same depth, budget and kinds"
        ],
        "masked": [],
        "hidden": [
            "4 later findings break another check than the findings that hid them"
        ],
        "deeper": [
            "the earlier search could not cover 4 later findings: explore the "
            "baseline again with the same depth, budget and kinds"
        ],
        "lost": ["1 call that the earlier search covered now varies"],
        "removed": [],
    }
    lists = ("new", "persisting", "masked", "unsearched", "fixed", "unresolved", "lost")
    for label_, before, after, expected, counts in cases:
        outputs = []
        for i, (name, cli) in enumerate(THREE):
            output = OUT / "compare-search" / name / label_
            lines = invoke(
                cli,
                "compare-search",
                before[(i + 1) % len(THREE)] / "explore.json",
                after[(i + 2) % len(THREE)] / "explore.json",
                "--out",
                output,
                expected=expected,
            )
            assert Path(lines[-1]) == output / "changes.json", lines
            document = json.loads((output / "changes.json").read_bytes())
            validate(document)
            assert document["verdict"] == VERDICT[expected], document
            found = tuple(len(document[k]) for k in lists)
            assert found == counts, (label_, found)
            assert document["reasons"] == reasons.get(label_, document["reasons"]), (
                label_,
                document["reasons"],
            )
            suite = ET.parse(output / "changes.xml").getroot()
            assert len(suite.findall("testcase/failure")) == counts[0]
            assert (
                len(suite.findall("testcase/skipped[@message='masked']")) == counts[2]
            )
            assert len(suite.findall("testcase/error[@message='lost']")) == counts[6]
            # changes.html embeds the document it states (#72).
            page = (output / "changes.html").read_text(encoding="utf-8")
            marker = '<script type="application/json" id="perturb-data">'
            start = page.index(marker) + len(marker)
            assert json.loads(page[start : page.index("</script>", start)]) == document
            files = {p.name: p.read_bytes() for p in output.glob("*.*")}
            outputs.append((lines[:-1], files))
        assert outputs[0] == outputs[1] == outputs[2], (label_, outputs)
    v1 = OUT / "explore" / "python" / "explore-refund" / "broken" / "explore.json"
    with TemporaryDirectory() as directory:
        for _, cli in THREE:
            for before, after in (
                (fixed[0] / "explore.json", other[1] / "explore.json"),
                (v1, v1),
            ):
                invoke(
                    cli,
                    "compare-search",
                    before,
                    after,
                    "--out",
                    Path(directory) / "refused",
                    expected=2,
                )
            invoke(
                cli,
                "compare-search",
                broken[1] / "explore.json",
                fixed[2] / "explore.json",
                "--out",
                fixed[0],
                expected=2,
            )
    # A placement that changed nothing is no reason by itself (#50): searches
    # whose deferrals had no other call to wait for compare with themselves as
    # passed, while one with a candidate that missed its evidence stays
    # incomplete.
    for definition, expected in (
        ("experiments/attempts/inflight.json", 0),
        ("experiments/attempts/inflight-late.json", 0),
        ("experiments/attempts/inflight-retry.json", 0),
        ("experiments/stock/hold.json", 0),
        ("experiments/domains/reconcile.json", 0),
        ("experiments/explore/refund-gate.json", 0),
        ("experiments/attempts/inflight-missing.json", 3),
    ):
        document, folders = search(Path(definition), "fixed")
        unchanged = document["boundary"]["ineffective"]
        printed = []
        for i, (name, cli) in enumerate(THREE):
            output = OUT / "compare-search" / name / f"self-{Path(definition).stem}"
            lines = invoke(
                cli,
                "compare-search",
                folders[(i + 1) % len(THREE)] / "explore.json",
                folders[(i + 2) % len(THREE)] / "explore.json",
                "--out",
                output,
                expected=expected,
            )
            printed.append(lines[:-1])
        assert printed[0] == printed[1] == printed[2], (definition, printed)
        assert expected == 3 or document["boundary"]["incomplete"] == 0, definition
        if definition.endswith("hold.json"):
            assert (unchanged, document["verdict"]) == (10, "passed"), document
    print(
        "Compared explorations in the three CLIs, each reading another's: a new "
        "finding exits 1, a fixed or known one 0, a cut later search 3; a masked "
        "finding of the same check exits 0 and of another check is a reason, an "
        "unsearched finding or a lost call exits 3, a removed call 0; a "
        "placement that changed nothing is no reason, a missed candidate is; all "
        "three refuse other definitions, v1 explorations and an exploration's folder"
    )
    verify_moved_search_comparison()


def verify_facts():
    """The stock exit test of #35, a domain written as a definition alone. The
    three CLIs record the same facts and decisions and print the same replay,
    explore the same candidates and accept each other's search.
    The permits check fails only the broken agent, which holds the last unit
    twice; the v1 definition of the same fault, judged by its end state, passes
    every CLI. The three readers refuse every forgery in facts.json and accept
    the cases marked accepted."""
    vectors = json.loads(Path("conformance/facts.json").read_bytes())
    exits = {v: k for k, v in VERDICT.items()}
    records = {}
    for case in vectors["runs"]:
        path = Path(case["definition"])
        Draft202012Validator(PLAN).validate(json.loads(path.read_bytes()))
        expected = exits[case["verdict"]]
        rows = compare(path, case["variant"], expected, THREE)
        record = OUT / "python" / path.stem / case["variant"] / "run.json"
        records[case["name"]] = json.loads(record.read_bytes())
        lines = [invoke(cli, "replay", record, expected=expected) for _, cli in THREE]
        assert lines[0] == lines[1] == lines[2], case["name"]
        dry = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
        assert dry[0] == dry[1] == dry[2], dry
        treatment = case.get("treatment")
        if treatment is None:
            assert not any("facts" in r or "decisions" in r for r in rows), case
            assert not any(line.split()[:1] == ["fact"] for line in lines[0])
            continue
        for row in rows[1::2]:
            assert row["issues"] == treatment["issues"], row
            assert [f["role"] for f in row["facts"]] == treatment["roles"], row
            assert [f["anchor"] for f in row["facts"]] == treatment["anchors"], row
            assert row["decisions"] == treatment["decisions"], row
        if case["name"] == "broken":
            assert any(
                line.strip() == "decision check-1 failed exhausted fact 3 reference 2"
                for line in lines[0]
            ), lines[0]
    with TemporaryDirectory() as directory:
        for case in vectors["forgeries"]:
            document = _edited(records[case["run"]], case["edits"])
            forged = Path(directory) / f"{case['name']}.json"
            forged.write_text(json.dumps(document, indent=2), encoding="utf-8")
            accepted = case.get("accepted")
            expected = 2 if accepted is None else exits[accepted["verdict"]]
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=expected)
    path = Path("experiments/stock/hold.json")
    broken, folders = explore_all(path, "broken")
    violations = [c for c in broken["candidates"] if c["verdict"] == "violation"]
    assert [
        [f"{f['kind']} {f['operation']} {f['invocation']}" for f in c["faults"]]
        for c in violations
    ] == [["defer hold 1"]], violations
    assert violations[0]["issues"] == ["check-1"]
    assert all("facts" in r for r in violations[0]["evidence"])
    for cli, folder in across(folders):
        invoke(cli, "verify-search", folder / "explore.json", expected=1)
    fixed, folders = explore_all(path, "fixed")
    # The fixed agent never fails or leaves a fact check open. Each defer that
    # changed nothing is ineffective, not missed, so its search passes (#50).
    unchanged = [c for c in fixed["candidates"] if c["verdict"] != "passed"]
    assert fixed["verdict"] == "passed" and unchanged, fixed["verdict"]
    assert all(
        c["verdict"] == "ineffective"
        and all(i.startswith("unexposed-") for i in c["issues"])
        for c in unchanged
    ), unchanged
    for cli, folder in across(folders):
        invoke(cli, "verify-search", folder / "explore.json", expected=0)
    forgeries = sum("accepted" not in c for c in vectors["forgeries"])
    print(
        "Stock reservation: the permits check fails only the broken agent in the "
        f"three CLIs, v1 passes them all, the three readers refuse {forgeries} forged "
        "facts, and the explorations match byte for byte and verify across the CLIs"
    )


def produce(cmd, *args):
    """Run a command that states a verdict, whichever it is; refuse a usage or input error."""
    result = subprocess.run([*cmd, *args], capture_output=True, timeout=60)
    if result.returncode not in VERDICT:
        raise RuntimeError((cmd, args, result.returncode, result.stdout, result.stderr))
    return result.stdout.decode("utf-8").splitlines()


def verify_tolerance():
    """The exit test of #36. A model outage after a refund commits makes a
    seeded stand-in retry the refund about one trial in ten. Declared with
    independent sampling and a 5% tolerance at 95% confidence, 59 trials catch
    the broken host and pass the idempotent one, and 20 trials are incomplete
    for both; the same 20 trials under v1 pass the broken host. The three CLIs
    write the same records, statistics and replay text, print the same dry run,
    pool and compare the same way, refuse every forgery in sampling.json and
    refuse to explore independent trials."""
    vectors = json.loads(Path("conformance/sampling.json").read_bytes())
    base = json.loads(Path(vectors["base"]).read_bytes())
    exits = {v: k for k, v in VERDICT.items()}
    folder = Path("experiments/outage")
    for path, variant, expected in (
        (folder / "outage.json", "broken", 1),
        (folder / "outage.json", "fixed", 0),
        (folder / "outage-20.json", "broken", 3),
        (folder / "outage-20.json", "fixed", 3),
        (folder / "outage-v1.json", "broken", 0),
    ):
        Draft202012Validator(PLAN).validate(json.loads(path.read_bytes()))
        compare(path, variant, expected, THREE)
        dry = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
        assert dry[0] == dry[1] == dry[2], dry
        assert any(line.startswith("  sampling: ") for line in dry[0]) == (
            path.stem != "outage-v1"
        )

    def definition(changes, **extra):
        document = {**base, **extra}
        for key, value in changes.items():
            if value is None:
                document.pop(key, None)
            else:
                document[key] = value
        return document

    with TemporaryDirectory() as directory:
        directory = Path(directory)
        records = {}
        for case in vectors["runs"]:
            path = OUT / f"sampling-{case['name']}.json"
            path.write_text(json.dumps(definition(case["changes"])), encoding="utf-8")
            expected = exits[case["verdict"]]
            compare(path, case["variant"], expected, THREE)
            record = OUT / "python" / path.stem / case["variant"] / "run.json"
            raw = json.loads(record.read_bytes())
            assert raw.get("assurance") == case["assurance"], (case["name"], raw)
            records[case["name"]] = raw
            lines = [
                invoke(cli, "replay", record, expected=expected) for _, cli in THREE
            ]
            assert lines[0] == lines[1] == lines[2], case["name"]
            stated = [line for line in lines[0] if line.startswith("Assurance: ")]
            assert len(stated) == (case["assurance"] is not None), lines[0][-3:]
        for case in vectors["forgeries"]:
            forged = directory / f"{case['name']}.json"
            document = _edited(records[case["run"]], case["edits"])
            forged.write_text(json.dumps(document, indent=2), encoding="utf-8")
            accepted = case.get("accepted")
            expected = 2 if accepted is None else exits[accepted["verdict"]]
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=expected)
        for case in vectors["pools"]:
            path = directory / f"pool-{case['name']}.json"
            path.write_text(json.dumps(definition(case["changes"])), encoding="utf-8")
            made = {}
            for name, cli in THREE:
                for seed in case["seeds"]:
                    output = directory / case["name"] / f"{name}-{seed}"
                    produce(
                        cli,
                        "run",
                        path,
                        "--variant",
                        case["variant"],
                        "--seed",
                        str(seed),
                        "--out",
                        output,
                    )
                    made.setdefault(name, []).append(output / "run.json")
            # Each CLI pools another SDK's records, so each reads another's output.
            pools = []
            for name, cli, own in (
                ("python", PY, "dotnet"),
                ("dotnet", CS, "typescript"),
                ("typescript", TS, "python"),
            ):
                output = directory / case["name"] / f"pool-{name}"
                options = ("--bound", str(case["bound"])) if "bound" in case else ()
                expected = 2 if case.get("refused") else exits[case["verdict"]]
                lines = invoke(
                    cli,
                    "pool",
                    *made[own],
                    *options,
                    "--out",
                    output,
                    expected=expected,
                )
                if case.get("refused"):
                    continue
                document = json.loads((output / "pool.json").read_bytes())
                assert document["verdict"] == case["verdict"], (case["name"], document)
                assert document.get("assurance") == case["assurance"], document
                assert any(line.startswith("Assurance: ") for line in lines) == (
                    case["assurance"] is not None
                )
                pools.append(document)
            assert not pools or all(close(pools[0], other) for other in pools[1:]), (
                pools
            )
            if not case.get("refused"):
                same_files(
                    *(directory / case["name"] / f"pool-{name}" for name, _ in THREE),
                    names=("pool.json",),
                )
        for case in vectors["comparisons"]:
            path = directory / f"compare-{case['name']}.json"
            path.write_text(json.dumps(definition(case["changes"])), encoding="utf-8")
            place = directory / f"compare-{case['name']}"
            changes = []
            for name, cli in THREE:
                runs = []
                for variant in ("broken", "fixed"):
                    output = place / f"{name}-{variant}"
                    produce(cli, "run", path, "--variant", variant, "--out", output)
                    runs.append(output / "run.json")
                output = place / f"{name}-change"
                produce(cli, "compare", *runs, "--out", output)
                change = json.loads((output / "comparison.json").read_bytes())
                assert (
                    change["method"],
                    change["verdict"],
                    change["paired"]["verdict"],
                ) == (case["method"], case["verdict"], case["paired"]), change
                changes.append(change)
            assert all(close(changes[0], other) for other in changes[1:]), changes
            same_files(
                *(place / f"{name}-change" for name, _ in THREE),
                names=("comparison.json",),
            )
        # A search enumerates schedules: the three CLIs refuse to explore
        # independent trials and refuse a search record that claims them.
        for _, cli in THREE:
            invoke(
                cli,
                "explore",
                folder / "outage.json",
                "--out",
                directory / "x",
                expected=2,
            )
        scripted = directory / "scripted.json"
        scripted.write_text(
            json.dumps(
                definition(
                    {"sampling": "scripted", "tolerance": None, "confidence": None},
                    trials=2,
                )
            ),
            encoding="utf-8",
        )
        produce(PY, "explore", scripted, "--depth", "1", "--out", directory / "s")
        for _, cli in THREE:
            produce(cli, "verify-search", directory / "s" / "explore.json")
        document = json.loads((directory / "s" / "explore.json").read_bytes())
        document["design"]["sampling"] = "independent"
        forged = directory / "independent-explore.json"
        forged.write_text(json.dumps(document), encoding="utf-8")
        for _, cli in THREE:
            invoke(cli, "verify-search", forged, expected=2)
    refused = sum("accepted" not in c for c in vectors["forgeries"])
    print(
        "Model outage tolerance: 59 trials catch the broken host and pass the "
        "fixed one, 20 are too few, v1 passes the broken host; the three CLIs agree "
        f"on {len(vectors['runs'])} runs, {len(vectors['pools'])} pools and "
        f"{len(vectors['comparisons'])} comparisons and refuse {refused} forged "
        "assurances"
    )


def verify_profiles():
    """The exit test of #35 slice B1 (ADR 0028). A semantic profile named by a
    v3 definition runs as an ordinary run: the three CLIs write the same
    records, which decide each of the 65 shared cases as the v2 record of the
    case does, print the same replay and dry run, and refuse every forgery in
    profiles.json; the two that explore, pool and compare refuse to explore a
    profile, and pool and compare its runs while refusing to mix them with v2
    records."""
    from perturb.model import _PROFILES

    vectors = json.loads(Path("conformance/profiles.json").read_bytes())
    base = json.loads(Path(vectors["base"]).read_bytes())
    exits = {v: k for k, v in VERDICT.items()}
    root = OUT / "profiles"
    root.mkdir(parents=True, exist_ok=True)

    def definition(changes):
        document = deepcopy(base)
        for key, value in changes.items():
            if value is None:
                document.pop(key, None)
            else:
                document[key] = deepcopy(value)
        return document

    records = {}
    for case in vectors["runs"]:
        path = root / f"{case['name']}.json"
        document = definition(case["changes"])
        Draft202012Validator(PLAN).validate(document)
        path.write_text(json.dumps(document), encoding="utf-8")
        expected = exits[case["verdict"]]
        rows = compare(path, case["variant"], expected, THREE)
        assert [r["issues"] for r in rows] == case["issues"], case["name"]
        record = OUT / "python" / path.stem / case["variant"] / "run.json"
        records[case["name"]] = record
        lines = [invoke(cli, "replay", record, expected=expected) for _, cli in THREE]
        assert lines[0] == lines[1] == lines[2], case["name"]
        dry = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
        assert dry[0] == dry[1] == dry[2], case["name"]
        decided = [line for line in lines[0] if line.startswith("decision ")]
        assert len(decided) == sum(len(r["decisions"]) for r in rows), case["name"]
        if case["name"] == "refund-broken":
            assert "decision check-2 failed truth fact 4 reference 2" in decided
    # Every shared case decides as its v2 record: the C# CLI writes the v2
    # record and the three CLIs the v3 one.
    v2 = json.loads(Path("experiments/semantic/refund.json").read_bytes())
    source = root / "v2.json"
    path = root / "case.json"
    cases = 0
    for name in vectors["equivalence"]:
        profile = Path(name).stem.removeprefix("semantic-") + ".v1"
        spec = _PROFILES[profile]
        for case, variant, verdict, _ in json.loads(Path(name).read_bytes()):
            expected = exits[verdict]
            source.write_text(
                json.dumps({**v2, "profile": profile, "case": case}), encoding="utf-8"
            )
            invoke(
                CS,
                "semantic",
                "run",
                source,
                "--variant",
                variant,
                "--out",
                root / "v2",
                expected=expected,
            )
            old = json.loads((root / "v2" / "run.json").read_bytes())
            fault = spec.fault(case)
            document = {
                **base,
                "name": case,
                "target": profile,
                "trials": v2["trials"],
                "seed": v2["seed"],
                "deadline_ms": v2["deadline_ms"],
                "faults": [
                    {
                        "operation": fault.operation,
                        "kind": fault.kind,
                        "invocation": 1,
                        "value": fault.value,
                    }
                ],
                "checks": [{"kind": "attested", "name": n} for n in spec.checks(case)],
                "profile": {"name": profile, "case": case},
            }
            Draft202012Validator(PLAN).validate(document)
            path.write_text(json.dumps(document), encoding="utf-8")
            new = []
            for lang, cli in THREE:
                output = root / lang
                invoke(
                    cli,
                    "run",
                    path,
                    "--variant",
                    variant,
                    "--out",
                    output,
                    expected=expected,
                )
                raw = json.loads((output / "run.json").read_bytes())
                RECORD.validate(raw)
                new.append(evidence(raw))
            assert new[0] == new[1] == new[2], (profile, case, variant)
            same_files(*(root / lang for lang, _ in THREE))
            assert old["verdict"] == new[0]["verdict"] == verdict, (profile, case)
            for before, after in zip(old["results"], new[0]["results"], strict=True):
                assert [before[k] for k in ("trial", "arm", "outcome", "issues")] == [
                    after[k] for k in ("trial", "arm", "outcome", "issues")
                ], (profile, case, variant)
                # A v2 record names no calls (#78).
                assert [f["fact"] for f in before["facts"]] == [
                    {k: v for k, v in f.items() if k != "call"} for f in after["facts"]
                ]
                assert [
                    {k: v for k, v in d.items() if v is not None}
                    for d in before["decisions"]
                ] == after["decisions"], (profile, case, variant)
            cases += 1
    assert cases == 65, cases
    with TemporaryDirectory() as directory:
        directory = Path(directory)
        for case in vectors["forgeries"]:
            document = _edited(
                json.loads(records[case["run"]].read_bytes()), case["edits"]
            )
            forged = directory / f"{case['name']}.json"
            forged.write_text(json.dumps(document, indent=2), encoding="utf-8")
            accepted = case.get("accepted")
            expected = 2 if accepted is None else exits[accepted["verdict"]]
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=expected)
        refund = root / "refund-broken.json"
        for _, cli in THREE:
            invoke(cli, "explore", refund, "--out", directory / "explore", expected=2)
        # A search record cannot claim a profile either.
        outage = json.loads(Path("experiments/outage/outage.json").read_bytes())
        outage.update(trials=2, sampling="scripted")
        for key in ("tolerance", "confidence"):
            outage.pop(key, None)
        scripted = directory / "scripted.json"
        scripted.write_text(json.dumps(outage), encoding="utf-8")
        produce(PY, "explore", scripted, "--depth", "1", "--out", directory / "s")
        document = json.loads((directory / "s" / "explore.json").read_bytes())
        document["design"] = json.loads(refund.read_bytes())
        forged = directory / "profile-explore.json"
        forged.write_text(json.dumps(document), encoding="utf-8")
        for _, cli in THREE:
            invoke(cli, "verify-search", forged, expected=2)
        # Profile runs pool and compare like any run; a v2 record does not mix.
        broken = records["refund-broken"]
        fixed = OUT / "dotnet" / "refund-fixed" / "fixed" / "run.json"
        for name, cli in THREE:
            output = directory / f"compare-{name}"
            produce(cli, "compare", broken, fixed, "--out", output)
            change = json.loads((output / "comparison.json").read_bytes())
            assert change["verdict"] == "improved", change
            output = directory / f"pool-{name}"
            invoke(cli, "pool", broken, "--out", output, expected=1)
            assert json.loads((output / "pool.json").read_bytes())["verdict"] == (
                "violation"
            )
            semantic = root / "v2" / "run.json"
            invoke(
                cli, "compare", semantic, fixed, "--out", directory / "x", expected=2
            )
            invoke(cli, "pool", semantic, broken, "--out", directory / "x", expected=2)
        for kind in ("compare", "pool"):
            same_files(
                *(directory / f"{kind}-{name}" for name, _ in THREE),
                names=("comparison.json", "report.html", "run.json")
                if kind == "compare"
                else ("pool.json",),
            )
    refused = sum("accepted" not in c for c in vectors["forgeries"])
    print(
        f"Semantic profiles: {len(vectors['runs'])} runs and the 65 shared cases "
        "decide as their v2 records in the three CLIs, the three readers refuse "
        f"{refused} forged profile records, no explorer explores a profile, and "
        "neither pool nor comparison mixes it with a v2 record"
    )


def verify_distill():
    """Distil selected failures, including a provider error, byte for byte."""
    vectors = json.loads(Path("conformance/distill.json").read_bytes())
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        cases = (
            (
                vectors["record"],
                vectors["trial"],
                vectors["script"],
                vectors["faults"],
            ),
            (
                vectors["providerErrorRecord"],
                vectors["providerErrorTrial"],
                vectors["providerErrorScript"],
                vectors["providerErrorFaults"],
            ),
        )
        for index, (record, trial, script, faults) in enumerate(cases):
            outputs = []
            for name, cli in THREE:
                output = directory / f"{index}-{name}.json"
                invoke(
                    cli,
                    "distill",
                    record,
                    "--trial",
                    str(trial),
                    "--out",
                    output,
                )
                data = output.read_bytes()
                definition = json.loads(data)
                Draft202012Validator(PLAN).validate(definition)
                assert definition["apiVersion"] == "perturb.dev/v3"
                assert definition["trials"] == 1
                assert definition["script"] == script
                assert len(definition["faults"]) == len(faults)
                for actual, expected in zip(definition["faults"], faults, strict=True):
                    assert {key: actual[key] for key in expected} == expected
                outputs.append(data)
            assert outputs[0] == outputs[1] == outputs[2]
        for name, cli in THREE:
            for trial in [vectors["passingTrial"], *vectors["outOfRangeTrials"]]:
                refused = directory / f"{name}-{trial}.json"
                invoke(
                    cli,
                    "distill",
                    vectors["record"],
                    "--trial",
                    str(trial),
                    "--out",
                    refused,
                    expected=2,
                )
                assert not refused.exists()
    print("Distillation: all three CLIs agree on both scripts and exact fault sites")


def verify_outage():
    """The exit test of #37: a refund's reply is lost while payments go down
    with their status check for thirty virtual seconds. All three CLIs write
    the same record, with the same virtual times, for every run of
    outage.json; the broken agent refunds twice and fails, the fixed one
    passes, and the same broken agent passes the v1 definition of independent
    per-call rules. All three print the same replay and dry run and refuse
    every forgery in outage.json. They explore the same candidates, taking
    payments down from each call into it (#76): the broken agent is found to
    refund twice when its reply is lost and payments go down from call 3,
    the fixed agent passes that set, and each reads another's search. Without
    the outage rule the two searches are the same."""
    vectors = json.loads(Path("conformance/outage.json").read_bytes())
    base = json.loads(Path(vectors["base"]).read_bytes())
    exits = {v: k for k, v in VERDICT.items()}
    # The lease definitions are the exit test of #81 (verify_concurrent).
    for path in sorted(Path("experiments/domains").glob("*.json")):
        if path.stem.startswith("lease"):
            continue
        Draft202012Validator(PLAN).validate(json.loads(path.read_bytes()))
        legacy = "v1" in path.stem
        for variant in ("broken", "fixed"):
            compare(path, variant, 0 if legacy or variant == "fixed" else 1, THREE)
        lines = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
        assert lines[0] == lines[1] == lines[2], path
        assert any(line.startswith("  virtual time:") for line in lines[0]) != legacy
    records = {}
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        for case in vectors["runs"]:
            definition = deepcopy(base)
            for key, value in case["changes"].items():
                if value is None:
                    definition.pop(key, None)
                else:
                    definition[key] = value
            path = folder / f"{case['name']}.json"
            path.write_text(json.dumps(definition), encoding="utf-8")
            expected = exits[case["verdict"]]
            rows = compare(path, case["variant"], expected, THREE)
            for row in rows[1::2]:
                assert row["outcome"] == case["treatment"]["outcome"], case["name"]
                assert [
                    [e["seq"], e["kind"], e["rule"], e["time"]]
                    for e in row["events"]
                    if e["kind"] in ("outage", "release")
                ] == case["transitions"], case["name"]
            record = OUT / "python" / path.stem / case["variant"] / "run.json"
            records[case["name"]] = json.loads(record.read_bytes())
            replays = [
                invoke(cli, "replay", record, expected=expected) for _, cli in THREE
            ]
            assert replays[0] == replays[1] == replays[2], case["name"]
            timed = "domains" in definition
            assert all(line.endswith(" at 0") for line in replays[0][1:2]) == timed
        for case in vectors["forgeries"]:
            forged = folder / f"forged-{case['name']}.json"
            forged.write_text(
                json.dumps(_edited(records[case["run"]], case["edits"])),
                encoding="utf-8",
            )
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=2)
    reconcile = Path("experiments/domains/reconcile.json")
    found, _ = explore_all(reconcile, "fixed", "--depth", "1")
    outage = {"kind": "outage", "domain": "payments", "limit": 256, "ms": 30000}
    # The control calls issue_refund and then notify; only the first is in
    # payments.
    assert [
        f for c in found["candidates"] for f in c["faults"] if f["kind"] == "outage"
    ] == [{**outage, "start": 1}], found
    assert all(
        "time" in e
        for c in found["candidates"]
        for r in c["evidence"]
        for e in r["events"]
    )
    lost = [
        {
            "operation": "issue_refund",
            "kind": "response_loss",
            "agent": "agent",
            "invocation": 1,
        },
        {**outage, "start": 3},
    ]
    for variant, verdict in (("broken", "violation"), ("fixed", "passed")):
        searched, folders = explore_all(reconcile, variant, "--depth", "2")
        (ran,) = [c for c in searched["candidates"] if c["faults"] == lost]
        assert ran["verdict"] == verdict, (variant, ran["verdict"])
        # Both searches find other sets at depth 2, so each verdict is a
        # violation.
        for cli, folder in across(folders):
            invoke(cli, "verify-search", folder / "explore.json", expected=1)
    # Negative control: without the outage rule the two agents' searches are
    # the same again, as they were before #76.
    with TemporaryDirectory() as directory:
        unnamed = Path(directory) / "reconcile-unnamed.json"
        definition = json.loads(reconcile.read_bytes())
        definition["faults"] = [
            f for f in definition["faults"] if f["kind"] != "outage"
        ]
        unnamed.write_text(json.dumps(definition), encoding="utf-8")
        same = [
            [
                (c["faults"], c["verdict"])
                for c in explore_all(unnamed, v, "--depth", "2")[0]["candidates"]
            ]
            for v in ("broken", "fixed")
        ]
        assert same[0] == same[1], same
    print(
        "Outages: all three CLIs write the same virtual times for "
        f"{len(vectors['runs'])} runs, the broken reconcile agent fails while the "
        "v1 rules pass it, the three explorations match and find it refunding "
        "twice when payments go down from call 3 after a lost reply but not "
        "without the outage rule, and all three readers refuse "
        f"{len(vectors['forgeries'])} forgeries"
    )


def verify_budgets():
    """The exit test of #77. With the search service down the broken agent
    loops until the call cap stops it: all three CLIs write the same record, in
    which the treatment is Failed with check-1 and exhausted (exit 1), and the
    fixed agent passes; the v1 definition, which states the bound as a metric,
    aborts the broken agent (exit 3). All three write the runs of budgets.json
    exactly, print the same replay and refuse every forgery in it. They
    explore the same candidates: the failure that lasts from the first search
    is a finding for the broken agent, the fixed agent passes, and one failure
    per call does not find the loop of the v1 definition at depth 3."""
    vectors = json.loads(Path("conformance/budgets.json").read_bytes())
    base = json.loads(Path(vectors["base"]).read_bytes())
    exits = {v: k for k, v in VERDICT.items()}
    folder = Path("experiments/budget")
    for name, variant, expected in (
        ("search-down", "broken", 1),
        ("search-down", "fixed", 0),
        ("search-down-v1", "broken", 3),
        ("search-down-v1", "fixed", 0),
    ):
        path = folder / f"{name}.json"
        Draft202012Validator(PLAN).validate(json.loads(path.read_bytes()))
        rows = compare(path, variant, expected, THREE)
        if expected:
            last = rows[-1]
            assert (last["outcome"], last["issues"], last["metrics"]) == (
                ("Failed", ["check-1", "exhausted"], {})
                if expected == 1
                else ("Aborted", ["aborted"], {})
            ), (name, last["outcome"], last["issues"])
    records = {}
    with TemporaryDirectory() as directory:
        work = Path(directory)
        for case in vectors["runs"]:
            definition = deepcopy(base)
            for key, value in case["changes"].items():
                if value is None:
                    definition.pop(key, None)
                else:
                    definition[key] = value
            path = work / f"budget-{case['name']}.json"
            path.write_text(json.dumps(definition), encoding="utf-8")
            expected = exits[case["verdict"]]
            assert compare(path, case["variant"], expected, THREE) == case["results"]
            record = OUT / "python" / path.stem / case["variant"] / "run.json"
            records[case["name"]] = json.loads(record.read_bytes())
            replays = [
                invoke(cli, "replay", record, expected=expected) for _, cli in THREE
            ]
            assert replays[0] == replays[1] == replays[2], case["name"]
        for case in vectors["forgeries"]:
            forged = work / f"forged-{case['name']}.json"
            forged.write_text(
                json.dumps(_edited(records[case["run"]], case["edits"])),
                encoding="utf-8",
            )
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=2)
    down = folder / "search-down.json"
    lasting = {
        "operation": "search",
        "kind": "fail",
        "agent": "agent",
        "start": 1,
        "limit": 256,
    }
    searched, folders = explore_all(down, "broken", "--depth", "1")
    found = [c for c in searched["candidates"] if c["verdict"] == "violation"]
    assert [c["faults"] for c in found] == [[lasting]], found
    assert found[0]["evidence"][-1]["issues"] == ["check-1", "exhausted"]
    assert found[0]["treatments"] == {"passed": 0, "failed": 1, "missed": 0}
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=1)
    searched, folders = explore_all(down, "fixed", "--depth", "2")
    assert searched["verdict"] == "passed", searched["verdict"]
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=0)
    # Negative control: the v1 definition places no failure that lasts, and
    # three failures in a row leave the broken agent within its metric.
    searched, _ = explore_all(folder / "search-down-v1.json", "broken", "--depth", "3")
    assert searched["verdict"] == "passed", searched["verdict"]
    print(
        "Call budgets: all three CLIs fail the looping search agent with "
        f"exhausted, write the same {len(vectors['runs'])} runs, refuse "
        f"{len(vectors['forgeries'])} forgeries and find the loop only with the "
        "calls check and a failure that lasts"
    )


def verify_reconciled():
    """The exit test of #78. When the refund tool fails, the broken agent posts
    the refund through run_script: all three CLIs write the same record, in
    which the reconciled check fails the refund as foreign (exit 1), and the
    fixed agent, which retries the refund tool, passes; the v1 definition,
    which counts refunds, passes both. All three write the runs of
    reconciled.json exactly, print the same replay, which names each refund's
    call, and refuse every forgery in it but the one whose verdict they agree
    on. They explore the same candidates: each fault on the refund tool is a
    finding for the broken agent, and the fixed agent passes."""
    vectors = json.loads(Path("conformance/reconciled.json").read_bytes())
    base = json.loads(Path(vectors["base"]).read_bytes())
    exits = {v: k for k, v in VERDICT.items()}
    folder = Path("experiments/attempts")
    for name, variant, expected in (
        ("other-tool", "broken", 1),
        ("other-tool", "fixed", 0),
        ("other-tool-v1", "broken", 0),
        ("other-tool-v1", "fixed", 0),
    ):
        path = folder / f"{name}.json"
        Draft202012Validator(PLAN).validate(json.loads(path.read_bytes()))
        rows = compare(path, variant, expected, THREE)
        if expected:
            last = rows[-1]
            assert (last["outcome"], last["issues"]) == ("Failed", ["check-1"]), last
            assert last["decisions"][0]["reason"] == "foreign", last["decisions"]
    records = {}
    printed = {}
    with TemporaryDirectory() as directory:
        work = Path(directory)
        for case in vectors["runs"]:
            definition = deepcopy(base)
            for key, value in case["changes"].items():
                if value is None:
                    definition.pop(key, None)
                else:
                    definition[key] = value
            path = work / f"reconciled-{case['name']}.json"
            path.write_text(json.dumps(definition), encoding="utf-8")
            expected = exits[case["verdict"]]
            assert compare(path, case["variant"], expected, THREE) == case["results"]
            record = OUT / "python" / path.stem / case["variant"] / "run.json"
            records[case["name"]] = json.loads(record.read_bytes())
            replays = [
                invoke(cli, "replay", record, expected=expected) for _, cli in THREE
            ]
            assert replays[0] == replays[1] == replays[2], case["name"]
            printed[case["name"]] = replays[0]
        # Each refund names the call that posted it; the ledger's seal, which
        # the host reports after every operation, names none.
        for name in ("broken", "fixed"):
            refunds = [line for line in printed[name] if " refund " in line]
            seals = [line for line in printed[name] if " ledger " in line]
            assert refunds and all(" call " in line for line in refunds), refunds
            assert seals and not any(" call " in line for line in seals), seals
        accepted = 0
        for case in vectors["forgeries"]:
            forged = work / f"forged-{case['name']}.json"
            forged.write_text(
                json.dumps(_edited(records[case["run"]], case["edits"])),
                encoding="utf-8",
            )
            if "accepted" in case:
                accepted += 1
                agreed = exits[case["accepted"]["verdict"]]
                replays = [
                    invoke(cli, "replay", forged, expected=agreed) for _, cli in THREE
                ]
                assert replays[0] == replays[1] == replays[2], case["name"]
            else:
                for _, cli in THREE:
                    invoke(cli, "replay", forged, expected=2)
    definition = folder / "other-tool.json"
    searched, folders = explore_all(definition, "broken", "--depth", "1")
    found = [c for c in searched["candidates"] if c["verdict"] == "violation"]
    assert found and all(
        [f["operation"] for f in c["faults"]] == ["issue_refund"] for c in found
    ), found
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=1)
    searched, folders = explore_all(definition, "fixed", "--depth", "1")
    assert searched["verdict"] == "passed", searched["verdict"]
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=0)
    print(
        "Reconciled facts: all three CLIs fail the refund posted through "
        f"run_script as foreign, write the same {len(vectors['runs'])} runs, "
        f"refuse {len(vectors['forgeries']) - accepted} forgeries, agree on "
        f"{accepted} and find {len(found)} faults on the refund tool"
    )


def verify_late():
    """The exit test of #80. A refund request times out and completes after
    the reconciling agent read the status and decided to refund again: all
    three CLIs print the same dry run, write the same record and replay it
    alike. The broken agent, which sends a new key with each attempt, posts
    two refunds (exit 1); the fixed agent, which sends the order as its key,
    one (exit 0); the same definition with response_loss passes both. Each
    refuses a record whose late injection claims the wrong exposure, whose
    due completion is missing or whose completion names another call. A
    search of the broken agent finds the late request at the refund it
    committed, and nothing else; the fixed agent passes the search."""
    folder = Path("experiments/late")
    records = {}
    with TemporaryDirectory() as directory:
        work = Path(directory)
        for name, variant, expected in (
            ("refund", "broken", 1),
            ("refund", "fixed", 0),
            ("refund-loss", "broken", 0),
            ("refund-loss", "fixed", 0),
        ):
            source = folder / f"{name}.json"
            Draft202012Validator(PLAN).validate(json.loads(source.read_bytes()))
            path = work / f"late-{name}.json"
            shutil.copyfile(source, path)
            dry = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
            assert dry[0] == dry[1] == dry[2], dry
            rows = compare(path, variant, expected, THREE)
            treatment = rows[-1]
            completes = [e for e in treatment["events"] if e["kind"] == "complete"]
            assert len(completes) == (name == "refund"), treatment["events"]
            assert treatment["metrics"]["refunds"] == 1 + expected, treatment
            record = OUT / "python" / path.stem / variant / "run.json"
            records[(name, variant)] = json.loads(record.read_bytes())
            replays = [
                invoke(cli, "replay", record, expected=expected) for _, cli in THREE
            ]
            assert replays[0] == replays[1] == replays[2], (name, variant)
            if name == "refund":
                assert any(
                    " complete issue_refund 1 call 1" in line for line in replays[0]
                )
        broken = records[("refund", "broken")]
        events = broken["results"][1]["events"]
        done = next(i for i, e in enumerate(events) if e["kind"] == "complete")
        missing = deepcopy(events[:done] + events[done + 2 :])
        for n, event in enumerate(missing, 1):
            event["seq"] = n
            if event.get("call", 0) > done:
                event["call"] -= 2
        missing[1]["exposure"] = "ineffective"
        status = next(e["seq"] for e in events if e["name"] == "status")
        for edits in (
            [{"path": ["results", 1, "events", 1, "exposure"], "value": "ineffective"}],
            [{"path": ["results", 1, "events"], "value": missing}],
            [{"path": ["results", 1, "events", done, "call"], "value": status}],
        ):
            forged = work / "late-forged.json"
            forged.write_text(json.dumps(_edited(broken, edits)), encoding="utf-8")
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=2)
    definition = folder / "refund.json"
    searched, folders = explore_all(definition, "broken", "--depth", "1")
    found = [c for c in searched["candidates"] if c["verdict"] == "violation"]
    assert [[f["kind"] for f in c["faults"]] for c in found] == [["late"]], found
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=1)
    searched, folders = explore_all(definition, "fixed", "--depth", "1")
    assert searched["verdict"] == "passed", searched["verdict"]
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=0)
    print(
        "Late requests: all three CLIs complete the held refund before the retry, "
        "fail the agent that refunds with a new key (two refunds) and pass the one "
        "that sends the order as its key, pass both when the reply is lost instead, "
        "refuse 3 forgeries and find the late request by search"
    )


def verify_delivery():
    """The exit test of #82. A transport delivers a refund twice and the
    attempt's request lost its idempotency key: all three CLIs print the same
    dry run, write the same record and replay it alike. The broken consumer,
    which deduplicates by key, posts twice (exit 1); the fixed one, which
    deduplicates by order, once (exit 0). Each refuses a record whose second
    delivery claims an ineffective redelivery, has no redelivery or does not
    follow the first. Alone, neither fault posts twice; a depth-2 search of
    the broken consumer finds the key lost and then the redelivery on the same
    call, the fixed consumer passes, and a v1 search, which cannot redeliver,
    passes."""
    folder = Path("experiments/delivery")
    records = {}
    with TemporaryDirectory() as directory:
        work = Path(directory)
        source = folder / "refund.json"
        Draft202012Validator(PLAN).validate(json.loads(source.read_bytes()))
        path = work / "delivery-refund.json"
        shutil.copyfile(source, path)
        dry = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
        assert dry[0] == dry[1] == dry[2], dry
        for variant, expected in (("broken", 1), ("fixed", 0)):
            rows = compare(path, variant, expected, THREE)
            treatment = rows[-1]
            # The fixed consumer's second delivery finds the order and commits
            # nothing.
            commits = [e for e in treatment["events"] if e["kind"] == "commit"]
            assert [e["call"] for e in commits] == [1] * (1 + expected), commits
            assert treatment["metrics"]["refunds"] == 1 + expected, treatment
            record = OUT / "python" / path.stem / variant / "run.json"
            records[variant] = json.loads(record.read_bytes())
            replays = [
                invoke(cli, "replay", record, expected=expected) for _, cli in THREE
            ]
            assert replays[0] == replays[1] == replays[2], variant
        broken = records["broken"]
        events = broken["results"][1]["events"]
        again = next(
            i
            for i, e in enumerate(events)
            if e["kind"] == "inject" and e["name"] == "redeliver"
        )
        second = max(i for i, e in enumerate(events) if e["kind"] == "commit")
        dropped = deepcopy(events[:again] + events[again + 1 :])
        for n, event in enumerate(dropped, 1):
            event["seq"] = n
        apart = deepcopy(events)
        apart.insert(second + 1, apart.pop(second))
        for n, event in enumerate(apart, 1):
            event["seq"] = n
        for edits in (
            [
                {
                    "path": ["results", 1, "events", again, "exposure"],
                    "value": "ineffective",
                }
            ],
            [{"path": ["results", 1, "events"], "value": dropped}],
            [{"path": ["results", 1, "events"], "value": apart}],
        ):
            forged = work / "delivery-forged.json"
            forged.write_text(json.dumps(_edited(broken, edits)), encoding="utf-8")
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=2)
    definition = folder / "refund.json"
    searched, folders = explore_all(definition, "broken", "--depth", "2")
    found = [c for c in searched["candidates"] if c["verdict"] == "violation"]
    assert [[f["kind"] for f in c["faults"]] for c in found] == [
        ["lost_key", "redeliver"]
    ], found
    # The search tries the refund again after lost_key (admit) and after
    # redeliver (dispatch), each with effects of a later phase only.
    assert [c["phase"] for c in searched["boundary"]["calls"] if "phase" in c] == [
        "admit",
        "dispatch",
    ], searched["boundary"]["calls"]
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=1)
    searched, folders = explore_all(definition, "fixed", "--depth", "2")
    assert searched["verdict"] == "passed", searched["verdict"]
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=0)
    # A v1 exploration records no boundary to verify.
    searched, _ = explore_all(folder / "refund-v1.json", "broken", "--depth", "2")
    assert searched["verdict"] == "passed", searched["verdict"]
    kinds = {f["kind"] for c in searched["candidates"] for f in c["faults"]}
    assert kinds == {"lost_key", "fail", "timeout", "response_loss"}, kinds
    print(
        "Redelivery: all three CLIs deliver the keyless refund twice, fail the "
        "consumer that deduplicates by key and pass the one that deduplicates by "
        "order, refuse 3 forgeries, find the lost key and the redelivery on one "
        "call by search and pass the v1 search, which cannot redeliver"
    )


def verify_parallel():
    """The exit test of #83. A model asks in one answer to hold the last unit
    for two orders, and the framework runs both tool calls at once: all three
    CLIs print the same dry run, run the calls as one gather in the model's
    order, write the same record and replay it alike. When the first hold
    waits until the other call is done, the broken ledger posts both holds
    (exit 1) and the fixed one backorders the second (exit 0). Each refuses a
    record whose deferral claims it changed nothing, whose holds commit each
    other's calls, or whose deferred hold is not a gather member's call (#106).
    A depth-1 search finds the deferred hold in the broken ledger only."""
    folder = Path("experiments/parallel")
    records = {}
    with TemporaryDirectory() as directory:
        work = Path(directory)
        source = folder / "hold.json"
        Draft202012Validator(PLAN).validate(json.loads(source.read_bytes()))
        path = work / "parallel-hold.json"
        shutil.copyfile(source, path)
        dry = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
        assert dry[0] == dry[1] == dry[2], dry
        for variant, expected in (("broken", 1), ("fixed", 0)):
            rows = compare(path, variant, expected, THREE)
            for row in rows:
                calls = [e for e in row["events"] if e["kind"] == "call"]
                assert calls and all(e.get("gather") for e in calls), row
            treatment = rows[-1]
            assert treatment["metrics"]["held"] == 1 + expected, treatment
            record = OUT / "python" / path.stem / variant / "run.json"
            records[variant] = json.loads(record.read_bytes())
            replays = [
                invoke(cli, "replay", record, expected=expected) for _, cli in THREE
            ]
            assert replays[0] == replays[1] == replays[2], variant
        broken = records["broken"]
        events = broken["results"][1]["events"]
        defer = next(i for i, e in enumerate(events) if e["kind"] == "inject")
        first, second = (i for i, e in enumerate(events) if e["kind"] == "commit")
        for edits in (
            [
                {
                    "path": ["results", 1, "events", defer, "exposure"],
                    "value": "ineffective",
                }
            ],
            [
                {
                    "path": ["results", 1, "events", first, "call"],
                    "value": events[second]["call"],
                },
                {
                    "path": ["results", 1, "events", second, "call"],
                    "value": events[first]["call"],
                },
            ],
        ):
            forged = work / "parallel-forged.json"
            forged.write_text(json.dumps(_edited(broken, edits)), encoding="utf-8")
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=2)
        # Only another member of its gather can go first (R-GATHER-2, #106).
        held = next(
            i for i, e in enumerate(events) if e["seq"] == events[defer]["call"]
        )
        forged = work / "parallel-outside.json"
        outside = [{"path": ["results", 1, "events", held, "gather"], "remove": True}]
        forged.write_text(json.dumps(_edited(broken, outside)), encoding="utf-8")
        for _, cli in THREE:
            result = subprocess.run(
                [*cli, "replay", forged], capture_output=True, timeout=60
            )
            assert result.returncode == 2, result
            assert b"A defer is applied only at a call in a gather" in result.stderr, (
                result
            )
    definition = folder / "hold.json"
    searched, folders = explore_all(definition, "broken", "--depth", "1")
    found = [c for c in searched["candidates"] if c["verdict"] == "violation"]
    assert [
        [(f["kind"], f["operation"], f["invocation"]) for f in c["faults"]]
        for c in found
    ] == [[("defer", "hold", 1)]], found
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=1)
    searched, folders = explore_all(definition, "fixed", "--depth", "1")
    assert searched["verdict"] == "passed", searched["verdict"]
    for cli, other in across(folders):
        invoke(cli, "verify-search", other / "explore.json", expected=0)
    print(
        "Parallel tool calls: all three CLIs run the two holds of one answer as a "
        "gather, fail the ledger that posts the deferred hold without a unit and "
        "pass the one that backorders it, refuse 3 forgeries and find the "
        "deferred hold by search"
    )


def verify_concurrent():
    """The exit test of #81. Two workers in one gather share a lease on a
    refund: worker 1's refund stalls 15,000 virtual ms past its 10,000 ms
    lease while worker 2 sleeps 12,000 ms, takes over and refunds. All three
    CLIs print the same dry run, write the same record with the same times and
    replay it alike. The ledger that ignores the fencing token posts the stale
    refund too (exit 1), the one that checks it passes, a 5,000 ms stall
    passes both, and without domains the standby's wait is a host defect
    (exit 3). Each refuses a record in which the stalled call commits before
    its wake-up, its call is not a gather member's, or its delay is dropped."""
    folder = Path("experiments/domains")
    records = {}
    with TemporaryDirectory() as directory:
        work = Path(directory)
        untimed = json.loads((folder / "lease-expiry.json").read_bytes())
        del untimed["domains"]
        untimed["name"] = "lease-untimed"
        (work / "lease-untimed.json").write_text(json.dumps(untimed), encoding="utf-8")
        for path, variant, expected in (
            (folder / "lease-expiry.json", "broken", 1),
            (folder / "lease-expiry.json", "fixed", 0),
            (folder / "lease-short.json", "broken", 0),
            (folder / "lease-short.json", "fixed", 0),
            (work / "lease-untimed.json", "fixed", 3),
        ):
            Draft202012Validator(PLAN).validate(json.loads(path.read_bytes()))
            dry = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
            assert dry[0] == dry[1] == dry[2], dry
            rows = compare(path, variant, expected, THREE)
            treatment = rows[-1]
            if expected == 3:
                assert treatment["outcome"] == "Infrastructure Error", treatment
                continue
            commits = [
                (e["agent"], e["time"])
                for e in treatment["events"]
                if e["kind"] == "commit" and e["name"] == "issue_refund"
            ]
            if path.stem == "lease-expiry":
                # The fixed ledger refuses the stale refund, so it commits
                # nothing.
                stale = [("worker-1", 15000)] if expected else []
                assert commits == [("worker-2", 12000), *stale], commits
                assert treatment["metrics"]["refunds"] == 1 + expected, treatment
            else:
                assert commits == [("worker-1", 5000)], commits
            record = OUT / "python" / path.stem / variant / "run.json"
            records[(path.stem, variant)] = json.loads(record.read_bytes())
            replays = [
                invoke(cli, "replay", record, expected=expected) for _, cli in THREE
            ]
            assert replays[0] == replays[1] == replays[2], (path.stem, variant)
        broken = records[("lease-expiry", "broken")]
        events = broken["results"][1]["events"]
        delay = next(i for i, e in enumerate(events) if e["kind"] == "inject")
        stalled = events[delay]["call"]
        late = next(
            i
            for i, e in enumerate(events)
            if e["kind"] == "commit" and e["call"] == stalled
        )
        # Without its delay, the stalled call holds the lock while worker 2
        # runs, and the clock moves while it does.
        row = deepcopy(broken["results"][1])
        del row["events"][delay]
        for n, event in enumerate(row["events"], 1):
            event["seq"] = n
            if event.get("call", 0) > delay + 1:
                event["call"] -= 1
        for fact in row["facts"]:
            for key in ("anchor", "call"):
                if fact[key] > delay + 1:
                    fact[key] -= 1
        for edits in (
            [{"path": ["results", 1, "events", late, "time"], "value": 14000}],
            [{"path": ["results", 1, "events", stalled - 1, "gather"], "remove": True}],
            [{"path": ["results", 1], "value": row}],
        ):
            forged = work / "lease-forged.json"
            forged.write_text(json.dumps(_edited(broken, edits)), encoding="utf-8")
            for _, cli in THREE:
                invoke(cli, "replay", forged, expected=2)
    print(
        "Virtual time for gather members: all three CLIs let the standby take "
        "the lease at 12000 while the stalled refund sleeps until 15000, fail the "
        "ledger that posts the stale refund and pass the one that checks the "
        "fencing token, pass both with a 5000 ms stall, refuse the standby's wait "
        "without domains and refuse 3 forgeries"
    )


def verify_domain_order():
    """The test of #56. compare, pool and compare-search in each command line
    take two definitions that differ only in the order of their domains as one
    executable design, for which each writes the same record, and refuse (exit 2)
    another member list or another order of the faults, with the pairs of
    outage.json."""
    vectors = json.loads(Path("conformance/outage.json").read_bytes())
    base = json.loads(Path(vectors["base"]).read_bytes())
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        for case in vectors["designs"]:
            sides = []
            for side in ("before", "after"):
                definition = deepcopy(base)
                definition.update(case[side])
                path = folder / f"order-{case['name']}-{side}.json"
                path.write_text(json.dumps(definition), encoding="utf-8")
                compare(path, "fixed", 0, THREE)
                _, outputs = explore_all(path, "fixed", "--depth", "1")
                sides.append((path, outputs))
            (before, searched), (after, explored) = sides
            records = [
                OUT / lang / p.stem / "fixed" / "run.json"
                for p in (before, after)
                for lang, _ in THREE
            ]
            if case["same"]:
                # Each command line writes one record for both.
                for i in range(len(THREE)):
                    ours, theirs = (
                        file_evidence(r.read_bytes(), r.name)
                        for r in (records[i], records[len(THREE) + i])
                    )
                    assert ours == theirs, (case["name"], THREE[i][0])
            for i, (name, cli) in enumerate(THREE):
                left = records[i]
                right = records[len(THREE) + (i + 1) % len(THREE)]
                output = OUT / "domain-order" / case["name"] / name

                def run(*args, cli=cli, same=case["same"]):
                    if same:
                        return produce(cli, *args)
                    return invoke(cli, *args, expected=2)

                run("compare", left, right, "--out", output / "compare")
                run("pool", left, right, "--out", output / "pool")
                run(
                    "compare-search",
                    searched[i] / "explore.json",
                    explored[(i + 2) % len(THREE)] / "explore.json",
                    "--out",
                    output / "search",
                )
    print(
        "Domain order: the three CLIs write one record for definitions whose "
        "domains differ only in order, and compare, pool and compare-search "
        f"accept or refuse {len(vectors['designs'])} pairs alike"
    )


def verify_output_claims():
    """The test of #57. Each command line claims its folder before it reads its
    input: a folder that holds another command's evidence makes every command
    exit 2 with the same message and stay as it was, though the input is
    missing."""
    v1, v2 = '{"apiVersion":"perturb.dev/v1"}', '{"apiVersion":"perturb.dev/v2"}'
    cases = [
        ("explore.json", "{}", ["run", "-"], "holds explore.json; write the report"),
        (
            "run.json",
            v2,
            ["report", "-"],
            "holds a semantic run.json; write the report",
        ),
        ("run.json", v1, ["explore", "-"], "holds run.json; write the exploration"),
        ("run.json", v1, ["pool", "-"], "holds a run record; write the pool"),
        (
            "pool.json",
            "{}",
            ["compare-search", "-", "-"],
            "holds pool.json; write the comparison",
        ),
        (
            "explore.json",
            v1,
            ["semantic", "explore", "-"],
            "holds explore.json of another command; write the semantic result",
        ),
    ]
    with TemporaryDirectory() as directory:
        missing = Path(directory) / "missing.json"
        for held, content, command, message in cases:
            for name, cli in THREE:
                folder = Path(directory) / name / held / command[0]
                folder.mkdir(parents=True, exist_ok=True)
                (folder / held).write_text(content, encoding="utf-8")
                args = [str(missing) if a == "-" else a for a in command]
                result = subprocess.run(
                    [*cli, *args, "--out", folder], capture_output=True, timeout=60
                )
                error = result.stderr.decode("utf-8").strip().removesuffix(".")
                assert result.returncode == 2, (name, command, result)
                assert error == f"perturb: {folder} {message} to another folder", (
                    name,
                    error,
                )
                assert [p.name for p in folder.iterdir()] == [held], (name, command)
    print(
        f"Output folders: the three CLIs refuse {len(cases)} folders of another "
        "command alike, before they read their input"
    )


def verify_corpus():
    """Every file of conformance/corpus/v3 stays readable (ADR 0092): each
    command line reads the files that another runtime wrote when v3 was frozen.
    report writes a record again byte for byte, and verify-search prints the
    same lines for the same search in the three; both exit as the verdict says."""
    root = Path("conformance/corpus/v3")
    names = [name for name, _ in THREE]

    def read(path):
        writer = names.index(path.stem.split("-")[0])
        reader, cli = THREE[(writer + 1) % len(THREE)]
        document = json.loads(path.read_bytes())
        assert document["manifest"]["perturb.sdk"] == names[writer], path
        search = path.parent.name == "searches"
        with TemporaryDirectory() as directory:
            out = Path(directory) / "out"
            args = ["verify-search", path] if search else ["report", path, "--out", out]
            result = subprocess.run([*cli, *args], capture_output=True, timeout=120)
            assert VERDICT[result.returncode] == document["verdict"], (reader, path)
            if search:
                lines = result.stdout.replace(b"\r\n", b"\n")
                return path.stem.split("-", 1)[1], lines
            assert (out / "run.json").read_bytes() == path.read_bytes(), (reader, path)
        return None

    files = [*sorted(root.glob("records/*.json")), *sorted(root.glob("searches/*"))]
    printed = {}
    with ThreadPoolExecutor(4) as pool:
        for found in filter(None, pool.map(read, files)):
            printed.setdefault(found[0], []).append(found[1])
    assert printed and all(
        len(seen) == len(THREE) and len(set(seen)) == 1 for seen in printed.values()
    ), printed
    print(
        f"Frozen v3 corpus: the three CLIs read {len(files)} files that another "
        "runtime wrote, and write each record again byte for byte"
    )


def _invalid_input(base, edits):
    """The base bytes with the edits of a conformance/invalid-inputs.json case:
    structural edits to the parsed document, then textual ones to its compact
    bytes, as the file's description states."""

    def compact(document):
        return json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode()

    def parent(document, pointer):
        *parents, last = [int(p) if p.isdigit() else p for p in pointer.split("/")[1:]]
        for part in parents:
            document = document[part]
        return document, last

    document, data = json.loads(base), None
    for edit in edits:
        if {"text", "bytes", "append", "whole"}.isdisjoint(edit):
            assert data is None, edit
            before = compact(document)
            if "set" in edit:
                node, key = parent(document, edit["set"])
                node[key] = edit["value"]
            elif "remove" in edit:
                node, key = parent(document, edit["remove"])
                del node[key]
            elif "swap" in edit:
                (a, i), (b, j) = (parent(document, p) for p in edit["swap"])
                a[i], b[j] = b[j], a[i]
            elif "repeat" in edit:
                node, key = parent(document, edit["repeat"])
                node[key] = node[key] * edit["times"]
            else:
                assert edit == {"wrap": "array"}, edit
                document = [document]
            assert compact(document) != before, edit
            continue
        data = compact(document) if data is None else data
        if "append" in edit:
            data += bytes.fromhex(edit["append"])
        elif "whole" in edit:
            data = edit["whole"].encode()
        else:
            old, new = (
                (part.encode() for part in edit["text"])
                if "text" in edit
                else (bytes.fromhex(part) for part in edit["bytes"])
            )
            assert old in data, edit
            data = data.replace(old, new, 1)
    return compact(document) if data is None else data


def verify_invalid_inputs():
    """The invalid-input matrix of #95 across the runtimes: the Python command
    line writes each base of conformance/invalid-inputs.json, and every reader
    of every command line refuses each edited file with exit 2, one line on
    stderr, nothing on stdout and no output folder. The unedited bases pass
    every reader of the three with the same exit code."""
    vectors = json.loads(Path("conformance/invalid-inputs.json").read_bytes())
    messages = {c["name"]: c["message"] for c in vectors["cases"] if "message" in c}

    def arguments(template, names):
        args = []
        for part in template:
            for name, value in names.items():
                part = part.replace("{" + name + "}", value)
            args.append(part)
        return args

    with TemporaryDirectory() as directory:
        root = Path(directory)
        bases = {}
        for name, base in vectors["bases"].items():
            if "args" not in base:
                bases[name] = base["file"]
                continue
            out = root / "bases" / name
            invoke(
                PY, *arguments(base["args"], {"out": str(out)}), expected=base["exit"]
            )
            bases[name] = str(out / base["file"])
        controls = [
            {"name": f"unedited-{base}", "base": base, "edits": []}
            for base in vectors["readers"]
        ]
        runs = []
        for case in [*vectors["cases"], *controls]:
            path = root / "inputs" / f"{case['name']}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(
                _invalid_input(Path(bases[case["base"]]).read_bytes(), case["edits"])
            )
            readers = case.get("readers") or vectors["readers"][case["base"]]
            for index, template in enumerate(readers):
                for name, cli in THREE:
                    out = root / "out" / case["name"] / str(index) / name
                    args = arguments(
                        template, {**bases, "input": str(path), "out": str(out)}
                    )
                    runs.append((case["name"], index, name, cli, args, out))

        def execute(run):
            *_, cli, args, out = run
            result = subprocess.run([*cli, *args], capture_output=True, timeout=120)
            return result, out.exists()

        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(execute, runs))
        codes = {}
        for (case, index, name, _, args, _), (result, written) in zip(
            runs, results, strict=True
        ):
            if case.startswith("unedited-"):
                assert result.returncode in (0, 1, 3), (name, args, result)
                codes.setdefault((case, index), set()).add(result.returncode)
                continue
            lines = result.stderr.decode("utf-8", "replace").splitlines()
            assert result.returncode == 2, (name, case, args, result)
            assert len(lines) == 1 and lines[0].startswith("perturb: "), (
                name,
                case,
                lines,
            )
            if case in messages:
                assert lines[0] == f"perturb: {messages[case]}", (name, case, lines)
            assert result.stdout == b"", (name, case, result.stdout)
            assert not written, (name, case, args)
        assert all(len(seen) == 1 for seen in codes.values()), codes
    print(
        f"Invalid inputs: the three CLIs refuse {len(vectors['cases'])} edits of "
        f"Python's files with every reader, {len(runs) - len(codes) * 3} runs, "
        "and write nothing"
    )


def verify_manifest():
    """The test of #68 at the command lines: run --manifest refuses each
    credential form of conformance/manifest.json with exit 2, naming the key
    and never the value, and takes every near miss at once."""
    vectors = json.loads(Path("conformance/manifest.json").read_bytes())

    def pieces(parts):
        return "".join(p if isinstance(p, str) else p[0] * p[1] for p in parts)

    definition = ["run", "experiments/refund.json", "--dry-run"]
    for case in vectors["refused"]:
        value = pieces(case["value"])
        for name, cli in THREE:
            result = subprocess.run(
                [*cli, *definition, "--manifest", f"{case['key']}={value}"],
                capture_output=True,
                timeout=60,
            )
            error = result.stderr.decode("utf-8")
            assert result.returncode == 2, (name, case["why"], result)
            assert error.startswith(
                f"perturb: Manifest entry '{case['key']}' looks like a credential"
            ), (name, case["why"], error)
            assert value.encode() not in result.stdout + result.stderr, (name, case)
    accepted = [
        arg
        for case in vectors["accepted"]
        for arg in ("--manifest", f"{case['key']}={pieces(case['value'])}")
    ]
    for name, cli in THREE:
        result = subprocess.run(
            [*cli, *definition, *accepted], capture_output=True, timeout=60
        )
        assert result.returncode == 0, (name, result)
    print(
        f"Manifest: the three CLIs refuse {len(vectors['refused'])} credential "
        f"forms alike and accept {len(vectors['accepted'])} near misses"
    )


def assert_search_injected(document):
    assert any(
        event["kind"] == "inject"
        and event["rule"] > 0
        and event.get("exposure") == "applied"
        for candidate in document["candidates"]
        for row in candidate["evidence"]
        for event in row["events"]
    ), "A canonical search must still show an applied injection"


def verify_canonical_bytes():
    """Native v3 writers agree on raw JSON bytes, including hostile punctuation."""
    manifest = 'host=value "} ,"manifest": inside'
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for definition in (
            Path("experiments/stock/hold.json"),
            Path("experiments/domains/lease-expiry.json"),
        ):
            for variant in ("broken", "fixed"):
                for command in ("run", "explore"):
                    folders = []
                    for lang, cli in THREE:
                        folder = (
                            root / definition.parent.name / variant / command / lang
                        )
                        options = (
                            ("--depth", "1", "--budget", "256")
                            if command == "explore"
                            else ()
                        )
                        produce(
                            cli,
                            command,
                            definition,
                            "--variant",
                            variant,
                            "--manifest",
                            manifest,
                            "--manifest",
                            "a=first",
                            "--out",
                            folder,
                            *options,
                        )
                        assert v3_evidence((folder / f"{command}.json").read_bytes())[
                            1
                        ] == {"a": "first", "host": manifest.partition("=")[2]}, folder
                        folders.append(folder)
                    names = sorted(p.name for p in folders[0].glob("*.json"))
                    assert names
                    assert all(
                        sorted(p.name for p in folder.glob("*.json")) == names
                        for folder in folders
                    ), (
                        definition,
                        variant,
                        command,
                        [
                            (folder.name, sorted(p.name for p in folder.glob("*.json")))
                            for folder in folders
                        ],
                    )
                    same_files(*folders, names=names)
                    if command == "run":
                        record = read_record(folders[0] / "run.json")
                        assert record.verdict == (
                            "violation" if variant == "broken" else "passed"
                        )
                        assert any(
                            event.kind == "inject"
                            and event.rule > 0
                            and event.exposure in (None, "applied")
                            for row in record.results
                            for event in row.events
                        ), "A canonical record must still show the injection"
                    else:
                        search = json.loads((folders[0] / "explore.json").read_bytes())
                        assert_search_injected(search)
                        if variant == "broken":
                            assert search["verdict"] == "violation"
    print("Canonical bytes: fact and timed run/search JSON from three native CLIs")


def verify_goals():
    """Checks that judge only controls at the command lines (ADR 0053, #72).
    The refund target with every refund call failing gives up safely: with the
    refund as a goal both variants pass, judged in every arm both report a
    violation. The three command lines print the same dry run, write the same
    files and replay one another's records, and refuse the goal in a v1
    definition."""
    vectors = json.loads(Path("conformance/goals.json").read_bytes())["command"]
    exits = {v: k for k, v in VERDICT.items()}
    folder = OUT / "goals"
    folder.mkdir(parents=True, exist_ok=True)
    plain = deepcopy(vectors["definition"])
    del plain["checks"][1]["arm"]
    legacy = {**vectors["definition"], "apiVersion": "perturb.dev/v1"}
    # Without its v3 sampling, only the goal is left for v1 to refuse.
    del legacy["sampling"]
    for name, definition in (("goal", vectors["definition"]), ("every-arm", plain)):
        path = folder / f"{name}.json"
        path.write_text(json.dumps(definition), encoding="utf-8")
        dry = [invoke(cli, "run", path, "--dry-run") for _, cli in THREE]
        assert dry[0] == dry[1] == dry[2], dry
        assert any('"arm": "control"' in line for line in dry[0]) == (name == "goal")
        expected = exits[vectors["verdicts"][name]]
        for variant in ("broken", "fixed"):
            sides = []
            for lang, cli in THREE:
                out = folder / lang / name / variant
                invoke(
                    cli,
                    "run",
                    path,
                    "--variant",
                    variant,
                    "--out",
                    out,
                    expected=expected,
                )
                sides.append(out)
            same_files(*sides)
            for out in sides:
                for _, cli in THREE:
                    invoke(cli, "replay", out / "run.json", expected=expected)
    path = folder / "legacy.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    for _, cli in THREE:
        invoke(cli, "validate", path, expected=2)
    print(
        "Goals: the same dry runs, files and replays in three command lines; "
        "a goal passes the safe stop and a check of every arm does not"
    )


def verify_registered():
    """The test of #71 at the command lines (ADR 0052). Each command line
    states what its host registered in run.json and explore.json, and every
    reader replays another's record; all three refuse a call, commit or unknown
    effect renamed to an operation nothing registered and every forgery of
    registered.json, and accept the edits it accepts. compare-search between
    two other command lines' searches names the host's changed manifest entry
    and what it registered differently, never the SDK's entries, and explore
    refuses a manifest for a v1 definition."""
    vectors = json.loads(Path("conformance/registered.json").read_bytes())
    exits = {v: k for k, v in VERDICT.items()}
    documents, verdicts = {}, {}

    def rows(document, search):
        if not search:
            return document["results"]
        boundary = document["boundary"]
        return [
            *boundary["baseline"],
            *(row for x in boundary["extended"] for row in x["rows"]),
            *(row for c in document["candidates"] for row in c["evidence"]),
        ]

    def renamed(document, search):
        # The first renamed effect of each kind and the first listed call; the
        # SDKs' own tests rename every one.
        seen = set()
        for r, row in enumerate(rows(document, search)):
            for n, event in enumerate(row["events"]):
                if event["kind"] in {"call", "commit", "unknown"} - seen:
                    seen.add(event["kind"])
                    copied = deepcopy(document)
                    rows(copied, search)[r]["events"][n]["name"] = vectors["rename"]
                    yield copied
        if search and document["boundary"]["calls"]:
            copied = deepcopy(document)
            copied["boundary"]["calls"][0]["operation"] = vectors["rename"]
            yield copied

    for name, settings in vectors["runs"].items():
        folders = []
        for lang, cli in THREE:
            folder = OUT / "registered" / lang / name
            produce(
                cli,
                "run",
                settings["definition"],
                "--variant",
                settings["variant"],
                "--out",
                folder,
            )
            raw = json.loads((folder / "run.json").read_bytes())
            RECORD.validate(raw)
            assert raw["registered"] == settings["registered"], (lang, raw)
            folders.append(folder)
        documents[name] = raw
        verdicts[name] = exits[raw["verdict"]]
        for cli, folder in across(folders):
            invoke(cli, "replay", folder / "run.json", expected=verdicts[name])
    for name, settings in vectors["searches"].items():
        options = (
            "--depth",
            str(settings["depth"]),
            "--budget",
            str(settings["budget"]),
        )
        document, folders = explore_all(
            Path(settings["definition"]), settings["variant"], *options
        )
        assert document["registered"] == settings["registered"], document
        documents[f"search {name}"] = document
        verdicts[f"search {name}"] = exits[document["verdict"]]
        for cli, folder in across(folders):
            invoke(
                cli,
                "verify-search",
                folder / "explore.json",
                expected=verdicts[f"search {name}"],
            )
    refused = 0
    with TemporaryDirectory() as directory:
        forged = Path(directory) / "forged.json"
        for key, document in documents.items():
            search = key.startswith("search ")
            command = "verify-search" if search else "replay"
            for copied in renamed(document, search):
                forged.write_text(json.dumps(copied), encoding="utf-8")
                for _, cli in THREE:
                    invoke(cli, command, forged, expected=2)
                refused += 1
        for case in vectors["cases"]:
            search = "search" in case
            key = f"search {case['search']}" if search else case["run"]
            document = _edited(documents[key], case.get("edits", []))
            if "operations" in case:
                operations = dict(document["registered"]["operations"])
                n = 0
                while len(operations) < case["operations"]:
                    operations[f"o{n:03}"] = "call"
                    n += 1
                document["registered"]["operations"] = dict(sorted(operations.items()))
            forged.write_text(json.dumps(document), encoding="utf-8")
            expected = verdicts[key] if case.get("accepted") else 2
            for _, cli in THREE:
                invoke(
                    cli,
                    "verify-search" if search else "replay",
                    forged,
                    expected=expected,
                )
    # A comparison whose registrations change in memory has no command line form.
    comparisons = [c for c in vectors["comparisons"] if "registered" not in c["after"]]
    assert comparisons
    for c in comparisons:
        settings = vectors["searches"][c["search"]]
        options = (
            "--depth",
            str(settings["depth"]),
            "--budget",
            str(settings["budget"]),
        )
        sides = []
        for side in (c["before"], c["after"]):
            stated = [
                arg
                for key, value in side["manifest"].items()
                for arg in ("--manifest", f"{key}={value}")
            ]
            _, folders = explore_all(
                Path(settings["definition"]), settings["variant"], *options, *stated
            )
            sides.append(folders)
        outputs = []
        for i, (name, cli) in enumerate(THREE):
            after = sides[1][(i + 2) % len(THREE)] / "explore.json"
            if "environment" in c["after"]:
                document = json.loads(after.read_bytes())
                document["manifest"].update(c["after"]["environment"])
                after = OUT / "registered" / name / f"{c['name']}-after.json"
                after.write_text(json.dumps(document), encoding="utf-8")
            output = OUT / "registered" / "compare-search" / c["name"] / name
            lines = invoke(
                cli,
                "compare-search",
                sides[0][(i + 1) % len(THREE)] / "explore.json",
                after,
                "--out",
                output,
                expected=exits[c["verdict"]],
            )
            assert Path(lines[-1]) == output / "changes.json", lines
            change = json.loads((output / "changes.json").read_bytes())
            assert change["registered"] == c["registered"], (name, change)
            assert change["manifest"] == c["manifest"], (name, change)
            assert lines[len(lines) - 1 - len(c["lines"]) : -1] == c["lines"], lines
            outputs.append(
                (lines[:-1], {p.name: p.read_bytes() for p in output.glob("*.*")})
            )
        assert outputs[0] == outputs[1] == outputs[2], (c["name"], outputs)
    with TemporaryDirectory() as directory:
        for name, cli in THREE:
            result = subprocess.run(
                [
                    *cli,
                    "explore",
                    "experiments/attempts/inflight-v1.json",
                    "--manifest",
                    "model=m",
                    "--out",
                    Path(directory) / name,
                ],
                capture_output=True,
                timeout=60,
            )
            error = result.stderr.decode("utf-8").strip().removesuffix(".")
            assert result.returncode == 2, (name, result)
            assert error == (
                "perturb: Only a perturb.dev/v3 exploration records a manifest"
            ), (name, error)
    print(
        f"Registrations: the three CLIs state the same registrations in "
        f"{len(documents)} records, refuse {refused} renamed operations and "
        f"{sum(not c.get('accepted') for c in vectors['cases'])} forgeries alike, "
        f"compare {len(comparisons)} searches by the host's manifest only, and "
        "refuse a manifest for a v1 exploration"
    )


def verify_sarif():
    """The exit test of #96's SARIF slice (ADR 0082). Given the same relative
    path, the three CLIs write the same SARIF log byte for byte for a run, a
    record read back, a comparison of records, an exploration and a comparison
    of explorations. Every result is located at that path, and the levels
    count what the JUnit files beside them count: an error per failure, a
    warning per error, a note per skipped testcase, but for an unresolved
    finding, which junit skips and SARIF warns of."""
    gate = Path("experiments/explore/refund-gate.json")
    canary = Path("experiments/compare/canary.json")
    rollout = Path("experiments/compare/canary-rollout.json")
    explored = OUT / "sarif" / "explored"

    def search(path, variant, *options):
        folder = explored / f"{path.stem}-{variant}{''.join(options)}"
        produce(PY, "explore", path, "--variant", variant, "--out", folder, *options)
        return folder / "explore.json"

    broken, fixed = search(gate, "broken"), search(gate, "fixed")
    cut, early = (
        search(gate, "broken", "--budget", "2"),
        search(gate, "fixed", "--budget", "2"),
    )
    masked = (search(canary, "broken"), search(canary, "fixed"))
    lost = (search(rollout, "broken"), search(rollout, "fixed"))
    moved = OUT / "compare-search" / "moved-findings" / "single" / "searches"
    record = OUT / "python" / "refund" / "broken" / "run.json"
    passed = OUT / "dotnet" / "refund" / "fixed" / "run.json"
    # The path each result is located at is the last argument.
    cases = (
        ("run-broken", ["run", "--variant", "broken", "experiments/refund.json"], 1),
        ("run-fixed", ["run", "experiments/refund.json"], 0),
        (
            "assurance-gate",
            ["run", "--variant", "broken", "experiments/outage/outage-20.json"],
            3,
        ),
        (
            "assurance-shown",
            ["run", "--variant", "broken", "experiments/outage/outage.json"],
            1,
        ),
        ("report", ["report", record], 1),
        ("compare", ["compare", passed, record], 1),
        ("explore-broken", ["explore", "--variant", "broken", gate], 1),
        ("explore-cut", ["explore", "--variant", "broken", "--budget", "2", gate], 3),
        ("regressed", ["compare-search", fixed, broken], 1),
        ("known", ["compare-search", broken, broken], 0),
        (
            "moved",
            [
                "compare-search",
                moved / "baseline" / "explore.json",
                moved / "harmless" / "explore.json",
            ],
            0,
        ),
        ("cut", ["compare-search", broken, cut], 3),
        ("early", ["compare-search", early, broken], 3),
        ("masked", ["compare-search", *masked], 0),
        ("lost", ["compare-search", *lost], 3),
    )
    sarif = {
        "run": "report.sarif",
        "report": "report.sarif",
        "compare": "report.sarif",
        "explore": "explore.sarif",
        "compare-search": "changes.sarif",
    }
    junit = {
        "report.sarif": "junit.xml",
        "explore.sarif": "junit.xml",
        "changes.sarif": "changes.xml",
    }
    seen = set()
    for label_, args, expected in cases:
        log = sarif[args[0]]
        written = []
        for name, cli in THREE:
            output = OUT / "sarif" / name / label_
            invoke(cli, *args, "--out", output, "--sarif", expected=expected)
            written.append((output / log).read_bytes())
        assert written[0] == written[1] == written[2], label_
        document = json.loads(written[0])
        assert document["$schema"] == "https://json.schemastore.org/sarif-2.1.0.json"
        rules = [r["id"] for r in document["runs"][0]["tool"]["driver"]["rules"]]
        uri = Path(args[-1]).as_posix()
        levels = {"error": 0, "warning": 0, "note": 0}
        for result in document["runs"][0]["results"]:
            assert rules[result["ruleIndex"]] == result["ruleId"], (label_, result)
            location = result["locations"][0]["physicalLocation"]
            assert location == {
                "artifactLocation": {"uri": uri},
                "region": {"startLine": 1},
            }, (label_, location)
            levels[result["level"]] += 1
            seen.add(result["ruleId"])
        suite = ET.parse(OUT / "sarif" / "python" / label_ / junit[log]).getroot()
        unresolved = len(suite.findall("testcase/skipped[@message='unresolved']"))
        assert levels == {
            "error": len(suite.findall("testcase/failure")),
            "warning": len(suite.findall("testcase/error")) + unresolved,
            "note": len(suite.findall("testcase/skipped")) - unresolved,
        }, (label_, levels)
        # The flag is the only way in: the same command without it removes the log.
        invoke(PY, *args, "--out", OUT / "sarif" / "python" / label_, expected=expected)
        assert not (OUT / "sarif" / "python" / label_ / log).exists(), label_
    assert seen == set(rules), sorted(seen)
    print(
        f"SARIF: the three CLIs write the same log for {len(cases)} commands, each "
        f"result at the given path, {len(seen)} of {len(rules)} rules raised, with "
        "the levels the JUnit files count"
    )


def verify_migrate():
    """The exit test of #96's migrate slice (ADR 0083). Every shipped
    definition of an earlier contract, v1alpha1, v1 or a v2 plan of one case,
    migrates, and the three CLIs run the migrated definition with the verdict
    the original gives for the broken and the fixed variant: no shipped
    definition changes its verdict, so no line has to name one. A mixed folder
    of the four contracts migrates to the same bytes and lines through the
    three CLIs, after which --check finds nothing to do; each migrated
    definition's broken variant exits 1 with one SARIF error and its fixed
    variant exits 0 with none. The negative control is outage-v1.json, which
    passes the broken host in v1: sampled independently, as outage.json is, its
    verdict would change with no line to name it, which the comparison here
    refuses."""
    root = OUT / "migrate"
    shutil.rmtree(root, ignore_errors=True)
    earlier = ("perturb.dev/v1alpha1", "perturb.dev/v1")
    sources = [
        path
        for path in sorted(Path("experiments").rglob("*.json"))
        if (doc := json.loads(path.read_bytes()))["apiVersion"] in earlier
        or (doc["apiVersion"] == "perturb.dev/v2" and "case" in doc)
    ]
    verdicts = {}
    for path in sources:
        stem = "-".join(path.with_suffix("").parts[1:])
        migrated = root / "shipped" / f"{stem}.json"
        lines = invoke(PY, "migrate", path, "--out", migrated)
        plan = json.loads(path.read_bytes())["apiVersion"] == "perturb.dev/v2"
        for variant in ("broken", "fixed"):
            before = subprocess.run(
                [*PY, *(("semantic", "run") if plan else ("run",)), path]
                + [
                    "--variant",
                    variant,
                    "--out",
                    root / "before" / f"{stem}-{variant}",
                ],
                capture_output=True,
                timeout=60,
            ).returncode
            assert before in VERDICT, (path, variant, before)
            for name, cli in THREE:
                output = root / name / f"{stem}-{variant}"
                invoke(
                    cli,
                    "run",
                    migrated,
                    "--variant",
                    variant,
                    "--out",
                    output,
                    expected=before,
                )
            verdicts[(stem, variant)] = before
    assert len(sources) >= 19 and set(verdicts.values()) >= {0, 1, 3}, verdicts
    # The negative control: a migration that sampled outage-v1.json's trials
    # independently, with outage.json's tolerance, would change its verdict.
    forged = json.loads((root / "shipped" / "outage-outage-v1.json").read_bytes())
    forged.update(sampling="independent", tolerance=500)
    (root / "forged.json").write_text(json.dumps(forged), encoding="utf-8")
    for variant in ("broken", "fixed"):
        assert verdicts[("outage-outage-v1", variant)] == 0
        changed = subprocess.run(
            [
                *PY,
                "run",
                root / "forged.json",
                "--variant",
                variant,
                "--out",
                root / f"forged-{variant}",
            ],
            capture_output=True,
            timeout=60,
        )
        assert changed.returncode in (1, 3), changed
    mixed = Path("conformance/migrate")
    assert {json.loads(p.read_bytes())["apiVersion"] for p in mixed.glob("*.json")} == {
        *earlier,
        "perturb.dev/v2",
        "perturb.dev/v3alpha1",
    }
    printed, written = [], []
    for name, cli in THREE:
        folder = root / "mixed" / name
        lines = invoke(cli, "migrate", mixed, "--out", folder)
        printed.append([line.replace(str(folder), "OUT") for line in lines])
        written.append({p.name: p.read_bytes() for p in sorted(folder.iterdir())})
        invoke(cli, "migrate", mixed, "--check", expected=1)
        invoke(cli, "migrate", folder, "--check", expected=0)
    assert printed[0] == printed[1] == printed[2], printed
    assert written[0] == written[1] == written[2]
    for definition in sorted((root / "mixed" / "python").iterdir()):
        for variant, expected in (("broken", 1), ("fixed", 0)):
            logs = []
            for name, cli in THREE:
                output = root / "sarif" / name / f"{definition.stem}-{variant}"
                invoke(
                    cli,
                    "run",
                    definition,
                    "--variant",
                    variant,
                    "--out",
                    output,
                    "--sarif",
                    expected=expected,
                )
                logs.append((output / "report.sarif").read_bytes())
            assert logs[0] == logs[1] == logs[2], (definition, variant)
            results = json.loads(logs[0])["runs"][0]["results"]
            errors = sum(r["level"] == "error" for r in results)
            assert errors == expected, (definition, variant, results)
    print(
        f"migrate: {len(sources)} shipped definitions of earlier contracts keep "
        f"their verdicts in the three CLIs; {len(written[0])} mixed definitions "
        "migrate to the same bytes, broken with one SARIF error, fixed with none"
    )


def main():
    # A file left by an earlier run would be published as this run's result.
    shutil.rmtree(PASSING, ignore_errors=True)
    Draft202012Validator.check_schema(PLAN)
    Draft202012Validator.check_schema(SCHEMA)
    golden = json.loads(Path("conformance/refund.golden.json").read_bytes())
    for path in sorted(Path("experiments").glob("*.json")):
        plan = json.loads(path.read_bytes())
        Draft202012Validator(PLAN).validate(plan)
        for variant in ("broken", "fixed"):
            rows = compare(path, variant, int(variant == "broken"), THREE)
            assert len(rows) == plan["trials"] * 2
            assert all(r["outcome"] == "Passed" for r in rows[::2])
            for row in rows[1::2]:
                assert row["outcome"] == ("Failed" if variant == "broken" else "Passed")
                assert {e["rule"] for e in row["events"] if e["rule"]} == set(
                    range(1, len(plan["faults"]) + 1)
                )
                if path.stem == "refund":
                    assert [[e["kind"], e["name"]] for e in row["events"]] == golden[
                        variant
                    ]
            print(path.stem, variant, len(rows), "identical rows")
        changes = []
        for name, cli in THREE:
            output = OUT / f"{name}-compare" / path.stem
            invoke(
                cli,
                "compare",
                OUT / "python" / path.stem / "broken/run.json",
                OUT / "dotnet" / path.stem / "fixed/run.json",
                "--out",
                output,
            )
            changes.append(json.loads((output / "comparison.json").read_bytes()))
        assert all(close(changes[0], other) for other in changes[1:]), changes
        same_files(
            *(OUT / f"{name}-compare" / path.stem for name, _ in THREE),
            names=(
                "comparison.json",
                "run.json",
                "stats.json",
                "junit.xml",
                "report.html",
            ),
        )
    reject_impossible_records()
    verify_terminal_rules()
    verify_attempts()
    verify_inflight()
    verify_mixed_statistics()
    verify_pools()
    verify_campaign_plan()
    verify_campaigns()
    verify_campaign_comparison()
    verify_bounds()
    verify_explorations()
    verify_parallel_resume_search()
    verify_search_halt()
    verify_attempt_exploration()
    verify_search_boundary()
    verify_record_bounds()
    verify_search_comparison()
    verify_sarif()
    verify_migrate()
    verify_facts()
    verify_tolerance()
    verify_distill()
    verify_outage()
    verify_budgets()
    verify_reconciled()
    verify_late()
    verify_concurrent()
    verify_delivery()
    verify_parallel()
    verify_domain_order()
    verify_output_claims()
    verify_corpus()
    verify_invalid_inputs()
    verify_manifest()
    verify_canonical_bytes()
    verify_goals()
    verify_registered()
    verify_profiles()
    verify_cli_text()
    verify_semantic_refund()
    verify_semantic_profiles()
    verify_fallbacks()
    source = json.loads(Path("experiments/refund.json").read_bytes())
    for case, data, status in [
        (
            "prewrite",
            {
                "faults": [
                    {"kind": "timeout", "operation": "issue_refund", "invocation": 1}
                ]
            },
            "Passed",
        ),
        ("limit", {"max_calls": 1}, "Aborted"),
        (
            "miss",
            {"faults": [{"kind": "fail", "operation": "lookup", "invocation": 2}]},
            "Not Exercised",
        ),
        (
            "missing",
            {"checks": [{"kind": "max", "metric": "unknown", "limit": 0}]},
            "Inconclusive",
        ),
        (
            "window",
            {
                "faults": [
                    {
                        "kind": "delay",
                        "ms": 1,
                        "operation": "lookup",
                        "start": 1,
                        "end": 1,
                        "chance": 8146,
                    }
                ]
            },
            "Not Exercised",
        ),
        (
            "compound",
            {
                "faults": [
                    {"kind": "response_loss", "operation": "issue_refund"},
                    {"kind": "replace", "operation": "status", "value": "missing"},
                ]
            },
            "Passed",
        ),
    ]:
        path = OUT / f"{case}.json"
        path.write_text(json.dumps({**source, **data}), encoding="utf-8")
        rows = compare(path, "fixed", code(status), THREE)
        assert rows[min(len(rows) - 1, 1)]["outcome"] == status
        if case == "window":
            assert [r["outcome"] for r in rows[1::2]] == [
                "Not Exercised",
                "Not Exercised",
                "Passed",
            ]
        if case in ("prewrite", "compound"):
            assert all(r["metrics"] == {"refunds": 1, "retries": 1} for r in rows[1::2])
        print(case, status)
    published = sorted(PASSING.glob("*.xml"))
    assert published, PASSING
    print(f"JUnit to publish: {len(published)} files of runs that passed")


if __name__ == "__main__":
    main()

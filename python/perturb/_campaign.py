"""Predeclared cohorts. A task and replicate identify the work, not just a draw."""

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from .engine import Assurance, Run, Verdict, _assurance, _evaluable
from .exploration import _exposed
from .model import V3, Experiment, _fields, decode, integer, label
from .reporting import (
    RECORD_LIMIT,
    _host,
    _paired_tables,
    _publish,
    claim,
    read_record,
)

_VERSION = "perturb.dev/campaign/v1alpha1"
_LIMIT = 16 * 1024 * 1024
_REASONS = (
    "absent",
    "duplicated",
    "revision",
    "system",
    "dataset",
    "definition",
    "control",
    "exposure",
    "excluded",
    "task",
)


def _digest(document: dict[str, object]) -> str:
    digest = hashlib.sha256()
    encoder = json.JSONEncoder(
        sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    for chunk in encoder.iterencode(document):
        digest.update(chunk.encode())
    return "sha256:" + digest.hexdigest()


def _definition(design: Experiment) -> str:
    document = design.definition()
    document["hypothesis"] = "redacted"
    del document["seed"], document["trials"]
    return _digest(document)


def _alias(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value
    ):
        raise ValueError("Use a short ASCII alias, not a payload")
    return value


class _Cell(NamedTuple):
    task: str
    replicate: int
    seed: int
    trial: int


@dataclass(frozen=True)
class _Campaign:
    manifest: dict[str, str]
    definition: str
    tolerance: int
    confidence: int
    cells: dict[_Cell, None]


def _parse(document: object) -> _Campaign:
    plan = _fields(
        document,
        "apiVersion name definition system dataset sampling tolerance confidence "
        "stopping exclusions cells",
    )
    if (
        plan["apiVersion"] != _VERSION
        or plan["sampling"] != "independent"
        or plan["stopping"] != "fixed"
        or plan["exclusions"] != "none"
    ):
        raise ValueError("Declare fixed independent sampling without exclusions")
    digest = plan["definition"]
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Expected a SHA-256 definition digest")
    system = _fields(plan["system"], "id revision")
    dataset = _fields(plan["dataset"], "id version")
    dataset_id = _alias(dataset["id"])
    dataset_version = _alias(dataset["version"])
    if len(dataset_id) > 63 or len(dataset_version) > 63:
        raise ValueError("Dataset aliases must fit the manifest value limit")
    manifest = {
        "campaign": label(plan["name"]),
        "system": _alias(system["id"]),
        "revision": _alias(system["revision"]),
        "dataset": dataset_id + "@" + dataset_version,
    }
    raw = plan["cells"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 100000:
        raise ValueError("Declare 1 to 100000 campaign cells")
    cells: dict[_Cell, None] = {}
    identities: set[tuple[str, int, int]] = set()
    for item in raw:
        fields = _fields(item, "task replicate seed trial")
        cell = _Cell(
            _alias(fields["task"]),
            integer(fields["replicate"], 1, 1000),
            integer(fields["seed"], 0, 1000000),
            integer(fields["trial"], 1, 100),
        )
        identity = (cell.task, cell.replicate, cell.trial)
        if identity in identities:
            raise ValueError("Duplicated campaign cell")
        identities.add(identity)
        cells[cell] = None
    return _Campaign(
        manifest,
        digest,
        integer(plan["tolerance"], 10, 9999),
        integer(plan["confidence"], 5000, 9999),
        cells,
    )


def plan_campaign(
    design: Experiment,
    tasks: Sequence[str],
    replicates: int,
    system: str,
    revision: str,
    dataset: str,
    version: str,
    path: Path,
) -> None:
    integer(replicates, 1, 1000)
    if len(set(tasks)) != len(tasks):
        raise ValueError("Campaign tasks must be unique")
    if len(tasks) * replicates * design.trials > 100000:
        raise ValueError("Declare at most 100000 cells")
    plan: dict[str, object] = {
        "apiVersion": _VERSION,
        "name": design.name,
        "definition": _definition(design),
        "system": {"id": system, "revision": revision},
        "dataset": {"id": dataset, "version": version},
        "sampling": design.sampling,
        "tolerance": design.tolerance,
        "confidence": design.confidence,
        "stopping": "fixed",
        "exclusions": "none",
        "cells": [
            _Cell(
                task, replicate, design.seed + index * replicates + replicate - 1, trial
            )._asdict()
            for index, task in enumerate(tasks)
            for replicate in range(1, replicates + 1)
            for trial in range(1, design.trials + 1)
        ],
    }
    _parse(plan)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(plan, stream, separators=(",", ":"))


def _binding(plan: _Campaign, run: Run) -> set[str]:
    reasons = {
        "task" if key == "campaign" else key
        for key, value in plan.manifest.items()
        if run.manifest.get(key) != value
    }
    if (
        _definition(run.design) != plan.definition
        or run.name != plan.manifest["campaign"]
        or run.design.sampling != "independent"
        or run.design.tolerance != plan.tolerance
        or run.design.confidence != plan.confidence
    ):
        reasons.add("definition")
    if "excluded" in run.manifest or "exclusion" in run.manifest:
        reasons.add("excluded")
    return reasons


def _file_digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _claim(directory: Path, plan: Path, records: Sequence[Path]) -> None:
    claim(directory, "campaign")
    output = directory / "campaign.json"
    if not output.exists():
        return
    size = output.stat().st_size
    digest = None
    for source in (plan, *records):
        if not output.samefile(source):
            # File identities are not portable. Protect byte-identical copies
            # too, streaming only files of a matching, admissible length.
            if size > RECORD_LIMIT or source.stat().st_size != size:
                continue
            if digest is None:
                digest = _file_digest(output)
            if digest != _file_digest(source):
                continue
        raise ValueError("Write campaign.json to a folder where it replaces no input")


def verify_campaign(
    path: Path, records: Sequence[Path], directory: Path
) -> tuple[Assurance, list[str]]:
    _claim(directory, path, records)
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError("Use a plan up to 16 MiB")
    # The outer plan, system, dataset and cells contain no free text. Bound
    # container and separator counts before allocating the decoded object.
    if data.count(b"{") > 100003 or data.count(b"[") > 1 or data.count(b",") > 400012:
        raise ValueError("Campaign plan has too many entries")
    document = decode(data.decode("utf-8"))
    plan = _parse(document)
    reasons: set[str] = set()
    observed: dict[_Cell, str] = {}
    evaluated: set[_Cell] = set()
    first = None
    mixed = False
    violation = False
    residues: set[int] = set()
    receipts: set[str] = set()
    for record in records:
        run = read_record(record)
        if run.api_version != V3:
            raise ValueError(f"Campaigns require {V3} records")
        # Even a stopped control or an unplanned task can be supplied twice
        # without producing a single matching treatment key.
        digest = _digest(run.document())
        if digest in receipts:
            reasons.add("duplicated")
        receipts.add(digest)
        residues.add(run.design.seed % 10000)
        binding = _binding(plan, run)
        reasons.update(binding)
        host = _host(run)
        for key in (*plan.manifest, "task", "replicate", "excluded", "exclusion"):
            host.pop(key, None)
        identity = run.variant, run.registered, host
        if first is None:
            first = identity
        elif first != identity:
            reasons.add("system")
            mixed = True
        task = run.manifest.get("task", "")
        replicate = run.manifest.get("replicate", "")
        number = int(replicate) if re.fullmatch(r"[1-9][0-9]{0,3}", replicate) else 0
        for row in run.results:
            violation |= row.outcome == "Failed"
            stopped = row.outcome in ("Aborted", "Infrastructure Error")
            if stopped:
                reasons.add("excluded")
            cell = _Cell(task, number, run.design.seed, row.trial)
            if cell not in plan.cells:
                reasons.add("task")
            if row.arm == "control":
                if row.outcome != "Passed":
                    reasons.add("control")
                continue
            eligible = not binding
            if not _evaluable(row, run):
                eligible = False
                reasons.add(
                    "exposure"
                    if not stopped and not _exposed((row,), len(run.design.faults))
                    else "excluded"
                )
            if cell not in plan.cells:
                continue
            if cell in observed:
                observed[cell] = "duplicated"
                reasons.add("duplicated")
                evaluated.discard(cell)
            else:
                observed[cell] = row.outcome
                if eligible:
                    evaluated.add(cell)
    if mixed:
        evaluated.clear()
    if len(observed) != len(plan.cells):
        reasons.add("absent")
    failed = sum(observed[cell] == "Failed" for cell in evaluated)
    assurance = _assurance(
        plan.tolerance,
        plan.confidence,
        len(plan.cells),
        len(evaluated),
        failed,
        None,
        "violation" if violation else "incomplete" if reasons else "passed",
        repeated=len(residues) < len(records),
    )
    ordered = [r for r in _REASONS if r in reasons]
    if assurance["reason"] and not ordered:
        ordered.append(assurance["reason"])
    result = {
        "apiVersion": "perturb.dev/campaign-result/v1alpha1",
        "name": plan.manifest["campaign"],
        "plan": _digest(document),
        "cells": [
            {
                **cell._asdict(),
                "outcome": observed.get(cell, "absent"),
                "evaluated": cell in evaluated,
            }
            for cell in plan.cells
        ],
        "counts": {
            "planned": len(plan.cells),
            "evaluated": len(evaluated),
            "failed": failed,
        },
        "assurance": assurance,
        "verdict": assurance["verdict"],
        "reasons": ordered,
    }
    _claim(directory, path, records)
    directory.mkdir(parents=True, exist_ok=True)
    _publish(directory, {"campaign.json": json.dumps(result, separators=(",", ":"))})
    return assurance, ordered


def _campaign_result(
    path: Path,
) -> tuple[str, str, str, dict[object, bool], set[object], int]:
    with path.open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError("Use a campaign result up to 16 MiB")
    document = decode(data.decode("utf-8"))
    result = _fields(
        document, "apiVersion name plan cells counts assurance verdict reasons"
    )
    if (
        result["apiVersion"] != "perturb.dev/campaign-result/v1alpha1"
        or not isinstance(result["plan"], str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", result["plan"])
        or result["verdict"] not in ("passed", "violation", "incomplete")
    ):
        raise ValueError("Expected a verified campaign result")
    name = label(result["name"])
    plan_digest = result["plan"]
    verdict: Verdict = result["verdict"]
    cells = result["cells"]
    if not isinstance(cells, list) or not 1 <= len(cells) <= 100000:
        raise ValueError("Campaign result must contain 1 to 100000 cells")
    table: dict[object, bool] = {}
    keys: set[object] = set()
    evaluated = failed = 0
    for item in cells:
        fields = _fields(item, "task replicate seed trial outcome evaluated")
        task = _alias(fields["task"])
        replicate = integer(fields["replicate"], 1, 1000)
        integer(fields["seed"], 0, 1000000)
        trial = integer(fields["trial"], 1, 100)
        outcome = fields["outcome"]
        if not isinstance(outcome, str) or outcome not in (
            "Passed",
            "Failed",
            "Aborted",
            "Infrastructure Error",
            "Not Exercised",
            "Inconclusive",
            "absent",
            "duplicated",
        ):
            raise ValueError("Invalid campaign cell outcome")
        eligible = fields["evaluated"]
        if not isinstance(eligible, bool) or (
            eligible and outcome not in ("Passed", "Failed")
        ):
            raise ValueError("Invalid campaign cell evaluability")
        key = (task, replicate, trial)
        if key in keys:
            raise ValueError("Duplicate campaign comparison cell")
        keys.add(key)
        if eligible:
            table[key] = outcome == "Failed"
            evaluated += 1
            failed += outcome == "Failed"
    counts = _fields(result["counts"], "planned evaluated failed")
    if (
        integer(counts["planned"], 1, 100000) != len(cells)
        or integer(counts["evaluated"], 0, 100000) != evaluated
        or integer(counts["failed"], 0, 100000) != failed
    ):
        raise ValueError("Campaign result counts do not match its cells")
    assurance = result["assurance"]
    if not isinstance(assurance, dict) or assurance.keys() != {
        "bound",
        "confidence",
        "evaluated",
        "failed",
        "required",
        "verdict",
        "reason",
    }:
        raise ValueError("Invalid campaign assurance")
    reasons = result["reasons"]
    allowed_reasons = {
        *_REASONS,
        "failure",
        "attrition",
        "repeated_seed",
        "too_few",
    }
    if (
        not isinstance(reasons, list)
        or len(reasons) > 32
        or any(
            not isinstance(reason, str) or reason not in allowed_reasons
            for reason in reasons
        )
        or len(set(reasons)) != len(reasons)
    ):
        raise ValueError("Invalid campaign reasons")
    expected_assurance = _assurance(
        integer(assurance["bound"], 10, 9999),
        integer(assurance["confidence"], 5000, 9999),
        len(cells),
        evaluated,
        failed,
        None,
        "passed" if assurance["reason"] in ("too_few", "repeated_seed") else verdict,
        repeated="repeated_seed" in reasons,
    )
    if assurance != expected_assurance:
        raise ValueError("Campaign assurance does not match its cells")
    return name, plan_digest, verdict, table, keys, len(cells)


def compare_campaign(
    before: Path, after: Path, directory: Path
) -> tuple[dict[str, object], str, str]:
    claim(directory, "comparison")
    destination = directory / "comparison.json"
    if destination.exists() and any(
        destination.samefile(source) for source in (before, after)
    ):
        raise ValueError("comparison.json would replace a campaign input")
    (
        first_name,
        first_plan,
        first_verdict,
        left,
        first_keys,
        first_planned,
    ) = _campaign_result(before)
    (
        second_name,
        second_plan,
        second_verdict,
        right,
        second_keys,
        second_planned,
    ) = _campaign_result(after)
    if first_name != second_name:
        raise ValueError("Compare campaign results with the same name")
    if first_keys != second_keys:
        raise ValueError(
            "Campaign results must contain the same task, replicate and trial cells"
        )
    paired = _paired_tables(
        left,
        right,
        "newcombe",
        len(left) < first_planned or len(right) < second_planned,
    )
    result: dict[str, object] = {
        "apiVersion": "perturb.dev/campaign-comparison/v1alpha1",
        "name": first_name,
        "before": {"plan": first_plan, "verdict": first_verdict},
        "after": {"plan": second_plan, "verdict": second_verdict},
        "paired": paired,
    }
    directory.mkdir(parents=True, exist_ok=True)
    _publish(directory, {"comparison.json": json.dumps(result, indent=2)})
    return result, str(paired["verdict"]), second_verdict

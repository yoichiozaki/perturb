"""Bounded record reader and offline output formats."""

from __future__ import annotations

import json
import os
import re
from importlib.resources import files
from math import sqrt
from pathlib import Path
from typing import Literal, TypedDict
from xml.etree import ElementTree as ET

from .engine import Event, Run, Trial, _Schedule, evaluate
from .model import (
    LEGACY,
    VERSION,
    Experiment,
    Outcome,
    _fields,
    _items,
    decode,
    integer,
    label,
    text,
)

_STATUS: tuple[Outcome, ...] = (
    "Passed",
    "Failed",
    "Aborted",
    "Infrastructure Error",
    "Not Exercised",
    "Inconclusive",
)


def _verify(row: Trial, plan: Experiment, legacy: bool = False) -> None:
    schedule = _Schedule(plan, row.trial, row.arm == "treatment")
    call = None
    last_commit = None
    pending: list[int] = []
    loss = None
    # The engine records a selected response_loss right after the commit it follows.
    owed_loss = False
    for event in row.events:
        if owed_loss and not (
            event.kind == "inject"
            and 1 <= event.rule <= len(plan.faults)
            and plan.faults[event.rule - 1].kind == "response_loss"
        ):
            raise ValueError("A selected response_loss must follow its commit")
        if event.kind == "note":
            pass
        elif event.kind == "mark":
            schedule.marks.add(event.name)
        elif event.kind == "call":
            if pending:
                raise ValueError("Selected injection missing after its call")
            if schedule.calls >= plan.max_calls or event.seq > 2029:
                raise ValueError("Recorded call exceeds the arm budget")
            call = event
            rules = schedule.enter(event.name, event.agent)
            pending = [i for i, f in rules if f.kind != "response_loss"]
            loss = next((i for i, f in rules if f.kind == "response_loss"), None)
        elif event.kind == "commit":
            if (
                pending
                or not call
                or call.name != event.name
                or call.agent != event.agent
            ):
                raise ValueError("Commit must match a call")
            call = None
            owed_loss = loss is not None
        elif event.kind == "inject":
            index = integer(event.rule, 1, len(plan.faults)) - 1
            fault = plan.faults[index]
            if fault.kind == "response_loss":
                source = last_commit
                expected_rule = loss
            else:
                source = call
                expected_rule = pending.pop(0) if pending else None
            if (
                not source
                or expected_rule != index
                or source.agent != event.agent
                or fault.kind != event.name
            ):
                raise ValueError("Injection does not match schedule or phase")
            schedule.hits[index] += 1
            if fault.kind == "response_loss":
                owed_loss, loss = False, None
            if fault.kind in ("fail", "timeout", "replace"):
                call = None
        last_commit = event if event.kind == "commit" else None
    incomplete = {
        ("aborted",): "Aborted",
        ("deadline",): "Aborted",
        ("infrastructure",): "Infrastructure Error",
        ("unhandled",): "Failed",
    }
    if row.issues in incomplete:
        if row.outcome != incomplete[row.issues] or row.metrics:
            raise ValueError("Invalid incomplete result")
        return
    if pending or owed_loss:
        raise ValueError("A completed arm cannot end before its selected injections")
    _, expected = evaluate(
        plan, row.events, row.metrics, treatment=row.arm == "treatment"
    )
    declared = []
    for issue in row.issues:
        kind, _, suffix = issue.partition("-")
        if kind not in ("miss", "check", "missing"):
            raise ValueError("Unrecognized issue")
        count = len(plan.faults) if kind == "miss" else len(plan.checks)
        number = int(suffix)
        # 0.1.0 numbered unnamed evaluators after the checks; only legacy records may refer past them.
        if number > count and (kind == "miss" or not legacy):
            raise ValueError(f"Issue {issue} refers to no declared rule or check")
        # Evaluator verdicts are attested by the host that ran them.
        if kind == "miss" or (
            number <= count and plan.checks[number - 1].kind != "evaluator"
        ):
            declared.append(issue)
    status = (
        "Failed"
        if any(i.startswith("check-") for i in row.issues)
        else "Inconclusive"
        if any(i.startswith("missing-") for i in row.issues)
        else "Not Exercised"
        if row.issues
        else "Passed"
    )
    if tuple(declared) != expected or status != row.outcome:
        raise ValueError("Verdict does not match recorded checks and injections")


def _within_structure(data: bytes) -> None:
    """Reject input with more JSON containers or values than any valid record has,
    before decoding: a small file of empty objects would otherwise cost GBs."""
    rows, events = 200, 2048
    objects = 64 + rows * (events + 2)
    arrays = 64 + rows * 2
    values = 8192 + rows * (events * 5 + 128)
    if (
        data.count(b"{") > objects
        or data.count(b"[") > arrays
        or data.count(b",") > values
    ):
        raise ValueError("Record has more entries than a valid record can have")


def read_record(path: Path) -> Run:
    with path.open("rb") as stream:
        data = stream.read(96 * 1024 * 1024 + 1)
    if len(data) > 96 * 1024 * 1024:
        raise ValueError("Record too large")
    _within_structure(data)
    document = decode(data.decode())
    version = document.get("apiVersion")
    if version not in (VERSION, LEGACY):
        raise ValueError("Unsupported record version")
    legacy = version == LEGACY
    # 1.0.0 wrote v1 records without the derived verdict; 1.1 always writes it.
    obj = _fields(
        document,
        "apiVersion name target variant results design"
        + ("" if legacy else " manifest"),
        "" if legacy else "verdict",
    )
    design = _fields(
        obj["design"],
        "apiVersion name target hypothesis seed trials faults checks max_calls"
        + ("" if legacy else " deadline_ms"),
    )
    kinds = frozenset(
        label(f.get("kind"))
        for f in _items(design["faults"], 16)
        if isinstance(f, dict)
    )
    plan = Experiment.parse(design, custom=kinds)
    if plan.definition(version) != design or (
        plan.name,
        plan.target,
        plan.hypothesis,
    ) != (
        obj["name"],
        obj["target"],
        "redacted",
    ):
        raise ValueError("Record and design must match")
    provenance: dict[str, str] = {}
    if not legacy:
        entries = obj["manifest"]
        if not isinstance(entries, dict) or len(entries) > 40:
            raise ValueError("Invalid manifest")
        provenance = {label(k): text(v, 128) for k, v in entries.items()}
    rows: list[Trial] = []
    arm: Literal["control", "treatment"] = "control"
    number = 1
    for raw in _items(obj["results"], 200):
        row = _fields(raw, "trial arm outcome issues metrics events")
        if (
            integer(row["trial"], 1, 100) != number
            or row["arm"] != arm
            or (rows and rows[-1].outcome in ("Aborted", "Infrastructure Error"))
        ):
            raise ValueError("Invalid pair order")
        events: list[Event] = []
        trace = row["events"]
        if not isinstance(trace, list) or len(trace) > 2048:
            raise ValueError("Invalid trace length")
        for seq, raw_event in enumerate(trace, 1):
            event = _fields(raw_event, "seq kind name agent rule")
            kind = label(event["kind"])
            if (
                kind not in ("call", "commit", "mark", "inject", "note")
                or (kind == "note" and legacy)
                or integer(event["seq"], 1, 2048) != seq
            ):
                raise ValueError("Invalid event sequence")
            rule = (
                integer(event["rule"], 1, 16)
                if kind == "inject"
                else integer(event["rule"], 0, 0)
            )
            if rule and arm == "control":
                raise ValueError("Control cannot contain injections")
            events.append(
                Event(seq, kind, label(event["name"]), label(event["agent"]), rule)
            )
        status, issues, metrics = row["outcome"], row["issues"], row["metrics"]
        if (
            not isinstance(status, str)
            or status not in _STATUS
            or not isinstance(metrics, dict)
            or not isinstance(issues, list)
            or any(
                not isinstance(i, str)
                or not re.fullmatch(
                    r"(?:check|missing|miss)-[1-9][0-9]*|unhandled|aborted|deadline|infrastructure",
                    i,
                )
                for i in issues
            )
            or bool(issues) == (status == "Passed")
        ):
            raise ValueError("Invalid verdict or evidence")
        if (
            status == "Passed"
            and arm == "treatment"
            and not any(e.rule for e in events)
        ):
            raise ValueError("A passing treatment needs injection evidence")
        rows.append(
            Trial(
                number,
                arm,
                next(k for k in _STATUS if k == status),
                tuple(issues),
                {label(k): integer(v, 0, 1000000) for k, v in metrics.items()},
                tuple(events),
            )
        )
        _verify(rows[-1], plan, legacy)
        if arm == "control" and status == "Passed":
            arm = "treatment"
        else:
            number += 1
            arm = "control"
    if arm == "treatment":
        raise ValueError("Missing treatment")
    if rows[-1].trial > plan.trials or (
        rows[-1].trial != plan.trials
        and rows[-1].outcome not in ("Infrastructure Error", "Aborted")
    ):
        raise ValueError("Incomplete run: expected all planned trials")
    record = Run(
        label(obj["name"]),
        label(obj["target"]),
        label(obj["variant"]),
        tuple(rows),
        plan,
        provenance,
        version,
    )
    if "verdict" in obj and obj["verdict"] != record.verdict:
        raise ValueError("The recorded verdict does not match the evidence")
    return record


_Z95 = 1.959963984540054


def _wilson(failures: int, n: int) -> tuple[float, float]:
    p = failures / n
    half = _Z95 * sqrt(p * (1 - p) / n + _Z95 * _Z95 / (4 * n * n))
    center, divisor = p + _Z95 * _Z95 / (2 * n), 1 + _Z95 * _Z95 / n
    return (
        0.0 if failures == 0 else (center - half) / divisor,
        1.0 if failures == n else (center + half) / divisor,
    )


class Statistics(TypedDict):
    planned: int
    treated: int
    suppressed: int
    evaluated: int
    failed: int
    excluded: int
    distinct: int
    failure_rate: float | None
    wilson95: list[float] | None


def statistics(run: Run) -> Statistics:
    """Treatment counts and the failure rate among evaluable treatments.

    ``suppressed`` counts planned treatments that never ran, because their control
    did not pass or the run stopped. ``excluded`` counts treatments that ran but
    cannot be evaluated. The Wilson interval assumes independent trials.
    """
    rows = [r for r in run.results if r.arm == "treatment"]
    complete = [
        r
        for r in rows
        if r.outcome in ("Passed", "Failed")
        and any(e.rule for e in r.events)
        and all(i.startswith("check-") for i in r.issues)
    ]
    n = len(complete)
    failures = sum(r.outcome == "Failed" for r in complete)
    distinct = len(
        {(r.events, tuple(sorted(r.metrics.items())), r.issues) for r in complete}
    )
    return {
        "planned": run.design.trials,
        "treated": len(rows),
        "suppressed": run.design.trials - len(rows),
        "evaluated": n,
        "failed": failures,
        "excluded": len(rows) - n,
        "distinct": distinct,
        "failure_rate": failures / n if n else None,
        "wilson95": list(_wilson(failures, n)) if distinct > 1 else None,
    }


def comparison(before: Run, after: Run) -> dict[str, object]:
    """Treatment failure-rate change with a Newcombe hybrid score interval.

    Both runs must come from the same executable design. The interval assumes
    independent trials. ``warnings`` flags evidence that the rates alone hide: a
    run that stopped early, or planned treatments that were never evaluated. A
    safety failure in ``after`` still fails the gate.
    """
    if before.design != after.design:
        raise ValueError(
            "Compare records made with the same executable experiment definition"
        )
    b, a = statistics(before), statistics(after)
    warnings = []
    if any(
        r.outcome in ("Aborted", "Infrastructure Error")
        for r in (*before.results, *after.results)
    ):
        warnings.append("stopped_early")
    if b["evaluated"] < b["planned"] or a["evaluated"] < a["planned"]:
        warnings.append("attrition")
    result: dict[str, object] = {
        "before": b,
        "after": a,
        "difference": None,
        "newcombe95": None,
        "verdict": "insufficient",
        "method": None,
        "warnings": warnings,
    }
    n0, k0 = b["evaluated"], b["failed"]
    n1, k1 = a["evaluated"], a["failed"]
    if not n0 or not n1:
        return result
    p0, p1 = k0 / n0, k1 / n1
    diff = p1 - p0
    result["difference"] = diff
    if b["distinct"] <= 1 and a["distinct"] <= 1:
        result["method"] = "exact"
        result["verdict"] = (
            "regressed" if diff > 0 else "improved" if diff < 0 else "unchanged"
        )
        return result
    l0, u0 = _wilson(k0, n0)
    l1, u1 = _wilson(k1, n1)
    low = diff - sqrt((p1 - l1) ** 2 + (u0 - p0) ** 2)
    high = diff + sqrt((u1 - p1) ** 2 + (p0 - l0) ** 2)
    result["method"] = "newcombe"
    result["newcombe95"] = [low, high]
    result["verdict"] = (
        "regressed" if low > 0 else "improved" if high < 0 else "no_detectable_change"
    )
    return result


def explain(row: Trial, design: Experiment) -> str:
    """One line per non-passing arm: the outcome and what each issue means."""
    parts = [f"trial {row.trial} {row.arm}: {row.outcome}"]
    for issue in row.issues:
        kind, _, suffix = issue.partition("-")
        if kind in ("check", "missing") and int(suffix) > len(design.checks):
            parts.append(f"{issue} (an unnamed 0.1.0 evaluator)")
        elif kind in ("check", "missing"):
            c = design.checks[int(suffix) - 1]
            if c.kind in ("max", "min"):
                seen = row.metrics.get(str(c.metric))
                rule = f"{c.kind} {c.metric} {c.limit}"
                detail = f"{rule}, observed {seen}" if seen is not None else rule
            elif c.kind == "evaluator":
                detail = f"evaluator {c.name}"
            elif c.kind == "require":
                detail = f"require {c.event}"
            elif c.kind == "before":
                detail = f"{c.prior} before {c.event}"
            else:
                detail = f"{c.then} within {c.steps} steps of {c.event}"
            parts.append(f"{issue} ({detail})")
        elif kind == "miss":
            f = design.faults[int(suffix) - 1]
            parts.append(f"{issue} ({f.kind} on {f.operation} never fired)")
        else:
            parts.append(issue)
    return " ".join(parts)


def exit_code(run: Run) -> int:
    """0 passed, 1 a check was violated, 3 evidence is incomplete (2 is bad input)."""
    return {"passed": 0, "violation": 1, "incomplete": 3}[run.verdict]


def _publish(directory: Path, outputs: dict[str, str]) -> None:
    """Replace each output file whole, and remove a comparison this set lacks,
    so a reused folder never mixes evidence from two invocations."""
    staged = []
    for name, content in outputs.items():
        temporary = directory / f".{name}.{os.getpid()}.tmp"
        temporary.write_text(content, encoding="utf-8")
        staged.append((temporary, directory / name))
    if "comparison.json" not in outputs:
        (directory / "comparison.json").unlink(missing_ok=True)
    for temporary, final in staged:
        os.replace(temporary, final)


def report(after: Run, directory: Path, before: Run | None = None) -> None:
    """Write report.html, junit.xml, run.json, stats.json and, with ``before``,
    comparison.json. Each file is replaced whole; a stale comparison is removed."""
    change = comparison(before, after) if before else None
    directory.mkdir(parents=True, exist_ok=True)
    template = files("perturb").joinpath("report.html").read_text(encoding="utf-8")
    document = after.document()
    embedded = json.dumps(
        {
            "before": before.document() if before else None,
            "after": document,
            "comparison": change,
        }
    ).replace("<", r"\u003c")
    if template.count("__PERTURB_DATA__") != 1:
        raise ValueError("Report template is incomplete; reinstall Perturb")
    outputs = {"report.html": template.replace("__PERTURB_DATA__", embedded)}
    suite = ET.Element(
        "testsuite",
        name=after.name,
        tests=str(len(after.results)),
        failures=str(sum(r.outcome == "Failed" for r in after.results)),
        errors=str(sum(r.outcome not in ("Passed", "Failed") for r in after.results)),
    )
    for row in after.results:
        case = ET.SubElement(
            suite, "testcase", classname=after.target, name=f"{row.trial}-{row.arm}"
        )
        if row.outcome != "Passed":
            # A violation is a failure; missing evidence or a stopped arm is an error.
            tag = "failure" if row.outcome == "Failed" else "error"
            ET.SubElement(case, tag, message=row.outcome).text = ", ".join(row.issues)
    outputs["junit.xml"] = "<?xml version='1.0' encoding='utf-8'?>\n" + ET.tostring(
        suite, encoding="unicode"
    )
    outputs["stats.json"] = json.dumps(statistics(after), indent=2)
    if change is not None:
        outputs["comparison.json"] = json.dumps(change, indent=2)
    # The record goes last: it is the evidence the other files are derived from.
    outputs["run.json"] = json.dumps(document, indent=2)
    _publish(directory, outputs)

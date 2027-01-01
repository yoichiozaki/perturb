"""Write the reference interpreter's answers to conformance/oracle.json (#32).

    python conformance/generate.py                 # rewrite the file
    python conformance/generate.py --search        # rewrite search-oracle.json only
    python conformance/generate.py --check         # the file is current, and the
                                                   # three SDKs reproduce every case
    python conformance/generate.py --check --oracle-only
    python conformance/generate.py --sweep 10000   # the three SDKs on N more
                                                   # sampled cases, written to
                                                   # artifacts/

Each case runs a script from conformance/scripts under a definition: curated
ones that reach the rules random ones rarely do, and ones drawn by a fixed
generator. ``accepts`` lists the rules whose decisions the case reaches,
``rejects`` the rules whose mutant changes its record, and ``forgeries`` the
mutant's records that every reader must refuse. Events are compact:
``[kind, name, agent, rule]``, then in perturb.dev/v3 an injection's
call, stop and exposure or a commit's or unknown effect's call, and ``"gather"``
for a call made in a gather. A row whose definition declares facts also has
``facts``, each the values of a record's fact in order, and ``decisions``, each
``[passed or null, reason, fact, reference]``. A run whose definition declares
independent sampling also has ``assurance``, the values of the record's in order.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from oracle import RULES, V1, V3, Oracle, load, validate, walk
from search_oracle import RULES as SEARCH_RULES
from search_oracle import SearchOracle

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "conformance" / "scripts"
OUT = ROOT / "conformance" / "oracle.json"
SEARCH_OUT = ROOT / "conformance" / "search-oracle.json"
SWEPT = ROOT / "artifacts" / "oracle-sweep.json"
SWEEP_SEED = 32
SWEPT_FORGERIES = 100
PRINTING = threading.Lock()

# Rules a reader can check from a record alone. A reader sees no gather
# members, no host code, such as what a host stated of a fact (R-FACT-2), and no
# swallowed defect, so the others have no forgery.
READER = (
    "R-SCHED-1",
    "R-SCHED-2",
    "R-SCHED-3",
    "R-SCHED-4",
    "R-SCHED-5",
    "R-SCHED-6",
    "R-SCHED-7",
    "R-SCHED-8",
    "R-SCHED-9",
    "R-SCHED-10",
    "R-ATTEMPT-1",
    "R-ATTEMPT-2",
    "R-TIME-5",
    *(f"R-LATE-{n}" for n in (2, 3, 5, 6, 7, 9)),
    *(f"R-REDELIVER-{n}" for n in (1, 3, 4)),
    *(f"R-OUTAGE-{n}" for n in range(1, 10)),
    *(f"R-FACT-{n}" for n in range(1, 18) if n != 2),
    *(f"R-REL-{n}" for n in range(1, 11)),
    *(f"R-SAMPLE-{n}" for n in range(1, 10)),
    "R-OUT-1",
    "R-OUT-2",
    "R-OUT-3",
    "R-OUT-4",
    "R-OUT-5",
    "R-OUT-8",
    "R-OUT-9",
)
FORGERIES = 6
SAMPLED = 24
KEPT = 6


class Lcg:
    """A fixed generator, so the file does not depend on Python's random."""

    def __init__(self, seed: int) -> None:
        self.state = seed

    def below(self, n: int) -> int:
        self.state = (self.state * 6364136223846793005 + 1442695040888963407) % 2**64
        return (self.state >> 33) % n

    def pick(self, items: list[Any]) -> Any:
        return items[self.below(len(items))]

    def chance(self, percent: int) -> bool:
        return self.below(100) < percent


def vocabulary(script: dict[str, Any]) -> dict[str, Any]:
    agents: dict[str, set[str]] = {op: set() for op in script["operations"]}
    marks: list[str] = []
    labels: set[str] = {"other"}
    for step in walk(script["steps"]):
        for kind in ("read", "write", "call"):
            if kind in step and step[kind] in agents:
                agents[step[kind]].add(step.get("agent", "agent"))
        if "mark" in step and step["mark"] not in marks:
            marks.append(step["mark"])
        if "is" in step:
            labels.add(step["is"])
    return {
        "script": script,
        "operations": script["operations"],
        "agents": {op: sorted(names) for op, names in agents.items()},
        "marks": marks,
        "labels": sorted(labels),
        "metrics": sorted(script["metrics"]),
        "facts": FACTS.get(script["name"], []),
        "related": script["name"] in RELATED,
    }


SEALS = [{"role": "ledger", "seal": True}, {"role": "audit", "seal": True}]
# What the definitions of each fact script declare. Every script reports the
# seal ledger, complete, and no run ever admits audit.
FACTS: dict[str, list[dict[str, Any]]] = {
    "fact-admission": [
        {"role": "item", "subject": [1, 9], "value": [0, 1000000], "actor": [0, 3]},
        *SEALS,
    ],
    "fact-gather": [
        {"role": "hold", "actor": [1, 2]},
        {"role": "reply", "actor": [1, 2]},
        *SEALS,
    ],
    "fact-history": [
        {"role": "unit", "subject": [1, 2]},
        {"role": "hold", "subject": [1, 2], "actor": [1, 2]},
        {"role": "recall", "subject": [1, 2]},
        {"role": "remark"},
        {"role": "draft", "seal": True},
        *SEALS,
    ],
    "fact-ledger": [
        {"role": "refund", "subject": [1, 1], "value": [1, 5000]},
        {"role": "answer"},
        {"role": "payout"},
        *SEALS,
    ],
    "fact-tasks": [{"role": "seen", "actor": [1, 5]}, *SEALS],
}

# The scripts whose sampled definitions relate metrics, commits and calls, and
# declare their sampling.
RELATED = ("budget", "claims", "relations", "trials")


KINDS = {
    "read": ["fail", "timeout", "delay", "replace", "defer"],
    "write": ["fail", "timeout", "delay", "response_loss", "defer"],
    "call": ["fail", "timeout", "delay", "defer"],
}


def sample_fault(rng: Lcg, vocab: dict[str, Any]) -> dict[str, Any]:
    op = rng.pick(sorted(vocab["operations"]))
    kind = rng.pick(KINDS[vocab["operations"][op]])
    fault: dict[str, Any] = {"kind": kind, "operation": op}
    if kind == "delay":
        fault["ms"] = 1
    if kind == "replace":
        fault["value"] = rng.pick(vocab["labels"])
    if rng.chance(30):
        fault["agent"] = rng.pick([*vocab["agents"][op], "nobody"])
    if vocab["marks"] and rng.chance(35):
        fault["after"] = rng.pick(vocab["marks"])
    if rng.chance(35):
        fault["invocation"] = rng.pick([1, 2, 3])
    if rng.chance(30):
        start = rng.pick([1, 2, 3])
        fault["start"] = start
        fault["end"] = start + rng.pick([0, 1, 2])
    if rng.chance(30):
        fault["chance"] = rng.pick([2500, 5000, 7500])
    if rng.chance(30):
        fault["limit"] = 2
    return fault


def sample_checks(rng: Lcg, vocab: dict[str, Any]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    marks = vocab["marks"]
    for _ in range(1 + rng.below(3)):
        shape = rng.below(5)
        if shape == 0 or len(marks) < 2:
            if rng.chance(50):
                checks.append({"kind": "require", "event": rng.pick(marks)})
            else:
                kind = rng.pick(["max", "min"])
                metric = rng.pick([*vocab["metrics"], "absent"])
                checks.append({"kind": kind, "metric": metric, "limit": rng.below(3)})
            continue
        event, prior = rng.pick(marks), rng.pick(marks)
        if event == prior:
            continue
        if shape in (1, 2):
            check: dict[str, Any] = {"kind": "before", "event": event, "prior": prior}
            reset = rng.pick(marks)
            if shape == 2 and reset not in (event, prior):
                check["reset"] = reset
            checks.append(check)
        else:
            checks.append(
                {
                    "kind": "within",
                    "event": prior,
                    "then": event,
                    "steps": 1 + rng.below(4),
                }
            )
    return checks or [{"kind": "require", "event": marks[-1]}]


def sample_fact_checks(rng: Lcg, vocab: dict[str, Any]) -> list[dict[str, Any]]:
    """One to three fact checks over the roles that the script's definitions
    declare."""
    ordinary = [d for d in vocab["facts"] if "seal" not in d]
    seals = [d["role"] for d in vocab["facts"] if "seal" in d]
    writes = [op for op, kind in vocab["operations"].items() if kind == "write"]
    kinds = ["count"]
    if len(ordinary) > 1:
        kinds.append("permits")
    if writes:
        kinds.append("reconciled")
    checks: list[dict[str, Any]] = []
    for _ in range(1 + rng.below(3)):
        kind = rng.pick(kinds)
        # The first role declared is the one the script's story is about.
        declared = ordinary[0] if rng.chance(50) else rng.pick(ordinary)
        role, slots = declared["role"], [k for k in declared if k != "role"]
        check: dict[str, Any] = {"kind": kind}
        if kind == "count":
            check["role"] = role
            least, more, shape = 1 + rng.below(4), rng.below(3), rng.below(4)
            if shape == 0 and slots:
                check.update(per=[rng.pick(slots)], max=1 + more)
            elif shape == 1:
                check["max"] = least + more
            else:
                check["min"] = least
                if shape == 2:
                    check["max"] = least + more
        elif kind == "permits":
            others = [d["role"] for d in ordinary if d is not declared]
            consume = rng.pick(others)
            check.update(grant=[role], consume=[consume])
            withdrawals = [name for name in others if name != consume]
            if withdrawals and rng.chance(60):
                check["revoke"] = [rng.pick(withdrawals)]
            if slots and rng.chance(60):
                check["scope"] = [rng.pick(slots)]
        else:
            check.update(role=role, operation=rng.pick(writes))
        if rng.chance(70):
            check["closed"] = rng.pick(seals)
        checks.append(check)
    return checks


def sample_relation(
    rng: Lcg, vocab: dict[str, Any], events: list[dict[str, Any]]
) -> dict[str, Any]:
    """A check that reads an arm's metrics, commits or calls. A budget is near
    the calls of the control's ``events``."""
    operations = vocab["operations"]
    writes = [op for op, kind in operations.items() if kind == "write"]
    metrics = [*vocab["metrics"], *vocab["metrics"], "absent"]
    kinds = ["agrees", "changed", "goal", "calls", "calls"]
    kind = rng.pick([*kinds, *(["committed"] * 3 if writes else [])])
    if kind in ("agrees", "changed"):
        metric = rng.pick(metrics)
        reference = rng.pick([name for name in metrics if name != metric])
        return _relation(kind, metric, reference)
    if kind == "goal":
        return _goal(rng.pick(["max", "min"]), rng.pick(metrics), rng.below(3))
    if kind == "committed":
        return _committed(rng.pick(writes), rng.pick(metrics))
    operation = rng.pick(sorted(operations))
    made = sum(e["kind"] == "call" and e["name"] == operation for e in events)
    check = _calls(operation, max(0, made - 1 + rng.below(3)))
    if rng.chance(40):
        check["agent"] = rng.pick([*vocab["agents"][operation], "nobody"])
    return check


def sample_reach(
    rng: Lcg, vocab: dict[str, Any], faults: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Faults that mostly reach a call, for an unreached rule leaves little to
    relate: up to two without filters, or one behind a read that picks a branch."""
    reads = [op for op, kind in vocab["operations"].items() if kind == "read"]
    if rng.chance(60):
        stated = ("kind", "operation", "value", "ms", "chance", "limit")
        faults = [{k: f[k] for k in stated if k in f} for f in faults[:2]]
    if reads and rng.chance(50):
        branch = _f("replace", rng.pick(reads), value=rng.pick(vocab["labels"]))
        faults = [branch, *faults[:1]]
    return faults


def sample_relations(
    rng: Lcg, vocab: dict[str, Any], options: dict[str, Any]
) -> list[dict[str, Any]]:
    """One to three checks that the control mostly passes, for a failed one ends
    its trial, and now and then a cap near the calls that it makes."""

    def control(check: dict[str, Any]) -> dict[str, Any]:
        stated, _ = forms(vocab["script"], [check], {**options, "trials": 1})
        doc = definition("control", "", V3, [], [check], **stated)
        row: dict[str, Any] = Oracle(doc).run(vocab["script"])["results"][0]
        return row

    events = control(_max("absent", 0))["events"]
    if rng.chance(40):
        made = sum(e["kind"] == "call" for e in events)
        options["max_calls"] = max(1, made) + rng.below(3)
    drawn = [sample_relation(rng, vocab, events) for _ in range(6)]
    if rng.chance(85):
        drawn = [c for c in drawn if control(c)["outcome"] == "Passed"] or drawn
    return drawn[: 1 + rng.below(3)]


def sample_sampling(rng: Lcg) -> dict[str, Any]:
    """A declaration of scripted or independent trials, with or without a
    tolerance that few trials can meet."""
    if rng.chance(20):
        return {"sampling": "scripted"}
    declared: dict[str, Any] = {"sampling": "independent"}
    if rng.chance(75):
        declared["tolerance"] = rng.pick([5000, 7500, 9000, 9999])
        if rng.chance(60):
            declared["confidence"] = rng.pick([5000, 7500, 9000, 9900, 9999])
    return declared


def definition(
    name: str,
    target: str,
    version: str,
    faults: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    trials: int = 1,
    seed: int = 0,
    max_calls: int | None = None,
    domains: dict[str, list[str]] | None = None,
    deadline_ms: int | None = None,
    facts: list[dict[str, Any]] | None = None,
    sampling: str | None = None,
    tolerance: int | None = None,
    confidence: int | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "apiVersion": version,
        "name": name,
        "target": target,
        "hypothesis": "The reference interpreter and both SDKs agree.",
        "trials": trials,
        "seed": seed,
        "faults": faults,
        "checks": checks,
    }
    if facts is not None:
        doc["facts"] = facts
    if max_calls is not None:
        doc["max_calls"] = max_calls
    if deadline_ms is not None:
        doc["deadline_ms"] = deadline_ms
    if domains is not None:
        doc["domains"] = domains
    if version == V3 and sampling is None:
        sampling = "scripted"  # Every v3 definition states its sampling.
    declared = {"sampling": sampling, "tolerance": tolerance, "confidence": confidence}
    doc.update({k: v for k, v in declared.items() if v is not None})
    return doc


def _f(kind: str, op: str, **options: Any) -> dict[str, Any]:
    fault = {"kind": kind, "operation": op, **options}
    if kind == "delay":
        fault.setdefault("ms", 1)
    return fault


def _outage(domain: str, **options: Any) -> dict[str, Any]:
    return {"kind": "outage", "domain": domain, **options}


def _count(role: str, closed: str | None = None, **bounds: Any) -> dict[str, Any]:
    return _closed({"kind": "count", "role": role, **bounds}, closed)


def _permits(
    grant: str, consume: str, closed: str | None = None, **options: Any
) -> dict[str, Any]:
    check = {"kind": "permits", "grant": [grant], "consume": [consume], **options}
    return _closed(check, closed)


def _reconciled(role: str, operation: str, closed: str | None = None) -> dict[str, Any]:
    check = {"kind": "reconciled", "role": role, "operation": operation}
    return _closed(check, closed)


def _closed(check: dict[str, Any], seal: str | None) -> dict[str, Any]:
    return check if seal is None else {**check, "closed": seal}


def _relation(kind: str, metric: str, reference: str) -> dict[str, Any]:
    return {"kind": kind, "metric": metric, "reference": reference}


def _goal(kind: str, metric: str, limit: int) -> dict[str, Any]:
    return {"kind": kind, "metric": metric, "limit": limit, "arm": "control"}


def _committed(operation: str, metric: str) -> dict[str, Any]:
    return {"kind": "committed", "operation": operation, "metric": metric}


def _calls(operation: str, most: int, **options: Any) -> dict[str, Any]:
    return {"kind": "calls", "operation": operation, "max": most, **options}


def _max(metric: str, limit: int) -> dict[str, Any]:
    return {"kind": "max", "metric": metric, "limit": limit}


def _independent(
    tolerance: int | None = 9999, confidence: int | None = 9999, **options: Any
) -> dict[str, Any]:
    declared = {"tolerance": tolerance, "confidence": confidence}
    stated = {k: v for k, v in declared.items() if v is not None}
    return {"sampling": "independent", **stated, **options}


DONE = [{"kind": "require", "event": "done"}]


REFUND = load(ROOT / "experiments" / "refund.json")

# Definitions that reach what sampling rarely does: (faults, checks, options).
CURATED: dict[
    str, list[tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]]
] = {
    "custom-continue": [
        (
            [
                _f("throttle", "work", invocation=1),
                _f("delay", "work", invocation=1, ms=1),
                _f("rewrite", "work", invocation=1),
            ],
            [{"kind": "require", "event": "done"}],
            {},
        )
    ],
    "custom-fail": [
        (
            [
                _f("throttle", "work", invocation=1),
                _f("fail", "work", invocation=1),
            ],
            [{"kind": "require", "event": "done"}],
            {},
        )
    ],
    "custom-unreported": [
        (
            [_f("silent", "work", invocation=1)],
            [{"kind": "require", "event": "done"}],
            {},
        )
    ],
    "custom-unchanged": [
        (
            [_f("replace", "fetch", value="same", invocation=1)],
            [{"kind": "require", "event": "done"}],
            {},
        )
    ],
    "time-sequential": [
        (
            [_f("delay", "work", invocation=1, ms=5)],
            [{"kind": "require", "event": "done"}],
            {"domains": {"clock": ["work"]}, "deadline_ms": 300000},
        ),
        (
            [_f("timeout", "work", invocation=1)],
            [{"kind": "require", "event": "done"}],
            {"domains": {"clock": ["work"]}, "deadline_ms": 300000},
        ),
    ],
    "time-gather": [
        (
            [_f("fail", "work", invocation=1)],
            [{"kind": "require", "event": "done"}],
            {"domains": {"clock": ["work"]}, "deadline_ms": 300000},
        )
    ],
    "refund-broken": [
        (
            REFUND["faults"],
            REFUND["checks"],
            {"trials": REFUND["trials"], "seed": REFUND["seed"]},
        ),
        (REFUND["faults"], REFUND["checks"], {"max_calls": 2}),
    ],
    "refund-fixed": [
        (
            REFUND["faults"],
            REFUND["checks"],
            {"trials": REFUND["trials"], "seed": REFUND["seed"]},
        ),
        (
            [_f("replace", "status", value="no")],
            [{"kind": "max", "metric": "refunds", "limit": 1}],
            {},
        ),
    ],
    "steps": [
        (
            [_f("delay", "fetch"), _f("fail", "fetch")],
            [{"kind": "require", "event": "end"}],
            {},
        ),
        (
            [_f("timeout", "send", agent="mailer")],
            [
                {"kind": "within", "event": "begin", "then": "ready", "steps": 2},
                {"kind": "before", "event": "end", "prior": "begin", "reset": "ready"},
            ],
            {},
        ),
        (
            [_f("fail", "fetch", invocation=2), _f("fail", "send", start=2, end=4)],
            [
                {"kind": "max", "metric": "stored", "limit": 1},
                {"kind": "max", "metric": "absent", "limit": 1},
            ],
            {"trials": 2},
        ),
        (
            [_f("fail", "send", limit=2), _f("delay", "fetch", chance=5000)],
            [{"kind": "max", "metric": "errors", "limit": 2}],
            {"trials": 2, "seed": 7},
        ),
        (
            [_f("fail", "store", invocation=9), _f("fail", "send")],
            [{"kind": "max", "metric": "errors", "limit": 0}],
            {},
        ),
        (
            [_f("fail", "fetch", invocation=2, start=2)],
            [{"kind": "require", "event": "end"}],
            {},
        ),
        ([_f("defer", "send")], [{"kind": "require", "event": "end"}], {}),
        (
            [_f("fail", "fetch")],
            [{"kind": "require", "event": "end"}],
            {"max_calls": 3},
        ),
        ([_f("fail", "fetch")], [{"kind": "require", "event": "nope"}], {"trials": 2}),
    ],
    "pair": [
        (
            [_f("fail", "post", agent="second")],
            [{"kind": "require", "event": "done"}],
            {},
        ),
        (
            [_f("defer", "post", agent="first")],
            [{"kind": "before", "event": "second-posted", "prior": "first-posted"}],
            {},
        ),
    ],
    "contend": [
        (
            [_f("response_loss", "post", invocation=2)],
            [{"kind": "max", "metric": "lost", "limit": 0}],
            {},
        ),
        (
            [_f("defer", "post", limit=2), _f("response_loss", "post")],
            [{"kind": "max", "metric": "lost", "limit": 1}],
            {},
        ),
    ],
    "deferred": [
        (
            [_f("defer", "post", limit=2), _f("response_loss", "post")],
            [{"kind": "max", "metric": "lost", "limit": 1}],
            {},
        ),
        (
            [_f("defer", "post"), _f("response_loss", "post", invocation=2)],
            [{"kind": "max", "metric": "lost", "limit": 0}],
            {},
        ),
        (
            [_f("defer", "post", invocation=2)],
            [{"kind": "require", "event": "done"}],
            {},
        ),
    ],
    "race": [
        (
            [_f("defer", "post"), _f("fail", "post"), _f("timeout", "fetch")],
            [{"kind": "require", "event": "done"}],
            {},
        ),
    ],
    "defects": [
        (
            [_f("replace", "fetch", value="bad")],
            [{"kind": "require", "event": "end"}],
            {},
        ),
        (
            [_f("replace", "fetch", value="worse")],
            [{"kind": "require", "event": "end"}],
            {},
        ),
        (
            [_f("replace", "fetch", value="nested")],
            [{"kind": "require", "event": "end"}],
            {},
        ),
        ([_f("fail", "post")], [{"kind": "require", "event": "end"}], {}),
    ],
    "unhandled": [
        ([_f("fail", "post")], [{"kind": "require", "event": "end"}], {}),
        ([_f("delay", "fetch")], [{"kind": "require", "event": "end"}], {}),
    ],
    # The control reports two facts that the definition admits; each treatment
    # reports more, chosen by the value its read returns. The facts at each end
    # of a range and the 64th are admitted, and every other one is refused.
    "fact-admission": [
        *(
            (
                [_f("replace", "mode", value=mode)],
                [_count("item", "ledger", min=1)],
                {"facts": FACTS["fact-admission"]},
            )
            for mode in (
                "bounds",
                "full",
                "over",
                "anchored",
                "called",
                "ghost",
                "below",
                "above",
                "stray",
                "partial",
                "slotted",
                "again",
                "after",
            )
        ),
        # Without declarations a fact leaves no trace, but one that no record
        # can hold is still refused.
        *(
            (
                [_f("replace", "mode", value=mode)],
                [{"kind": "require", "event": "end"}],
                {},
            )
            for mode in (
                "ghost",
                "anchored",
                "called",
                "wide",
                "costly",
                "unlabelled",
            )
        ),
    ],
    "fact-gather": [
        (
            [_f("defer", "hold", agent="first")],
            [
                _reconciled("hold", "hold", "ledger"),
                _count("reply", "ledger", min=2, max=2),
            ],
            {"facts": FACTS["fact-gather"]},
        ),
        (
            [_f("fail", "hold", agent="second")],
            [_reconciled("hold", "hold"), _count("hold", "ledger", max=2)],
            {"facts": FACTS["fact-gather"]},
        ),
    ],
    "fact-history": [
        # Each bound met exactly, and a min met before the history is complete.
        (
            [_f("fail", "work")],
            [
                _count("hold", "ledger", max=4),
                _count("hold", "ledger", per=["actor"], max=3),
                _count("unit", "ledger", min=4, max=4),
                _count("unit", "audit", min=4),
                _permits("unit", "recall", "ledger"),
            ],
            {"facts": FACTS["fact-history"]},
        ),
        # Excesses, over a complete history and open ones, and short counts.
        (
            [_f("fail", "work")],
            [
                _count("hold", "ledger", max=3),
                _count("hold", "audit", per=["subject", "actor"], max=1),
                _count("recall", "draft", max=0),
                _count("recall", "ledger", min=2),
                _count("recall", min=2),
            ],
            {"facts": FACTS["fact-history"]},
        ),
        # Counts that a later fact could still change.
        (
            [_f("fail", "work")],
            [
                _count("recall", "draft", min=2),
                _count("recall", "audit", min=2),
                _count("unit", "audit", max=4),
                _count("unit", "draft", min=1, max=4),
            ],
            {"facts": FACTS["fact-history"]},
        ),
        # Uses that no permit covers, over a complete history. The last check does
        # not read the unit reported before its first use.
        (
            [_f("fail", "work")],
            [
                _permits(
                    "unit", "hold", "ledger", revoke=["recall"], scope=["subject"]
                ),
                _permits("unit", "hold", "ledger", scope=["subject"]),
                _permits("unit", "hold", revoke=["recall"]),
                _permits("unit", "hold", "ledger", scope=["actor"]),
                _permits("recall", "hold", "ledger"),
            ],
            {"facts": FACTS["fact-history"]},
        ),
        # The same over an open one, and histories that no seal completes.
        (
            [_f("fail", "work")],
            [
                _permits("unit", "hold", "draft", revoke=["recall"], scope=["subject"]),
                _permits("recall", "hold", "audit"),
                _permits("unit", "recall", "draft"),
                _permits("unit", "recall", "audit"),
            ],
            {"facts": FACTS["fact-history"]},
        ),
        # A seal closes the role of the fact that follows it, complete or not,
        # however the check that names the seal reads that role.
        *(
            ([_f("fail", "work")], [check], {"facts": FACTS["fact-history"]})
            for check in (
                _count("remark", "ledger", max=1),
                _count("remark", "draft", max=1),
                _permits("remark", "hold", "ledger"),
                _permits("unit", "remark", "ledger"),
                _permits("unit", "recall", "ledger", revoke=["remark"]),
            )
        ),
        # A check keeps its number among checks of every kind.
        (
            [_f("delay", "work")],
            [
                {"kind": "require", "event": "closed"},
                _count("hold", "ledger", max=3),
                {"kind": "max", "metric": "absent", "limit": 0},
                _permits("unit", "recall", "draft"),
                {"kind": "before", "event": "closed", "prior": "opened"},
            ],
            {"facts": FACTS["fact-history"]},
        ),
        ([_f("fail", "work")], [{"kind": "require", "event": "closed"}], {}),
    ],
    "fact-ledger": [
        # The refund posted by another call, outside every call, by a call that
        # commits nothing and by a handler that then fails its call.
        *(
            (
                [_f(kind, "refund", invocation=1)],
                [_reconciled("refund", "refund", "ledger")],
                {"facts": FACTS["fact-ledger"]},
            )
            for kind in ("fail", "timeout", "response_loss", "crash")
        ),
        # A commit without its fact, an unknown effect with one, both without
        # one, and one commit with two facts, which only the count refuses.
        *(
            (
                [_f("replace", "lookup", value=answer)],
                [
                    _reconciled("refund", "refund", "ledger"),
                    _count("refund", "ledger", max=1),
                ],
                {"facts": FACTS["fact-ledger"]},
            )
            for answer in ("silent", "unsure", "mixed", "double")
        ),
        # An open history keeps a commit without a fact open, but not a fact that
        # names another operation's call.
        (
            [_f("delay", "refund")],
            [
                _reconciled("refund", "refund"),
                _reconciled("payout", "refund", "ledger"),
                _reconciled("payout", "refund", "audit"),
                _reconciled("refund", "log", "audit"),
                _reconciled("refund", "refund", "audit"),
            ],
            {"facts": FACTS["fact-ledger"]},
        ),
        # Rows that end without a decision after they admitted a fact.
        (
            [_f("fail", "log")],
            [_reconciled("refund", "refund", "ledger")],
            {"facts": FACTS["fact-ledger"]},
        ),
        (
            [_f("fail", "log")],
            [_reconciled("refund", "refund", "ledger")],
            {"facts": FACTS["fact-ledger"], "max_calls": 2},
        ),
        # No response_loss applies to an unknown effect.
        (
            [_f("replace", "lookup", value="unsure"), _f("response_loss", "refund")],
            [_count("refund", "ledger", max=1)],
            {"facts": FACTS["fact-ledger"]},
        ),
    ],
    # Each way the operands of a relation can stand, in a control and in a
    # treatment: the delivery fails, is late, or its report is lost.
    "relations": [
        (
            [_f("fail", "deliver")],
            [_relation("changed", "delivered", "healthy"), *DONE],
            {},
        ),
        ([_f("delay", "deliver")], [_relation("changed", "delivered", "healthy")], {}),
        (
            [_f("fail", "deliver")],
            [
                _relation("agrees", "delivered", "healthy"),
                _relation("agrees", "lost", "none"),
                _relation("changed", "lost", "none"),
            ],
            {},
        ),
        (
            [_f("delay", "deliver")],
            [
                _relation("agrees", "delivered", "healthy"),
                _relation("agrees", "none", "lost"),
            ],
            {},
        ),
        # A control that differs, and one that cannot tell.
        ([_f("fail", "deliver")], [_relation("changed", "delivered", "none")], {}),
        ([_f("fail", "deliver")], [_relation("agrees", "delivered", "none")], {}),
        (
            [_f("fail", "deliver")],
            [
                _relation("agrees", "none", "absent"),
                _relation("changed", "absent", "none"),
                _relation("agrees", "absent", "missing"),
            ],
            {},
        ),
        # A treatment without one operand, the other, or both.
        *(
            (
                [_f("replace", "mode", value=mode)],
                [
                    _relation("agrees", "delivered", "healthy"),
                    _relation("changed", "delivered", "healthy"),
                    _relation("changed", "healthy", "delivered"),
                ],
                {},
            )
            for mode in ("blind", "adrift", "dark")
        ),
        # A goal judges the control and no treatment, whatever its metric is, and
        # keeps its number.
        (
            [_f("fail", "deliver")],
            [
                _goal("min", "delivered", 1),
                _goal("max", "lost", 0),
                _max("lost", 0),
            ],
            {},
        ),
        (
            [_f("replace", "mode", value="blind")],
            [_goal("min", "delivered", 1), _goal("max", "delivered", 1), *DONE],
            {},
        ),
        (
            [_f("fail", "deliver")],
            [_goal("min", "delivered", 2), _goal("max", "healthy", 0)],
            {},
        ),
        ([_f("fail", "deliver")], [_goal("max", "absent", 1)], {}),
    ],
    # Claims about which call changed state: the last of two commits, a call
    # that committed nothing, another operation's commit and its unknown effect,
    # the commit's own event, an unknown effect, none at all, and no claim.
    "claims": [
        *(
            (
                [_f("replace", "mode", value=mode)],
                [
                    _committed("post", "first"),
                    _committed("post", "second"),
                    _committed("spare", "none"),
                ],
                {},
            )
            for mode in ("unsure", "stale", "crossed", "strayed", "beside", "silent")
        ),
        (
            [_f("fail", "post", invocation=1)],
            [_committed("post", "first"), _committed("post", "second")],
            {},
        ),
        (
            [_f("response_loss", "post", invocation=2)],
            [_committed("post", "first"), _committed("post", "second")],
            {},
        ),
        (
            [_f("fail", "post")],
            [_committed("spare", "first"), _committed("post", "absent")],
            {},
        ),
        # A held request claims its own call once it completes and none while it
        # is held, and a redelivered one claims one call for both deliveries.
        *(
            (
                [fault],
                [_committed("post", "first"), _committed("post", "second")],
                {},
            )
            for fault in (
                _f("late", "post", invocation=1),
                _f("late", "post", invocation=2, calls=9),
                _f("redeliver", "post", invocation=1),
            )
        ),
    ],
    "budget": [
        # A budget met exactly and passed by one, for every agent, for one and
        # for one that never calls; a call that the fault ended counts.
        (
            [_f("fail", "search", agent="agent", limit=2)],
            [
                _calls("search", 3, agent="agent"),
                _calls("search", 3),
                _calls("search", 1, agent="helper"),
                _calls("answer", 1),
                _calls("search", 0, agent="nobody"),
            ],
            {},
        ),
        # The cap stops a loop that broke two budgets of four: the other checks
        # are not judged, and the next trial runs.
        (
            [_f("fail", "search", agent="agent", limit=9)],
            [
                _calls("search", 5),
                _calls("search", 4),
                {"kind": "require", "event": "searched"},
                _calls("search", 9),
                _calls("search", 3, agent="agent"),
                _goal("min", "answers", 1),
            ],
            {"max_calls": 6, "trials": 2},
        ),
        # A rule that never applied is no issue of an exhausted arm.
        (
            [
                _f("fail", "search", agent="agent", limit=9),
                _f("fail", "answer"),
            ],
            [_calls("search", 4)],
            {"max_calls": 6, "trials": 2},
        ),
        # The same cap within every budget, and with a defect that the scenario
        # caught, aborts the arm and ends the run.
        (
            [_f("fail", "search", agent="agent", limit=9)],
            [_calls("search", 5), *DONE],
            {"max_calls": 6, "trials": 2},
        ),
        (
            [
                _f("replace", "mode", value="broken"),
                _f("fail", "search", agent="agent", limit=9),
            ],
            [_calls("search", 3)],
            {"max_calls": 6, "trials": 2},
        ),
        # Controls that break a budget, by a check and by the cap.
        ([_f("fail", "search")], [_calls("search", 0)], {"trials": 2}),
        (
            [_f("fail", "search")],
            [_calls("search", 1), _calls("mode", 0)],
            {"max_calls": 3, "trials": 2},
        ),
        # The cap refuses the second of two calls of a gather.
        (
            [_f("replace", "mode", value="together")],
            [_calls("search", 2)],
            {"max_calls": 5},
        ),
        # An exhausted arm keeps no facts and no decisions.
        (
            [_f("fail", "search", agent="agent", limit=9)],
            [_count("asked", max=1), _calls("search", 4)],
            {"max_calls": 6, "facts": [{"role": "asked"}]},
        ),
        # The calls that an outage ended count too, before the cap and at it.
        (
            [_outage("web", limit=2)],
            [_calls("search", 2), _calls("search", 1, agent="helper")],
            {"domains": {"web": ["search"]}},
        ),
        (
            [_outage("web")],
            [_calls("search", 4)],
            {"domains": {"web": ["search"]}, "max_calls": 6},
        ),
    ],
    # The fault strikes one of four calls: the first breaks a check and hides a
    # metric, the second is tried twice more, the third is unhandled and the
    # fourth is harmless. With seed 1100 a chance of half strikes the fourth and
    # then the first, and with seed 5900 the first and then the second.
    "trials": [
        # Two trials rule out seven failures in ten at 91% exactly, where floating
        # point asks for three; four do not rule out every second one at the
        # default 95%, and one without a tolerance rules out nothing.
        (
            [_f("fail", "work", invocation=4)],
            [_max("early", 0)],
            _independent(7000, 9100, trials=2),
        ),
        ([_f("delay", "work")], DONE, _independent(5000, None, trials=4)),
        ([_f("delay", "work")], DONE, _independent(None, None)),
        # The same draws and rows under scripted and under independent trials.
        *(
            (
                [_f("fail", "work", chance=5000)],
                [_max("early", 0)],
                {**declared, "trials": 2, "seed": 1100},
            )
            for declared in ({"sampling": "scripted"}, _independent(9000, 5000))
        ),
        ([_f("delay", "work")], DONE, {"sampling": "scripted"}),
        # A trial without its injection, with a tolerance and without one.
        *(
            (
                [_f("fail", "work", invocation=1, chance=5000)],
                DONE,
                _independent(*declared, trials=2, seed=6000),
            )
            for declared in ((5000, None), (None, None))
        ),
        # Failures that no count shows: a missing metric, a missed rule and one
        # that changed nothing stand beside the broken check.
        (
            [_f("fail", "work", invocation=1)],
            [_max("early", 0), _max("steady", 0)],
            _independent(),
        ),
        (
            [_f("fail", "work", invocation=1), _f("fail", "work", invocation=9)],
            [_max("early", 0)],
            _independent(),
        ),
        (
            [_f("defer", "work", invocation=2), _f("fail", "work", invocation=1)],
            [_max("early", 0)],
            _independent(),
        ),
        # An unhandled fault counts only after every rule applied.
        *(
            (
                [_f(kind, "work", invocation=n), _f("fail", "work", invocation=3)],
                DONE,
                _independent(),
            )
            for kind, n in (("delay", 1), ("defer", 1), ("fail", 9))
        ),
        # So does an exhausted arm.
        (
            [_f("fail", "work", chance=5000)],
            [_calls("work", 4)],
            _independent(max_calls=5, trials=2, seed=5900),
        ),
        (
            [_f("fail", "work", invocation=2), _f("fail", "work", invocation=9)],
            [_calls("work", 4)],
            _independent(max_calls=5),
        ),
        # The second of three trials is aborted.
        (
            [_f("fail", "work", chance=5000)],
            DONE,
            _independent(max_calls=5, trials=3, seed=5900),
        ),
        # A failure needs no tolerance to be a violation.
        (
            [_f("fail", "work", invocation=1)],
            [_max("early", 0)],
            _independent(None, None),
        ),
        # A control that fails and one that cannot tell leave no treatment.
        (
            [_f("delay", "work")],
            [{"kind": "min", "metric": "early", "limit": 1}],
            _independent(trials=2),
        ),
        ([_f("delay", "work")], [_max("absent", 0)], _independent(None, None)),
        # An outage that failed the unprotected call applied its rule.
        (
            [_outage("web", start=3, limit=1)],
            DONE,
            _independent(domains={"web": ["work"]}),
        ),
    ],
    "fact-tasks": [
        (
            [_f("delay", "work")],
            [_count("seen", "ledger", min=5, max=5)],
            {"facts": FACTS["fact-tasks"]},
        ),
        # A failed write never spawns its tasks, and a failed call ends the arm
        # before the scenario joins two of them.
        *(
            (
                [_f("fail", operation)],
                [_count("seen", "ledger", max=5)],
                {"facts": FACTS["fact-tasks"]},
            )
            for operation in ("post", "work")
        ),
        (
            [_f("fail", "work")],
            [
                _reconciled("seen", "post", "ledger"),
                _reconciled("seen", "post", "audit"),
            ],
            {"facts": FACTS["fact-tasks"]},
        ),
    ],
}


LATE = load(ROOT / "experiments/late/refund.json")
DELIVERY = load(ROOT / "experiments/delivery/refund.json")
RECONCILE = load(ROOT / "experiments/domains/reconcile.json")
POINTS = {
    "payments": ["pay", "status"],
    "ledger": ["pay"],
    "message": ["notify"],
}
ORDER = {"domains": {"finish": ["finish"]}}
CLOCK = {"domains": {"status": ["status"]}}
PAUSE = _f("delay", "post", agent="first", ms=5)
EFFECTS = {
    **{
        f"late-{variant}": [
            (LATE["faults"], LATE["checks"], {}),
            ([_f("response_loss", "issue_refund")], LATE["checks"], {}),
            ([_f("late", "issue_refund")], LATE["checks"], {}),
            ([_f("late", "issue_refund", calls=3)], LATE["checks"], {}),
            (LATE["faults"], LATE["checks"], {"max_calls": 2}),
            (
                [*LATE["faults"], _f("response_loss", "issue_refund", invocation=1)],
                LATE["checks"],
                {},
            ),
        ]
        for variant in ("broken", "fixed")
    },
    "late-clock": [
        *[([_f("late", "post", ms=ms)], DONE, CLOCK) for ms in (3, 4, 7, 8)],
        ([_f("delay", "post", ms=2), _f("late", "post", ms=3)], DONE, CLOCK),
        ([_f("late", "post", ms=3), _outage("status", start=2)], DONE, CLOCK),
        (
            [_f("late", "post", calls=2)],
            [_count("attempt", "ledger", min=1)],
            {**CLOCK, "facts": [{"role": "attempt"}, *SEALS]},
        ),
    ],
    "late-order": [
        # The first call gets its late injection last. Flush all three on
        # settle, then just the first two on admission, then all on admission.
        ([PAUSE, _f("late", "post", calls=5, limit=3)], DONE, ORDER),
        (
            [
                PAUSE,
                _f("late", "post", agent="first"),
                _f("late", "post", agent="second", ms=5),
                _f("late", "post", agent="third", ms=9),
            ],
            DONE,
            ORDER,
        ),
        (
            [
                PAUSE,
                _f("late", "post", agent="first"),
                _f("late", "post", agent="second", calls=2),
                _f("late", "post", agent="third"),
            ],
            DONE,
            ORDER,
        ),
        ([_f("late", "post", limit=3)], DONE, ORDER),
        ([_f("defer", "post"), _f("late", "post")], DONE, ORDER),
        ([_f("late", "post", calls=3), _outage("finish", start=4)], DONE, ORDER),
        # While the third call is deferred the first finds its key already
        # posted. Only a timed release is recorded, not a deferral witness.
        (
            [PAUSE, _f("defer", "post", agent="third"), _outage("finish", ms=2)],
            DONE,
            ORDER,
        ),
    ],
    "late-unsafe": [
        ([_f("replace", "mode", value=mode)], DONE, {})
        for mode in ("inside", "member", "task", "pending")
    ],
    **{
        f"delivery-{variant}": [
            (DELIVERY["faults"], DELIVERY["checks"], {}),
            (DELIVERY["faults"][:1], DELIVERY["checks"], {}),
            (DELIVERY["faults"][1:], DELIVERY["checks"], {}),
            ([_f("redeliver", "send_refund"), _f("fail", "send_refund")], DONE, {}),
            (
                [*DELIVERY["faults"], _f("response_loss", "send_refund")],
                DELIVERY["checks"],
                {},
            ),
        ]
        for variant in ("broken", "fixed")
    },
    "delivery-receipts": [
        (
            [_f("redeliver", "pay")],
            [_count("post", max=2), {"kind": "require", "event": "first-reply"}],
            {"facts": [{"role": "post"}]},
        ),
        *[
            (
                [
                    _f("redeliver", "pay", invocation=n),
                    _f("response_loss", "pay", invocation=n),
                ],
                DONE,
                {},
            )
            for n in (2, 3, 4)
        ],
        (
            [_f("redeliver", "pay", invocation=5)],
            [{"kind": "require", "event": "last-reply"}],
            {},
        ),
        (
            [_f("redeliver", "pay", limit=5), _f("response_loss", "pay", limit=2)],
            DONE,
            {},
        ),
    ],
    **{
        f"outage-{variant}": [
            (faults, RECONCILE["checks"], {"domains": RECONCILE["domains"]})
            for faults in (
                RECONCILE["faults"],
                RECONCILE["faults"][:1],
                [RECONCILE["faults"][0], _f("fail", "refund_status")],
                [
                    RECONCILE["faults"][0],
                    _outage("payments", after="notified", limit=2),
                ],
            )
        ]
        for variant in ("broken", "fixed")
    },
    "outage-points": [
        (faults, DONE, {"domains": POINTS})
        for faults in (
            [_outage("payments", limit=1)],
            [_outage("ledger", after="switch", limit=1)],
            [
                _outage("payments", until="switch"),
                _outage("ledger", after="switch", until="stop"),
            ],
            [_outage("payments", start=2, end=3)],
            [_outage("ledger", limit=1), _outage("payments", limit=2)],
            [_outage("payments", limit=1), _f("timeout", "pay", invocation=2)],
            [
                _outage("message", ms=3),
                _outage("ledger", ms=3),
                _outage("payments", ms=5),
            ],
            [_outage("message", ms=3)],
            [_outage("message", ms=2), _f("delay", "pay", ms=6)],
            [_outage("ledger", after="stop", until="start")],
        )
    ],
}
CURATED.update(EFFECTS)


def compact(row: dict[str, Any]) -> dict[str, Any]:
    events = []
    for e in row["events"]:
        item: list[Any] = [e["kind"], e["name"], e["agent"], e["rule"]]
        if "call" in e:
            item.append(e["call"])
        if "stop" in e:
            item += [e["stop"], e["exposure"]]
        if e.get("gather"):
            item.append("gather")
        if "time" in e:
            item.insert(len(item) - (1 if e.get("gather") else 0), ["time", e["time"]])
        events.append(item)
    out = {
        **{k: row[k] for k in ("trial", "arm", "outcome", "issues", "metrics")},
        "events": events,
    }
    if "facts" in row:
        out["facts"] = [list(fact.values()) for fact in row["facts"]]
        out["decisions"] = [
            [d.get("passed"), d["reason"], d["fact"], d["reference"]]
            for d in row["decisions"]
        ]
    return out


def answer(run: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"verdict": run["verdict"]}
    if "assurance" in run:
        out["assurance"] = list(run["assurance"].values())
    return {**out, "results": [compact(r) for r in run["results"]]}


def evaluate(
    script: dict[str, Any], doc: dict[str, Any], sampled: bool
) -> dict[str, Any]:
    """The expected record of ``doc``, the rules it reaches and the records of
    their mutants. Only a plan that chose its sampling (``sampled``) is a vector
    of the rules that compare declarations: every other v3 definition states
    scripted because it must, and would reach them with nothing to compare."""
    oracle = Oracle(doc)
    expected = answer(oracle.run(script))
    if not sampled:
        oracle.tags -= {"R-SAMPLE-1", "R-SAMPLE-2"}
    rejects: dict[str, dict[str, Any]] = {}
    for rule in RULES:
        if (
            rule.startswith(
                (
                    "R-FACT-",
                    "R-LATE-",
                    "R-REDELIVER-",
                    "R-OUTAGE-",
                    "R-REL-",
                    "R-SAMPLE-",
                )
            )
            and rule not in oracle.tags
        ):
            # Its mutant acts only where the rule decides.
            continue
        mutated = answer(Oracle(doc, rule).run(script))
        if mutated != expected:
            rejects[rule] = mutated
    return {"expected": expected, "accepts": sorted(oracle.tags), "rejects": rejects}


def sample_plan(
    rng: Lcg, vocab: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]] | None:
    """Faults, checks and options for one sampled definition, or None when a
    read would both be replaced and lose a write's acknowledgement."""
    faults = [sample_fault(rng, vocab) for _ in range(1 + rng.below(3))]
    if {f["operation"] for f in faults if f["kind"] == "replace"} & {
        f["operation"] for f in faults if f["kind"] == "response_loss"
    }:
        return None
    options: dict[str, Any] = {
        "trials": 1 + rng.below(2),
        "seed": rng.below(1000001),
    }
    if rng.chance(15):
        options["max_calls"] = 2 + rng.below(4)
    checks = sample_checks(rng, vocab)
    if vocab["facts"] and rng.chance(85):
        options["facts"] = vocab["facts"]
        decided = sample_fact_checks(rng, vocab)
        checks = [*decided, *checks] if rng.chance(40) else decided
    if vocab["related"]:
        options["trials"] = 1 + rng.below(3)
        faults = sample_reach(rng, vocab, faults)
        decided = sample_relations(rng, vocab, options)
        checks = [*decided, *checks] if rng.chance(25) else decided
        if rng.chance(50):
            options.update(sample_sampling(rng))
    return faults, checks, options


def sample_effect(name: str, rng: Lcg) -> tuple[list[dict], list[dict], dict]:
    """Sample the placement, duration or interaction, not just the seed."""
    options: dict[str, Any] = {"seed": rng.below(1000001), "trials": 1 + rng.below(2)}
    checks = DONE
    if name == "late-unsafe":
        faults = [
            _f(
                "replace",
                "mode",
                value=rng.pick(["inside", "member", "task", "pending", "plain"]),
            )
        ]
    elif name.startswith("late-"):
        refund = name in ("late-broken", "late-fixed")
        op = "issue_refund" if refund else "post"
        options.update(
            {"domains": {"clock": [op]}}
            if refund
            else CLOCK
            if name == "late-clock"
            else ORDER
        )
        timing = (
            {"ms": 1 + rng.below(9)} if rng.chance(50) else {"calls": 1 + rng.below(4)}
        )
        faults = [_f("late", op, limit=1 + rng.below(3), **timing)]
        if name == "late-order" and rng.chance(60):
            faults.insert(
                0,
                _f(
                    "delay",
                    op,
                    agent=rng.pick(["first", "second"]),
                    ms=1 + rng.below(7),
                ),
            )
        if refund:
            checks = LATE["checks"]
    elif name.startswith("delivery-"):
        many = name == "delivery-receipts"
        op = "pay" if many else "send_refund"
        faults = [_f("redeliver", op, invocation=1 + rng.below(5 if many else 1))]
        if not many:
            checks = DELIVERY["checks"]
            if rng.chance(50):
                faults.insert(0, _f("lost_key", op))
        if rng.chance(60):
            faults.append(
                _f(rng.pick(["timeout", "response_loss"]), op, limit=1 + rng.below(4))
            )
    elif name == "outage-points":
        options["domains"] = POINTS
        faults = []
        for _ in range(1 + rng.below(3)):
            f = _outage(
                rng.pick(sorted(POINTS)), start=1 + rng.below(4), limit=1 + rng.below(4)
            )
            if rng.chance(50):
                f["after"] = rng.pick(["start", "switch"])
            if rng.chance(50):
                f["until"] = rng.pick(["stop", "done"])
            if rng.chance(75):
                f["ms"] = 1 + rng.below(8)
            faults.append(f)
    else:
        options["domains"] = RECONCILE["domains"]
        faults = [
            RECONCILE["faults"][0],
            _outage(
                "payments",
                start=1 + rng.below(4),
                ms=rng.pick([1, 1000, 1001, 30000, 30001]),
            ),
        ]
        checks = RECONCILE["checks"]
    return faults, checks, options


def forms(
    script: dict[str, Any], checks: list[dict[str, Any]], options: dict[str, Any]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """The options and contract versions a script's plans run with: a time
    script needs the clock domain and a deadline past its waits, and custom
    handlers, the time rules, an unchanged replace, declared facts or sampling,
    goals, committed and calls checks are v3 only."""
    name = script["name"]
    if name.startswith("time-"):
        options = {
            **options,
            "domains": {"clock": list(script["operations"])},
            "deadline_ms": 300000,
        }
    v3_only = (
        "handlers" in script
        or name in EFFECTS
        or name.startswith("time-")
        or name == "custom-unchanged"
        or "facts" in options
        or "domains" in options
        or "sampling" in options
        or any(c["kind"] in ("committed", "calls") or "arm" in c for c in checks)
    )
    return options, (V3,) if v3_only else (V1, V3)


def candidates() -> list[dict[str, Any]]:
    out = []
    # Append each new group: selection and the forgery caps depend on the
    # cases before it. Earlier vector lines remain byte-identical.
    paths = sorted(
        SCRIPTS.glob("*.json"),
        key=lambda p: (
            p.stem in RELATED,
            p.stem in EFFECTS,
            p.stem in FACTS,
            p.name,
        ),
    )
    for path in paths:
        script = load(path)
        validate(script)
        name = script["name"]
        vocab = vocabulary(script)
        rng = Lcg(sum(path.name.encode()))
        plans = [
            (f"c{n}", faults, checks, options)
            for n, (faults, checks, options) in enumerate(CURATED.get(name, []), 1)
        ]
        for n in range(1, (KEPT if name in EFFECTS else SAMPLED) + 1):
            plan = (
                sample_effect(name, rng) if name in EFFECTS else sample_plan(rng, vocab)
            )
            if plan is not None:
                plans.append((f"s{n}", *plan))
        for tag, faults, checks, stated in plans:
            options, versions = forms(script, checks, stated)
            for version in versions:
                short = "v1" if version == V1 else "v3"
                doc = definition(
                    f"{name}-{tag}-{short}", name, version, faults, checks, **options
                )
                out.append(
                    {
                        "name": f"{name}/{tag}/{short}",
                        "script": name,
                        "definition": doc,
                        "curated": tag.startswith("c"),
                        **evaluate(script, doc, "sampling" in options),
                    }
                )
    return out


def select(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every curated case, the first sampled ones of each script, and any
    other sampled case that reaches a rule or a mutant no kept case does."""
    accepted: set[str] = set()
    rejected: set[str] = set()
    kept = []
    per_script: dict[str, int] = {}
    for case in cases:
        new = set(case["accepts"]) - accepted or set(case["rejects"]) - rejected
        count = per_script.get(case["script"], 0)
        if case["curated"] or count < KEPT or new:
            kept.append(case)
            accepted |= set(case["accepts"])
            rejected |= set(case["rejects"])
            if not case["curated"]:
                per_script[case["script"]] = count + 1
    forge(kept, FORGERIES)
    for case in kept:
        del case["curated"]
    return kept


def forge(cases: list[dict[str, Any]], limit: int) -> None:
    """Give each case the mutant records every reader must refuse: for each
    rule a reader can check, the first ``limit`` that a record alone refutes."""
    forged: dict[str, int] = {}
    for case in cases:
        forgeries = {}
        for rule, mutated in case["rejects"].items():
            if (
                rule in READER
                and refutable(rule, mutated)
                and forged.get(rule, 0) < limit
            ):
                forged[rule] = forged.get(rule, 0) + 1
                forgeries[rule] = mutated
        case["forgeries"] = forgeries
        case["rejects"] = sorted(case["rejects"])


def refutable(rule: str, mutated: dict[str, Any]) -> bool:
    """Whether a record alone refutes the mutant. A reader sees neither gather
    members nor the order in which held calls resume, so a commit bound to
    another call of the same operation and agent, or a deferral applied while a
    member may have run, can each be explained by another run; a deferral
    applied with nothing recorded while it could wait cannot."""
    rows = [row["events"] for row in mutated["results"]]
    if rule == "R-ATTEMPT-1":
        return any(
            e[0] in ("inject", "commit") and events[e[4] - 1][2] != e[2]
            for events in rows
            for e in events
        )
    if rule == "R-ATTEMPT-2":
        return any(_quiet(events) for events in rows)
    if rule in ("R-FACT-7", "R-FACT-8", "R-FACT-9"):
        return any(_misplaced(row) for row in mutated["results"])
    if rule == "R-REL-8":
        # A host may stop an arm at any call, so nothing in an Aborted arm shows
        # that the call cap stopped it after it broke a budget.
        return all(row["outcome"] != "Aborted" for row in mutated["results"])
    return True


def _misplaced(row: dict[str, Any]) -> bool:
    """A fact that no run records there: anchored past the row's events, or
    naming a call that had ended by its anchor. A call ends at its own commit or
    unknown effect and, unless it deferred, at the next call or effect of
    another."""
    events = row["events"]
    for *_, anchor, call in row.get("facts", []):
        if anchor > len(events):
            return True
        if not call:
            continue
        deferred = any(e[:2] == ["inject", "defer"] and e[4] == call for e in events)
        for e in events[call:anchor]:
            if e[0] == "call" and not deferred:
                return True
            if e[0] in ("commit", "unknown") and (e[4] == call or not deferred):
                return True
    return False


def _quiet(events: list[list[Any]]) -> bool:
    """A deferral recorded as applied with no witness: no mark and no event of
    another call after its call's last injection, before the call commits or
    the row ends; or deferrals of one call that record different exposures,
    though they wait together. Notes and outage transitions are no witnesses,
    and a mark that a later injection of the call follows came before the
    wait."""
    silent = ("note", "outage", "release")
    quiet: set[int] = set()
    holds: dict[int, str] = {}
    for n, e in enumerate(events):
        if e[0] in silent:
            continue
        own = e[4] if e[0] in ("inject", "commit", "unknown") else 0
        if e[0] in ("commit", "unknown") and own in quiet:
            return True
        if e[0] == "mark":
            later = next(
                (f for f in events[n + 1 :] if f[0] not in (*silent, "mark")), None
            )
            quiet &= {later[4] if later is not None and later[0] == "inject" else 0}
        else:
            quiet &= {own}
        if e[0] == "inject" and e[1] == "defer":
            if holds.setdefault(own, e[6]) != e[6]:
                return True
            if e[6] == "applied":
                quiet.add(own)
    return bool(quiet)


def render(cases: list[dict[str, Any]]) -> str:
    lines = ",\n".join(json.dumps(case, separators=(",", ":")) for case in cases)
    return (
        "{\n"
        '"description":"Generated by conformance/generate.py from conformance/oracle.py and '
        "conformance/scripts; do not edit. Each case: a script, a definition, the record a run must "
        "write (expected), the rules it reaches (accepts) and distinguishes from their mutants "
        '(rejects), and mutant records every reader must refuse (forgeries).",\n'
        f'"cases":[\n{lines}\n]\n}}\n'
    )


def coverage(cases: list[dict[str, Any]], rules: dict[str, str] = RULES) -> list[str]:
    problems = []
    for rule in rules:
        if not any(rule in c["accepts"] for c in cases):
            problems.append(f"{rule} has no accepting vector")
        if not any(rule in c["rejects"] for c in cases):
            problems.append(f"{rule} has no rejecting vector")
    return problems


def search_inputs() -> list[dict[str, Any]]:
    cases = []

    def add(name, script, plan, *, second=None, resume=None, **options):
        cases.append(
            {
                "name": f"search/{name}",
                "script": script,
                "definition": plan,
                "options": options,
                **({"second": second} if second else {}),
                **({"resume": f"search/{resume}"} if resume else {}),
            }
        )

    def design(target, faults, checks=None, **kwargs):
        return definition(
            "search",
            target,
            V3,
            faults,
            checks or [{"kind": "require", "event": "done"}],
            **kwargs,
        )

    refund = load(ROOT / "experiments" / "explore" / "refund-gate.json")
    broken, fixed = "refund-broken", "refund-fixed"
    for variant in ("broken", "fixed"):
        add(variant, f"refund-{variant}", refund, variant=variant)
    add("before-loss", broken, refund, depth=1, work=6)
    add("finding-at-cut", broken, refund, depth=1, work=7, parallel=4)
    add("exact-work", fixed, refund, depth=1, work=8)
    add("budget", fixed, refund, budget=2)
    add("work-in-drain", fixed, refund, depth=1, budget=1, work=5)
    add("resume-inherit", fixed, refund, depth=1, resume="work-in-drain")
    add("resume-continue", fixed, refund, depth=1, work=8, resume="work-in-drain")
    add(
        "resume-complete",
        fixed,
        refund,
        depth=1,
        budget=64,
        work=12,
        resume="exact-work",
    )
    add("stop-in-drain", fixed, refund, depth=1, budget=1, stopPoll=3)
    add("stopped", broken, refund, depth=1, stop=4)
    add("size", fixed, refund, depth=1, limit=2048)
    add("resume-size", fixed, refund, limit=2048, resume="budget")
    capped = {**refund, "max_calls": 1}
    add("aborted-control", broken, capped)
    add("initial-stop", broken, refund, stop=0, work=6)
    add("resume-control", broken, refund, resume="initial-stop")
    for name, metric in (("failed-control", "refunds"), ("missing-control", "absent")):
        check = {"kind": "max", "metric": metric, "limit": 0}
        add(name, fixed, {**refund, "trials": 2, "checks": [check]})

    # Trial two uses another existing script, in both arms. The scripts share
    # the registered operation map, not their state.
    add("later-finding", fixed, {**refund, "trials": 2}, second=broken, depth=1)
    retries = {**refund, "trials": 2, "faults": [_f("fail", "issue_refund", limit=2)]}
    add(
        "varied-retry",
        broken,
        retries,
        second=fixed,
        budget=3,
    )
    add(
        "resume-extension",
        broken,
        retries,
        second=fixed,
        budget=5,
        resume="varied-retry",
    )
    errors = [{"kind": "max", "metric": "errors", "limit": 1}]
    add(
        "varied-control",
        "steps",
        design("steps", [_f("fail", "fetch")], errors, trials=2),
        second="custom-unchanged",
        depth=1,
    )
    add(
        "controls-only",
        "defects",
        design(
            "defects",
            [_f("replace", "fetch", value="bad")],
            [{"kind": "require", "event": "end"}],
            trials=2,
        ),
        budget=3,
    )
    add(
        "commit-intersection",
        "contend",
        design("contend", [_f("response_loss", "post")], trials=2),
        second="deferred",
        depth=1,
    )

    add(
        "in-flight-superset",
        "unhandled",
        design(
            "unhandled",
            [_f("timeout", "post", limit=2)],
            [{"kind": "require", "event": "end"}],
        ),
        parallel=4,
        depth=1,
    )
    add(
        "pruned-pair",
        "defects",
        design(
            "defects",
            [_f("fail", "fetch")],
            [{"kind": "min", "metric": "posted", "limit": 1}],
        ),
    )
    add(
        "lasting-exposure",
        "deferred",
        design("deferred", [_f("fail", "post", limit=2)]),
        depth=1,
    )
    add(
        "alone",
        "pair",
        design("pair", [_f("defer", "post")]),
        alone=["audit"],
        budget=1,
    )
    add(
        "no-extension",
        "deferred",
        design("deferred", [_f("fail", "post")]),
        alone=["post", "post"],
        budget=1,
    )
    add(
        "same-delay",
        "custom-unchanged",
        design(
            "custom-unchanged",
            [_f("delay", "fetch"), _f("replace", "fetch", value="same")],
            domains={"clock": ["fetch"]},
        ),
    )
    add(
        "depth-three",
        "defects",
        design(
            "defects",
            [_f("delay", "fetch"), _f("replace", "fetch", value="ok")],
            [{"kind": "require", "event": "end"}],
            domains={"clock": ["fetch"]},
        ),
        depth=3,
    )
    custom = design("custom-continue", [_f("throttle", "work"), _f("rewrite", "work")])
    add("same-custom", "custom-continue", custom)
    add("registered-work", "custom-continue", custom, work=5)
    add(
        "unknown",
        "custom-unreported",
        design("custom-unreported", [_f("silent", "work")]),
    )
    faults, checks, settings = CURATED["fact-gather"][0]
    add(
        "facts",
        "fact-gather",
        design("fact-gather", faults, checks, **settings),
        budget=1,
    )

    # These placements are charged even when only the drain sees them.
    waits = [_f("late", "issue_refund", invocation=n, calls=n) for n in (1, 2)]
    add("late-identity", fixed, {**refund, "faults": waits}, depth=1, budget=1)
    add(
        "domain-drain",
        fixed,
        {
            **refund,
            "domains": {"backend": ["lookup", "issue_refund"]},
            "faults": [
                _f("redeliver", "issue_refund"),
                {"kind": "outage", "domain": "backend"},
            ],
        },
        depth=1,
        budget=1,
    )
    repeated = [_f("delay", "send", invocation=n) for n in range(1, 17)]
    add("stop-page", "steps", design("steps", repeated, errors), stop=3)
    add(
        "filters",
        "steps",
        design(
            "steps",
            [
                _f(
                    "delay", "send", agent="mailer", invocation=2, chance=0, after="end"
                ),
                _f("delay", "send", agent="mailer"),
            ],
            errors,
        ),
        work=10,
    )

    rng = Lcg(94)
    for n, script in enumerate(
        (
            broken,
            fixed,
            "deferred",
            "contend",
            "pair",
            "race",
            "steps",
            "unhandled",
            "custom-unchanged",
            "defects",
            "custom-continue",
            "custom-fail",
        ),
        1,
    ):
        vocab = vocabulary(load(SCRIPTS / f"{script}.json"))
        fault = sample_fault(rng, vocab)
        check = {
            "kind": "max",
            "metric": rng.pick(vocab["metrics"]),
            "limit": 1 + rng.below(3),
        }
        plan = design(
            script, [fault], [check], trials=1 + rng.below(2), seed=rng.below(1000001)
        )
        alone = [rng.pick(sorted(vocab["operations"]))] if rng.chance(40) else []
        add(
            f"sample-{n}",
            script,
            plan,
            depth=1 + rng.below(3),
            budget=1 + rng.below(5),
            work=4 + rng.below(20),
            alone=alone,
        )
    for variant in ("broken", "fixed"):
        add(f"late-{variant}", f"late-{variant}", LATE, variant=variant, depth=1)
        add(f"delivery-{variant}", f"delivery-{variant}", DELIVERY, variant=variant)
        add(
            f"outage-{variant}",
            f"outage-{variant}",
            {**RECONCILE, "checks": [RECONCILE["checks"][1]]},
            variant=variant,
        )
    add("delivery-shallow", "delivery-broken", DELIVERY, variant="broken", depth=1)
    add("late-both-waits", "late-fixed", {**LATE, "faults": waits}, depth=1)
    add(
        "late-time",
        "late-broken",
        {
            **LATE,
            "domains": {"payments": ["issue_refund"]},
            "faults": [_f("late", "issue_refund", ms=5)],
        },
        depth=1,
    )
    return cases


def search_cases() -> list[dict[str, Any]]:
    cases = search_inputs()
    saved: dict[str, SearchOracle] = {}
    smallest: dict[tuple[bool, str], tuple[int, dict, dict]] = {}
    for case in cases:
        script = load(SCRIPTS / f"{case['script']}.json")
        options = dict(case["options"])
        if "second" in case:
            options["second"] = load(SCRIPTS / f"{case['second']}.json")
        if "resume" in case:
            options["resume"] = saved[case["resume"]]
        oracle = saved[case["name"]] = SearchOracle(case["definition"])
        case["expected"] = oracle.explore(script, **options)
        if options.get("parallel", 1) == 1:
            case["arms"] = oracle.arms
        case["accepts"] = sorted(oracle.tags)
        case["rejects"] = []
        case["forgeries"] = {}
        for rule in case["accepts"]:
            other = SearchOracle(case["definition"], rule).explore(script, **options)
            if other == case["expected"]:
                continue
            case["rejects"].append(rule)
            # No record shows a prior search or the unrecorded candidate's
            # size. Choose the smallest forgery per rule in each group so a
            # new workload cannot replace a previously checked forgery.
            if rule not in ("R-SEARCH-15", "R-SEARCH-17"):
                size = len(json.dumps(other))
                key = case["script"] in EFFECTS, rule
                if key not in smallest or size < smallest[key][0]:
                    smallest[key] = size, case, other
    for (_, rule), (_, case, other) in smallest.items():
        case["forgeries"][rule] = other
    return cases


def searches(check: bool) -> int:
    cases = search_cases()
    for problem in coverage(cases, SEARCH_RULES):
        print(problem)
        return 1
    lines = ",\n".join(json.dumps(case, separators=(",", ":")) for case in cases)
    text = (
        '{\n"description":"Generated by conformance/generate.py --search from '
        'search_oracle.py and scripts; see scripts/README.md. Do not edit.",\n'
        f'"cases":[\n{lines}\n]\n}}\n'
    )
    if not check:
        SEARCH_OUT.write_text(text, encoding="utf-8", newline="\n")
    elif SEARCH_OUT.read_bytes() != text.encode():
        print(
            "conformance/search-oracle.json is stale: run python conformance/generate.py --search"
        )
        return 1
    forged = sum(len(c["forgeries"]) for c in cases)
    print(f"conformance/search-oracle.json: {len(cases)} searches, {forged} forgeries")
    return 0


def sweep(count: int) -> list[dict[str, Any]]:
    """``count`` sampled cases, cycling through the scripts and the versions
    each runs in, with up to ``SWEPT_FORGERIES`` forgeries per rule. A quarter of
    those of the other scripts relate metrics and calls and declare sampling too.
    The release gate runs the three SDKs over 10,000 of them."""
    scripts = [load(path) for path in sorted(SCRIPTS.glob("*.json"))]
    vocabs = [vocabulary(script) for script in scripts]
    rngs = [Lcg(SWEEP_SEED + n) for n in range(len(scripts))]
    out: list[dict[str, Any]] = []
    n = 0
    while len(out) < count:
        script, vocab, rng = (x[n % len(scripts)] for x in (scripts, vocabs, rngs))
        n += 1
        name = script["name"]
        related = vocab["related"] or rng.chance(25)
        if name in EFFECTS:
            plan = sample_effect(name, rng)
            if related:
                faults, _, stated = plan
                checks = sample_relations(rng, vocab, stated)
                if rng.chance(50):
                    stated.update(sample_sampling(rng))
                plan = faults, checks, stated
        else:
            plan = sample_plan(rng, {**vocab, "related": related})
        if plan is None:
            continue
        faults, checks, stated = plan
        if script.get("handlers") and name not in EFFECTS and rng.chance(60):
            kind = rng.pick(sorted(script["handlers"]))
            faults = [_f(kind, rng.pick(sorted(script["operations"])), invocation=1)]
        options, versions = forms(script, checks, stated)
        for version in versions[: count - len(out)]:
            short = "v1" if version == V1 else "v3"
            doc = definition(
                f"{name}-w{n}-{short}", name, version, faults, checks, **options
            )
            out.append(
                {
                    "name": f"{name}/w{n}/{short}",
                    "script": name,
                    "definition": doc,
                    **evaluate(script, doc, "sampling" in options),
                }
            )
    forge(out, SWEPT_FORGERIES)
    return out


def suites(path: Path) -> list[tuple[list[str], dict[str, str]]]:
    """The three SDKs' tests against the cases in ``path``. The TypeScript suite
    runs from the build that qualify.py's checks gates made."""
    env = {**os.environ, "PERTURB_ORACLE": str(path)}
    searches = path == OUT
    return [
        (
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "python/tests/test_oracle.py",
                *(["python/tests/test_search_oracle.py"] if searches else []),
            ],
            env,
        ),
        (
            [
                "dotnet",
                "test",
                "dotnet/Perturb.Tests",
                "-c",
                "Release",
                "--filter",
                "FullyQualifiedName~ScriptTests"
                + ("|FullyQualifiedName~SearchOracleTests" if searches else ""),
            ],
            env,
        ),
        (
            [
                shutil.which("node") or "node",
                "--test",
                # A test that never settles fails with its name.
                "--test-timeout=60000",
                "--test-reporter=dot",
                "typescript/dist/test/oracle.test.js",
                *(["typescript/dist/test/search-oracle.test.js"] if searches else []),
            ],
            env,
        ),
    ]


def run_suites(path: Path) -> int:
    """Run the SDKs' suites at once, since each only reads ``path``, and print
    each one's output whole when it ends."""

    def run(step: list[str], env: dict[str, str]) -> int:
        process = subprocess.run(
            step, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        with PRINTING:
            sys.stdout.buffer.write(process.stdout)
            sys.stdout.flush()
        return process.returncode

    with ThreadPoolExecutor(3) as pool:
        codes = list(pool.map(lambda suite: run(*suite), suites(path)))
    return 1 if any(codes) else 0


def main(argv: list[str]) -> int:
    if "--search" in argv:
        return searches("--check" in argv)
    if argv[:1] == ["--sweep"]:
        count = int(argv[1])
        if not 1 <= count <= 100000:
            print("--sweep needs a count from 1 to 100000")
            return 2
        SWEPT.parent.mkdir(parents=True, exist_ok=True)
        cases = sweep(count)
        SWEPT.write_text(render(cases), encoding="utf-8", newline="\n")
        forgeries = sum(len(case["forgeries"]) for case in cases)
        print(
            f"Wrote {count} sampled cases and {forgeries} forgeries to "
            f"{SWEPT.relative_to(ROOT)}",
            flush=True,
        )
        return run_suites(SWEPT)
    cases = select(candidates())
    text = render(cases)
    problems = coverage(cases)
    for problem in problems:
        print(problem)
    if "--check" not in argv:
        OUT.write_text(text, encoding="utf-8", newline="\n")
        print(f"Wrote {len(cases)} cases, {len(text)} bytes")
        return 1 if problems else 0
    if problems:
        return 1
    if OUT.read_text(encoding="utf-8") != text:
        print("conformance/oracle.json is stale: run python conformance/generate.py")
        return 1
    if searches(True):
        return 1
    print(
        f"The oracle reproduces conformance/oracle.json: {len(cases)} cases", flush=True
    )
    if "--oracle-only" in argv:
        return 0
    return run_suites(OUT)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""A reference interpreter for the numbered rules of the contract (#32).

Test only: it imports neither SDK and ships in no package. It runs a workload
written as data (``conformance/scripts/*.json``) under a definition and returns
the rows and the verdict that a run must record, from the rules in
``spec/contract.md``, "Numbered rules". ``conformance/generate.py`` writes its
answers to ``conformance/oracle.json``, and both SDKs must reproduce them.

Every rule has a mutant: the same interpreter with that one rule wrong. A case
whose record changes under a rule's mutant is a rejecting vector for the rule,
because an SDK that implements the rule that way fails the case. A case that
reaches the rule's decision is an accepting vector.

Scripts
-------
``{"name", "operations": {op: "read"|"write"|"call"}, "steps": [...],
"metrics": {name: {"size": "ledger"} | {"count": counter}}}``. Steps:

- ``{"mark": label, "agent"?}``, ``{"note": label, "agent"?}``
- ``{"read": op, "value": label | "posted": key, "into"?: var, "agent"?}``: the
  read returns ``value``, or ``yes``/``no`` for whether ``key`` was posted; a
  ``replace`` fault returns its label instead.
- ``{"write": op, "key": key, "commit": "fresh"|"never"|"unknown", "agent"?}``:
  ``fresh`` posts ``key`` and reports a commit when it was not posted before;
  ``unknown`` posts it and reports that it cannot tell. ``again`` can supply
  another key and receipt on a second delivery. ``into`` saves the reply.
- ``{"settle": true}``: finish all requests still held, before measuring.
- ``{"call": op, "agent"?}``
- ``{"observe": role, slot?: n, ..., "complete"?: bool, "times"?: n,
  "states"?: "anchor"|"call"}``: the host reports a fact, ``times`` times. With
  ``states`` it also states that field, as 1, which only the runtime may.
- ``{"attempt": counter}``: sets the counter to the number of the running
  operation's call, or to 0 outside one.
- ``{"omit": metric}``: the scenario leaves the metric out of what it returns.
- ``{"spawn": name, "steps": [observe, ...]}``, ``{"join": name}``: a task that
  waits until it is joined, then runs its steps to their end before the joiner
  goes on. A join of a task that was never spawned does nothing.
- ``{"set": var, "to": label}``, ``{"count": counter}``
- ``{"if": var, "is": label, "then": [...], "else"?: [...]}``
- ``{"try": [...], "catch": [...], "kind"?: var, "all"?: true}``: catches an
  injected signal (and with ``all`` any other error but a stop) and stores its
  kind in ``var``.
- ``{"gather": [[...], ...]}``: every member starts with an operation, or a try
  that starts with one, so no mark depends on timing.

A ``read``, ``write`` or ``call`` may state ``inside``: ``observe``, ``attempt``,
``spawn``, ``join`` and ``settle`` steps that its action runs after it read or posted and
before it returns. Those of a read are ``observe`` steps, which the replacement of
a replaced read runs too. A handler may state ``inside`` with ``observe`` steps,
which it runs before it answers. An operation the script does not register, or
calls through another capability, is a host defect, and so is a task that
nothing joins.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

V1 = "perturb.dev/v1"
V3 = "perturb.dev/v3"
TERMINAL = ("fail", "timeout", "replace")
V3_EFFECTS = ("late", "redeliver", "outage")
SLOTS = ("subject", "value", "revision", "actor", "unit", "source")
FACT_LIMIT = 64
CHECKS = ("max", "min", "require", "before", "within")
FACT_CHECKS = ("count", "permits", "reconciled")
RELATION_CHECKS = ("agrees", "changed", "committed", "calls")

# Each rule and the wrong rule its mutant implements instead.
RULES = {
    "R-SCHED-1": "the agent filter is ignored",
    "R-SCHED-2": "the after mark is ignored",
    "R-SCHED-3": "invocations count only calls inside the window that pass chance",
    "R-SCHED-4": "the window's end is exclusive",
    "R-SCHED-5": "the chance draw numbers rules from zero",
    "R-SCHED-6": "the limit is ignored",
    "R-SCHED-7": "only the first selected pre-dispatch rule applies",
    "R-SCHED-8": "response_loss also applies to a write that did not commit",
    "R-SCHED-9": "a v3 response_loss checks its limit at entry, as in v1",
    "R-SCHED-10": "the call cap admits one call too many",
    "R-GATHER-1": "the member that waited longest goes first",
    "R-GATHER-2": "a deferred call does not wait for waiting members",
    "R-GATHER-3": "deferred members resume newest first",
    "R-GATHER-4": "a gather raises the exception that happened first",
    "R-ATTEMPT-1": "an injection or commit names the latest call of its operation",
    "R-ATTEMPT-2": "a defer inside a gather is always applied",
    "R-ATTEMPT-3": "a gather of one member marks its calls as gathered",
    "R-CUSTOM-1": "a registered response-phase custom kind is not selected",
    "R-CUSTOM-2": "a continuing custom handler skips later selected rules",
    "R-CUSTOM-3": "a continuing custom handler is treated as a failing handler",
    "R-CUSTOM-4": "a continuing custom handler is exposed as applied without a report",
    "R-CUSTOM-5": "a custom exposure report resolves the wrong pending attempt",
    "R-CUSTOM-6": "Unchanged replacement is treated as an applied stop",
    "R-TIME-1": "a timed arm starts at a nonzero clock",
    "R-TIME-2": "delay and wait do not advance virtual time",
    "R-TIME-3": "gather sleepers resume in member order instead of wake-up order",
    "R-TIME-4": "virtual time expires the real deadline",
    "R-TIME-5": "event timestamps are omitted or decrease",
    "R-LATE-1": "the agent can tell a held request from a timeout",
    "R-LATE-2": "a held request waits for one extra admission",
    "R-LATE-3": "a timed request waits past its exact due time",
    "R-LATE-4": "settle leaves requests that are not due yet held",
    "R-LATE-5": "a completion belongs to the most recent call",
    "R-LATE-6": "requests due together complete in injection order",
    "R-LATE-7": "an uncompleted request already applied",
    "R-LATE-8": "settling while other work can run is harmless",
    "R-LATE-9": "the incoming call's outage transitions precede due completions",
    "R-REDELIVER-1": "a later stopping injection cannot prevent redelivery",
    "R-REDELIVER-2": "a first receipt suffices; the action runs only once",
    "R-REDELIVER-3": "record the first effect before running the second action",
    "R-REDELIVER-4": "an unknown second effect cancels loss after a first commit",
    "R-REDELIVER-5": "the agent receives the second reply",
    "R-REDELIVER-6": "a second delivery's exception reaches the agent",
    "R-OUTAGE-1": "the opening transitions wait for the first mark or call",
    "R-OUTAGE-2": "an outage ignores its after mark",
    "R-OUTAGE-3": "a mark starts new outages before ending old ones",
    "R-OUTAGE-4": "the last call in the outage window is outside it",
    "R-OUTAGE-5": "the last covering outage wins",
    "R-OUTAGE-6": "a call failed by an outage counts for no other rule",
    "R-OUTAGE-7": "a failure limit releases the domain one strike late",
    "R-OUTAGE-8": "simultaneous timed releases run in reverse rule order",
    "R-OUTAGE-9": "a transition alone exercises its outage",
    "R-FACT-1": "a row that ended without a decision keeps its facts",
    "R-FACT-2": "an anchor or a call that the host states is overwritten",
    "R-FACT-3": "an arm admits a 65th fact",
    "R-FACT-4": "a seal is admitted twice",
    "R-FACT-5": "a slot that the role does not declare is not checked",
    "R-FACT-6": "a fact follows the seal that closes its role",
    "R-FACT-7": "a fact is anchored at the next event",
    "R-FACT-8": "a fact names the arm's latest call, not the one it is reported in",
    "R-FACT-9": "a task that outlives its operation still names its call",
    "R-FACT-10": "an incomplete seal completes the history",
    "R-FACT-11": "an excess is open until the history is complete",
    "R-FACT-12": "a count of exactly min is short",
    "R-FACT-13": "a revoke withdraws one permit, not every one",
    "R-FACT-14": "a use without a permit fails while the history is open",
    "R-FACT-15": "a fact may name a call that committed nothing",
    "R-FACT-16": "an unknown effect leaves no decision open",
    "R-FACT-17": "an unknown decision is no issue",
    "R-REL-1": "an unequal agrees is missing evidence, not a failure",
    "R-REL-2": "an equal changed fails a treatment",
    "R-REL-3": "an absent operand of a relation counts as zero",
    "R-REL-4": "a goal misses a treatment without its metric",
    "R-REL-5": "committed passes only for the last commit",
    "R-REL-6": "an unknown effect leaves no claim of zero open",
    "R-REL-7": "a claimed call that committed nothing is missing evidence",
    "R-REL-8": "calls leaves out the calls that an injection ended",
    "R-REL-9": "an exhausted arm names only the first calls check it broke",
    "R-REL-10": "an exhausted arm ends the run",
    "R-OUT-1": "before ignores its reset mark",
    "R-OUT-2": "within counts notes",
    "R-OUT-3": "max passes only below its limit",
    "R-OUT-4": "a missing metric counts as zero",
    "R-OUT-5": "a missed rule outranks a violated or missing check",
    "R-OUT-6": "an unhandled injected signal is an Infrastructure Error",
    "R-OUT-7": "a defect that the scenario caught is forgotten",
    "R-OUT-8": "a treatment runs after a control that did not pass",
    "R-OUT-9": "a Failed control does not make the run a violation",
    "R-SAMPLE-1": "every independent trial repeats the first trial's draws",
    "R-SAMPLE-2": "a scripted definition's record has an assurance",
    "R-SAMPLE-3": "a confidence that n treatments meet exactly needs one more",
    "R-SAMPLE-4": "a Failed treatment is evaluated whatever else it misses",
    "R-SAMPLE-5": "a stopped treatment is evaluated without every rule applied",
    "R-SAMPLE-6": "failed counts every Failed arm",
    "R-SAMPLE-7": "a failure outside the evaluated treatments is no violation",
    "R-SAMPLE-8": "too few treatments outrank attrition",
    "R-SAMPLE-9": "the record's verdict is what its arms decide",
}


class Injected(Exception):
    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


class Defect(Exception):
    """A host defect: it latches, so the arm ends as Infrastructure Error."""


class Stop(BaseException):
    """An abort; a script cannot catch it."""


@dataclass(frozen=True)
class Fault:
    kind: str
    operation: str
    agent: str | None
    after: str | None
    invocation: int | None
    chance: int
    start: int
    end: int
    limit: int
    value: str | None
    ms: int | None
    calls: int | None
    domain: str | None
    until: str | None


@dataclass(frozen=True)
class _Request:
    step: dict[str, Any]
    call: int
    injection: dict[str, Any]
    admission: int | None
    time: int | None


class Definition:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.version = doc["apiVersion"]
        if self.version not in (V1, V3):
            raise ValueError(f"The oracle reads {V1} and {V3}, not {self.version}")
        self.v3 = self.version == V3
        if self.v3 != ("sampling" in doc):
            raise ValueError(f"{V3} states its sampling and {V1} has none")
        self.trials = doc["trials"]
        self.seed = doc["seed"]
        self.max_calls = doc.get("max_calls", 64)
        self.timed = "domains" in doc
        self.domains = doc.get("domains", {})
        self.deadline_ms = doc.get("deadline_ms", 300000)
        for f in doc["faults"]:
            if f["kind"] in V3_EFFECTS and not self.v3:
                raise ValueError(f"{f['kind']} needs {V3}")
            if f["kind"] == "outage" and f.get("domain") not in self.domains:
                raise ValueError("An outage needs a declared domain")
            if f["kind"] == "late" and "ms" in f and ("calls" in f or not self.timed):
                raise ValueError("Timed late requests need domains and no calls")
        self.faults = [
            Fault(
                f["kind"],
                "" if f["kind"] == "outage" else f["operation"],
                f.get("agent"),
                f.get("after"),
                f.get("invocation"),
                f.get("chance", 10000),
                f.get("start", 1),
                f.get("end", 256),
                f.get("limit", 256 if f["kind"] == "outage" else 1),
                f.get("value"),
                f.get("ms"),
                f.get("calls", 1) if f["kind"] == "late" and "ms" not in f else None,
                f.get("domain"),
                f.get("until"),
            )
            for f in doc["faults"]
        ]
        self.checks: list[dict[str, Any]] = doc["checks"]
        self.facts = {d["role"]: d for d in doc.get("facts", [])}
        self.sampling = doc.get("sampling")
        self.tolerance = doc.get("tolerance")
        self.confidence = doc.get(
            "confidence", None if self.tolerance is None else 9500
        )
        for check in self.checks:
            if check["kind"] not in (*CHECKS, *FACT_CHECKS, *RELATION_CHECKS):
                raise ValueError(f"The oracle does not decide {check['kind']!r} checks")


def _roles(c: dict[str, Any]) -> list[str]:
    """The fact roles that a check reads, apart from its seal."""
    if "role" in c:
        return [c["role"]]
    return [*c.get("grant", ()), *c.get("consume", ()), *c.get("revoke", ())]


def _decision(
    passed: bool | None, reason: str, fact: int = 0, reference: int = 0
) -> dict[str, Any]:
    stated = {} if passed is None else {"passed": passed}
    return {**stated, "reason": reason, "fact": fact, "reference": reference}


class _Group:
    def __init__(self, size: int) -> None:
        self.size = size
        self.state = ["running"] * size
        self.deferred: list[int] = []
        self.since = [0] * size


@dataclass(frozen=True)
class _Member:
    group: _Group
    index: int


Gen = Iterator[Any]


def validate(script: dict[str, Any]) -> None:
    """Refuse a script outside the language, so the three interpreters agree."""
    _keys(script, {"name", "operations", "steps", "metrics"}, "script")
    if set(script) - {"name", "operations", "steps", "metrics", "handlers"}:
        raise ValueError("Unknown script fields")
    for kind, handler in script.get("handlers", {}).items():
        if kind in (
            "fail",
            "timeout",
            "delay",
            "defer",
            "replace",
            "response_loss",
            "outage",
            "late",
            "redeliver",
        ):
            raise ValueError(f"Cannot register built-in kind {kind!r}")
        if set(handler) - {"effect", "phase", "inside"} or handler.get(
            "effect"
        ) not in ("fail", "continue"):
            raise ValueError(f"Invalid handler {kind!r}")
        _inside(handler.get("inside", []), {"observe"})
        if handler.get("phase", "admit") not in ("admit", "dispatch", "response"):
            raise ValueError(f"Invalid phase for handler {kind!r}")
    for capability in script["operations"].values():
        if capability not in ("read", "write", "call"):
            raise ValueError(f"Unknown capability {capability!r}")
    for spec in script["metrics"].values():
        if not (
            spec == {"size": "ledger"}
            or (set(spec) == {"count"} and isinstance(spec["count"], str))
        ):
            raise ValueError(f"Unknown metric {spec!r}")
    _steps(script["steps"], member=False)
    steps = list(walk(script["steps"]))
    spawned = [step["spawn"] for step in steps if "spawn" in step]
    joined = {step["join"] for step in steps if "join" in step}
    if len(set(spawned)) != len(spawned) or joined - set(spawned):
        raise ValueError("Spawn each task once, and join only tasks a step spawns")
    if spawned and any("wait" in step for step in steps):
        raise ValueError("A script that spawns a task cannot wait on the clock")
    if {step["omit"] for step in steps if "omit" in step} - set(script["metrics"]):
        raise ValueError("Omit only metrics of the script")


def walk(steps: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for step in steps:
        yield step
        for key in ("then", "else", "try", "catch", "inside"):
            if key in step:
                yield from walk(step[key])
        for body in step.get("gather", []):
            yield from walk(body)


SHAPES = {
    "mark": ({"mark"}, {"agent"}),
    "note": ({"note"}, {"agent"}),
    "read": ({"read"}, {"value", "posted", "into", "agent", "unchanged", "inside"}),
    "write": ({"write", "key", "commit"}, {"agent", "inside", "again", "into"}),
    "settle": ({"settle"}, set()),
    "call": ({"call"}, {"agent", "inside"}),
    "observe": ({"observe"}, {*SLOTS, "complete", "times", "states"}),
    "spawn": ({"spawn", "steps"}, set()),
    "join": ({"join"}, set()),
    "attempt": ({"attempt"}, set()),
    "omit": ({"omit"}, set()),
    "set": ({"set", "to"}, set()),
    "count": ({"count"}, set()),
    "if": ({"if", "is", "then"}, {"else"}),
    "try": ({"try", "catch"}, {"kind", "all"}),
    "gather": ({"gather"}, set()),
    "wait": ({"wait"}, set()),
    "expose": ({"expose"}, set()),
}


def _keys(obj: dict[str, Any], required: set[str], where: str) -> None:
    if not required <= set(obj):
        raise ValueError(f"{where} needs {sorted(required - set(obj))}")


def head(step: dict[str, Any]) -> str:
    heads = [k for k in SHAPES if k in step]
    if len(heads) != 1:
        raise ValueError(f"A step needs exactly one of {sorted(SHAPES)}: {step}")
    return heads[0]


def _steps(steps: list[dict[str, Any]], member: bool) -> None:
    for step in steps:
        kind = head(step)
        required, optional = SHAPES[kind]
        _keys(step, required, kind)
        if set(step) - required - optional:
            raise ValueError(f"Unknown keys in {step}")
        if kind == "read" and ("value" in step) == ("posted" in step):
            raise ValueError("A read returns a value or whether a key was posted")
        if kind == "write" and step["commit"] not in ("fresh", "never", "unknown"):
            raise ValueError("A write commits fresh, never or unknown")
        if kind == "write" and "again" in step:
            _again(step["again"])
        if kind == "settle" and step["settle"] is not True:
            raise ValueError("A settle step states true")
        if (
            kind == "read"
            and "unchanged" in step
            and not isinstance(step["unchanged"], bool)
        ):
            raise ValueError("unchanged is boolean")
        if kind == "wait" and (
            not isinstance(step["wait"], int)
            or isinstance(step["wait"], bool)
            or step["wait"] < 0
        ):
            raise ValueError("A wait needs a nonnegative integer duration")
        if kind == "expose" and step["expose"] not in ("applied", "ineffective"):
            raise ValueError("An exposure report is applied or ineffective")
        if kind == "observe":
            _observation(step)
        if kind in ("attempt", "omit") and not isinstance(step[kind], str):
            raise ValueError(f"{kind} names a counter or a metric")
        if kind == "read" and "inside" in step and "unchanged" in step:
            raise ValueError("An unchanged replacement and its read would both report")
        if kind in ("read", "write", "call"):
            more = set() if kind == "read" else {"attempt", "spawn", "join", "settle"}
            _inside(step.get("inside", []), {"observe", *more})
        elif kind == "spawn":
            _inside(step["steps"], {"observe", "settle"})
        if kind == "if":
            _steps(step["then"], member)
            _steps(step.get("else", []), member)
        elif kind == "try":
            _steps(step["try"], member)
            _steps(step["catch"], member)
        elif kind == "gather":
            for body in step["gather"]:
                if not body or not _starts(body[0]):
                    raise ValueError(
                        "A member starts with an operation or a virtual wait"
                    )
                _steps(body, member=True)


def _again(value: Any) -> None:
    if (
        not isinstance(value, dict)
        or value.keys() - {"key", "commit", "when"}
        or not isinstance(value.get("key"), str)
        or value.get("commit") not in ("fresh", "never", "unknown", "raise")
        or not isinstance(value.get("when", ""), str)
    ):
        raise ValueError("Invalid second delivery")


def _inside(steps: list[dict[str, Any]], allowed: set[str]) -> None:
    if any(head(step) not in allowed for step in steps):
        raise ValueError(f"Only {sorted(allowed)} steps can run here")
    _steps(steps, member=False)


def _observation(step: dict[str, Any]) -> None:
    if not isinstance(step["observe"], str):
        raise ValueError("A fact has a role")
    for slot in SLOTS:
        if type(step.get(slot, 0)) is not int or abs(step.get(slot, 0)) >= 2**31:
            raise ValueError("A slot is a 32-bit integer")
    if type(step.get("complete", True)) is not bool:
        raise ValueError("complete is boolean")
    if type(step.get("times", 1)) is not int or not 1 <= step.get("times", 1) <= 64:
        raise ValueError("A step reports its fact 1 to 64 times")
    if step.get("states", "call") not in ("anchor", "call"):
        raise ValueError("A host can only misstate an anchor or a call")


def _starts(step: dict[str, Any]) -> bool:
    kind = head(step)
    if kind in ("read", "write", "call"):
        return True
    return (
        kind == "wait"
        or kind == "try"
        and bool(step["try"])
        and _starts(step["try"][0])
    )


class _Arm:
    def __init__(
        self,
        oracle: Oracle,
        script: dict[str, Any],
        trial: int,
        treatment: bool,
    ) -> None:
        self.m = oracle.mutant
        self.tags = oracle.tags
        self.d = oracle.definition
        self.script = script
        self.trial = trial
        self.treatment = treatment
        self.faults = self.d.faults if treatment else []
        self.events: list[dict[str, Any]] = []
        self.clock = 1 if self.m == "R-TIME-1" and self.d.timed else 0
        self.waits = 0
        self.wake_order = 0
        self.pending_exposures: list[tuple[int, int]] = []
        self.marks: set[str] = set()
        self.calls = 0
        self.counts = [0] * len(self.faults)
        self.hits = [0] * len(self.faults)
        self.held: list[_Request] = []
        self.outages = {
            j: f for j, f in enumerate(self.faults, 1) if f.kind == "outage"
        }
        self.down: dict[int, int] = {}
        self.ended: set[int] = set()
        self.failure = False
        self.ledger: set[str] = set()
        self.vars: dict[str, str] = {}
        self.counters: dict[str, int] = {}
        self.omitted: set[str] = set()
        # The call cap stopped the arm.
        self.capped = False
        self.facts: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        # The calls whose operation has not returned, and the tasks that wait to
        # be joined: their steps and the call whose operation spawned them.
        self.running: set[int] = set()
        self.tasks: dict[str, tuple[list[dict[str, Any]], int]] = {}

    def defect(self) -> Defect:
        self.failure = True
        return Defect()

    def emit(
        self, kind: str, name: str, agent: str, rule: int = 0, **extra: Any
    ) -> None:
        if len(self.events) >= 2048:
            raise Stop
        event: dict[str, Any] = {
            "seq": len(self.events) + 1,
            "kind": kind,
            "name": name,
            "agent": agent,
            "rule": rule,
        }
        if self.d.v3:
            if kind in ("inject", "commit", "unknown", "complete"):
                call = extra["call"]
                if self.m == "R-ATTEMPT-1":
                    call = max(
                        e["seq"]
                        for e in self.events
                        if e["kind"] == "call" and e["name"] == extra["operation"]
                    )
                event["call"] = call
                if kind == "inject":
                    event["stop"] = extra["stop"]
                    event["exposure"] = extra["exposure"]
                self.tags.add("R-ATTEMPT-1")
            if extra.get("gather"):
                event["gather"] = True
        if self.d.timed and self.m != "R-TIME-5":
            event["time"] = self.clock
        if self.d.timed:
            self.tags.update(("R-TIME-1", "R-TIME-5"))
        self.events.append(event)

    # R-SCHED-1..6 and 9: which rules a call selects at entry.
    def enter(self, name: str, agent: str) -> list[int]:
        self.calls += 1
        selected = []
        for j, f in enumerate(self.faults, 1):
            if f.operation != name:
                continue
            if f.agent is not None:
                self.tags.add("R-SCHED-1")
                if f.agent != agent and self.m != "R-SCHED-1":
                    continue
            if f.after is not None:
                self.tags.add("R-SCHED-2")
                if f.after not in self.marks and self.m != "R-SCHED-2":
                    continue
            end = f.end - 1 if self.m == "R-SCHED-4" else f.end
            inside = f.start <= self.calls <= end
            rank = j - 1 if self.m == "R-SCHED-5" else j
            trial = self.trial
            if self.d.sampling is not None and f.chance != 10000:
                self.tags.add("R-SAMPLE-1")
                if self.m == "R-SAMPLE-1" and self.d.sampling == "independent":
                    trial = 1
            draw = (
                self.d.seed + trial * 1009 + rank * 9176 + self.calls * 7919
            ) % 10000
            sampled = draw < f.chance
            if self.m != "R-SCHED-3" or (inside and sampled):
                self.counts[j - 1] += 1
            if f.invocation is not None:
                self.tags.add("R-SCHED-3")
            if (f.start, f.end) != (1, 256):
                self.tags.add("R-SCHED-4")
            if f.chance != 10000:
                self.tags.add("R-SCHED-5")
            if self.hits[j - 1]:
                self.tags.add("R-SCHED-6")
            at_commit = (
                self.d.v3 and f.kind == "response_loss" and self.m != "R-SCHED-9"
            )
            under = self.hits[j - 1] < f.limit or at_commit or self.m == "R-SCHED-6"
            if (
                f.invocation in (None, self.counts[j - 1])
                and inside
                and under
                and sampled
            ):
                selected.append(j)
        return selected

    def lost(self, rules: list[int]) -> int | None:
        at_commit = self.d.v3 and self.m != "R-SCHED-9"
        for j in rules:
            f = self.faults[j - 1]
            if f.kind == "response_loss" and (
                not at_commit or self.hits[j - 1] < f.limit or self.m == "R-SCHED-6"
            ):
                return j
        return None

    def release(self, j: int) -> None:
        del self.down[j]
        self.ended.add(j)
        self.emit("release", self.outages[j].domain, "perturb", j)

    def transitions(self, *, mark: str | None = None, admission: bool = False) -> None:
        """R-OUTAGE-1..4. Decide both lists at one point, in definition order."""
        if not self.outages:
            return
        n = self.calls + 1
        ends, starts = [], []
        for j, f in self.outages.items():
            if j in self.ended:
                continue
            if j in self.down:
                if mark is not None and mark == f.until:
                    self.tags.add("R-OUTAGE-3")
                    ends.append(j)
                if admission:
                    self.tags.add("R-OUTAGE-4")
                    if n > f.end or self.m == "R-OUTAGE-4" and n == f.end:
                        ends.append(j)
                continue
            if f.after is not None:
                self.tags.add("R-OUTAGE-2")
                if f.after not in self.marks and self.m != "R-OUTAGE-2":
                    continue
            if f.start <= n <= f.end:
                starts.append(j)
        order = starts + ends if mark and self.m == "R-OUTAGE-3" else ends + starts
        for j in order:
            if j in self.down:
                self.release(j)
            else:
                self.down[j] = self.clock
                self.emit("outage", self.outages[j].domain, "perturb", j)

    def strike(self, name: str, agent: str, call: int) -> None:
        """R-OUTAGE-5..7. One covering rule, never one per domain."""
        covering = [
            j
            for j, f in self.outages.items()
            if j in self.down and name in self.d.domains[f.domain]
        ]
        if not covering:
            return
        self.tags.update(("R-OUTAGE-5", "R-OUTAGE-6", "R-OUTAGE-7"))
        if self.m != "R-OUTAGE-6":
            self.enter(name, agent)
        else:
            self.calls += 1
        j = covering[-1] if self.m == "R-OUTAGE-5" else covering[0]
        self.emit(
            "inject",
            "outage",
            agent,
            j,
            call=call,
            operation=name,
            stop=True,
            exposure="applied",
        )
        self.hits[j - 1] += 1
        if self.hits[j - 1] == self.outages[j].limit + (self.m == "R-OUTAGE-7"):
            self.release(j)
        raise Injected("outage")

    def delivery(
        self, step: dict[str, Any], call: int, write: dict[str, Any]
    ) -> str | None:
        """Run one action. Its receipt is evidence only when it is recorded."""
        effect = None
        if write["commit"] == "unknown":
            effect = "unknown"
        elif write["commit"] == "fresh" and write["key"] not in self.ledger:
            effect = "commit"
        if effect:
            self.ledger.add(write["key"])
        self.inside(step.get("inside", []), call)
        if effect == "unknown" and not self.d.v3:
            raise self.defect()
        return effect

    def receipt(self, step: dict[str, Any], call: int, effect: str | None) -> None:
        if effect:
            self.emit(
                effect,
                step["write"],
                step.get("agent", "agent"),
                call=call,
                operation=step["write"],
            )

    def complete(self, *, settle: bool = False) -> None:
        """R-LATE-2..7. Only an admission or a settle runs held actions."""
        due = []
        for request in self.held:
            if settle:
                due.append(request)
            elif request.admission is not None:
                self.tags.add("R-LATE-2")
                if self.calls + 1 >= request.admission + (self.m == "R-LATE-2"):
                    due.append(request)
            elif request.time is not None:
                self.tags.add("R-LATE-3")
                if self.clock >= request.time + (self.m == "R-LATE-3"):
                    due.append(request)
        if len(due) > 1:
            self.tags.add("R-LATE-6")
            if self.m != "R-LATE-6":
                due.sort(key=lambda r: r.call)
        for request in due:
            self.tags.add("R-LATE-5")
            self.held.remove(request)
            step, call, injection = request.step, request.call, request.injection
            origin = call
            if self.m == "R-LATE-5":
                origin = max(e["seq"] for e in self.events if e["kind"] == "call")
            self.emit(
                "complete",
                step["write"],
                injection["agent"],
                injection["rule"],
                call=origin,
                operation=step["write"],
            )
            injection["exposure"] = "applied"
            self.running.add(call)
            try:
                self.receipt(step, call, self.delivery(step, call, step))
            finally:
                self.running.discard(call)

    def settle(self, unsafe: bool) -> None:
        if unsafe or self.tasks:
            self.tags.add("R-LATE-8")
            if self.m != "R-LATE-8":
                raise self.defect()
            return
        self.tags.add("R-LATE-4")
        if self.m != "R-LATE-4":
            self.complete(settle=True)

    def hold(self, member: _Member | None, deferrals: list[int]) -> Gen:
        if member is None or not deferrals:
            return
        self.tags.add("R-GATHER-2")
        start = len(self.events)
        yield "defer"
        if self.d.v3 and (
            any(
                e["kind"] not in ("note", "outage", "release")
                for e in self.events[start:]
            )
            or self.m == "R-ATTEMPT-2"
        ):
            for index in deferrals:
                self.events[index]["exposure"] = "applied"

    def operation(
        self, step: dict[str, Any], capability: str, member: _Member | None
    ) -> Iterator[str]:
        name = step[capability]
        agent = step.get("agent", "agent")
        if self.script["operations"].get(name) != capability:
            raise self.defect()
        if member is not None:
            yield "wait"
        cap = self.d.max_calls + (1 if self.m == "R-SCHED-10" else 0)
        if self.calls >= cap or len(self.events) > 2028:
            self.tags.add("R-SCHED-10")
            self.capped = True
            raise Stop
        if self.held and self.outages:
            self.tags.add("R-LATE-9")
        if self.m == "R-LATE-9":
            self.transitions(admission=True)
        if self.held:
            self.complete()
            if len(self.events) > 2028:
                raise Stop
        if self.m != "R-LATE-9":
            self.transitions(admission=True)
        call = len(self.events) + 1
        gathered = member is not None and (
            member.group.size > 1 or self.m == "R-ATTEMPT-3"
        )
        if member is not None and self.d.v3:
            self.tags.add("R-ATTEMPT-3")
        self.emit("call", name, agent, gather=gathered)
        if self.down:
            self.strike(name, agent, call)
        self.running.add(call)
        try:
            return (yield from self.admitted(step, capability, member, call))
        finally:
            self.running.discard(call)

    def admitted(
        self,
        step: dict[str, Any],
        capability: str,
        member: _Member | None,
        call: int,
    ) -> Iterator[str]:
        name = step[capability]
        agent = step.get("agent", "agent")
        rules = self.enter(name, agent)
        before = [j for j in rules if self.faults[j - 1].kind != "response_loss"]
        if len(before) > 1:
            self.tags.add("R-SCHED-7")
        deferrals: list[int] = []
        redelivery = None
        for n, j in enumerate(before):
            f = self.faults[j - 1]
            if self.m == "R-SCHED-7" and n:
                break
            handler = self.script.get("handlers", {}).get(f.kind)
            custom = handler is not None
            if (
                self.m == "R-CUSTOM-1"
                and custom
                and handler.get("phase", "admit") == "response"
            ):
                continue
            self.hits[j - 1] += 1
            self.emit(
                "inject",
                f.kind,
                agent,
                j,
                call=call,
                operation=name,
                stop=f.kind not in ("delay", "defer", "redeliver") and not custom,
                exposure="ineffective"
                if f.kind in ("defer", "late", "redeliver")
                else "unknown"
                if custom
                else "applied",
            )
            if f.kind == "late":
                self.tags.update(("R-LATE-1", "R-LATE-7"))
                injection = self.events[-1]
                if self.m == "R-LATE-7":
                    injection["exposure"] = "applied"
                self.held.append(
                    _Request(
                        step,
                        call,
                        injection,
                        self.calls + f.calls if f.calls is not None else None,
                        self.clock + f.ms if f.ms is not None else None,
                    )
                )
                yield from self.hold(member, deferrals)
                raise Injected("late" if self.m == "R-LATE-1" else "timeout")
            if f.kind == "redeliver":
                self.tags.add("R-REDELIVER-1")
                redelivery = self.events[-1]
                if self.m == "R-REDELIVER-1":
                    redelivery["exposure"] = "applied"
            if custom:
                self.tags.update(("R-CUSTOM-2", "R-CUSTOM-3", "R-CUSTOM-4"))
                if handler.get("phase", "admit") == "response":
                    self.tags.add("R-CUSTOM-1")
                self.inside(handler.get("inside", []), call)
                if handler["effect"] == "fail":
                    self.events[-1]["stop"] = True
                    self.events[-1]["exposure"] = "applied"
                    yield from self.hold(member, deferrals)
                    raise Injected(f.kind)
                self.events[-1]["stop"] = False
                self.vars[f.kind] = "yes"
                self.pending_exposures.append((len(self.events) - 1, j))
                if self.m == "R-CUSTOM-2":
                    break
                if self.m == "R-CUSTOM-3":
                    self.events[-1]["stop"] = True
                    self.events[-1]["exposure"] = "applied"
                    yield from self.hold(member, deferrals)
                    raise Injected(f.kind)
                if self.m == "R-CUSTOM-4":
                    self.events[-1]["exposure"] = "applied"
            if f.kind == "defer":
                if self.d.v3:
                    self.tags.add("R-ATTEMPT-2")
                deferrals.append(len(self.events) - 1)
            elif f.kind == "replace":
                if self.d.v3 and step.get("unchanged") and f.value == step.get("value"):
                    self.tags.add("R-CUSTOM-6")
                    if self.m != "R-CUSTOM-6":
                        self.events[-1]["stop"] = False
                        self.events[-1]["exposure"] = "ineffective"
                        continue
                yield from self.hold(member, deferrals)
                self.inside(step.get("inside", []), call)
                return f.value
            elif f.kind in TERMINAL:
                yield from self.hold(member, deferrals)
                raise Injected(f.kind)
            if f.kind == "delay" and f.ms is not None and self.d.timed:
                self.tags.update(("R-TIME-1", "R-TIME-2", "R-TIME-5"))
                if self.m == "R-TIME-2":
                    continue
                if member is not None and member.group.size > 1:
                    yield ("sleep", f.ms)
                else:
                    self._advance_clock(f.ms)
        yield from self.hold(member, deferrals)
        if capability == "read":
            posted = "yes" if step.get("posted") in self.ledger else "no"
            self.inside(step.get("inside", []), call)
            return posted if "posted" in step else step["value"]
        if capability == "call":
            self.inside(step.get("inside", []), call)
            return None

        first = self.delivery(step, call, step)
        reply = step["key"]
        second = None
        if redelivery is not None:
            self.tags.update(("R-REDELIVER-2", "R-REDELIVER-3", "R-REDELIVER-5"))
            redelivery["exposure"] = "applied"
            if self.m == "R-REDELIVER-3":
                self.receipt(step, call, first)
            again = step.get("again", step)
            if "when" in again and self.vars.get(again["when"]) != "yes":
                again = step
            if again["commit"] == "raise":
                self.tags.add("R-REDELIVER-6")
                if self.m == "R-REDELIVER-6":
                    raise self.defect()
            elif self.m != "R-REDELIVER-2":
                second = self.delivery(step, call, again)
                if self.m == "R-REDELIVER-5":
                    reply = again["key"]
        if redelivery is None or self.m != "R-REDELIVER-3":
            self.receipt(step, call, first)
        self.receipt(step, call, second)
        committed = "commit" in (first, second)
        if any(self.faults[j - 1].kind == "response_loss" for j in rules):
            self.tags.update(("R-SCHED-8", "R-SCHED-9"))
            if redelivery is not None:
                self.tags.add("R-REDELIVER-4")
                if self.m == "R-REDELIVER-4" and second == "unknown":
                    committed = False
        if committed or self.m == "R-SCHED-8":
            lost = self.lost(rules)
            if lost is not None:
                self.hits[lost - 1] += 1
                self.emit(
                    "inject",
                    "response_loss",
                    agent,
                    lost,
                    call=call,
                    operation=name,
                    stop=True,
                    exposure="applied",
                )
                raise Injected("response_loss")
        return reply

    def block(self, steps: list[dict[str, Any]], member: _Member | None) -> Gen:
        for step in steps:
            yield from self.step(step, member)

    def step(self, step: dict[str, Any], member: _Member | None) -> Gen:
        kind = head(step)
        agent = step.get("agent", "agent")
        if kind == "mark":
            self.emit("mark", step["mark"], agent)
            self.marks.add(step["mark"])
            self.transitions(mark=step["mark"])
        elif kind == "note":
            self.emit("note", step["note"], agent)
        elif kind in ("read", "write", "call"):
            result = yield from self.operation(step, kind, member)
            if "into" in step:
                self.vars[step["into"]] = result
        elif kind == "settle":
            self.settle(member is not None)
        elif kind == "set":
            self.vars[step["set"]] = step["to"]
        elif kind == "count":
            self.counters[step["count"]] = self.counters.get(step["count"], 0) + 1
        elif kind == "if":
            chosen = (
                step["then"]
                if self.vars.get(step["if"]) == step["is"]
                else step.get("else", [])
            )
            yield from self.block(chosen, member)
        elif kind == "try":
            try:
                yield from self.block(step["try"], member)
            except Injected as signal:
                if "kind" in step:
                    self.vars[step["kind"]] = signal.kind
                yield from self.block(step["catch"], member)
            except Defect:
                if not step.get("all"):
                    raise
                yield from self.block(step["catch"], member)
        elif kind == "gather":
            if member is not None:
                raise self.defect()
            self.gather(step["gather"])
        elif kind == "wait":
            self.tags.update(("R-TIME-1", "R-TIME-2", "R-TIME-4", "R-TIME-5"))
            self.waits += 1
            if self.waits > 4096:
                raise Stop
            if not self.d.timed:
                raise self.defect()
            if self.m == "R-TIME-2":
                return
            if member is not None:
                yield ("sleep", step["wait"])
            else:
                self._advance_clock(step["wait"])
            if self.clock > self.d.deadline_ms:
                self.tags.add("R-TIME-4")
                if self.m == "R-TIME-4":
                    raise Stop
        elif kind in ("observe", "attempt", "spawn", "join"):
            self.inside([step], 0)
        elif kind == "omit":
            self.omitted.add(step["omit"])
        elif kind == "expose":
            self.tags.update(("R-CUSTOM-4", "R-CUSTOM-5"))
            if len(self.pending_exposures) > 1:
                self.tags.add("R-CUSTOM-5")
            if not self.pending_exposures:
                raise self.defect()
            index, _ = self.pending_exposures.pop(0)
            self.events[index]["exposure"] = step["expose"]
            if self.m == "R-CUSTOM-4":
                self.events[index]["exposure"] = "unknown"
            elif self.m == "R-CUSTOM-5" and self.pending_exposures:
                wrong, _ = self.pending_exposures[0]
                self.events[index]["exposure"], self.events[wrong]["exposure"] = (
                    self.events[wrong]["exposure"],
                    self.events[index]["exposure"],
                )

    def inside(self, steps: list[dict[str, Any]], call: int) -> None:
        """Run the steps of code that ``call``'s operation runs, or that no
        operation runs (0)."""
        for step in steps:
            kind = head(step)
            if kind == "observe":
                for _ in range(step.get("times", 1)):
                    self.observe(step, call)
            elif kind == "settle":
                self.settle(True)
            elif kind == "attempt":
                self.counters[step["attempt"]] = call
            elif kind == "spawn":
                self.tasks[step["spawn"]] = step["steps"], call
            elif step["join"] in self.tasks:
                self.inside(*self.tasks.pop(step["join"]))

    # R-FACT-1..9: what the runtime records of a fact that a host reports from
    # code that belongs to ``call``, or to none.
    def observe(self, step: dict[str, Any], call: int) -> None:
        role = step["observe"]
        slots = {slot: step.get(slot, 0) for slot in SLOTS}
        complete = step.get("complete", True)
        if "states" in step:
            self.tags.add("R-FACT-2")
            if self.m != "R-FACT-2":
                raise self.defect()
        tops = {slot: 1_000_000 if slot == "value" else 255 for slot in SLOTS}
        if not re.fullmatch("[A-Za-z][A-Za-z0-9_.-]{0,63}", role) or any(
            not 0 <= slots[slot] <= tops[slot] for slot in SLOTS
        ):
            raise self.defect()
        self.tags.add("R-FACT-1")
        if not self.d.facts:
            return
        self.tags.add("R-FACT-3")
        declared = self.d.facts.get(role)
        most = FACT_LIMIT + (self.m == "R-FACT-3")
        if declared is None or len(self.facts) >= most:
            raise self.defect()
        reported = {fact["role"] for fact in self.facts}
        if declared.get("seal"):
            self.tags.add("R-FACT-4")
            if any(slots.values()) or (role in reported and self.m != "R-FACT-4"):
                raise self.defect()
        else:
            self.tags.add("R-FACT-5")
            for slot, value in slots.items():
                if slot not in declared and self.m == "R-FACT-5":
                    continue
                low, high = declared.get(slot, (0, 0))
                if not low <= value <= high:
                    raise self.defect()
            if not complete:
                raise self.defect()
            closing = {c.get("closed") for c in self.d.checks if role in _roles(c)}
            if any(self.d.facts[other].get("seal") for other in reported):
                self.tags.add("R-FACT-6")
            if closing & reported and self.m != "R-FACT-6":
                raise self.defect()
        self.tags.add("R-FACT-7")
        anchor = len(self.events) + (self.m == "R-FACT-7")
        if call in self.running:
            self.tags.add("R-FACT-8")
            if self.m == "R-FACT-8":
                call = max(e["seq"] for e in self.events if e["kind"] == "call")
        else:
            self.tags.add("R-FACT-9")
            if self.m != "R-FACT-9":
                call = 0
        self.facts.append(
            {
                "role": role,
                **slots,
                "complete": complete,
                "anchor": anchor,
                "call": call,
            }
        )

    # R-FACT-10: whether the history a check reads is complete, and its seal's
    # number.
    def history(self, c: dict[str, Any]) -> tuple[bool, int]:
        if "closed" not in c:
            return True, 0
        self.tags.add("R-FACT-10")
        for n, fact in enumerate(self.facts, 1):
            if fact["role"] == c["closed"]:
                return fact["complete"] or self.m == "R-FACT-10", n
        return False, 0

    def decide(self, c: dict[str, Any]) -> dict[str, Any]:
        """The decision of a fact check, as a record states it."""
        decision = {
            "count": self.count,
            "permits": self.permits,
            "reconciled": self.reconciled,
        }[c["kind"]](c, *self.history(c))
        self.decisions.append(decision)
        return decision

    # R-FACT-11 and 12.
    def count(self, c: dict[str, Any], closed: bool, seal: int) -> dict[str, Any]:
        groups: dict[tuple[int, ...], list[int]] = {}
        total = 0
        for n, fact in enumerate(self.facts, 1):
            if fact["role"] != c["role"]:
                continue
            total += 1
            group = groups.setdefault(tuple(fact[s] for s in c.get("per", ())), [])
            group.append(n)
            if "max" in c and len(group) > c["max"]:
                self.tags.add("R-FACT-11")
                if self.m == "R-FACT-11" and not closed:
                    return _decision(None, "open", seal)
                return _decision(False, "excess", n, group[0] if group[0] != n else 0)
        self.tags.add("R-FACT-12")
        least = c.get("min", 0) + (self.m == "R-FACT-12" and "min" in c)
        if not closed and ("max" in c or total < least):
            return _decision(None, "open", seal)
        if total < least:
            return _decision(False, "short", seal)
        return _decision(True, "ok")

    # R-FACT-13 and 14.
    def permits(self, c: dict[str, Any], closed: bool, seal: int) -> dict[str, Any]:
        available: dict[tuple[int, ...], int] = {}
        last: dict[tuple[int, ...], int] = {}
        for n, fact in enumerate(self.facts, 1):
            role = fact["role"]
            if role not in _roles(c):
                continue
            key = tuple(fact[s] for s in c.get("scope", ()))
            held = available.get(key, 0)
            self.tags.add("R-FACT-13")
            if role in c["grant"]:
                available[key] = held + 1
            elif role in c["consume"] and held:
                available[key] = held - 1
            elif role in c["consume"]:
                self.tags.add("R-FACT-14")
                if not closed and self.m != "R-FACT-14":
                    return _decision(None, "open", n)
                if key not in last:
                    return _decision(False, "unauthorized", n)
                before = self.facts[last[key] - 1]["role"]
                reason = "revoked" if before in c.get("revoke", ()) else "exhausted"
                return _decision(False, reason, n, last[key])
            else:
                available[key] = max(held - 1, 0) if self.m == "R-FACT-13" else 0
            last[key] = n
        self.tags.add("R-FACT-14")
        return _decision(True, "ok") if closed else _decision(None, "open", seal)

    def effects(self, operation: str) -> dict[str, set[int]]:
        """The calls of ``operation`` that committed and those whose effect is
        unknown."""
        effects: dict[str, set[int]] = {"commit": set(), "unknown": set()}
        for event in self.events:
            if event["kind"] in effects and event["name"] == operation:
                effects[event["kind"]].add(event["call"])
        return effects

    # R-FACT-15 and 16.
    def reconciled(self, c: dict[str, Any], closed: bool, seal: int) -> dict[str, Any]:
        effects = self.effects(c["operation"])
        named = set()
        for n, fact in enumerate(self.facts, 1):
            if fact["role"] != c["role"]:
                continue
            self.tags.add("R-FACT-15")
            call = fact["call"]
            if not call:
                return _decision(False, "unobserved", n)
            if self.events[call - 1]["name"] != c["operation"]:
                return _decision(False, "foreign", n)
            if (
                call not in effects["commit"] | effects["unknown"]
                and self.m != "R-FACT-15"
            ):
                return _decision(False, "uncommitted", n)
            named.add(call)
        self.tags.add("R-FACT-16")
        if closed and effects["commit"] - named:
            return _decision(False, "unposted", seal)
        if not closed or (effects["unknown"] and self.m != "R-FACT-16"):
            return _decision(None, "open", seal)
        return _decision(True, "ok")

    # R-REL-1..3.
    def relation(self, c: dict[str, Any], metrics: dict[str, int]) -> bool | None:
        if c["metric"] not in metrics or c["reference"] not in metrics:
            self.tags.add("R-REL-3")
            if self.m != "R-REL-3":
                return None
        equal = metrics.get(c["metric"], 0) == metrics.get(c["reference"], 0)
        if c["kind"] == "changed":
            self.tags.add("R-REL-2")
            if self.treatment:
                return not equal or (False if self.m == "R-REL-2" else None)
            return equal
        self.tags.add("R-REL-1")
        return equal or (None if self.m == "R-REL-1" else False)

    # R-REL-5..7.
    def committed(self, c: dict[str, Any], metrics: dict[str, int]) -> bool | None:
        effects = self.effects(c["operation"])
        commits, unknown = effects["commit"], effects["unknown"]
        named = metrics.get(c["metric"])
        if named is None:
            self.tags.add("R-REL-6")
            return None
        if named in commits or not (named or commits or unknown):
            self.tags.add("R-REL-5")
            return self.m != "R-REL-5" or not commits or named == max(commits)
        if named in unknown or not (named or commits):
            self.tags.add("R-REL-6")
            return True if self.m == "R-REL-6" and not named else None
        self.tags.add("R-REL-7")
        return None if self.m == "R-REL-7" and named else False

    # R-REL-8.
    def made(self, c: dict[str, Any]) -> int:
        """The calls that a calls check counts."""
        self.tags.add("R-REL-8")
        ended = {
            e["call"]
            for e in self.events
            if self.m == "R-REL-8" and e["kind"] == "inject" and e["stop"]
        }
        return sum(
            e["kind"] == "call"
            and e["name"] == c["operation"]
            and c.get("agent") in (None, e["agent"])
            and e["seq"] not in ended
            for e in self.events
        )

    def _advance_clock(self, ms: int) -> None:
        if not self.d.timed:
            return
        target = self.clock + ms
        self.tags.add("R-TIME-5")
        if target > 86_400_000:
            raise Stop
        pending = []
        for j, start in self.down.items():
            duration = self.outages[j].ms
            if duration is not None and start + duration <= target:
                self.tags.add("R-OUTAGE-8")
                pending.append((start + duration, j))
        for at, j in sorted(
            pending, key=lambda x: (x[0], -x[1] if self.m == "R-OUTAGE-8" else x[1])
        ):
            self.clock = at
            self.release(j)
        self.clock = target

    # R-GATHER-1..4: one member runs at a time once every member has reached
    # its first operation, so the order never depends on timing.
    def gather(self, bodies: list[list[dict[str, Any]]]) -> None:
        group = _Group(len(bodies))
        runs = [self.block(body, _Member(group, i)) for i, body in enumerate(bodies)]
        errors: dict[int, Exception] = {}
        raised: list[int] = []
        clock = [0]
        sleepers: dict[int, tuple[int, int]] = {}

        def advance(i: int) -> None:
            try:
                request = next(runs[i])
            except StopIteration:
                group.state[i] = "done"
                return
            except (Injected, Defect) as error:
                group.state[i] = "done"
                errors[i] = error
                raised.append(i)
                return
            if isinstance(request, tuple) and request[0] == "sleep":
                self.tags.update(("R-TIME-1", "R-TIME-3", "R-TIME-5"))
                self.waits += 1
                if self.waits > 4096:
                    raise Stop
                if not self.d.timed:
                    raise self.defect()
                self.wake_order += 1
                wake = self.clock + request[1]
                if wake > 86_400_000:
                    raise Stop
                sleepers[i] = (wake, self.wake_order)
                group.state[i] = "sleeping"
                return
            clock[0] += 1
            group.since[i] = clock[0]
            group.state[i] = "waiting" if request == "wait" else "deferred"
            if request == "defer":
                group.deferred.append(i)

        for i in range(group.size):
            advance(i)
        while True:
            waiting = [i for i, s in enumerate(group.state) if s == "waiting"]
            if group.deferred and (
                (not waiting and not sleepers) or self.m == "R-GATHER-2"
            ):
                if len(group.deferred) > 1:
                    self.tags.add("R-GATHER-3")
                i = group.deferred.pop(-1 if self.m == "R-GATHER-3" else 0)
            elif waiting:
                if len(waiting) > 1:
                    self.tags.add("R-GATHER-1")
                if self.m == "R-GATHER-1":
                    i = min(waiting, key=lambda w: group.since[w])
                else:
                    i = waiting[0]
            elif sleepers:
                self.tags.update(("R-TIME-1", "R-TIME-3", "R-TIME-5"))
                i = min(
                    sleepers,
                    key=lambda member: (
                        (sleepers[member][0], sleepers[member][1])
                        if self.m != "R-TIME-3"
                        else (sleepers[member][0], -sleepers[member][1])
                    ),
                )
                wake, _ = sleepers.pop(i)
                self._advance_clock(wake - self.clock)
                group.state[i] = "running"
                advance(i)
                continue
            else:
                break
            group.state[i] = "running"
            advance(i)
        if raised:
            self.tags.add("R-GATHER-4")
            first = raised[0] if self.m == "R-GATHER-4" else min(raised)
            raise errors[first]

    def metrics(self) -> dict[str, int]:
        out = {}
        for name, spec in self.script["metrics"].items():
            if name in self.omitted:
                continue
            out[name] = (
                len(self.ledger)
                if "size" in spec
                else self.counters.get(spec["count"], 0)
            )
        return out

    def run(self, *, stopped: bool = False) -> dict[str, Any]:
        metrics: dict[str, int] = {}
        try:
            if self.outages:
                self.tags.add("R-OUTAGE-1")
                if self.m != "R-OUTAGE-1":
                    self.transitions()
            if stopped:
                raise Stop
            for _ in self.block(self.script["steps"], None):
                raise AssertionError("Only a member waits for its turn")
            if self.tasks:
                # A host joins every task it spawned before it returns.
                raise self.defect()
            metrics = self.metrics()
            outcome, issues = self.evaluate(metrics)
        except Stop:
            # R-REL-9 and 10: what a capped arm that broke a calls check shows.
            broken = [
                f"check-{n}"
                for n, c in enumerate(self.d.checks, 1)
                if c["kind"] == "calls" and self.capped and self.made(c) > c["max"]
            ]
            metrics = {}
            if broken:
                self.tags.add("R-REL-10" if self.failure else "R-REL-9")
            if broken and not self.failure:
                named = broken[:1] if self.m == "R-REL-9" else broken
                outcome, issues = "Failed", [*named, "exhausted"]
            else:
                self.tags.add("R-OUT-7")
                outcome, issues = "Aborted", ["aborted"]
        except Injected:
            self.tags.add("R-OUT-6")
            if self.m == "R-OUT-6":
                outcome, issues = "Infrastructure Error", ["infrastructure"]
            else:
                outcome, issues = "Failed", ["unhandled"]
            metrics = {}
        except Defect:
            outcome, issues, metrics = "Infrastructure Error", ["infrastructure"], {}
        if self.failure and outcome != "Aborted":
            self.tags.add("R-OUT-7")
            if self.m != "R-OUT-7":
                outcome, issues, metrics = (
                    "Infrastructure Error",
                    ["infrastructure"],
                    {},
                )
        row = {
            "trial": self.trial,
            "arm": "treatment" if self.treatment else "control",
            "outcome": outcome,
            "issues": issues,
            "metrics": metrics,
            "events": self.events,
        }
        if self.d.facts:
            self.tags.add("R-FACT-1")
            decided = outcome not in (
                "Aborted",
                "Infrastructure Error",
            ) and issues[-1:] not in (["unhandled"], ["exhausted"])
            kept = decided or self.m == "R-FACT-1"
            row["facts"] = self.facts if kept else []
            row["decisions"] = self.decisions if decided else []
        return row

    def check(self, c: dict[str, Any], metrics: dict[str, int]) -> bool | None:
        kind = c["kind"]
        if kind in FACT_CHECKS:
            # R-FACT-17: a failed decision fails the check and an unknown one
            # leaves it missing.
            passed = self.decide(c).get("passed")
            self.tags.add("R-FACT-17")
            return True if passed is None and self.m == "R-FACT-17" else passed
        if kind in ("agrees", "changed"):
            return self.relation(c, metrics)
        if kind == "committed":
            return self.committed(c, metrics)
        if kind == "calls":
            return self.made(c) <= c["max"]
        if "arm" in c:
            self.tags.add("R-REL-4")
            if self.treatment:
                seen = self.m != "R-REL-4" or c["metric"] in metrics
                return True if seen else None
        if kind in ("max", "min"):
            if c["metric"] not in metrics:
                self.tags.add("R-OUT-4")
                if self.m != "R-OUT-4":
                    return None
            self.tags.add("R-OUT-3")
            value = metrics.get(c["metric"], 0)
            if kind == "min":
                return value >= c["limit"]
            return value < c["limit"] if self.m == "R-OUT-3" else value <= c["limit"]
        notes = self.m == "R-OUT-2"
        marks = [
            e["name"] if e["kind"] == "mark" else ""
            for e in self.events
            if notes or e["kind"] != "note"
        ]
        if kind == "require":
            self.tags.add("R-OUT-1")
            return c["event"] in marks
        ready = False
        for pos, mark in enumerate(marks):
            if mark == c["event"]:
                if kind == "before" and not ready:
                    return False
                if (
                    kind == "within"
                    and c["then"] not in marks[pos + 1 : pos + 1 + c["steps"]]
                ):
                    return False
            if mark == c.get("prior"):
                ready = True
            if mark == c.get("reset") and self.m != "R-OUT-1":
                ready = False
        self.tags.add("R-OUT-2" if kind == "within" else "R-OUT-1")
        return True

    def evaluate(self, metrics: dict[str, int]) -> tuple[str, list[str]]:
        checks: list[str] = []
        verdicts = []
        for n, c in enumerate(self.d.checks, 1):
            result = self.check(c, metrics)
            verdicts.append(result)
            if result is False:
                checks.append(f"check-{n}")
            elif result is None:
                checks.append(f"missing-{n}")
        missed: list[str] = []
        if self.treatment:
            hit = {e["rule"] for e in self.events if e["kind"] == "inject"}
            applied = {
                e["rule"]
                for e in self.events
                if e["kind"] == "inject" and e.get("exposure", "applied") == "applied"
            }
            if self.outages:
                self.tags.add("R-OUTAGE-9")
                if self.m == "R-OUTAGE-9":
                    opened = {e["rule"] for e in self.events if e["kind"] == "outage"}
                    hit.update(opened)
                    applied.update(opened)
            for n in range(1, len(self.faults) + 1):
                if n not in hit:
                    missed.append(f"miss-{n}")
                elif n not in applied:
                    missed.append(f"unexposed-{n}")
        if checks or missed:
            self.tags.add("R-OUT-5")
        if self.m == "R-OUT-5" and missed:
            return "Not Exercised", missed + checks
        issues = checks + missed
        if False in verdicts:
            return "Failed", issues
        if None in verdicts:
            return "Inconclusive", issues
        return ("Not Exercised" if issues else "Passed"), issues


class Oracle:
    """The run a definition gives a script, with at most one rule mutated."""

    def __init__(self, definition: dict[str, Any], mutant: str | None = None) -> None:
        if mutant is not None and mutant not in RULES:
            raise ValueError(f"Unknown rule {mutant}")
        self.definition = Definition(definition)
        self.mutant = mutant
        self.tags: set[str] = set()

    def rows(
        self,
        script: dict[str, Any],
        *,
        controls_only: bool = False,
        second: dict[str, Any] | None = None,
        stopped: bool = False,
    ) -> list[dict[str, Any]]:
        """A search runs only controls for its baseline and can vary trial two."""
        validate(script)
        if second is not None:
            validate(second)
        rows: list[dict[str, Any]] = []
        for trial in range(1, self.definition.trials + 1):
            workload = second if trial == 2 and second is not None else script
            for treatment in (False,) if controls_only else (False, True):
                row = _Arm(self, workload, trial, treatment).run(stopped=stopped)
                rows.append(row)
                if row["outcome"] in ("Aborted", "Infrastructure Error"):
                    return rows
                if row["issues"][-1:] == ["exhausted"]:
                    self.tags.add("R-REL-10")
                    if self.mutant == "R-REL-10":
                        return rows
                if not treatment and row["outcome"] != "Passed":
                    self.tags.add("R-OUT-8")
                    if self.mutant != "R-OUT-8":
                        break
        return rows

    def run(
        self, script: dict[str, Any], *, second: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        rows = self.rows(script, second=second)
        verdict = self.verdict(rows)
        sampling = self.definition.sampling
        if sampling is not None:
            self.tags.add("R-SAMPLE-2")
        if sampling != "independent" and (
            sampling is None or self.mutant != "R-SAMPLE-2"
        ):
            return {"verdict": verdict, "results": rows}
        assurance = self.assurance(rows, verdict)
        self.tags.add("R-SAMPLE-9")
        if self.mutant != "R-SAMPLE-9":
            verdict = assurance["verdict"]
        return {"verdict": verdict, "assurance": assurance, "results": rows}

    # R-SAMPLE-4 and 5: whether a treatment counts.
    def evaluated(self, row: dict[str, Any]) -> bool:
        if row["arm"] != "treatment":
            return False
        if row["issues"][-1:] in (["unhandled"], ["exhausted"]):
            self.tags.add("R-SAMPLE-5")
            applied = {
                e["rule"]
                for e in row["events"]
                if e["kind"] == "inject" and e["exposure"] == "applied"
            }
            every = len(applied) == len(self.definition.faults)
            return every or self.mutant == "R-SAMPLE-5"
        if row["outcome"] not in ("Passed", "Failed"):
            return False
        self.tags.add("R-SAMPLE-4")
        checks = all(issue.startswith("check-") for issue in row["issues"])
        return checks or self.mutant == "R-SAMPLE-4"

    # R-SAMPLE-3.
    def required(self) -> int | None:
        bound, confidence = self.definition.tolerance, self.definition.confidence
        self.tags.add("R-SAMPLE-3")
        if bound is None:
            return None
        n = 1
        while True:
            # The chance that n trials show no failure, against the chance left.
            survive = (10000 - bound) ** n * 10000
            left = (10000 - confidence) * 10000**n
            if survive < left or (survive == left and self.mutant != "R-SAMPLE-3"):
                return n
            n += 1

    # R-SAMPLE-6..8.
    def assurance(self, rows: list[dict[str, Any]], arms: str) -> dict[str, Any]:
        d = self.definition
        counted = [row for row in rows if self.evaluated(row)]
        self.tags.add("R-SAMPLE-6")
        judged = rows if self.mutant == "R-SAMPLE-6" else counted
        failed = sum(row["outcome"] == "Failed" for row in judged)
        required = self.required()
        few = required is not None and len(counted) < required
        verdict: str
        reason: str | None
        if arms == "violation" and (failed or self.mutant != "R-SAMPLE-7"):
            self.tags.add("R-SAMPLE-7")
            verdict, reason = "violation", "failure"
        else:
            self.tags.add("R-SAMPLE-8")
            verdict = "incomplete"
            if few and self.mutant == "R-SAMPLE-8":
                reason = "too_few"
            elif arms != "passed":
                reason = "attrition"
            elif required is None:
                reason = "no_tolerance"
            elif few:
                reason = "too_few"
            else:
                verdict, reason = "passed", None
        return {
            "bound": d.tolerance,
            "confidence": d.confidence,
            "evaluated": len(counted),
            "failed": failed,
            "required": required,
            "verdict": verdict,
            "reason": reason,
        }

    def verdict(self, rows: list[dict[str, Any]]) -> str:
        self.tags.add("R-OUT-9")
        if (
            rows
            and len(rows) == 2 * self.definition.trials
            and all(
                r["outcome"] == "Passed"
                and (r["arm"] == "control" or any(e["rule"] for e in r["events"]))
                for r in rows
            )
        ):
            return "passed"
        if any(
            r["outcome"] == "Failed"
            and (r["arm"] == "treatment" or self.mutant != "R-OUT-9")
            for r in rows
        ):
            return "violation"
        return "incomplete"


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))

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
- ``{"write": op, "key": key, "commit": "fresh"|"never", "agent"?}``: ``fresh``
  posts ``key`` and reports a commit when it was not posted before.
- ``{"call": op, "agent"?}``
- ``{"set": var, "to": label}``, ``{"count": counter}``
- ``{"if": var, "is": label, "then": [...], "else"?: [...]}``
- ``{"try": [...], "catch": [...], "kind"?: var, "all"?: true}``: catches an
  injected signal (and with ``all`` any other error but a stop) and stores its
  kind in ``var``.
- ``{"gather": [[...], ...]}``: every member starts with an operation, or a try
  that starts with one, so no mark depends on timing.

An operation the script does not register, or calls through another
capability, is a host defect.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

V1 = "perturb.dev/v1"
V3 = "perturb.dev/v3alpha1"
TERMINAL = ("fail", "timeout", "replace")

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
    "R-SCHED-9": "a v3alpha1 response_loss checks its limit at entry, as in v1",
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
    "R-OUT-1": "before ignores its reset mark",
    "R-OUT-2": "within counts notes",
    "R-OUT-3": "max passes only below its limit",
    "R-OUT-4": "a missing metric counts as zero",
    "R-OUT-5": "a missed rule outranks a violated or missing check",
    "R-OUT-6": "an unhandled injected signal is an Infrastructure Error",
    "R-OUT-7": "a defect that the scenario caught is forgotten",
    "R-OUT-8": "a treatment runs after a control that did not pass",
    "R-OUT-9": "a Failed control does not make the run a violation",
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


class Definition:
    def __init__(self, doc: dict[str, Any]) -> None:
        self.version = doc["apiVersion"]
        if self.version not in (V1, V3):
            raise ValueError(f"The oracle reads {V1} and {V3}, not {self.version}")
        self.v3 = self.version == V3
        self.trials = doc["trials"]
        self.seed = doc["seed"]
        self.max_calls = doc.get("max_calls", 64)
        self.timed = "domains" in doc
        self.deadline_ms = doc.get("deadline_ms", 300000)
        self.faults = [
            Fault(
                f["kind"],
                f["operation"],
                f.get("agent"),
                f.get("after"),
                f.get("invocation"),
                f.get("chance", 10000),
                f.get("start", 1),
                f.get("end", 256),
                f.get("limit", 1),
                f.get("value"),
                f.get("ms"),
            )
            for f in doc["faults"]
        ]
        self.checks: list[dict[str, Any]] = doc["checks"]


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
        if set(handler) - {"effect", "phase"} or handler.get("effect") not in (
            "fail",
            "continue",
        ):
            raise ValueError(f"Invalid handler {kind!r}")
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


SHAPES = {
    "mark": ({"mark"}, {"agent"}),
    "note": ({"note"}, {"agent"}),
    "read": ({"read"}, {"value", "posted", "into", "agent", "unchanged"}),
    "write": ({"write", "key", "commit"}, {"agent"}),
    "call": ({"call"}, {"agent"}),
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
        if kind == "write" and step["commit"] not in ("fresh", "never"):
            raise ValueError("A write commits fresh or never")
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
        self.failure = False
        self.ledger: set[str] = set()
        self.vars: dict[str, str] = {}
        self.counters: dict[str, int] = {}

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
            if kind in ("inject", "commit"):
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
            draw = (
                self.d.seed + self.trial * 1009 + rank * 9176 + self.calls * 7919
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

    def hold(self, member: _Member | None, deferrals: list[int]) -> Gen:
        if member is None or not deferrals:
            return
        self.tags.add("R-GATHER-2")
        start = len(self.events)
        yield "defer"
        if self.d.v3 and (
            any(e["kind"] != "note" for e in self.events[start:])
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
            raise Stop
        call = len(self.events) + 1
        gathered = member is not None and (
            member.group.size > 1 or self.m == "R-ATTEMPT-3"
        )
        if member is not None and self.d.v3:
            self.tags.add("R-ATTEMPT-3")
        self.emit("call", name, agent, gather=gathered)
        rules = self.enter(name, agent)
        before = [j for j in rules if self.faults[j - 1].kind != "response_loss"]
        if len(before) > 1:
            self.tags.add("R-SCHED-7")
        deferrals: list[int] = []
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
                stop=f.kind not in ("delay", "defer") and not custom,
                exposure="ineffective"
                if f.kind == "defer"
                else "unknown"
                if custom
                else "applied",
            )
            if custom:
                self.tags.update(("R-CUSTOM-2", "R-CUSTOM-3", "R-CUSTOM-4"))
                if handler.get("phase", "admit") == "response":
                    self.tags.add("R-CUSTOM-1")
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
            if "posted" in step:
                return "yes" if step["posted"] in self.ledger else "no"
            return step["value"]
        if capability == "call":
            return None
        committed = False
        if step["commit"] == "fresh":
            committed = step["key"] not in self.ledger
            self.ledger.add(step["key"])
        if any(self.faults[j - 1].kind == "response_loss" for j in rules):
            self.tags.update(("R-SCHED-8", "R-SCHED-9"))
        if committed:
            self.emit("commit", name, agent, call=call, operation=name)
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
        return None

    def block(self, steps: list[dict[str, Any]], member: _Member | None) -> Gen:
        for step in steps:
            yield from self.step(step, member)

    def step(self, step: dict[str, Any], member: _Member | None) -> Gen:
        kind = head(step)
        agent = step.get("agent", "agent")
        if kind == "mark":
            self.emit("mark", step["mark"], agent)
            self.marks.add(step["mark"])
        elif kind == "note":
            self.emit("note", step["note"], agent)
        elif kind in ("read", "write", "call"):
            result = yield from self.operation(step, kind, member)
            if kind == "read" and "into" in step:
                self.vars[step["into"]] = result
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

    def _advance_clock(self, ms: int) -> None:
        if not self.d.timed:
            return
        self.clock += ms
        self.tags.add("R-TIME-5")
        if self.clock > 86_400_000:
            raise Stop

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
            out[name] = (
                len(self.ledger)
                if "size" in spec
                else self.counters.get(spec["count"], 0)
            )
        return out

    def run(self) -> dict[str, Any]:
        metrics: dict[str, int] = {}
        try:
            for _ in self.block(self.script["steps"], None):
                raise AssertionError("Only a member waits for its turn")
            metrics = self.metrics()
            outcome, issues = self.evaluate(metrics)
        except Stop:
            self.tags.add("R-OUT-7")
            outcome, issues, metrics = "Aborted", ["aborted"], {}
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
        return {
            "trial": self.trial,
            "arm": "treatment" if self.treatment else "control",
            "outcome": outcome,
            "issues": issues,
            "metrics": metrics,
            "events": self.events,
        }

    def check(self, c: dict[str, Any], metrics: dict[str, int]) -> bool | None:
        kind = c["kind"]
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

    def run(self, script: dict[str, Any]) -> dict[str, Any]:
        validate(script)
        rows: list[dict[str, Any]] = []
        for trial in range(1, self.definition.trials + 1):
            for treatment in (False, True):
                row = _Arm(self, script, trial, treatment).run()
                rows.append(row)
                if row["outcome"] in ("Aborted", "Infrastructure Error"):
                    return {"verdict": self.verdict(rows), "results": rows}
                if not treatment and row["outcome"] != "Passed":
                    self.tags.add("R-OUT-8")
                    if self.mutant != "R-OUT-8":
                        break
        return {"verdict": self.verdict(rows), "results": rows}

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

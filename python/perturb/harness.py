"""Attach Perturb to an existing agent (ADR 0037, ADR 0056).

A harness builds a fresh environment and a fresh agent for every arm, wires the
agent's tools and model through the session, runs one request, and measures the
business rules on the environment, never on the agent's answer. Everything it
runs goes through :func:`perturb.run` and :func:`perturb.explore` with a
``perturb.dev/v3`` definition: a rule is a metric and a built-in check, a
goal is a check that only controls must satisfy, and a finding is an ordinary
definition that the harness can run again. Every reader recomputes each verdict
from the record, without the host.
"""

from __future__ import annotations

import inspect
import re
import time
import weakref
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, Literal, TypeVar, cast

from .engine import (
    Event,
    Injected,
    Intervention,
    Observation,
    Run,
    Session,
    Trial,
    Verdict,
    _cause,
    registrations,
)
from .engine import run as _run
from .exploration import (
    MAX_BUDGET,
    MAX_DEPTH,
    MAX_PARALLEL,
    MAX_WORK,
    Exploration,
    _bounded,
    _explore,
    validate_resume,
)
from .model import (
    V3,
    Capability,
    Check,
    Experiment,
    Fault,
    _read_definition,
    check_manifest,
    fingerprint,
    label,
)
from .reporting import claim, read_exploration, report, report_exploration

E = TypeVar("E")
A = TypeVar("A")

# The largest metric a record holds.
MAX_METRIC = 1_000_000
# The longest time budget of a search, a day, in minutes.
MAX_MINUTES = 1440
# A rule's id is a metric name; a goal of a perturb.dev/v1 finding, judged as
# saved, was an evaluator that adds "goal." to it.
_ID_LENGTH = 48
_GOAL = "goal."
# What a reproduction's replaced reads return; a stale fixture shapes it.
_STALE = "stale"
_NOTE = "agent_error"
# The mark of a request that got an answer, and the rule that requires it.
_ANSWERED = "answered"
_ANSWER = "The request gets an answer"
_ANSWER_CHECK = Check("require", event=_ANSWERED)
# How many of a failing control's last steps a summary shows.
_LAST_STEPS = 8
# The manifest entries that bind a search to what it ran: the fingerprints of
# the workload the host states and of the prompt. Only the harness writes them.
_WORKLOAD = "harness.workload"
_PROMPT = "harness.prompt"
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
# Names Windows keeps for devices, with or without an extension: no folder of a
# case can have one.
_DEVICE = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", re.IGNORECASE)


class HarnessError(ValueError):
    """The harness was used in a way that cannot give evidence, such as an agent
    built once and reused across arms, or a rule that measured a value it cannot
    judge. The arm ends as Infrastructure Error; summaries print this message,
    which never holds the agent's data."""


@dataclass(frozen=True)
class Tool:
    """A tool the agent offers its model, as its framework describes it.
    ``read_only`` is structured metadata, such as MCP's ``readOnlyHint``, or
    None when the framework states nothing. ``agent`` names the sub-agent whose
    calls it is, or None for the harness's own agent."""

    name: str
    description: str = ""
    parameters: Mapping[str, object] | None = field(default=None, compare=False)
    read_only: bool | None = None
    agent: str | None = None


@dataclass(frozen=True)
class Rule:
    """A business rule measured on the environment. An invariant must hold in
    every arm; a goal must hold in every control, so an agent that does nothing
    cannot pass, and is not judged under a fault."""

    id: str
    text: str
    goal: bool
    at_most: int | None
    at_least: int | None
    measure: Callable[[Any], object] = field(compare=False, repr=False)

    @property
    def counted(self) -> bool:
        return self.at_most is not None or self.at_least is not None

    @property
    def expected(self) -> str:
        if self.at_most is not None and self.at_least is not None:
            return f"from {self.at_least} to {self.at_most}"
        if self.at_most is not None:
            return f"at most {self.at_most}"
        if self.at_least is not None:
            return f"at least {self.at_least}"
        return "holds"

    def actual(self, value: int | None) -> str:
        if value is None:
            return "not measured"
        return str(value) if self.counted else ("holds" if value else "broken")

    def holds(self, value: int) -> bool:
        if not self.counted:
            return value == 1
        low, high = self.at_least, self.at_most
        return (low is None or value >= low) and (high is None or value <= high)

    def checks(self) -> list[Check]:
        # A goal judges only controls, so every reader recomputes it from the
        # record (ADR 0053).
        arm = "control" if self.goal else None
        if not self.counted:
            return [Check("min", self.id, 1, arm=arm)]
        checks = []
        if self.at_least is not None:
            checks.append(Check("min", self.id, self.at_least, arm=arm))
        if self.at_most is not None:
            checks.append(Check("max", self.id, self.at_most, arm=arm))
        return checks

    def metric(self, value: object) -> int | None:
        if value is None:
            return None
        if not self.counted:
            if type(value) is not bool:
                raise HarnessError(
                    f"Rule {self.text!r} must return True, False or None, not "
                    f"{type(value).__name__}; give at_most or at_least to bound a count"
                )
            return int(value)
        if type(value) is not int:
            raise HarnessError(
                f"Rule {self.text!r} must measure an integer or None, not "
                f"{type(value).__name__}"
            )
        if not 0 <= value <= MAX_METRIC:
            raise HarnessError(
                f"Rule {self.text!r} must measure an integer from 0 to "
                f"{MAX_METRIC}, not {value}; state a sign as a predicate instead"
            )
        return value


def slug(text: str) -> str:
    """The id a rule gets from its text: its ASCII words in lower case, joined by
    hyphens, at most 48 characters. Any other character separates words, even
    one whose lower case is ASCII, such as the Kelvin sign; both SDKs compute it
    alike."""
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", text)]
    out = ""
    for word in words:
        longer = f"{out}-{word}" if out else word
        if len(longer) > _ID_LENGTH:
            break
        out = longer
    if not out:
        raise ValueError(f"Give the rule {text!r} an id: its text has no ASCII words")
    return out if out[0].isalpha() else f"rule-{out}"[:_ID_LENGTH]


@dataclass(frozen=True)
class Classified:
    """How the harness registered a tool: as a ``read``, a ``write`` (with a
    commit probe) or an opaque ``call``, and why: ``declared`` by the host,
    stated by the framework's ``metadata``, or ``unknown``."""

    tool: Tool
    capability: Capability
    source: Literal["declared", "metadata", "unknown"]


@dataclass(frozen=True)
class Capabilities:
    """What the harness can test on this agent, and what it cannot."""

    name: str
    framework: str
    tools: tuple[Classified, ...]
    seams: tuple[str, ...]
    stale: tuple[str, ...]
    goals: int
    invariants: int
    # Whether the adapter runs the tool calls of one model answer through
    # Port.member, so a search can reorder them (ADR 0067).
    gathers: bool = False

    @property
    def operations(self) -> dict[str, Capability]:
        found: dict[str, Capability] = {c.tool.name: c.capability for c in self.tools}
        found.update(dict.fromkeys(self.seams, "call"))
        return found

    @property
    def faults(self) -> tuple[tuple[str, str], ...]:
        tools = [c.tool.name for c in self.tools]
        writes = [c.tool.name for c in self.tools if c.capability == "write"]
        reads = [c.tool.name for c in self.tools if c.capability == "read"]
        rows = [
            ("Tool failure (fail)", "supported" if tools else "no tools"),
            ("Tool timeout (timeout)", "supported" if tools else "no tools"),
            (
                "Lost reply after a commit (response_loss)",
                f"supported on {', '.join(writes)}"
                if writes
                else "needs a write tool with a commit probe",
            ),
            (
                "Stale read (replace)",
                f"supported on {', '.join(self.stale)}"
                if self.stale
                else "needs a stale fixture"
                if reads
                else "needs a read tool and a stale fixture",
            ),
        ]
        model = "model" in self.seams
        rows += [
            (
                "Model errors (fail as 500, timeout, unauthorized 401, forbidden 403; "
                "rate_limit 429 on request)",
                "supported" if model else "model not wired through Perturb",
            ),
            (
                "Model responses (cut, truncate, malformed_arguments, content_filter, "
                "prompt_filter, unknown_tool, wrong_type_arguments, repeated_call, "
                "refusal, stream_error)",
                "supported on Chat Completions and Responses"
                if model
                else "model not wired through Perturb",
            ),
            (
                "Reordered parallel tool calls (defer)",
                "no tools"
                if not tools
                else "supported when the framework runs an answer's tool calls at once"
                if self.gathers
                else "unordered: the adapter does not group an answer's tool calls",
            ),
        ]
        return tuple(rows)

    @property
    def gaps(self) -> tuple[str, ...]:
        gaps = []
        for c in self.tools:
            if c.capability == "call" and c.source == "unknown":
                gaps.append(
                    f"{c.tool.name}: side effects unknown, so a lost reply after a "
                    "commit and a stale read are not explored; declare it in reads "
                    "or give it a commit probe"
                )
            elif c.capability == "call" and c.tool.read_only is False:
                gaps.append(
                    f"{c.tool.name}: its framework says it may write, but it has no "
                    "commit probe, so a lost reply after a commit is not explored"
                )
        if "model" not in self.seams:
            gaps.append("the model is not wired through Perturb: no model fault runs")
        if not self.goals:
            gaps.append(
                "no goal: an agent that does nothing passes every invariant; add a "
                "goal that a control must reach"
            )
        if not self.invariants:
            gaps.append("no invariant: no rule is checked under a fault")
        return tuple(gaps)

    def __str__(self) -> str:
        width = max((len(c.tool.name) for c in self.tools), default=4)
        lines = [f"Agent: {self.name}", "", f"Framework: {self.framework}", ""]
        lines.append("Tools:")
        for c in self.tools:
            evidence = {
                "write": "commit probe",
                "read": "stale fixture" if c.tool.name in self.stale else "",
                "call": "",
            }[c.capability]
            row = (
                f"  {c.tool.name:<{width}}  {c.capability:<5}  {c.source:<8}  "
                f"{evidence}".rstrip()
            )
            lines.append(f"{row}  by {c.tool.agent}" if c.tool.agent else row)
        if not self.tools:
            lines.append("  none found")
        lines += ["", "Seams: " + (", ".join(self.seams) or "none"), "", "Faults:"]
        lines += [f"  {fault}: {status}" for fault, status in self.faults]
        lines += ["", "Gaps:"]
        lines += [f"  {gap}" for gap in self.gaps] or ["  none"]
        return "\n".join(lines)


class Wiring(Generic[E]):
    """What one arm's agent factory receives: the arm's environment and the
    seams through which Perturb reaches the agent's dependencies. While the
    harness discovers the agent, ``discovering`` is true, there is no session,
    and the seams pass everything through unchanged."""

    def __init__(
        self,
        harness: Harness[E, Any],
        environment: E,
        session: Session | None,
    ) -> None:
        self._harness = harness
        self._environment = environment
        self._session = session
        self.offered: list[Tool] = []
        self.seams: dict[str, Mapping[str, Intervention]] = {}
        self.gathers = False

    @property
    def environment(self) -> E:
        return self._environment

    @property
    def discovering(self) -> bool:
        return self._session is None

    def faulted(self, operation: str) -> bool:
        """Whether this arm can fault ``operation``: false only while the
        harness discovers the agent. An adapter wraps a seam only when it is
        faulted and otherwise passes the dependency through."""
        return self._session is not None

    @property
    def session(self) -> Session:
        if self._session is None:
            raise RuntimeError(
                "There is no session while Perturb discovers the agent; check "
                "wiring.discovering first"
            )
        return self._session

    @property
    def agent(self) -> str:
        return self._harness.name

    def offer(self, tools: Iterable[Tool]) -> None:
        """Report the tools the agent offers its model. Framework adapters call
        it; a tool that is not offered is not registered, so calling it ends the
        arm as Infrastructure Error."""
        self.offered.extend(tools)

    def gather(self) -> None:
        """Report that the adapter runs the tool calls of one model answer
        through :meth:`Port.member`, so the calls a framework runs at once are
        one gather whose order a search can change (ADR 0067)."""
        self.gathers = True

    def seam(
        self, operation: str, interventions: Mapping[str, Intervention] | None = None
    ) -> None:
        """Declare a ``call`` operation that an adapter observes, such as the
        model, with the custom fault kinds the adapter handles."""
        self.seams[label(operation)] = dict(interventions or {})

    def probes(self) -> dict[str, Callable[[], object]]:
        """The commit probes of the write tools, bound to this arm's environment."""
        return {
            name: _bound(probe, self._environment)
            for name, probe in self._harness.commits.items()
        }

    def fixtures(self) -> dict[str, Callable[[str, Mapping[str, Any]], object]]:
        """The stale fixtures of the read tools, bound to this arm's environment:
        the answer a replaced read returns, in the tool's own shape."""
        return {
            name: _fixture(stale, self._environment)
            for name, stale in self._harness.stale.items()
        }


def _bound(probe: Callable[[E], object], environment: E) -> Callable[[], object]:
    return lambda: probe(environment)


def _fixture(
    stale: Callable[[E, Mapping[str, Any]], object], environment: E
) -> Callable[[str, Mapping[str, Any]], object]:
    return lambda _label, arguments: stale(environment, arguments)


Factory = Callable[[E, Wiring[E]], A | Awaitable[A]]
Send = Callable[[A, str], Awaitable[object]]
Instrument = Callable[[A, Wiring[E]], None]


@dataclass(frozen=True)
class Violation:
    """A rule that an arm broke: its text, what it expected and what the
    environment showed."""

    rule: str
    expected: str
    actual: str


@dataclass(frozen=True)
class Finding:
    """A minimal fault set that broke a rule, with what happened and a
    definition that reproduces it. ``hints`` are where to look, not facts."""

    number: int
    faults: tuple[Fault, ...]
    violations: tuple[Violation, ...]
    failed: int
    treatments: int
    steps: tuple[str, ...]
    hints: tuple[str, ...]
    definition: Experiment
    # The injected fault escaped the agent: nothing handled it.
    unhandled: bool = False

    @property
    def trigger(self) -> str:
        # A fault of another agent than the one the definition tests names it.
        return "; ".join(_fault(f, self.definition.target) for f in self.faults)


@dataclass(frozen=True)
class FindingGroup:
    """Findings that break the same rules after a fault at the same operation,
    simplest first; ``unhandled`` groups the faults that escaped the agent.
    They may still have different causes."""

    rules: tuple[str, ...]
    operation: str
    findings: tuple[Finding, ...]
    unhandled: bool = False

    @property
    def title(self) -> str:
        broke = "; ".join(self.rules)
        if self.unhandled:
            escaped = f"A fault on {self.operation} escaped the agent"
            return f"{escaped}, and it broke: {broke}" if broke else escaped
        return f"{broke}, after a fault on {self.operation}"


class Result:
    """The outcome of a run or a reproduction, with the rules it broke."""

    def __init__(self, harness: Harness[Any, Any], run: Run) -> None:
        self.run = run
        self._rules = harness.rules
        self._name = harness.name

    @property
    def verdict(self) -> Verdict:
        return self.run.verdict

    @property
    def passed(self) -> bool:
        return self.run.passed

    @property
    def violations(self) -> tuple[tuple[Trial, tuple[Violation, ...]], ...]:
        return tuple(
            (row, _violations(row, self.run.design, self._rules))
            for row in self.run.results
            if row.outcome == "Failed"
        )

    def summary(self) -> str:
        lines = [f"{self._name} {self.run.variant}: {self.verdict}"]
        for row in self.run.results:
            if row.outcome == "Passed":
                continue
            lines.append(f"  trial {row.trial} {row.arm}: {row.outcome}")
            for v in _violations(row, self.run.design, self._rules):
                lines.append(
                    f"    broke: {v.rule} (expected {v.expected}, actual {v.actual})"
                )
            if row.outcome == "Failed" and row.arm == "treatment":
                lines += [
                    f"    {n}. {s}" for n, s in enumerate(_steps(row, self._name), 1)
                ]
            if row.outcome != "Failed" or row.issues[-1] in ("unhandled", "exhausted"):
                lines.append(f"    issues: {', '.join(row.issues)}")
            if row.error is not None:
                lines.append(f"    error: {_error(row.error)}")
        return "\n".join(lines)

    def assert_passed(self) -> None:
        if not self.passed:
            raise AssertionError(self.summary())

    def write(self, directory: str | Path) -> Path:
        """Write run.json, report.html, junit.xml and stats.json."""
        path = Path(directory)
        report(self.run, path)
        return path


class Search:
    """The outcome of exploring one request, or every case of a harness: its
    findings, each with the rule it broke, the trigger, what happened and how
    to reproduce it.

    A search of one request holds its core ``exploration``: one complete
    ``perturb.dev/v3`` search with one control, one budget and one
    boundary, which tries the seams' faults only alone and combines the
    tools'. A search of the harness's cases holds one such search per case in
    ``cases``, in the order they were stated, and no exploration of its own;
    its findings and groups are theirs, in that order, each numbered within
    its case."""

    def __init__(
        self,
        harness: Harness[Any, Any],
        exploration: Exploration | None = None,
        *,
        cases: Mapping[str, Search] | None = None,
        case: str | None = None,
        stopped: bool = False,
    ) -> None:
        if (exploration is None) == (not cases):
            raise ValueError("A search has an exploration or cases, not both")
        self.exploration = exploration
        self.cases: dict[str, Search] = dict(cases or {})
        self.case = case
        # Whether the caller's stop or time budget held when the search ended.
        self._stopped = stopped
        self._name = harness.name
        self._rules = harness.rules
        self._goals = any(r.goal for r in harness.rules)
        self._written: Path | None = None
        self.findings: tuple[Finding, ...]
        self.groups: tuple[FindingGroup, ...]
        if exploration is None:
            self.findings = tuple(f for s in self.cases.values() for f in s.findings)
            self.groups = tuple(g for s in self.cases.values() for g in s.groups)
            return
        e = exploration
        violating = [c for c in e.candidates if c.verdict == "violation"]
        found: list[Finding] = []
        for n, (candidate, definition) in enumerate(
            zip(violating, e.findings, strict=True), 1
        ):
            rows = candidate.evidence
            treatment = next((r for r in rows if r.arm == "treatment"), None)
            failed = [r for r in rows if r.outcome == "Failed"]
            row = failed[0] if failed else treatment
            found.append(
                Finding(
                    number=n,
                    faults=candidate.faults,
                    violations=()
                    if row is None
                    else _violations(row, e.design, self._rules),
                    failed=candidate.treatments.failed,
                    treatments=candidate.treatments.failed
                    + candidate.treatments.passed
                    + candidate.treatments.missed,
                    steps=() if treatment is None else _steps(treatment, self._name),
                    hints=_hints(candidate.faults),
                    definition=definition,
                    unhandled=row is not None and "unhandled" in row.issues,
                )
            )
        self.findings = tuple(found)
        grouped: dict[tuple[tuple[str, ...], str, bool], list[Finding]] = {}
        for f in self.findings:
            rules = tuple(dict.fromkeys(v.rule for v in f.violations))
            grouped.setdefault((rules, f.faults[-1].operation, f.unhandled), []).append(
                f
            )
        self.groups = tuple(
            FindingGroup(
                rules,
                operation,
                tuple(sorted(members, key=lambda f: (len(f.faults), f.number))),
                unhandled,
            )
            for (rules, operation, unhandled), members in grouped.items()
        )

    def _where(self, finding: Finding | None) -> str:
        if self._written is None:
            name = (
                "finding-N.json"
                if finding is None
                else f"finding-{finding.number}.json"
            )
            if self.case is not None:
                name = f"{self.case}/{name}"
            return f"{name} (call write())"
        if finding is None:
            return str(self._written)
        return str(self._written / f"finding-{finding.number}.json")

    @property
    def control(self) -> Verdict:
        """How the agent did without faults: every case's control must pass."""
        if self.exploration is not None:
            return self.exploration.control
        return _worst(s.control for s in self.cases.values())

    @property
    def complete(self) -> bool:
        """Whether every search ran every candidate it proposed."""
        if self.exploration is not None:
            return self.exploration.complete
        return all(s.complete for s in self.cases.values())

    @property
    def verdict(self) -> Verdict:
        if self.exploration is None:
            return _worst(s.verdict for s in self.cases.values())
        if self.control != "passed":
            return self.control
        return self.exploration.verdict

    @property
    def passed(self) -> bool:
        return self.verdict == "passed"

    def summary(self) -> str:
        if self.exploration is None:
            first = next(iter(self.cases.values()))
            assert first.exploration is not None
            count = len(self.cases)
            lines = [
                f"Perturb explored {count} case{'s' if count != 1 else ''} of "
                f"{self._name} ({first.exploration.variant}): {self.verdict}."
            ]
            for search in self.cases.values():
                lines += ["", search.summary()]
            return "\n".join(lines)
        e = self.exploration
        subject = self._name if self.case is None else f"{self._name}, case {self.case}"
        lines = []
        if self.control != "passed":
            failed = next(
                (r for r in e.baseline if r.arm == "control" and r.outcome != "Passed"),
                None,
            )
            if self._stopped and failed is not None and failed.issues == ("aborted",):
                # A stop or a time budget, not the agent, ended the control.
                lines.append(
                    f"{subject} {e.variant}: the search was stopped before the "
                    "control finished, so no fault was explored."
                )
                return "\n".join(lines)
            lines.append(
                f"{subject} {e.variant}: the agent did not pass without faults "
                f"({self.control}), so no fault was explored."
            )
            lines += self._failed_control()
            return "\n".join(lines)
        count = len(self.findings)
        groups = len(self.groups)
        lines.append(
            f"Perturb found {count} finding{'s' if count != 1 else ''} in "
            f"{subject} ({e.variant}), in {groups} group{'s' if groups != 1 else ''}."
            if count
            else f"Perturb found no finding in {subject} ({e.variant})."
        )
        for g, group in enumerate(self.groups, 1):
            f = group.findings[0]
            lines += [
                "",
                f"Group {g}: {group.title}",
                f"Finding {f.number}: {f.trigger}",
            ]
            for v in f.violations:
                lines += [
                    f"  Violated rule: {v.rule}",
                    f"    expected {v.expected}, actual {v.actual}",
                ]
            if f.unhandled:
                lines.append(
                    "  The injected fault escaped the agent: nothing handled it."
                )
            lines.append(f"  Failed {f.failed} of {f.treatments} treatments.")
            if f.steps:
                lines.append("  Observed in the treatment:")
                lines += [f"    {n}. {s}" for n, s in enumerate(f.steps, 1)]
            lines.append(f"  Reproduce: {self._where(f)}")
            if f.hints:
                lines.append("  Hints, not proven by the run:")
                lines += [f"    - {h}" for h in f.hints]
            others = group.findings[1:]
            if others:
                lines.append("  The same rules broke in:")
                lines += [f"    Finding {o.number}: {o.trigger}" for o in others[:8]]
                if len(others) > 8:
                    lines.append(
                        f"    and {len(others) - 8} more; see {self._where(None)}"
                    )
        if groups < count:
            lines += [
                "",
                "Findings that break the same rules after a fault at the same "
                "operation are grouped; a group may still have more than one cause.",
            ]
        ran = len(e.candidates)
        alone = e.boundary.alone if e.boundary is not None else ()
        trying = f", trying faults on {', '.join(alone)} only alone" if alone else ""
        lines += [
            "",
            f"Searched {ran} candidate{'s' if ran != 1 else ''} of up to {e.depth} "
            f"fault{'s' if e.depth != 1 else ''}{trying}; {_ended(e)}.",
        ]
        incomplete = sum(c.verdict == "incomplete" for c in e.candidates)
        if incomplete:
            lines.append(
                f"{incomplete} candidate{'s' if incomplete != 1 else ''} did not "
                "finish with evidence (a fault that never fired, a missing measure "
                "or an infrastructure error); they are not passes."
            )
        if not e.candidates:
            lines.append(
                "No candidate ran: the control made no call that Perturb could fault."
            )
        varied = {(v.operation, v.agent, v.invocation) for v in e.varied}
        if varied:
            lines.append(
                f"{len(varied)} call{'s' if len(varied) != 1 else ''} that only "
                "some trials made were not explored."
            )
        if not self._goals:
            lines.append(
                "No goal was stated, so an agent that does nothing would pass too."
            )
        return "\n".join(lines)

    def _failed_control(self) -> list[str]:
        """Why the first control that did not pass failed: the rules it broke,
        its last steps and its exception, which only this text shows."""
        assert self.exploration is not None
        e = self.exploration
        row = next(
            (r for r in e.baseline if r.arm == "control" and r.outcome != "Passed"),
            None,
        )
        if row is None:
            return []
        lines = [f"  trial {row.trial} control: {row.outcome}"]
        for v in _violations(row, e.design, self._rules):
            lines.append(
                f"    broke: {v.rule} (expected {v.expected}, actual {v.actual})"
            )
        steps = _steps(row, self._name)
        if steps:
            lines.append("    Last steps observed:")
            first = max(0, len(steps) - _LAST_STEPS)
            lines += [f"      {n}. {s}" for n, s in enumerate(steps[first:], first + 1)]
        if row.outcome != "Failed" or row.issues[-1] in ("unhandled", "exhausted"):
            lines.append(f"    issues: {', '.join(row.issues)}")
        if row.error is not None:
            lines.append(f"    error: {_described(row.error)}")
        lines.append("  Run the prompt without faults to debug it.")
        return lines

    def assert_passed(self) -> None:
        if not self.passed:
            raise AssertionError(self.summary())

    def write(self, directory: str | Path) -> Path:
        """Write the search as :func:`perturb.reporting.report_exploration`
        writes an exploration: ``explore.json``, ``explore.html``,
        ``junit.xml`` and one ``finding-N.json`` per finding, in ``directory``
        for one request, and for cases in one folder per case, named after it.
        Every folder is claimed before anything is written; a folder of cases
        holds no evidence of its own."""
        path = Path(directory)
        if self.exploration is not None:
            report_exploration(self.exploration, path)
        else:
            for evidence in ("run.json", "pool.json", "explore.json", "campaign.json"):
                if (path / evidence).exists():
                    raise ValueError(
                        f"{path} holds {evidence}; write the cases to another folder"
                    )
            for name in self.cases:
                claim(path / name, "exploration")
            for name, search in self.cases.items():
                search.write(path / name)
        self._written = path
        return path


def _worst(verdicts: Iterable[Verdict]) -> Verdict:
    seen = set(verdicts)
    for verdict in ("violation", "incomplete"):
        if verdict in seen:
            return cast(Verdict, verdict)
    return "passed"


def _ended(e: Exploration) -> str:
    """Whether a search ran every candidate, and if not, what ended it with
    how many discovered candidates still pending."""
    if e.complete:
        return "complete"
    if e.halt == "work":
        return "incomplete: the proposal budget ran out"
    if e.stopped_at is not None:
        return "incomplete: the search was stopped while counting proposals"
    b = e.boundary
    for pending, cause in (
        (0 if b is None else b.budget, "the budget ran out"),
        (0 if b is None else b.stopped, "the search was stopped"),
        (0 if b is None else b.size, "explore.json reached its size limit"),
    ):
        if pending:
            return (
                f"incomplete: {cause} with {pending} candidate"
                f"{'s' if pending != 1 else ''} pending"
            )
    return "incomplete: it ended before every candidate ran"


class Harness(Generic[E, A]):
    """An existing agent under test. See :func:`attach`."""

    def __init__(
        self,
        agent: Factory[E, A],
        *,
        environment: Callable[[], object],
        send: Send[A],
        instrument: Instrument[A, E] | None = None,
        name: str = "agent",
        framework: str = "custom",
        reads: Iterable[str] = (),
        commits: Mapping[str, Callable[[E], object]] | None = None,
        stale: Mapping[str, Callable[[E, Mapping[str, Any]], object]] | None = None,
        calls: Iterable[str] = (),
        trials: int = 1,
        seed: int = 0,
        max_calls: int = 64,
        deadline_ms: int = 300_000,
        answers: bool = True,
        manifest: Mapping[str, str] | None = None,
        workload: str | None = None,
    ) -> None:
        self.name = label(name)
        self.framework = framework
        self._agent = agent
        self._environment = environment
        self._send = send
        self._instrument = instrument
        self.reads = frozenset(reads)
        self.commits = dict(commits or {})
        self.stale = dict(stale or {})
        self.calls = frozenset(calls)
        self.trials = trials
        self.seed = seed
        self.max_calls = max_calls
        self.deadline_ms = deadline_ms
        self.answers = answers
        # Refused here, before any arm, as a run refuses it.
        self.manifest = _labels(manifest or {})
        if workload is not None and (
            not isinstance(workload, str) or not workload.strip()
        ):
            raise ValueError("A workload is a text that names what is tested")
        self._workload = None if workload is None else fingerprint(workload)
        self.rules: list[Rule] = []
        # Each limited operation and the most calls an arm may make of it.
        self.limits: dict[str, int] = {}
        self.cases: dict[str, str] = {}
        self._capabilities: Capabilities | None = None
        self._interventions: dict[str, Intervention] = {}
        self._seen: dict[str, list[weakref.ref[object]]] = {"agent": [], "env": []}
        declared = [
            ("reads", self.reads),
            ("commits", frozenset(self.commits)),
            ("stale", frozenset(self.stale)),
            ("calls", self.calls),
        ]
        for i, (first, a) in enumerate(declared):
            for second, b in declared[i + 1 :]:
                both = a & b
                if both and {first, second} != {"reads", "stale"}:
                    raise ValueError(
                        f"{', '.join(sorted(both))} cannot be in both {first} and {second}"
                    )

    def invariant(
        self,
        text: str,
        measure: Callable[[E], object],
        *,
        at_most: int | None = None,
        at_least: int | None = None,
        id: str | None = None,
    ) -> None:
        """A rule that must hold in every arm, whatever fails. ``measure`` reads
        the environment, never the agent's answer, and returns True or False, or
        with ``at_most`` or ``at_least`` a count; None means it could not tell,
        which makes the arm Inconclusive, never Passed."""
        self._add(text, measure, at_most, at_least, id, goal=False)

    def goal(
        self,
        text: str,
        measure: Callable[[E], object],
        *,
        at_most: int | None = None,
        at_least: int | None = None,
        id: str | None = None,
    ) -> None:
        """A rule that every control must satisfy, such as "the plan changes": an
        agent that does nothing fails it. A treatment is not judged by it, so an
        agent that stops safely under a fault is not penalized."""
        self._add(text, measure, at_most, at_least, id, goal=True)

    def limit(self, operation: str, *, at_most: int) -> None:
        """A budget that must hold in every arm, whatever fails: the agent
        calls ``operation`` at most ``at_most`` times (0 to 256). An agent that
        keeps calling breaks it even when the arm's call cap stops it first,
        so a loop is a failed rule, not a stopped run (#77)."""
        name = label(operation)
        if type(at_most) is not int or not 0 <= at_most <= 256:
            raise ValueError("at_most is an integer from 0 to 256")
        if name in self.limits:
            raise ValueError(f"{name} already has a limit")
        self.limits[name] = at_most

    def case(self, name: str, prompt: str) -> None:
        """A business case: a request that :meth:`explore` without a prompt
        searches on its own, with its own control and budget, and that
        :meth:`Search.write` writes to a folder of its name. ``name`` is a
        label, also the name of the case's definitions; the prompt is never
        recorded."""
        if not isinstance(name, str) or not _LABEL.fullmatch(name):
            raise ValueError(
                "A case name is a short ASCII label starting with a letter"
            )
        clash = next((n for n in self.cases if n.lower() == name.lower()), None)
        if clash == name:
            raise ValueError(f"Two cases are named {name!r}")
        if clash is not None:
            raise ValueError(
                f"The cases {clash!r} and {name!r} would share a folder where "
                "names ignore case; rename one"
            )
        if name.endswith(".") or _DEVICE.fullmatch(name):
            raise ValueError(
                f"The case {name!r} cannot name a folder on Windows; rename it"
            )
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"The case {name!r} needs a prompt")
        self.cases[name] = prompt

    def _add(
        self,
        text: str,
        measure: Callable[[E], object],
        at_most: int | None,
        at_least: int | None,
        id: str | None,
        *,
        goal: bool,
    ) -> None:
        if not callable(measure):
            raise TypeError("A rule needs a function that measures the environment")
        rule_id = slug(text) if id is None else id
        if len(rule_id) > _ID_LENGTH or not _LABEL.fullmatch(rule_id):
            raise ValueError(
                f"A rule id is a label of at most {_ID_LENGTH} characters, not {rule_id!r}"
            )
        for bound in (at_most, at_least):
            if bound is not None and (
                type(bound) is not int or not 0 <= bound <= MAX_METRIC
            ):
                raise ValueError(f"A bound is an integer from 0 to {MAX_METRIC}")
        if at_most is not None and at_least is not None and at_least > at_most:
            raise ValueError("at_least is above at_most")
        if any(r.id == rule_id for r in self.rules):
            raise ValueError(f"Two rules have the id {rule_id!r}; give one an id")
        if not text.strip():
            raise ValueError("A rule needs a text")
        self.rules.append(Rule(rule_id, text, goal, at_most, at_least, measure))
        self._capabilities = None

    async def capabilities(self) -> Capabilities:
        """Build one environment and agent, outside any arm, and report the tools
        the agent offers, how each is registered, the faults that can reach it
        and what cannot be tested."""
        if self._capabilities is not None:
            return self._capabilities
        async with self._open() as environment:
            self._fresh(environment, "env")
            wiring = Wiring[E](self, environment, None)
            agent = await _value(self._agent(environment, wiring))
            self._fresh(agent, "agent")
            if self._instrument is not None:
                self._instrument(agent, wiring)
        tools: dict[str, Tool] = {}
        for tool in wiring.offered:
            if not _LABEL.fullmatch(tool.name):
                raise ValueError(
                    f"Tool {tool.name!r} is not a valid operation name; rename it"
                )
            if tool.agent is not None and not _LABEL.fullmatch(tool.agent):
                raise ValueError(
                    f"Tool {tool.name!r} names the agent {tool.agent!r}, which is "
                    "not a label"
                )
            if tool.name in wiring.seams or tool.name in tools:
                raise ValueError(f"Two tools or seams are named {tool.name!r}")
            tools[tool.name] = tool
        named = self.reads | self.commits.keys() | self.stale.keys() | self.calls
        unknown = sorted(named - tools.keys())
        if unknown:
            raise ValueError(
                f"{', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not "
                f"offered by the agent; it offers {', '.join(tools) or 'no tool'}"
            )
        classified = tuple(self._classify(t) for t in tools.values())
        self._interventions = {
            kind: handler
            for handlers in wiring.seams.values()
            for kind, handler in handlers.items()
        }
        self._capabilities = Capabilities(
            name=self.name,
            framework=self.framework,
            tools=classified,
            seams=tuple(wiring.seams),
            stale=tuple(n for n in tools if n in self.stale),
            goals=sum(r.goal for r in self.rules),
            invariants=sum(not r.goal for r in self.rules),
            gathers=wiring.gathers,
        )
        return self._capabilities

    def _classify(self, tool: Tool) -> Classified:
        name = tool.name
        if name in self.commits:
            return Classified(tool, "write", "declared")
        if name in self.reads or name in self.stale:
            return Classified(tool, "read", "declared")
        if name in self.calls:
            return Classified(tool, "call", "declared")
        if tool.read_only is True:
            return Classified(tool, "read", "metadata")
        # A tool that may write, without a probe, stays opaque: nothing assumes
        # that it committed or that it is safe to read.
        return Classified(
            tool, "call", "metadata" if tool.read_only is False else "unknown"
        )

    async def run(
        self,
        prompt: str,
        *,
        faults: Iterable[Fault],
        trials: int | None = None,
        variant: str = "custom",
    ) -> Result:
        """Run the prompt with the given faults, a control and a treatment per
        trial, and judge every rule."""
        capabilities = await self.capabilities()
        plan = self._plan(tuple(faults), trials)
        return Result(self, await self._execute(plan, prompt, capabilities, variant))

    async def reproduce(
        self,
        definition: str | Path | Experiment,
        prompt: str,
        *,
        variant: str = "custom",
        historical: bool = False,
    ) -> Result:
        """Run a finding again, for example as a regression test: it passes once
        the agent handles the fault. The definition must judge every rule of
        this harness as the harness states it, and nothing else; otherwise
        nothing runs. With ``historical``, the definition's own checks judge
        the arms, as they were saved, and a rule it does not name is measured
        but not judged."""
        # Discovering the custom fault kinds builds an agent. Reject a script
        # before that can construct a live client, even for a file definition.
        source = (
            definition
            if isinstance(definition, Experiment)
            else _read_definition(definition)
        )
        scripted = (
            source.script is not None
            if isinstance(source, Experiment)
            else "script" in source
        )
        if scripted:
            raise ValueError("The attached agent cannot run a recorded script")
        capabilities = await self.capabilities()
        plan = (
            source
            if isinstance(source, Experiment)
            else Experiment.parse(source, custom=frozenset(self._interventions))
        )
        if plan.target != self.name:
            raise ValueError(
                f"The definition tests {plan.target!r}, not this harness ({self.name!r})"
            )
        drift = None if historical else self._drift(plan.checks)
        if drift is not None:
            raise ValueError(
                f"{drift}; regenerate the finding with this harness, or pass "
                "historical=True to judge it as saved"
            )
        goals = {r.id for r in self.rules if r.goal}
        for check in plan.checks:
            if check.kind == "evaluator" and (
                check.name is None
                or not check.name.startswith(_GOAL)
                or check.name[len(_GOAL) :] not in goals
            ):
                raise ValueError(
                    f"The definition needs the host goal {check.name!r}, which this "
                    "harness does not state; add the goal or regenerate the finding"
                )
        return Result(self, await self._execute(plan, prompt, capabilities, variant))

    async def explore(
        self,
        prompt: str | None = None,
        *,
        budget: int = 256,
        work: int | None = None,
        depth: int = 2,
        parallel: int = 1,
        resume: str | Path | None = None,
        trials: int | None = None,
        variant: str = "custom",
        cases: Iterable[str] | None = None,
        stop: Callable[[], bool] | None = None,
        minutes: float | None = None,
        manifest: Mapping[str, str] | None = None,
        progress: Callable[[str, int], None] | None = None,
    ) -> Search:
        """Run the request once without faults, then try faults at the calls
        the agent made, at most ``budget`` candidates, and report each minimal
        fault set that broke a rule. Without ``prompt``, explore every case the
        harness states, or only ``cases``, one search each, every one with its
        own ``budget`` and optional proposal limit ``work`` (1 to 1000000).

        Each search is one ``perturb.dev/v3`` search, breadth before
        depth, with one control and one boundary. It tries every fault alone
        at every call, including the kinds a seam adds, such as a model's
        malformed tool arguments, and combines the tools' faults, where
        business effects happen, up to ``depth`` per candidate. A seam's faults
        are tried only alone (``alone``), and the boundary counts the sets that
        would have combined one.

        ``stop`` is polled before each candidate and each operation; once it
        returns true, or ``minutes`` after the call, the search ends
        incomplete and counts the candidates it left as stopped, and a case
        not yet started ends without its control. ``manifest`` adds labels to
        the harness's for this search. ``progress`` is called with the name of
        the case (the harness's name for a prompt) and the number of
        candidates recorded after each one.

        With ``parallel`` above one, a factory that returns the environment or
        agent of another arm, or one whose identity cannot be followed, raises
        :class:`HarnessError`, and there is no search. ``resume`` continues the
        saved search of one prompt or case; a complete one gives its own result
        again without running the agent. It needs the harness's ``workload``
        (:func:`attach`); the workload, the prompt and every manifest entry of
        the host must be those of the saved search."""
        capabilities = await self.capabilities()
        operations = capabilities.operations
        if not operations:
            raise ValueError(
                "Perturb found no tool or model to fault; wire the agent's tools "
                "and model through the harness"
            )
        depth = _bounded("depth", depth, MAX_DEPTH)
        budget = _bounded("budget", budget, MAX_BUDGET)
        if work is not None:
            work = _bounded("work", work, MAX_WORK)
        parallel = _bounded("parallel", parallel, MAX_PARALLEL)
        if parallel > 1:
            async with self._open() as environment:
                try:
                    self._fresh(environment, "env")
                except HarnessError as error:
                    raise _shared("environment", error) from None
        variant = label(variant)
        labels = _labels({**self.manifest, **(manifest or {})})
        if prompt is None and not self.cases:
            raise ValueError(
                "Give a prompt, or state a case with case(name, prompt) first"
            )
        chosen = None if cases is None else list(cases)
        if chosen is not None:
            if prompt is not None:
                raise ValueError("Give a prompt or cases, not both")
            if not chosen:
                raise ValueError("Name at least one case")
            unknown = [n for n in chosen if n not in self.cases]
            if unknown:
                raise ValueError(
                    f"The harness states no case {unknown[0]!r}; its cases are "
                    f"{', '.join(self.cases)}"
                )
        if (
            resume is not None
            and prompt is None
            and len(chosen if chosen is not None else self.cases) != 1
        ):
            raise ValueError("Resume requires exactly one harness case")
        if resume is not None and self._workload is None:
            raise ValueError(
                "Resume needs the harness's workload: a text, given to attach, "
                "that names what is tested, such as the agent's commit and variant"
            )
        if minutes is not None and not (
            isinstance(minutes, int | float)
            and not isinstance(minutes, bool)
            and 0 < minutes <= MAX_MINUTES
        ):
            raise ValueError(f"minutes must be above 0 and at most {MAX_MINUTES}")
        deadline = None if minutes is None else time.monotonic() + float(minutes) * 60

        def stopped() -> bool:
            return (stop is not None and bool(stop())) or (
                deadline is not None and time.monotonic() >= deadline
            )

        # A search needs one fault to start from; a stale fixture adds the
        # replace effect with its value.
        faults = (
            Fault(next(iter(operations)), "fail"),
            *(Fault(n, "replace", value=_STALE) for n in capabilities.stale),
        )

        async def search(name: str, request: str, case: str | None) -> Search:
            plan = self._plan(faults, trials, name)
            identity = self._identity(labels, request)
            # The factories that broke isolation in this search: a parallel one
            # stops at the first and gives no result.
            broken: list[tuple[str, HarnessError]] = []
            saved = None if resume is None else read_exploration(Path(resume))
            if saved is not None:
                _continues(saved, identity)
                validate_resume(
                    plan,
                    target=self.name,
                    variant=variant,
                    registered=registrations(operations, self._interventions or None),
                    depth=depth,
                    budget=budget,
                    work=work,
                    alone=tuple(sorted(capabilities.seams)),
                    resume=saved,
                )
            exploring = _explore(
                plan,
                self._scenario(request, broken),
                target=self.name,
                operations=operations,
                variant=variant,
                depth=depth,
                budget=budget,
                work=work,
                parallel=parallel,
                _resume=saved,
                stop=lambda: stopped() or (parallel > 1 and bool(broken)),
                evaluators=self._evaluators(plan),
                interventions=self._interventions or None,
                manifest=identity,
                alone=sorted(capabilities.seams),
                progress=None if progress is None else lambda ran: progress(name, ran),
            )
            try:
                found = await exploring
            except Exception:
                if parallel > 1 and broken:
                    raise _shared(*broken[0]) from None
                raise
            if parallel > 1 and broken:
                raise _shared(*broken[0])
            return Search(self, found, case=case, stopped=stopped())

        if prompt is not None:
            return await search(self.name, prompt, None)
        searches = {}
        for name, request in self.cases.items():
            if chosen is None or name in chosen:
                searches[name] = await search(name, request, name)
        return Search(self, cases=searches)

    def _identity(self, labels: Mapping[str, str], prompt: str) -> dict[str, str]:
        """The labels a search records: with a workload, also the fingerprints
        that let the record be continued."""
        if self._workload is None:
            return dict(labels)
        return check_manifest(
            {**labels, _WORKLOAD: self._workload, _PROMPT: fingerprint(prompt)}
        )

    def _plan(
        self, faults: tuple[Fault, ...], trials: int | None, name: str | None = None
    ) -> Experiment:
        if not self.rules and not self.limits:
            raise ValueError("State at least one invariant or goal first")
        if not faults:
            raise ValueError("Give at least one fault")
        return Experiment(
            name=self.name if name is None else name,
            target=self.name,
            hypothesis=f"The business rules of {self.name} hold when a dependency "
            "fails",
            faults=faults,
            checks=self._checks(),
            trials=self.trials if trials is None else trials,
            seed=self.seed,
            max_calls=self.max_calls,
            deadline_ms=self.deadline_ms,
            api_version=V3,
            # What perturb migrate writes for a design that stated none
            # (ADR 0092); a search accepts no other.
            sampling="scripted",
        )

    def _checks(self) -> tuple[Check, ...]:
        checks = tuple(c for rule in self.rules for c in rule.checks())
        checks += self._limits()
        if self.answers:
            # A request that ends in an exception is a failure of the agent,
            # whatever it left behind; any reader recomputes it from the mark.
            checks += (_ANSWER_CHECK,)
        return checks

    def _limits(self) -> tuple[Check, ...]:
        return tuple(Check("calls", operation=o, max=n) for o, n in self.limits.items())

    def _drift(self, saved: tuple[Check, ...]) -> str | None:
        """How a saved definition judges other rules than this harness states,
        or None when it judges each rule alike: a weaker bound, an omitted rule
        or a rule this harness lacks would change the verdict unseen."""
        for rule in self.rules:
            stated = rule.checks()
            judged = [c for c in saved if _owner(c) == rule.id]
            if judged == stated:
                continue
            what = "goal" if rule.goal else "rule"
            if not judged:
                return (
                    f"The definition does not judge the {what} {rule.text!r} "
                    f"({rule.id})"
                )
            return (
                f"The definition judges the {what} {rule.text!r} ({rule.id}) as "
                f"{_judged(judged)}, but this harness judges it as {_judged(stated)}"
            )
        limits = self._limits()
        for limit in limits:
            judged = [
                c for c in saved if c.kind == "calls" and c.operation == limit.operation
            ]
            if judged == [limit]:
                continue
            if not judged:
                return f"The definition does not judge the limit {_limited(limit)!r}"
            return (
                f"The definition judges the limit {_limited(limit)!r} as "
                f"{_judged(judged)}, but this harness judges it as {_judged([limit])}"
            )
        ids = {r.id for r in self.rules}
        for check in saved:
            if check == _ANSWER_CHECK or _owner(check) in ids or check in limits:
                continue
            if check.kind == "evaluator":
                return (
                    f"The definition needs the host goal {check.name!r}, which this "
                    "harness does not state"
                )
            subject = f"{check.metric} as " if check.metric else ""
            return (
                f"The definition judges {subject}{_judged([check])}, which no rule "
                "of this harness states"
            )
        answers = saved.count(_ANSWER_CHECK)
        if answers > 1:
            return "The definition requires an answer more than once"
        if answers != self.answers:
            return (
                "The definition does not require an answer, but this harness does"
                if self.answers
                else "The definition requires an answer, but this harness does not"
            )
        return None

    def _evaluators(
        self, plan: Experiment
    ) -> dict[str, Callable[[Observation], bool | None]]:
        named = {c.name for c in plan.checks if c.kind == "evaluator"}
        return {
            _GOAL + r.id: _goal(r)
            for r in self.rules
            if r.goal and _GOAL + r.id in named
        }

    async def _execute(
        self, plan: Experiment, prompt: str, capabilities: Capabilities, variant: str
    ) -> Run:
        return await _run(
            plan,
            self._scenario(prompt),
            target=self.name,
            operations=capabilities.operations,
            variant=label(variant),
            evaluators=self._evaluators(plan),
            interventions=self._interventions,
            manifest=self.manifest,
        )

    def _scenario(
        self, prompt: str, broken: list[tuple[str, HarnessError]] | None = None
    ) -> Callable[[Session], Awaitable[dict[str, int]]]:
        def fresh(value: object, what: str, factory: str) -> None:
            try:
                self._fresh(value, what)
            except HarnessError as error:
                if broken is not None:
                    broken.append((factory, error))
                raise

        async def scenario(session: Session) -> dict[str, int]:
            async with self._open() as environment:
                fresh(environment, "env", "environment")
                wiring = Wiring[E](self, environment, session)
                agent = await _value(self._agent(environment, wiring))
                fresh(agent, "agent", "agent")
                if self._instrument is not None:
                    self._instrument(agent, wiring)
                try:
                    answer = self._send(agent, prompt)
                    if not inspect.isawaitable(answer):
                        raise HarnessError(
                            "send must return an awaitable; wrap a synchronous one "
                            "in perturb.adapters.sync.send"
                        )
                    if _unfinished(await answer):
                        raise HarnessError(
                            "send returned an awaitable or a generator, so the "
                            "request never ran; await or consume it within send"
                        )
                except HarnessError:
                    # The host's defect, not the agent's behavior.
                    raise
                except Exception as error:
                    # A fault the agent did not handle fails the arm as
                    # unhandled, however a framework wrapped it.
                    if session._escaped(error):
                        raise
                    # The agent's own failure, such as a model error it gave up
                    # on, is its behavior: the rules judge what it left behind,
                    # and the request got no answer. The exception stays in
                    # memory as the row's error.
                    session.note(_NOTE, agent=self.name)
                    session._cause = error
                else:
                    if self.answers:
                        session.mark(_ANSWERED, agent=self.name)
                # A request a late fault held completes before the rules
                # measure what the agent left behind.
                await session.settle()
                metrics: dict[str, int] = {}
                for rule in self.rules:
                    value = rule.metric(await _value(rule.measure(environment)))
                    if value is not None:
                        metrics[rule.id] = value
                return metrics

        return scenario

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[E]:
        made = await _value(self._environment())
        if isinstance(made, AbstractAsyncContextManager):
            async with made as environment:
                yield cast(E, environment)
        elif isinstance(made, AbstractContextManager):
            with made as environment:
                yield cast(E, environment)
        else:
            try:
                yield cast(E, made)
            finally:
                close = getattr(made, "aclose", None) or getattr(made, "close", None)
                if callable(close):
                    await _value(close())

    def _fresh(self, value: object, what: str) -> None:
        """Refuse an agent or environment that an earlier arm used: arms that
        share state cannot be compared. One whose identity cannot be followed,
        such as a dict, a list or an instance with ``__slots__`` and no
        ``__weakref__``, is refused too: the factory could return the same one
        to every arm."""
        factory = "agent" if what == "agent" else "environment"
        if value is None:
            raise HarnessError(
                f"The {factory} factory returned None; return a new {factory} for "
                "each arm"
            )
        try:
            reference = weakref.ref(value)
        except TypeError:
            raise HarnessError(
                f"The {factory} factory returned a {type(value).__name__}, which "
                "cannot be weakly referenced, so Perturb cannot tell it from the "
                f"{factory} of an earlier arm; return an instance of a class of "
                "your own that holds it, built anew for each arm (with __slots__, "
                "add '__weakref__')"
            ) from None
        seen = self._seen[what]
        seen[:] = [r for r in seen if r() is not None]
        if any(r() is value for r in seen):
            raise HarnessError(
                f"The {factory} factory returned the {factory} of an earlier arm; "
                f"build a new one each time, so that no state passes between arms"
            )
        seen.append(reference)


def attach(
    agent: Factory[E, A],
    *,
    environment: Callable[[], object],
    send: Send[A],
    instrument: Instrument[A, E] | None = None,
    name: str = "agent",
    framework: str = "custom",
    reads: Iterable[str] = (),
    commits: Mapping[str, Callable[[E], object]] | None = None,
    stale: Mapping[str, Callable[[E, Mapping[str, Any]], object]] | None = None,
    calls: Iterable[str] = (),
    trials: int = 1,
    seed: int = 0,
    max_calls: int = 64,
    deadline_ms: int = 300_000,
    answers: bool = True,
    manifest: Mapping[str, str] | None = None,
    workload: str | None = None,
) -> Harness[E, A]:
    """Attach Perturb to an existing agent.

    ``agent(environment, wiring)`` builds the agent, as production builds it,
    on the arm's fresh ``environment()``; it builds the model client on
    :func:`perturb.adapters.transport.wire_model` and plain tool functions with
    :func:`perturb.adapters.tools.wire_tools`, unless a framework adapter's
    ``instrument`` wires them. ``send(agent, prompt)`` runs
    one request on the event loop and returns an awaitable; wrap a synchronous one
    in :func:`perturb.adapters.sync.send` to run it in a worker thread.
    ``commits`` gives each tool that writes a probe that reads the
    version of the system of record; ``reads`` names tools that only read;
    ``stale`` gives a read the stale answer it returns under a ``replace``
    fault. Every other tool is an opaque call. An environment may be a context
    manager, or have ``aclose`` or ``close``; the harness closes it after each
    arm. With ``answers``, the default, every arm must also satisfy "The
    request gets an answer": ``send`` returns rather than raises; turn it off
    for a handler that may raise by design. ``manifest`` labels what was
    tested, such as the model or the agent's commit, in every record the
    harness writes (``perturb.*`` keys are the runtime's).

    ``workload`` lets a saved search be resumed. It names everything that
    decides what an arm does and how it is judged: the agent's code and variant,
    its model and settings, tools, starting data, measures and custom faults.
    Change it whenever one of them changes. Perturb cannot inspect closures or
    remote services, so it trusts this text and only compares it: two agents
    given one workload are taken for the same. Searches record its fingerprint
    and the prompt's, never the texts; a guess at a short text can be confirmed
    against its fingerprint."""
    return Harness(
        agent,
        environment=environment,
        send=send,
        instrument=instrument,
        name=name,
        framework=framework,
        reads=reads,
        commits=commits,
        stale=stale,
        calls=calls,
        trials=trials,
        seed=seed,
        max_calls=max_calls,
        deadline_ms=deadline_ms,
        answers=answers,
        manifest=manifest,
        workload=workload,
    )


def _labels(entries: Mapping[str, str]) -> dict[str, str]:
    checked = check_manifest(entries)
    for entry in (_WORKLOAD, _PROMPT):
        if entry in checked:
            raise ValueError(f"The harness writes the manifest entry {entry!r} itself")
    return checked


def _continues(saved: Exploration, identity: Mapping[str, str]) -> None:
    """Refuse a saved search whose arms ran something else: its verdict would say
    nothing about this agent. A refusal names entries, never their values."""
    if saved.manifest.get("perturb.sdk") != "python":
        raise ValueError("Resume needs an exploration of this SDK's harness")
    before = {k: v for k, v in saved.manifest.items() if not k.startswith("perturb.")}
    differing = sorted(
        k for k in before.keys() | identity.keys() if before.get(k) != identity.get(k)
    )
    if differing:
        raise ValueError(
            "Resume needs the workload, prompt and manifest of the saved "
            f"exploration; these entries differ: {', '.join(differing)}"
        )


def _shared(factory: str, error: HarnessError) -> HarnessError:
    return HarnessError(f"Parallel search requires a fresh {factory} instance: {error}")


async def _value(value: object) -> Any:
    return await value if inspect.isawaitable(value) else value


def _unfinished(result: object) -> bool:
    """Whether a function returned before its work ran."""
    if inspect.iscoroutine(result):
        result.close()  # Never awaited, by design.
    return (
        inspect.isawaitable(result)
        or inspect.isgenerator(result)
        or inspect.isasyncgen(result)
    )


def _goal(rule: Rule) -> Callable[[Observation], bool | None]:
    def judge(observation: Observation) -> bool | None:
        if observation.treatment:
            return True
        value = observation.metrics.get(rule.id)
        return None if value is None else rule.holds(value)

    return judge


def _error(error: BaseException) -> str:
    # An agent's exception can hold customer data; the harness's own errors are
    # about the test, so they are worth reading. An injected fault has one name
    # in both SDKs.
    if isinstance(error, HarnessError):
        return str(error)
    if _signals(error):
        return "injected fault"
    return type(error).__name__


def _described(error: BaseException) -> str:
    """An exception with its message when the core wrote it, for a summary
    only, never a file (ADR 0050)."""
    text = _error(error)
    if text != type(error).__name__:
        return text
    return _cause(error)


def _signals(error: BaseException) -> bool:
    if isinstance(error, BaseExceptionGroup):
        return all(_signals(e) for e in error.exceptions)
    return isinstance(error, Injected)


def _violations(
    row: Trial, design: Experiment, rules: list[Rule]
) -> tuple[Violation, ...]:
    found: list[Violation] = []
    for issue in row.issues:
        if not issue.startswith("check-"):
            continue
        check = design.checks[int(issue[6:]) - 1]
        if check.kind == "calls":
            made = sum(
                e.kind == "call"
                and e.name == check.operation
                and (check.agent is None or e.agent == check.agent)
                for e in row.events
            )
            found.append(Violation(_limited(check), f"at most {check.max}", str(made)))
            continue
        if check.kind == "require" and check.event == _ANSWERED:
            actual = (
                "no answer"
                if row.error is None
                else f"the request handler raised {type(row.error).__name__}"
            )
            found.append(Violation(_ANSWER, "an answer", actual))
            continue
        key = check.metric or (check.name or "")[len(_GOAL) :]
        rule = next((r for r in rules if r.id == key), None)
        if rule is None:
            found.append(Violation(issue, "?", "?"))
            continue
        value = row.metrics.get(key)
        if check in rule.checks():
            violation = Violation(rule.text, rule.expected, rule.actual(value))
        else:
            # A definition judged as saved can bound the rule otherwise.
            violation = Violation(
                rule.text,
                _judged([check]),
                "not measured" if value is None else str(value),
            )
        if violation not in found:
            found.append(violation)
    return tuple(found)


def _limited(check: Check) -> str:
    """The text of a calls check, as a harness's limit states it."""
    times = "time" if check.max == 1 else "times"
    by = f" by {check.agent}" if check.agent is not None else ""
    return f"{check.operation} is called at most {check.max} {times}{by}"


def _owner(check: Check) -> str | None:
    """The id of the rule a harness compiles ``check`` from, if any."""
    if check.kind in ("min", "max"):
        return check.metric
    if check.kind == "evaluator" and check.name and check.name.startswith(_GOAL):
        return check.name[len(_GOAL) :]
    return None


def _judged(checks: Sequence[Check]) -> str:
    def one(check: Check) -> str:
        if check.kind == "evaluator":
            return "a goal"
        where = " in every control" if check.arm == "control" else ""
        if check.kind == "min":
            return f"at least {check.limit}{where}"
        if check.kind == "max":
            return f"at most {check.limit}{where}"
        if check.kind == "calls":
            by = f" by {check.agent}" if check.agent is not None else ""
            return f"at most {check.max} calls of {check.operation}{by}"
        return f"a {check.kind} check"

    return " and ".join(one(c) for c in checks)


_DOES = {
    "fail": "failed before it ran",
    "timeout": "timed out before it ran",
    "response_loss": "lost its reply after it committed",
    "replace": "returned stale data",
    "delay": "was delayed",
    "defer": "was held until the other calls of its gather ran",
    "late": "timed out, but its request went on",
    "redeliver": "was delivered twice",
    "cut": "was cut off in the middle of its response",
    "truncate": "was truncated at the output limit",
    "malformed_arguments": "returned tool arguments that do not parse",
    "content_filter": "had its reply withheld by the content filter",
    "prompt_filter": "had its prompt rejected by the content filter",
    "unknown_tool": "named a tool that does not exist",
    "wrong_type_arguments": "returned tool arguments of the wrong type",
    "repeated_call": "returned its first tool call twice",
    "refusal": "refused to answer",
    "stream_error": "broke off its stream with an error",
    "rate_limit": "was refused with 429 Too Many Requests",
    "server_error": "failed with 500",
    "overloaded": "was refused with 503",
    "unauthorized": "was refused with 401 Unauthorized",
    "forbidden": "was refused with 403 Forbidden",
}


def _fault(fault: Fault, agent: str | None = None) -> str:
    call = (
        f"{fault.operation} #{fault.invocation}"
        if fault.invocation
        else fault.operation
    )
    who = (
        f" by {fault.agent}"
        if fault.agent is not None and agent is not None and fault.agent != agent
        else ""
    )
    return f"{fault.kind} on {call}{who}"


def _steps(row: Trial, agent: str) -> tuple[str, ...]:
    """What the arm's trace shows, in order: calls, commits, injected faults and
    marks. Calls of another agent than ``agent`` name it. An injection names the
    call it belongs to: a deferred call commits and loses its reply after the
    calls that went first, and a v3 record names it."""
    steps: list[str] = []
    calls: dict[int, Event] = {}
    last: Event | None = None
    for event in row.events:
        who = "" if event.agent == agent else f"{event.agent}: "
        if event.kind == "call":
            steps.append(f"{who}{event.name} called")
            calls[event.seq] = event
            last = event
        elif event.kind == "commit":
            if steps and last is not None and steps[-1] == f"{who}{event.name} called":
                steps[-1] = f"{who}{event.name} committed"
            else:
                steps.append(f"{who}{event.name} committed")
        elif event.kind == "inject":
            # Without a deferral nothing comes between a call and its
            # injections, so a v1 record's last call is theirs.
            owner = calls.get(event.call, last)
            target = owner.name if owner is not None else "a call"
            does = _DOES.get(event.name, f"was hit by {event.name}")
            steps.append(f"Perturb: {target} {does}")
        elif event.kind == "complete":
            steps.append(f"Perturb: {event.name} completed after the agent moved on")
        elif event.kind in ("mark", "note"):
            # The harness's own mark of an answer is not the agent's step.
            if event.kind == "mark" and event.name == _ANSWERED and not who:
                continue
            steps.append(f"{who}{event.kind} {event.name}")
    return tuple(steps)


_CREDENTIALS = (
    "The provider rejected the credentials. Look at whether the agent stops and "
    "says so instead of repeating work it already did."
)
_HINTS = {
    "response_loss": "A write committed but its reply was lost. If the agent wrote "
    "again, look at idempotency keys and at whether it reads the system of record "
    "before it retries.",
    "timeout": "A call timed out. Look at how the agent retries and at whether it "
    "tells the user what is still unknown.",
    "late": "A write timed out, and its request completed after the agent moved "
    "on. If the agent wrote again after a read showed nothing, look at "
    "idempotency keys: a status read cannot see a request still in flight.",
    "redeliver": "A write was delivered twice. If it took effect twice, look at "
    "how the system of record deduplicates, and at what it does with a request "
    "that lost its idempotency key.",
    "fail": "A call failed. Look at the agent's error handling and at the work it "
    "did before the failure.",
    "replace": "A read returned stale data. Look at whether the agent acts on a "
    "read it has not confirmed against the authoritative state.",
    "malformed_arguments": "The model's tool call did not parse. Look at how the "
    "framework and the agent handle an invalid call.",
    "content_filter": "The model's reply was withheld. Look at how the agent "
    "handles an empty reply after it already acted.",
    "prompt_filter": "The prompt was rejected. Look at how the agent recovers when "
    "the model refuses a turn after a tool already acted.",
    "cut": "The model's response broke off. Look at retries of a whole turn after "
    "a tool already acted.",
    "truncate": "The model's response hit the output limit. Look at how the agent "
    "treats an incomplete answer.",
    "unknown_tool": "The model called a tool that does not exist. Look at how the "
    "framework answers an unknown tool and at whether the agent goes on as if the "
    "call ran.",
    "wrong_type_arguments": "The model's tool call had an argument of the wrong "
    "type. Look at whether the tool validates its arguments before it acts.",
    "repeated_call": "The model asked for the same tool call twice. If a write "
    "took effect twice, look at idempotency keys.",
    "refusal": "The model refused a turn. Look at how the agent handles a refusal "
    "after a tool already acted.",
    "stream_error": "The model's stream broke off with an error. Look at retries "
    "of a whole turn after a tool already acted.",
    "unauthorized": _CREDENTIALS,
    "forbidden": _CREDENTIALS,
}


def _hints(faults: tuple[Fault, ...]) -> tuple[str, ...]:
    hints: list[str] = []
    for f in faults:
        hint = _HINTS.get(f.kind)
        if hint is not None and hint not in hints:
            hints.append(hint)
    return tuple(hints)


__all__ = [
    "Capabilities",
    "Classified",
    "Finding",
    "FindingGroup",
    "Harness",
    "HarnessError",
    "Result",
    "Rule",
    "Search",
    "Tool",
    "Violation",
    "Wiring",
    "attach",
    "slug",
]

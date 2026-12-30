"""Attach Perturb to an existing agent (ADR 0037).

A harness builds a fresh environment and a fresh agent for every arm, wires the
agent's tools and model through the session, runs one prompt, and measures the
business rules on the environment, never on the agent's answer. Everything it
runs goes through :func:`perturb.run` and :func:`perturb.explore`: a rule is a
metric and a built-in check, a goal is an evaluator that only a control must
satisfy, and a finding is an ordinary definition that the harness can run again.
"""

from __future__ import annotations

import inspect
import re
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
from dataclasses import dataclass, field, replace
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
)
from .engine import run as _run
from .exploration import MAX_BUDGET, MAX_DEPTH, Exploration, _bounded
from .exploration import explore as _explore
from .model import Capability, Check, Experiment, Fault, label
from .reporting import _finding, _publish, claim, report, report_exploration

E = TypeVar("E")
A = TypeVar("A")

# The largest metric a record holds.
MAX_METRIC = 1_000_000
# A rule's id is a metric name; a goal's evaluator adds "goal." to it.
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
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")


class HarnessError(ValueError):
    """The harness was used in a way that cannot give evidence, such as an agent
    built once and reused across arms, or a rule that measured a value it cannot
    judge. The arm ends as Infrastructure Error; summaries print this message,
    which never holds the agent's data."""


@dataclass(frozen=True)
class Tool:
    """A tool the agent offers its model, as its framework describes it.
    ``read_only`` is structured metadata, such as MCP's ``readOnlyHint``, or
    None when the framework states nothing."""

    name: str
    description: str = ""
    parameters: Mapping[str, object] | None = field(default=None, compare=False)
    read_only: bool | None = None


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
        if self.goal:
            return [Check("evaluator", name=_GOAL + self.id)]
        if not self.counted:
            return [Check("min", self.id, 1)]
        checks = []
        if self.at_least is not None:
            checks.append(Check("min", self.id, self.at_least))
        if self.at_most is not None:
            checks.append(Check("max", self.id, self.at_most))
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
                "Model errors (fail as 500, timeout; rate_limit 429 on request)",
                "supported" if model else "model not wired through Perturb",
            ),
            (
                "Model responses (cut, truncate, malformed_arguments, content_filter, "
                "prompt_filter)",
                "supported on Chat Completions and Responses"
                if model
                else "model not wired through Perturb",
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
            lines.append(
                f"  {c.tool.name:<{width}}  {c.capability:<5}  {c.source:<8}  "
                f"{evidence}".rstrip()
            )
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
        faulted: frozenset[str] | None = None,
    ) -> None:
        self._harness = harness
        self._environment = environment
        self._session = session
        self._faulted = faulted
        self.offered: list[Tool] = []
        self.seams: dict[str, Mapping[str, Intervention]] = {}

    @property
    def environment(self) -> E:
        return self._environment

    @property
    def discovering(self) -> bool:
        return self._session is None

    def faulted(self, operation: str) -> bool:
        """Whether this arm can fault ``operation``: false while discovering, and
        for a seam that a search stage leaves out. An adapter wraps a seam only
        when it is faulted and otherwise passes the dependency through."""
        return self._session is not None and (
            self._faulted is None or operation in self._faulted
        )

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
        return "; ".join(_fault(f) for f in self.faults)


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
            if row.outcome != "Failed" or "unhandled" in row.issues:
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


@dataclass(frozen=True)
class Stage:
    """One search of an exploration: what it tried and the core exploration that
    records every candidate it ran."""

    title: str
    exploration: Exploration


class Search:
    """The outcome of an exploration: its findings, each with the rule it broke,
    the trigger, what happened and how to reproduce it.

    An exploration runs in stages, each a complete core search with its own
    control; ``skipped`` says why a planned stage did not run. A fault set that
    an earlier stage already reported is not reported again."""

    def __init__(
        self,
        harness: Harness[Any, Any],
        stages: Sequence[Stage],
        skipped: str | None = None,
    ) -> None:
        if not stages:
            raise ValueError("A search has at least one stage")
        self.stages = tuple(stages)
        self.skipped = skipped
        self._name = harness.name
        self._rules = harness.rules
        self._goals = any(r.goal for r in harness.rules)
        found: list[Finding] = []
        reported: set[frozenset[Fault]] = set()
        for stage in self.stages:
            e = stage.exploration
            violating = [c for c in e.candidates if c.verdict == "violation"]
            for candidate, definition in zip(violating, e.findings, strict=True):
                key = frozenset(candidate.faults)
                if key in reported:
                    continue
                reported.add(key)
                n = len(found) + 1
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
                        steps=()
                        if treatment is None
                        else _steps(treatment, self._name),
                        hints=_hints(candidate.faults),
                        definition=replace(
                            definition, name=f"{e.design.name[:50]}-finding-{n}"
                        ),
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
        self._written: Path | None = None

    def _where(self, finding: Finding | None) -> str:
        if self._written is None:
            name = (
                "finding-N.json"
                if finding is None
                else f"finding-{finding.number}.json"
            )
            return f"{name} (call write())"
        if finding is None:
            return str(self._written)
        return str(self._written / f"finding-{finding.number}.json")

    @property
    def control(self) -> Verdict:
        """How the agent did without faults: every stage's control must pass."""
        controls = {s.exploration.control for s in self.stages}
        for verdict in ("violation", "incomplete"):
            if verdict in controls:
                return cast(Verdict, verdict)
        return "passed"

    @property
    def complete(self) -> bool:
        """Whether every planned stage ran every candidate it proposed."""
        return self.skipped is None and all(s.exploration.complete for s in self.stages)

    @property
    def verdict(self) -> Verdict:
        if self.control != "passed":
            return self.control
        verdicts = {s.exploration.verdict for s in self.stages}
        if "violation" in verdicts:
            return "violation"
        if verdicts != {"passed"} or self.skipped is not None:
            return "incomplete"
        return "passed"

    @property
    def passed(self) -> bool:
        return self.verdict == "passed"

    def summary(self) -> str:
        e = self.stages[0].exploration
        lines = []
        if self.control != "passed":
            lines.append(
                f"{self._name} {e.variant}: the agent did not pass without faults "
                f"({self.control}), so no fault was explored."
            )
            lines += self._failed_control()
            return "\n".join(lines)
        count = len(self.findings)
        groups = len(self.groups)
        lines.append(
            f"Perturb found {count} finding{'s' if count != 1 else ''} in "
            f"{self._name} ({e.variant}), in {groups} group{'s' if groups != 1 else ''}."
            if count
            else f"Perturb found no finding in {self._name} ({e.variant})."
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
        lines.append("")
        for stage in self.stages:
            s = stage.exploration
            ran = len(s.candidates)
            state = (
                "complete"
                if s.complete
                else "incomplete: the budget or a stop ended it before every "
                "candidate ran"
            )
            lines.append(
                f"{stage.title}: {ran} candidate{'s' if ran != 1 else ''} of up to "
                f"{s.depth} fault{'s' if s.depth != 1 else ''}; {state}."
            )
        if self.skipped is not None:
            lines.append(self.skipped)
        candidates = [c for s in self.stages for c in s.exploration.candidates]
        incomplete = sum(c.verdict == "incomplete" for c in candidates)
        if incomplete:
            lines.append(
                f"{incomplete} candidate{'s' if incomplete != 1 else ''} did not "
                "finish with evidence (a fault that never fired, a missing measure "
                "or an infrastructure error); they are not passes."
            )
        if not candidates:
            lines.append(
                "No candidate ran: the control made no call that Perturb could fault."
            )
        varied = {
            (v.operation, v.agent, v.invocation)
            for s in self.stages
            for v in s.exploration.varied
        }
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
        for stage in self.stages:
            e = stage.exploration
            row = next(
                (r for r in e.baseline if r.arm == "control" and r.outcome != "Passed"),
                None,
            )
            if row is None:
                continue
            lines = [f"  trial {row.trial} control: {row.outcome}"]
            for v in _violations(row, e.design, self._rules):
                lines.append(
                    f"    broke: {v.rule} (expected {v.expected}, actual {v.actual})"
                )
            steps = _steps(row, self._name)
            if steps:
                lines.append("    Last steps observed:")
                first = max(0, len(steps) - _LAST_STEPS)
                lines += [
                    f"      {n}. {s}" for n, s in enumerate(steps[first:], first + 1)
                ]
            if row.outcome != "Failed" or "unhandled" in row.issues:
                lines.append(f"    issues: {', '.join(row.issues)}")
            if row.error is not None:
                lines.append(f"    error: {_described(row.error)}")
            lines.append("  Run the prompt without faults to debug it.")
            return lines
        return []

    def assert_passed(self) -> None:
        if not self.passed:
            raise AssertionError(self.summary())

    def write(self, directory: str | Path) -> Path:
        """Write one finding-N.json per finding and, for each stage,
        explore.json, explore.html and junit.xml in ``stage-N``. Finding files
        and stage folders of an earlier search are removed; a stage folder that
        holds anything else is left alone. Every folder is claimed before
        anything is written."""
        path = Path(directory)
        for evidence in ("run.json", "pool.json", "explore.json"):
            if (path / evidence).exists():
                raise ValueError(
                    f"{path} holds {evidence}; write the search to another folder"
                )
        for n in range(1, len(self.stages) + 1):
            claim(path / f"stage-{n}", "exploration")
        # A finding run cannot read is refused before anything is written.
        outputs = {
            f"finding-{f.number}.json": _finding(f.definition, f.number)
            for f in self.findings
        }
        for n, stage in enumerate(self.stages, 1):
            report_exploration(stage.exploration, path / f"stage-{n}")
        stale = [
            p
            for p in path.glob("finding-*.json")
            if re.fullmatch(r"finding-[0-9]+\.json", p.name) and p.name not in outputs
        ]
        _publish(path, outputs, remove=stale)
        for folder in path.glob("stage-*"):
            number = re.fullmatch(r"stage-([1-9][0-9]*)", folder.name)
            if (
                number is None
                or int(number[1]) <= len(self.stages)
                or not folder.is_dir()
            ):
                continue
            files = list(folder.iterdir())
            if files and all(
                f.is_file()
                and re.fullmatch(
                    r"explore\.json|explore\.html|junit\.xml|finding-[0-9]+\.json",
                    f.name,
                )
                for f in files
            ):
                for f in files:
                    f.unlink()
                folder.rmdir()
        self._written = path
        return path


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
        self.rules: list[Rule] = []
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
        capabilities = await self.capabilities()
        if isinstance(definition, Experiment):
            plan = definition
        else:
            plan = Experiment.load(
                definition, custom=frozenset(self._interventions or {})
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
        prompt: str,
        *,
        budget: int = 256,
        depth: int = 2,
        trials: int | None = None,
        variant: str = "custom",
    ) -> Search:
        """Run the prompt once without faults, then try faults at the calls the
        agent made, at most ``budget`` candidates, and report each minimal fault
        set that broke a rule.

        The search runs in stages, breadth before depth. The first tries every
        fault alone at every call, including the kinds a seam adds, such as a
        model's malformed tool arguments. The second, with the budget left,
        combines faults at the tools, where business effects happen, up to
        ``depth`` per candidate, while the seams pass through. Without seams one
        stage does both."""
        capabilities = await self.capabilities()
        operations = capabilities.operations
        if not operations:
            raise ValueError(
                "Perturb found no tool or model to fault; wire the agent's tools "
                "and model through the harness"
            )
        depth = _bounded("depth", depth, MAX_DEPTH)
        budget = _bounded("budget", budget, MAX_BUDGET)
        variant = label(variant)
        tools = {n: c for n, c in operations.items() if n not in capabilities.seams}

        def vocabulary(faulted: Mapping[str, Capability]) -> tuple[Fault, ...]:
            # A search needs one fault to start from; a stale fixture adds the
            # replace effect with its value.
            return (
                Fault(next(iter(faulted)), "fail"),
                *(Fault(n, "replace", value=_STALE) for n in capabilities.stale),
            )

        plan = self._plan(vocabulary(operations), trials)

        async def search(
            depth: int, budget: int, faulted: Mapping[str, Capability]
        ) -> Exploration:
            design = replace(plan, faults=vocabulary(faulted))
            return await _explore(
                design,
                self._scenario(prompt, frozenset(faulted)),
                target=self.name,
                operations=faulted,
                variant=variant,
                depth=depth,
                budget=budget,
                evaluators=self._evaluators(design),
                interventions=self._interventions
                if set(faulted) & set(capabilities.seams)
                else None,
            )

        if not capabilities.seams or depth == 1:
            alone = "Every fault" if depth == 1 else "Every fault, alone and combined"
            exploration = await search(depth, budget, operations)
            return Search(self, [Stage(alone, exploration)])
        breadth = await search(1, budget, operations)
        stages = [Stage("Every fault, alone", breadth)]
        left = budget - len(breadth.candidates)
        skipped = None
        if breadth.control == "passed" and not tools:
            skipped = "The agent has no tool, so faults were not combined."
        elif breadth.control == "passed" and (not breadth.complete or left < 1):
            skipped = (
                "Tool faults were not combined: the budget ran out first; raise "
                "budget to search further."
            )
        elif breadth.control == "passed":
            depthwise = await search(depth, left, tools)
            stages.append(Stage("Tool faults, combined", depthwise))
        return Search(self, stages, skipped)

    def _plan(self, faults: tuple[Fault, ...], trials: int | None) -> Experiment:
        if not self.rules:
            raise ValueError("State at least one invariant or goal first")
        if not faults:
            raise ValueError("Give at least one fault")
        return Experiment(
            name=self.name,
            target=self.name,
            hypothesis=f"The business rules of {self.name} hold when a dependency "
            "fails",
            faults=faults,
            checks=self._checks(),
            trials=self.trials if trials is None else trials,
            seed=self.seed,
            max_calls=self.max_calls,
            deadline_ms=self.deadline_ms,
        )

    def _checks(self) -> tuple[Check, ...]:
        checks = tuple(c for rule in self.rules for c in rule.checks())
        if self.answers:
            # A request that ends in an exception is a failure of the agent,
            # whatever it left behind; any reader recomputes it from the mark.
            checks += (_ANSWER_CHECK,)
        return checks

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
        ids = {r.id for r in self.rules}
        for check in saved:
            if check == _ANSWER_CHECK or _owner(check) in ids:
                continue
            if check.kind == "evaluator":
                return (
                    f"The definition needs the host goal {check.name!r}, which this "
                    "harness does not state"
                )
            return (
                f"The definition judges {_judged([check])}, which no rule of this "
                "harness states"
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
        )

    def _scenario(
        self, prompt: str, faulted: frozenset[str] | None = None
    ) -> Callable[[Session], Awaitable[dict[str, int]]]:
        async def scenario(session: Session) -> dict[str, int]:
            async with self._open() as environment:
                self._fresh(environment, "env")
                wiring = Wiring[E](self, environment, session, faulted)
                agent = await _value(self._agent(environment, wiring))
                self._fresh(agent, "agent")
                if self._instrument is not None:
                    self._instrument(agent, wiring)
                try:
                    await self._send(agent, prompt)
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
) -> Harness[E, A]:
    """Attach Perturb to an existing agent.

    ``agent(environment, wiring)`` builds the agent, as production builds it,
    on the arm's fresh ``environment()``; it builds the model client on
    :func:`perturb.adapters.transport.wire_model` and plain tool functions with
    :func:`perturb.adapters.tools.wire_tools`, unless a framework adapter's
    ``instrument`` wires them. ``send(agent, prompt)`` runs
    one request. ``commits`` gives each tool that writes a probe that reads the
    version of the system of record; ``reads`` names tools that only read;
    ``stale`` gives a read the stale answer it returns under a ``replace``
    fault. Every other tool is an opaque call. An environment may be a context
    manager, or have ``aclose`` or ``close``; the harness closes it after each
    arm. With ``answers``, the default, every arm must also satisfy "The
    request gets an answer": ``send`` returns rather than raises; turn it off
    for a handler that may raise by design."""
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
    )


async def _value(value: object) -> Any:
    return await value if inspect.isawaitable(value) else value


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
        if check.kind == "min":
            return f"at least {check.limit}"
        if check.kind == "max":
            return f"at most {check.limit}"
        return f"a {check.kind} check"

    return " and ".join(one(c) for c in checks)


_DOES = {
    "fail": "failed before it ran",
    "timeout": "timed out before it ran",
    "response_loss": "lost its reply after it committed",
    "replace": "returned stale data",
    "delay": "was delayed",
    "defer": "was held until the other calls of its gather ran",
    "cut": "was cut off in the middle of its response",
    "truncate": "was truncated at the output limit",
    "malformed_arguments": "returned tool arguments that do not parse",
    "content_filter": "had its reply withheld by the content filter",
    "prompt_filter": "had its prompt rejected by the content filter",
    "rate_limit": "was refused with 429 Too Many Requests",
    "server_error": "failed with 500",
    "overloaded": "was refused with 503",
}


def _fault(fault: Fault) -> str:
    call = (
        f"{fault.operation} #{fault.invocation}"
        if fault.invocation
        else fault.operation
    )
    return f"{fault.kind} on {call}"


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
        elif event.kind in ("mark", "note"):
            # The harness's own mark of an answer is not the agent's step.
            if event.kind == "mark" and event.name == _ANSWERED and not who:
                continue
            steps.append(f"{who}{event.kind} {event.name}")
    return tuple(steps)


_HINTS = {
    "response_loss": "A write committed but its reply was lost. If the agent wrote "
    "again, look at idempotency keys and at whether it reads the system of record "
    "before it retries.",
    "timeout": "A call timed out. Look at how the agent retries and at whether it "
    "tells the user what is still unknown.",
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
    "Stage",
    "Tool",
    "Violation",
    "Wiring",
    "attach",
    "slug",
]

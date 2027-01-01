"""Local paired trials. A hook observes dispatch, not the meaning of a payload."""

from __future__ import annotations

import asyncio
import os
import platform
import threading
import time
from collections import Counter
from collections.abc import (
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import contextmanager, suppress
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field, replace
from functools import wraps
from types import MappingProxyType
from typing import (
    Any,
    Concatenate,
    Generic,
    Literal,
    NamedTuple,
    ParamSpec,
    Protocol,
    TypedDict,
    TypeVar,
    cast,
    overload,
)

from ._encoding import canonical_object
from .model import (
    CLOCK_LIMIT,
    LEGACY,
    SDK_VERSION,
    V3,
    VERSION,
    Capability,
    Check,
    CustomPhase,
    Experiment,
    Fault,
    Outcome,
    Phase,
    RecordedScript,
    Registered,
    check_manifest,
    integer,
    label,
)
from .obligations import (
    KINDS,
    Decision,
    Fact,
    admit,
    decide,
    decision_document,
    fact_document,
)

T = TypeVar("T")
P = ParamSpec("P")
Verdict = Literal["passed", "violation", "incomplete"]
# Why an assurance did not pass (ADR 0027).
Reason = Literal[
    "failure", "attrition", "no_tolerance", "repeated_seed", "too_few", "uniform"
]
# Bounds what one arm adds to a record, so the largest record stays readable.
MAX_METRICS = 256
# Waits on an arm's clock beyond this stop the arm, so that a loop of waits
# ends instead of spinning (ADR 0065).
WAIT_LIMIT = 4096
# The mark of an exception whose message the core wrote (ADR 0050). Exceptions
# take no weak references, so the mark is an attribute that holds this object.
_AUTHORED = object()
E = TypeVar("E", bound=BaseException)


def _authored(error: E) -> E:
    """Mark ``error`` as one whose message the core wrote: it names labels and
    limits, never a payload, so a summary may print it."""
    error._perturb_authored = _AUTHORED  # type: ignore[attr-defined]
    return error


def _cause(error: BaseException) -> str:
    """An exception as a summary states it: the message only when the core
    wrote it. Any other message can hold a prompt, a reply or customer data; a
    test log or JUnit file would keep it, so the row's error holds it in memory."""
    name = type(error).__name__
    if getattr(error, "_perturb_authored", None) is _AUTHORED:
        return f"{name}: {error}"
    return f"{name} (message not shown; read the row's error)"


class Injected(Exception):
    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


class Unchanged(Exception):
    """Raised by a replacement, or the fixture it calls, when the value it would
    return equals what the real read returns. A perturb.dev/v3alpha1 record then
    states the ``replace`` ineffective, and the call goes on to its later rules
    and its read (ADR 0073); a v1 arm ends as Infrastructure Error."""

    def __init__(self) -> None:
        super().__init__("The replacement equals the real value")


class _Pending:
    """What an adapter's replacement returns when its answer comes from another
    thread: the engine awaits ``answer`` as part of the replacement."""

    def __init__(self, answer: Awaitable[Any]) -> None:
        self.answer = answer


class ExperimentStopped(BaseException):
    """Stops the arm. Like cancellation it bypasses ``except Exception`` handlers.

    Adapters must let it propagate; a framework that swallows it cannot hide the
    stop because the session re-raises it when the arm finishes.
    """


@dataclass(frozen=True)
class Receipt(Generic[T]):
    """What a write did: its value for the agent, whether it changed state and
    the exception its action ended in. ``committed`` is None when the host
    cannot tell; only perturb.dev/v3alpha1 definitions record that, as an
    ``unknown`` event."""

    value: T
    committed: bool | None
    error: Exception | None = None

    @classmethod
    def unknown(cls, value: T) -> Receipt[T]:
        """A receipt for a write whose effect the host cannot determine, such
        as a request that timed out at a remote service after it may have
        posted."""
        return cls(value, None)

    @staticmethod
    def failed(error: Exception, committed: bool | None) -> Receipt[Any]:
        """A receipt for a write whose action raised ``error``, saying whether
        it changed state first (None when the host cannot tell). In
        perturb.dev/v3alpha1 the call records the commit or the unknown effect
        and then raises ``error`` to the agent, unless a ``response_loss``
        selected for the call applies after the commit and raises in its
        place. In perturb.dev/v1 the call only raises ``error``."""
        if not isinstance(error, Exception):
            raise TypeError("Receipt.failed takes the exception the write raised")
        return Receipt[Any](None, committed, error)


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    name: str
    agent: str
    rule: int = 0
    # perturb.dev/v3alpha1 only: the seq of the call an injection or commit
    # belongs to, whether an injection ended that call, and what it did to the
    # call: applied, ineffective or unknown.
    call: int = 0
    stop: bool | None = None
    exposure: str | None = None
    # perturb.dev/v3alpha1 only: a call made inside a gather with another
    # member, where exploration can hold it with defer.
    gather: bool = False
    # perturb.dev/v3alpha1 with domains only (ADR 0030): the arm's virtual
    # clock, in milliseconds, when the event was recorded.
    time: int | None = None

    def document(self, attempts: bool = False) -> dict[str, object]:
        doc: dict[str, object] = {
            "seq": self.seq,
            "kind": self.kind,
            "name": self.name,
            "agent": self.agent,
            "rule": self.rule,
        }
        if attempts and self.kind in ("inject", "commit", "unknown", "complete"):
            doc["call"] = self.call
            if self.kind == "inject":
                doc["stop"] = self.stop
                doc["exposure"] = self.exposure
        if attempts and self.gather:
            doc["gather"] = True
        if self.time is not None:
            doc["time"] = self.time
        return doc


@dataclass(frozen=True)
class Trial:
    trial: int
    arm: Literal["control", "treatment"]
    outcome: Outcome
    issues: tuple[str, ...]
    metrics: dict[str, int]
    events: tuple[Event, ...]
    # The exception behind an Infrastructure Error or an unhandled fault, or the
    # one an attached agent's request handler raised, for the calling test
    # only. Records never contain it: its text can hold customer data.
    error: BaseException | None = field(default=None, compare=False, repr=False)
    # perturb.dev/v3alpha1 with declared facts (ADR 0026): what the host
    # reported, and one decision for each fact check. A row that ended without
    # a decision keeps neither, as it keeps no metrics.
    facts: tuple[Fact, ...] = ()
    decisions: tuple[Decision, ...] = ()


class Assurance(TypedDict):
    """Whether evaluable treatments rule out a failure rate (ADR 0027).

    ``bound`` and ``confidence`` are basis points; with no tolerance declared
    they are null, as is ``required``, the fewest failure-free evaluable
    treatments that rule the bound out. ``failed`` counts failed evaluable
    treatments; a violation outside them, such as a failed control, still
    makes the verdict ``violation``.
    """

    bound: int | None
    confidence: int | None
    evaluated: int
    failed: int
    required: int | None
    verdict: Verdict
    reason: Reason | None


def _evaluable(row: Trial, run: Run) -> bool:
    """A treatment whose outcome the statistics count: Passed or Failed, with
    injection evidence and only check issues. In perturb.dev/v3alpha1 a
    treatment that ended on an unhandled fault, or that the call cap stopped
    after it broke a calls check, after every rule applied counts too, as a
    failure (ADR 0060, ADR 0062); v1 leaves it out."""
    if row.arm != "treatment" or not any(e.rule for e in row.events):
        return False
    if run.api_version == V3 and (
        row.issues == ("unhandled",) or row.issues[-1:] == ("exhausted",)
    ):
        applied = {
            e.rule
            for e in row.events
            if e.kind == "inject" and e.exposure in (None, "applied")
        }
        return len(applied) == len(run.design.faults)
    return row.outcome in ("Passed", "Failed") and all(
        i.startswith("check-") for i in row.issues
    )


def _required(bound: int, confidence: int) -> int:
    """The fewest failure-free trials that rule out a failure rate of ``bound``
    at ``confidence``, both in basis points: the smallest n with
    (1 - bound)^n <= 1 - confidence, in exact integer arithmetic."""
    n, survive, scale = 1, 10000 - bound, 10000
    while survive * 10000 > (10000 - confidence) * scale:
        n, survive, scale = n + 1, survive * (10000 - bound), scale * 10000
    return n


def _assurance(
    bound: int | None,
    confidence: int | None,
    planned: int,
    evaluated: int,
    failed: int,
    distinct: int | None,
    verdict: Verdict,
    *,
    repeated: bool = False,
) -> Assurance:
    """The assurance of treatments with these counts. ``verdict`` is what the
    arms decided, ``distinct`` the number of trace patterns, or None when the
    definition declares its sampling, and ``repeated`` whether pooled runs
    share a seed modulo 10,000 and so repeat their draws."""
    if (bound is None) != (confidence is None):
        raise ValueError("State a confidence exactly with a bound")
    if bound is not None and (type(bound) is not int or not 10 <= bound <= 9999):
        raise ValueError("The bound is 10 to 9999 basis points")
    if confidence is not None and (
        type(confidence) is not int or not 5000 <= confidence <= 9999
    ):
        raise ValueError("The confidence is 5000 to 9999 basis points")
    required = None
    if bound is not None and confidence is not None:
        required = _required(bound, confidence)
    outcome: Verdict = "incomplete"
    reason: Reason | None
    if verdict == "violation" or failed > 0:
        outcome, reason = "violation", "failure"
    elif verdict == "incomplete" or evaluated < planned:
        reason = "attrition"
    elif required is None:
        reason = "no_tolerance"
    elif repeated:
        reason = "repeated_seed"
    elif evaluated < required:
        reason = "too_few"
    elif distinct is not None and distinct <= 1:
        reason = "uniform"
    else:
        outcome, reason = "passed", None
    return {
        "bound": bound,
        "confidence": confidence,
        "evaluated": evaluated,
        "failed": failed,
        "required": required,
        "verdict": outcome,
        "reason": reason,
    }


def _assurance_text(assurance: Assurance) -> str:
    """One line that states what the treatments rule out."""

    def percent(points: int) -> str:
        return f"{points // 100}.{points % 100:02d}%"

    reason = f" ({assurance['reason']})" if assurance["reason"] else ""
    counts = (
        f"{assurance['evaluated']} evaluated, {assurance['failed']} failed: "
        f"{assurance['verdict']}{reason}"
    )
    if assurance["bound"] is None or assurance["confidence"] is None:
        return f"Assurance: independent trials with no tolerance declared; {counts}"
    return (
        f"Assurance: at most {percent(assurance['bound'])} failures at "
        f"{percent(assurance['confidence'])} confidence needs "
        f"{assurance['required']} evaluable treatments; {counts}"
    )


def _arms(run: Run) -> Verdict:
    """What the arms decided, before any declared tolerance: ``passed`` when
    every planned arm passed, ``violation`` when an arm is Failed, otherwise
    ``incomplete``."""
    complete = (
        bool(run.results)
        and len(run.results) == 2 * run.design.trials
        and all(
            row.outcome == "Passed"
            and row.trial == index // 2 + 1
            and row.arm == ("control" if index % 2 == 0 else "treatment")
            and (row.arm == "control" or any(e.rule for e in row.events))
            for index, row in enumerate(run.results)
        )
    )
    if complete:
        return "passed"
    if any(row.outcome == "Failed" for row in run.results):
        return "violation"
    return "incomplete"


@dataclass(frozen=True)
class Run:
    name: str
    target: str
    variant: str
    results: tuple[Trial, ...]
    design: Experiment
    # Provenance differs by SDK and host; two runs with the same evidence are equal.
    manifest: Mapping[str, str] = field(default_factory=dict, compare=False)
    api_version: str = VERSION
    # What the host registered (ADR 0052), stated by perturb.dev/v3alpha1
    # records only; a declaration, not evidence.
    registered: Registered | None = field(default=None, compare=False)

    def document(self) -> dict[str, object]:
        facts = bool(self.design.facts) or self.design.profile is not None

        def row(r: Trial) -> dict[str, object]:
            doc: dict[str, object] = {
                "trial": r.trial,
                "arm": r.arm,
                "outcome": r.outcome,
                "issues": list(r.issues),
                "metrics": dict(r.metrics),
                "events": [e.document(self.api_version == V3) for e in r.events],
            }
            if facts:
                doc["facts"] = [fact_document(f) for f in r.facts]
                doc["decisions"] = [decision_document(d) for d in r.decisions]
            return doc

        doc: dict[str, object] = {
            "apiVersion": self.api_version,
            "name": self.name,
            "target": self.target,
            "variant": self.variant,
            "results": [row(r) for r in self.results],
            "design": self.design.definition(self.api_version),
        }
        if self.api_version == V3:
            if self.registered is None:
                raise ValueError(f"A {V3} record states what the host registered")
            doc["registered"] = self.registered.document()
        if self.api_version != LEGACY:
            doc["verdict"] = self.verdict
            if (assurance := self.assurance) is not None:
                doc["assurance"] = dict(assurance)
            doc["manifest"] = dict(self.manifest)
        if self.api_version == V3:
            return canonical_object(doc)
        return doc

    @property
    def assurance(self) -> Assurance | None:
        """For a definition that declares independent sampling (ADR 0027), the
        failure rate its evaluable treatments rule out; None otherwise. It is
        ``passed`` only when every planned arm passed and at least
        ``required`` treatments were evaluated, ``incomplete`` with reason
        ``no_tolerance`` when the definition states no tolerance."""
        plan = self.design
        if plan.sampling != "independent":
            return None
        rows = [row for row in self.results if _evaluable(row, self)]
        return _assurance(
            plan.tolerance,
            plan.confidence,
            plan.trials,
            len(rows),
            sum(row.outcome == "Failed" for row in rows),
            None,
            _arms(self),
        )

    @property
    def verdict(self) -> Verdict:
        """The run's result in one word, as ``run.json`` states it.

        ``passed`` when every planned arm passed; ``violation`` when an arm is
        Failed (a check was violated or an injected signal went unhandled);
        ``incomplete`` when the run did not pass for any other reason. They match
        the CLI exit codes 0, 1 and 3. For a definition that declares
        independent sampling it is the verdict of :attr:`assurance`, so too few
        evaluable treatments for the tolerance are ``incomplete``.
        """
        assurance = self.assurance
        return _arms(self) if assurance is None else assurance["verdict"]

    @property
    def passed(self) -> bool:
        return self.verdict == "passed"

    def assert_passed(self) -> None:
        if self.passed:
            return
        lines = [f"{self.name} ({self.variant}) did not pass:"]
        for r in self.results:
            if r.outcome != "Passed":
                line = f"  trial {r.trial} {r.arm}: {r.outcome} {list(r.issues)}"
                if r.error is not None:
                    line += f" caused by {_cause(r.error)}"
                lines.append(line)
        if len(self.results) < 2 * self.design.trials:
            lines.append(
                f"  {len(self.results)} of {2 * self.design.trials} arms ran; "
                "a failed control skips its treatment and a terminal outcome ends the run"
            )
        if (assurance := self.assurance) is not None:
            lines.append(f"  {_assurance_text(assurance)}")
        raise AssertionError("\n".join(lines))


class Scenario(Protocol):
    def __call__(self, session: Session, /) -> Awaitable[Mapping[str, int]]: ...


@dataclass(frozen=True)
class Observation:
    """One finished arm, as an evaluator sees it."""

    trial: int
    treatment: bool
    events: tuple[Event, ...]
    metrics: Mapping[str, int]
    # The facts the host reported in the arm (ADR 0026).
    facts: tuple[Fact, ...] = ()

    @property
    def arm(self) -> Literal["control", "treatment"]:
        return "treatment" if self.treatment else "control"


@dataclass(frozen=True)
class FaultContext:
    """What a custom fault handler knows about the injection it performs.

    ``trial`` is the trial number, ``rule`` the 1-based fault index in the
    definition and ``call`` the arm's global call number. ``attempt`` is the
    call's attempt, ``session.attempt`` inside it: a handler that returns
    ``continue`` leaves the effect to an adapter, which reports with
    ``session.expose(attempt, rule, applied)`` whether it changed anything. The
    handler runs inside the operation call, in the scenario's async context, so
    a ``ContextVar`` set by the scenario is visible to it.
    """

    fault: Fault
    trial: int
    rule: int
    call: int
    agent: str
    attempt: int = 0


Evaluator = Callable[[Observation], bool | None]
Intervention = Callable[[FaultContext], Awaitable[Literal["continue", "fail"]]]


class _Phased:
    __slots__ = ("_handler", "phase")

    def __init__(self, phase: Phase, handler: Intervention) -> None:
        self.phase = phase
        self._handler = handler

    def __call__(self, context: FaultContext) -> Awaitable[Literal["continue", "fail"]]:
        return self._handler(context)


def phased(phase: Phase, handler: Intervention) -> Intervention:
    """Declare where the effect of a custom kind whose handler continues acts:
    ``dispatch`` (what is sent, or whether it is), ``response`` (what comes
    back) or ``admit`` (before the call is sent, the default). In
    perturb.dev/v3alpha1, ``run`` and ``explore`` refuse two rules that could act
    in one dispatch or response phase of one call. The phase travels with the
    returned handler through dictionary merges; wrapping it again loses it."""
    if phase not in ("admit", "dispatch", "response"):
        raise ValueError(
            "Declare admit, dispatch or response; acknowledge belongs to "
            "response_loss, which acts after the write commits"
        )
    if not callable(handler):
        raise TypeError("Pass the handler whose phase this declares")
    return _Phased(phase, handler)


def phase_of(handler: Intervention) -> Phase:
    """The phase :func:`phased` declared for ``handler``, else ``admit``."""
    return handler.phase if isinstance(handler, _Phased) else "admit"


def _retrieve(item: asyncio.Future[T]) -> None:
    """Mark an abandoned task's exception as observed to avoid loop warnings."""
    if item.done() and not item.cancelled():
        item.exception()


def _killed() -> bool:
    return os.environ.get("PERTURB_STOP") == "1"


class _Schedule:
    """One arm's rule counters, outages and virtual clock, shared by dispatch
    and evidence verification."""

    def __init__(self, plan: Experiment, trial: int, enabled: bool):
        self._seed = plan.seed
        self._trial = trial
        self.faults = plan.faults if enabled else ()
        self.marks: set[str] = set()
        self._counts = [0] * len(self.faults)
        self.hits = [0] * len(self.faults)
        self.calls = 0
        # v3alpha1 consumes a response_loss limit when the write commits, not
        # when it is called, so deferred writes cannot exceed it.
        self.at_commit = plan.api_version == V3
        # The arm's virtual clock in milliseconds (ADR 0030), the outages that
        # are down with the time each began, and those that ended.
        self.clock = 0
        self._members = {d.name: frozenset(d.operations) for d in plan.domains}
        self.down: dict[int, int] = {}
        self._over: set[int] = set()

    def enter(self, name: str, agent: str) -> list[tuple[int, Fault]]:
        self.calls += 1
        selected = []
        for idx, fault in enumerate(self.faults):
            if (
                fault.operation != name
                or fault.agent not in (None, agent)
                or (fault.after and fault.after not in self.marks)
            ):
                continue
            self._counts[idx] += 1
            sample = (
                self._seed + self._trial * 1009 + (idx + 1) * 9176 + self.calls * 7919
            ) % 10000
            if (
                fault.invocation in (None, self._counts[idx])
                and fault.start <= self.calls <= fault.end
                and (
                    self.hits[idx] < fault.limit
                    or (self.at_commit and fault.kind == "response_loss")
                )
                and sample < fault.chance
            ):
                selected.append((idx, fault))
        return selected

    def lost(self, rules: list[tuple[int, Fault]]) -> int | None:
        """The response_loss rule a committing call applies, if any."""
        return next(
            (
                idx
                for idx, f in rules
                if f.kind == "response_loss"
                and (not self.at_commit or self.hits[idx] < f.limit)
            ),
            None,
        )

    # Outages (ADR 0030). Each returns the transitions it makes, in the order
    # they are recorded: (kind, rule index, virtual time).

    def _release(self, idx: int) -> tuple[str, int, int]:
        del self.down[idx]
        self._over.add(idx)
        return ("release", idx, self.clock)

    def _begin(self) -> list[tuple[str, int, int]]:
        """Begin each outage that is due: not yet begun, its mark recorded and
        the arm's next call inside its window."""
        begun = []
        for idx, f in enumerate(self.faults):
            if (
                f.kind == "outage"
                and idx not in self.down
                and idx not in self._over
                and (f.after is None or f.after in self.marks)
                and f.start <= self.calls + 1 <= f.end
            ):
                self.down[idx] = self.clock
                begun.append(("outage", idx, self.clock))
        return begun

    def opening(self) -> list[tuple[str, int, int]]:
        """At the start of the arm."""
        return self._begin()

    def marked(self, name: str) -> list[tuple[str, int, int]]:
        """After a mark: the outages it ends, then those it begins."""
        self.marks.add(name)
        ended = [
            self._release(idx)
            for idx in sorted(self.down)
            if self.faults[idx].until == name
        ]
        return ended + self._begin()

    def entering(self) -> list[tuple[str, int, int]]:
        """Before a call: the outages whose window it leaves, then those whose
        window it enters."""
        ended = [
            self._release(idx)
            for idx in sorted(self.down)
            if self.faults[idx].end < self.calls + 1
        ]
        return ended + self._begin()

    def covering(self, name: str) -> int | None:
        """The first outage that is down and takes down ``name``."""
        return next(
            (
                idx
                for idx in sorted(self.down)
                if name in self._members[str(self.faults[idx].domain)]
            ),
            None,
        )

    def struck(self, idx: int) -> list[tuple[str, int, int]]:
        """After an outage fails a call: its release if that was its last."""
        if idx in self.down and self.hits[idx] >= self.faults[idx].limit:
            return [self._release(idx)]
        return []

    def due(self) -> tuple[int, int] | None:
        """The next timed release: (time, rule index), earliest first."""
        return min(
            (
                (begun + int(self.faults[idx].ms or 0), idx)
                for idx, begun in self.down.items()
                if self.faults[idx].ms is not None
            ),
            default=None,
        )

    def lapse(self, at: int, idx: int) -> tuple[str, int, int]:
        """Release a timed outage at its time, which ``due`` gave."""
        self.clock = at
        return self._release(idx)


class _Late:
    """A write request that a ``late`` injection ended (ADR 0064): the engine
    keeps its action and runs it once, after ``remaining`` later calls of the
    arm, once the virtual clock reaches ``due``, or when the host settles."""

    __slots__ = (
        "action",
        "agent",
        "call",
        "due",
        "injection",
        "name",
        "remaining",
        "rule",
    )

    def __init__(
        self,
        call: int,
        rule: int,
        name: str,
        agent: str,
        action: Callable[[], Awaitable[object]],
        remaining: int | None,
        due: int | None,
        injection: int,
    ) -> None:
        self.call = call
        self.rule = rule
        self.name = name
        self.agent = agent
        self.action = action
        self.remaining = remaining
        self.due = due
        self.injection = injection


class _Facts:
    """What exploration may place at one call: whether another member of its
    gather could go first, the custom kinds its adapter offers, and whether it
    committed. A perturb.dev/v3alpha1 record shows the gather (``gather``) and
    the commit (the ``call`` of a ``commit`` event); a v1 record shows neither,
    and no record shows the offers."""

    __slots__ = ("committed", "concurrent", "offers")

    def __init__(self, concurrent: bool, offers: frozenset[str]) -> None:
        self.concurrent = concurrent
        self.offers = offers
        self.committed = False


class _Group:
    """Turns for the members of one ``session.gather``.

    An operation of a member starts only when no member of the group is running
    code: every member waits for an operation, is deferred, sleeps on the arm's
    clock or has finished. The lowest-numbered waiting member goes first; when
    none waits, the clock advances to the earliest wake-up, ties in the order
    the waits began, and that member goes (ADR 0065); when none sleeps,
    deferred members resume in the order they were deferred. So the order of
    operations and the time of every event do not depend on timing.
    """

    def __init__(self, size: int, advance: Callable[[int], None]):
        self.state = ["running"] * size
        self.busy = [False] * size
        self._turns: dict[int, asyncio.Future[None]] = {}
        self._deferred: list[int] = []
        # The members that sleep on the arm's clock: (wake-up time, order).
        self._sleeping: dict[int, tuple[int, int]] = {}
        self._advance = advance

    def alone(self, member: int) -> bool:
        """Whether every other member has finished, so that a deferral of
        this member has nothing to let go first (#106)."""
        return all(s == "done" for i, s in enumerate(self.state) if i != member)

    def earliest(self) -> int | None:
        """The earliest time a sleeping member wakes up."""
        return min((w for w, _ in self._sleeping.values()), default=None)

    def _pump(self) -> None:
        if "running" in self.state:
            return
        if "waiting" in self.state:
            member = self.state.index("waiting")
        elif awake := [m for m in self._sleeping if not self._turns[m].done()]:
            # A member whose wait was cancelled leaves by itself.
            member = min(awake, key=self._sleeping.__getitem__)
            wake, _ = self._sleeping.pop(member)
            self._advance(wake)
        elif self._deferred:
            member = self._deferred.pop(0)
        else:
            return
        self.state[member] = "running"
        turn = self._turns.pop(member)
        if not turn.done():
            turn.set_result(None)

    async def wait(
        self,
        member: int,
        state: Literal["waiting", "deferred", "sleeping"],
        wake: tuple[int, int] | None = None,
    ) -> None:
        turn = asyncio.get_running_loop().create_future()
        self.state[member] = state
        self._turns[member] = turn
        if state == "deferred":
            self._deferred.append(member)
        if wake is not None:
            self._sleeping[member] = wake
        self._pump()
        try:
            await turn
        except BaseException:
            if self._turns.get(member) is turn:
                self._turns.pop(member, None)
                if member in self._deferred:
                    self._deferred.remove(member)
                self._sleeping.pop(member, None)
                if self.state[member] == state:
                    self.state[member] = "running"
                self._pump()
            raise

    def finish(self, member: int) -> None:
        self.state[member] = "done"
        self._turns.pop(member, None)
        if member in self._deferred:
            self._deferred.remove(member)
        self._sleeping.pop(member, None)
        self._pump()


class _Batch:
    """The tool calls of one model answer that an adapter runs at once (ADR
    0067): the indexes that have arrived, and once the batch started, the
    gather its members run in, by index, or None for a member alone."""

    __slots__ = ("count", "arrived", "started", "group", "positions", "running")

    def __init__(self, count: int) -> None:
        self.count = count
        self.arrived: set[int] = set()
        self.started = False
        self.group: _Group | None = None
        self.positions: dict[int, int] = {}
        self.running = 0


class Clock:
    """An arm's virtual clock, in milliseconds from the start of the arm (ADR
    0030). Waiting on it advances it at once instead of waiting in real time,
    so a five-minute outage fits in a test. A definition that declares domains
    records its time on every event; a ``delay`` advances it too, and with
    domains it does not wait in real time either. With domains, the members of
    a gather share the clock: a member that waits, or whose call a ``delay``
    holds, sleeps while the others run, and the clock advances to the earliest
    wake-up only when every member waits (ADR 0065). The arm deadline stays on
    the real clock, and the virtual clock is never a latency."""

    __slots__ = ("_session",)

    def __init__(self, session: Session) -> None:
        self._session = session

    @property
    def now(self) -> int:
        return self._session._schedule.clock

    async def sleep(self, ms: int) -> None:
        """Advance the clock by ``ms`` (0 to 86,400,000), ending each outage
        whose time is up on the way. In a definition with domains, a gather
        member that waits outside an operation sleeps until the other members
        wait too, and the clock then advances to the earliest wake-up (ADR
        0065). Waiting outside an operation from a spawned task, or while one
        can run, from a gather member in a definition without domains, or from
        the scenario while a gather member can run, is a host defect: the arm
        ends as Infrastructure Error. So is a wait inside an operation that
        would pass a sleeping member's wake-up. A wait past 86,400,000 ms, or
        more than 4,096 waits in an arm, stop the arm."""
        await self._session._sleep(ms)


def _locked(
    fn: Callable[Concatenate[Session, P], T],
) -> Callable[Concatenate[Session, P], T]:
    """Run a synchronous step of the session under its ledger."""

    @wraps(fn)
    def step(self: Session, /, *args: P.args, **kwargs: P.kwargs) -> T:
        with self._ledger:
            return fn(self, *args, **kwargs)

    return step


class Session:
    def __init__(
        self,
        plan: Experiment,
        operations: Mapping[str, Capability],
        trial: int,
        enabled: bool,
        stop: Callable[[], bool],
        interventions: Mapping[str, Intervention],
    ):
        self._operations = operations
        self._trial = trial
        self._plan = plan
        self._schedule = _Schedule(plan, trial, enabled)
        self._stop = stop
        self._interventions = interventions
        # Guards the record and the state it is decided from: the events, facts,
        # marks, outages, clock, first defect and end of the arm. A worker thread
        # can mark, note or observe while the loop records a call. It is held
        # only for short synchronous steps, never across an await or the host's
        # stop callback, which could wait for a thread that records.
        self._ledger = threading.RLock()
        self._events: list[Event] = []
        self._closed = False
        self._aborted = False
        # The call cap stopped the arm (R-SCHED-10), not the host (#77).
        self._capped = False
        # A cancelled request left its call owing an injection (#48).
        self._interrupted = False
        self._failure: BaseException | None = None
        # When the arm's deadline passes, on the monotonic clock. A worker that
        # waits for the loop reads it, for a blocked loop cannot act on it.
        self._deadline: float | None = None
        # Such a worker found the loop blocked, so the deadline could not act.
        self._stalled = False
        self._lock = asyncio.Lock()
        self._executing: ContextVar[int] = ContextVar("dispatch", default=0)
        self._member: ContextVar[tuple[_Group, int] | None] = ContextVar(
            "member", default=None
        )
        self._children: list[asyncio.Task[object]] = []
        self._members: list[asyncio.Task[object]] = []
        # Every signal this arm raised, by identity: only these may escape as
        # an unhandled fault (R-OUT-6).
        self._signals: list[Injected] = []
        # What an attached agent's request handler raised, for the row's error
        # in memory only: the harness records the failure as a missing answer.
        self._cause: BaseException | None = None
        # Facts about each call, by the seq of its call event, for exploration.
        self._facts: dict[int, _Facts] = {}
        # Facts the host reported about its system of record (ADR 0026).
        self._observed: list[Fact] = []
        # Injections whose handler continued, by (attempt, rule): the index of
        # the inject event that waits for an adapter to report its exposure.
        self._open: dict[tuple[int, int], int] = {}
        # Whether the running code is a spawned task, which cannot wait on the
        # arm's clock outside an operation.
        self._forked: ContextVar[bool] = ContextVar("forked", default=False)
        # The calls whose operation has not returned. A task spawned inside an
        # operation keeps its call, but names it in a fact only while it runs.
        self._running: set[int] = set()
        # The requests late injections hold, in the order their calls were
        # admitted (ADR 0064).
        self._held: list[_Late] = []
        # The gathers running now, whose members can sleep on the clock; how
        # many waits on the clock the arm made; and the order of the wake-ups
        # registered so far, which breaks ties (ADR 0065).
        self._groups: list[_Group] = []
        self._waits = 0
        self._order = 0
        self._transitions(self._schedule.opening())

    def spawn(
        self, work: Callable[[], Coroutine[object, object, T]]
    ) -> asyncio.Task[T]:
        self._guard()
        if len(self._children) + len(self._members) >= 256:
            self.stop()

        # The task runs in a copy of the caller's context that marks it forked.
        context = copy_context()
        context.run(self._forked.set, True)
        task = asyncio.create_task(work(), context=context)
        self._children.append(task)
        return task

    async def gather(self, *works: Callable[[], Awaitable[T]]) -> list[T]:
        """Run ``works`` at once and return their results in order.

        Perturb chooses the order of their operations: an operation starts only
        when every other member waits for one or has finished, and the first
        member goes first, so without a fault the members' operations run as if
        one member ran after another. ``defer`` makes an operation wait until
        the other members have finished. Every member runs to its end; then the
        first member's exception, in member order, is raised. A member cannot
        run another gather or two operations at once.
        """
        self._guard()
        if self._member.get() is not None:
            raise self._fail(
                RuntimeError("session.gather cannot run inside a member of a gather")
            )
        if len(self._children) + len(self._members) + len(works) > 256:
            self.stop()
        group = _Group(len(works), self._wake)

        async def member(index: int, work: Callable[[], Awaitable[T]]) -> T:
            self._member.set((group, index))
            try:
                return await work()
            finally:
                group.finish(index)

        tasks = [asyncio.create_task(member(i, w)) for i, w in enumerate(works)]
        self._members.extend(cast(list[asyncio.Task[object]], tasks))
        self._groups.append(group)
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._groups.remove(group)
        if self._aborted or any(
            not t.cancelled() and isinstance(t.exception(), ExperimentStopped)
            for t in tasks
        ):
            self._aborted = True
            raise ExperimentStopped
        for task in tasks:
            if task.cancelled():
                raise asyncio.CancelledError
            exc = task.exception()
            if exc is not None:
                raise exc
        return [task.result() for task in tasks]

    @property
    def treatment(self) -> bool:
        return bool(self._schedule.faults)

    @property
    def attempt(self) -> int | None:
        """The attempt the current operation belongs to: the seq of its call
        event, or None outside an operation. A simulator can store it with an
        effect so that a check can tell which attempt changed its state."""
        return self._executing.get() or None

    @property
    def number(self) -> int:
        return self._trial

    @property
    def seed(self) -> int:
        """The run's seed. With :attr:`number` it lets a host seed a stand-in
        for a model or service, so that a record reproduces its draws."""
        return self._plan.seed

    @property
    def clock(self) -> Clock:
        """The arm's virtual clock (ADR 0030)."""
        return Clock(self)

    @property
    def operations(self) -> Mapping[str, Capability]:
        """Registered boundaries, for adapters that route framework calls."""
        return MappingProxyType(dict(self._operations))

    def stop(self) -> None:
        """Abort the arm: cancel its managed children and raise ``ExperimentStopped``."""
        self._halt()
        raise ExperimentStopped

    def _halt(self) -> None:
        with self._ledger:
            self._aborted = True
        for child in (*self._children, *self._members):
            loop = child.get_loop()
            if asyncio._get_running_loop() is loop:
                child.cancel()
            else:
                # A task may be cancelled only on its loop's thread. A closed
                # loop has no work left to cancel.
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(child.cancel)

    def _fail(self, error: BaseException, *, authored: bool = True) -> BaseException:
        """Latch a host or adapter defect: the arm ends as Infrastructure Error
        even if a framework swallows the exception. ``authored`` is false for an
        exception the host raised, whose message a summary must not print."""
        if authored:
            _authored(error)
        with self._ledger:
            if self._failure is None:
                self._failure = error
        return error

    def _signal(self, kind: str) -> Injected:
        signal = _authored(Injected(kind))
        self._signals.append(signal)
        return signal

    def _label(self, value: object) -> str:
        """A label the record can hold. Refusing one is a host defect: a
        framework that turned the error into a tool error would keep the call
        out of the record, and the arm could pass."""
        try:
            return label(value)
        except ValueError as error:
            raise self._fail(error) from None

    def _escaped(self, error: BaseException) -> bool:
        """Whether an exception that left the scenario is an unhandled fault: a
        signal this arm raised, or a group whose leaves all are (R-OUT-6). A
        task group or an SDK's client session wraps the signal in a group; a
        signal the arm did not raise is the host's own error."""
        if isinstance(error, BaseExceptionGroup):
            return all(self._escaped(e) for e in error.exceptions)
        return any(error is signal for signal in self._signals)

    def _ended(self) -> BaseException:
        """Work on an arm that has ended is a host defect: the call never
        runs, so a framework that swallowed the error could let the arm pass."""
        return self._fail(RuntimeError("Session ended; join all work before returning"))

    def _poll(self) -> None:
        # The stop callback is host code, so it runs without the ledger.
        if not (self._closed or self._aborted) and (_killed() or self._stop()):
            self._halt()

    def _guard(self) -> None:
        self._poll()
        with self._ledger:
            self._check_active()

    def _check_active(self) -> None:
        if self._closed:
            raise self._ended()
        if self._aborted:
            self._halt()
            raise ExperimentStopped
        if self._interrupted:
            raise self._fail(
                RuntimeError(
                    "A cancelled request ended the arm; it records no more work"
                )
            )

    def _interrupt(self) -> None:
        """A request was cancelled while its call still owed an injection: a
        selected rule not yet recorded, a custom handler that had not answered,
        or a failure or replacement that a deferral held (#48). The record
        cannot show what the call did, so the arm ends as Infrastructure Error
        and records no more work. A cancellation of the arm itself, by its
        stop, deadline or caller or when it ends, is not one."""
        with self._ledger:
            if self._aborted or self._closed:
                return
            self._interrupted = True
            self._fail(
                RuntimeError(
                    "A request was cancelled before its call recorded its "
                    "selected injections"
                )
            )

    @contextmanager
    def _recording(self) -> Iterator[None]:
        """One step of a host report, from any thread: the arm can neither end
        nor record anything else between the check and the last event."""
        self._poll()
        with self._ledger:
            # The arm can end while the stop callback runs.
            self._check_active()
            yield

    def _close(self) -> tuple[Event, ...]:
        with self._ledger:
            self._closed = True
            return tuple(self._events)

    async def _expire(self, task: asyncio.Future[Any]) -> None:
        """Deadline: cancel the arm, allow a short grace period, then abandon it."""
        with self._ledger:
            self._aborted = True
            self._closed = True
        task.cancel()
        managed = [*self._children, *self._members]
        for child in managed:
            child.cancel()
        # One shared grace period for the scenario and its children, as in .NET.
        running: list[asyncio.Future[Any]] = [task, *managed]
        await asyncio.wait(running, timeout=1.0)
        _retrieve(task)
        for child in managed:
            _retrieve(child)

    async def _finish(self, *, unhandled: bool = False) -> tuple[Event, ...]:
        with self._ledger:
            self._closed = True
        pending_children = [task for task in self._children if not task.done()]
        pending_members = [task for task in self._members if not task.done()]
        for task in (*pending_children, *pending_members):
            task.cancel()
        if self._children or pending_members:
            await asyncio.gather(
                *self._children, *pending_members, return_exceptions=True
            )
            if self._aborted:
                raise ExperimentStopped
            if not unhandled:
                if pending_members:
                    raise RuntimeError("Await session.gather before returning")
                if pending_children or any(
                    task.cancelled()
                    or (
                        (exc := task.exception()) is not None and not self._escaped(exc)
                    )
                    for task in self._children
                ):
                    raise RuntimeError(
                        "Await successful session children before returning"
                    )
        if self._lock.locked():
            async with self._lock:
                # An abort takes precedence over the unjoined work it interrupted.
                if self._aborted or _killed() or self._stop():
                    raise ExperimentStopped
                if not unhandled:
                    raise RuntimeError("Scenario returned with unjoined operations")
        if self._aborted or _killed() or self._stop():
            raise ExperimentStopped
        return self._close()

    @_locked
    def _emit(
        self,
        kind: str,
        name: str,
        agent: str,
        rule: int = 0,
        call: int = 0,
        stop: bool | None = None,
        exposure: str | None = None,
        gather: bool = False,
    ) -> None:
        if len(self._events) >= 2048:
            self.stop()
        if not self._schedule.at_commit:
            call, stop, exposure, gather = 0, None, None, False
        self._events.append(
            Event(
                len(self._events) + 1,
                kind,
                name,
                agent,
                rule,
                call,
                stop,
                exposure,
                gather,
                self._schedule.clock if self._plan.timed else None,
            )
        )

    @_locked
    def _transitions(self, made: list[tuple[str, int, int]]) -> None:
        """Record the outages that began or ended (ADR 0030)."""
        for kind, idx, _ in made:
            self._emit(kind, str(self._schedule.faults[idx].domain), "perturb", idx + 1)

    @_locked
    def _advance(self, ms: int) -> None:
        """Advance the arm's clock, recording each timed release on the way.
        Past the clock's limit the arm stops. Passing the wake-up of a
        sleeping gather member is a host defect: that member would wake late
        (ADR 0065)."""
        target = self._schedule.clock + ms
        if target > CLOCK_LIMIT:
            self.stop()
        if any((w := g.earliest()) is not None and w < target for g in self._groups):
            raise self._fail(
                RuntimeError(
                    "A wait on the arm's clock would pass the wake-up of a "
                    "sleeping gather member"
                )
            )
        self._wake(target)

    @_locked
    def _wake(self, target: int) -> None:
        """Move the clock to ``target``, recording the timed releases it passes
        at their own times."""
        while (due := self._schedule.due()) is not None and due[0] <= target:
            self._transitions([self._schedule.lapse(*due)])
        self._schedule.clock = target

    @_locked
    def _wakeup(self, ms: int) -> tuple[int, int]:
        """A wake-up ``ms`` from now and the order it was registered in. One
        past the clock's limit stops the arm at once."""
        target = self._schedule.clock + ms
        if target > CLOCK_LIMIT:
            self.stop()
        self._order += 1
        return target, self._order

    async def _sleep(self, ms: int) -> None:
        self._guard()
        if (
            not isinstance(ms, int)
            or isinstance(ms, bool)
            or not 0 <= ms <= CLOCK_LIMIT
        ):
            raise self._fail(
                ValueError(f"Wait 0 to {CLOCK_LIMIT} virtual milliseconds")
            )
        self._waits += 1
        if self._waits > WAIT_LIMIT:
            self.stop()
        member = self._member.get()
        if not self._executing.get():
            spawned = self._forked.get() or any(not t.done() for t in self._children)
            if member is not None and self._plan.timed and not spawned:
                # A member sleeps until every member waits: the group then
                # wakes the earliest (ADR 0065).
                group, index = member
                await group.wait(index, "sleeping", self._wakeup(ms))
                self._guard()
                return
            # Outside an operation, other running work could record events
            # before or after the wait, so the time of its events would depend
            # on timing.
            if (
                member is not None
                or spawned
                or any(not t.done() for t in self._members)
            ):
                raise self._fail(
                    RuntimeError(
                        "Wait on the arm's clock outside an operation only when "
                        "no spawned task can run, from a gather member only in "
                        "a definition with domains, and from the scenario only "
                        "when no gather member can run"
                    )
                )
        self._advance(ms)
        await asyncio.sleep(0)
        self._guard()

    @_locked
    def _exposed(self, index: int, exposure: str) -> None:
        if self._schedule.at_commit:
            self._events[index] = replace(self._events[index], exposure=exposure)

    def expose(self, attempt: int, rule: int, applied: bool) -> None:
        """Report what a custom effect did after its handler returned
        ``continue``: ``applied`` if it changed what the agent received, False if
        it changed nothing, as a rewrite of a response that has nothing to
        rewrite. ``attempt`` and ``rule`` name the injection, as its
        ``FaultContext`` does. A perturb.dev/v3alpha1 record states the answer;
        an injection nobody reports stays ``unknown``. Reporting an injection
        that does not wait for a report is a host defect: the arm ends as
        Infrastructure Error."""
        self._guard()
        if not isinstance(applied, bool):
            raise self._fail(TypeError("applied must be True or False"))
        index = self._open.pop((attempt, rule), None)
        if index is None:
            raise self._fail(
                ValueError(
                    f"No injection of rule {rule} into attempt {attempt} "
                    "waits for its exposure"
                )
            )
        self._exposed(index, "applied" if applied else "ineffective")

    def _try_expose(self, attempt: int, rule: int, applied: bool) -> bool:
        """``expose`` unless the arm has ended, reached its deadline or is
        stopping: then the report is dropped and the effect stays ``unknown``."""
        if self._closed:
            return False
        if self._aborted or _killed() or self._stop():
            return False
        self.expose(attempt, rule, applied)
        return True

    def mark(self, name: str, *, agent: str = "agent") -> None:
        """Record a state that rules (``after``) and checks can refer to. Like
        ``note`` and ``observe``, it can be called from any thread until the arm
        ends; a later call is a host defect."""
        with self._recording():
            self._emit("mark", self._label(name), self._label(agent))
            self._transitions(self._schedule.marked(name))

    def note(self, name: str, *, agent: str = "agent") -> None:
        """Record a diagnostic observation. Rules and checks ignore notes, and
        ``within`` windows do not count them, so observing never changes a verdict."""
        with self._recording():
            self._emit("note", self._label(name), self._label(agent))

    def observe(self, fact: Fact) -> None:
        """Report a fact of the system of record, such as a posted hold or a
        complete ledger, for the definition's fact checks (perturb.dev/v3alpha1,
        ADR 0026). The record anchors it after the events recorded so far and
        names the call whose operation reports it, or none outside an operation.

        A definition without declared facts or a profile records none, so one
        simulator serves v1 definitions too. A fact the definition does not allow (an
        undeclared role, a slot outside its range, a second seal, a fact after
        the seal that closes it, a fact the profile's evaluator refuses, or more
        than 64 in an arm) is a host defect: the arm ends as Infrastructure Error."""
        with self._recording():
            try:
                if type(fact) is not Fact or fact.anchor != 0 or fact.call != 0:
                    raise ValueError("Report a Fact without an anchor or a call")
                fact._validate(lambda _: None)
                if not self._plan.facts and self._plan.profile is None:
                    return
                admit(self._plan, self._observed, fact)
            except ValueError as error:
                raise self._fail(error) from None
            call = self._executing.get()
            self._observed.append(
                replace(
                    fact,
                    anchor=len(self._events),
                    call=call if call in self._running else 0,
                )
            )

    @overload
    async def _dispatch(
        self,
        name: str,
        agent: str,
        action: Callable[[], Awaitable[T]],
        capability: Literal["read"],
        replacement: Callable[[str], T] | None = None,
        *,
        offers: frozenset[str] = frozenset(),
    ) -> T | str: ...

    @overload
    async def _dispatch(
        self,
        name: str,
        agent: str,
        action: Callable[[], Awaitable[T]],
        capability: Literal["call", "write"],
        *,
        offers: frozenset[str] = frozenset(),
    ) -> T: ...

    async def _dispatch(
        self,
        name: str,
        agent: str,
        action: Callable[[], Awaitable[T]],
        capability: Capability,
        replacement: Callable[[str], T] | None = None,
        *,
        offers: frozenset[str] = frozenset(),
    ) -> T | str:
        """Run one operation. ``offers`` names the custom fault kinds that the
        calling adapter can apply to it, for exploration to try there."""
        self._label(agent)
        registered = self._operations.get(name)
        if registered != capability:
            if registered is None:
                problem = (
                    f"Operation {name!r} is not registered; "
                    f"add it to run(operations=...) as {capability}"
                )
            else:
                problem = (
                    f"Operation {name!r} is registered as {registered}; "
                    f"call session.{registered}() for it, not session.{capability}()"
                )
            raise self._fail(ValueError(problem))
        if self._executing.get():
            raise self._fail(
                RuntimeError(f"Operation {name!r} was called inside another operation")
            )
        member = self._member.get()
        if member is not None:
            group, index = member
            if group.state[index] != "running" or group.busy[index]:
                raise self._fail(
                    RuntimeError(
                        "A member of session.gather runs one operation at a time"
                    )
                )
            group.busy[index] = True
        try:
            if member is not None:
                await member[0].wait(member[1], "waiting")
            await self._lock.acquire()
            held = [True]
            try:
                return await self._admitted(
                    name, agent, action, capability, replacement, member, held, offers
                )
            finally:
                if held[0]:
                    self._lock.release()
        finally:
            if member is not None:
                member[0].busy[member[1]] = False

    async def _defer(
        self, member: tuple[_Group, int] | None, held: list[bool], deferrals: list[int]
    ) -> None:
        """Let the other members of the group go first, releasing the lock so
        that they can. Outside a gather, and in one whose other members have
        all finished, the call keeps the lock, so that a spawned task cannot
        go first either (R-GATHER-2, #106). The deferral is applied when any
        event but a note or an outage transition was recorded while it
        waited: a mark or an event of another call, an unknown effect
        included. Notes never count, so observing cannot change exposure; a
        transition counts through the mark or call that caused it."""
        if member is None or not deferrals or member[0].alone(member[1]):
            return
        self._lock.release()
        held[0] = False
        start = len(self._events)
        try:
            await member[0].wait(member[1], "deferred")
            await self._lock.acquire()
        finally:
            # A cancelled request ends its call here, as the deferral has held
            # it so far (#48).
            if any(
                e.kind not in ("note", "outage", "release")
                for e in self._events[start:]
            ):
                for index in deferrals:
                    self._exposed(index, "applied")
        held[0] = True
        self._guard()

    async def _park(
        self, member: tuple[_Group, int], held: list[bool], ms: int
    ) -> None:
        """A delay at a call of a gather member in a definition with domains:
        the call sleeps on the arm's clock, releasing the lock so that the
        other members can run until it wakes (ADR 0065)."""
        wake = self._wakeup(ms)
        self._lock.release()
        held[0] = False
        await member[0].wait(member[1], "sleeping", wake)
        await self._lock.acquire()
        held[0] = True
        self._guard()

    async def _due(self) -> None:
        """Before a call is admitted: count it for every held late request and
        complete those it makes due, in the order their calls were admitted. A
        request timed by ``ms`` is due once the clock has reached its time."""
        clock = self._schedule.clock
        due = []
        for item in self._held:
            if item.remaining is not None:
                item.remaining -= 1
                if item.remaining == 0:
                    due.append(item)
            elif item.due is not None and item.due <= clock:
                due.append(item)
        for item in due:
            self._held.remove(item)
            await self._complete(item)

    async def _complete(self, item: _Late) -> None:
        """Run a held request once, under the operation lock, as the call it
        belongs to, and record what it did. Its injection is then applied. Its
        reply and its error reach nobody: the agent saw a timeout long ago."""
        self._emit("complete", item.name, item.agent, item.rule, item.call)
        self._exposed(item.injection, "applied")
        token = self._executing.set(item.call)
        self._running.add(item.call)
        try:
            try:
                result = await item.action()
            except asyncio.CancelledError:
                # The record cannot show what the request did.
                if not (self._aborted or self._closed):
                    self._interrupted = True
                    self._fail(
                        RuntimeError(
                            "A request was cancelled while a late request completed"
                        )
                    )
                raise
            except Exception as exc:
                # Nobody can receive the error, so the record could not show
                # what the request did: a host defect.
                self._fail(exc, authored=False)
                raise
            if (
                not isinstance(result, Receipt)
                or not isinstance(result.committed, (bool, type(None)))
                or not isinstance(result.error, (Exception, type(None)))
            ):
                raise self._fail(
                    TypeError(
                        f"The action for write {item.name!r} must return "
                        "Receipt(value, committed)"
                    )
                )
            if result.committed is None:
                self._emit("unknown", item.name, item.agent, call=item.call)
            elif result.committed:
                self._emit("commit", item.name, item.agent, call=item.call)
                self._facts[item.call].committed = True
        finally:
            self._running.discard(item.call)
            self._executing.reset(token)

    async def settle(self) -> None:
        """Complete every request that a ``late`` injection still holds, in the
        order their calls were admitted (perturb.dev/v3alpha1, ADR 0064). Call
        it when the agent has finished and before measuring: a request that
        never completes leaves its injection ineffective, so the arm is Not
        Exercised. It does nothing when nothing is held. Calling it inside an
        operation, or while a spawned task or a gather member can run, is a
        host defect: the arm ends as Infrastructure Error."""
        self._guard()
        if (
            self._executing.get()
            or self._member.get() is not None
            or self._forked.get()
            or any(not t.done() for t in (*self._children, *self._members))
        ):
            raise self._fail(
                RuntimeError(
                    "Settle outside an operation, when no spawned task or gather "
                    "member can run"
                )
            )
        async with self._lock:
            while self._held:
                await self._complete(self._held.pop(0))

    async def _admitted(
        self,
        name: str,
        agent: str,
        action: Callable[[], Awaitable[T]],
        capability: Capability,
        replacement: Callable[[str], T] | None,
        member: tuple[_Group, int] | None,
        held: list[bool],
        offers: frozenset[str],
    ) -> T | str:
        self._guard()
        if self._schedule.calls >= self._plan.max_calls or len(self._events) > 2028:
            self._capped = True
            self.stop()
        if self._held:
            # The late requests due at this call complete before it, and
            # before the outage transitions of its window.
            await self._due()
        facts = _Facts(
            member is not None and len(member[0].state) > 1,
            frozenset(k for k in offers if k in self._interventions),
        )
        # The outage transitions of the call's window, the call, the rules it
        # selects and the outage that fails it are one step: a mark from another
        # thread comes before all of them or after.
        with self._ledger:
            if len(self._events) > 2028:
                self._capped = True
                self.stop()
            self._transitions(self._schedule.entering())
            call = len(self._events) + 1
            self._emit("call", name, label(agent), gather=facts.concurrent)
            self._facts[call] = facts
            rules = self._schedule.enter(name, agent)
            # A call into a domain that is down fails before any rule acts.
            down = self._schedule.covering(name)
            if down is not None:
                self._schedule.hits[down] += 1
                self._emit("inject", "outage", agent, down + 1, call, True, "applied")
                self._transitions(self._schedule.struck(down))
        token = self._executing.set(call)
        self._running.add(call)
        try:
            if down is not None:
                raise self._signal("outage")
            # A deferral waits after every injection of the call, right before
            # the call ends: its action, its replacement or its injected failure.
            deferrals: list[int] = []
            # Whether a cancelled request would leave the call owing an
            # injection (#48).
            owed = False
            # The redeliver injection whose action runs twice (ADR 0066).
            again: int | None = None
            try:
                for position, (idx, f) in enumerate(rules):
                    if f.kind == "response_loss":
                        continue
                    later = any(
                        g.kind != "response_loss" for _, g in rules[position + 1 :]
                    )
                    self._schedule.hits[idx] += 1
                    custom = f.kind != "defer" and f.kind in self._interventions
                    # A custom effect ends the call unless its handler says
                    # continue. A deferral changes nothing until another call
                    # goes first, a late request until it completes and a
                    # redelivery until the second delivery runs; a custom
                    # effect is unknown until it fails or an adapter reports.
                    # The gather member that a delay puts to sleep on the clock,
                    # while the others run (ADR 0065).
                    sleeper: tuple[_Group, int] | None = None
                    with self._ledger:
                        self._emit(
                            "inject",
                            f.kind,
                            agent,
                            idx + 1,
                            call,
                            f.kind not in ("delay", "defer", "redeliver"),
                            "ineffective"
                            if f.kind in ("defer", "late", "redeliver")
                            else "unknown"
                            if custom
                            else "applied",
                        )
                        injection = len(self._events) - 1
                        if f.kind == "delay" and f.ms is not None and not custom:
                            # The releases a delay passes follow its injection
                            # at once.
                            if self._plan.timed and facts.concurrent and member:
                                sleeper = member
                            else:
                                self._advance(f.ms)
                    if f.kind == "defer":
                        deferrals.append(injection)
                    elif f.kind == "late":
                        # The request goes on without the agent: the engine
                        # keeps the action, and the agent sees a timeout.
                        owed = True
                        self._held.append(
                            _Late(
                                call,
                                idx + 1,
                                name,
                                agent,
                                action,
                                f.calls,
                                None if f.ms is None else self._schedule.clock + f.ms,
                                injection,
                            )
                        )
                        # A gather delay can put an earlier call's injection last.
                        if len(self._held) > 1 and self._held[-2].call > call:
                            self._held.sort(key=lambda item: item.call)
                        await self._defer(member, held, deferrals)
                        raise self._signal("timeout")
                    elif f.kind == "redeliver":
                        # The action runs twice once the call's other effects
                        # have acted (ADR 0066).
                        again = injection
                    elif custom:
                        context = FaultContext(
                            f, self._trial, idx + 1, self._schedule.calls, agent, call
                        )
                        owed = True
                        try:
                            effect = await self._interventions[f.kind](context)
                        except Exception as exc:
                            self._fail(exc, authored=False)
                            raise
                        if effect == "fail":
                            self._exposed(injection, "applied")
                            await self._defer(member, held, deferrals)
                            raise self._signal(f.kind)
                        if effect != "continue":
                            # The message never quotes what the handler
                            # returned, which can be a payload.
                            raise self._fail(
                                ValueError(
                                    f"The handler for {f.kind!r} must return "
                                    "'continue' or 'fail'"
                                )
                            )
                        if self._schedule.at_commit:
                            self._events[injection] = replace(
                                self._events[injection], stop=False
                            )
                        self._open[(call, idx + 1)] = injection
                    elif f.ms is not None:
                        owed = later
                        if sleeper is not None:
                            await self._park(sleeper, held, f.ms)
                        else:
                            await asyncio.sleep(0 if self._plan.timed else f.ms / 1000)
                    elif f.value is not None:
                        owed = True
                        await self._defer(member, held, deferrals)
                        if replacement is None:
                            return f.value
                        try:
                            value = replacement(f.value)
                            if isinstance(value, _Pending):
                                return cast(T, await value.answer)
                            return value
                        except Unchanged:
                            if self._plan.api_version != V3:
                                raise self._fail(
                                    ValueError(f"Unchanged needs apiVersion {V3}")
                                ) from None
                        except Exception as exc:
                            self._fail(exc, authored=False)
                            raise
                        # The replacement changed nothing: the call goes on to
                        # its later rules and its read, and its deferrals have
                        # waited (ADR 0073).
                        self._events[injection] = replace(
                            self._events[injection], stop=False, exposure="ineffective"
                        )
                        deferrals.clear()
                    else:
                        owed = True
                        await self._defer(member, held, deferrals)
                        raise self._signal(f.kind)
                    self._guard()
                owed = False
                if deferrals:
                    await self._defer(member, held, deferrals)
            except asyncio.CancelledError:
                if owed:
                    self._interrupt()
                raise
            result = await action()
            copy: Receipt[Any] | None = None
            if capability == "write":
                if (
                    not isinstance(result, Receipt)
                    or not isinstance(result.committed, (bool, type(None)))
                    or not isinstance(result.error, (Exception, type(None)))
                ):
                    raise self._fail(
                        TypeError(
                            f"The action for write {name!r} must return "
                            "Receipt(value, committed)"
                        )
                    )
                # A v1 record cannot say what a failed write did.
                if result.error is not None and self._plan.api_version != V3:
                    raise result.error
                # Both deliveries run before either is recorded (ADR 0066).
                copy = (
                    await self._redeliver(name, action, again)
                    if again is not None
                    else None
                )
            if capability != "write" or not isinstance(result, Receipt):
                return result
            # What the write did and the loss of its reply are one step: nothing
            # another thread records comes between them.
            with self._ledger:
                if result.committed is None:
                    if self._plan.api_version != V3:
                        raise self._fail(
                            ValueError(
                                f"Receipt.unknown for write {name!r} needs "
                                f"apiVersion {V3}"
                            )
                        )
                    self._emit("unknown", name, agent, call=call)
                elif result.committed:
                    self._emit("commit", name, agent, call=call)
                    facts.committed = True
                if copy is not None:
                    self._redelivered(name, agent, call, copy, facts)
                if facts.committed:
                    # The reply is lost after the last delivery when one
                    # committed.
                    lost = self._schedule.lost(rules)
                    if lost is not None:
                        self._schedule.hits[lost] += 1
                        self._emit(
                            "inject",
                            "response_loss",
                            agent,
                            lost + 1,
                            call,
                            True,
                            "applied",
                        )
                        raise self._signal("response_loss")
                if result.error is not None:
                    raise result.error
            return result
        finally:
            self._running.discard(call)
            self._executing.reset(token)

    async def _redeliver(
        self, name: str, action: Callable[[], Awaitable[Any]], injection: int
    ) -> Receipt[Any] | None:
        """Deliver a write's request a second time, right after the first
        (ADR 0066). The redelivery is applied once its action runs. The agent
        gets the first result, so the second's exception, or its error, is
        dropped; its receipt, if any, is what it did."""
        self._exposed(injection, "applied")
        try:
            copy = await action()
        except Exception:
            self._guard()
            return None
        self._guard()
        if not isinstance(copy, Receipt) or not isinstance(
            copy.committed, (bool, type(None))
        ):
            raise self._fail(
                TypeError(
                    f"The action for write {name!r} must return Receipt(value, "
                    "committed), each time it is delivered"
                )
            )
        return copy

    def _redelivered(
        self, name: str, agent: str, call: int, copy: Receipt[Any], facts: _Facts
    ) -> None:
        """Record what the second delivery did, after the first."""
        if copy.committed is None:
            self._emit("unknown", name, agent, call=call)
        elif copy.committed:
            self._emit("commit", name, agent, call=call)
            facts.committed = True

    def instrument(
        self, name: str, *, agent: str = "agent"
    ) -> Callable[[Callable[P, Awaitable[T]]], Callable[P, Awaitable[T]]]:
        def decorate(fn: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
            @wraps(fn)
            async def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
                return await self.call(name, lambda: fn(*args, **kwargs), agent=agent)

            return wrapped

        return decorate

    async def read(
        self,
        name: str,
        action: Callable[[], Awaitable[T]],
        *,
        agent: str = "agent",
        replacement: Callable[[str], T] | None = None,
    ) -> T | str:
        """Observe a read. A ``replace`` fault skips ``action`` and returns
        ``replacement(label)``, or the label itself without a ``replacement``. A
        replacement that raises is a host defect: the arm ends as Infrastructure Error."""
        return await self._dispatch(name, agent, action, "read", replacement)

    async def call(
        self, name: str, action: Callable[[], Awaitable[T]], *, agent: str = "agent"
    ) -> T:
        return await self._dispatch(name, agent, action, "call")

    async def write(
        self,
        name: str,
        action: Callable[[], Awaitable[Receipt[T]]],
        *,
        agent: str = "agent",
    ) -> T:
        result = await self._dispatch(name, agent, action, "write")
        return result.value


class Port:
    """The session as an adapter drives it.

    A scenario calls ``session.read``, ``call`` and ``write``; an adapter that
    turns a framework's traffic into operations uses a port instead, which adds
    what only an adapter knows: ``offers``, the custom kinds it can apply at
    that call, for exploration to try there; ``defect``, which ends the arm as
    Infrastructure Error even if a framework swallows the exception; and
    ``expose``, its report of what a continued effect did. The shipped adapters
    use nothing else from the core. ``ExperimentStopped`` and
    ``asyncio.CancelledError`` derive from ``BaseException``, so an adapter's
    ``except Exception`` never mistakes the arm's stop or a cancelled request
    for an outcome of the exchange.
    """

    __slots__ = ("_session", "_batches")

    def __init__(self, session: Session) -> None:
        if not isinstance(session, Session):
            raise TypeError("A port drives a Session")
        self._session = session
        # The open batches of this port's model answers, by turn (ADR 0067).
        self._batches: dict[int, _Batch] = {}

    @property
    def operations(self) -> Mapping[str, Capability]:
        """The registered operations and their capabilities."""
        return self._session.operations

    def _offers(self, offers: Iterable[str]) -> frozenset[str]:
        # A kind no handler is registered for is dropped at the call, as the
        # adapter cannot apply it in this experiment.
        if isinstance(offers, str):
            raise self.defect(TypeError("offers is a collection of fault kinds"))
        return frozenset(offers)

    async def read(
        self,
        name: str,
        action: Callable[[], Awaitable[T]],
        *,
        agent: str = "agent",
        replacement: Callable[[str], T] | None = None,
        offers: Iterable[str] = (),
    ) -> T | str:
        """``session.read``, offering ``offers`` at this call."""
        return await self._session._dispatch(
            name, agent, action, "read", replacement, offers=self._offers(offers)
        )

    async def call(
        self,
        name: str,
        action: Callable[[], Awaitable[T]],
        *,
        agent: str = "agent",
        offers: Iterable[str] = (),
    ) -> T:
        """``session.call``, offering ``offers`` at this call."""
        return await self._session._dispatch(
            name, agent, action, "call", offers=self._offers(offers)
        )

    async def write(
        self,
        name: str,
        action: Callable[[], Awaitable[Receipt[T]]],
        *,
        agent: str = "agent",
        offers: Iterable[str] = (),
    ) -> T:
        """``session.write``, offering ``offers`` at this call."""
        receipt = await self._session._dispatch(
            name, agent, action, "write", offers=self._offers(offers)
        )
        return receipt.value

    async def member(
        self, turn: int, index: int, count: int, work: Callable[[], Awaitable[T]]
    ) -> T:
        """Run ``work``, the adapter's call of tool call ``index`` of the
        ``count`` that the model asked for in its answer ``turn``, as a member
        of one gather with the other calls of that answer that the framework
        runs at once (ADR 0067). ``turn`` numbers the answers this port sees,
        from 0; ``index`` is the call's place among the ``count`` calls of the
        answer that the adapter routes, from 0.

        The first call to arrive opens the answer's batch. The batch starts
        when ``count`` calls have arrived, or when no call arrived during two
        turns of the event loop; a call that never arrives is left out. Then
        each call that arrived runs ``work``: two or more run as the members of
        one gather, in index order, as ``session.gather`` runs its members, and
        their calls record ``gather``; a call alone, a call that arrives after
        its batch started and a call with ``count`` 1 run ``work`` as an
        ordinary call. Inside a member of a gather, ``work`` runs as it is. A
        turn, index or count out of range, a count that differs from the one
        the batch opened with, and an index that arrives twice are adapter
        defects."""
        session = self._session
        session._guard()
        for name, value, top in (
            ("turn", turn, 2**31 - 1),
            ("count", count, 256),
            ("index", index, (count if isinstance(count, int) else 1) - 1),
        ):
            low = 1 if name == "count" else 0
            if not isinstance(value, int) or isinstance(value, bool):
                raise self.defect(TypeError(f"A tool call's {name} is an integer"))
            if not low <= value <= top:
                raise self.defect(
                    ValueError(f"A tool call's {name} is {low} to {top}, not {value}")
                )
        if count == 1 or session._member.get() is not None:
            return await work()
        batch = self._batches.get(turn)
        if batch is None:
            batch = self._batches[turn] = _Batch(count)
        elif batch.count != count:
            raise self.defect(
                ValueError(f"Turn {turn} has {batch.count} tool calls, not {count}")
            )
        if batch.started:
            # The batch started without this call, which runs alone.
            return await work()
        if index in batch.arrived:
            raise self.defect(
                ValueError(f"Tool call {index} of turn {turn} arrived twice")
            )
        batch.arrived.add(index)
        try:
            while not batch.started:
                seen = len(batch.arrived)
                if seen == batch.count:
                    self._start(batch)
                    break
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                if not batch.started and len(batch.arrived) == seen:
                    self._start(batch)
        except BaseException:
            if batch.started:
                self._finish(turn, batch, index)
            else:
                batch.arrived.discard(index)
                if not batch.arrived and self._batches.get(turn) is batch:
                    del self._batches[turn]
            raise
        group = batch.group
        try:
            if group is None:
                return await work()
            token = session._member.set((group, batch.positions[index]))
            try:
                return await work()
            finally:
                session._member.reset(token)
        finally:
            self._finish(turn, batch, index)

    def _start(self, batch: _Batch) -> None:
        batch.started = True
        order = sorted(batch.arrived)
        batch.running = len(order)
        if len(order) > 1:
            batch.group = _Group(len(order), self._session._wake)
            batch.positions = {index: n for n, index in enumerate(order)}
            self._session._groups.append(batch.group)

    def _finish(self, turn: int, batch: _Batch, index: int) -> None:
        if batch.group is not None:
            batch.group.finish(batch.positions[index])
        batch.running -= 1
        if batch.running == 0:
            if batch.group is not None:
                self._session._groups.remove(batch.group)
            if self._batches.get(turn) is batch:
                del self._batches[turn]

    def defect(self, error: BaseException) -> BaseException:
        """Latch an adapter or host defect and return ``error`` to raise: the
        arm ends as Infrastructure Error even if a framework swallows it. A
        summary names its type and not its message, which can hold a payload."""
        return self._session._fail(error, authored=False)

    def expose(self, attempt: int, rule: int, applied: bool) -> None:
        """``session.expose``: what a continued effect did."""
        self._session.expose(attempt, rule, applied)

    def try_expose(self, attempt: int, rule: int, applied: bool) -> bool:
        """``expose`` for a report that can come after the arm ended, such as
        whether the client read a response body: once the arm has ended,
        reached its deadline or is stopping, the report is dropped, the effect
        stays ``unknown`` and the result is False. Otherwise it reports as
        ``expose`` does and returns True."""
        return self._session._try_expose(attempt, rule, applied)

    def note(self, name: str, *, agent: str = "agent") -> None:
        """``session.note``: a diagnostic observation that no rule or check reads."""
        self._session.note(name, agent=agent)


def _check(
    c: Check, events: tuple[Event, ...], metrics: Mapping[str, int], treatment: bool
) -> bool | None:
    if c.arm == "control" and treatment:
        # A goal judges the controls only: a treatment neither breaks nor
        # misses it (ADR 0053).
        return True
    if c.kind in ("agrees", "changed"):
        if c.metric is None or c.reference is None:
            raise ValueError("Metric relations require a metric and reference")
        if c.metric not in metrics or c.reference not in metrics:
            return None
        equal = metrics[c.metric] == metrics[c.reference]
        if c.kind == "changed" and treatment:
            return None if equal else True
        return equal
    if c.kind == "calls":
        # Every call the arm recorded counts, also one that a fault or an
        # outage ended; the call that the cap refused was never recorded.
        made = sum(
            e.kind == "call"
            and e.name == c.operation
            and (c.agent is None or e.agent == c.agent)
            for e in events
        )
        return made <= int(c.max or 0)
    if c.kind == "committed":
        # The metric names the attempt that changed state: a commit's call, or
        # 0 when no call committed the operation. A call whose effect is
        # unknown leaves the answer open unless the metric names a commit.
        if c.metric not in metrics:
            return None
        calls = {e.call for e in events if e.kind == "commit" and e.name == c.operation}
        unknown = {
            e.call for e in events if e.kind == "unknown" and e.name == c.operation
        }
        value = metrics[str(c.metric)]
        if value in calls:
            return True
        if value in unknown:
            return None
        if value:
            return False
        return None if unknown and not calls else not calls
    if c.metric is not None and c.limit is not None:
        if c.metric not in metrics:
            return None
        return (
            metrics[c.metric] <= c.limit
            if c.kind == "max"
            else metrics[c.metric] >= c.limit
        )
    # Notes are diagnostics: they neither satisfy a check nor use up a window.
    marks = [e.name if e.kind == "mark" else "" for e in events if e.kind != "note"]
    if c.kind == "require":
        return c.event in marks
    ready = False
    for pos, mark in enumerate(marks):
        if mark == c.event:
            if c.kind == "before" and not ready:
                return False
            if c.steps is not None and c.then not in marks[pos + 1 : pos + 1 + c.steps]:
                return False
        if mark == c.prior:
            ready = True
        if mark == c.reset:
            ready = False
    return True


def _exhausted(plan: Experiment, events: tuple[Event, ...]) -> tuple[str, ...]:
    """The ``check-N`` issues of the calls checks that ``events`` break, in
    order: what an arm that the call cap stopped shows (#77)."""
    return tuple(
        f"check-{n}"
        for n, c in enumerate(plan.checks, 1)
        if c.kind == "calls" and not _check(c, events, {}, False)
    )


def _model_turns(
    events: tuple[Event, ...], operation: str
) -> list[tuple[Event, ...] | None]:
    """The tools of each model request, or None for a provider error.
    Only a request stopped by an injection skips a turn. For v1 the reader
    supplies injection ownership and only delays and deferrals are known to
    continue the request."""
    ended = {
        e.call
        for e in events
        if e.kind == "inject"
        and (e.stop or (e.stop is None and e.name not in ("delay", "defer")))
    }
    requests = [e.seq for e in events if e.kind == "call" and e.name == operation]
    turns: list[tuple[Event, ...] | None] = []
    for i, request in enumerate(requests):
        if request in ended:
            continue
        end = requests[i + 1] - 1 if i + 1 < len(requests) else len(events)
        following = events[request:end]
        if any(e.kind == "note" and e.name == "provider_error" for e in following):
            turns.append(None)
        else:
            turns.append(tuple(e for e in following if e.kind == "call"))
    return turns


def _diverged(
    script: RecordedScript, events: tuple[Event, ...], treatment: bool
) -> bool:
    turns = _model_turns(events, script.operation)
    recorded = script.treatment if treatment else script.control
    if len(turns) > len(recorded):
        return True
    for index, tools in enumerate(turns):
        expected = recorded[index]
        if (tools is None) != (expected.error is not None):
            return True
        # Only a subsequent request demands the preceding tools. Stopping
        # before the next request (e.g. to hand off) is a valid recovery.
        if tools is None or index + 1 == len(turns):
            continue
        actual = (e.name for e in tools)
        if expected.unordered:
            if not Counter(expected.tools) <= Counter(actual):
                return True
        elif not all(name in actual for name in expected.tools):
            return True
    return False


def evaluate(
    plan: Experiment,
    events: tuple[Event, ...],
    metrics: Mapping[str, int],
    *,
    treatment: bool,
    trial: int = 1,
    evaluators: Mapping[str, Evaluator] | None = None,
    facts: tuple[Fact, ...] = (),
    control: tuple[Fact, ...] | None = None,
) -> tuple[Outcome, tuple[str, ...]]:
    """Judge one arm. Without ``evaluators`` (a record reader), evaluator checks
    are skipped: their recorded verdicts are attested by the host that ran them.
    Fact checks decide over ``facts`` (ADR 0026), and a profile's attested
    checks also over ``control``, the facts of the same trial's control when
    the arm is a treatment (ADR 0028)."""
    issues: list[str] = []
    observation = Observation(
        trial, treatment, events, MappingProxyType(dict(metrics)), facts
    )
    decisions = iter(decide(plan, facts, control if treatment else None, events))
    verdicts: list[bool | None] = []
    for n, c in enumerate(plan.checks, 1):
        if c.kind in KINDS or c.kind == "attested":
            result = next(decisions).passed
        elif c.kind != "evaluator":
            result = _check(c, events, metrics, treatment)
        elif evaluators is None:
            continue
        else:
            result = evaluators[str(c.name)](observation)
            if result is not None and not isinstance(result, bool):
                raise TypeError(
                    f"Evaluator {c.name!r} must return True, False or None, "
                    f"not {type(result).__name__}"
                )
        verdicts.append(result)
        if result is False:
            issues.append(f"check-{n}")
        elif result is None:
            issues.append(f"missing-{n}")
    if treatment:
        # A rule that never fired is missed. In perturb.dev/v3alpha1 a rule
        # that fired but never applied (it changed nothing, or nobody reported
        # what it did) is unexposed: neither can show what the agent does
        # under the fault. v1 records carry no exposure.
        hits = {e.rule for e in events if e.kind == "inject"}
        applied = {
            e.rule
            for e in events
            if e.kind == "inject" and e.exposure in (None, "applied")
        }
        for n in range(1, len(plan.faults) + 1):
            if n not in hits:
                issues.append(f"miss-{n}")
            elif n not in applied:
                issues.append(f"unexposed-{n}")
    if plan.script is not None and _diverged(plan.script, events, treatment):
        issues.append("diverged")
        verdicts.append(None)
    if False in verdicts:
        return "Failed", tuple(issues)
    if None in verdicts:
        return "Inconclusive", tuple(issues)
    return ("Not Exercised" if issues else "Passed"), tuple(issues)


class _Arm(NamedTuple):
    """The event loop that runs an arm, and the task whose cancellation ends it."""

    loop: asyncio.AbstractEventLoop
    task: asyncio.Task[Any] | None


# The arm that the running code belongs to. A worker thread that copies the
# context finds the loop here, where no event loop runs (ADR 0076).
_ARM: ContextVar[_Arm | None] = ContextVar("perturb_arm", default=None)


def _running_arm() -> _Arm | None:
    """The arm of the calling code, when it runs on an event loop."""
    try:
        return _Arm(asyncio.get_running_loop(), asyncio.current_task())
    except RuntimeError:
        return None


def _deadline(port: Port) -> float | None:
    """When the arm's deadline passes, on the monotonic clock."""
    return port._session._deadline


def _stall(port: Port, error: BaseException) -> bool:
    """Latch, from any thread, that the arm's loop was blocked past its deadline:
    the arm ends as Infrastructure Error and not as Aborted, for the host has to
    change. False, and no defect, when the arm has ended."""
    session = port._session
    with session._ledger:
        if session._closed:
            return False
        session._stalled = True
        session._fail(error)
        return True


async def _execute(
    scenario: Scenario, session: Session
) -> tuple[Mapping[str, int], tuple[Event, ...]]:
    """An arm's own task, which its deadline cancels, named to the arm's work."""
    token = _ARM.set(_running_arm())
    try:
        return await _observe(scenario, session)
    finally:
        _ARM.reset(token)


async def _observe(
    scenario: Scenario, session: Session
) -> tuple[Mapping[str, int], tuple[Event, ...]]:
    """The scenario and the joining of its managed work, under one deadline."""
    try:
        observed = await scenario(session)
    except BaseException as error:
        # Join the managed work, but keep the scenario's own exception: a join
        # error in its place would hide the cause. An abort still wins.
        try:
            await session._finish(unhandled=session._escaped(error))
        except RuntimeError as join:
            error.add_note(f"Perturb: {join}")
        raise
    return observed, await session._finish()


def registrations(
    operations: Mapping[str, Capability],
    interventions: Mapping[str, Intervention] | None = None,
) -> Registered:
    """What a perturb.dev/v3alpha1 record states the host registered: each
    operation's capability and each custom kind's phase (ADR 0052)."""
    return Registered(
        dict(sorted(operations.items())),
        {
            kind: _custom_phase(handler)
            for kind, handler in sorted((interventions or {}).items())
        },
    )


_CUSTOM_PHASES: dict[str, CustomPhase] = {
    "admit": "admit",
    "dispatch": "dispatch",
    "response": "response",
}


def _custom_phase(handler: Intervention) -> CustomPhase:
    phase = _CUSTOM_PHASES.get(phase_of(handler))
    if phase is None:
        raise ValueError("A custom kind acts in admit, dispatch or response")
    return phase


async def run(
    plan: Experiment,
    scenario: Scenario,
    *,
    target: str,
    operations: Mapping[str, Capability],
    variant: str = "custom",
    stop: Callable[[], bool] = lambda: False,
    evaluators: Mapping[str, Evaluator] | None = None,
    interventions: Mapping[str, Intervention] | None = None,
    manifest: Mapping[str, str] | None = None,
    recorded: RecordedScript | None = None,
) -> Run:
    """Run a scenario once per arm. A host that replays a script offline must
    bind ``recorded`` to the script used to construct its recorded model.
    Ordinary hosts refuse scripted plans before any arm runs."""
    return await _run(
        plan,
        scenario,
        target=target,
        operations=operations,
        variant=variant,
        stop=stop,
        evaluators=evaluators,
        interventions=interventions,
        manifest=manifest,
        recorded=recorded,
    )


async def _run(
    plan: Experiment,
    scenario: Scenario,
    *,
    target: str,
    operations: Mapping[str, Capability],
    variant: str = "custom",
    stop: Callable[[], bool] = lambda: False,
    evaluators: Mapping[str, Evaluator] | None = None,
    interventions: Mapping[str, Intervention] | None = None,
    manifest: Mapping[str, str] | None = None,
    recorded: RecordedScript | None = None,
    facts: list[Mapping[int, _Facts]] | None = None,
    controls: bool = False,
) -> Run:
    """``run``; with ``facts``, also appends the facts of each row's calls, and
    with ``controls``, runs only the control arms, as an exploration's baseline
    does (#54)."""
    if plan.script != recorded:
        raise ValueError(
            "The host must bind the definition's recorded script to an offline model"
        )
    if evaluators is not None and not isinstance(evaluators, Mapping):
        raise TypeError(
            "Pass evaluators as a mapping from the names used by the "
            'definition\'s {"kind": "evaluator", "name": ...} checks'
        )
    ops = dict(operations)
    overrides = dict(interventions or {})
    judges = dict(evaluators or {})
    custom = frozenset(overrides)
    plan.validate(
        target,
        ops,
        custom=custom,
        evaluators=frozenset(judges),
        phases={kind: phase_of(handler) for kind, handler in overrides.items()},
    )
    # Run the form a parsed definition has, whatever the caller built: a legacy
    # definition records v1, and independent sampling with a tolerance states
    # its default confidence.
    plan = Experiment.parse(plan.definition(), custom=custom)
    label(variant)
    provenance = {**_environment(), **check_manifest(manifest or {})}
    rows: list[Trial] = []
    design = replace(plan, hypothesis="redacted")

    stated = registrations(ops, overrides) if plan.api_version == V3 else None

    def finished() -> Run:
        return Run(
            plan.name,
            target,
            variant,
            tuple(rows),
            design,
            provenance,
            plan.api_version,
            stated,
        )

    for number in range(1, plan.trials + 1):
        for arm in ("control",) if controls else ("control", "treatment"):
            treatment = arm == "treatment"
            session = Session(plan, ops, number, treatment, stop, overrides)
            metrics: dict[str, int] = {}
            reported: tuple[Fact, ...] = ()
            decided: tuple[Decision, ...] = ()
            outcome: Outcome
            issues: tuple[str, ...]
            error: BaseException | None = None
            try:
                session._guard()
                deadline_at = time.monotonic() + plan.deadline_ms / 1000
                session._deadline = deadline_at
                task = asyncio.ensure_future(_execute(scenario, session))
                try:
                    done, _ = await asyncio.wait(
                        {task}, timeout=max(0.0, deadline_at - time.monotonic())
                    )
                except asyncio.CancelledError:
                    # Caller cancellation: stop managed work before propagating.
                    await session._expire(task)
                    raise
                overrun = time.monotonic() >= deadline_at
                if not done or (
                    overrun
                    and not (
                        not task.cancelled()
                        and isinstance(task.exception(), ExperimentStopped)
                    )
                ):
                    # Read before the arm is cancelled: what abandoned work
                    # does later is no defect.
                    stalled = session._stalled
                    await session._expire(task)
                    if stalled:
                        outcome, issues = "Infrastructure Error", ("infrastructure",)
                        error = session._failure
                    else:
                        outcome, issues = "Aborted", ("deadline",)
                else:
                    try:
                        observed, events = task.result()
                    except asyncio.CancelledError as cancelled:
                        # The caller's cancellation propagates above; one raised
                        # inside the scenario is an error of the arm (R-OUT-7).
                        raise _authored(
                            RuntimeError(
                                "The scenario raised a cancellation that no caller "
                                "requested"
                            )
                        ) from cancelled
                    try:
                        if len(observed) > MAX_METRICS:
                            raise ValueError(
                                f"A scenario returns at most {MAX_METRICS} metrics"
                            )
                        metrics = {
                            label(k): integer(v, 0, 1000000)
                            for k, v in observed.items()
                        }
                    except ValueError as refused:
                        raise _authored(refused) from None
                    reported = tuple(session._observed)
                    # A treatment follows the passing control of its trial.
                    control = rows[-1].facts if treatment else None
                    outcome, issues = evaluate(
                        plan,
                        events,
                        metrics,
                        treatment=treatment,
                        trial=number,
                        evaluators=judges,
                        facts=reported,
                        control=control,
                    )
                    decided = decide(plan, reported, control, events)
            except ExperimentStopped:
                outcome, issues, metrics = "Aborted", ("aborted",), {}
            except Exception as exc:
                if session._escaped(exc):
                    outcome, issues, metrics, error = "Failed", ("unhandled",), {}, exc
                else:
                    # Trust boundary: an arbitrary plugin exception can contain
                    # customer data, so the record keeps only the outcome; the
                    # row keeps the error.
                    outcome, issues, metrics, error = (
                        "Infrastructure Error",
                        ("infrastructure",),
                        {},
                        exc,
                    )
            finally:
                events = session._close()
            if session._failure is not None and outcome != "Aborted":
                # A latched defect wins even if the scenario swallowed it.
                outcome, issues, metrics, error = (
                    "Infrastructure Error",
                    ("infrastructure",),
                    {},
                    session._failure,
                )
            elif (
                session._capped and session._failure is None and issues == ("aborted",)
            ):
                # The cap stopped an agent that had already called too often:
                # the loop is the agent's failure, and the run goes on (#77).
                broken = _exhausted(plan, events)
                if broken:
                    outcome, issues = "Failed", (*broken, "exhausted")
            # A row that ended without a decision keeps no facts, as no metrics.
            decisive = (
                outcome not in ("Aborted", "Infrastructure Error")
                and issues != ("unhandled",)
                and issues[-1:] != ("exhausted",)
            )
            rows.append(
                Trial(
                    number,
                    "treatment" if treatment else "control",
                    outcome,
                    issues,
                    metrics,
                    events,
                    error if error is not None else session._cause,
                    reported if decisive else (),
                    decided if decisive else (),
                )
            )
            if facts is not None:
                facts.append(session._facts)
            if outcome in ("Aborted", "Infrastructure Error"):
                return finished()
            if not treatment and outcome != "Passed":
                break
    return finished()


def _environment() -> dict[str, str]:
    system = platform.system().lower()
    return {
        "perturb.sdk": "python",
        "perturb.version": SDK_VERSION,
        "perturb.runtime": f"{platform.python_implementation()} {platform.python_version()}",
        "perturb.os": "macos" if system == "darwin" else system or "unknown",
    }

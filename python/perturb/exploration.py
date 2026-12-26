"""Systematic fault exploration.

The fail, timeout and response_loss signals at every call the agent makes,
``defer`` at every call made inside a gather, each kind an adapter offers at the
calls it offers it for, and each other effect the definition names at every call
of its operation, breadth first up to a depth. A violating fault set is reported
once, as a minimal definition that reproduces it; its supersets never run. Only
calls that every trial made are explored, so an agent that varies is searched
where it is stable and the calls it makes only sometimes are listed instead.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace

from .engine import (
    Evaluator,
    Intervention,
    Scenario,
    Trial,
    Verdict,
    _Facts,
    _killed,
    _run,
)
from .model import V3, Capability, Experiment, Fault, integer

MAX_DEPTH = 16
MAX_BUDGET = 10000
# Signals every boundary can raise; the definition's own effects follow them.
_SIGNALS = ("fail", "timeout", "response_loss")


@dataclass(frozen=True)
class Treatments:
    """A candidate's treatment arms by what they showed. ``failed`` counts those
    that failed with every fault fired and every declared change confirmed.
    ``missed`` counts those in which a fault did
    not fire or, in perturb.dev/v3alpha1, never applied; a trial whose control
    did not pass has no treatment. The observed
    failure rate is ``failed / (passed + failed)``."""

    passed: int = 0
    failed: int = 0
    missed: int = 0


@dataclass(frozen=True)
class Exposure:
    """What one rule of a candidate did in its treatment arms, in
    perturb.dev/v3alpha1: the treatments in which its injection ``applied``,
    was ``ineffective``, or stayed ``unknown``. A candidate's rule targets one
    call, so it is injected at most once per treatment; the treatments it is
    missing from never reached that call."""

    applied: int = 0
    ineffective: int = 0
    unknown: int = 0


@dataclass(frozen=True)
class Candidate:
    """One explored fault set, its verdict and the issues of its arms that did
    not pass.

    The verdict is ``violation`` when a treatment counts toward ``failed``,
    ``passed`` when the run passed, and ``incomplete`` otherwise, including when
    only a control failed. ``evidence`` holds the rows of the first trial that
    shows the verdict: one whose treatment failed for a violation, one with an
    arm that did not pass for an incomplete candidate, and the first trial for a
    pass. ``exposures`` holds one :class:`Exposure` per fault in
    perturb.dev/v3alpha1 and is empty in v1."""

    faults: tuple[Fault, ...]
    verdict: Verdict
    issues: tuple[str, ...]
    evidence: tuple[Trial, ...] = ()
    treatments: Treatments = Treatments()
    exposures: tuple[Exposure, ...] = ()


@dataclass(frozen=True)
class VariedCall:
    """A call that only some arms made after their last injection, so it was not
    explored: the k-th ``invocation`` of ``operation`` by ``agent``, made in
    ``trials`` of the trials. ``after`` is the number of the candidate whose
    treatments showed it, or 0 for the control."""

    after: int
    operation: str
    agent: str
    invocation: int
    trials: int


@dataclass(frozen=True)
class Exploration:
    """The fault sets ``explore`` ran, in order, and what they found.

    ``control`` is the verdict of the definition's control arms, which must pass
    before any fault runs. ``complete`` is false when the budget or a stop ended
    the search before every candidate up to ``depth`` faults ran. ``varied``
    lists the calls the search did not explore because only some trials made
    them.
    """

    design: Experiment
    variant: str
    depth: int
    budget: int
    control: Verdict
    candidates: tuple[Candidate, ...]
    complete: bool
    varied: tuple[VariedCall, ...] = ()

    @property
    def verdict(self) -> Verdict:
        """``violation`` for a finding or a failing control, ``incomplete``
        for an empty or incomplete search or an incomplete candidate, else
        ``passed``. They match the CLI exit codes 1, 3 and 0."""
        if self.control != "passed":
            return self.control
        verdicts = {c.verdict for c in self.candidates}
        if "violation" in verdicts:
            return "violation"
        if not verdicts or "incomplete" in verdicts or not self.complete:
            return "incomplete"
        return "passed"

    @property
    def findings(self) -> tuple[Experiment, ...]:
        """One definition per violating candidate: the explored design with that
        candidate's faults and the name ``<name>-finding-N``."""
        violations = (c for c in self.candidates if c.verdict == "violation")
        stem = self.design.name[:50]
        return tuple(
            replace(self.design, name=f"{stem}-finding-{n}", faults=c.faults)
            for n, c in enumerate(violations, 1)
        )

    def document(self) -> dict[str, object]:
        """The ``explore.json`` object."""
        return {
            "apiVersion": self.design.api_version,
            "name": self.design.name,
            "target": self.design.target,
            "variant": self.variant,
            "depth": self.depth,
            "budget": self.budget,
            "control": self.control,
            "complete": self.complete,
            "verdict": self.verdict,
            "candidates": [
                {
                    "faults": [_exact(f) for f in c.faults],
                    "verdict": c.verdict,
                    "treatments": asdict(c.treatments),
                    **(
                        {"exposures": [asdict(x) for x in c.exposures]}
                        if self.design.api_version == V3
                        else {}
                    ),
                    "issues": list(c.issues),
                    "evidence": [
                        _row(row, self.design.api_version == V3) for row in c.evidence
                    ],
                }
                for c in self.candidates
            ],
            "findings": [
                n for n, c in enumerate(self.candidates, 1) if c.verdict == "violation"
            ],
            "varied": [asdict(v) for v in self.varied],
            "design": _ordered(
                replace(self.design, hypothesis="redacted").definition()
            ),
        }


def _ordered(definition: dict[str, object]) -> dict[str, object]:
    """A definition's fields in the order both SDKs write them."""
    order = "apiVersion name target hypothesis trials seed max_calls deadline_ms"
    head = {k: definition[k] for k in order.split() if k in definition}
    return {**head, "faults": definition["faults"], "checks": definition["checks"]}


def _exact(fault: Fault) -> dict[str, object]:
    exact: dict[str, object] = {
        "operation": fault.operation,
        "kind": fault.kind,
        "agent": fault.agent,
        "invocation": fault.invocation,
    }
    if fault.ms is not None:
        exact["ms"] = fault.ms
    if fault.value is not None:
        exact["value"] = fault.value
    return exact


def _row(row: Trial, attempts: bool = False) -> dict[str, object]:
    """A run.json row, with metrics in ordinal order as both SDKs write them."""
    return {
        "trial": row.trial,
        "arm": row.arm,
        "outcome": row.outcome,
        "issues": list(row.issues),
        "metrics": dict(sorted(row.metrics.items())),
        "events": [e.document(attempts) for e in row.events],
    }


def _missed(row: Trial, size: int) -> bool:
    # A rule that did not fire, or in v3alpha1 never applied, cannot be credited
    # with a failure. An unhandled signal ends the arm before evaluation can add
    # miss-N or unexposed-N issues.
    if row.issues == ("unhandled",):
        applied = {
            e.rule
            for e in row.events
            if e.kind == "inject" and e.exposure in (None, "applied")
        }
        return len(applied) < size
    return any(i.startswith(("miss-", "unexposed-")) for i in row.issues)


def _failed(row: Trial, size: int, blockers: frozenset[str]) -> bool:
    """Require injection and any declared change evidence before attribution."""
    return (
        row.arm == "treatment"
        and row.outcome == "Failed"
        and not _missed(row, size)
        and blockers.isdisjoint(row.issues)
    )


def _treatments(
    rows: Sequence[Trial], size: int, blockers: frozenset[str]
) -> Treatments:
    treated = [row for row in rows if row.arm == "treatment"]
    return Treatments(
        sum(row.outcome == "Passed" for row in treated),
        sum(_failed(row, size, blockers) for row in treated),
        sum(_missed(row, size) for row in treated),
    )


def _exposures(rows: Sequence[Trial], size: int) -> tuple[Exposure, ...]:
    counts = [
        dict.fromkeys(("applied", "ineffective", "unknown"), 0) for _ in range(size)
    ]
    for row in rows:
        if row.arm == "treatment":
            for e in row.events:
                if e.kind == "inject" and e.exposure is not None:
                    counts[e.rule - 1][e.exposure] += 1
    return tuple(Exposure(**c) for c in counts)


def _evidence(
    verdict: Verdict, rows: Sequence[Trial], size: int, blockers: frozenset[str]
) -> tuple[Trial, ...]:
    def shows(row: Trial) -> bool:
        if verdict == "violation":
            return _failed(row, size, blockers)
        return verdict == "passed" or row.outcome != "Passed"

    trial = next((r.trial for r in rows if shows(r)), None)
    return tuple(r for r in rows if r.trial == trial)


@dataclass(frozen=True)
class _Site:
    operation: str
    agent: str
    invocation: int
    capability: Capability
    committed: bool
    concurrent: bool = False
    offers: frozenset[str] = frozenset()


# An arm's row and the facts the engine kept about its calls.
_Arm = tuple[Trial, Mapping[int, _Facts]]


def _sites(
    arms: Sequence[_Arm], operations: Mapping[str, Capability]
) -> tuple[list[_Site], list[tuple[_Site, int]]]:
    """The calls each arm made after its own last injection, first appearance
    first: those every arm made, and those only some made, with how many. A call
    is the k-th invocation of its operation by its agent, counted from the start.
    A write is committed, a call concurrent (made inside a gather with another
    member) and a kind offered there when that holds in every arm."""
    made: dict[tuple[str, str, int], int] = {}
    commits: dict[tuple[str, str, int], int] = {}
    concurrent: dict[tuple[str, str, int], int] = {}
    offers: dict[tuple[str, str, int], frozenset[str]] = {}
    for row, facts in arms:
        last = max((e.seq for e in row.events if e.kind == "inject"), default=0)
        counts: dict[tuple[str, str], int] = {}
        for e in row.events:
            if e.kind != "call":
                continue
            n = counts[e.name, e.agent] = counts.get((e.name, e.agent), 0) + 1
            if e.seq <= last:
                continue
            key = (e.name, e.agent, n)
            made[key] = made.get(key, 0) + 1
            fact = facts.get(e.seq, _Facts(False, frozenset()))
            commits[key] = commits.get(key, 0) + fact.committed
            concurrent[key] = concurrent.get(key, 0) + fact.concurrent
            offers[key] = offers.get(key, fact.offers) & fact.offers
    every, some = [], []
    for key, count in made.items():
        op, agent, n = key
        site = _Site(
            op,
            agent,
            n,
            operations[op],
            commits[key] == len(arms),
            concurrent[key] == len(arms),
            offers[key],
        )
        if count == len(arms):
            every.append(site)
        else:
            some.append((site, count))
    return every, some


@dataclass(frozen=True)
class _Effect:
    """A fault without its place. A definition's effect keeps its operation and
    agent: a replace value, for one, is a value of that read's type."""

    kind: str
    ms: int | None = None
    value: str | None = None
    operation: str | None = None
    agent: str | None = None
    offered: bool = False

    def fits(self, site: _Site) -> bool:
        """Whether it belongs there and can fire there, so no candidate misses."""
        if self.operation not in (None, site.operation) or self.agent not in (
            None,
            site.agent,
        ):
            return False
        if self.offered:
            return self.kind in site.offers
        if self.kind == "defer":
            return site.concurrent
        if self.kind == "replace":
            return site.capability == "read"
        if self.kind == "response_loss":
            return site.capability == "write" and site.committed
        return True


def _bounded(name: str, value: int, maximum: int) -> int:
    try:
        return integer(value, 1, maximum)
    except ValueError:
        raise ValueError(f"{name} must be from 1 to {maximum}") from None


async def explore(
    plan: Experiment,
    scenario: Scenario,
    *,
    target: str,
    operations: Mapping[str, Capability],
    variant: str = "custom",
    depth: int = 2,
    budget: int = 256,
    stop: Callable[[], bool] = lambda: False,
    evaluators: Mapping[str, Evaluator] | None = None,
    interventions: Mapping[str, Intervention] | None = None,
) -> Exploration:
    """Search the faults ``plan`` allows for minimal sets that violate its checks.

    Runs ``plan`` once; its control arms must pass and list the calls. Each
    candidate replaces the plan's faults with exact faults, one per call it
    targets (operation, agent and invocation), and keeps everything else. The
    fail, timeout and response_loss signals go on every call, ``defer`` on every
    call made inside a gather with another member, and each registered custom
    kind on every call whose adapter offers it (the HTTP adapter offers
    ``cut``); each other effect of the plan's faults goes on every call of that
    fault's operation (and agent, if it names one). replace goes only on reads
    and response_loss only on writes that committed. A candidate that passes is extended, up to ``depth`` faults,
    by the calls every one of its treatments made after its last injection. Calls
    that only some arms made are recorded in ``varied`` instead. At most
    ``budget`` candidates run; supersets of a violation are skipped.
    """
    depth = _bounded("depth", depth, MAX_DEPTH)
    budget = _bounded("budget", budget, MAX_BUDGET)

    async def execute(
        design: Experiment,
    ) -> tuple[Verdict, tuple[Trial, ...], list[_Arm]]:
        facts: list[Mapping[int, _Facts]] = []
        result = await _run(
            design,
            scenario,
            target=target,
            operations=operations,
            variant=variant,
            stop=stop,
            evaluators=evaluators,
            interventions=interventions,
            facts=facts,
        )
        arms = list(zip(result.results, facts, strict=True))
        return result.verdict, result.results, arms

    _, rows, arms = await execute(plan)
    controls = [arm for arm in arms if arm[0].arm == "control"]
    outcomes = {row.outcome for row, _ in controls}
    control: Verdict = (
        "violation"
        if "Failed" in outcomes
        else "passed"
        if len(controls) == plan.trials and outcomes == {"Passed"}
        else "incomplete"
    )
    effects: list[_Effect] = [_Effect(k) for k in (*_SIGNALS, "defer")]
    effects += [_Effect(k, offered=True) for k in sorted(interventions or {})]
    for f in plan.faults:
        if not (f.kind in (*_SIGNALS, "defer") and f.ms is None and f.value is None):
            effects.append(_Effect(f.kind, f.ms, f.value, f.operation, f.agent))
    frontiers: deque[tuple[tuple[Fault, ...], list[_Site]]] = deque()
    seen: set[frozenset[Fault]] = set()
    varied: list[VariedCall] = []

    def extend(after: int, prefix: tuple[Fault, ...], arms: Sequence[_Arm]) -> None:
        every, some = _sites(arms, operations)
        varied.extend(
            VariedCall(after, s.operation, s.agent, s.invocation, n) for s, n in some
        )
        if every:
            frontiers.append((prefix, every))

    def expand(
        prefix: tuple[Fault, ...], sites: Sequence[_Site]
    ) -> Iterator[tuple[Fault, ...]]:
        for site in sites:
            for e in effects:
                if not e.fits(site):
                    continue
                yield (
                    *prefix,
                    Fault(
                        site.operation,
                        e.kind,
                        agent=site.agent,
                        invocation=site.invocation,
                        ms=e.ms,
                        value=e.value,
                    ),
                )

    blockers = frozenset(
        f"missing-{n}" for n, c in enumerate(plan.checks, 1) if c.kind == "changed"
    )
    if blockers:
        # An unhandled signal bypasses all probes.
        blockers = blockers.union(("unhandled",))
    candidates: list[Candidate] = []
    found: list[frozenset[Fault]] = []
    complete = control == "passed"
    if complete:
        extend(0, (), controls)
    current: Iterator[tuple[Fault, ...]] | None = None
    while True:
        faults: tuple[Fault, ...] | None = None
        while faults is None:
            if current is None:
                if not frontiers:
                    break
                prefix, sites = frontiers.popleft()
                current = expand(prefix, sites)
            try:
                proposal = next(current)
            except StopIteration:
                current = None
                continue
            key = frozenset(proposal)
            if key in seen or any(f <= key for f in found):
                continue
            faults = proposal
        if faults is None:
            break
        if len(candidates) >= budget or _killed() or stop():
            complete = False
            break
        seen.add(frozenset(faults))
        outcome, rows, arms = await execute(replace(plan, faults=faults))
        treatments = _treatments(rows, len(faults), blockers)
        verdict: Verdict = (
            "violation"
            if treatments.failed
            else "passed"
            if outcome == "passed"
            else "incomplete"
        )
        issues = tuple(
            dict.fromkeys(
                i for row in rows if row.outcome != "Passed" for i in row.issues
            )
        )
        candidates.append(
            Candidate(
                faults,
                verdict,
                issues,
                _evidence(verdict, rows, len(faults), blockers),
                treatments,
                _exposures(rows, len(faults)) if plan.api_version == V3 else (),
            )
        )
        if verdict == "violation":
            found.append(frozenset(faults))
        elif verdict == "passed" and len(faults) < depth:
            treated = [arm for arm in arms if arm[0].arm == "treatment"]
            extend(len(candidates), faults, treated)
    return Exploration(
        plan,
        variant,
        depth,
        budget,
        control,
        tuple(candidates),
        complete,
        tuple(varied),
    )

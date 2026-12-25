"""Systematic fault exploration.

The fail, timeout and response_loss signals at every call the agent makes, and
each other effect the definition names at every call of its operation, breadth
first up to a depth. A violating fault set is reported once, as a minimal
definition that reproduces it; its supersets never run.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace

from .engine import Evaluator, Intervention, Scenario, Trial, Verdict, run
from .model import VERSION, Capability, Experiment, Fault, integer

MAX_DEPTH = 16
MAX_BUDGET = 10000
# Signals every boundary can raise; the definition's own effects follow them.
_SIGNALS = ("fail", "timeout", "response_loss")


@dataclass(frozen=True)
class Candidate:
    """One explored fault set and its run's verdict and non-passing issues.

    ``evidence`` holds the rows of the first trial that shows the verdict: one
    with a Failed arm for a violation, one with an arm that did not pass for an
    incomplete run, and the first trial for a pass."""

    faults: tuple[Fault, ...]
    verdict: Verdict
    issues: tuple[str, ...]
    evidence: tuple[Trial, ...] = ()


@dataclass(frozen=True)
class Exploration:
    """The fault sets ``explore`` ran, in order, and what they found.

    ``control`` is the verdict of the definition's control arms, which must pass
    before any fault runs. ``complete`` is false when the budget or a stop ended
    the search before every candidate up to ``depth`` faults ran.
    """

    design: Experiment
    variant: str
    depth: int
    budget: int
    control: Verdict
    candidates: tuple[Candidate, ...]
    complete: bool

    @property
    def verdict(self) -> Verdict:
        """``violation`` when a candidate (or the control) has a Failed arm,
        ``incomplete`` when the search or a candidate did not finish, else
        ``passed``. They match the CLI exit codes 1, 3 and 0."""
        if self.control != "passed":
            return self.control
        verdicts = {c.verdict for c in self.candidates}
        if "violation" in verdicts:
            return "violation"
        if "incomplete" in verdicts or not self.complete:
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
            "apiVersion": VERSION,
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
                    "issues": list(c.issues),
                    "evidence": [_row(row) for row in c.evidence],
                }
                for c in self.candidates
            ],
            "findings": [
                n for n, c in enumerate(self.candidates, 1) if c.verdict == "violation"
            ],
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


def _row(row: Trial) -> dict[str, object]:
    """A run.json row, with metrics in ordinal order as both SDKs write them."""
    return {
        "trial": row.trial,
        "arm": row.arm,
        "outcome": row.outcome,
        "issues": list(row.issues),
        "metrics": dict(sorted(row.metrics.items())),
        "events": [asdict(e) for e in row.events],
    }


def _evidence(verdict: Verdict, rows: Sequence[Trial]) -> tuple[Trial, ...]:
    def shows(row: Trial) -> bool:
        if verdict == "violation":
            return row.outcome == "Failed"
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


def _sites(rows: Sequence[Trial], operations: Mapping[str, Capability]) -> list[_Site]:
    """The calls after each arm's last injection, first appearance first. A call
    is the k-th invocation of its operation by its agent, counted from the start."""
    found: dict[tuple[str, str, int], _Site] = {}
    for row in rows:
        last = max((e.seq for e in row.events if e.kind == "inject"), default=0)
        counts: dict[tuple[str, str], int] = {}
        current: tuple[str, str, int] | None = None
        for e in row.events:
            if e.kind == "call":
                n = counts[e.name, e.agent] = counts.get((e.name, e.agent), 0) + 1
                current = (e.name, e.agent, n) if e.seq > last else None
                if current in found:
                    current = None
                elif current is not None:
                    found[current] = _Site(
                        e.name, e.agent, n, operations[e.name], False
                    )
            elif e.kind == "commit" and current is not None:
                # Calls are serialized, so a commit belongs to the latest call.
                found[current] = replace(found[current], committed=True)
    return list(found.values())


@dataclass(frozen=True)
class _Effect:
    """A fault without its place. A definition's effect keeps its operation and
    agent: a replace value, for one, is a value of that read's type."""

    kind: str
    ms: int | None = None
    value: str | None = None
    operation: str | None = None
    agent: str | None = None

    def fits(self, site: _Site) -> bool:
        """Whether it belongs there and can fire there, so no candidate misses."""
        if self.operation not in (None, site.operation) or self.agent not in (
            None,
            site.agent,
        ):
            return False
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
    fail, timeout and response_loss signals go on every call; each other effect
    of the plan's faults goes on every call of that fault's operation (and agent,
    if it names one). replace goes only on reads and response_loss only on writes
    that committed. A candidate that passes is extended, up to ``depth`` faults,
    by the calls its own treatment made after its last injection. At most
    ``budget`` candidates run; supersets of a violation are skipped.
    """
    depth = _bounded("depth", depth, MAX_DEPTH)
    budget = _bounded("budget", budget, MAX_BUDGET)

    async def execute(design: Experiment) -> tuple[Verdict, tuple[Trial, ...]]:
        result = await run(
            design,
            scenario,
            target=target,
            operations=operations,
            variant=variant,
            stop=stop,
            evaluators=evaluators,
            interventions=interventions,
        )
        return result.verdict, result.results

    _, rows = await execute(plan)
    controls = [row for row in rows if row.arm == "control"]
    outcomes = {row.outcome for row in controls}
    control: Verdict = (
        "passed"
        if outcomes == {"Passed"}
        else "violation"
        if "Failed" in outcomes
        else "incomplete"
    )
    effects: list[_Effect] = [_Effect(k) for k in _SIGNALS]
    for f in plan.faults:
        if not (f.kind in _SIGNALS and f.ms is None and f.value is None):
            effects.append(_Effect(f.kind, f.ms, f.value, f.operation, f.agent))
    queue: deque[tuple[Fault, ...]] = deque()
    seen: set[frozenset[Fault]] = set()

    def extend(prefix: tuple[Fault, ...], arms: Sequence[Trial]) -> None:
        for site in _sites(arms, operations):
            for e in effects:
                if not e.fits(site):
                    continue
                fault = Fault(
                    site.operation,
                    e.kind,
                    agent=site.agent,
                    invocation=site.invocation,
                    ms=e.ms,
                    value=e.value,
                )
                key = frozenset((*prefix, fault))
                if key not in seen:
                    seen.add(key)
                    queue.append((*prefix, fault))

    candidates: list[Candidate] = []
    found: list[frozenset[Fault]] = []
    complete = control == "passed"
    if complete:
        extend((), controls)
    while queue:
        faults = queue.popleft()
        if any(f <= frozenset(faults) for f in found):
            continue
        if len(candidates) >= budget or stop():
            complete = False
            break
        verdict, rows = await execute(replace(plan, faults=faults))
        issues = tuple(
            dict.fromkeys(
                i for row in rows if row.outcome != "Passed" for i in row.issues
            )
        )
        candidates.append(Candidate(faults, verdict, issues, _evidence(verdict, rows)))
        if verdict == "violation":
            found.append(frozenset(faults))
        elif verdict == "passed" and len(faults) < depth:
            extend(faults, [row for row in rows if row.arm == "treatment"])
    return Exploration(
        plan, variant, depth, budget, control, tuple(candidates), complete
    )

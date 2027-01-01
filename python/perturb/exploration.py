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

import asyncio
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Literal

from ._encoding import canonical_json, canonical_object
from .engine import (
    Evaluator,
    Intervention,
    Scenario,
    Trial,
    Verdict,
    _environment,
    _Facts,
    _killed,
    _retrieve,
    _run,
    registrations,
)
from .model import (
    MAX_KINDS,
    PHASES,
    V3,
    Capability,
    Experiment,
    Fault,
    Phase,
    Registered,
    check_manifest,
    integer,
    label,
    phase_of_kind,
)
from .obligations import decision_document, fact_document

# A candidate's verdict adds ``ineffective`` to an exploration's: a placement
# that changed nothing in any treatment (#50).
CandidateVerdict = Literal["passed", "violation", "incomplete", "ineffective"]
SearchHalt = Literal["budget", "stop", "work", "size"]

MAX_DEPTH = 16
MAX_BUDGET = 10000
MAX_WORK = 1_000_000
MAX_PARALLEL = 64
# A stop already latched at a cut finishes at most the current accounting
# page. Speculation never crosses that page ahead of an uncommitted result.
_PAGE = 128
_HALT_ERROR = "The exploration's halt or work differs from its replay"
# The most a reader reads of a record: a perturb.dev/v3alpha1 record or
# explore.json may take all of it, a v1 or v1alpha1 record 96 MiB (#74). A
# v3alpha1 search stops before a candidate would take its compact
# explore.json past it (#62).
RECORD_LIMIT = 128 * 1024 * 1024
# Keep the original size cut: six counts add at most four digits each,
# six more add eight each, and two pending counts stay zero. That leaves
# 54 bytes for halt and stoppedAt, which together take at most 38.
_DIGITS = 14 * 9
# Signals every boundary can raise; the definition's own effects follow them.
_SIGNALS = ("fail", "timeout", "response_loss")
# A search enumerates fault schedules and judges each by its arms; it does not
# sample a failure rate (ADR 0027).
_SAMPLED = (
    "A search enumerates fault schedules; it cannot sample independent trials. "
    "Explore a copy without sampling, or with scripted sampling"
)
# A profile fixes the one fault that delivers its case (ADR 0028); a search
# would judge schedules the profile's evaluator does not bind.
_PROFILED = (
    "A profile fixes the one fault that delivers its case; a search cannot "
    "vary it. Explore the scenario with a definition that names no profile"
)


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
    perturb.dev/v3alpha1: the treatments in which its injections ``applied``
    (one did), stayed ``unknown`` (none applied, one stayed unknown) or were
    ``ineffective`` (all were). A failure that lasts and an outage can inject
    in many calls of a treatment, which still counts once (#76); the
    treatments a rule is missing from never injected it."""

    applied: int = 0
    ineffective: int = 0
    unknown: int = 0


@dataclass(frozen=True)
class Candidate:
    """One explored fault set, its verdict and the issues of its arms that did
    not pass.

    The verdict is ``violation`` when a treatment counts toward ``failed``,
    ``passed`` when the run passed, ``ineffective`` in perturb.dev/v3alpha1
    when every control passed and every treatment changed nothing (each is Not
    Exercised only because a fault that fired was ``ineffective`` at its call,
    never ``unknown``), and ``incomplete`` otherwise, including when only a
    control failed. ``evidence`` holds the rows of the first trial that shows
    the verdict: one whose treatment failed for a violation, one with an arm
    that did not pass for an incomplete or ineffective candidate, and the first
    trial for a pass. ``exposures`` holds one :class:`Exposure` per fault in
    perturb.dev/v3alpha1 and is empty in v1; ``exposed`` counts the treatments
    in which every rule applied (0 in v1)."""

    faults: tuple[Fault, ...]
    verdict: CandidateVerdict
    issues: tuple[str, ...]
    evidence: tuple[Trial, ...] = ()
    treatments: Treatments = Treatments()
    exposures: tuple[Exposure, ...] = ()
    exposed: int = 0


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
class SearchedCall:
    """A call the search placed faults on: the k-th ``invocation`` of
    ``operation`` by ``agent``, which every arm made after its last injection.
    ``after`` is the candidate whose treatments made it, or 0 for the control.
    ``ordinal`` is its number among the arm's calls when every arm made it at
    the same one, else 0; a failure that lasts or an outage starts there, so it
    goes only on a call with an ordinal (#76). ``committed``, ``concurrent``
    and ``offers`` hold in every one of those arms; they decide which effects
    can act there. ``phase`` is set on the call that candidate's last fault
    hit when that effect continued the call in every arm: the search puts
    only effects of a later phase there (ADR 0066)."""

    after: int
    operation: str
    agent: str
    invocation: int
    ordinal: int
    capability: Capability
    committed: bool
    concurrent: bool
    offers: tuple[str, ...]
    phase: Phase | None = None


@dataclass(frozen=True)
class Extension:
    """The rows of trials 2 to ``trials`` of candidate ``after``, which passed
    and was extended. Its treatments, with the first trial in its evidence,
    made the calls listed after it."""

    after: int
    rows: tuple[Trial, ...]


@dataclass(frozen=True)
class Boundary:
    """The space a perturb.dev/v3alpha1 search covered and what it left out.

    ``eligible`` fault sets could act at their calls: ``attempted`` ran
    (``passed``, ``violation``, ``incomplete`` and ``ineffective`` by verdict;
    ``exposed`` had a treatment in which every rule applied), ``superset``
    contained a finding, and ``budget``, ``stopped`` or ``size`` were still
    pending when the budget, a stop or the size of the record ended the search:
    the next candidate would have taken explore.json past what a reader reads.
    Pending sets are those the search had discovered; the candidates it did not
    run could have extended it.
    ``incompatible`` counts placements on a matching call where the effect
    cannot act (``defer`` outside a gather, ``replace`` off a read,
    ``response_loss`` on a write that did not commit, a kind the adapter did not
    offer), ``varied`` the calls only some arms made, and ``combined`` the fault
    sets that would add a fault on an operation of ``alone`` to others; none is
    eligible. A fault on an operation of ``alone`` is tried only by itself, and
    a candidate that holds one is never extended (#72).
    ``baseline`` (the definition's control arms, which made the first calls),
    ``extended`` (an :class:`Extension` per extended candidate when the
    definition has several trials) and ``calls`` are what a reader needs to
    replay the search, with the exploration's registrations. The offers of
    ``calls`` are declarations of the host; the rest of each call is shown by
    the arms that made it."""

    baseline: tuple[Trial, ...]
    extended: tuple[Extension, ...]
    calls: tuple[SearchedCall, ...]
    eligible: int
    attempted: int
    passed: int
    violation: int
    incomplete: int
    ineffective: int
    exposed: int
    incompatible: int
    superset: int
    varied: int
    budget: int
    stopped: int
    size: int = 0
    alone: tuple[str, ...] = ()
    combined: int = 0


@dataclass(frozen=True)
class Exploration:
    """The fault sets ``explore`` ran, in order, and what they found.

    ``control`` is the verdict of the definition's control arms, which must pass
    before any fault runs. In v3 ``halt`` names a cut by the candidate budget,
    a stop, the proposal budget ``work`` or the record size. ``examined`` is
    the replayable count of proposals, including pruned ones and the drain.
    ``stopped_at`` records the cursor only when a stop truncated that count.
    ``varied``
    lists the calls the search did not explore because only some trials made
    them. ``boundary`` is the searched space in perturb.dev/v3alpha1 and None
    in v1. ``baseline`` holds the rows of the definition's control arms, the
    only arms of the definition that a search runs, with their errors in memory
    only; a v3alpha1 record keeps them in ``boundary``. A perturb.dev/v3alpha1
    search also states what the host ``registered`` (ADR 0052) and its
    ``manifest``, the provenance a run records.
    """

    design: Experiment
    variant: str
    depth: int
    budget: int
    control: Verdict
    candidates: tuple[Candidate, ...]
    complete: bool
    varied: tuple[VariedCall, ...] = ()
    boundary: Boundary | None = None
    baseline: tuple[Trial, ...] = field(default=(), compare=False, repr=False)
    registered: Registered | None = field(default=None, compare=False)
    manifest: Mapping[str, str] = field(default_factory=dict, compare=False)
    work: int | None = None
    halt: SearchHalt | None = None
    stopped_at: int | None = None
    examined: int = field(default=0, compare=False)

    @property
    def verdict(self) -> Verdict:
        """``violation`` for a finding or a failing control, ``incomplete``
        for an empty or incomplete search, an incomplete candidate or a search
        in which no candidate passed (every one changed nothing), else
        ``passed``. They match the CLI exit codes 1, 3 and 0."""
        if self.control != "passed":
            return self.control
        verdicts = {c.verdict for c in self.candidates}
        if "violation" in verdicts:
            return "violation"
        if "incomplete" in verdicts or "passed" not in verdicts or not self.complete:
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
        v3, facts = self.design.api_version == V3, bool(self.design.facts)
        doc = {
            "apiVersion": self.design.api_version,
            "name": self.design.name,
            "target": self.design.target,
            "variant": self.variant,
            "depth": self.depth,
            "budget": self.budget,
            **({"work": self.work} if v3 and self.work is not None else {}),
            "control": self.control,
            "complete": self.complete,
            **({"halt": self.halt} if v3 and self.halt is not None else {}),
            **(
                {"stoppedAt": self.stopped_at}
                if v3 and self.stopped_at is not None
                else {}
            ),
            "verdict": self.verdict,
            "candidates": [_candidate(c, v3, facts) for c in self.candidates],
            "findings": [
                n for n, c in enumerate(self.candidates, 1) if c.verdict == "violation"
            ],
            "varied": [asdict(v) for v in self.varied],
            **(
                {"boundary": _boundary(self.boundary, facts)}
                if self.boundary is not None
                else {}
            ),
            "design": _ordered(
                replace(self.design, hypothesis="redacted").definition()
            ),
            **(
                {
                    "registered": _registered(self).document(),
                    "manifest": dict(self.manifest),
                }
                if v3
                else {}
            ),
        }
        return canonical_object(doc) if v3 else doc


def _registered(e: Exploration) -> Registered:
    if e.registered is None:
        raise ValueError(f"A {V3} exploration states what the host registered")
    return e.registered


def _candidate(c: Candidate, v3: bool, facts: bool) -> dict[str, object]:
    return {
        "faults": [_exact(f) for f in c.faults],
        "verdict": c.verdict,
        "treatments": asdict(c.treatments),
        **(
            {
                "exposures": [asdict(x) for x in c.exposures],
                "exposed": c.exposed,
            }
            if v3
            else {}
        ),
        "issues": list(c.issues),
        "evidence": [_row(row, v3, facts) for row in c.evidence],
    }


def _call(c: SearchedCall) -> dict[str, object]:
    document = {**asdict(c), "offers": list(c.offers)}
    if c.phase is None:
        del document["phase"]
    return document


def _extension(x: Extension, facts: bool) -> dict[str, object]:
    return {"after": x.after, "rows": [_row(row, True, facts) for row in x.rows]}


def _size(part: object) -> int:
    """The bytes part takes in a compact explore.json, with the comma before
    it: Python's json.dumps writes only ASCII, as every SDK's file does."""
    return len(canonical_json(part)) + 1


def _boundary(b: Boundary, facts: bool = False) -> dict[str, object]:
    return {
        "baseline": [_row(row, True, facts) for row in b.baseline],
        "extended": [_extension(x, facts) for x in b.extended],
        "calls": [_call(c) for c in b.calls],
        "alone": list(b.alone),
        "eligible": b.eligible,
        "attempted": b.attempted,
        "passed": b.passed,
        "violation": b.violation,
        "incomplete": b.incomplete,
        "ineffective": b.ineffective,
        "exposed": b.exposed,
        "omitted": {
            "incompatible": b.incompatible,
            "superset": b.superset,
            "varied": b.varied,
            "alone": b.combined,
            "budget": b.budget,
            "stopped": b.stopped,
            "size": b.size,
        },
    }


def _ordered(definition: dict[str, object]) -> dict[str, object]:
    """A definition's fields in the order both SDKs write them."""
    if definition.get("apiVersion") == V3:
        return canonical_object(definition)
    order = "apiVersion name target hypothesis trials seed max_calls deadline_ms"
    head = {k: definition[k] for k in order.split() if k in definition}
    tail: dict[str, object] = {
        k: definition[k]
        for k in ("facts", "sampling", "tolerance", "confidence", "domains", "script")
        if k in definition
    }
    return {
        **head,
        "faults": definition["faults"],
        "checks": definition["checks"],
        **tail,
    }


def _exact(fault: Fault) -> dict[str, object]:
    """A candidate's fault as explore.json writes it: an outage of a domain
    from a call, a failure that lasts from a call, or an effect at one call."""
    if fault.kind == "outage":
        outage: dict[str, object] = {
            "kind": fault.kind,
            "domain": fault.domain,
            "start": fault.start,
            "limit": fault.limit,
        }
        if fault.ms is not None:
            outage["ms"] = fault.ms
        if fault.until is not None:
            outage["until"] = fault.until
        return outage
    if fault.invocation is None:
        return {
            "operation": fault.operation,
            "kind": fault.kind,
            "agent": fault.agent,
            "start": fault.start,
            "limit": fault.limit,
        }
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
    if fault.calls is not None:
        exact["calls"] = fault.calls
    return exact


def _row(row: Trial, attempts: bool = False, facts: bool = False) -> dict[str, object]:
    """A run.json row, with metrics in ordinal order as both SDKs write them."""
    doc: dict[str, object] = {
        "trial": row.trial,
        "arm": row.arm,
        "outcome": row.outcome,
        "issues": list(row.issues),
        "metrics": dict(sorted(row.metrics.items())),
        "events": [e.document(attempts) for e in row.events],
    }
    if facts:
        doc["facts"] = [fact_document(f) for f in row.facts]
        doc["decisions"] = [decision_document(d) for d in row.decisions]
    return doc


def _missed(row: Trial, size: int) -> bool:
    # A rule that did not fire, or in v3alpha1 never applied, cannot be credited
    # with a failure. An unhandled signal, or the call cap after a broken calls
    # check (#77), ends the arm before evaluation can add miss-N or unexposed-N
    # issues.
    if row.issues == ("unhandled",) or row.issues[-1:] == ("exhausted",):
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


def _idle(row: Trial) -> bool:
    """A treatment that changed nothing: Not Exercised only because rules that
    fired never applied (``unexposed-N``), and every injection of those rules
    was ``ineffective``, never ``unknown``."""
    if row.arm != "treatment" or row.outcome != "Not Exercised" or not row.issues:
        return False
    if not all(i.startswith("unexposed-") for i in row.issues):
        return False
    rules = {int(i[len("unexposed-") :]) for i in row.issues}
    return all(
        e.exposure == "ineffective"
        for e in row.events
        if e.kind == "inject" and e.rule in rules
    )


def _ineffective(rows: Sequence[Trial], trials: int) -> bool:
    """Every control passed and every treatment changed nothing (#50)."""
    controls = [row for row in rows if row.arm == "control"]
    treated = [row for row in rows if row.arm == "treatment"]
    return (
        len(controls) == len(treated) == trials
        and all(row.outcome == "Passed" for row in controls)
        and all(_idle(row) for row in treated)
    )


def _exposures(rows: Sequence[Trial], size: int) -> tuple[Exposure, ...]:
    """Each rule's treatments by what its injections did there (#76)."""
    counts = [
        dict.fromkeys(("applied", "ineffective", "unknown"), 0) for _ in range(size)
    ]
    for row in rows:
        if row.arm == "treatment":
            for rule, exposure in _shown_exposures(row).items():
                counts[rule - 1][exposure] += 1
    return tuple(Exposure(**c) for c in counts)


def _shown_exposures(row: Trial) -> dict[int, str]:
    """What each rule injected in a treatment did there: ``applied`` if one of
    its injections applied, else ``unknown`` if one stayed unknown, else
    ``ineffective``. Rules without a stated exposure are left out."""
    shown: dict[int, set[str]] = {}
    for e in row.events:
        if e.kind == "inject" and e.exposure is not None:
            shown.setdefault(e.rule, set()).add(e.exposure)
    return {
        rule: next(k for k in ("applied", "unknown", "ineffective") if k in kinds)
        for rule, kinds in shown.items()
    }


def _exposed(rows: Sequence[Trial], size: int) -> int:
    """The treatments in which every rule applied."""
    return sum(
        row.arm == "treatment"
        and {
            e.rule for e in row.events if e.kind == "inject" and e.exposure == "applied"
        }
        >= set(range(1, size + 1))
        for row in rows
    )


def _evidence(
    verdict: CandidateVerdict,
    rows: Sequence[Trial],
    size: int,
    blockers: frozenset[str],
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
    # The call's number in every arm, or 0 when the arms made it at different
    # ones (#76).
    ordinal: int = 0
    # The phase of the continuing effect the candidate's last fault put on
    # this call, which it already holds; only a later phase goes here.
    phase: Phase | None = None


# An arm's row and the facts the engine kept about its calls.
_Arm = tuple[Trial, Mapping[int, _Facts]]


@dataclass(frozen=True)
class _Outcome:
    verdict: Verdict
    arms: list[_Arm]
    # A stop of the search ended it, so it shows nothing about its faults.
    stopped: bool

    @property
    def rows(self) -> tuple[Trial, ...]:
        return tuple(row for row, _ in self.arms)


def _sites(
    arms: Sequence[_Arm],
    operations: Mapping[str, Capability],
    phases: Mapping[str, Phase] | None = None,
    timed: bool = False,
) -> tuple[list[_Site], list[tuple[_Site, int]]]:
    """The calls each arm made after its own last injection, first appearance
    first: those every arm made, and those only some made, with how many. A call
    is the k-th invocation of its operation by its agent, counted from the start.
    A write is committed, a call concurrent (made inside a gather with another
    member) and a kind offered there when that holds in every arm; its ordinal
    is its number among the arm's calls when that is the same in every arm.

    With ``phases``, a perturb.dev/v3alpha1 search's, the same call comes
    first when every arm's last injection, the candidate's last fault at its
    exact call, continued that call: its phase is set, and only a later phase
    goes there (ADR 0066). A delay counts only in a timed arm, where it moves
    the clock."""
    made: dict[tuple[str, str, int], int] = {}
    commits: dict[tuple[str, str, int], int] = {}
    concurrent: dict[tuple[str, str, int], int] = {}
    offers: dict[tuple[str, str, int], frozenset[str]] = {}
    ordinals: dict[tuple[str, str, int], set[int]] = {}
    # The call each arm's last injection continued, with its phase, and what
    # each arm showed there. The fault is exact, so every arm that continued
    # names one call.
    same: list[tuple[tuple[str, str, int], Phase] | None] = []
    kept: list[tuple[int, _Facts]] = []
    for row, facts in arms:
        injections = [e for e in row.events if e.kind == "inject"]
        last = injections[-1].seq if injections else 0
        hit = (
            injections[-1]
            if phases is not None
            and injections
            and not injections[-1].stop
            and (timed or injections[-1].name != "delay")
            else None
        )
        held = None
        counts: dict[tuple[str, str], int] = {}
        ordinal = 0
        for e in row.events:
            if e.kind != "call":
                continue
            ordinal += 1
            n = counts[e.name, e.agent] = counts.get((e.name, e.agent), 0) + 1
            if hit is not None and e.seq == hit.call:
                held = (e.name, e.agent, n)
                kept.append((ordinal, facts.get(e.seq, _Facts(False, frozenset()))))
            if e.seq <= last:
                continue
            key = (e.name, e.agent, n)
            made[key] = made.get(key, 0) + 1
            fact = facts.get(e.seq, _Facts(False, frozenset()))
            commits[key] = commits.get(key, 0) + fact.committed
            concurrent[key] = concurrent.get(key, 0) + fact.concurrent
            offers[key] = offers.get(key, fact.offers) & fact.offers
            ordinals.setdefault(key, set()).add(ordinal)
        same.append(
            None
            if hit is None or held is None
            else (held, phase_of_kind(hit.name, phases or {}))
        )
    every, some = [], []
    if same and (only := same[0]) is not None and None not in same:
        (op, agent, n), phase = only
        places = {ordinal for ordinal, _ in kept}
        # response_loss, the one effect of the last phase, ends its call.
        every.append(
            _Site(
                op,
                agent,
                n,
                operations[op],
                all(f.committed for _, f in kept),
                all(f.concurrent for _, f in kept),
                frozenset.intersection(*(f.offers for _, f in kept)),
                min(places) if len(places) == 1 else 0,
                phase,
            )
        )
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
            min(ordinals[key]) if len(ordinals[key]) == 1 else 0,
        )
        if count == len(arms):
            every.append(site)
        else:
            some.append((site, count))
    return every, some


@dataclass(frozen=True)
class _Effect:
    """A fault without its place. A definition's effect keeps its operation and
    agent: a replace value, for one, is a value of that read's type. A failure
    that ``lasts`` fails up to ``limit`` calls of the site's operation and agent
    from the site's call on; an outage takes ``domain`` down from there with the
    ``limit``, ``ms`` and ``until`` of the definition's rule (#76)."""

    kind: str
    ms: int | None = None
    value: str | None = None
    operation: str | None = None
    agent: str | None = None
    offered: bool = False
    lasts: bool = False
    domain: str | None = None
    members: frozenset[str] = frozenset()
    limit: int = 256
    until: str | None = None
    calls: int | None = None
    # Where it acts on a call (ADR 0023).
    phase: Phase = "admit"

    def matches(self, site: _Site) -> bool:
        """Whether it belongs there: its operation and agent, if it names them,
        or a member of the domain it takes down."""
        if self.domain is not None:
            return site.operation in self.members
        return self.operation in (None, site.operation) and self.agent in (
            None,
            site.agent,
        )

    def fits(self, site: _Site) -> bool:
        """Whether it can act there, so no candidate misses. Only for a site it
        matches."""
        if self.lasts or self.domain is not None:
            return site.ordinal > 0
        if self.offered:
            return self.kind in site.offers
        if self.kind == "defer":
            return site.concurrent
        if self.kind == "replace":
            return site.capability == "read"
        if self.kind in ("response_loss", "late", "redeliver"):
            return site.capability == "write" and site.committed
        return True

    def lone(self, site: _Site, alone: frozenset[str]) -> bool:
        """Whether it puts a fault on an operation tried alone."""
        if self.domain is not None:
            return not self.members.isdisjoint(alone)
        return site.operation in alone

    def fault(self, site: _Site) -> Fault:
        """The rule it is at that site."""
        if self.domain is not None:
            return Fault(
                "",
                "outage",
                start=site.ordinal,
                limit=self.limit,
                ms=self.ms,
                domain=self.domain,
                until=self.until,
            )
        if self.lasts:
            return Fault(
                site.operation,
                self.kind,
                agent=site.agent,
                start=site.ordinal,
                limit=self.limit,
            )
        return Fault(
            site.operation,
            self.kind,
            agent=site.agent,
            invocation=site.invocation,
            ms=self.ms,
            value=self.value,
            calls=self.calls,
        )


def _lone(fault: Fault, plan: Experiment, alone: Iterable[str]) -> bool:
    """Whether a candidate's fault is on an operation tried alone: its own, or
    for an outage a member of its domain."""
    if fault.kind == "outage":
        return any(
            d.name == fault.domain and not set(d.operations).isdisjoint(alone)
            for d in plan.domains
        )
    return fault.operation in alone


def _blockers(plan: Experiment) -> frozenset[str]:
    """Issues that keep a failure from being attributed to the faults: a
    declared change that left no evidence, and then an unhandled signal or the
    call cap's stop, which bypass all probes."""
    blockers = frozenset(
        f"missing-{n}" for n, c in enumerate(plan.checks, 1) if c.kind == "changed"
    )
    return blockers.union(("unhandled", "exhausted")) if blockers else blockers


def _effects(
    plan: Experiment, kinds: Sequence[str], phases: Mapping[str, Phase] | None = None
) -> list[_Effect]:
    """The effects a search places, in the order it places them at each site:
    the signals, ``defer``, each registered custom kind, each other effect the
    definition names and then, in perturb.dev/v3alpha1, each failure that
    lasts and each outage the definition names, in its order (#76). A ``fail``
    or ``timeout`` rule with a ``limit`` above 1 lasts: it is placed from each
    call of its operation (and agent, if it names one) on, with its limit. An
    outage rule is placed from each call into its domain on, with its
    ``limit``, ``ms`` and ``until``. A search places neither unless the
    definition names it: a fault that does not end would fail every goal the
    checks set, whatever the agent does. A ``late`` rule the definition names
    is placed, like ``response_loss``, at each call of its write that
    committed in every arm (ADR 0064), and so is a ``redeliver`` rule (ADR
    0066). Each effect states its phase, from the custom kinds' ``phases``."""
    declared = phases or {}

    def phase(kind: str) -> Phase:
        return phase_of_kind(kind, declared)

    effects = [_Effect(k, phase=phase(k)) for k in (*_SIGNALS, "defer")]
    effects += [_Effect(k, offered=True, phase=phase(k)) for k in kinds]
    for f in plan.faults:
        if f.kind == "outage":
            # An outage takes down a domain, not a call; it is placed below.
            continue
        if not (f.kind in (*_SIGNALS, "defer") and f.ms is None and f.value is None):
            effects.append(
                _Effect(
                    f.kind,
                    f.ms,
                    f.value,
                    f.operation,
                    f.agent,
                    calls=f.calls,
                    phase=phase(f.kind),
                )
            )
    if plan.api_version != V3:
        return effects
    for f in plan.faults:
        if f.kind == "outage":
            members = next(d.operations for d in plan.domains if d.name == f.domain)
            effects.append(
                _Effect(
                    "outage",
                    f.ms,
                    domain=f.domain,
                    members=frozenset(members),
                    limit=f.limit,
                    until=f.until,
                )
            )
        elif f.kind in ("fail", "timeout") and f.limit > 1 and f.invocation is None:
            effects.append(
                _Effect(
                    f.kind,
                    operation=f.operation,
                    agent=f.agent,
                    lasts=True,
                    limit=f.limit,
                )
            )
    return effects


class _Search:
    """The order a search proposes fault sets in and what it counts.

    Frontiers are (prefix, sites) pairs, first in first out; each proposes its
    prefix plus one effect at one site, site by site. A proposal already run is
    skipped, as is a superset of a finding; a failure that lasts from a call
    contains the ``fail`` at that call (#76). A fault on an operation of
    ``alone`` goes only on the empty prefix; added to another it is counted,
    not proposed. Both ``explore`` and the reader of its document drive this,
    so they cannot disagree about the boundary."""

    def __init__(
        self,
        effects: Sequence[_Effect],
        alone: frozenset[str] = frozenset(),
        work: int | None = None,
    ) -> None:
        self._effects = effects
        self._alone = alone
        self.work = work
        self.examined = 0
        self.cut: Literal["work", "stop"] | None = None
        self._combined: set[frozenset[Fault]] = set()
        self._frontiers: deque[tuple[tuple[Fault, ...], Sequence[_Site]]] = deque()
        self._proposals: (
            Iterator[tuple[tuple[Fault, ...], _Site, _Effect, frozenset[Fault]]] | None
        ) = None
        self._exhausted = False
        self._seen: set[frozenset[Fault]] = set()
        self._reserved: set[frozenset[Fault]] = set()
        self._found: list[frozenset[Fault]] = []
        self._fitting: set[frozenset[Fault]] = set()
        self._incompatible: set[frozenset[Fault]] = set()
        self._superset: set[frozenset[Fault]] = set()
        # Each proposal's faults with the single fail that each failure that
        # lasts contains, as first proposed.
        self._covers: dict[frozenset[Fault], frozenset[Fault]] = {}

    def add(self, prefix: tuple[Fault, ...], sites: Sequence[_Site]) -> None:
        self._frontiers.append((prefix, sites))
        # A generator that observed an empty deque is exhausted permanently.
        # A later passing in-flight result can add another frontier.
        if self._exhausted:
            self._proposals = None
            self._exhausted = False

    def _propose(
        self,
    ) -> Iterator[tuple[tuple[Fault, ...], _Site, _Effect, frozenset[Fault]]]:
        while self._frontiers:
            prefix, sites = self._frontiers.popleft()
            base = frozenset(prefix)
            covered = self._covers.get(base, base)
            for site in sites:
                for e in self._effects:
                    if not e.matches(site) or (
                        site.phase is not None
                        and PHASES.index(e.phase) <= PHASES.index(site.phase)
                    ):
                        continue
                    yield prefix, site, e, covered

    @property
    def _page_end(self) -> bool:
        return self.examined > 0 and self.examined % _PAGE == 0

    def next(
        self, *, speculative: bool = False, poll: Callable[[], bool] | None = None
    ) -> tuple[Fault, ...] | None:
        """The next fitting fault set. Peek only for existence at an exact limit."""
        while True:
            if self._exhausted or self.cut or (speculative and self._page_end):
                return None
            if self._proposals is None:
                self._proposals = self._propose()
            try:
                prefix, site, effect, base = next(self._proposals)
            except StopIteration:
                self._proposals = None
                self._exhausted = True
                return None
            if self.examined == self.work:
                self.cut = "work"
                return None
            if poll is not None and poll():
                self.cut = "stop"
                return None
            self.examined += 1
            fault = effect.fault(site)
            proposal = (*prefix, fault)
            key = frozenset(proposal)
            if not effect.fits(site):
                self._incompatible.add(key)
                continue
            if prefix and effect.lone(site, self._alone):
                self._combined.add(key)
                continue
            self._fitting.add(key)
            if key in self._seen or key in self._reserved:
                continue
            covered = base | {fault}
            if effect.lasts:
                covered |= {
                    Fault(
                        site.operation,
                        effect.kind,
                        agent=site.agent,
                        invocation=site.invocation,
                    )
                }
            if any(f <= covered for f in self._found):
                self._superset.add(key)
                self._seen.add(key)
                continue
            self._covers.setdefault(key, covered)
            self._reserved.add(key)
            return proposal

    def ran(self, faults: tuple[Fault, ...], verdict: CandidateVerdict) -> None:
        key = frozenset(faults)
        self._reserved.discard(key)
        self._seen.add(key)
        if verdict == "violation":
            self._found.append(key)

    def discard(self, faults: tuple[Fault, ...]) -> bool:
        """Discard a prefetched result superseded by an earlier finding."""
        key = frozenset(faults)
        if not any(f <= self._covers.get(key, key) for f in self._found):
            return False
        self._reserved.discard(key)
        self._seen.add(key)
        self._superset.add(key)
        return True

    def drain(
        self,
        stop: Callable[[], bool] | None = None,
        *,
        stopped_at: int | None = None,
    ) -> int:
        """Count pending proposals, including lookahead, against committed
        findings only. No buffered outcome can add a finding or frontier."""
        for key in self._reserved.copy():
            self.discard(tuple(key))
        latched = stop is not None and stop()

        def interrupted() -> bool:
            if stopped_at is not None:
                return self.examined == stopped_at
            return self._page_end if latched else stop is not None and stop()

        while self.next(poll=interrupted) is not None:
            pass
        return len(self._reserved)

    def halt(
        self,
        control: Verdict,
        baseline: Sequence[Trial],
        pending: int,
        over: bool,
        sized: bool,
    ) -> SearchHalt | None:
        if control == "incomplete" and any(r.issues == ("aborted",) for r in baseline):
            return "stop"
        if self.cut:
            return self.cut
        if pending:
            return "budget" if over else "size" if sized else "stop"
        return None

    @property
    def superset(self) -> int:
        return len(self._superset)

    @property
    def incompatible(self) -> int:
        return len(self._incompatible - self._fitting)

    @property
    def combined(self) -> int:
        return len(self._combined)


def _bounded(name: str, value: object, maximum: int) -> int:
    try:
        return integer(value, 1, maximum)
    except ValueError:
        raise ValueError(f"{name} must be from 1 to {maximum}") from None


def validate_resume(
    plan: Experiment,
    *,
    target: str,
    variant: str,
    registered: Registered | None,
    depth: int,
    budget: int,
    work: int | None,
    alone: tuple[str, ...],
    resume: Exploration,
) -> None:
    """Refuse a cut that cannot be continued without changing its meaning."""
    if resume.boundary is None:
        raise ValueError("Resume requires a verified v3 exploration boundary")
    if resume.design.target != target:
        raise ValueError("Resume target differs from the saved exploration")
    if resume.variant != variant:
        raise ValueError("Resume variant differs from the saved exploration")
    if _ordered(replace(plan, hypothesis="redacted").definition()) != _ordered(
        replace(resume.design, hypothesis="redacted").definition()
    ):
        raise ValueError("Resume design differs from the saved exploration")
    if resume.registered != registered:
        raise ValueError("Resume registrations differ from the saved exploration")
    if depth != resume.depth:
        raise ValueError("Resume depth differs from the saved exploration")
    if budget < len(resume.candidates):
        raise ValueError("Resume budget cannot be below the saved candidate count")
    if work is not None and work < resume.examined:
        raise ValueError("Resume work cannot be below the saved proposal count")
    if tuple(alone) != resume.boundary.alone:
        raise ValueError("Resume alone settings differ from the saved exploration")


def _site_from_call(call: SearchedCall) -> _Site:
    return _Site(
        call.operation,
        call.agent,
        call.invocation,
        call.capability,
        call.committed,
        call.concurrent,
        frozenset(call.offers),
        call.ordinal,
        call.phase,
    )


def _restore_search(
    exploration: Exploration,
    effects: Sequence[_Effect],
    alone: frozenset[str],
    work: int | None,
) -> _Search:
    """Replay the verified proposal prefix without running any saved candidate."""
    assert exploration.boundary is not None
    search = _Search(effects, alone, work)
    calls: dict[int, list[SearchedCall]] = {}
    for call in exploration.boundary.calls:
        calls.setdefault(call.after, []).append(call)

    def add_frontier(after: int, prefix: tuple[Fault, ...]) -> None:
        sites = [_site_from_call(c) for c in calls.get(after, ())]
        if sites:
            search.add(prefix, sites)

    if exploration.control == "passed":
        add_frontier(0, ())
    for number, candidate in enumerate(exploration.candidates, 1):
        proposal = search.next()
        if proposal != candidate.faults:
            raise ValueError(
                f"Saved candidate {number} is not the next proposal in its search"
            )
        search.ran(candidate.faults, candidate.verdict)
        if (
            candidate.verdict == "passed"
            and len(candidate.faults) < exploration.depth
            and not any(_lone(f, exploration.design, alone) for f in candidate.faults)
        ):
            add_frontier(number, candidate.faults)
    return search


def _first(exploration: Exploration, count: int) -> Exploration:
    """The search as it was when it had recorded ``count`` candidates."""
    assert exploration.boundary is not None
    return replace(
        exploration,
        candidates=exploration.candidates[:count],
        varied=tuple(v for v in exploration.varied if v.after <= count),
        boundary=replace(
            exploration.boundary,
            calls=tuple(c for c in exploration.boundary.calls if c.after <= count),
            extended=tuple(
                x for x in exploration.boundary.extended if x.after <= count
            ),
        ),
    )


def _baseline_stopped(exploration: Exploration) -> bool:
    """Whether an abort left the control undecided. A record does not say who
    aborted an arm, so the call cap and a scenario's own stop count too."""
    return exploration.control == "incomplete" and exploration.halt == "stop"


async def _settle(tasks: Sequence[asyncio.Task[_Outcome]]) -> None:
    """Cancel each unfinished task once and wait for all of them. A second
    cancel would cut short the grace an arm gives its own work, so one that
    reaches the caller meanwhile is raised only after every task has ended."""
    for task in tasks:
        if not task.done():
            task.cancel()
    cancelled: asyncio.CancelledError | None = None
    while pending := [task for task in tasks if not task.done()]:
        try:
            await asyncio.wait(pending)
        except asyncio.CancelledError as error:
            cancelled = error
    for task in tasks:
        _retrieve(task)
    if cancelled is not None:
        raise cancelled


async def _explore(
    plan: Experiment,
    scenario: Scenario,
    *,
    target: str,
    operations: Mapping[str, Capability],
    variant: str = "custom",
    depth: int = 2,
    budget: int = 256,
    work: int | None = None,
    parallel: int = 1,
    _resume: Exploration | None = None,
    stop: Callable[[], bool] = lambda: False,
    evaluators: Mapping[str, Evaluator] | None = None,
    interventions: Mapping[str, Intervention] | None = None,
    manifest: Mapping[str, str] | None = None,
    alone: Iterable[str] = (),
    progress: Callable[[int], None] | None = None,
) -> Exploration:
    """Search the faults ``plan`` allows for minimal sets that violate its checks.

    Runs the control arms of ``plan``'s trials once; they must pass and list
    the calls. Its own treatments are not candidates, so they do not run. Each
    candidate replaces the plan's faults with exact faults, one per call it
    targets (operation, agent and invocation), and keeps everything else. The
    fail, timeout and response_loss signals go on every call, ``defer`` on every
    call made inside a gather with another member, and each registered custom
    kind on every call whose adapter offers it (the HTTP adapter offers
    ``cut``); each other effect of the plan's faults goes on every call of that
    fault's operation (and agent, if it names one). replace goes only on reads
    and response_loss only on writes that committed. In perturb.dev/v3alpha1 a
    ``fail`` or ``timeout`` of the plan with a ``limit`` above 1 also goes on
    each call of its operation as a failure that lasts from that call, and an
    outage of the plan from each call into its domain, with the rule's limit,
    duration and mark; both need the call at the same ordinal in every arm
    (#76). A candidate that passes is extended, up to ``depth`` faults,
    by the calls every one of its treatments made after its last injection. Calls
    that only some arms made are recorded in ``varied`` instead. At most
    ``budget`` candidates run; supersets of a violation are skipped. ``work``
    bounds proposals in v3, including pruned proposals and the drain. A
    perturb.dev/v3alpha1 search also ends before it records a candidate that
    would take its compact explore.json past ``RECORD_LIMIT``, which a reader
    reads at most; that candidate and the sets after it are omitted by size.
    Its record states the registered operations and kinds and the
    ``manifest``, with the rules of a run's. A fault on an operation of
    ``alone``, such as a model an adapter observes, is tried only by itself:
    no candidate adds it to another fault and none that holds it is extended,
    so one search tries the model's faults alone and combines the tools'.
    ``parallel`` runs 1 to 64 proposals concurrently and commits each in proposal
    order as soon as the ones before it have. A stop that holds before a
    candidate's turn ends the search there, whatever ran ahead of it, and a
    candidate that a stop interrupted is not recorded. ``_resume`` must be a
    reader-verified exploration of the same design; its candidates and frontiers
    are reused, not rerun, unless a stop ended its control: that search starts
    again. One whose control did not pass otherwise is returned as it is.
    ``progress``, if given, is called with the number of candidates recorded
    after each one, as a command line reports how far a search got.
    """
    # A stopped control leaves nothing to continue from.
    resume = None if _resume is not None and _baseline_stopped(_resume) else _resume
    provenance = (
        dict(resume.manifest)
        if resume is not None
        else {**_environment(), **check_manifest(manifest or {})}
    )
    if manifest and plan.api_version != V3:
        raise ValueError(f"Only a {V3} exploration records a manifest")
    lone = frozenset(label(name) for name in alone)
    if lone and plan.api_version != V3:
        raise ValueError(
            f"Only a {V3} exploration records the operations it tries alone"
        )
    if lone - set(operations):
        raise ValueError(
            f"Operation {min(lone - set(operations))!r} is tried alone but not "
            "registered"
        )
    depth = _bounded("depth", depth, MAX_DEPTH)
    budget = _bounded("budget", budget, MAX_BUDGET)
    if work is not None:
        work = _bounded("work", work, MAX_WORK)
        if plan.api_version != V3:
            raise ValueError(f"Only a {V3} exploration records a work budget")
    elif _resume is not None:
        work = _resume.work
    parallel = _bounded("parallel", parallel, MAX_PARALLEL)
    if plan.sampling == "independent":
        raise ValueError(_SAMPLED)
    if plan.profile is not None:
        raise ValueError(_PROFILED)
    if len(interventions or {}) > MAX_KINDS:
        raise ValueError(
            f"A search registers at most {MAX_KINDS} custom kinds, the most its "
            "record lists"
        )
    kinds = tuple(sorted(interventions or {}))
    stated = (
        registrations(operations, interventions) if plan.api_version == V3 else None
    )
    if _resume is not None:
        validate_resume(
            plan,
            target=target,
            variant=variant,
            registered=stated,
            depth=depth,
            budget=budget,
            work=work,
            alone=tuple(sorted(lone)),
            resume=_resume,
        )
        if resume is not None and (resume.complete or resume.control != "passed"):
            return resume

    halting = False

    def halted() -> bool:
        """Whether the search was asked to stop, now or before."""
        nonlocal halting
        halting = halting or bool(stop()) or _killed()
        return halting

    async def execute(design: Experiment, controls: bool = False) -> _Outcome:
        facts: list[Mapping[int, _Facts]] = []
        result = await _run(
            design,
            scenario,
            target=target,
            operations=operations,
            variant=variant,
            stop=halted,
            evaluators=evaluators,
            interventions=interventions,
            facts=facts,
            controls=controls,
        )
        # Only an abort while a stop holds says nothing about the faults. The
        # call cap and the scenario abort an arm too, and those, a deadline and
        # a host defect are results.
        stopped = any(row.issues == ("aborted",) for row in result.results) and halted()
        return _Outcome(
            result.verdict, list(zip(result.results, facts, strict=True)), stopped
        )

    # The definition's own treatments are not candidates, and one that ended
    # its run would keep the later controls from running (#54).
    if resume is None:
        ran = await execute(plan, controls=True)
        baseline, controls = ran.rows, ran.arms
        control_outcomes = {row.outcome for row, _ in controls}
        control: Verdict = (
            "violation"
            if "Failed" in control_outcomes
            else "passed"
            if len(controls) == plan.trials and control_outcomes == {"Passed"}
            else "incomplete"
        )
    else:
        assert resume.boundary is not None
        baseline = resume.baseline or resume.boundary.baseline
        controls = [(row, {}) for row in baseline if row.arm == "control"]
        control = resume.control
    # The phases of the registered kinds, which a perturb.dev/v3alpha1 search
    # uses to put a second effect on a call that its last one continued.
    phases = stated.kinds if stated is not None else None
    v3, facts = plan.api_version == V3, bool(plan.facts)

    def frontier(
        after: int, arms: Sequence[_Arm]
    ) -> tuple[list[_Site], list[SearchedCall], list[VariedCall]]:
        every, some = _sites(arms, operations, phases, plan.timed)
        found = [
            SearchedCall(
                after,
                s.operation,
                s.agent,
                s.invocation,
                s.ordinal,
                s.capability,
                s.committed,
                s.concurrent,
                tuple(sorted(s.offers)),
                s.phase,
            )
            for s in every
        ]
        others = [
            VariedCall(after, s.operation, s.agent, s.invocation, n) for s, n in some
        ]
        return every, found, others

    def parts(found: Iterable[SearchedCall], others: Iterable[VariedCall]) -> int:
        return sum(_size(_call(c)) for c in found) + sum(
            _size(asdict(v)) for v in others
        )

    def extend(
        prefix: tuple[Fault, ...],
        every: list[_Site],
        found: list[SearchedCall],
        others: list[VariedCall],
    ) -> None:
        varied.extend(others)
        calls.extend(found)
        if every:
            search.add(prefix, every)

    def growth(
        number: int,
        candidate: Candidate,
        found: Iterable[SearchedCall],
        others: Iterable[VariedCall],
        later: Extension | None,
    ) -> int:
        """The bytes that recording the candidate adds to explore.json."""
        return (
            _size(_candidate(candidate, True, facts))
            + (_size(number) if candidate.verdict == "violation" else 0)
            + parts(found, others)
            + (_size(_extension(later, facts)) if later else 0)
        )

    blockers = _blockers(plan)
    complete = control == "passed"
    # The compact explore.json the search has recorded so far, with its counts
    # at their widest: a v3alpha1 search stops before a candidate would take it
    # past what a reader reads (#62).
    used, outgrown = 0, False
    if v3:
        empty = _boundary_of(
            baseline, (), (), (), _Search(()), 0, 0, 0, alone=tuple(sorted(lone))
        )
        skeleton = Exploration(
            plan,
            variant,
            depth,
            budget,
            control,
            (),
            False,
            (),
            empty,
            registered=stated,
            manifest=provenance,
            work=work,
        )
        used = _size(skeleton.document()) - 1 + _DIGITS
        if resume is not None:
            # Charge what an uninterrupted search with the new budget would. A
            # longer budget can leave no room for the last saved candidates;
            # that search would not have recorded them.
            assert resume.boundary is not None
            first = _first(resume, 0)
            assert first.boundary is not None
            used += parts(first.boundary.calls, first.varied)
            later_rows = {x.after: x for x in resume.boundary.extended}
            sites: dict[int, list[SearchedCall]] = {}
            for call in resume.boundary.calls:
                sites.setdefault(call.after, []).append(call)
            unstable: dict[int, list[VariedCall]] = {}
            for v in resume.varied:
                unstable.setdefault(v.after, []).append(v)
            for n, saved in enumerate(resume.candidates, 1):
                used += growth(
                    n,
                    saved,
                    sites.get(n, ()),
                    unstable.get(n, ()),
                    later_rows.get(n),
                )
                if used > RECORD_LIMIT:
                    resume, outgrown = _first(resume, n - 1), True
                    break
    effects = _effects(plan, kinds, phases)
    candidates: list[Candidate] = []
    varied: list[VariedCall] = []
    calls: list[SearchedCall] = []
    extended: list[Extension] = []
    if resume is None:
        search = _Search(effects, lone, work)
    else:
        assert resume.boundary is not None
        search = _restore_search(resume, effects, lone, work)
        candidates.extend(resume.candidates)
        varied.extend(resume.varied)
        calls.extend(resume.boundary.calls)
        extended.extend(resume.boundary.extended)
        if outgrown:
            # An uninterrupted search examined the first proposal it could not record.
            search.next()
    if complete and resume is None:
        every, found, others = frontier(0, controls)
        used += parts(found, others)
        extend((), every, found, others)
    # The proposals that started and are not recorded yet, in proposal order.
    window: deque[tuple[tuple[Fault, ...], asyncio.Task[_Outcome]]] = deque()
    try:
        while complete and not outgrown and len(candidates) < budget:
            # The next candidate's turn, which a serial search would start now.
            # What already ran ahead of it is speculative, so a stop drops it.
            if halted():
                break
            while len(window) < min(parallel, budget - len(candidates)):
                if halted():
                    break
                proposal = search.next(
                    speculative=v3 and bool(window),
                    poll=lambda: v3 and search._page_end and halted(),
                )
                if proposal is None:
                    break
                execution = execute(replace(plan, faults=proposal))
                window.append((proposal, asyncio.create_task(execution)))
            if not window:
                break
            faults, head = window[0]
            while not head.done():
                await asyncio.wait(
                    [task for _, task in window if not task.done()],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for _, task in window:
                    if task.done():
                        task.result()
            outcome = head.result()
            window.popleft()
            if search.discard(faults):
                continue
            if outcome.stopped:
                break
            rows = outcome.rows
            treatments = _treatments(rows, len(faults), blockers)
            verdict: CandidateVerdict = (
                "violation"
                if treatments.failed
                else "passed"
                if outcome.verdict == "passed"
                else "ineffective"
                if _ineffective(rows, plan.trials)
                else "incomplete"
            )
            issues = tuple(
                dict.fromkeys(
                    i for row in rows if row.outcome != "Passed" for i in row.issues
                )
            )
            candidate = Candidate(
                faults,
                verdict,
                issues,
                _evidence(verdict, rows, len(faults), blockers),
                treatments,
                _exposures(rows, len(faults)) if v3 else (),
                _exposed(rows, len(faults)) if v3 else 0,
            )
            number = len(candidates) + 1
            grows = (
                verdict == "passed"
                and len(faults) < depth
                and not any(_lone(f, plan, lone) for f in faults)
            )
            every, found, others = (
                frontier(
                    number, [arm for arm in outcome.arms if arm[0].arm == "treatment"]
                )
                if grows
                else ([], [], [])
            )
            later = (
                Extension(number, tuple(row for row in rows if row.trial > 1))
                if grows and v3 and plan.trials > 1
                else None
            )
            if v3:
                added = growth(number, candidate, found, others, later)
                if used + added > RECORD_LIMIT:
                    outgrown = True
                    break
                used += added
            candidates.append(candidate)
            search.ran(faults, verdict)
            if grows:
                extend(faults, every, found, others)
                if later is not None:
                    extended.append(later)
            if progress is not None:
                progress(len(candidates))
    finally:
        await _settle([task for _, task in window])
    over = len(candidates) >= budget
    pending = search.drain(halted if v3 else None) if complete else 0
    halt = search.halt(control, baseline, pending, over, outgrown)
    complete = complete and halt is None
    boundary = None
    if v3:
        boundary = _boundary_of(
            baseline,
            tuple(extended),
            tuple(calls),
            tuple(candidates),
            search,
            len(varied),
            pending if over else 0,
            0 if over or outgrown else pending,
            pending if outgrown else 0,
            alone=tuple(sorted(lone)),
        )
    return Exploration(
        plan,
        variant,
        depth,
        budget,
        control,
        tuple(candidates),
        complete,
        tuple(varied),
        boundary,
        baseline,
        stated,
        provenance if v3 else {},
        work,
        halt if v3 else None,
        search.examined if search.cut == "stop" else None,
        search.examined,
    )


explore = _explore


def _boundary_of(
    baseline: tuple[Trial, ...],
    extended: tuple[Extension, ...],
    calls: tuple[SearchedCall, ...],
    candidates: Sequence[Candidate],
    search: _Search,
    varied: int,
    budget: int,
    stopped: int,
    size: int = 0,
    *,
    alone: tuple[str, ...] = (),
) -> Boundary:
    verdicts = [c.verdict for c in candidates]
    return Boundary(
        baseline,
        extended,
        calls,
        len(candidates) + search.superset + budget + stopped + size,
        len(candidates),
        verdicts.count("passed"),
        verdicts.count("violation"),
        verdicts.count("incomplete"),
        verdicts.count("ineffective"),
        sum(c.exposed > 0 for c in candidates),
        search.incompatible,
        search.superset,
        varied,
        budget,
        stopped,
        size,
        alone,
        search.combined,
    )

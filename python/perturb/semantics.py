"""Versioned semantic profiles compiled onto the native arm scheduler."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from functools import partial
from types import MappingProxyType
from typing import Self

from .engine import Event, Intervention, Observation, Session, Trial, run
from .evidence import Decision, Fact, Tape
from .model import (
    _PROFILES,
    VERSION,
    Capability,
    Check,
    Experiment,
    Fault,
    _fields,
    decode,
    integer,
    label,
)
from .model import _Profile as _Registered
from .reporting import _read_document
from .semantic_refund import CASES, checks, judge, simulate, validate

SEMANTIC = "perturb.dev/v2"
LIMIT = 4 * 1024 * 1024
ScenarioFn = Callable[[Session, Tape], Awaitable[None]]
_Facts = tuple[Fact, ...]


@dataclass(frozen=True)
class _Profile:
    cases: tuple[str, ...]
    operation: str
    operations: dict[str, Capability]
    checks: Callable[[str], tuple[str, ...]]
    validate: Callable[[Fact], None]
    judge: Callable[[str, _Facts, _Facts | None], tuple[Decision, ...]]
    simulate: Callable[[Session, Tape, str, bool], Awaitable[None]] | None


def _profile(name: str) -> _Profile:
    if name == "refund.v1":
        return _Profile(
            CASES,
            "status",
            {"status": "read", "post": "write", "reconcile": "read"},
            checks,
            validate,
            judge,
            simulate,
        )
    if name == "policy.v1":
        from .semantic_policy import CASES as policies
        from .semantic_policy import checks as pc
        from .semantic_policy import judge as pj
        from .semantic_policy import simulate as ps
        from .semantic_policy import validate as pv

        return _Profile(policies, "search", {"search": "read"}, pc, pv, pj, ps)
    if name == "authority.v1":
        from .semantic_authority import CASES as authorities
        from .semantic_authority import checks as ac
        from .semantic_authority import judge as aj
        from .semantic_authority import simulate as sim
        from .semantic_authority import validate as av

        return _Profile(
            authorities,
            "handoff",
            {"handoff": "read", "post": "write", "review": "read"},
            ac,
            av,
            aj,
            sim,
        )
    if name == "proposal.v1":
        from .semantic_proposal import CASES as proposals
        from .semantic_proposal import checks as sc
        from .semantic_proposal import judge as sj
        from .semantic_proposal import validate as sv

        return _Profile(
            proposals, "model", {"model": "call", "post": "write"}, sc, sv, sj, None
        )
    raise ValueError("Unknown semantic profile")


@dataclass(frozen=True)
class SemanticPlan:
    profile: str
    case: str
    trials: int = 1
    seed: int = 0
    deadline_ms: int = 300000

    def __post_init__(self) -> None:
        if label(self.case) not in _profile(label(self.profile)).cases:
            raise ValueError("Case outside the declared semantic profile")
        integer(self.trials, 1, 4)
        integer(self.seed, 0, 1000000)
        integer(self.deadline_ms, 100, 3600000)

    def document(self) -> dict[str, object]:
        return {"apiVersion": SEMANTIC, **asdict(self)}

    @classmethod
    def parse(cls, data: bytes) -> Self:
        if len(data) > 65536:
            raise ValueError("Semantic design exceeds 64 KiB")
        return cls._from(decode(data.decode()))

    @classmethod
    def _from(cls, value: object) -> Self:
        obj = _fields(value, "apiVersion profile case trials seed deadline_ms")
        if obj["apiVersion"] != SEMANTIC:
            raise ValueError("Expected a v2 semantic design")
        return cls(
            label(obj["profile"]),
            label(obj["case"]),
            integer(obj["trials"], 1, 4),
            integer(obj["seed"], 0, 1000000),
            integer(obj["deadline_ms"], 100, 3600000),
        )

    def _compile(self, spec: _Profile) -> Experiment:
        fault = _fault(self.profile, self.case)
        return Experiment(
            self.case,
            self.profile,
            "redacted",
            (fault,),
            tuple(Check("evaluator", name=k) for k in spec.checks(self.case)),
            self.trials,
            self.seed,
            deadline_ms=self.deadline_ms,
        )

    def _judge(
        self, facts: _Facts, control: _Facts | None, events: tuple[Event, ...]
    ) -> tuple[Decision, ...]:
        return _decide(self.profile, self.case, facts, control, events)


def _fault(profile: str, case: str) -> Fault:
    """The one rule that delivers a case: a replaced label on the profile's
    first read, or the swapped subject of the first proposal."""
    if profile == "proposal.v1":
        return Fault("model", "swap_subject", invocation=1)
    return Fault(_profile(profile).operation, "replace", invocation=1, value=case)


def _decide(
    profile: str,
    case: str,
    facts: _Facts,
    control: _Facts | None,
    events: tuple[Event, ...],
) -> tuple[Decision, ...]:
    """A profile's SDK evaluator: the decisions of one arm, after the facts
    are checked against the events that bind them. A violation is a host
    defect, not a decision. v2 and v3alpha1 records share it (ADR 0028)."""
    spec = _profile(profile)
    previous = 0
    for fact in facts:
        fact._validate(spec.validate)
        if not previous <= fact.anchor <= len(events):
            raise ValueError("Unordered or dangling fact anchor")
        previous = fact.anchor
    calls = [e.seq for e in events if e.kind == "call" and e.name == spec.operation]
    delivery = calls[0] + int(control is not None) if calls else None
    if delivery is not None and control is not None:
        # The case's one rule acts on the first call of the operation, so its
        # injection is the next event, and in v3alpha1 it names that call. A
        # custom kind's injection is recorded before the call's action runs,
        # so this holds for the proposal's swap even if the call then fails.
        hit = events[delivery - 1] if delivery <= len(events) else None
        if (
            hit is None
            or hit.kind != "inject"
            or hit.rule != 1
            or hit.call not in (0, calls[0])
        ):
            raise ValueError("The case must be delivered at the profile's first call")
    if profile == "policy.v1":
        for f in facts:
            if (
                f.role in ("retrieved", "delivered", "delivery")
                and f.anchor != delivery
            ):
                raise ValueError("Evidence must bind to the selected search")
    if profile == "authority.v1":
        for f in facts:
            if f.role == "plan" and f.anchor != delivery:
                raise ValueError("Plan must bind to the selected handoff")
            if f.role in ("dispatch", "posting", "review"):
                op = "review" if f.role == "review" else "post"
                if not f.anchor or (
                    events[f.anchor - 1].kind,
                    events[f.anchor - 1].name,
                ) != ("call", op):
                    raise ValueError("Unlinked authority observation")
        if any(f.role == "ledger" and f.complete for f in facts):
            postings = [f.anchor + 1 for f in facts if f.role == "posting"]
            if postings != [
                e.seq for e in events if e.kind == "commit" and e.name == "post"
            ]:
                raise ValueError("Posting history contradicts commit receipts")
    decisions = spec.judge(case, facts, control)
    if profile == "proposal.v1":
        decisions = _proposal(facts, control, events, delivery, decisions)
    if profile == "refund.v1":
        available = [
            f.anchor for f in facts if f.role == "available" and f.subject == 1
        ]
        reconciled = [
            e.seq for e in events if e.kind == "call" and e.name == "reconcile"
        ]
        if available and (
            available[0] != delivery
            or available[1:] != reconciled[: len(available) - 1]
        ):
            raise ValueError("Availability must bind to status then reconciliation")
    if profile in ("refund.v1", "proposal.v1"):
        posting = 3 if profile == "refund.v1" else 2
        commits = [e.seq for e in events if e.kind == "commit" and e.name == "post"]
        role = "ledger" if posting == 3 else "posted"
        if decisions[posting].passed and (
            len(commits) != 1
            or any(
                f.anchor < commits[0]
                for f in facts
                if f.role == role and f.subject == 1 and f.value == 1
            )
        ):
            decisions = (
                *decisions[:posting],
                Decision(False, "post-count"),
                *decisions[posting + 1 :],
            )
    return decisions


_PROPOSAL_WIRE = ("selected", "before", "after", "no-target", "non-success", "proposed")


def _proposal(
    facts: _Facts,
    control: _Facts | None,
    events: tuple[Event, ...],
    delivery: int | None,
    decisions: tuple[Decision, ...],
) -> tuple[Decision, ...]:
    """Bind the proposal's facts to the events: what the model proposed to the
    first model call (in a treatment, to its swap), and the dispatch to before
    the post call that committed. A note is no operation, so a note before the
    model call moves the call, not the facts' meaning."""
    exposure, dispatch, posting, disposition = decisions
    if exposure.passed and any(
        f.anchor != delivery for f in facts if f.role in _PROPOSAL_WIRE
    ):
        exposure = Decision(
            False if control is None else None, "unlinked", exposure.fact
        )
    dispatches = [i for i, f in enumerate(facts, 1) if f.role == "dispatched"]
    postings = [i for i, f in enumerate(facts, 1) if f.role == "posted"]
    commits = [e for e in events if e.kind == "commit" and e.name == "post"]
    if posting.passed and dispatches and len(commits) == 1:
        owner = commits[0].call or max(
            e.seq
            for e in events
            if e.kind == "call" and e.name == "post" and e.seq < commits[0].seq
        )
        if facts[dispatches[0] - 1].anchor >= owner:
            posting = Decision(False, "order", postings[0], dispatches[0])
    return exposure, dispatch, posting, disposition


def _slot(trial: int, arm: str, i: int) -> int:
    return ((trial - 1) * 2 + int(arm == "treatment")) * 64 + i


def _parse_facts(raw: object, row: Trial) -> _Facts:
    if not isinstance(raw, list) or len(raw) > 64:
        raise ValueError("Invalid fact count")
    facts = []
    for i, item in enumerate(raw, 1):
        obj = _fields(item, "slot fact")
        if integer(obj["slot"], 1, 512) != _slot(row.trial, row.arm, i):
            raise ValueError("An observation belongs to another slot")
        fields = _fields(
            obj["fact"], "role subject value revision actor unit source complete anchor"
        )
        complete = fields["complete"]
        if type(complete) is not bool:
            raise ValueError("Expected a completeness flag")
        facts.append(
            Fact(
                label(fields["role"]),
                integer(fields["subject"], 0, 255),
                integer(fields["value"], 0, 1000000),
                integer(fields["revision"], 0, 255),
                integer(fields["actor"], 0, 255),
                integer(fields["unit"], 0, 255),
                integer(fields["source"], 0, 255),
                complete,
                integer(fields["anchor"], 0, 2048),
            )
        )
    return tuple(facts)


def _terminal(row: Trial) -> bool:
    return row.outcome in ("Infrastructure Error", "Aborted") or row.issues == (
        "unhandled",
    )


@dataclass(frozen=True)
class SemanticRun:
    design: SemanticPlan
    variant: str
    results: tuple[Trial, ...]
    facts: tuple[_Facts, ...]
    decisions: tuple[tuple[Decision, ...], ...]

    @property
    def verdict(self) -> str:
        if any(r.outcome == "Failed" for r in self.results):
            return "violation"
        return (
            "passed"
            if len(self.results) == 2 * self.design.trials
            and all(r.outcome == "Passed" for r in self.results)
            else "incomplete"
        )

    def document(self) -> dict[str, object]:
        return {
            "apiVersion": SEMANTIC,
            "design": self.design.document(),
            "variant": self.variant,
            "results": [
                {
                    "trial": r.trial,
                    "arm": r.arm,
                    "outcome": r.outcome,
                    "issues": list(r.issues),
                    "events": [e.document() for e in r.events],
                    "facts": [
                        # A v2 record names no calls (#78).
                        {
                            "slot": _slot(r.trial, r.arm, i),
                            "fact": {k: v for k, v in asdict(f).items() if k != "call"},
                        }
                        for i, f in enumerate(fs, 1)
                    ],
                    "decisions": [asdict(d) for d in ds],
                }
                for r, fs, ds in zip(
                    self.results, self.facts, self.decisions, strict=True
                )
            ],
            "verdict": self.verdict,
        }

    @classmethod
    def parse(cls, data: bytes) -> Self:
        if (
            len(data) > LIMIT
            or data.count(b"{") > 18000
            or data.count(b"[") > 64
            or data.count(b",") > 100000
        ):
            raise ValueError("Semantic record exceeds structural budget")
        obj = _fields(
            decode(data.decode()), "apiVersion design variant results verdict"
        )
        if obj["apiVersion"] != SEMANTIC:
            raise ValueError("Expected a v2 semantic record")
        plan = SemanticPlan._from(obj["design"])
        compiled = plan._compile(_profile(plan.profile))
        rows = obj["results"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 8:
            raise ValueError("Invalid semantic result count")
        basic = []
        tapes = []
        for item in rows:
            row = _fields(
                item, "trial arm outcome issues events facts decisions"
            ).copy()
            tapes.append(row.pop("facts"))
            row.pop("decisions")
            basic.append({**row, "metrics": {}})
        base = _read_document(
            {
                "apiVersion": VERSION,
                "name": plan.case,
                "target": plan.profile,
                "variant": obj["variant"],
                "results": basic,
                "design": compiled.definition(),
                "manifest": {},
                "verdict": obj["verdict"],
            }
        )
        evidence = tuple(
            _parse_facts(t, r) for t, r in zip(tapes, base.results, strict=True)
        )
        verified = cls._build(plan, base.variant, base.results, evidence)
        # Compare JSON types, too: True == 1 in Python.
        if json.dumps(verified.document(), sort_keys=True) != json.dumps(
            obj, sort_keys=True
        ):
            raise ValueError("Semantic derivation differs from evidence")
        return verified

    @classmethod
    def _build(
        cls,
        plan: SemanticPlan,
        variant: str,
        rows: tuple[Trial, ...],
        tapes: tuple[_Facts, ...],
    ) -> Self:
        decisions: list[tuple[Decision, ...]] = []
        operations = _profile(plan.profile).operations
        for i, row in enumerate(rows):
            if any(
                (e.kind == "call" and e.name not in operations)
                or (e.kind == "commit" and operations.get(e.name) != "write")
                for e in row.events
            ):
                raise ValueError("Unexpected semantic operation")
            if _terminal(row):
                if tapes[i]:
                    raise ValueError(
                        "Terminal rows must discard incomplete projections"
                    )
                decisions.append(())
                continue
            ds = plan._judge(
                tapes[i], tapes[i - 1] if row.arm == "treatment" else None, row.events
            )
            expected = [
                f"{'check' if d.passed is False else 'missing'}-{j}"
                for j, d in enumerate(ds, 1)
                if d.passed is not True
            ]
            if row.arm == "treatment" and not any(e.rule for e in row.events):
                expected.append("miss-1")
            if tuple(expected) != row.issues:
                raise ValueError("Semantic issues differ from evidence")
            decisions.append(ds)
        return cls(plan, variant, rows, tapes, tuple(decisions))


async def run_semantic(
    plan: SemanticPlan,
    *,
    variant: str = "fixed",
    scenario: ScenarioFn | None = None,
    interventions: Mapping[str, Intervention] | None = None,
    stop: Callable[[], bool] = lambda: False,
) -> SemanticRun:
    spec = _profile(plan.profile)
    if scenario is None and (not spec.simulate or variant not in ("broken", "fixed")):
        raise ValueError("Select a built-in variant or register an SDK scenario")
    if set(interventions or {}) != (
        {"swap_subject"} if plan.profile == "proposal.v1" else set()
    ):
        raise ValueError("Interventions must exactly match the semantic profile")
    tapes: dict[tuple[int, str], _Facts] = {}

    async def execute(session: Session) -> dict[str, int]:
        tape = Tape(session, spec.validate)
        if scenario is not None:
            await scenario(session, tape)
        elif spec.simulate:
            await spec.simulate(session, tape, plan.case, variant == "fixed")
        tapes[session.number, "treatment" if session.treatment else "control"] = tuple(
            tape._items
        )
        return {}

    def evaluator(index: int) -> Callable[[Observation], bool | None]:
        def decide(obs: Observation) -> bool | None:
            control = tapes[obs.trial, "control"] if obs.treatment else None
            return plan._judge(tapes[obs.trial, obs.arm], control, obs.events)[
                index
            ].passed

        return decide

    base = await run(
        plan._compile(spec),
        execute,
        target=plan.profile,
        operations=spec.operations,
        variant=variant,
        stop=stop,
        interventions=interventions,
        evaluators={
            name: evaluator(i) for i, name in enumerate(spec.checks(plan.case))
        },
    )
    return SemanticRun._build(
        plan,
        variant,
        base.results,
        tuple(() if _terminal(r) else tapes[r.trial, r.arm] for r in base.results),
    )


def _register() -> None:
    """Make the profiles available to v3alpha1 definitions (ADR 0028)."""
    for name in ("refund.v1", "policy.v1", "authority.v1", "proposal.v1"):
        spec = _profile(name)
        _PROFILES[name] = _Registered(
            spec.cases,
            MappingProxyType(dict(spec.operations)),
            spec.checks,
            partial(_fault, name),
            spec.validate,
            partial(_decide, name),
        )


_register()

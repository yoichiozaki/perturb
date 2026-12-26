"""Explore only declared transformations, independent of generic fault BFS."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Self

from .model import _fields, decode, integer, label
from .semantics import LIMIT, SEMANTIC, SemanticPlan, SemanticRun, run_semantic

_ORDER = ("preserve", "change")


def _catalog(value: object) -> tuple[SemanticPlan, ...]:
    obj = _fields(value, "apiVersion profile cases trials seed deadline_ms").copy()
    cases = obj.pop("cases")
    if (
        obj["profile"] != "policy.v1"
        or not isinstance(cases, list)
        or len(cases) > 2
        or any(c not in _ORDER for c in cases)
        or len(set(cases)) != len(cases)
    ):
        raise ValueError("Expected distinct policy.v1 transformations")
    plans = tuple(SemanticPlan._from({**obj, "case": c}) for c in _ORDER)
    return tuple(p for p in plans if p.case in cases)


def _ended(run: SemanticRun) -> bool:
    return run.results[-1].outcome in ("Infrastructure Error", "Aborted")


def _observed(run: SemanticRun) -> bool:
    return len(run.results) == 2 * run.design.trials and all(
        ds and ds[0].passed and any(e.rule for e in row.events)
        for row, ds in zip(run.results[1::2], run.decisions[1::2], strict=True)
    )


@dataclass(frozen=True)
class SemanticSearch:
    plans: tuple[SemanticPlan, ...]
    variant: str
    budget: int
    runs: tuple[SemanticRun, ...]

    def _statuses(self) -> tuple[str, ...]:
        statuses = []
        for run in self.runs:
            statuses.append(
                run.verdict
                if _observed(run) and run.verdict != "incomplete"
                else "unknown"
            )
        return tuple(statuses)

    @property
    def verdict(self) -> str:
        statuses = self._statuses()
        if "violation" in statuses:
            return "violation"
        return (
            "passed"
            if self.plans and statuses.count("passed") == len(self.plans)
            else "incomplete"
        )

    def document(self) -> dict[str, object]:
        statuses = self._statuses()
        return {
            "apiVersion": SEMANTIC,
            "variant": self.variant,
            "budget": self.budget,
            "plans": [p.document() for p in self.plans],
            "runs": [r.document() for r in self.runs],
            "eligible": len(self.plans),
            "attempted": len(self.runs),
            "observed": sum(_observed(r) for r in self.runs),
            "passed": statuses.count("passed"),
            "violated": statuses.count("violation"),
            "unknown": statuses.count("unknown"),
            "omitted": [
                {
                    "case": p.case,
                    "reason": "stopped"
                    if self.runs and _ended(self.runs[-1])
                    else "budget",
                }
                for p in self.plans[len(self.runs) :]
            ],
            "verdict": self.verdict,
        }

    @property
    def findings(self) -> tuple[SemanticPlan, ...]:
        return tuple(
            r.design
            for r, s in zip(self.runs, self._statuses(), strict=True)
            if s == "violation"
        )

    @classmethod
    def parse(cls, data: bytes) -> Self:
        if (
            len(data) > 2 * LIMIT + 65536
            or data.count(b"{") > 36100
            or data.count(b"[") > 140
            or data.count(b",") > 201000
        ):
            raise ValueError("Semantic search exceeds structural budget")
        doc = _fields(
            decode(data.decode()),
            "apiVersion variant budget plans runs eligible attempted observed passed violated unknown omitted verdict",
        )
        raw, records = doc["plans"], doc["runs"]
        if (
            not isinstance(raw, list)
            or not isinstance(records, list)
            or len(raw) > 2
            or len(records) > 2
        ):
            raise ValueError("Invalid semantic search size")
        plans = tuple(SemanticPlan._from(p) for p in raw)
        if plans:
            catalog = plans[0].document()
            del catalog["case"]
            catalog["cases"] = [p.case for p in plans]
            if plans != _catalog(catalog):
                raise ValueError("Inconsistent case catalog")
        variant = label(doc["variant"])
        budget = integer(doc["budget"], 1, 2)
        runs = tuple(
            SemanticRun.parse(json.dumps(r, separators=(",", ":")).encode())
            for r in records
        )
        _validate(plans, variant, budget, runs)
        result = cls(plans, variant, budget, runs)
        if json.dumps(result.document(), sort_keys=True) != json.dumps(
            doc, sort_keys=True
        ):
            raise ValueError("Invalid semantic search report")
        return result


def _validate(
    plans: tuple[SemanticPlan, ...],
    variant: str,
    budget: int,
    runs: tuple[SemanticRun, ...],
) -> None:
    if variant not in ("broken", "fixed") or len(runs) > min(budget, len(plans)):
        raise ValueError("Invalid semantic search")
    if any(
        r.design != plans[i] or r.variant != variant or (i > 0 and _ended(runs[i - 1]))
        for i, r in enumerate(runs)
    ):
        raise ValueError("Search evidence belongs to another case")
    if len(runs) < min(budget, len(plans)) and not (runs and _ended(runs[-1])):
        raise ValueError("Missing candidate")


async def explore_semantic(
    data: bytes,
    *,
    variant: str = "fixed",
    budget: int = 2,
    stop: Callable[[], bool] = lambda: False,
) -> SemanticSearch:
    if len(data) > 65536 or variant not in ("broken", "fixed"):
        raise ValueError("Invalid catalog or variant")
    integer(budget, 1, 2)
    plans = _catalog(decode(data.decode()))
    runs = []
    for plan in plans[:budget]:
        result = await run_semantic(plan, variant=variant, stop=stop)
        runs.append(result)
        if _ended(result):
            break
    return SemanticSearch(plans, variant, budget, tuple(runs))

"""perturb migrate: a definition of an earlier contract in the current one, with
each change that can alter its verdict (ADR 0083). Records are never migrated:
they keep the contract they were made in (ADR 0020)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace

from .model import (
    _PROFILES,
    BUILT_INS,
    LEGACY,
    V3,
    VERSION,
    Experiment,
    _apart,
    decode,
)
from .semantics import SEMANTIC, SemanticPlan

# The contract migrate writes.
TARGET = V3

SAMPLING = (
    "sampling: now required; set to scripted, so compare judges a change by the "
    "exact method and warns of attrition, and pool refuses --bound"
)
CRASHES = (
    "crashes: a treatment that ends on an unhandled fault after every rule "
    "applied counts as failed in statistics, comparisons and pools"
)


@dataclass(frozen=True)
class Migration:
    """One definition in :data:`TARGET`: the apiVersion it was read in, the
    migrated design and each change that can alter its verdict."""

    source: str
    plan: Experiment
    changes: tuple[str, ...]

    @property
    def current(self) -> bool:
        """Whether the definition was already in :data:`TARGET` as written."""
        return self.source == TARGET and not self.changes

    def text(self) -> str:
        """The migrated definition as ``run`` reads it: indented when the file,
        with the platform's line ends, holds at most 64 KiB, else compact."""
        definition = _ordered(self.plan.definition())
        indented = json.dumps(definition, indent=2)
        if len(indented) + indented.count("\n") * (len(os.linesep) - 1) <= 65536:
            return indented
        compact = json.dumps(definition, separators=(",", ":"))
        if len(compact) > 65536:
            raise ValueError(
                f"The migrated definition takes {len(compact)} bytes even compact, "
                "and run reads at most 65,536"
            )
        return compact


def _ordered(definition: dict[str, object]) -> dict[str, object]:
    """A definition's fields in the order the three SDKs write them."""
    order = (
        "apiVersion name target hypothesis trials seed max_calls deadline_ms "
        "faults checks facts profile sampling tolerance confidence domains"
    )
    return {k: definition[k] for k in order.split() if k in definition}


def migrate(data: bytes) -> Migration:
    """Read a definition of ``perturb.dev/v1alpha1``, ``v1``, ``v3alpha1`` or a
    ``perturb.dev/v2`` plan, which becomes a profile definition, and write it
    in :data:`TARGET`. A record is refused."""
    if len(data) > 65536:
        raise ValueError("Definition exceeds 64 KiB")
    value = decode(data.decode("utf-8"))
    if "design" in value:
        raise ValueError(
            "This is a record, not a definition: a record keeps the contract it "
            "was made in and is never migrated"
        )
    version = value.get("apiVersion")
    if version == SEMANTIC:
        return _plan(value)
    if version not in (LEGACY, VERSION, V3):
        raise ValueError(
            f"Migrate a definition of {LEGACY}, {VERSION} or {V3}, or a {SEMANTIC} plan"
        )
    faults = value.get("faults")
    custom = (
        frozenset(
            f["kind"]
            for f in (faults if isinstance(faults, list) else [])
            if isinstance(f, dict) and isinstance(f.get("kind"), str)
        )
        - BUILT_INS
    )
    plan = Experiment.parse(value, custom=custom)
    changes = [SAMPLING] if plan.sampling is None else []
    if version != V3:
        changes += _earlier(plan)
    migrated = replace(plan, api_version=TARGET, sampling=plan.sampling or "scripted")
    return Migration(
        str(version),
        Experiment.parse(migrated.definition(), custom=custom),
        tuple(changes),
    )


def _earlier(plan: Experiment) -> list[str]:
    """What runs of a v1 design do differently in v3: where a response_loss
    limit is consumed, what an effect that changed nothing makes of the arm,
    which rules may not share a phase and how a crash counts (ADR 0020)."""
    faults = plan.faults
    changes = [
        f"fault {n} (response_loss): its limit is consumed when the write "
        "commits, not when the call is selected"
        if f.kind == "response_loss"
        else f"fault {n} ({f.kind}): an arm where it changes nothing is Not "
        "Exercised, not Passed"
        for n, f in enumerate(faults, 1)
        if f.kind not in ("fail", "timeout", "delay")
    ]
    # A custom effect continues past its phase, so a later rule on the call
    # may act in the same one: another custom kind, or replace at dispatch.
    for i, a in enumerate(faults, 1):
        if a.kind in BUILT_INS:
            continue
        for j, b in enumerate(faults[i:], i + 1):
            if (
                b.operation == a.operation
                and (b.kind not in BUILT_INS or b.kind == "replace")
                and not _apart(a, b, plan.max_calls)
            ):
                changes.append(
                    f"faults {i} ({a.kind}) and {j} ({b.kind}) on {a.operation}: "
                    "refused if both act in one phase of a call"
                )
    changes.append(CRASHES)
    return changes


def _plan(value: dict[str, object]) -> Migration:
    """A perturb.dev/v2 plan as the profile definition that runs its case."""
    if "cases" in value:
        raise ValueError(
            f"A {SEMANTIC} search of several cases is no one definition: migrate "
            "a plan of each case"
        )
    plan = SemanticPlan._from(value)
    spec = _PROFILES[plan.profile]
    fault = spec.fault(plan.case)
    design = Experiment(
        plan.case,
        plan.profile,
        f"Profile {plan.profile} holds under case {plan.case}",
        (fault,),
        (),
        plan.trials,
        plan.seed,
        deadline_ms=plan.deadline_ms,
    )
    custom = frozenset({fault.kind}) - BUILT_INS
    definition = {
        **design.definition(),
        "checks": [{"kind": "attested", "name": n} for n in spec.checks(plan.case)],
        "apiVersion": TARGET,
        "profile": {"name": plan.profile, "case": plan.case},
        "sampling": "scripted",
    }
    return Migration(
        SEMANTIC,
        Experiment.parse(definition, custom=custom),
        (SAMPLING, *_earlier(design)),
    )

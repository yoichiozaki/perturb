"""The semantic profiles in tests: a case run as a perturb.dev/v3 definition,
and what Perturb 1.20 wrote of it in perturb.dev/v2, which no runtime writes
any more (ADR 0092)."""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from perturb import Experiment, Run, SemanticRun, Session, Tape, run
from perturb.model import _PROFILES, V3
from perturb.scenarios import builtin

CORPUS = Path(__file__).resolve().parents[2] / "conformance/corpus/v2"


def frozen(name: str) -> SemanticRun:
    """The perturb.dev/v2 run ``records/<name>.json``, which every reader takes."""
    try:
        return SemanticRun.parse((CORPUS / "records" / f"{name}.json").read_bytes())
    except ValueError as error:
        raise AssertionError(f"{name} is refused: {error}") from error


def definition(profile: str, case: str, **fields: Any) -> dict[str, Any]:
    """A one-trial definition of the profile's case, with ``fields`` changed."""
    spec = _PROFILES[profile]
    fault = spec.fault(case)
    delivery = {"operation": fault.operation, "kind": fault.kind, "invocation": 1}
    if fault.value is not None:
        delivery["value"] = fault.value
    return {
        "apiVersion": V3,
        "name": case,
        "target": profile,
        "hypothesis": "The profile decides the case.",
        "trials": 1,
        "seed": 0,
        "faults": [delivery],
        "checks": [{"kind": "attested", "name": n} for n in spec.checks(case)],
        "profile": {"name": profile, "case": case},
        "sampling": "scripted",
        **fields,
    }


def profiled(
    profile: str,
    case: str,
    variant: str = "fixed",
    scenario: Callable[[Session, Tape], Awaitable[None]] | None = None,
    stop: Callable[[], bool] = lambda: False,
    **fields: Any,
) -> Run:
    """The case run on the profile's simulation, or on ``scenario`` with the
    arm's tape."""
    plan = Experiment.parse(definition(profile, case, **fields))
    workload, operations = builtin(profile, variant)

    async def host(session: Session) -> dict[str, int]:
        assert scenario is not None
        await scenario(session, Tape(session))
        return {}

    return asyncio.run(
        run(
            plan,
            workload if scenario is None else host,
            target=profile,
            operations=operations,
            variant=variant,
            stop=stop,
        )
    )

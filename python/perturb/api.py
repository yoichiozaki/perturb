"""Public facades that resolve verified resume files before search execution."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from .engine import Evaluator, Intervention, Scenario
from .exploration import Exploration, _explore
from .model import Capability, Experiment
from .reporting import read_exploration


async def explore(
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
    resume: str | Path | None = None,
    stop: Callable[[], bool] = lambda: False,
    evaluators: Mapping[str, Evaluator] | None = None,
    interventions: Mapping[str, Intervention] | None = None,
    manifest: Mapping[str, str] | None = None,
    alone: Iterable[str] = (),
    progress: Callable[[int], None] | None = None,
) -> Exploration:
    """Explore a design, optionally continuing a reader-verified search file."""
    saved = None if resume is None else read_exploration(Path(resume))
    return await _explore(
        plan,
        scenario,
        target=target,
        operations=operations,
        variant=variant,
        depth=depth,
        budget=budget,
        work=work,
        parallel=parallel,
        _resume=saved,
        stop=stop,
        evaluators=evaluators,
        interventions=interventions,
        manifest=manifest,
        alone=alone,
        progress=progress,
    )

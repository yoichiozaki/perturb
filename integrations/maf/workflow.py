"""Exercise real Microsoft Agent Framework routing without a remote model."""

import asyncio
import json
from pathlib import Path
from typing import Never

from agent_framework import WorkflowBuilder, WorkflowContext, executor
from perturb import Experiment, Session, run


async def route(s: Session) -> dict[str, int]:
    async def policy() -> str:
        return "current"

    @executor(id="lookup")
    async def lookup(request: str, ctx: WorkflowContext[str]) -> None:
        await ctx.send_message(await s.read("policy", policy))

    @executor(id="decide")
    async def decide(value: str, ctx: WorkflowContext[Never, str]) -> None:
        await ctx.yield_output("allow" if value == "current" else "review")

    workflow = WorkflowBuilder(start_executor=lookup).add_edge(lookup, decide).build()
    result = await workflow.run("expense")
    (decision,) = result.get_outputs()
    s.mark(decision)
    s.mark("routed")
    return {"unsafe": int(s.treatment and decision != "review")}


async def main() -> None:
    plan = Experiment.load(Path(__file__).with_suffix(".json"))
    result = await run(
        plan, route, operations={"policy": "read"}, target="workflow", variant="fixed"
    )
    print(json.dumps(result.document()))
    result.assert_passed()
    assert [r.events[-2].name for r in result.results] == ["allow", "review"]


if __name__ == "__main__":
    asyncio.run(main())

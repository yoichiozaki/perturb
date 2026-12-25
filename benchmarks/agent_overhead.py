"""Adapter overhead on a real Microsoft Agent Framework turn, offline.

Run with the hash-locked integrations/agents environment:
    python benchmarks/agent_overhead.py [turns]

Each turn is one ``Agent.run``: two scripted Chat Completions through the real openai
SDK and one tool call. Modes:
- bare: no Perturb at all;
- observe: PerturbMiddleware + FaultTransport inside a session, no fault scheduled
  (a zero-chance rule, so the arm is Not Exercised);
- inject: the same with the tool read replaced on every turn.
The scripted model answers in-process, so the numbers show framework plus Perturb cost,
not network latency. Perturb's share is observe minus bare.
"""

from __future__ import annotations

import asyncio
import gc
import json
import platform
import sys
import time
from dataclasses import replace
from typing import cast

import httpx2
import openai
from agent_framework import Agent
from agent_framework.openai import OpenAIChatCompletionClient
from perturb import Capability, Check, Experiment, Fault, Session, run
from perturb.adapters.agent_framework import PerturbMiddleware
from perturb.adapters.transport import FaultTransport


def model(request: httpx2.Request) -> httpx2.Response:
    tool = [m for m in json.loads(request.content)["messages"] if m["role"] == "tool"]
    if tool:
        message: dict[str, object] = {"role": "assistant", "content": "done"}
    else:
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"key": "a"}'},
        }
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
    return httpx2.Response(
        200,
        json={
            "id": "c",
            "object": "chat.completion",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        },
    )


async def lookup(key: str) -> str:
    """Look up a key."""
    return "value"


def agent(session: Session | None) -> Agent:
    transport: httpx2.AsyncBaseTransport = httpx2.MockTransport(model)
    middleware = []
    if session is not None:
        transport = cast(httpx2.AsyncBaseTransport, FaultTransport(session, transport))
        middleware = [PerturbMiddleware(session)]
    sdk = openai.AsyncOpenAI(
        base_url="https://offline.invalid/v1/",
        api_key="offline",
        http_client=httpx2.AsyncClient(transport=transport),
    )
    client = OpenAIChatCompletionClient("m", async_client=sdk)
    return Agent(client, "Use tools.", tools=[lookup], middleware=middleware)


async def main(turns: int) -> None:
    print(json.dumps({"runtime": platform.python_version(), "turns": turns}))
    plan = Experiment(
        "overhead",
        "bench",
        "Turns complete.",
        (Fault("lookup", "replace", value="other", chance=0),),
        (Check("min", "turns", 1),),
        trials=1,
    )
    operations: dict[str, Capability] = {"lookup": "read", "model": "call"}
    samples: list[int] = []
    for mode in ("bare", "observe", "inject"):
        design = replace(
            plan,
            faults=(replace(plan.faults[0], chance=10000 if mode == "inject" else 0),),
        )

        async def scenario(session: Session) -> dict[str, int]:
            tick = time.perf_counter_ns()
            await agent(session).run("go")
            if session.treatment:
                samples.append(time.perf_counter_ns() - tick)
            return {"turns": 1}

        async def turn(mode: str = mode, design: Experiment = design) -> None:
            if mode == "bare":
                tick = time.perf_counter_ns()
                await agent(None).run("go")
                samples.append(time.perf_counter_ns() - tick)
            else:
                await run(design, scenario, target="bench", operations=operations)

        for _ in range(50):
            await turn()
        samples.clear()
        gc.collect()
        start = time.perf_counter_ns()
        for _ in range(turns):
            await turn()
        elapsed = (time.perf_counter_ns() - start) / 1e9
        samples.sort()
        n = len(samples)
        print(
            json.dumps(
                {
                    "mode": mode,
                    "turns": n,
                    **{
                        f"p{p}_ms": round(samples[(n * p - 1) // 100] / 1e6, 3)
                        for p in (50, 95, 99)
                    },
                    "elapsed_s": round(elapsed, 2),
                }
            )
        )


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 500))

"""Run from the checkout with the Python distribution installed."""

import asyncio
import gc
import json
import platform
import time
import tracemalloc
from dataclasses import replace

from perturb import Check, Experiment, Fault, Session, run


async def lookup() -> str:
    return "primary"


async def read(session: Session | None) -> str:
    return await lookup() if session is None else await session.read("lookup", lookup)


async def scenario(session: Session) -> dict[str, int]:
    return {"reads": int(await read(session) in ("primary", "alternate"))}


async def main(n: int) -> None:
    print(json.dumps({"runtime": platform.python_version(), "pairs": n}))
    base = Experiment(
        "latency",
        "probe",
        "Reads complete.",
        (Fault("lookup", "replace", value="alternate"),),
        (Check("min", "reads", 1),),
    )
    for mode in ("bare", "disabled", "observe", "inject"):
        plan = replace(
            base,
            faults=(replace(base.faults[0], chance=10000 if mode == "inject" else 0),),
        )

        async def pair(mode=mode, plan=plan):
            if mode == "bare":
                await lookup()
                await lookup()
            elif mode == "disabled":
                await read(None)
                await read(None)
            else:
                result = await run(
                    plan, scenario, target="probe", operations={"lookup": "read"}
                )
                assert result.results[1].outcome == (
                    "Passed" if mode == "inject" else "Not Exercised"
                )

        for _ in range(1000):
            await pair()
        gc.collect()
        samples = []
        cpu = time.process_time_ns()
        start = time.perf_counter_ns()
        for _ in range(n):
            tick = time.perf_counter_ns()
            await pair()
            samples.append(time.perf_counter_ns() - tick)
        wall_ms = (time.perf_counter_ns() - start) / 1e6
        cpu_ms = (time.process_time_ns() - cpu) / 1e6
        samples.sort()
        tracemalloc.start()
        for _ in range(1000):
            await pair()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(
            json.dumps(
                {
                    "mode": mode,
                    **{
                        f"p{p}_us": samples[(n * p - 1) // 100] / 1000
                        for p in (50, 95, 99)
                    },
                    "wall_ms": wall_ms,
                    "cpu_ms": cpu_ms,
                    "peak_traced_bytes": peak,
                }
            )
        )

    # The cost per pair once a run's fixed setup (validation, provenance) is shared by 100 trials.
    for mode, chance in (("observe", 0), ("inject", 10000)):
        long = replace(
            base, trials=100, faults=(replace(base.faults[0], chance=chance),)
        )
        for _ in range(10):
            await run(long, scenario, target="probe", operations={"lookup": "read"})
        start = time.perf_counter_ns()
        for _ in range(100):
            await run(long, scenario, target="probe", operations={"lookup": "read"})
        print(
            json.dumps(
                {
                    "mode": mode,
                    "trials_per_run": 100,
                    "runs": 100,
                    "mean_us_per_pair": (time.perf_counter_ns() - start) / 1e7,
                }
            )
        )

    async def large(session):
        for _ in range(1800):
            session.mark("sample")
        await asyncio.sleep(0)
        return await scenario(session)

    async def worker():
        for _ in range(25):
            result = await run(
                base, large, target="probe", operations={"lookup": "read"}
            )
            result.assert_passed()
            assert len(result.results[1].events) == 1802

    start = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(8)))
    print(
        json.dumps(
            {
                "pairs": 200,
                "events": 200 * 3603,
                "concurrency": 8,
                "elapsed_s": time.perf_counter() - start,
            }
        )
    )


if __name__ == "__main__":
    asyncio.run(main(10000))

"""Write or read the largest record a run can produce, and print what it cost as JSON.

  python benchmarks/large.py write DIR     run, then write the record and its report
  python benchmarks/large.py write-v3 DIR  the same for the densest v3 record
  python benchmarks/large.py read RECORD   read a record back

conformance/limits.py runs both with each SDK (dotnet/Bench large is the .NET
counterpart). Run from the checkout with the Python distribution installed.
"""

import asyncio
import json
import sys
import time
from contextvars import ContextVar
from pathlib import Path

from perturb import Check, Experiment, Fact, Fault, Injected, Receipt, Session, run
from perturb.model import V3
from perturb.reporting import RECORD_LIMIT, V1_RECORD_LIMIT, read_record, report
from soak import peak_resident

# Every label at its 64-character limit, 100 trials, 256 metrics per arm, and each
# trace within one event of the 2,048-event cap. A call needs room for its own events,
# so the arm reads first and marks afterwards.
LONG = 64
PLAN = Experiment(
    "l" * LONG,
    "t" * LONG,
    "The largest record stays readable.",
    (Fault("lookup", "replace", value="v" * LONG),),
    (Check("min", "reads", 1),),
    trials=100,
)
METRICS = {f"metric{i:03d}".ljust(LONG, "x"): 1_000_000 for i in range(255)}
# The most host provenance a record can hold, made of the characters the readers'
# structure check counts.
MANIFEST = {f"host{i:02d}": "{[,"[i % 3] * 128 for i in range(32)}


async def lookup() -> str:
    return "primary"


async def scenario(session: Session) -> dict[str, int]:
    value = await session.read("lookup", lookup, agent="a" * LONG)
    for _ in range(2046):
        session.mark("m" * LONG, agent="a" * LONG)
    return {**METRICS, "reads": int(value in ("primary", "v" * LONG))}


# v3 adds call, stop and exposure to injections, so its densest record
# injects on almost every event: sixteen rules on one write, fifteen custom kinds
# whose handlers continue, then a response_loss after each commit. The workload
# reports every custom effect as ineffective, the longest exposure, so each
# treatment is Not Exercised with all fifteen rules unexposed. Each arm also
# reports the most facts an arm can hold, 64, every slot at its maximum, and 31
# fact checks decide over them (ADR 0026). It declares a domain, so every event
# records the arm's virtual time, and the arm first waits until the clock has
# eight digits (ADR 0030).
KINDS = tuple(f"kind{i:02d}".ljust(LONG, "k") for i in range(15))
POST = "p" * LONG
ROLE = "f" * LONG
LATE = 86_399_999
FACT = Fact(
    ROLE, subject=255, value=1_000_000, revision=255, actor=255, unit=255, source=255
)
PLAN_V3 = Experiment.parse(
    {
        "apiVersion": V3,
        "sampling": "scripted",
        "name": "l" * LONG,
        "target": "t" * LONG,
        "hypothesis": "The largest record stays readable.",
        "trials": 100,
        "seed": 0,
        "max_calls": 256,
        "faults": [
            {"operation": POST, "kind": kind, "limit": 256}
            for kind in (*KINDS, "response_loss")
        ],
        "checks": [
            {"kind": "min", "metric": "reads", "limit": 1},
            *({"kind": "count", "role": ROLE, "max": 64} for _ in range(31)),
        ],
        "facts": [
            {
                "role": ROLE,
                **dict.fromkeys(
                    ("subject", "revision", "actor", "unit", "source"), [255, 255]
                ),
                "value": [1_000_000, 1_000_000],
            }
        ],
        "domains": {"d" * LONG: [POST]},
    },
    custom=frozenset(KINDS),
)


_PENDING: ContextVar[list[tuple[int, int]]] = ContextVar("large_pending")


async def proceed(context) -> str:
    _PENDING.get().append((context.attempt, context.rule))
    return "continue"


async def posting() -> Receipt[int]:
    return Receipt(1, True)


async def scenario_v3(session: Session) -> dict[str, int]:
    # A treatment write records 18 events, a control write 2: 113 writes stay
    # under the 2,028-event threshold at which the engine stops admitting calls.
    pending: list[tuple[int, int]] = []
    _PENDING.set(pending)
    await session.clock.sleep(LATE)
    for _ in range(113):
        try:
            await session.write(POST, posting, agent="a" * LONG)
        except Injected:
            pass
        for attempt, rule in pending:
            session.expose(attempt, rule, False)
        pending.clear()
    for _ in range(2048 - 113 * (18 if session.treatment else 2)):
        session.mark("m" * LONG, agent="a" * LONG)
    for _ in range(64):
        session.observe(FACT)
    return {**METRICS, "reads": 1}


def write(directory: Path, dense: bool = False) -> dict[str, object]:
    start = time.perf_counter()
    result = asyncio.run(
        run(
            PLAN_V3 if dense else PLAN,
            scenario_v3 if dense else scenario,
            target=PLAN.target,
            operations={POST: "write"} if dense else {"lookup": "read"},
            interventions=dict.fromkeys(KINDS, proceed) if dense else None,
            variant="w" * LONG,
            manifest=MANIFEST,
        )
    )
    ran = time.perf_counter() - start
    if dense:
        unexposed = tuple(f"unexposed-{n}" for n in range(1, len(KINDS) + 1))
        expected = {
            "control": ("Passed", ()),
            "treatment": ("Not Exercised", unexposed),
        }
        assert all(
            (row.outcome, row.issues) == expected[row.arm] for row in result.results
        ), "the densest record's arms did not end as designed"
    else:
        result.assert_passed()
    start = time.perf_counter()
    report(result, directory)
    return {
        "run_s": ran,
        "report_s": time.perf_counter() - start,
        "events": sum(len(row.events) for row in result.results),
        "record_bytes": (directory / "run.json").stat().st_size,
        "report_bytes": (directory / "report.html").stat().st_size,
    }


def read(record: Path) -> dict[str, object]:
    start = time.perf_counter()
    result = read_record(record)
    return {
        "read_s": time.perf_counter() - start,
        "events": sum(len(row.events) for row in result.results),
    }


def main() -> None:
    mode, path = sys.argv[1], Path(sys.argv[2])
    cost = read(path) if mode == "read" else write(path, mode == "write-v3")
    print(
        json.dumps(
            {
                "sdk": "python",
                **cost,
                "limit_bytes": V1_RECORD_LIMIT if mode == "write" else RECORD_LIMIT,
                "peak_resident_bytes": peak_resident(),
            }
        )
    )


if __name__ == "__main__":
    main()

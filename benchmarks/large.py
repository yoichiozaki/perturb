"""Write or read the largest record a run can produce, and print what it cost as JSON.

  python benchmarks/large.py write DIR     run, then write the record and its report
  python benchmarks/large.py read RECORD   read a record back

conformance/limits.py runs both with each SDK (dotnet/Bench large is the .NET
counterpart). Run from the checkout with the Python distribution installed.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

from perturb import Check, Experiment, Fault, Session, run
from perturb.reporting import RECORD_LIMIT, read_record, report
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


def write(directory: Path) -> dict[str, object]:
    start = time.perf_counter()
    result = asyncio.run(
        run(
            PLAN,
            scenario,
            target=PLAN.target,
            operations={"lookup": "read"},
            variant="w" * LONG,
            manifest=MANIFEST,
        )
    )
    ran = time.perf_counter() - start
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
    cost = write(path) if mode == "write" else read(path)
    print(
        json.dumps(
            {
                "sdk": "python",
                **cost,
                "limit_bytes": RECORD_LIMIT,
                "peak_resident_bytes": peak_resident(),
            }
        )
    )


if __name__ == "__main__":
    main()

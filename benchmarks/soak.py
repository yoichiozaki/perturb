"""Run the built-in simulations in one long-lived process and sample its memory,
latency and leftover work once per window, as JSON lines on stdout.

Run from the checkout with the Python distribution installed. conformance/soak.py
starts this and the .NET counterpart (dotnet/Bench soak) and applies the budgets.
"""

import argparse
import asyncio
import gc
import json
import platform
import shutil
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

from perturb import Experiment, run
from perturb.reporting import read_record, report
from perturb.scenarios import builtin

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _Counters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            *(
                (name, ctypes.c_size_t)
                for name in (
                    "PeakWorkingSetSize",
                    "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage",
                    "PagefileUsage",
                    "PeakPagefileUsage",
                )
            ),
        ]

    # Declared once: ctypes caches every pointer type it creates, so a structure
    # declared per call would leak.
    _memory_info = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    _memory_info.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_Counters),
        wintypes.DWORD,
    ]
    _current_process = ctypes.WinDLL("kernel32").GetCurrentProcess
    _current_process.restype = wintypes.HANDLE


def peak_resident() -> int:
    """The process's peak resident set size in bytes."""
    if sys.platform == "win32":
        counters = _Counters()
        counters.cb = ctypes.sizeof(counters)
        if not _memory_info(_current_process(), ctypes.byref(counters), counters.cb):
            raise OSError("GetProcessMemoryInfo failed")
        return int(counters.PeakWorkingSetSize)
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports kilobytes, macOS bytes.
    return peak if sys.platform == "darwin" else peak * 1024


async def soak(plans: list[Experiment], seconds: float, window: float) -> None:
    expected: dict[tuple[str, str], dict] = {}
    out = Path(tempfile.mkdtemp(prefix="perturb-soak-"))
    try:
        start = time.monotonic()
        deadline = start + seconds
        boundary = start + window
        samples: list[float] = []
        runs = number = iterations = 0
        cpu = time.process_time()
        while True:
            tick = time.perf_counter()
            records = {}
            for plan in plans:
                for variant in ("broken", "fixed"):
                    scenario, operations = builtin(plan.target, variant)
                    result = await run(
                        plan,
                        scenario,
                        target=plan.target,
                        operations=operations,
                        variant=variant,
                    )
                    document = result.document()
                    # The manifest holds provenance, not evidence.
                    del document["manifest"]
                    if expected.setdefault((plan.name, variant), document) != document:
                        raise SystemExit(
                            f"{plan.name} {variant} changed after {iterations} iterations"
                        )
                    records[variant] = result
                    runs += 1
                if plan is plans[iterations % len(plans)]:
                    # The report path: compare, write every output, read the record back.
                    report(records["fixed"], out, records["broken"])
                    written = records["fixed"].document()
                    if read_record(out / "run.json").document() != written:
                        raise SystemExit("A written record read back differently")
            samples.append(time.perf_counter() - tick)
            iterations += 1
            now = time.monotonic()
            if now < boundary and now < deadline:
                continue
            # Timer waits dominate the wall time; processor time shows the work.
            cpu_ms = (time.process_time() - cpu) * 1000 / len(samples)
            gc.collect()
            ordered = sorted(samples)
            number += 1
            print(
                json.dumps(
                    {
                        "runtime": f"Python {platform.python_version()}",
                        "window": number,
                        "elapsed_s": round(now - start, 3),
                        "iterations": len(samples),
                        "runs": runs,
                        "p50_ms": statistics.median(ordered) * 1000,
                        "p99_ms": ordered[(len(ordered) * 99 - 1) // 100] * 1000,
                        "max_ms": ordered[-1] * 1000,
                        "cpu_ms": cpu_ms,
                        # Live interpreter memory blocks after a full collection.
                        "retained": sys.getallocatedblocks(),
                        "retained_unit": "blocks",
                        "objects": len(gc.get_objects()),
                        "peak_resident_bytes": peak_resident(),
                        # Work left behind by finished runs: tasks other than this one.
                        "tasks": len(asyncio.all_tasks()) - 1,
                        "threads": threading.active_count(),
                    }
                ),
                flush=True,
            )
            samples.clear()
            runs = 0
            if now >= deadline:
                return
            boundary = now + window
            cpu = time.process_time()
    finally:
        shutil.rmtree(out, ignore_errors=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=40)
    parser.add_argument("--window", type=float, default=5)
    args = parser.parse_args()
    if not 0 < args.window <= args.seconds:
        parser.error("need 0 < window <= seconds")
    plans = [Experiment.load(p) for p in sorted(Path("experiments").glob("*.json"))]
    asyncio.run(soak(plans, args.seconds, args.window))


if __name__ == "__main__":
    main()

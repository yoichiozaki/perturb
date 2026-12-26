"""Soak both SDKs in long-lived processes and hold them to memory, latency and
leak budgets.

Usage: python conformance/soak.py [--seconds 40] [--window 5] [--out artifacts/soak]

Each runtime runs every definition in experiments in both variants, compares every
record with the first one of its kind, and writes and reads back one report per
iteration; it samples itself once per window (benchmarks/soak.py and dotnet/Bench
soak, run side by side). The first window is warm-up. The budgets compare the first
and last thirds of the remaining windows, so they hold for any duration, and a
longer run detects a slower leak. Needs the Release build of dotnet/Bench. Run
hours-long soaks on a quiet machine, for example --seconds 7200 --window 60, with
their own --out, so that the short soak of scripts/qualify.py does not overwrite
their windows.
"""

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path

HARNESSES = {
    "python": [
        sys.executable,
        "benchmarks/soak.py",
        "--seconds",
        "{s}",
        "--window",
        "{w}",
    ],
    "dotnet": [
        "dotnet",
        "dotnet/Bench/bin/Release/net10.0/Bench.dll",
        "soak",
        "{s}",
        "{w}",
    ],
}
# Growth of retained memory allowed between the first and last thirds, after a full
# collection: Python counts interpreter memory blocks, .NET managed heap bytes.
# Caches that fill once, such as those of the first reports, stay far below it.
RETAINED = {"python": 20_000, "dotnet": 4 * 1024 * 1024}
RESIDENT = 64 * 1024 * 1024
# The last third may be this much slower than the first, by median processor time
# and by median wall time per iteration. Single windows of processor time vary by
# about a quarter on a busy workstation.
SLOWER = 2.0


def judge(name, windows):
    if len(windows) < 4:
        return ["fewer than 4 windows; raise --seconds or lower --window"], {}
    steady = windows[1:]
    third = max(1, len(steady) // 3)
    early, late = steady[:third], steady[-third:]

    def growth(key):
        return min(w[key] for w in late) - max(w[key] for w in early)

    def ratio(key):
        before = statistics.median(w[key] for w in early)
        return statistics.median(w[key] for w in late) / before if before else 1.0

    def available(key):
        return all(w.get(key, -1) > 0 for w in (*early, *late))

    not_measured = []
    resident_growth = (
        (
            max(w["peak_resident_bytes"] for w in late)
            - max(w["peak_resident_bytes"] for w in early)
        )
        / 2**20
        if available("peak_resident_bytes")
        else None
    )
    if resident_growth is None:
        not_measured.append("peak_resident_bytes")
    summary = {
        "windows": len(windows),
        "iterations": sum(w["iterations"] for w in windows),
        "runs": sum(w["runs"] for w in windows),
        "retained_growth": growth("retained"),
        "retained_unit": windows[-1]["retained_unit"],
        "resident_growth_mib": resident_growth,
        "cpu_ratio": ratio("cpu_ms"),
        "p50_ratio": ratio("p50_ms"),
        "p99_ms": max(w["p99_ms"] for w in late),
        "not_measured": not_measured,
    }
    problems = []
    if summary["retained_growth"] > RETAINED[name]:
        problems.append(
            f"retained memory grew by {summary['retained_growth']} "
            f"{summary['retained_unit']} (budget {RETAINED[name]})"
        )
    if resident_growth is not None and resident_growth * 2**20 > RESIDENT:
        problems.append(f"peak resident memory grew by {resident_growth:.1f} MiB")
    for key in ("cpu_ratio", "p50_ratio"):
        if summary[key] > SLOWER:
            problems.append(f"{key} {summary[key]:.2f} exceeds {SLOWER}")
    if name == "python":
        if any(w["tasks"] for w in windows):
            problems.append("finished runs left asyncio tasks behind")
        if available("threads"):
            if max(w["threads"] for w in late) > max(w["threads"] for w in early):
                problems.append("the thread count grew")
        else:
            not_measured.append("threads")
    else:
        if max(w["timers"] for w in late) > max(w["timers"] for w in early):
            problems.append("finished runs left timers behind")
        for key, slack in (("threads", 16), ("handles", 64)):
            if not available(key):
                not_measured.append(key)
                continue
            if max(w[key] for w in late) > max(w[key] for w in early) + slack:
                problems.append(f"the {key} count grew by more than {slack}")
    return problems, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=float, default=40)
    parser.add_argument("--window", type=float, default=5)
    parser.add_argument("--out", type=Path, default=Path("artifacts/soak"))
    args = parser.parse_args()
    if not 0 < args.window <= args.seconds:
        parser.error("need 0 < window <= seconds")
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = {}
    try:
        for name, command in HARNESSES.items():
            argv = [
                part.format(s=args.seconds, w=args.window) if "{" in part else part
                for part in command
            ]
            log = (out / f"{name}.jsonl").open("w", encoding="utf-8")
            errors = (out / f"{name}.err").open("w", encoding="utf-8")
            started[name] = (
                subprocess.Popen(argv, stdout=log, stderr=errors),
                log,
                errors,
            )
        failed = False
        unmeasured = {}
        for name, (process, log, errors) in started.items():
            code = process.wait(timeout=args.seconds + 300)
            log.close()
            errors.close()
            lines = (out / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
            windows = [json.loads(line) for line in lines if line.strip()]
            problems, summary = judge(name, windows)
            if code:
                error = (out / f"{name}.err").read_text(encoding="utf-8").strip()
                problems.insert(0, f"exited with {code}: {error[-2000:]}")
            if summary.get("not_measured"):
                unmeasured[name] = summary["not_measured"]
            print(name, windows[-1]["runtime"] if windows else "", json.dumps(summary))
            for problem in problems:
                print(f"  {name}: {problem}")
            failed |= bool(problems)
    finally:
        for process, log, errors in started.values():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            log.close()
            errors.close()
    if failed:
        print("Soak failed; the windows are in", out)
        return 1
    if unmeasured:
        print(
            f"Both runtimes held every measured budget for {args.seconds:g} s "
            f"(not measured on this platform: {json.dumps(unmeasured)})"
        )
    else:
        print(f"Both runtimes held every budget for {args.seconds:g} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())

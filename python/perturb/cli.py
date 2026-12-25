import argparse
import asyncio
import json
import signal
import sys
from collections.abc import Callable, Coroutine
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from typing import Any, TypeVar

from .engine import run
from .exploration import Exploration, explore
from .model import LEGACY, Experiment, Fault, decode, integer
from .reporting import (
    comparison,
    exit_code,
    explain,
    pool,
    read_record,
    report,
    report_exploration,
    report_pool,
    statistics,
)
from .scenarios import builtin

T = TypeVar("T")
EXIT = {"passed": 0, "violation": 1, "incomplete": 3}


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="perturb",
        description="Run Perturb experiments on the built-in simulations and read records.",
        epilog="Exit codes: 0 passed, 1 a check was violated, "
        "2 invalid input, 3 evidence incomplete.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="write experiments/refund.json to start from")
    helps = {
        "validate": "check definitions in a file or directory",
        "run": "run a definition against a built-in simulation",
        "replay": "verify a record and print its trace without re-running",
        "report": "write HTML, JUnit and statistics for a record",
        "compare": "compare two records of the same definition",
    }
    for command in ("validate", "run", "replay", "report", "compare"):
        child = commands.add_parser(command, help=helps[command])
        if command == "compare":
            child.add_argument("before", type=Path)
        child.add_argument("path", type=Path)
        if command == "run":
            child.add_argument(
                "--variant", choices=("fixed", "broken"), default="fixed"
            )
            child.add_argument(
                "--dry-run",
                action="store_true",
                help="validate and print the resolved injection plan without running",
            )
            child.add_argument(
                "--stop-file",
                type=Path,
                metavar="PATH",
                help="stop at the next operation once this file exists "
                "(the record ends with an Aborted arm)",
            )
            child.add_argument(
                "--manifest",
                action="append",
                default=[],
                metavar="KEY=VALUE",
                help="Provenance label such as model=gpt-5.4-nano; never a secret",
            )
            child.add_argument(
                "--seed",
                type=int,
                metavar="N",
                help="use seed N (0 to 1000000) instead of the definition's, "
                "for example to pool several runs",
            )
        if command in ("run", "report", "compare"):
            child.add_argument("--out", type=Path, default=Path("perturb-out"))
    pooling = commands.add_parser(
        "pool",
        help="pool records of one definition, optionally against a before pool",
    )
    pooling.add_argument("paths", nargs="+", type=Path, metavar="RECORD")
    pooling.add_argument(
        "--before",
        nargs="+",
        type=Path,
        metavar="RECORD",
        help="records of the earlier variant to compare the pool with",
    )
    pooling.add_argument("--out", type=Path, default=Path("perturb-pool"))
    exploring = commands.add_parser(
        "explore",
        help="search the faults a definition allows for minimal sets that violate it",
    )
    exploring.add_argument("path", type=Path)
    exploring.add_argument("--variant", choices=("fixed", "broken"), default="fixed")
    exploring.add_argument(
        "--depth",
        type=int,
        default=2,
        metavar="N",
        help="at most N faults per candidate (1 to 16)",
    )
    exploring.add_argument(
        "--budget",
        type=int,
        default=256,
        metavar="N",
        help="run at most N candidates (1 to 10000)",
    )
    exploring.add_argument("--out", type=Path, default=Path("perturb-explore"))
    args = parser.parse_args()
    try:
        if args.command == "explore":
            plan = Experiment.load(args.path)
            workload, ops = builtin(plan.target, args.variant)
            found = _cooperatively(
                lambda stop: explore(
                    plan,
                    workload,
                    target=plan.target,
                    operations=ops,
                    variant=args.variant,
                    depth=args.depth,
                    budget=args.budget,
                    stop=stop,
                )
            )
            report_exploration(found, args.out)
            for line in _findings(found):
                print(line)
            print(args.out / "explore.html")
            return EXIT[found.verdict]
        if args.command == "pool":
            after = [read_record(path) for path in args.paths]
            earlier = [read_record(path) for path in args.before or ()]
            summary = report_pool(after, args.out, earlier or None)
            if earlier:
                print("Before:", json.dumps(pool(earlier)["statistics"]))
                print("Change:", json.dumps(comparison(earlier, after)))
            print(
                after[0].name,
                after[0].variant,
                f"pool of {summary['runs']} runs",
                summary["verdict"],
                json.dumps(summary["statistics"]),
            )
            print(args.out / "pool.json")
            return EXIT[summary["verdict"]]
        if args.command == "init":
            path = Path("experiments/refund.json")
            path.parent.mkdir(exist_ok=True)
            with path.open("xb") as stream:
                stream.write(files("perturb").joinpath("refund.json").read_bytes())
            print(f"Created {path}")
            return 0
        if args.command == "validate":
            paths = (
                sorted(args.path.glob("*.json")) if args.path.is_dir() else [args.path]
            )
            if not paths:
                raise ValueError("Provide at least one experiment JSON file")
            for path in paths:
                plan = Experiment.load(path)
                _, ops = builtin(plan.target, "fixed")
                plan.validate(plan.target, ops)
                note = ""
                if decode(path.read_text(encoding="utf-8")).get("apiVersion") == LEGACY:
                    note = f" (legacy {LEGACY}; runs use the current contract)"
                print(f"Valid: {path}{note}")
            return 0
        before = None
        if args.command == "run":
            plan = Experiment.load(args.path)
            if args.seed is not None:
                plan = replace(plan, seed=integer(args.seed, 0, 1000000))
            workload, ops = builtin(plan.target, args.variant)
            if args.dry_run:
                plan.validate(plan.target, ops)
                for line in _plan(plan):
                    print(line)
                return 0
            result = _cooperatively(
                lambda stop: run(
                    plan,
                    workload,
                    target=plan.target,
                    operations=ops,
                    variant=args.variant,
                    stop=stop,
                    manifest=dict(_pair(item) for item in args.manifest),
                ),
                args.stop_file,
            )
        else:
            result = read_record(args.path)
            if args.command == "replay":
                for row in result.results:
                    print(row.trial, row.arm, row.outcome, *row.issues)
                    for e in row.events:
                        print(e.seq, e.agent, e.kind, e.name, e.rule)
                return exit_code(result)
            if args.command == "compare":
                before = read_record(args.before)
                change = comparison(before, result)
                print("Before:", json.dumps(statistics(before)))
                print("Change:", json.dumps(change))
        report(result, args.out, before)
        print(
            result.name,
            result.variant,
            "Passed" if result.passed else "Not passed",
            json.dumps(statistics(result)),
        )
        for row in result.results:
            if row.outcome != "Passed":
                print(" ", explain(row, result.design))
        print(args.out / "report.html")
        return exit_code(result)
    except (OSError, ValueError) as exc:
        print(f"perturb: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("perturb: cancelled; no record written", file=sys.stderr)
        return 3


def _cooperatively(
    work: Callable[[Callable[[], bool]], Coroutine[Any, Any, T]],
    stop_file: Path | None = None,
) -> T:
    """Run ``work`` with a stop predicate: the first Ctrl+C stops cooperatively
    and keeps the evidence; the second exits."""
    stopping = False

    def interrupt(signum: int, frame: object) -> None:
        nonlocal stopping
        stopping = True
        signal.signal(signal.SIGINT, signal.default_int_handler)
        print("perturb: stopping at the next operation", file=sys.stderr)

    def stop() -> bool:
        return stopping or bool(stop_file and stop_file.exists())

    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        return asyncio.run(work(stop))
    finally:
        signal.signal(signal.SIGINT, previous)


def _findings(found: Exploration) -> list[str]:
    """The exploration in a few lines: its verdict, then each finding's faults."""
    head = f"{found.design.name} {found.variant}"
    if found.control != "passed":
        return [f"{head} control {found.control}: the control must pass to explore"]
    count = len(found.candidates)
    numbers = [n for n, c in enumerate(found.candidates, 1) if c.verdict == "violation"]
    lines = [
        f"{head} explored {count} candidate{'s' * (count != 1)} of up to "
        f"{found.depth} fault{'s' * (found.depth != 1)}: {found.verdict}, "
        f"{len(numbers)} finding{'s' * (len(numbers) != 1)}"
        + ("" if found.complete else "; the budget or a stop ended the search")
    ]
    for n, number in enumerate(numbers, 1):
        c = found.candidates[number - 1]
        faults = " then ".join(_fault(f) for f in c.faults)
        lines.append(f"  finding-{n}.json: {faults}: {' '.join(c.issues)}")
    return lines


def _fault(f: Fault) -> str:
    effect = f" {f.ms} ms" if f.ms else f" {f.value}" if f.value else ""
    return f"{f.kind}{effect} on {f.operation} #{f.invocation} by {f.agent}"


def _plan(plan: Experiment) -> list[str]:
    """The resolved design, for a reviewer to approve before anything runs."""
    lines = [
        f"Dry run: {plan.name} on {plan.target}: {plan.trials} control/treatment "
        f"pairs, seed {plan.seed}, at most {plan.max_calls} calls and "
        f"{plan.deadline_ms} ms per arm"
    ]
    for n, f in enumerate(plan.faults, 1):
        where = f.operation + (f" by {f.agent}" if f.agent else "")
        when = [
            f"invocation {f.invocation}" if f.invocation else "every invocation",
            f"calls {f.start}..{f.end}",
            f"at most {f.limit}",
            f"chance {f.chance / 100:g}%",
        ]
        if f.after:
            when.append(f"after mark {f.after}")
        effect = f"{f.ms} ms" if f.ms else f"value {f.value}" if f.value else ""
        lines.append(
            f"  fault {n}: {f.kind} {effect} on {where}; {', '.join(when)}".replace(
                "  on", " on"
            )
        )
    for n, c in enumerate(plan.checks, 1):
        detail = {k: v for k, v in vars(c).items() if v is not None and k != "kind"}
        lines.append(f"  check {n}: {c.kind} {json.dumps(detail)}")
    return lines


def _pair(item: str) -> tuple[str, str]:
    key, sep, value = item.partition("=")
    if not sep:
        raise ValueError("Use --manifest KEY=VALUE")
    return key, value


if __name__ == "__main__":
    sys.exit(main())

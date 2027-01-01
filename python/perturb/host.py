"""Run an attached agent's harness from the team's own command line (ADR 0057).

The team's program passes its harness; nothing is loaded dynamically (ADR 0003)::

    # perturb_host.py, in the team's repository
    from perturb.host import main
    from tests.support import support            # variant -> Harness
    raise SystemExit(main(support, variants=("main",)))

``capabilities`` prints what the harness can fault. ``explore`` searches every
case, or the ``--case`` ones, and writes one folder per case. ``accept`` writes
a complete search as the baseline. ``gate`` searches again, compares each case
with the baseline and exits by the comparison: 1 on a new finding. ``reproduce``
runs a finding again with its case's prompt. The grammar is the command line's
(ADR 0046), and so are the exit codes: 0 passed, 1 violation, 2 invalid input,
3 incomplete.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .cli import EXIT, _cooperatively, _Once, _pair, _Parser, _stop_path, _strict_int
from .harness import Harness, _worst
from .model import check_manifest, label
from .reporting import (
    SearchComparison,
    claim,
    read_exploration,
    report_search_comparison,
    search_lines,
)

PROG = "perturb-host"
# How many candidates a progress line reports at a time.
PROGRESS = 10
# The most a finding's definition holds, as the command line reads one.
_DEFINITION_LIMIT = 65536
_EVIDENCE = ("run.json", "pool.json", "explore.json", "campaign.json")
_FINDING = re.compile(r"(.+)-finding-[0-9]+")


def main(
    factory: Callable[[str], Harness[Any, Any]],
    *,
    variants: Sequence[str],
    args: Sequence[str] | None = None,
) -> int:
    """Read ``args`` (``sys.argv[1:]`` by default), build the harness of the
    chosen ``--variant`` with ``factory`` and run the command; returns the exit
    code. ``variants`` are labels, the first the default."""
    chosen = list(variants)
    if isinstance(variants, str) or not chosen:
        raise ValueError("Give the host's variants, such as ('main',)")
    for variant in chosen:
        label(variant)
    if len(set(chosen)) != len(chosen):
        raise ValueError("A variant is named twice")
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
    parser = _parser(chosen)
    try:
        parsed = parser.parse_args(None if args is None else list(args))
    except SystemExit as stopped:
        # Help exits 0 and a usage error 2, as argparse decides.
        return stopped.code if isinstance(stopped.code, int) else 2
    try:
        harness = factory(parsed.variant)
        if not isinstance(harness, Harness):
            raise ValueError("The factory must return a harness from perturb.attach")
        if parsed.command == "capabilities":
            print(_cooperatively(lambda stop: harness.capabilities()))
            return 0
        if not harness.cases:
            raise ValueError(
                "The harness states no case; state one with case(name, prompt)"
            )
        if parsed.command == "reproduce":
            return _reproduce(harness, parsed)
        return _search(harness, parsed)
    except (OSError, ValueError) as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(f"{PROG}: cancelled; no record written", file=sys.stderr)
        return 3


def _parser(variants: list[str]) -> argparse.ArgumentParser:
    parser = _Parser(
        prog=PROG,
        allow_abbrev=False,
        description="Explore, accept, gate and reproduce the cases of an attached "
        "agent's harness.",
        epilog="Exit codes: 0 passed, 1 a rule was violated or the gate found a new "
        "finding, 2 invalid input, 3 evidence incomplete.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    helps = {
        "capabilities": "print the tools and the faults that can reach them",
        "explore": "search every case, or the --case ones, and write one folder each",
        "accept": "search and write the complete search as the baseline",
        "gate": "search, compare each case with the baseline, exit 1 on a new finding",
        "reproduce": "run a finding's definition again with its case's prompt",
    }
    for name, text in helps.items():
        child = commands.add_parser(name, allow_abbrev=False, help=text)
        if name == "reproduce":
            child.add_argument("path", type=Path)
        child.add_argument(
            "--variant", action=_Once, choices=variants, default=variants[0]
        )
        if name in ("explore", "accept", "gate"):
            child.add_argument(
                "--case",
                action="append",
                default=[],
                metavar="NAME",
                help="search only this case (repeatable)",
            )
            child.add_argument(
                "--depth",
                action=_Once,
                type=_strict_int,
                default=2,
                metavar="N",
                help="at most N faults per candidate (1 to 16)",
            )
            child.add_argument(
                "--budget",
                action=_Once,
                type=_strict_int,
                default=256,
                metavar="N",
                help="run at most N candidates per case (1 to 10000)",
            )
            child.add_argument(
                "--work",
                action=_Once,
                type=_strict_int,
                metavar="N",
                help="examine at most N proposals per case (1 to 1000000)",
            )
            child.add_argument(
                "--parallel",
                action=_Once,
                type=_strict_int,
                default=1,
                metavar="N",
                help="run proposals concurrently (1 to 64), committing in proposal order",
            )
            # A gate judges arms of the current agent, which a saved search
            # cannot prove, so it takes no --resume.
            if name != "gate":
                child.add_argument(
                    "--resume",
                    action=_Once,
                    type=Path,
                    metavar="PATH",
                    help="continue a reader-verified explore.json",
                )
            child.add_argument(
                "--minutes",
                action=_Once,
                type=_strict_int,
                metavar="M",
                help="stop the search after M minutes (1 to 1440); it ends incomplete",
            )
            child.add_argument(
                "--stop-file",
                action=_Once,
                type=_stop_path,
                metavar="PATH",
                help="stop at the next operation once this file exists",
            )
            child.add_argument(
                "--manifest",
                action="append",
                default=[],
                metavar="KEY=VALUE",
                help="Provenance label such as model=gpt-5.4-nano; never a secret",
            )
        if name in ("accept", "gate"):
            child.add_argument(
                "--baseline", action=_Once, type=Path, required=True, metavar="DIR"
            )
        if name in ("explore", "gate", "reproduce"):
            default = {
                "explore": "perturb-explore",
                "gate": "perturb-gate",
                "reproduce": "perturb-out",
            }[name]
            child.add_argument("--out", action=_Once, type=Path, default=Path(default))
    return parser


def _search(harness: Harness[Any, Any], args: argparse.Namespace) -> int:
    manifest = check_manifest(dict(_pair(item) for item in args.manifest))
    cases = list(dict.fromkeys(args.case)) or list(harness.cases)
    for name in cases:
        if name not in harness.cases:
            raise ValueError(
                f"The harness states no case {name!r}; its cases are "
                f"{', '.join(harness.cases)}"
            )
    resume = None if args.command == "gate" else args.resume
    if resume is not None and len(cases) != 1:
        raise ValueError(
            "Resume needs exactly one selected case; pass one --case with --resume"
        )
    if args.minutes is not None and not 1 <= args.minutes <= 1440:
        raise ValueError("--minutes must be from 1 to 1440")
    baselines: dict[str, Any] = {}
    if args.command in ("accept", "gate"):
        _check_baseline(harness, args.baseline)
    if args.command == "gate":
        for name in cases:
            path = args.baseline / name / "explore.json"
            if not path.is_file():
                raise ValueError(
                    f"The baseline {args.baseline} has no search of case {name!r}; "
                    "run accept first"
                )
            baselines[name] = read_exploration(path)
        for name in cases:
            claim(args.out / "search" / name, "exploration")
            claim(args.out / "changes" / name, "comparison")
    elif args.command == "explore":
        for name in cases:
            claim(args.out / name, "exploration")
    started = time.monotonic()

    def progress(case: str, ran: int) -> None:
        if ran % PROGRESS:
            return
        left = ""
        if args.minutes is not None:
            remaining = max(0.0, args.minutes - (time.monotonic() - started) / 60)
            left = f", {remaining:.1f} minutes left"
        print(f"{PROG}: {case}: {ran} candidates{left}", file=sys.stderr, flush=True)

    found = _cooperatively(
        lambda stop: harness.explore(
            budget=args.budget,
            work=args.work,
            depth=args.depth,
            parallel=args.parallel,
            resume=resume,
            variant=args.variant,
            cases=cases,
            stop=stop,
            minutes=args.minutes,
            manifest=manifest,
            progress=progress,
        ),
        args.stop_file,
    )
    if args.command == "explore":
        found.write(args.out)
        print(found.summary())
        print(args.out)
        return EXIT[found.verdict]
    if args.command == "accept":
        if not found.complete:
            print(found.summary())
            print(
                f"Not accepted: the search is not complete, so nothing was written "
                f"to {args.baseline}."
            )
            # A control that failed is a violation; anything else left it short.
            return EXIT["violation" if found.control == "violation" else "incomplete"]
        found.write(args.baseline)
        print(found.summary())
        print(f"Accepted: {args.baseline}")
        return 0
    found.write(args.out / "search")
    changes: list[SearchComparison] = []
    lines: list[str] = []
    for name in cases:
        after = found.cases[name].exploration
        assert after is not None
        change = report_search_comparison(
            baselines[name], after, args.out / "changes" / name
        )
        changes.append(change)
        lines += search_lines(change)
    verdict = _worst(c["verdict"] for c in changes)
    for line in lines:
        print(line)
    print(args.out / "changes")
    _publish_summary(harness.name, args.variant, verdict, lines)
    return EXIT[verdict]


def _check_baseline(harness: Harness[Any, Any], baseline: Path) -> None:
    """A baseline holds one folder per case and no evidence of its own; a
    folder of a case the harness no longer states is refused, not ignored."""
    for evidence in _EVIDENCE:
        if (baseline / evidence).exists():
            raise ValueError(
                f"{baseline} holds {evidence}; a baseline holds one folder per case"
            )
    if not baseline.is_dir():
        return
    for folder in sorted(baseline.iterdir(), key=lambda p: p.name):
        if (folder / "explore.json").is_file() and folder.name not in harness.cases:
            raise ValueError(
                f"The baseline holds case {folder.name!r}, which the harness does "
                "not state; remove its folder"
            )


def _publish_summary(name: str, variant: str, verdict: str, lines: list[str]) -> None:
    """Add the gate's lines to the job summary of a GitHub Actions step."""
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    text = "\n".join(
        [
            f"## Perturb gate: {name} {variant}: {verdict}",
            "",
            "```text",
            *lines,
            "```",
            "",
        ]
    )
    with open(target, "a", encoding="utf-8", newline="\n") as stream:
        stream.write(text + "\n")


def _reproduce(harness: Harness[Any, Any], args: argparse.Namespace) -> int:
    with args.path.open("rb") as stream:
        data = stream.read(_DEFINITION_LIMIT + 1)
    if len(data) > _DEFINITION_LIMIT:
        raise ValueError(f"{args.path} exceeds {_DEFINITION_LIMIT // 1024} KiB")
    try:
        name = json.loads(data.decode("utf-8")).get("name")
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
        name = None
    # A finding is named after its case: refund-finding-1 reproduces refund.
    if isinstance(name, str) and name not in harness.cases:
        found = _FINDING.fullmatch(name)
        name = found.group(1) if found else None
    if not isinstance(name, str) or name not in harness.cases:
        raise ValueError(
            f"{args.path} names no case of this harness; its cases are "
            f"{', '.join(harness.cases)}"
        )
    claim(args.out, "report")
    result = _cooperatively(
        lambda stop: harness.reproduce(
            args.path, harness.cases[name], variant=args.variant
        )
    )
    result.write(args.out)
    print(result.summary())
    print(args.out)
    return EXIT[result.verdict]


__all__ = ["PROG", "main"]

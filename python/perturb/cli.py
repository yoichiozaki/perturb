import argparse
import asyncio
import html
import io
import json
import os
import re
import signal
import sys
from collections.abc import Callable, Coroutine
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from typing import Any, TypeVar

from ._campaign import compare_campaign, plan_campaign, verify_campaign
from .api import explore
from .engine import (
    Intervention,
    _assurance,
    _assurance_text,
    _required,
    phase_of,
    run,
)
from .exploration import Exploration, _exact
from .migration import TARGET, migrate
from .model import (
    LEGACY,
    SDK_VERSION,
    SLOTS,
    VERSION,
    Experiment,
    Fault,
    _read_definition,
    check_manifest,
    decode,
    integer,
)
from .obligations import KINDS
from .reporting import (
    MAX_POOL,
    _is_semantic,
    _publish,
    _replace_file,
    _trigger,
    claim,
    comparison,
    distill,
    exit_code,
    explain,
    pool,
    read_exploration,
    read_record,
    report,
    report_exploration,
    report_pool,
    report_search_comparison,
    search_lines,
    statistics,
)
from .scenarios import builtin, kinds
from .semantic_search import SemanticSearch, explore_semantic
from .semantics import LIMIT, SemanticPlan, SemanticRun, _profile, run_semantic

T = TypeVar("T")
EXIT = {"passed": 0, "violation": 1, "incomplete": 3}
_INT = re.compile(r"\A-?[0-9]+\Z")
# The toy agents perturb init --agent writes, one per framework (ADR 0057).
SCAFFOLDS = ("plain", "agent-framework", "openai-agents", "langgraph")
_SCAFFOLD_FILES = ("toy_agent.py", "perturb_host.py")


def _scaffold(agent: str) -> int:
    """Write a toy agent on ``agent``'s framework and the host that explores,
    accepts, gates and reproduces it, refusing before writing either if one
    exists."""
    source = files("perturb").joinpath("scaffold")
    outputs = {
        "toy_agent.py": source.joinpath(f"{agent}.py.tmpl").read_bytes(),
        "perturb_host.py": source.joinpath("perturb_host.py.tmpl").read_bytes(),
    }
    for name in _SCAFFOLD_FILES:
        if Path(name).exists():
            raise ValueError(f"{name} exists; run init --agent in another folder")
    for name in _SCAFFOLD_FILES:
        with Path(name).open("xb") as stream:
            stream.write(outputs[name])
        print(f"Created {name}")
    print("Next: python perturb_host.py explore")
    return 0


def _definition(path: Path) -> tuple[Experiment, dict[str, Intervention]]:
    """A definition of a built-in target, read with the custom kinds its host
    registers, and those kinds' handlers."""
    raw = _read_definition(path)
    target = raw.get("target")
    hosted = kinds(target) if isinstance(target, str) else {}
    return Experiment.parse(raw, custom=frozenset(hosted)), hosted


def _migrate(path: Path, check: bool, out: Path | None) -> int:
    """perturb migrate (ADR 0083). Every definition is read and migrated before
    anything is written, so an invalid one leaves every file as it was."""
    if check and out is not None:
        raise ValueError("--check writes nothing; leave out --out")
    folder = path.is_dir()
    # Ordinal order of the names, as validate reads a folder.
    paths = (
        sorted((p for p in path.glob("*.json") if p.is_file()), key=lambda p: p.name)
        if folder
        else [path]
    )
    if not paths:
        raise ValueError("Provide at least one experiment JSON file")
    migrations = []
    for source in paths:
        with source.open("rb") as stream:
            data = stream.read(65537)
        try:
            found = migrate(data)
            migrations.append((source, found, found.text()))
        except ValueError as exc:
            raise ValueError(f"{source}: {exc}") from None
    outdated = False
    for source, found, text in migrations:
        outdated = outdated or not found.current
        if check:
            print(
                f"Current: {source}"
                if found.current
                else f"Outdated: {source} ({found.source})"
            )
        elif out is None and found.current:
            print(f"Current: {source}")
        else:
            target = (
                source
                if out is None
                else out / source.name
                if folder or out.is_dir()
                else out
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
            try:
                temporary.write_text(text, encoding="utf-8")
                _replace_file(temporary, target)
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
            head = (
                f"Current: {source}, copied"
                if found.current
                else f"Migrated: {source} ({found.source})"
            )
            print(head if out is None else f"{head} to {target}")
        for change in found.changes:
            print(f"  {change}")
    return int(check and outdated)


def _strict_int(text: str) -> int:
    if not _INT.match(text):
        raise argparse.ArgumentTypeError(f"invalid integer: {text!r}")
    return int(text)


def _stop_path(text: str) -> Path:
    # Path("") is the current folder, which always exists, so an empty
    # argument would stop the run before its first operation; Windows drops
    # trailing spaces, so a path of white space names the current folder too.
    if not text.strip(" \t\n\v\f\r"):
        raise argparse.ArgumentTypeError("an empty path names no file")
    return Path(text)


class _Once(argparse.Action):
    """Reject repeated single-value options, matching the .NET CLI."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        seen = getattr(namespace, "_seen_options", None)
        if seen is None:
            seen = set()
            namespace._seen_options = seen
        if self.dest in seen:
            parser.error(
                f"option {option_string or self.dest} specified more than once"
            )
        seen.add(self.dest)
        setattr(namespace, self.dest, values)


class _OnceTrue(argparse.Action):
    def __init__(self, option_strings: list[str], dest: str, **kwargs: Any) -> None:
        super().__init__(option_strings, dest, nargs=0, default=False, **kwargs)

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        seen = getattr(namespace, "_seen_options", None)
        if seen is None:
            seen = set()
            namespace._seen_options = seen
        if self.dest in seen:
            parser.error(
                f"option {option_string or self.dest} specified more than once"
            )
        seen.add(self.dest)
        setattr(namespace, self.dest, True)


class _Parser(argparse.ArgumentParser):
    """argparse's parser with the messages the .NET and TypeScript command lines
    print, on every Python minor the package supports (ADR 0049): Python 3.14
    added color and 3.15 suggestions, and minors quote the choices differently."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if sys.version_info >= (3, 14):
            kwargs.update(color=False, suggest_on_error=False)
        super().__init__(*args, **kwargs)

    def _check_value(self, action: argparse.Action, value: Any) -> None:
        if action.choices is not None and value not in action.choices:
            choices = ", ".join(map(str, action.choices))
            raise argparse.ArgumentError(
                action, f"invalid choice: '{value}' (choose from {choices})"
            )


def main() -> int:
    # Text written to a pipe or a file is UTF-8 on every system, as the .NET and
    # TypeScript command lines write it (ADR 0046); a terminal keeps its own.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
    parser = _Parser(
        prog="perturb",
        allow_abbrev=False,
        description="Run Perturb experiments on the built-in simulations and read records.",
        epilog="Exit codes: 0 passed, 1 a check was violated, "
        "2 invalid input, 3 evidence incomplete.",
    )
    parser.add_argument("--version", action="version", version=f"perturb {SDK_VERSION}")
    commands = parser.add_subparsers(dest="command", required=True)
    semantic = commands.add_parser(
        "semantic", allow_abbrev=False, help="run or verify bounded v2 evidence"
    )
    actions = semantic.add_subparsers(dest="action", required=True)
    for action in ("run", "explore", "verify", "verify-search"):
        sub = actions.add_parser(action, allow_abbrev=False)
        sub.add_argument("path", type=Path)
        if action in ("run", "explore"):
            sub.add_argument(
                "--variant", choices=("broken", "fixed"), action=_Once, default="fixed"
            )
            sub.add_argument(
                "--out", type=Path, action=_Once, default=Path("perturb-out")
            )
            sub.add_argument("--stop-file", type=_stop_path, action=_Once)
        if action == "explore":
            sub.add_argument("--budget", type=_strict_int, action=_Once, default=2)
    initializing = commands.add_parser(
        "init",
        allow_abbrev=False,
        help="write experiments/refund.json to start from, or with --agent a toy "
        "agent and its host",
    )
    initializing.add_argument(
        "--agent",
        action=_Once,
        choices=SCAFFOLDS,
        help="write toy_agent.py on this framework and perturb_host.py (ADR 0057)",
    )
    helps = {
        "validate": "check definitions in a file or directory",
        "run": "run a definition against a built-in simulation",
        "replay": "verify a record and print its trace without re-running",
        "report": "write HTML, JUnit and statistics for a record",
        "compare": "compare two records of the same definition",
    }
    for command in ("validate", "run", "replay", "report", "compare"):
        child = commands.add_parser(command, allow_abbrev=False, help=helps[command])
        if command == "compare":
            child.add_argument("before", type=Path)
        child.add_argument("path", type=Path)
        if command == "run":
            child.add_argument(
                "--variant",
                action=_Once,
                choices=("fixed", "broken"),
                default="fixed",
            )
            child.add_argument(
                "--dry-run",
                action=_OnceTrue,
                help="validate and print the resolved injection plan without running",
            )
            child.add_argument(
                "--stop-file",
                action=_Once,
                type=_stop_path,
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
                action=_Once,
                type=_strict_int,
                metavar="N",
                help="use seed N (0 to 1000000) instead of the definition's, "
                "for example to pool several runs",
            )
        if command in ("run", "report", "compare"):
            child.add_argument(
                "--out", action=_Once, type=Path, default=Path("perturb-out")
            )
            child.add_argument(
                "--sarif",
                action=_OnceTrue,
                help="also write report.sarif, SARIF 2.1.0 located at PATH",
            )
    comparing_campaigns = commands.add_parser(
        "compare-campaign",
        allow_abbrev=False,
        help="pair campaign results by task, replicate and trial",
    )
    comparing_campaigns.add_argument("before", type=Path, metavar="BEFORE")
    comparing_campaigns.add_argument("path", type=Path, metavar="AFTER")
    comparing_campaigns.add_argument(
        "--out", action=_Once, type=Path, default=Path("perturb-campaign-comparison")
    )
    pooling = commands.add_parser(
        "pool",
        allow_abbrev=False,
        help="pool records of one definition, optionally against a before pool",
    )
    pooling.add_argument("paths", nargs="+", type=Path, metavar="RECORD")
    pooling.add_argument(
        "--before",
        action=_Once,
        nargs="+",
        type=Path,
        metavar="RECORD",
        help="records of the earlier variant to compare the pool with",
    )
    pooling.add_argument("--out", action=_Once, type=Path, default=Path("perturb-pool"))
    pooling.add_argument(
        "--bound",
        action=_Once,
        type=_strict_int,
        metavar="BP",
        help="state whether the pool rules out this failure rate, "
        "in basis points (10 to 9999); exit by that verdict",
    )
    pooling.add_argument(
        "--confidence",
        action=_Once,
        type=_strict_int,
        metavar="BP",
        help="confidence for --bound in basis points (5000 to 9999, default 9500)",
    )
    exploring = commands.add_parser(
        "explore",
        allow_abbrev=False,
        help="search the faults a definition allows for minimal sets that violate it",
    )
    exploring.add_argument("path", type=Path)
    exploring.add_argument(
        "--variant", action=_Once, choices=("fixed", "broken"), default="fixed"
    )
    exploring.add_argument(
        "--depth",
        action=_Once,
        type=_strict_int,
        default=2,
        metavar="N",
        help="at most N faults per candidate (1 to 16)",
    )
    exploring.add_argument(
        "--budget",
        action=_Once,
        type=_strict_int,
        default=256,
        metavar="N",
        help="run at most N candidates (1 to 10000)",
    )
    exploring.add_argument(
        "--work",
        action=_Once,
        type=_strict_int,
        metavar="N",
        help="examine at most N proposals including the drain (v3, 1 to 1000000)",
    )
    exploring.add_argument(
        "--parallel",
        action=_Once,
        type=_strict_int,
        default=1,
        metavar="N",
        help="run proposals concurrently (1 to 64), committing in proposal order",
    )
    exploring.add_argument(
        "--resume",
        action=_Once,
        type=Path,
        metavar="PATH",
        help="continue a reader-verified, incomplete explore.json",
    )
    exploring.add_argument(
        "--out", action=_Once, type=Path, default=Path("perturb-explore")
    )
    exploring.add_argument(
        "--manifest",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Provenance label such as model=gpt-5.4-nano; never a secret "
        "(perturb.dev/v3 definitions)",
    )
    exploring.add_argument(
        "--alone",
        action="append",
        default=[],
        metavar="OP",
        help="try faults on operation OP only by themselves, never with another "
        "fault (perturb.dev/v3 definitions)",
    )
    exploring.add_argument(
        "--stop-file",
        action=_Once,
        type=_stop_path,
        metavar="PATH",
        help="stop at the next candidate's next operation once this file exists "
        "(the search ends incomplete)",
    )
    exploring.add_argument(
        "--sarif",
        action=_OnceTrue,
        help="also write explore.sarif, SARIF 2.1.0 located at PATH",
    )
    commands.add_parser(
        "verify-search",
        allow_abbrev=False,
        help="verify a perturb.dev/v3 or v2 explore.json and print the space it "
        "searched",
    ).add_argument("path", type=Path)
    comparing = commands.add_parser(
        "compare-search",
        allow_abbrev=False,
        help="compare the findings of two explorations of one definition; "
        "exit 1 on a new finding",
    )
    comparing.add_argument("before", type=Path)
    comparing.add_argument("path", type=Path)
    comparing.add_argument(
        "--out", action=_Once, type=Path, default=Path("perturb-changes")
    )
    comparing.add_argument(
        "--sarif",
        action=_OnceTrue,
        help="also write changes.sarif, SARIF 2.1.0 located at PATH",
    )
    planning = commands.add_parser(
        "plan-campaign",
        allow_abbrev=False,
        help="declare the task cohort of an independent sampling gate",
    )
    planning.add_argument("path", type=Path, metavar="DEFINITION")
    planning.add_argument("--task", action="append", required=True, metavar="ALIAS")
    planning.add_argument(
        "--replicates", action=_Once, type=_strict_int, required=True, metavar="N"
    )
    for option in ("--system", "--revision", "--dataset", "--version"):
        planning.add_argument(option, action=_Once, required=True)
    planning.add_argument(
        "--out", action=_Once, type=Path, required=True, metavar="PLAN"
    )
    verifying = commands.add_parser(
        "verify-campaign",
        allow_abbrev=False,
        help="check records against a predeclared task cohort",
    )
    verifying.add_argument("path", type=Path, metavar="PLAN")
    verifying.add_argument("paths", nargs="+", type=Path, metavar="RECORD")
    verifying.add_argument(
        "--out", action=_Once, type=Path, required=True, metavar="FOLDER"
    )
    distilling = commands.add_parser(
        "distill",
        allow_abbrev=False,
        help="write an offline definition from a failed treatment in a run record",
    )
    distilling.add_argument("path", type=Path)
    distilling.add_argument("--trial", action=_Once, type=_strict_int, required=True)
    distilling.add_argument("--out", action=_Once, type=Path, required=True)
    distilling.add_argument("--model", action=_Once, default="model", metavar="OP")
    migrating = commands.add_parser(
        "migrate",
        allow_abbrev=False,
        help=f"write definitions in a file or directory as {TARGET} and print "
        "each change that can alter a verdict",
    )
    migrating.add_argument("path", type=Path)
    migrating.add_argument(
        "--check",
        action=_OnceTrue,
        help="write nothing; exit 1 when a definition would change",
    )
    migrating.add_argument(
        "--out",
        action=_Once,
        type=Path,
        metavar="PATH",
        help="write the file, or each file of the directory, here instead of in place",
    )
    args = parser.parse_args()
    try:
        if args.command == "semantic":
            return _semantic(args)
        if args.command == "plan-campaign":
            plan_campaign(
                _definition(args.path)[0],
                args.task,
                args.replicates,
                args.system,
                args.revision,
                args.dataset,
                args.version,
                args.out,
            )
            print(args.out)
            return 0
        if args.command == "verify-campaign":
            gate, reasons = verify_campaign(args.path, args.paths, args.out)
            print(_assurance_text(gate))
            if reasons:
                print("Reasons: " + ", ".join(reasons))
            print(args.out / "campaign.json")
            return EXIT[gate["verdict"]]
        if args.command == "compare-campaign":
            comparison_result, paired_verdict, after_verdict = compare_campaign(
                args.before, args.path, args.out
            )
            print(f"{comparison_result['name']} campaign comparison {paired_verdict}")
            print(args.out / "comparison.json")
            return EXIT[after_verdict]
        if args.command == "distill":
            plan = distill(args.path, args.trial, model=args.model)
            definition = plan.definition()
            definition["faults"] = [_exact(f) for f in plan.faults]
            data = (json.dumps(definition, sort_keys=True, indent=2) + "\n").encode()
            if len(data) > 65536:
                raise ValueError("Distilled definition exceeds 64 KiB")
            with args.out.open("xb") as stream:
                stream.write(data)
            print(f"Created {args.out}")
            return 0
        if args.command == "migrate":
            return _migrate(args.path, args.check, args.out)
        if args.command == "explore":
            claim(args.out, "exploration")
            manifest = check_manifest(dict(_pair(item) for item in args.manifest))
            plan, hosted = _definition(args.path)
            if plan.script is not None:
                raise ValueError("Built-in scenarios cannot run a recorded script")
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
                    work=args.work,
                    parallel=args.parallel,
                    resume=args.resume,
                    stop=stop,
                    interventions=hosted,
                    manifest=manifest,
                    alone=args.alone,
                ),
                args.stop_file,
            )
            report_exploration(found, args.out, sarif=args.path if args.sarif else None)
            for line in _findings(found):
                print(line)
            print(args.out / "explore.html")
            return EXIT[found.verdict]
        if args.command == "verify-search":
            if _is_semantic(args.path, "explore.json"):
                return _verify_semantic(args.path, "explore.json")
            found = read_exploration(args.path)
            for line in _findings(found):
                print(line)
            return EXIT[found.verdict]
        if args.command == "compare-search":
            claim(args.out, "comparison")
            changes = report_search_comparison(
                read_exploration(args.before),
                read_exploration(args.path),
                args.out,
                sarif=args.path if args.sarif else None,
            )
            for line in search_lines(changes):
                print(line)
            print(args.out / "changes.json")
            return EXIT[changes["verdict"]]
        if args.command == "pool":
            if not 1 <= len(args.paths) <= MAX_POOL:
                raise ValueError(f"Pool 1 to {MAX_POOL} records")
            if args.before is not None and not 1 <= len(args.before) <= MAX_POOL:
                raise ValueError(f"Pool 1 to {MAX_POOL} records")
            if args.confidence is not None and args.bound is None:
                raise ValueError("--confidence needs --bound")
            confidence = 9500 if args.confidence is None else args.confidence
            if args.bound is not None:
                _assurance(args.bound, confidence, 0, 0, 0, 0, "passed")
            claim(args.out, "pool")
            after = [read_record(path) for path in args.paths]
            earlier = [read_record(path) for path in args.before or ()]
            summary = report_pool(
                after,
                args.out,
                earlier or None,
                bound=args.bound,
                confidence=confidence,
            )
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
            if "assurance" in summary:
                print(_assurance_text(summary["assurance"]))
            print(args.out / "pool.json")
            if "assurance" in summary:
                return EXIT[summary["assurance"]["verdict"]]
            return EXIT[summary["verdict"]]
        if args.command == "init":
            if args.agent is not None:
                return _scaffold(args.agent)
            path = Path("experiments/refund.json")
            path.parent.mkdir(exist_ok=True)
            with path.open("xb") as stream:
                stream.write(files("perturb").joinpath("refund.json").read_bytes())
            print(f"Created {path}")
            return 0
        if args.command == "validate":
            # Ordinal order of the names, as in the other command lines; a
            # folder named *.json is not a definition.
            paths = (
                sorted(
                    (path for path in args.path.glob("*.json") if path.is_file()),
                    key=lambda path: path.name,
                )
                if args.path.is_dir()
                else [args.path]
            )
            if not paths:
                raise ValueError("Provide at least one experiment JSON file")
            for path in paths:
                plan, hosted = _definition(path)
                _, ops = builtin(plan.target, "fixed")
                plan.validate(
                    plan.target,
                    ops,
                    custom=frozenset(hosted),
                    phases={k: phase_of(h) for k, h in hosted.items()},
                )
                note = ""
                if decode(path.read_text(encoding="utf-8")).get("apiVersion") == LEGACY:
                    note = f" (legacy {LEGACY}; runs record {VERSION})"
                print(f"Valid: {path}{note}")
            return 0
        before = None
        if args.command == "run":
            manifest = check_manifest(dict(_pair(item) for item in args.manifest))
            if not args.dry_run:
                claim(args.out, "report")
            plan, hosted = _definition(args.path)
            if plan.script is not None:
                raise ValueError("Built-in scenarios cannot run a recorded script")
            if args.seed is not None:
                plan = replace(plan, seed=integer(args.seed, 0, 1000000))
            workload, ops = builtin(plan.target, args.variant)
            if args.dry_run:
                plan.validate(
                    plan.target,
                    ops,
                    custom=frozenset(hosted),
                    phases={k: phase_of(h) for k, h in hosted.items()},
                )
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
                    interventions=hosted,
                    manifest=manifest,
                ),
                args.stop_file,
            )
        else:
            if args.command != "replay":
                claim(args.out, "report")
            elif _is_semantic(args.path, "run.json"):
                return _verify_semantic(args.path, "run.json")
            result = read_record(args.path)
            if args.command == "replay":
                for row in result.results:
                    print(row.trial, row.arm, row.outcome, *row.issues)
                    for e in row.events:
                        print(
                            e.seq,
                            e.agent,
                            e.kind,
                            e.name,
                            e.rule,
                            *(("call", e.call) if e.call else ()),
                            *(("stop",) if e.stop else ()),
                            *(
                                (e.exposure,)
                                if e.exposure not in (None, "applied")
                                else ()
                            ),
                            *(("gather",) if e.gather else ()),
                            *(("at", e.time) if e.time is not None else ()),
                        )
                    for n, f in enumerate(row.facts, 1):
                        print(
                            "fact",
                            n,
                            f.role,
                            *(
                                part
                                for slot in SLOTS
                                if getattr(f, slot)
                                for part in (slot, getattr(f, slot))
                            ),
                            *(() if f.complete else ("incomplete",)),
                            "anchor",
                            f.anchor,
                            *(("call", f.call) if f.call else ()),
                        )
                    numbers = [
                        n
                        for n, c in enumerate(result.design.checks, 1)
                        if c.kind in (*KINDS, "attested")
                    ]
                    # A row without a decision, such as an aborted one, has none.
                    for n, d in zip(numbers, row.decisions, strict=False):
                        print(
                            "decision",
                            f"check-{n}",
                            "unknown"
                            if d.passed is None
                            else "passed"
                            if d.passed
                            else "failed",
                            d.reason,
                            *(("fact", d.fact) if d.fact else ()),
                            *(("reference", d.reference) if d.reference else ()),
                        )
                if (assurance := result.assurance) is not None:
                    print(_assurance_text(assurance))
                return exit_code(result)
            if args.command == "compare":
                before = read_record(args.before)
                change = comparison(before, result)
                print("Before:", json.dumps(statistics(before)))
                print("Change:", json.dumps(change))
        report(result, args.out, before, sarif=args.path if args.sarif else None)
        print(
            result.name,
            result.variant,
            "Passed" if result.passed else "Not passed",
            json.dumps(statistics(result)),
        )
        for row in result.results:
            if row.outcome != "Passed":
                print(" ", explain(row, result.design))
        if (assurance := result.assurance) is not None:
            print(_assurance_text(assurance))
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


def _semantic(args: argparse.Namespace) -> int:
    if args.action in ("run", "explore"):
        claim(args.out, "semantic")
    limit = {"verify": LIMIT, "verify-search": 2 * LIMIT + 65536}.get(
        args.action, 65536
    )
    with args.path.open("rb") as stream:
        data = stream.read(limit + 1)
    result: SemanticRun | SemanticSearch
    if args.action == "verify":
        result = SemanticRun.parse(data)
    elif args.action == "verify-search":
        result = SemanticSearch.parse(data)
    elif args.action == "explore":
        result = _cooperatively(
            lambda stop: explore_semantic(
                data, variant=args.variant, budget=args.budget, stop=stop
            ),
            args.stop_file,
        )
    else:
        plan = SemanticPlan.parse(data)
        result = _cooperatively(
            lambda stop: run_semantic(plan, variant=args.variant, stop=stop),
            args.stop_file,
        )
    summary = "\n".join(_semantic_lines(result))
    if args.action in ("run", "explore"):
        outputs = {}
        name = "run.json"
        if isinstance(result, SemanticSearch):
            name = "explore.json"
            for i, finding in enumerate(result.findings, 1):
                outputs[f"finding-{i}.json"] = json.dumps(
                    finding.document(), separators=(",", ":")
                )
        outputs[name] = json.dumps(result.document(), separators=(",", ":"))
        template = (
            files("perturb").joinpath("semantic.html").read_text(encoding="utf-8")
        )
        outputs["report.html"] = template.replace("__SUMMARY__", html.escape(summary))
        claim(args.out, "semantic")
        args.out.mkdir(parents=True, exist_ok=True)
        obsolete = [
            args.out / k
            for k in ("run.json", "explore.json", "stats.json", "junit.xml")
            if k not in outputs
        ]
        obsolete += [
            stale
            for stale in args.out.glob("finding-*.json")
            if re.fullmatch(r"finding-[0-9]+\.json", stale.name)
            and stale.name not in outputs
        ]
        _publish(args.out, outputs, remove=obsolete)
    print(summary)
    return EXIT[result.verdict]


def _verify_semantic(path: Path, name: str) -> int:
    """Verify a perturb.dev/v2 run, or as explore.json a search, and print what
    each row decided."""
    search = name == "explore.json"
    with path.open("rb") as stream:
        data = stream.read((2 * LIMIT + 65536 if search else LIMIT) + 1)
    result = SemanticSearch.parse(data) if search else SemanticRun.parse(data)
    print("\n".join(_semantic_lines(result)))
    return EXIT[result.verdict]


def _semantic_lines(result: SemanticRun | SemanticSearch) -> list[str]:
    """A semantic run or search in a few lines: its verdict, then each case's
    rows, facts and decisions."""
    lines = [f"semantic {result.variant} {result.verdict}"]
    if isinstance(result, SemanticSearch):
        runs = result.runs
        doc = result.document()
        counts = "eligible attempted observed passed violated unknown"
        lines.append(" ".join(f"{k}={doc[k]}" for k in counts.split()))
    else:
        runs = (result,)
    for record in runs:
        plan = record.design
        lines.append(f"{plan.profile} {plan.case} {record.verdict}")
        names = _profile(plan.profile).checks(plan.case)
        if "pair" in names:
            lines.append(
                "  reorder: meal to meal, same route"
                if plan.case == "preserve"
                else "  conflicting revision: meal to abstain"
            )
        for row, decisions, facts in zip(
            record.results, record.decisions, record.facts, strict=True
        ):
            lines.append(
                f"{row.trial} {row.arm} {row.outcome} {' '.join(row.issues)}".rstrip()
            )
            if "pair" in names:
                for n, f in enumerate(facts, 1):
                    if f.role in ("meal", "lodging", "abstain", "route", "delivered"):
                        lines.append(
                            f"  fact={n} {f.role} value={f.value} unit={f.unit} source={f.source} revision={f.revision}"
                        )
            for i, d in enumerate(decisions, 1):
                if d.passed is not True:
                    lines.append(
                        f"  {i} {names[i - 1]}: {d.reason} fact={d.fact} reference={d.reference}"
                    )
    return lines


def _findings(found: Exploration) -> list[str]:
    """The exploration in a few lines: its verdict, then each finding's faults."""
    head = f"{found.design.name} {found.variant}"
    if found.control != "passed":
        return [f"{head} control {found.control}: the control must pass to explore"]
    count = len(found.candidates)
    numbers = [n for n, c in enumerate(found.candidates, 1) if c.verdict == "violation"]
    sized = found.boundary is not None and found.boundary.size > 0
    lines = [
        f"{head} explored {count} candidate{'s' * (count != 1)} of up to "
        f"{found.depth} fault{'s' * (found.depth != 1)}: {found.verdict}, "
        f"{len(numbers)} finding{'s' * (len(numbers) != 1)}"
        + (
            ""
            if found.complete
            else "; the proposal budget ended the search"
            if found.halt == "work"
            else "; a stop interrupted the proposal count"
            if found.stopped_at is not None
            else "; the size of explore.json ended the search"
            if sized
            else "; the budget or a stop ended the search"
        )
    ]
    for n, number in enumerate(numbers, 1):
        c = found.candidates[number - 1]
        faults = " then ".join(_fault(f) for f in c.faults)
        lines.append(f"  finding-{n}.json: {faults}: {' '.join(c.issues)}")
    if (b := found.boundary) is not None:
        lines.append(
            f"  searched {b.attempted} of {b.eligible} eligible fault sets: "
            f"{b.passed} passed, {b.violation} violation, {b.incomplete} incomplete, "
            f"{b.ineffective} placement{'s' * (b.ineffective != 1)} changed nothing; "
            f"every fault applied in {b.exposed}"
        )
        lines.append(
            f"  omitted {b.superset} superset, {b.budget} over budget, "
            f"{b.stopped} stopped"
            + (f", {b.size} past the size limit" if b.size else "")
            + f"; not eligible: {b.incompatible} incompatible "
            f"placements, {b.varied} varied calls"
            + (
                f", {b.combined} combining a fault on {' or '.join(b.alone)} "
                "with another"
                if b.alone
                else ""
            )
        )
    return lines


def _fault(f: Fault) -> str:
    return _trigger([_exact(f)])


def _plan(plan: Experiment) -> list[str]:
    """The resolved design, for a reviewer to approve before anything runs."""
    lines = [
        f"Dry run: {plan.name} on {plan.target}: {plan.trials} control/treatment "
        f"pairs, seed {plan.seed}, at most {plan.max_calls} calls and "
        f"{plan.deadline_ms} ms per arm"
    ]
    for n, f in enumerate(plan.faults, 1):
        if f.kind == "outage":
            members = next(d.operations for d in plan.domains if d.name == f.domain)
            when = [f"calls {f.start}..{f.end}", f"at most {f.limit} failed calls"]
            if f.after:
                when.append(f"after mark {f.after}")
            if f.until:
                when.append(f"until mark {f.until}")
            if f.ms:
                when.append(f"for {f.ms} virtual ms")
            lines.append(
                f"  fault {n}: outage of {f.domain} ({', '.join(members)}); "
                + ", ".join(when)
            )
            continue
        where = f.operation + (f" by {f.agent}" if f.agent else "")
        when = [
            f"invocation {f.invocation}" if f.invocation else "every invocation",
            f"calls {f.start}..{f.end}",
            f"at most {f.limit}",
            f"chance {f.chance / 100:g}%",
        ]
        if f.after:
            when.append(f"after mark {f.after}")
        effect = (
            f"{f.ms} ms"
            if f.ms
            else f"value {f.value}"
            if f.value
            else f"after {f.calls} calls"
            if f.calls
            else ""
        )
        lines.append(
            f"  fault {n}: {f.kind} {effect} on {where}; {', '.join(when)}".replace(
                "  on", " on"
            )
        )
    for n, c in enumerate(plan.checks, 1):
        detail = {k: v for k, v in vars(c).items() if v is not None and k != "kind"}
        lines.append(f"  check {n}: {c.kind} {json.dumps(detail)}")
    if plan.timed:
        lines.append(
            "  virtual time: delays and waits advance each arm's clock without "
            "waiting, and every event records it"
        )
    lines.extend(_sampling(plan))
    return lines


def _sampling(plan: Experiment) -> list[str]:
    """What the declared sampling lets a pass claim, before anything runs."""
    if plan.sampling == "scripted":
        return ["  sampling: scripted; a pass rules out no failure rate"]
    if plan.sampling is None:
        return []
    if plan.tolerance is None or plan.confidence is None:
        return [
            "  sampling: independent with no tolerance; every run is incomplete "
            "until the definition states one"
        ]
    need = _required(plan.tolerance, plan.confidence)
    tolerance, confidence = plan.tolerance, plan.confidence
    line = (
        f"  sampling: independent; at most {tolerance // 100}.{tolerance % 100:02d}% "
        f"failures at {confidence // 100}.{confidence % 100:02d}% confidence needs "
        f"{need} evaluable treatments, and this run plans {plan.trials}"
    )
    if need <= plan.trials:
        return [line]
    runs = -(-need // plan.trials)
    if runs <= MAX_POOL:
        advice = (
            f"pool at least {runs} complete runs with seeds distinct modulo "
            "10,000, or plan more trials"
        )
    else:
        advice = (
            f"plan at least {-(-need // MAX_POOL)} trials per run: a pool holds "
            f"at most {MAX_POOL} runs"
        )
    return [line, f"  a run alone is incomplete (too_few): {advice}"]


def _pair(item: str) -> tuple[str, str]:
    key, sep, value = item.partition("=")
    if not sep:
        raise ValueError("Use --manifest KEY=VALUE")
    return key, value


if __name__ == "__main__":
    sys.exit(main())

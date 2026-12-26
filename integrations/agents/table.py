"""Render the live results table from the records, so documents cannot drift from them.

    python integrations/agents/table.py              print the table
    python integrations/agents/table.py --write F..  replace the marked block in each file
    python integrations/agents/table.py --check F..  fail if a marked block differs

Each record is loaded with the verifying reader. The block sits between
``<!-- live-table:begin -->`` and ``<!-- live-table:end -->``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from perturb.reporting import exit_code, read_record, statistics

HERE = Path(__file__).resolve().parent
BEGIN, END = "<!-- live-table:begin -->", "<!-- live-table:end -->"
HOSTS = {"python": "Python", "dotnet": "C#", "foundry": "Python (Foundry)"}
ORDER = {
    ("ack-loss", "broken"): 0,
    ("ack-loss", "guarded"): 1,
    ("ack-loss", "fixed"): 2,
    ("model-outage", "broken"): 3,
    ("model-outage", "fixed"): 4,
    ("stale-status", "broken"): 5,
    ("stale-status", "guarded"): 6,
    ("stale-status", "fixed"): 7,
}


def rows(results: Path) -> list[str]:
    found = []
    for record in results.glob("*/*/*/*/run.json"):
        language, model, experiment, variant = record.parent.relative_to(results).parts
        run = read_record(record)
        expected_sdk = "python" if language == "foundry" else language
        if (
            run.variant != variant
            or run.name != f"agent-refund-{experiment}"
            or run.manifest.get("perturb.sdk") != expected_sdk
            or run.manifest.get("model") != model
            or (language == "foundry" and "agent.version" not in run.manifest)
        ):
            raise ValueError(
                f"{record}: record metadata does not match directory path "
                f"({language}/{model}/{experiment}/{variant})"
            )
        stats = statistics(run)
        entries: dict[tuple[str, str], dict[str, object]] = {}
        for line in map(
            json.loads,
            (results / language / model / "runs.jsonl")
            .read_text(encoding="utf-8")
            .splitlines(),
        ):
            key = (str(line["experiment"]), str(line["variant"]))
            if key in entries:
                raise ValueError(
                    f"{results / language / model / 'runs.jsonl'}: duplicate log entry for {key}"
                )
            entries[key] = line
        entry = entries[(experiment, variant)]
        if entry.get("exit") != exit_code(run):
            raise ValueError(
                f"{record}: logged exit {entry.get('exit')} does not match "
                f"record verdict exit {exit_code(run)}"
            )
        seconds = int(entry["seconds"])
        controls = sum(
            r.arm == "control" and r.outcome != "Passed" for r in run.results
        )
        tokens = sum(r.metrics.get("tokens", 0) for r in run.results)
        upper = stats["wilson95"]
        found.append(
            (
                ORDER[(experiment, variant)],
                model,
                language,
                "| "
                + " | ".join(
                    [
                        experiment,
                        variant,
                        HOSTS[language],
                        model,
                        f"{run.verdict} ({exit_code(run)})",
                        f"{stats['failed']} of {stats['evaluated']}"
                        + (
                            f", {stats['excluded']} excluded"
                            if stats["excluded"]
                            else ""
                        ),
                        str(stats["suppressed"]),
                        f"{controls}",
                        f"{upper[1]:.0%}" if upper else "n/a",
                        f"{seconds / 60:.0f}",
                        f"{tokens / 1000:.0f}k",
                    ]
                )
                + " |",
            )
        )
    header = [
        "| Experiment | Variant | Language | Model | Exit | Failed treatments "
        "| Treatments not run | Failed controls | 95% upper bound | Minutes | Tokens |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    return header + [line for *_, line in sorted(found)]


def block(results: Path) -> str:
    # Blank lines keep the comments from interrupting the table in Markdown.
    return "\n".join([BEGIN, "", *rows(results), "", END])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", nargs="+", type=Path, metavar="FILE")
    mode.add_argument("--check", nargs="+", type=Path, metavar="FILE")
    parser.add_argument("--results", type=Path, default=HERE / "results")
    args = parser.parse_args()
    table = block(args.results)
    if not (args.write or args.check):
        print(table)
        return 0
    stale = []
    for path in args.write or args.check:
        text = path.read_text(encoding="utf-8")
        start, end = text.find(BEGIN), text.find(END)
        if start < 0 or end < start:
            raise SystemExit(f"{path}: no {BEGIN} ... {END} block")
        updated = text[:start] + table + text[end + len(END) :]
        if updated != text:
            stale.append(str(path))
            if args.write:
                path.write_text(updated, encoding="utf-8", newline="\n")
    if args.check and stale:
        print("Live table differs from the records in:", *stale, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

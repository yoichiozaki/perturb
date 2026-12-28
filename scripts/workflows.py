"""Reject GitHub workflow and Azure Pipelines YAML that a lenient parser would misread.

A duplicate key silently replaces the earlier value, as when two jobs merge into one.
The hosted CI matrix must run exactly the jobs of scripts/qualify.py, and those jobs
together must run every gate of a full qualification.
"""

import sys
from pathlib import Path

import yaml
from qualify import JOBS, gates

ROOT = Path(__file__).resolve().parents[1]


class Strict(yaml.SafeLoader):
    pass


def _mapping(loader: Strict, node: yaml.MappingNode) -> dict[object, object]:
    keys = [loader.construct_object(key) for key, _ in node.value]
    duplicates = sorted({str(k) for k in keys if keys.count(k) > 1})
    if duplicates:
        raise yaml.constructor.ConstructorError(
            None, None, f"duplicate keys {duplicates}", node.start_mark
        )
    return loader.construct_mapping(node)


Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def uncovered():
    """The gates of a full run that the jobs do not run, whole or in all parts:
    all three parts of adapters.py, and mutations.py's Python part and C# shards
    1/N to N/N."""

    def key(gate):
        return (gate,) if isinstance(gate, str) else tuple(map(str, gate))

    ran = {key(g) for job in JOBS for g in gates(job)}
    missing = []
    for gate in map(key, gates()):
        if gate in ran:
            continue
        parts = {g[2:] for g in ran if g[:2] == gate}
        if gate[1:] == ("conformance/adapters.py",):
            whole = {("--part", p) for p in ("hosts", "tests", "mutations")} <= parts
        elif gate[1:] == ("conformance/mutations.py",):
            shards = sorted(p[3] for p in parts if p[:2] == ("--part", "dotnet"))
            count = len(shards)
            whole = (
                ("--part", "python") in parts
                and count > 0
                and shards == sorted(f"{k}/{count}" for k in range(1, count + 1))
            )
        else:
            whole = False
        if not whole:
            missing.append(" ".join(gate))
    return missing


def main() -> int:
    paths = sorted((ROOT / ".github/workflows").glob("*.yml"))
    paths += sorted(ROOT.glob("*pipelines*.yml"))
    for path in paths:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=Strict)
        jobs = document.get("jobs") or document.get("stages") or document.get("steps")
        if not jobs:
            print(f"{path.name}: no jobs, stages or steps", file=sys.stderr)
            return 1
        print(f"{path.relative_to(ROOT)}: {len(jobs)} jobs or stages")
        if path.name == "ci.yml":
            matrix = jobs["qualify"]["strategy"]["matrix"]["job"]
            if matrix != list(JOBS):
                print(f"ci.yml runs {matrix}, not {list(JOBS)}", file=sys.stderr)
                return 1
    missing = uncovered()
    if missing:
        print(f"No qualification job runs {missing}", file=sys.stderr)
        return 1
    print(f"The {len(JOBS)} qualification jobs run every gate")
    return 0


if __name__ == "__main__":
    sys.exit(main())

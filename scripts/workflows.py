"""Reject GitHub workflow and Azure Pipelines YAML that a lenient parser would misread.

A duplicate key silently replaces the earlier value, as when two jobs merge into one.
"""

import sys
from pathlib import Path

import yaml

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
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Run both built-in workloads for an explicit soak interval; use Release CLI assemblies."""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=120)
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("positive duration required")
    root = Path("artifacts/repeat")
    root.mkdir(parents=True, exist_ok=True)
    source = json.loads(Path("experiments/refund.json").read_bytes())
    source["trials"] = 100
    plan = root / "refund.json"
    plan.write_text(json.dumps(source), encoding="utf-8")
    expected = None
    count = 0
    start = time.monotonic()
    while time.monotonic() - start < args.seconds:
        for cli in [
            [sys.executable, "-m", "perturb.cli"],
            ["dotnet", Path("dotnet/Perturb.Cli/bin/Release/net10.0/Perturb.Cli.dll")],
        ]:
            subprocess.run(
                [*cli, "run", plan, "--out", root],
                check=True,
                stdout=subprocess.DEVNULL,
                timeout=90,
            )
            record = json.loads((root / "run.json").read_bytes())
            # The manifest records provenance, which legitimately differs by SDK.
            record.pop("manifest")
            if expected is None:
                expected = record
            assert len(record["results"]) == 200 and record == expected
        count += 100
    print(f"{count} identical pairs per runtime in {time.monotonic() - start:.2f}s")


if __name__ == "__main__":
    main()

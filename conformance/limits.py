"""The largest record a run can produce stays within the readers' limits.

Usage: python conformance/limits.py

Each SDK writes that record and its report (benchmarks/large.py and dotnet/Bench
large): 100 trials, every label at 64 characters, 256 metrics per arm and traces
within one event of the 2,048-event cap. Each SDK then reads the other's record, and
the two records must match apart from their provenance manifest. Needs the Release
build of dotnet/Bench.
"""

import json
import subprocess
import sys
from pathlib import Path

OUT = Path("artifacts/limits")
SDKS = {
    "python": [sys.executable, "benchmarks/large.py"],
    "dotnet": ["dotnet", "dotnet/Bench/bin/Release/net10.0/Bench.dll", "large"],
}
# Reading the largest record took about 0.4 GB in Python and 0.3 GB in .NET on the
# development machine; this catches a reader whose memory grows out of proportion.
PEAK = 2 * 1024**3
EVENTS = 409_500


def cost(sdk, *args):
    output = subprocess.run(
        [*SDKS[sdk], *map(str, args)],
        check=True,
        capture_output=True,
        text=True,
        timeout=600,
    ).stdout
    return json.loads(output.splitlines()[-1])


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    problems = []
    written = {sdk: cost(sdk, "write", OUT / sdk) for sdk in SDKS}
    read = {
        sdk: cost(sdk, "read", OUT / other / "run.json")
        for sdk, other in (("python", "dotnet"), ("dotnet", "python"))
    }
    documents = []
    for sdk in SDKS:
        document = json.loads((OUT / sdk / "run.json").read_bytes())
        del document["manifest"]
        documents.append(document)
        print(f"{sdk} wrote {json.dumps(written[sdk])}")
        print(f"{sdk} read the other record {json.dumps(read[sdk])}")
        for stage, measured in (("write", written[sdk]), ("read", read[sdk])):
            if measured["events"] != EVENTS:
                problems.append(f"{sdk} {stage}: {measured['events']} events")
        if written[sdk]["record_bytes"] > written[sdk]["limit_bytes"]:
            problems.append(f"{sdk} wrote a record its readers refuse")
        peak = read[sdk]["peak_resident_bytes"]
        if peak <= 0:
            print(
                f"  note: {sdk} peak_resident_bytes not measured on this platform ({peak})"
            )
        elif peak > PEAK:
            problems.append(f"{sdk} needed more than 2 GiB to read the record")
    if documents[0] != documents[1]:
        problems.append("the two SDKs wrote different records")
    for problem in problems:
        print("  problem:", problem)
    if problems:
        return 1
    largest = max(w["record_bytes"] for w in written.values())
    print(
        f"The largest record ({largest / 2**20:.1f} MiB, "
        f"{largest / written['python']['limit_bytes']:.0%} of the limit) "
        "round-trips between the SDKs"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

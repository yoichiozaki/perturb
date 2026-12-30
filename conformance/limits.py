"""The largest record a run can produce stays well within the readers' limits.

Usage: python conformance/limits.py

Each SDK writes that record and its report (benchmarks/large.py, dotnet/Bench
large and typescript/bench/large.ts): 100 trials, every label at 64 characters,
256 metrics per arm and traces within one event of the 2,048-event cap. It then
writes the densest perturb.dev/v3alpha1 record, whose treatment arms inject on
almost every event and whose arms report 64 facts each for 31 fact checks.
Each SDK then reads the next one's records, and the three SDKs' records must
match apart from their provenance manifest. Each record must stay within 90% of
its version's limit (96 MiB for v1, 128 MiB for v3alpha1), so that a field
added to every event shows here before a run writes a record no reader takes
(#74). Needs the Release build of dotnet/Bench and the TypeScript build.
"""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from perturb import (
    Fact,
    Receipt,
    SemanticPlan,
    SemanticRun,
    SemanticSearch,
    explore_semantic,
    run_semantic,
)

OUT = Path("artifacts/limits")
SDKS = {
    "python": [sys.executable, "benchmarks/large.py"],
    "dotnet": ["dotnet", "dotnet/Bench/bin/Release/net10.0/Bench.dll", "large"],
    "typescript": ["node", "typescript/dist/bench/large.js"],
}
# Reading the largest record took about 0.4 GB in Python and 0.3 GB in .NET on the
# development machine; this catches a reader whose memory grows out of proportion.
PEAK = 2 * 1024**3
# The share of its version's limit the densest record may take (#74).
HEADROOM = 0.9
EVENTS = 409_500
EVENTS_V3 = 409_600


def cost(sdk, *args):
    output = subprocess.run(
        [*SDKS[sdk], *map(str, args)],
        check=True,
        capture_output=True,
        text=True,
        timeout=600,
    ).stdout
    return json.loads(output.splitlines()[-1])


def semantic_limits():
    async def full(session, tape):
        async def post():
            return Receipt(1, True)

        async def read():
            return "current"

        tape.add(Fact("request", 1))
        await session.write("post", post)
        stale = await session.read("status", read) != "current"
        tape.add(Fact("ledger", 1, 1, 2))
        tape.add(Fact("available", 1, int(not stale), 1))
        await session.read("reconcile", read)
        tape.add(Fact("available", 1, 1, 2))
        for _ in range(2048 - 4 - int(stale)):
            session.note("N" * 64, agent="A" * 64)
        for _ in range(59):
            tape.add(Fact("reply", 1, 1))
        tape.add(Fact("closed", 1))

    run = asyncio.run(
        run_semantic(SemanticPlan("refund.v1", "stale", trials=4), scenario=full)
    )
    assert run.verdict == "passed" and all(len(f) == 64 for f in run.facts)
    assert sum(len(r.events) for r in run.results) == 8 * 2048
    catalog = json.loads(Path("experiments/semantic/pairs.json").read_bytes())
    catalog["trials"] = 4
    search = asyncio.run(explore_semantic(json.dumps(catalog).encode())).document()
    for item in search["runs"]:
        for row in item["results"]:
            events = row["events"]
            for seq in range(len(events) + 1, 2049):
                events.append(
                    {
                        "seq": seq,
                        "kind": "note",
                        "name": "N" * 64,
                        "agent": "A" * 64,
                        "rule": 0,
                    }
                )
    for action, doc, reader, limit in [
        ("verify", run.document(), SemanticRun.parse, 4 * 1024**2),
        ("verify-search", search, SemanticSearch.parse, 8 * 1024**2 + 65536),
    ]:
        data = json.dumps(doc, separators=(",", ":")).encode()
        assert len(data) <= limit and reader(data).verdict == "passed"
        path = OUT / f"{action}.json"
        path.write_bytes(data)
        cli = Path("dotnet/Perturb.Cli/bin/Release/net10.0/Perturb.Cli.dll")
        subprocess.run(
            ["dotnet", cli, "semantic", action, path],
            stdout=subprocess.DEVNULL,
            check=True,
            timeout=90,
        )
        print(f"Semantic {action}: both readers accepted {len(data)} of {limit} bytes")


def limits(mode, out, events):
    out.mkdir(parents=True, exist_ok=True)
    problems = []
    written = {sdk: cost(sdk, mode, out / sdk) for sdk in SDKS}
    # Each SDK reads the next one's record, so every reader reads another writer.
    names = list(SDKS)
    read = {
        sdk: cost(sdk, "read", out / names[(n + 1) % len(names)] / "run.json")
        for n, sdk in enumerate(names)
    }
    documents = []
    for sdk in SDKS:
        document = json.loads((out / sdk / "run.json").read_bytes())
        del document["manifest"]
        documents.append(document)
        print(f"{sdk} {mode} {json.dumps(written[sdk])}")
        print(f"{sdk} read the next record {json.dumps(read[sdk])}")
        for stage, measured in (("write", written[sdk]), ("read", read[sdk])):
            if measured["events"] != events:
                problems.append(f"{sdk} {stage}: {measured['events']} events")
        if written[sdk]["record_bytes"] > written[sdk]["limit_bytes"]:
            problems.append(f"{sdk} wrote a record its readers refuse")
        elif written[sdk]["record_bytes"] > HEADROOM * written[sdk]["limit_bytes"]:
            problems.append(
                f"{sdk} wrote a record over {HEADROOM:.0%} of the readers' limit"
            )
        peak = read[sdk]["peak_resident_bytes"]
        if peak <= 0:
            print(
                f"  note: {sdk} peak_resident_bytes not measured on this platform ({peak})"
            )
        elif peak > PEAK:
            problems.append(f"{sdk} needed more than 2 GiB to read the record")
    if any(document != documents[0] for document in documents[1:]):
        problems.append("the SDKs wrote different records")
    limit = {w["limit_bytes"] for w in written.values()}
    if len(limit) != 1:
        problems.append(f"the SDKs state different limits: {sorted(limit)}")
    for problem in problems:
        print("  problem:", problem)
    if problems:
        return False
    largest = max(w["record_bytes"] for w in written.values())
    print(
        f"The largest {documents[0]['apiVersion']} record ({largest / 2**20:.1f} MiB, "
        f"{largest / limit.pop():.0%} of the limit) "
        "round-trips between the SDKs"
    )
    return True


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    semantic_limits()
    # v3alpha1 injections carry call and stop, so its densest record has more
    # values per event than any v1 record.
    passed = [
        limits("write", OUT, EVENTS),
        limits("write-v3", OUT / "v3", EVENTS_V3),
    ]
    return 0 if all(passed) else 1


if __name__ == "__main__":
    sys.exit(main())

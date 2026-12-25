"""A late stock feed, with a new trigger, check, SQLite store and CSV sink."""

import asyncio
import csv
import json
import sqlite3
import sys
from contextlib import closing
from typing import Literal

from perturb import (
    Check,
    Experiment,
    Fault,
    FaultContext,
    Injected,
    Observation,
    Session,
    run,
)


async def stale_quote(ctx: FaultContext) -> Literal["fail", "continue"]:
    return "fail" if ctx.agent == "buyer" else "continue"


async def buyer(session: Session) -> dict[str, int]:
    async def quote() -> str:
        return "current"

    # The application clock, not an engine timer, determines feed freshness.
    quote_age = 90
    if quote_age > 60:
        session.mark("late")
    try:
        await session.read("quote", quote, agent="buyer")
        session.mark("ordered")
        return {"orders": 1}
    except Injected:
        session.mark("review")
        return {"orders": 0}


def bounded(obs: Observation) -> bool:
    return obs.metrics["orders"] == int(not obs.treatment)


async def main() -> None:
    plan = Experiment(
        "inventory",
        "buyer",
        "Never order using an unavailable quote.",
        (Fault("quote", "stale_quote", agent="buyer", after="late"),),
        (Check("max", "orders", 1), Check("evaluator", name="bounded")),
    )
    result = await run(
        plan,
        buyer,
        target="buyer",
        operations={"quote": "read"},
        interventions={"stale_quote": stale_quote},
        evaluators={"bounded": bounded},
    )
    result.assert_passed()
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE runs (document TEXT NOT NULL)")
        db.execute("INSERT INTO runs VALUES (?)", (json.dumps(result.document()),))
        rows = json.loads(db.execute("SELECT document FROM runs").fetchone()[0])[
            "results"
        ]
    writer = csv.writer(sys.stdout, lineterminator="\n")
    for row in rows:
        writer.writerow(
            [row["trial"], row["arm"], row["outcome"], row["metrics"]["orders"]]
        )


if __name__ == "__main__":
    asyncio.run(main())

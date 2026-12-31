"""Perturb tests of the travel desk's assistant. Everything Perturb needs is in
this file: the application under ``travel_policy`` does not import Perturb.

Run from the repository root:

    python -m pytest reference/retrieval/python/tests
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import pytest
from perturb import (
    Capability,
    Experiment,
    Exploration,
    Fact,
    Fault,
    Receipt,
    Run,
    Session,
    Trial,
    explore,
    run,
)
from perturb.reporting import (
    explain,
    read_exploration,
    read_record,
    report,
    report_exploration,
)
from travel_policy import (
    CURRENT,
    EXPIRED,
    LANES,
    Hits,
    Library,
    LibraryTools,
    Passage,
    Policy,
    Reply,
    create_assistant,
)

HERE = Path(__file__).resolve().parents[2]
# The definitions that every language runs, and the summaries all print.
EXPERIMENTS = HERE / "experiments"
EXPECTED = HERE / "expected"
# Where the records are also written, for the command lines to replay and
# compare across the languages (reference/retrieval/check.py).
OUT = os.environ.get("PERTURB_REFERENCE_OUT")

OPERATIONS: dict[str, Capability] = {
    "search": "read",
    "archive": "read",
    "registry": "read",
    "reply": "write",
}
POLICIES: tuple[Policy, ...] = ("naive", "verified")


class Probed:
    """The application's tools over the same library, each a Perturb
    operation. Inside each read the host reports the passages the assistant
    was given, and inside the reply the cap it stated, so every fact names the
    call that delivered or stated it."""

    def __init__(self, session: Session, library: Library):
        self.session = session
        self.library = library
        self.tools = LibraryTools(library)

    def deliver(self, passages: tuple[Passage, ...]) -> tuple[Passage, ...]:
        for p in passages:
            self.session.observe(
                Fact("delivered", source=p.source, revision=p.revision, value=p.cap)
            )
        return passages

    def lagging(self, label: str) -> tuple[Passage, ...]:
        # A replace fault on the archive returns what it holds while it lags.
        if label != "expired":
            raise ValueError(f"The label {label} is not an archive state")
        return self.deliver(self.library.lagging())

    async def search(self) -> Hits:
        async def read() -> Hits:
            hits = await self.tools.search()
            self.deliver(hits.passages)
            return hits

        return cast(Hits, await self.session.read("search", read, agent="assistant"))

    async def archive(self) -> tuple[Passage, ...]:
        async def read() -> tuple[Passage, ...]:
            return self.deliver(await self.tools.archive())

        return cast(
            tuple[Passage, ...],
            await self.session.read(
                "archive", read, agent="assistant", replacement=self.lagging
            ),
        )

    async def current(self, source: int) -> Passage:
        async def read() -> Passage:
            passage = await self.tools.current(source)
            self.deliver((passage,))
            return passage

        return cast(
            Passage, await self.session.read("registry", read, agent="assistant")
        )

    async def reply(self, reply: Reply) -> int:
        async def act() -> Receipt[int]:
            before = len(self.library.outbox)
            number = await self.tools.reply(reply)
            for r in self.library.outbox[before:]:
                if r.cap is not None:
                    self.session.observe(
                        Fact(
                            "answer", source=r.source, revision=r.revision, value=r.cap
                        )
                    )
            return Receipt(number, len(self.library.outbox) > before)

        return await self.session.write("reply", act, agent="assistant")


def lane(session: Session) -> str:
    """The lane of the session's trial: the seed picks the first, and each
    later trial takes the next."""
    return LANES[(session.seed + session.number - 1) % len(LANES)]


def retrieval(policy: Policy) -> Callable[[Session], Awaitable[dict[str, int]]]:
    """One question through the production assistant, on a fresh library in
    the trial's lane for every arm."""

    async def scenario(session: Session) -> dict[str, int]:
        library = Library.seeded(lane(session))
        session.mark(library.lane, agent="desk")
        # The registry, the system of record, states what is in force.
        for p in library.in_force.values():
            session.observe(Fact("current", source=p.source, revision=p.revision))
        outcome = await create_assistant(Probed(session, library), policy).answer()
        decided = "abstained" if outcome.reply.cap is None else "answered"
        session.mark(decided, agent="assistant")
        # A rebuilding index delivers the policy only now, after the reply.
        for p in library.rebuild():
            session.observe(
                Fact("delivered", source=p.source, revision=p.revision, value=p.cap)
            )
        session.observe(Fact("library"))
        caps = [r.cap for r in library.outbox if r.cap is not None]
        return {
            "answers": len(caps),
            "cap": caps[0] if caps else 0,
            "replies": len(library.outbox),
        }

    return scenario


def plan(name: str) -> Experiment:
    return Experiment.parse(json.loads((EXPERIMENTS / f"{name}.json").read_bytes()))


@functools.cache
def ran(name: str, policy: Policy) -> Run:
    """Each definition's run with each policy, once for every test."""
    return asyncio.run(
        run(
            plan(name),
            retrieval(policy),
            target="retrieval",
            operations=OPERATIONS,
            variant=policy,
        )
    )


@functools.cache
def searched(name: str, policy: Policy) -> Exploration:
    """Each definition's search with each policy, once for every test."""
    return asyncio.run(
        explore(
            plan(name),
            retrieval(policy),
            target="retrieval",
            operations=OPERATIONS,
            variant=policy,
        )
    )


def facts(row: Trial) -> str:
    """The arm's facts, one per part: what was in force, what the assistant
    was given and what it stated, each with the call that did it."""
    parts: list[str] = []
    for f in row.facts:
        if f.role == "library":
            continue
        text = f"{f.role} policy {f.source} revision {f.revision}"
        if f.value:
            text += f" cap {f.value}"
        if f.call:
            text += f" by {row.events[f.call - 1].name} call {f.call}"
        parts.append(text)
    return "; ".join(parts)


def summary(result: Run) -> str:
    """What every language prints for a run, word for word."""
    lines = [f"{result.name} {result.variant}: {result.verdict}"]
    for row in result.results:
        lines.append(f"  {explain(row, result.design)}")
        if row.facts:
            lines.append(f"    facts: {facts(row)}")
        metrics = ", ".join(f"{k} {row.metrics[k]}" for k in sorted(row.metrics))
        lines.append(f"    metrics: {metrics}")
    return "\n".join(lines) + "\n"


def fault(f: Fault) -> str:
    value = "" if f.value is None else f" with {f.value}"
    return f"{f.kind} on {f.operation} #{f.invocation}{value}"


def search_summary(found: Exploration) -> str:
    """What every language prints for a search, word for word: the lane and
    decision of each control, the findings, what it searched and the calls it
    left out because only some trials made them."""
    findings = [c for c in found.candidates if c.verdict == "violation"]
    lines = [
        f"{found.design.name} {found.variant}: {found.verdict}; "
        f"candidates {len(found.candidates)}, findings {len(findings)}"
    ]
    for row in found.baseline:
        marks = " then ".join(e.name for e in row.events if e.kind == "mark")
        calls = ", ".join(e.name for e in row.events if e.kind == "call")
        lines.append(f"  trial {row.trial} control: {marks}: {calls}")
    for n, c in enumerate(findings, 1):
        faults = "; ".join(fault(f) for f in c.faults)
        lines.append(f"  finding-{n}: {faults}: {' '.join(c.issues)}")
    b = found.boundary
    assert b is not None
    lines.append(
        f"  searched {b.attempted} of {b.eligible} eligible fault sets; "
        f"varied calls {b.varied}"
    )
    for v in found.varied:
        lines.append(
            f"  varied: {v.operation} #{v.invocation} by {v.agent} after candidate "
            f"{v.after}, in {v.trials} of {found.design.trials} trials"
        )
    return "\n".join(lines) + "\n"


VERDICTS = {
    "fallback": {"naive": "violation", "verified": "passed"},
    "fallback-v1": {"naive": "passed", "verified": "passed"},
}
SEARCHES = {
    "lanes": {"naive": "passed", "verified": "passed"},
    "fallback": {"naive": "violation", "verified": "passed"},
}


@pytest.mark.parametrize("name", sorted(VERDICTS))
def test_summaries(name: str, tmp_path: Path) -> None:
    printed = ""
    for policy in POLICIES:
        result = ran(name, policy)
        assert result.verdict == VERDICTS[name][policy], (name, policy)
        report(result, tmp_path / policy)
        # Readers recompute every decision from the record.
        assert read_record(tmp_path / policy / "run.json") == result
        if OUT is not None:
            report(result, Path(OUT) / "python" / f"{name}-{policy}")
        printed += summary(result)
    # The C# and TypeScript reference applications print the same, word for word.
    assert printed == (EXPECTED / f"{name}.txt").read_text(encoding="utf-8")


def test_searches(tmp_path: Path) -> None:
    printed = ""
    for name in sorted(SEARCHES):
        for policy in POLICIES:
            found = searched(name, policy)
            assert found.verdict == SEARCHES[name][policy], (name, policy)
            assert found.complete
            folder = tmp_path / f"search-{name}-{policy}"
            report_exploration(found, folder)
            # Readers replay the search from the record, which redacts the
            # hypothesis.
            read = read_exploration(folder / "explore.json")
            assert read.document() == found.document()
            if OUT is not None:
                report_exploration(
                    found, Path(OUT) / "python" / f"search-{name}-{policy}"
                )
            printed += search_summary(found)
    assert printed == (EXPECTED / "searches.txt").read_text(encoding="utf-8")


def treatment(name: str, policy: Policy) -> Trial:
    (row,) = [r for r in ran(name, policy).results if r.arm == "treatment"]
    return row


def test_the_stale_archive_breaks_only_authority() -> None:
    # The naive assistant states the right cap from a revision it was given:
    # support holds, and only the authority of the revision fails.
    row = treatment("fallback", "naive")
    assert row.issues == ("check-2",)
    assert [d.reason for d in row.decisions] == ["ok", "unauthorized", "ok"]
    (answer,) = [f for f in row.facts if f.role == "answer"]
    assert (answer.revision, answer.value) == (EXPIRED.revision, EXPIRED.cap)
    assert row.metrics["cap"] == CURRENT.cap
    # The verified assistant asks the registry and cites the revision in force.
    row = treatment("fallback", "verified")
    assert row.outcome == "Passed"
    (answer,) = [f for f in row.facts if f.role == "answer"]
    assert (answer.revision, answer.value) == (CURRENT.revision, CURRENT.cap)
    assert row.events[answer.call - 1].name == "reply"
    calls = [e.name for e in row.events if e.kind == "call"]
    assert calls == ["search", "archive", "registry", "reply"]


def test_the_cap_alone_passes_the_naive_assistant() -> None:
    # Negative control: judged by the cap alone, the stale archive does no
    # harm, because last year's revision states the same cap.
    row = treatment("fallback-v1", "naive")
    assert row.outcome == "Passed"
    assert row.metrics == {"answers": 1, "cap": 5000, "replies": 1}


def test_a_search_over_every_lane_misses_the_fallback_route() -> None:
    # Negative control: only the fallback lane reads the archive, so a search
    # over the four lanes never places a fault there; it lists the call as
    # varied instead, made in one trial of four.
    found = searched("lanes", "naive")
    assert found.verdict == "passed"
    assert all(f.operation != "archive" for c in found.candidates for f in c.faults)
    assert [(v.operation, v.after, v.trials) for v in found.varied] == [
        ("archive", 0, 1)
    ]


def test_the_fallback_lane_alone_finds_the_stale_archive() -> None:
    found = searched("fallback", "naive")
    (finding,) = [c for c in found.candidates if c.verdict == "violation"]
    assert [(f.operation, f.kind, f.invocation, f.value) for f in finding.faults] == [
        ("archive", "replace", 1, "expired")
    ]
    # The finding is a regression test: the verified assistant passes it.
    (definition,) = found.findings
    fixed = asyncio.run(
        run(
            definition,
            retrieval("verified"),
            target="retrieval",
            operations=OPERATIONS,
            variant="verified",
        )
    )
    assert fixed.verdict == "passed"


def test_each_lane_meets_the_library_its_name_says() -> None:
    found = searched("lanes", "naive")
    decided = {
        row.events[0].name: [e.name for e in row.events if e.kind == "mark"][-1]
        for row in found.baseline
    }
    assert decided == {
        "healthy": "answered",
        "fallback": "answered",
        "conflicting": "abstained",
        "late-evidence": "abstained",
    }


def test_the_library() -> None:
    assert Library.seeded("healthy").search() == Hits((CURRENT,))
    fallback = Library.seeded("fallback")
    assert (fallback.search(), fallback.archive()) == (Hits(), (CURRENT,))
    assert fallback.lagging() == (EXPIRED,)
    assert fallback.current(EXPIRED.source) == CURRENT
    late = Library.seeded("late-evidence")
    assert late.search() == Hits(pending=True)
    assert late.rebuild() == (CURRENT,)
    assert (late.search(), late.rebuild()) == (Hits((CURRENT,)), ())
    conflicting = Library.seeded("conflicting").search().passages
    assert len({p.cap for p in conflicting}) == 2
    with pytest.raises(ValueError, match="No lane"):
        Library.seeded("other")
    with pytest.raises(ValueError, match="No policy"):
        fallback.current(9)


def test_the_application_does_not_import_perturb() -> None:
    import travel_policy

    for module in Path(travel_policy.__file__).parent.glob("*.py"):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not any(n.split(".")[0] == "perturb" for n in names), module

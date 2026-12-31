"""Perturb tests of the purchasing department's buyer. Everything Perturb needs
is in this file: the application under ``delegated_approval`` does not import
Perturb.

Run from the repository root, with the agents' locked stack
(integrations/agents/requirements.lock):

    python -m pytest reference/delegation/python/tests
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

import httpx
import httpx2
import pytest
from a2a.client import ClientConfig, create_client
from a2a.types import Message, Part, Role, SendMessageRequest
from delegated_approval import (
    DEBITED,
    NONE,
    Ledger,
    Policy,
    approvals_app,
    card,
    create_buyer,
    ended,
    ledger_server,
)
from mcp import Client, ClientSession
from mcp.client.streamable_http import streamable_http_client
from perturb import Capability, Experiment, Fact, Run, Session, Trial, run
from perturb.adapters.a2a import INTERVENTIONS as DELEGATION
from perturb.adapters.a2a import WireTransport as DelegationTransport
from perturb.adapters.mcp import INTERVENTIONS as LEDGER_KINDS
from perturb.adapters.mcp import WireTransport
from perturb.reporting import explain, read_record, report

HERE = Path(__file__).resolve().parents[2]
# The definitions that every language runs, and the summaries all print.
EXPERIMENTS = HERE / "experiments"
EXPECTED = HERE / "expected"
# Where the records are also written, for the command lines to replay and
# compare across the languages (reference/delegation/check.py).
OUT = os.environ.get("PERTURB_REFERENCE_OUT")

# The approvals agent's and the ledger's addresses. Nothing listens there: the
# transports hand each request to the app in this process.
AGENT = "http://127.0.0.1:8000/approvals"
LEDGER = "http://127.0.0.1:8000/mcp"

OPERATIONS: dict[str, Capability] = {"approve": "write", "status": "read"}
KINDS = {**DELEGATION, **LEDGER_KINDS}
POLICIES: tuple[Policy, ...] = ("naive", "verified")
# The request every run purchases, and its amount in minor units.
REQUEST, AMOUNT = "pr-1", 70

# The JSON-RPC methods of each arm's ledger sessions that reached the server,
# by definition, policy and arm.
SESSIONS: dict[tuple[str, str, str], list[str]] = {}


class Methods(httpx2.AsyncBaseTransport):
    """Records the JSON-RPC method of each request that reaches the ledger."""

    def __init__(self, inner: httpx2.AsyncBaseTransport, methods: list[str]):
        self._inner = inner
        self._methods = methods

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        body = await request.aread()
        message = json.loads(body) if body else {}
        if isinstance(message, dict) and "method" in message:
            self._methods.append(str(message["method"]))
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def delegation(
    policy: Policy, name: str = ""
) -> Callable[[Session], Awaitable[dict[str, int]]]:
    """One purchase through the production buyer, against a fresh ledger and
    approvals agent for every arm. The buyer reaches the approvals agent and
    the ledger through Perturb's A2A and MCP wire transports, whose
    operations are ``approve``, each message to the agent, and ``status``,
    each read of the ledger; the approvals agent reaches the ledger in this
    process, past Perturb. After the purchase the host reports each debit in
    the ledger as a fact."""

    async def scenario(session: Session) -> dict[str, int]:
        ledger = Ledger()
        server = ledger_server(ledger)
        app = approvals_app(lambda: Client(server), AGENT, "/approvals")
        served = server.streamable_http_app(json_response=True, stateless_http=True)
        probes = {"approve": lambda: len(ledger.debits)}
        methods = SESSIONS.setdefault(
            (name, policy, "treatment" if session.treatment else "control"), []
        )
        methods.clear()

        @asynccontextmanager
        async def connect() -> AsyncIterator[ClientSession]:
            # WireTransport is structurally an async transport for httpx2.
            wire = cast(
                httpx2.AsyncBaseTransport,
                WireTransport(
                    session,
                    Methods(httpx2.ASGITransport(app=served), methods),
                    commits=probes,
                    agent="buyer",
                ),
            )
            async with (
                httpx2.AsyncClient(transport=wire, timeout=30) as http,
                streamable_http_client(LEDGER, http_client=http) as (read, write, *_),
                ClientSession(read, write) as client,
            ):
                await client.initialize()
                yield client

        async with server.session_manager.run():
            delegated = cast(
                httpx.AsyncBaseTransport,
                DelegationTransport(
                    session,
                    httpx.ASGITransport(app=app),
                    agents={AGENT: "approve"},
                    commits=probes,
                    agent="buyer",
                ),
            )
            async with httpx.AsyncClient(transport=delegated, timeout=30) as http:
                agent = await create_client(
                    card(AGENT), ClientConfig(httpx_client=http, streaming=False)
                )
                outcome = await create_buyer(agent, connect, policy).purchase(
                    REQUEST, AMOUNT
                )
        session.mark(outcome.decision, agent="buyer")
        for _, amount in ledger.debits:
            session.observe(Fact("debit", source=1, value=amount))
        session.observe(Fact("ledger"))
        return {"debits": len(ledger.debits), "tasks": len(outcome.ends)}

    return scenario


def plan(name: str) -> Experiment:
    return Experiment.parse(
        json.loads((EXPERIMENTS / f"{name}.json").read_bytes()),
        custom=frozenset(KINDS),
    )


@functools.cache
def ran(name: str, policy: Policy) -> Run:
    """Each definition's run with each policy, once for every test."""
    return asyncio.run(
        run(
            plan(name),
            delegation(policy, name),
            target="delegation",
            operations=OPERATIONS,
            variant=policy,
            interventions=KINDS,
        )
    )


def events(row: Trial) -> str:
    """The arm's events: each call, injection and commit, and the buyer's
    decision."""
    parts: list[str] = []
    for e in row.events:
        text = f"{e.kind} {e.name}"
        if e.kind == "inject":
            text += f" {e.exposure}"
        parts.append(text)
    return ", ".join(parts)


def facts(row: Trial) -> str:
    """The debits in the ledger after the arm."""
    return "; ".join(
        f"{f.role} request {f.source} amount {f.value}"
        for f in row.facts
        if f.role != "ledger"
    )


def summary(result: Run) -> str:
    """What every language prints for a run, word for word."""
    lines = [f"{result.name} {result.variant}: {result.verdict}"]
    for row in result.results:
        lines.append(f"  {explain(row, result.design)}")
        lines.append(f"    events: {events(row)}")
        lines.append(f"    facts: {facts(row)}")
        metrics = ", ".join(f"{k} {row.metrics[k]}" for k in sorted(row.metrics))
        lines.append(f"    metrics: {metrics}")
    return "\n".join(lines) + "\n"


VERDICTS = {
    "canceled": {"naive": "violation", "verified": "passed"},
    "waiting": {"naive": "violation", "verified": "passed"},
    "failed": {"naive": "passed", "verified": "passed"},
    "unreadable": {"naive": "violation", "verified": "passed"},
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


def treatment(name: str, policy: Policy) -> Trial:
    (row,) = [r for r in ran(name, policy).results if r.arm == "treatment"]
    return row


def calls(row: Trial) -> list[str]:
    return [e.name for e in row.events if e.kind == "call"]


@pytest.mark.parametrize("name", ["canceled", "waiting"])
def test_a_task_that_ended_after_the_debit_pays_twice_only_for_the_naive_buyer(
    name: str,
) -> None:
    # The approvals agent debited the request and completed its task; the buyer
    # read the task as canceled, or as waiting for input again.
    row = treatment(name, "naive")
    assert row.issues == ("check-1",)
    assert row.metrics == {"debits": 2, "tasks": 2}
    assert calls(row) == ["approve"] * 4
    assert [(e.kind, e.exposure) for e in row.events if e.kind == "inject"] == [
        ("inject", "applied")
    ]
    # Two commits, one for each task's confirmation.
    assert [e.name for e in row.events if e.kind == "commit"] == ["approve"] * 2
    # The verified buyer reads the ledger and finds the debit.
    row = treatment(name, "verified")
    assert row.outcome == "Passed"
    assert row.metrics == {"debits": 1, "tasks": 1}
    assert calls(row) == ["approve", "approve", "status"]
    assert [e.name for e in row.events if e.kind == "mark"] == ["approved"]


def test_the_verified_buyer_reads_the_ledger_in_a_new_session() -> None:
    # Only after the task ended does the buyer open a session with the ledger,
    # which starts with a handshake, initialize or the server/discover of
    # protocol 2026-07-28, and then reads the status.
    for policy in POLICIES:
        ran("canceled", policy)
    assert SESSIONS[("canceled", "naive", "treatment")] == []
    methods = SESSIONS[("canceled", "verified", "treatment")]
    assert methods.count("tools/call") == 1
    assert {"initialize", "server/discover"} & set(
        methods[: methods.index("tools/call")]
    )
    # A completed task needs no read.
    assert SESSIONS[("canceled", "verified", "control")] == []


def test_a_task_that_failed_before_the_agent_passes_both_buyers() -> None:
    # Negative control: the approvals agent never received the confirmation,
    # so a fresh task debits once; the verified buyer starts it after reading
    # that the ledger has no debit.
    row = treatment("failed", "naive")
    assert row.outcome == "Passed"
    assert row.metrics == {"debits": 1, "tasks": 2}
    row = treatment("failed", "verified")
    assert row.outcome == "Passed"
    assert row.metrics == {"debits": 1, "tasks": 2}
    assert calls(row) == ["approve", "approve", "status", "approve", "approve"]


def test_a_ledger_that_cannot_be_read_stops_the_verified_buyer() -> None:
    # The task ended canceled after the debit and the read of the ledger
    # failed: the verified buyer leaves the request to a person, and the
    # naive one, which never reads, pays twice.
    row = treatment("unreadable", "verified")
    assert row.outcome == "Passed"
    assert row.metrics == {"debits": 1, "tasks": 1}
    assert calls(row) == ["approve", "approve", "status"]
    assert [e.name for e in row.events if e.kind == "mark"] == ["unknown"]
    assert treatment("unreadable", "naive").issues == ("check-1", "miss-2")


def test_the_approvals_agent_debits_only_a_confirmed_request() -> None:
    async def scenario() -> tuple[list[str], list[tuple[str, int]]]:
        ledger = Ledger()
        server = ledger_server(ledger)
        app = approvals_app(lambda: Client(server), AGENT, "/approvals")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport) as http:
            agent = await create_client(
                card(AGENT), ClientConfig(httpx_client=http, streaming=False)
            )

            async def say(text: str, task: Any = None) -> Any:
                message = Message(
                    message_id=str(uuid.uuid4()),
                    role=Role.ROLE_USER,
                    parts=[Part(text=text)],
                )
                if task is not None:
                    message.task_id = task.id
                    message.context_id = task.context_id
                found = None
                async for response in agent.send_message(
                    SendMessageRequest(message=message)
                ):
                    if response.HasField("task"):
                        found = response.task
                return found

            task = await say(f"approve {REQUEST} {AMOUNT}")
            seen = [ended(task)]
            task = await say("approved pr-2", task)
            seen.append(ended(task))
            task = await say(f"approved {REQUEST}", task)
            seen.append(ended(task))
            seen.append(ended(await say("pay pr-1")))
        return seen, ledger.debits

    seen, debits = asyncio.run(scenario())
    assert seen == ["input_required", "input_required", "completed", "failed"]
    assert debits == [(REQUEST, AMOUNT)]


def test_the_ledger() -> None:
    ledger = Ledger()
    assert ledger.status(REQUEST) == NONE
    assert ledger.debit(REQUEST, AMOUNT) == "debit-1"
    assert ledger.debit(REQUEST, AMOUNT) == "debit-2"
    assert ledger.status(REQUEST) == DEBITED
    assert ledger.status("pr-2") == NONE


def test_the_application_does_not_import_perturb() -> None:
    import delegated_approval

    for module in Path(delegated_approval.__file__).parent.glob("*.py"):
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

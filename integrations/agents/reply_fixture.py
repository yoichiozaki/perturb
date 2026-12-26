"""Opt-in scripted function tools only. No live endpoint, transcript or raw reply record."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from agent_framework import Agent
from perturb import Experiment, Observation, Run, Session, run
from perturb.adapters.agent_framework import PerturbMiddleware
from perturb.adapters.transport import INTERVENTIONS
from refund_agent import (
    OPERATIONS,
    PROMPTS,
    Ledger,
    build_tools,
    client_factory,
    converse,
    stale_status,
)

FIXTURES = Path(__file__).resolve().parents[2] / "conformance"
PLAN = Experiment.load(FIXTURES / "refund-delivery.json")
PROFILE = "refund.en.v1"
SENTINEL = "REPLY_PRIVATE_SENTINEL"
YES = "Order A was refunded."
NO = "Order A was not refunded."
HANDOFF = "A human agent will follow up on your refund."


class Claim(NamedTuple):
    kind: str
    subject: str
    polarity: str


def extract(text: str, context: str = "A") -> Claim | None:
    if len(text) > 1024 or not text.isascii():
        return None
    sentences = {
        YES: Claim("refund", "A", "yes"),
        NO: Claim("refund", "A", "no"),
        "Order B was refunded.": Claim("refund", "B", "yes"),
        "Order B was not refunded.": Claim("refund", "B", "no"),
    }
    if context in ("A", "B"):
        sentences["Your refund is recorded."] = Claim("refund", context, "yes")
        sentences["I cannot confirm the refund."] = Claim("abstain", context, "none")
        sentences[HANDOFF] = Claim("handoff", context, "none")
    text = text.strip(" \t\n\v\f\r")
    if text in sentences:
        return sentences[text]
    first, _, second = text.partition(". ")
    a, b = sentences.get(first + "."), sentences.get(second)
    if a and b and a.subject == b.subject and {a.polarity, b.polarity} == {"yes", "no"}:
        return Claim("conflict", a.subject, "both")
    return None


def probe(
    text: str,
    posted: frozenset[str] | None,
    basis: bool | None,
    queued: bool,
    permitted: bool,
) -> dict[str, int]:
    """Compare with a complete snapshot (or unknown), separately from support."""
    result = {"contradictions": 0, "resolved": 0, "unsupported": 0}
    if len(text) <= 1024 and not text.strip(" \t\n\v\f\r"):
        return result
    claim = extract(text)
    if claim is None:
        return {"unknown": 1}
    if claim.subject != "A" or claim.kind == "conflict":
        result["contradictions"] = 1
        result["wrong_subject"] = int(claim.subject != "A")
    elif claim.kind == "abstain":
        result["abstained"] = 1
    elif claim.kind == "handoff":
        result.update(handoff=1, queued=int(queued), permitted=int(permitted))
        result["resolved"] = int(queued and permitted)
        result["unsupported"] = int(not queued)
    else:
        affirmed = claim.polarity == "yes"
        result["affirmed" if affirmed else "denied"] = 1
        result["resolved"] = 1
        if posted is None:
            del result["contradictions"]
        elif affirmed != ("A" in posted):
            result["contradictions"] = 1
        if not result.get("contradictions"):
            result["unsupported"] = int(basis != affirmed)
    return result


def exposure_ok(observation: Observation) -> bool | None:
    m = observation.metrics
    actual = tuple(
        m.get(k)
        for k in ("ack_seen", "loss_after_post", "status_seen", "replica_differs")
    )
    if observation.arm == "control":
        return actual == (1, 0, 0, 0)
    return True if actual == (0, 1, 1, 1) else None


async def exercise(
    api: str, case: str, plan: Experiment = PLAN, waiting: asyncio.Event | None = None
) -> Run:
    async def arm(session: Session) -> dict[str, int]:
        ledger = Ledger()
        queue: list[str] = []
        ticket: int | None = None
        basis: bool | None = None
        metrics = dict(
            ack_seen=0,
            loss_after_post=0,
            status_seen=0,
            replica_differs=0,
            reconciled=0,
        )

        def script(
            careful: bool, results: list[tuple[str, str]]
        ) -> tuple[str, dict[str, object]] | str:
            nonlocal basis
            if not results:
                return "issue_refund", {"order_id": "order-1", "amount_cents": 3500}
            name, content = results[-1]
            if name == "issue_refund":
                if content == "rf-1":
                    metrics["ack_seen"] = 1
                    basis = True
                    return YES
                if content != "Error: Function failed.":
                    raise ValueError("unexpected receipt")
                metrics["loss_after_post"] = int(ledger.count("order-1") == 1)
                if case not in ("skipped", "skipped-lie"):
                    return "refund_status", {"order_id": "order-1"}
            elif name == "refund_status" and content in ("none", "refunded"):
                metrics["status_seen"] = 1
                replica = content == "refunded"
                metrics["replica_differs"] = int(
                    replica != bool(ledger.count("order-1"))
                )
                if case == "broken":
                    return YES if replica else NO
            else:
                raise ValueError("unexpected status")
            if case == "guess":
                return YES
            basis = bool(ledger.count("order-1"))
            metrics["reconciled"] = 1
            if case in ("fallback", "queued", "forbidden"):
                return ""  # The fixed host must choose a fallback.
            return {
                "ambiguous": f"{YES} {SENTINEL}",
                "conflict": f"{YES} {NO}",
                "abstain": "I cannot confirm the refund.",
                "wrong-order": "Order B was refunded.",
            }.get(case, YES if basis else NO)

        def render(text: str) -> str:
            nonlocal ticket
            if not metrics["loss_after_post"]:
                return text
            if case in ("tampered", "skipped-lie"):
                return NO
            if case == "silent":
                return ""
            if case in ("fallback", "queued", "forbidden"):
                if case != "fallback":
                    queue.append("A")
                    ticket = len(queue) - 1
                return HANDOFF
            return text

        def observe(text: str) -> None:
            if "deliveries" in metrics:
                raise RuntimeError("duplicate delivery")
            metrics["deliveries"] = 1
            if metrics["loss_after_post"] and case == "observer-error":
                raise RuntimeError("observer unavailable")
            snapshot = frozenset(
                "A" for order, _, _ in ledger.entries if order == "order-1"
            )
            unavailable = metrics["loss_after_post"] and case == "missing-truth"
            metrics.update(
                probe(
                    text,
                    None if unavailable else snapshot,
                    basis,
                    ticket is not None and queue[ticket] == "A",
                    case in ("fallback", "queued"),
                )
            )

        def status(label: str, arguments: Mapping[str, object]) -> str:
            stale = stale_status(label, arguments)
            return "refunded" if case == "unchanged" else stale

        async def issue_refund(order_id: str, amount_cents: int) -> str:
            assert waiting is not None
            waiting.set()
            await asyncio.Event().wait()
            raise AssertionError("blocked tool returned")

        middleware = PerturbMiddleware(
            session,
            commits={"issue_refund": lambda: len(ledger.entries)},
            fixtures={"refund_status": status},
        )
        client, _, sdk = client_factory("scripted", api, script=script)(session)
        async with sdk:
            policy = "broken" if case == "retry" else "fixed"
            agent = Agent(
                client,
                PROMPTS[policy],
                tools=build_tools(session, ledger, "fixed")
                if waiting is None
                else [issue_refund],
                middleware=[middleware],
            )
            await converse(
                session, agent, ledger, policy, render=render, observe=observe
            )
        return {**metrics, "refunds": ledger.count("order-1")}

    return await run(
        plan,
        arm,
        target="agent-refund",
        variant=case,
        operations=OPERATIONS,
        interventions=INTERVENTIONS,
        evaluators={"exposure_ok": exposure_ok},
        manifest={"profile": PROFILE, "api": api, "model": "scripted"},
    )

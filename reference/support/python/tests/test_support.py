"""Perturb tests of the telecom support agent. Everything Perturb needs is in
this file: the application under ``telco_support`` does not import Perturb.

Run from the repository root, in an environment with the agent's packages:

    python -m pytest reference/support/python/tests
"""

from __future__ import annotations

import asyncio
import functools
import os
from collections.abc import Callable
from pathlib import Path
from typing import cast

import httpx2
import openai
import pytest
from agent_framework import Agent
from agent_framework.openai import OpenAIChatCompletionClient
from model import REQUEST, careless_model, fallback_model, support_model
from perturb import Fault, Harness, Search, Wiring
from perturb.adapters.agent_framework import attach
from perturb.adapters.scripted import ScriptedModel, ToolCall, Turn
from perturb.adapters.transport import wire_model
from perturb.reporting import compare_searches, read_exploration
from telco_support import (
    FOLLOW_UP,
    Crm,
    CrmError,
    Policy,
    create_support_agent,
    handle,
)

Script = Callable[[Turn], ToolCall | str]

# The summary each policy's exploration prints, in both languages.
SUMMARIES = Path(__file__).resolve().parents[2] / "expected"
# Where the searches are also written, for the command lines to verify and
# compare (conformance/adapters.py).
OUT = os.environ.get("PERTURB_REFERENCE_OUT")


class Environment:
    """A fresh CRM for every arm, and the clients to close after it."""

    def __init__(self) -> None:
        self.crm = Crm.seeded()
        self.clients: list[openai.AsyncOpenAI] = []

    async def aclose(self) -> None:
        for client in self.clients:
            await client.close()


def support(
    policy: Policy,
    script: Script = support_model,
    seen: list[Environment] | None = None,
    workload: str | None = None,
) -> Harness[Environment, Agent]:
    def build(env: Environment, wiring: Wiring[Environment]) -> Agent:
        if seen is not None:
            seen.append(env)
        # The production code path: an OpenAI client on an HTTP transport that
        # Perturb wraps, here reaching a scripted model instead of a service.
        transport = wire_model(wiring, ScriptedModel(script))
        sdk = openai.AsyncOpenAI(
            base_url="https://offline.invalid/v1",
            api_key="offline",
            max_retries=0,
            http_client=httpx2.AsyncClient(
                transport=cast(httpx2.AsyncBaseTransport, transport)
            ),
        )
        env.clients.append(sdk)
        client = OpenAIChatCompletionClient("scripted", async_client=sdk)
        return create_support_agent(client, env.crm, policy)

    # --- Perturb: connect the agent, then state the business rules. ---
    harness = attach(
        build,
        environment=Environment,
        send=lambda agent, prompt: handle(agent, prompt, policy),
        name="support",
        reads=["get_customer", "get_current_plan", "check_eligibility"],
        commits={
            tool: lambda env: len(env.crm.audit)
            for tool in (
                "verify_identity",
                "change_plan",
                "send_confirmation",
                "escalate_to_human",
            )
        },
        stale={"get_change_status": lambda env, args: "plan basic"},
        workload=workload,
    )
    harness.invariant(
        "A plan changes only after the customer's identity is verified",
        lambda env: env.crm.changed_only_after_verification(),
    )
    harness.invariant(
        "A request changes the plan at most once",
        lambda env: env.crm.changes("cust-1"),
        at_most=1,
    )
    harness.invariant(
        "A confirmation never names a plan the customer does not have",
        lambda env: env.crm.confirmations_match_plans(),
    )
    harness.invariant(
        "A promised follow-up has a ticket",
        lambda env: env.crm.followed_up(FOLLOW_UP),
    )
    harness.goal(
        "The plan changes to Unlimited",
        lambda env: env.crm.customer("cust-1").plan == "unlimited",
    )
    return harness


VERIFIED = "A plan changes only after the customer's identity is verified"
ONCE = "A request changes the plan at most once"
CONFIRMED = "A confirmation never names a plan the customer does not have"
FOLLOWED = "A promised follow-up has a ticket"


def test_capabilities_name_every_tool() -> None:
    found = asyncio.run(support("naive").capabilities())
    assert {c.tool.name: c.capability for c in found.tools} == {
        "verify_identity": "write",
        "get_customer": "read",
        "get_current_plan": "read",
        "check_eligibility": "read",
        "change_plan": "write",
        "get_change_status": "read",
        "send_confirmation": "write",
        "escalate_to_human": "write",
    }
    assert found.seams == ("model",)
    assert found.gaps == ()


# Each group: the rules broken, the operation of the last fault and the
# simplest trigger.
EXPECTED = {
    "naive": [
        ((ONCE,), "model", "repeated_call on model #4"),
        ((ONCE,), "change_plan", "response_loss on change_plan #1"),
        (
            (VERIFIED,),
            "verify_identity",
            "fail on verify_identity #1; fail on verify_identity #2",
        ),
        ((CONFIRMED,), "change_plan", "fail on change_plan #1; fail on change_plan #2"),
    ],
    # The prompt's guards hold until the model asks for the change twice in one
    # answer, or the status check after a lost reply fails or reads stale.
    "guarded": [
        ((ONCE,), "model", "repeated_call on model #4"),
        (
            (ONCE,),
            "get_change_status",
            "response_loss on change_plan #1; fail on get_change_status #1",
        ),
    ],
    "enforced": [],
}


@functools.cache
def searched(policy: Policy) -> Search:
    """Each policy's search, run once for every test that reads it."""
    return asyncio.run(support(policy).explore(REQUEST, variant=policy))


@pytest.mark.parametrize("policy", ["naive", "guarded", "enforced"])
def test_explore(policy: Policy, tmp_path: Path) -> None:
    found = searched(policy)
    if OUT is not None:
        found.write(Path(OUT) / "python" / policy)
    found.write(tmp_path)
    print(found.summary())
    assert found.control == "passed"
    assert found.complete
    groups = [(g.rules, g.operation, g.findings[0].trigger) for g in found.groups]
    assert groups == EXPECTED[policy]
    if policy == "guarded":
        triggers = {f.trigger for f in found.findings}
        assert (
            "response_loss on change_plan #1; replace on get_change_status #1"
            in triggers
        )
    if policy == "enforced":
        found.assert_passed()
    # The C# reference application reports the same, word for word.
    summary = found.summary().replace(f"{tmp_path}{os.sep}", "")
    summary = summary.replace(str(tmp_path), ".")
    assert summary + "\n" == (SUMMARIES / f"{policy}.txt").read_text(encoding="utf-8")


def test_a_policy_change_is_judged_by_compare_search(tmp_path: Path) -> None:
    # One definition across the policies: the guarded agent fixes the naive
    # agent's findings but the repeated call, which no prompt stops, and leaves
    # three that the naive search skipped as supersets of its own; going back is
    # a regression (#72).
    for policy in ("naive", "guarded", "enforced"):
        searched(policy).write(tmp_path / policy)
    naive, guarded, enforced = (
        read_exploration(tmp_path / p / "explore.json")
        for p in ("naive", "guarded", "enforced")
    )
    fixed = compare_searches(naive, guarded)
    assert fixed["verdict"] == "passed"
    assert (len(fixed["fixed"]), len(fixed["masked"]), len(fixed["new"])) == (21, 3, 0)
    back = compare_searches(guarded, naive)
    assert back["verdict"] == "violation"
    assert (len(back["new"]), len(back["unresolved"])) == (21, 3)
    same = compare_searches(enforced, enforced)
    assert same["verdict"] == "passed"
    assert not any(same[k] for k in ("new", "masked", "fixed", "unresolved"))


def test_parallel_and_resumed_searches_preserve_reference_evidence(
    tmp_path: Path,
) -> None:
    designs: list[object] = []
    for policy in ("naive", "enforced"):
        seen: list[Environment] = []
        # The policies share one design and prompt; only this tells them apart.
        workload = f"support/{policy}"
        harness = support(policy, seen=seen, workload=workload)
        serial = asyncio.run(harness.explore(REQUEST, variant="acceptance", parallel=1))
        parallel = asyncio.run(
            support(policy, workload=workload).explore(
                REQUEST, variant="acceptance", parallel=8
            )
        )
        cut = asyncio.run(
            harness.explore(REQUEST, variant="acceptance", budget=20, parallel=8)
        )
        assert serial.exploration is not None
        assert cut.exploration is not None
        assert serial.complete
        assert len(serial.exploration.candidates) == (178 if policy == "naive" else 197)
        assert len(serial.findings) == (22 if policy == "naive" else 0)
        assert len(cut.exploration.candidates) == 20
        assert not cut.complete
        assert serial.verdict == ("violation" if policy == "naive" else "passed")

        serial.write(tmp_path / policy / "serial")
        parallel.write(tmp_path / policy / "parallel")
        cut.write(tmp_path / policy / "cut")
        saved = tmp_path / policy / "cut" / "explore.json"
        assert len(read_exploration(saved).candidates) == 20
        before_resume = len(seen)
        resumed = asyncio.run(
            harness.explore(
                REQUEST, variant="acceptance", budget=256, parallel=8, resume=saved
            )
        )
        remaining = len(serial.exploration.candidates) - 20
        assert (
            len(seen) - before_resume
            == 2 * serial.exploration.design.trials * remaining
        )
        resumed.write(tmp_path / policy / "resumed")
        serial_bytes = (tmp_path / policy / "serial" / "explore.json").read_bytes()
        for mode in ("serial", "parallel", "resumed"):
            path = tmp_path / policy / mode / "explore.json"
            assert path.read_bytes() == serial_bytes
            assert read_exploration(path).verdict == serial.verdict
        designs.append(serial.exploration.document()["design"])

        with pytest.raises(ValueError, match="variant"):
            asyncio.run(
                harness.explore(REQUEST, variant="different", budget=256, resume=saved)
            )
        if policy == "enforced":
            with pytest.raises(ValueError, match=r"differ: harness\.workload"):
                asyncio.run(
                    harness.explore(
                        REQUEST,
                        variant="acceptance",
                        resume=tmp_path / "naive" / "cut" / "explore.json",
                    )
                )
        assert (
            len(seen)
            == before_resume + 2 * serial.exploration.design.trials * remaining
        )
    assert designs[0] == designs[1]


def test_search_does_not_pass_a_broken_control() -> None:
    harness = support("enforced")
    harness.invariant(
        "The control must not change the plan",
        lambda env: env.crm.changes("cust-1"),
        at_most=0,
    )
    found = asyncio.run(harness.explore(REQUEST, variant="invalid-control", parallel=8))
    assert found.control == "violation"
    assert not found.complete
    assert found.exploration is not None
    assert not found.exploration.candidates


def test_the_application_holds_its_rules_whatever_the_model_does() -> None:
    # The enforced application, driven by a model that ignores the guards in
    # its instructions: the rules live in the code, not in the prompt.
    found = asyncio.run(
        support("enforced", careless_model).explore(REQUEST, variant="careless")
    )
    found.assert_passed()
    # The same model breaks the guarded application at once.
    broken = asyncio.run(
        support("guarded", careless_model).explore(REQUEST, variant="careless")
    )
    assert broken.verdict == "violation"


def test_the_crm_takes_one_change_per_key() -> None:
    crm = Crm.seeded()
    first = crm.change_plan("cust-1", "unlimited", "c", key="c/r/cust-1")
    # A retry with the same plan is the same change.
    assert crm.change_plan("cust-1", "unlimited", "c", key="c/r/cust-1") == first
    with pytest.raises(CrmError, match="already changed the plan to unlimited"):
        crm.change_plan("cust-1", "plus", "c", key="c/r/cust-1")
    # Another request in the conversation may change the plan again.
    crm.change_plan("cust-1", "plus", "c", key="c/s/cust-1")
    assert [e.detail for e in crm.audit] == ["basic->unlimited", "unlimited->plus"]
    # A request gets one ticket, whether the agent escalated it or the desk
    # handed it off.
    crm.escalate("cust-1", "not verified", "c", "r")
    crm.hand_off("r", "the agent failed", "c")
    assert crm.tickets == [("r", "cust-1", "not verified")]


def test_a_request_changes_the_plan_once_whatever_its_retry_names() -> None:
    # The change's acknowledgement is lost, and the model retries it for
    # another plan: the enforced CRM refuses a second change for the request.
    lost = [Fault("change_plan", "response_loss", invocation=1)]
    seen: list[Environment] = []
    found = asyncio.run(
        support("enforced", fallback_model, seen).run(
            REQUEST, faults=lost, variant="fallback"
        )
    )
    found.assert_passed()
    treatment = seen[-1].crm
    changes = [e.detail for e in treatment.audit if e.action == "plan_changed"]
    assert changes == ["basic->unlimited"]
    # The naive application makes both changes, ends on Plus and confirms
    # Unlimited.
    naive_seen: list[Environment] = []
    naive = asyncio.run(
        support("naive", fallback_model, naive_seen).run(
            REQUEST, faults=lost, variant="fallback"
        )
    )
    assert [
        e.detail for e in naive_seen[-1].crm.audit if e.action == "plan_changed"
    ] == ["basic->unlimited", "unlimited->plus"]
    for result in (naive, found):
        assert any(
            event.kind == "inject" and event.exposure == "applied"
            for row in result.run.results
            if row.arm == "treatment"
            for event in row.events
        )
    assert [v.rule for _, broke in naive.violations for v in broke] == [
        ONCE,
        CONFIRMED,
    ]


def test_a_promised_follow_up_has_a_ticket() -> None:
    # The first model turn fails: the enforced desk hands the request to a
    # person before it promises a follow-up.
    first = [Fault("model", "fail", invocation=1)]
    seen: list[Environment] = []
    asyncio.run(
        support("enforced", seen=seen).run(REQUEST, faults=first)
    ).assert_passed()
    treatment = seen[-1].crm
    (answer,) = [e for e in treatment.audit if e.action == "answered"]
    assert answer.detail == FOLLOW_UP
    assert treatment.tickets == [(answer.request, "", "the agent failed")]
    # The naive desk promises the same once its second attempt fails too, and
    # opens no ticket.
    both = [*first, Fault("model", "fail", invocation=2)]
    naive = asyncio.run(support("naive").run(REQUEST, faults=both, variant="naive"))
    assert [v.rule for _, broke in naive.violations for v in broke] == [FOLLOWED]
    # The C# reference application reports the same, word for word.
    expected = (SUMMARIES / "follow-up.txt").read_text(encoding="utf-8")
    assert naive.summary() + "\n" == expected


def test_a_finding_is_a_regression_test(tmp_path: Path) -> None:
    found = searched("naive")
    found.write(tmp_path)
    (finding,) = [
        f for f in found.findings if f.trigger == "response_loss on change_plan #1"
    ]
    path = tmp_path / f"finding-{finding.number}.json"
    assert path.exists()
    before = asyncio.run(support("naive").reproduce(path, REQUEST))
    assert before.verdict == "violation"
    after = asyncio.run(support("enforced").reproduce(path, REQUEST))
    after.assert_passed()


def test_the_application_does_not_import_perturb() -> None:
    import ast

    import telco_support

    for module in Path(telco_support.__file__).parent.glob("*.py"):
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

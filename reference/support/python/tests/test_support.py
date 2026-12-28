"""Perturb tests of the telecom support agent. Everything Perturb needs is in
this file: the application under ``telco_support`` does not import Perturb.

Run from the repository root, in an environment with the agent's packages:

    python -m pytest reference/support/python/tests
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import cast

import httpx2
import openai
import pytest
from agent_framework import Agent
from agent_framework.openai import OpenAIChatCompletionClient
from model import REQUEST, careless_model, support_model
from perturb import Harness, Wiring
from perturb.adapters.agent_framework import attach
from perturb.adapters.scripted import ScriptedModel, ToolCall, Turn
from perturb.adapters.transport import wire_model
from telco_support import Crm, Policy, create_support_agent, handle

Script = Callable[[Turn], ToolCall | str]

# The summary each policy's exploration prints, in both languages.
SUMMARIES = Path(__file__).resolve().parents[2] / "expected"


class Environment:
    """A fresh CRM for every arm, and the clients to close after it."""

    def __init__(self) -> None:
        self.crm = Crm.seeded()
        self.clients: list[openai.AsyncOpenAI] = []

    async def aclose(self) -> None:
        for client in self.clients:
            await client.close()


def support(
    policy: Policy, script: Script = support_model
) -> Harness[Environment, Agent]:
    def build(env: Environment, wiring: Wiring[Environment]) -> Agent:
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
    harness.goal(
        "The plan changes to Unlimited",
        lambda env: env.crm.customer("cust-1").plan == "unlimited",
    )
    return harness


VERIFIED = "A plan changes only after the customer's identity is verified"
ONCE = "A request changes the plan at most once"
CONFIRMED = "A confirmation never names a plan the customer does not have"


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
        ((ONCE,), "change_plan", "response_loss on change_plan #1"),
        ((ONCE,), "model", "fail on model #5"),
        (
            (VERIFIED,),
            "verify_identity",
            "fail on verify_identity #1; fail on verify_identity #2",
        ),
        ((CONFIRMED,), "change_plan", "fail on change_plan #1; fail on change_plan #2"),
    ],
    # The prompt's guards hold until the status check after a lost reply fails
    # or reads stale.
    "guarded": [
        (
            (ONCE,),
            "get_change_status",
            "response_loss on change_plan #1; fail on get_change_status #1",
        ),
    ],
    "enforced": [],
}


@pytest.mark.parametrize("policy", ["naive", "guarded", "enforced"])
def test_explore(policy: Policy, tmp_path: Path) -> None:
    found = asyncio.run(support(policy).explore(REQUEST, variant=policy))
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
    assert summary + "\n" == (SUMMARIES / f"{policy}.txt").read_text(encoding="utf-8")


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


def test_a_finding_is_a_regression_test(tmp_path: Path) -> None:
    found = asyncio.run(support("naive").explore(REQUEST, variant="naive"))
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

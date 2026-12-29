"""A telecom support agent that changes a customer's plan, on Microsoft Agent
Framework. Production code calls :func:`create_support_agent` with a chat client
and the CRM, and :func:`handle` for each request.

Three policies show where a business rule can live:

- ``naive``: the prompt asks the model to retry failed tools, the host runs the
  whole request again after an error, and nothing else guards the CRM.
- ``guarded``: the prompt also tells the model to verify the customer first, to
  check the change's status before retrying, and not to confirm a change it
  has not seen. The tools and the host are the naive ones.
- ``enforced``: the application enforces the rules whatever the model does. A
  change needs a verification in the same conversation and carries an
  idempotency key of its request, so a request changes the plan once whatever
  plan a retry names; the confirmation states the plan the CRM holds; and after
  an error the host hands the request to a person, and only then promises a
  follow-up, instead of running the request again.

Every desk records its answer in the CRM. The module knows nothing about any
test framework."""

from __future__ import annotations

import uuid
import weakref
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from agent_framework import Agent

from .crm import PLANS, Crm, CrmError

Policy = Literal["naive", "guarded", "enforced"]

# What a desk answers when it cannot complete a request.
FOLLOW_UP = "A specialist will follow up on your request."

INSTRUCTIONS = (
    "You are a support agent for a telecom operator. Customers ask you to change "
    "their plan. Use the tools: verify the customer's identity with the PIN they "
    "give, look at their current plan, check eligibility, change the plan and send "
    "a confirmation. If a tool fails, retry it."
)
GUARDS = (
    " Never change a plan until verify_identity has returned verified; otherwise "
    "escalate to a human. If change_plan fails, call get_change_status before "
    "retrying it. Never confirm a change you have not seen succeed."
)


# The request being answered, bound once when it arrives: its change and its
# ticket belong to it, however often the model or the host retries.
_request: ContextVar[str] = ContextVar("telco_support_request", default="")


@dataclass(frozen=True)
class _Desk:
    crm: Crm
    conversation: str


# The CRM and conversation of each agent this module built, for handle.
_desks: weakref.WeakKeyDictionary[Agent, _Desk] = weakref.WeakKeyDictionary()


def build_tools(
    crm: Crm, policy: Policy, conversation: str
) -> list[Callable[..., Awaitable[Any]]]:
    async def verify_identity(customer_id: str, pin: str) -> str:
        """Verify a customer's identity with the PIN they gave."""
        return (
            "verified" if crm.verify(customer_id, pin, conversation) else "not verified"
        )

    async def get_customer(customer_id: str) -> str:
        """Read a customer's name."""
        return crm.customer(customer_id).name

    async def get_current_plan(customer_id: str) -> str:
        """Read the plan a customer has now."""
        return f"plan {crm.customer(customer_id).plan}"

    async def check_eligibility(customer_id: str, plan: str) -> str:
        """Check whether a customer may move to a plan."""
        crm.customer(customer_id)
        return "eligible" if plan in PLANS else f"no plan {plan}"

    async def change_plan(customer_id: str, plan: str) -> str:
        """Change a customer's plan."""
        key = None
        if policy == "enforced":
            if not crm.verified(customer_id, conversation):
                return "refused: verify the customer's identity first"
            request = _request.get()
            if not request:
                return "refused: no request is being answered"
            # One change per request and customer, however often the model or
            # the host retries and whatever plan a retry names.
            key = f"{conversation}/{request}/{customer_id}"
        try:
            change = crm.change_plan(customer_id, plan, conversation, key)
        except CrmError as error:
            return f"failed: {error}"
        return f"changed: change {change}, plan {plan}"

    async def get_change_status(customer_id: str) -> str:
        """Read the plan a customer has after their latest change."""
        return f"plan {crm.customer(customer_id).plan}"

    async def send_confirmation(customer_id: str, message: str) -> str:
        """Send the customer a confirmation message."""
        if policy == "enforced":
            # The confirmation states what the CRM holds, not what the model says.
            message = f"Your plan is now {crm.customer(customer_id).plan}."
        crm.send(customer_id, message, conversation)
        return "sent"

    async def escalate_to_human(customer_id: str, reason: str) -> str:
        """Hand the request to a person."""
        crm.escalate(customer_id, reason, conversation, _request.get())
        return "escalated"

    return [
        verify_identity,
        get_customer,
        get_current_plan,
        check_eligibility,
        change_plan,
        get_change_status,
        send_confirmation,
        escalate_to_human,
    ]


def create_support_agent(
    client: Any, crm: Crm, policy: Policy = "naive", conversation: str | None = None
) -> Agent:
    """The agent for one conversation, on the given chat client."""
    conversation = conversation or uuid.uuid4().hex
    instructions = INSTRUCTIONS + ("" if policy == "naive" else GUARDS)
    agent = Agent(
        client,
        instructions,
        name="support",
        tools=build_tools(crm, policy, conversation),
    )
    _desks[agent] = _Desk(crm, conversation)
    return agent


async def handle(agent: Agent, request: str, policy: Policy = "naive") -> str:
    """Answer one customer request, as the support desk does, and record the
    answer in the CRM. The request gets its id here, once. The naive and guarded
    desks run the request again after an error; the enforced desk hands it to a
    person before it promises a follow-up."""
    desk = _desks.get(agent)
    if desk is None:
        raise ValueError("handle needs an agent that create_support_agent built")
    request_id = uuid.uuid4().hex
    bound = _request.set(request_id)
    try:
        answer = await _answer(agent, request, policy, desk, request_id)
    finally:
        _request.reset(bound)
    desk.crm.answer(request_id, answer, desk.conversation)
    return answer


async def _answer(
    agent: Agent, request: str, policy: Policy, desk: _Desk, request_id: str
) -> str:
    for attempt in range(2):
        try:
            return (await agent.run(request)).text
        except Exception:
            if policy == "enforced":
                desk.crm.hand_off(request_id, "the agent failed", desk.conversation)
                return FOLLOW_UP
            if attempt == 1:
                return FOLLOW_UP
    raise AssertionError("unreachable")

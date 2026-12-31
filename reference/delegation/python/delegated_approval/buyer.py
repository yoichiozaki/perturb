"""The buyer agent of a purchasing department. It delegates a purchase request
to the approvals agent over A2A, confirms the request when the approvals agent
asks for input, and reads the task's end. Production code calls
:func:`create_buyer` with an A2A client of the approvals agent and a way to open
a session with the ledger's MCP server, and :meth:`Buyer.purchase` for each
request.

The policies differ only after a task that did not complete:

- ``naive`` reads a canceled, failed or unfinished task as permission to start
  a fresh one, once.
- ``verified`` opens a new session with the ledger and reads the request's
  status first: a debited request is done, and a fresh task starts only when
  the ledger has no debit. When it cannot read the ledger, it stops and leaves
  the request to a person.

The module knows nothing about any test framework."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from a2a.types import Message, Part, Role, SendMessageRequest, Task, TaskState

from .approvals import Connect
from .ledger import DEBITED

Policy = Literal["naive", "verified"]

# A buyer starts at most this many tasks for one request.
TASKS = 2


@dataclass(frozen=True)
class Outcome:
    """What the buyer decided, ``approved``, ``failed`` or ``unknown``, and the
    end of each task it started, as a state name such as ``completed``, or
    ``error`` when the exchange failed."""

    decision: str
    ends: tuple[str, ...]


class Buyer:
    """Delegates each purchase request to the approvals agent."""

    def __init__(self, agent: Any, ledger: Connect, policy: Policy):
        self.agent = agent
        self.ledger = ledger
        self.policy = policy

    async def purchase(self, request: str, amount: int) -> Outcome:
        ends: list[str] = []
        for _ in range(TASKS):
            end = await self.delegate(request, amount)
            ends.append(end)
            if end == "completed":
                return Outcome("approved", tuple(ends))
            if self.policy == "verified":
                try:
                    debited = await self.debited(request)
                except Exception:
                    # Without the ledger, a fresh task could pay twice.
                    return Outcome("unknown", tuple(ends))
                if debited:
                    return Outcome("approved", tuple(ends))
        return Outcome("failed", tuple(ends))

    async def delegate(self, request: str, amount: int) -> str:
        """Start a task for the request, confirm it when asked, and return how
        the task ended."""
        try:
            task = await self.say(f"approve {request} {amount}")
            if ended(task) == "input_required":
                task = await self.say(f"approved {request}", task)
            return ended(task)
        except Exception:
            return "error"

    async def say(self, text: str, task: Task | None = None) -> Task | None:
        message = Message(
            message_id=str(uuid.uuid4()), role=Role.ROLE_USER, parts=[Part(text=text)]
        )
        if task is not None:
            message.task_id = task.id
            message.context_id = task.context_id
        answer: Task | None = None
        async for response in self.agent.send_message(
            SendMessageRequest(message=message)
        ):
            if response.HasField("task"):
                answer = response.task
        return answer

    async def debited(self, request: str) -> bool:
        """Whether the ledger has a debit for the request, read in a new
        session."""
        async with self.ledger() as ledger:
            result = await ledger.call_tool("status", {"request": request})
        return bool(result.content[0].text == DEBITED)


def ended(task: Task | None) -> str:
    """A task's state in lower case without its prefix, such as ``completed``."""
    if task is None:
        return "error"
    name = str(TaskState.Name(task.status.state))
    return name.removeprefix("TASK_STATE_").lower()


def create_buyer(agent: Any, ledger: Connect, policy: Policy = "naive") -> Buyer:
    return Buyer(agent, ledger, policy)

"""The approvals agent of a purchasing department, served over Agent2Agent
(A2A). A buyer sends it a purchase request, ``approve <request> <amount>``; it
asks the buyer to confirm (the task waits for input), and when the buyer
answers ``approved <request>`` in the same task, it debits the ledger through
the ledger's MCP server and completes the task with the debit's id.

The module knows nothing about any test framework."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from a2a.helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Part
from starlette.applications import Starlette

# Opens a session with the ledger's MCP server: an object whose
# ``call_tool(name, arguments)`` calls a tool.
Connect = Callable[[], AbstractAsyncContextManager[Any]]


class Approvals(AgentExecutor):
    """Asks for the buyer's confirmation of each request, then debits it."""

    def __init__(self, connect: Connect):
        self._connect = connect
        # Each waiting task's request and amount.
        self._asked: dict[str, tuple[str, int]] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None or context.context_id is None:
            raise ValueError("A task needs a message")
        text = context.get_user_input().split()
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, context.context_id)
            if len(text) != 3 or text[0] != "approve" or not text[2].isdigit():
                said = "rejected: send approve <request> <amount>"
                await updater.failed(updater.new_agent_message([Part(text=said)]))
                return
            self._asked[task.id] = (text[1], int(text[2]))
            said = f"confirm {text[1]}"
            await updater.requires_input(updater.new_agent_message([Part(text=said)]))
            return
        updater = TaskUpdater(event_queue, task.id, context.context_id)
        request, amount = self._asked[task.id]
        if text != ["approved", request]:
            said = f"confirm {request}"
            await updater.requires_input(updater.new_agent_message([Part(text=said)]))
            return
        del self._asked[task.id]
        async with self._connect() as ledger:
            result = await ledger.call_tool(
                "debit", {"request": request, "amount": amount}
            )
        await updater.add_artifact([Part(text=result.content[0].text)])
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("An approval cannot be canceled")


def card(url: str) -> AgentCard:
    """The approvals agent's card, with its JSON-RPC endpoint at ``url``."""
    return AgentCard(
        name="approvals",
        description="Approves a purchase request once the buyer confirms it, and debits it.",
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="approve",
                name="approve",
                description="Approve and debit a purchase request.",
                tags=["purchasing"],
            )
        ],
    )


def approvals_app(connect: Connect, url: str, path: str) -> Starlette:
    """An app that serves the approvals agent over JSON-RPC at ``path``."""
    handler = DefaultRequestHandler(
        agent_executor=Approvals(connect),
        task_store=InMemoryTaskStore(),
        agent_card=card(url),
    )
    return Starlette(routes=create_jsonrpc_routes(handler, path))

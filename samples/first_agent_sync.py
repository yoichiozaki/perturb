"""The synchronous twin of first_agent.py: plain ``def`` tools and a plain ``def``
agent under the same definition. Runs offline with only perturb-agents installed.

``--model`` lets a scripted model decide each step through the synchronous
``openai.OpenAI`` client, still offline; it needs ``openai`` and ``httpx2``."""

import asyncio
import json
import sys
from collections.abc import Callable
from typing import Any, Literal

from perturb import Check, Experiment, Fault, Injected, Scenario, Session, run
from perturb.adapters.scripted import ScriptedModel, ToolCall, Turn
from perturb.adapters.sync import scenario
from perturb.adapters.tools import instrument
from perturb.reporting import explain

PLAN = Experiment(
    "first-agent",
    "refund-agent",
    "A lost refund acknowledgement never causes a second refund.",
    (Fault("issue_refund", "response_loss", invocation=1),),
    (Check("max", "refunds", 1),),
    trials=5,
)
OPERATIONS: dict[str, Literal["read", "write", "call"]] = {
    "issue_refund": "write",
    "refund_status": "read",
}


Tools = list[Callable[..., Any]]


def refund_tools(session: Session, ledger: list[str]) -> Tools:
    def issue_refund() -> int:
        """Refund the order."""
        ledger.append("order-1")
        return len(ledger)

    def refund_status() -> str:
        """Tell whether the order is refunded."""
        return "refunded" if "order-1" in ledger else "none"

    return instrument(
        session,
        [issue_refund, refund_status],
        commits={"issue_refund": lambda: len(ledger)},
    )


def refund_agent(check_before_retry: bool) -> Scenario:
    def agent(session: Session) -> dict[str, int]:
        ledger: list[str] = []  # the system of record, created fresh for every arm
        issue_refund, refund_status = refund_tools(session, ledger)
        for _ in range(2):  # retry once when the refund call fails
            try:
                issue_refund()
                break
            except Injected:
                if check_before_retry and refund_status() == "refunded":
                    break
        return {"refunds": len(ledger)}

    return scenario(agent)


def direct(session: Session, model: ScriptedModel) -> Any:
    """Send the model's requests past Perturb: PLAN has no model operation, so
    they leave no events and the record stays that of the agent above."""
    return model


def model_agent(
    check_before_retry: bool,
    connect: Callable[[Session, ScriptedModel], Any] = direct,
) -> Scenario:
    """The same agent with a scripted model making its decisions. ``connect``
    returns the transport of its client, for example a ``FaultTransport``."""
    import httpx2
    import openai

    def decide(turn: Turn) -> ToolCall | str:
        if turn.last is None:
            return ToolCall("issue_refund")
        name, text = turn.last
        if name == "issue_refund" and text == "failed":
            if turn.called("issue_refund") == 2:
                return "The refund failed."
            return ToolCall("refund_status" if check_before_retry else "issue_refund")
        if name == "refund_status" and text != "refunded":
            return ToolCall("issue_refund")
        return "The order is refunded."

    def agent(session: Session) -> dict[str, int]:
        ledger: list[str] = []
        tools = {tool.__name__: tool for tool in refund_tools(session, ledger)}
        messages: list[Any] = [{"role": "user", "content": "Refund order-1."}]
        offered: list[Any] = [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.__doc__,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for name, tool in tools.items()
        ]
        with openai.OpenAI(
            base_url="https://offline.invalid/v1/",
            api_key="offline",
            http_client=httpx2.Client(
                transport=connect(session, ScriptedModel(decide))
            ),
        ) as client:
            while True:
                answer = client.chat.completions.create(
                    model="scripted", messages=messages, tools=offered
                )
                message = answer.choices[0].message
                if not message.tool_calls:
                    return {"refunds": len(ledger)}
                messages.append(message.model_dump(exclude_none=True))
                for call in message.tool_calls:
                    assert call.type == "function"
                    arguments = json.loads(call.function.arguments)
                    try:
                        text = str(tools[call.function.name](**arguments))
                    except Injected:
                        text = "failed"
                    messages.append(
                        {"role": "tool", "tool_call_id": call.id, "content": text}
                    )

    return scenario(agent)


async def main(
    agent: Callable[[bool], Scenario] = refund_agent,
) -> None:
    for variant, fixed in (("broken", False), ("fixed", True)):
        result = await run(
            PLAN,
            agent(fixed),
            target="refund-agent",
            operations=OPERATIONS,
            variant=variant,
        )
        print(variant, "passed" if result.passed else "failed")
        for row in result.results:
            if row.outcome != "Passed":
                print("  " + explain(row, result.design))


if __name__ == "__main__":
    asyncio.run(main(model_agent if "--model" in sys.argv[1:] else refund_agent))

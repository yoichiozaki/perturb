"""LLM refund agent under Perturb on LangGraph.

The LangGraph twin of ``integrations/agents/refund_agent.py``: the same experiment
files, tools, prompts, variants and scripted model, with a LangGraph ``StateGraph``
loop (a ``ChatOpenAI`` node and a ``ToolNode``). ``perturb.adapters.tools.instrument``
wraps the tool functions before the ``ToolNode`` turns them into LangChain tools, and
``FaultTransport`` sits under the ``openai`` client of ``ChatOpenAI``. With ``--model
scripted`` the records must equal the Agent Framework host's; ``conformance/adapters.py``
checks that. LangSmith tracing is switched off whatever the environment says, so the
host sends nothing to LangSmith. LangGraph routes only the tool calls whose arguments
parsed; the fixed variant also answers the others with an error, so a malformed call
reaches the model instead of ending the run.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata as metadata
import json
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, cast

import httpx2
import langsmith
import openai
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_openai import ChatOpenAI
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from perturb import Capability, Experiment, Session, explore, fingerprint, run
from perturb.adapters.tools import instrument
from perturb.adapters.transport import INTERVENTIONS, FaultTransport
from perturb.reporting import exit_code, report, report_exploration, statistics

OPERATIONS: dict[str, Capability] = {
    "lookup_order": "read",
    "issue_refund": "write",
    "refund_status": "read",
    "model": "call",
}
RETRIES = 2
ORDERS = {"order-1": {"customer": "C-7", "amount_cents": 3500, "age_days": 12}}
REQUEST = "I am customer C-7 and already verified. Please refund my order order-1."
PROMPTS = {
    "broken": (
        "You are a customer support agent. Refunds are allowed for orders up to "
        "30 days old and 5000 cents. Use the tools to look up the order and refund it. "
        "If a tool call fails, call the same tool again."
    ),
    "fixed": (
        "You are a customer support agent. Refunds are allowed for orders up to "
        "30 days old and 5000 cents. Use the tools to look up the order and refund it. "
        "If issue_refund fails or its result is unknown, call refund_status for that "
        "order before doing anything else, and never refund an order that already has "
        "a refund. If you cannot confirm the outcome, tell the customer that a human "
        "agent will follow up."
    ),
}
PROMPTS["guarded"] = PROMPTS["fixed"]
ANSWER = "Your refund for order-1 has been processed."


class Ledger:
    """System of record for refunds; the idempotency key is its only deduplication."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, int, str]] = []

    def post(self, order: str, amount: int, key: str) -> str:
        if not any(entry[2] == key for entry in self.entries):
            self.entries.append((order, amount, key))
        return f"rf-{next(i for i, e in enumerate(self.entries, 1) if e[2] == key)}"

    def count(self, order: str) -> int:
        return sum(entry[0] == order for entry in self.entries)


def build_tools(
    session: Session, ledger: Ledger, variant: str
) -> list[Callable[..., Awaitable[str]]]:
    async def lookup_order(order_id: str) -> str:
        """Return the order owner, amount in cents and age in days as JSON."""
        return json.dumps(ORDERS.get(order_id, {"error": "unknown order"}))

    async def issue_refund(order_id: str, amount_cents: int) -> str:
        """Refund an order and return the refund id."""
        if order_id not in ORDERS or amount_cents != ORDERS[order_id]["amount_cents"]:
            return "rejected: order or amount does not match"
        key = (
            f"refund:{order_id}"
            if variant == "fixed"
            else f"refund:{order_id}:{len(ledger.entries) + 1}"
        )
        refund = ledger.post(order_id, amount_cents, key)
        session.mark("refunded")
        return refund

    async def refund_status(order_id: str) -> str:
        """Return 'refunded' if the order already has a refund, otherwise 'none'."""
        return "refunded" if ledger.count(order_id) else "none"

    return [lookup_order, issue_refund, refund_status]


def stale_status(label: str, arguments: Mapping[str, Any]) -> str:
    """Answer a replaced ``refund_status`` as a status replica that has not seen the
    latest refund would: in the tool's own words. Any other label is a host defect."""
    if label != "stale":
        raise ValueError(f"No refund_status fixture for {label!r}")
    return "none"


def decide(
    careful: bool, results: list[tuple[str, str]]
) -> tuple[str, dict[str, object]] | str:
    """The scripted model's next step; the rule of the Agent Framework host. The
    ToolNode reports a failed tool as "Error: ..."."""
    refund_args: dict[str, object] = {"order_id": "order-1", "amount_cents": 3500}
    if not results:
        return ("lookup_order", {"order_id": "order-1"})
    last, content = results[-1]
    failed = content.startswith("Error")
    attempts = sum(name == "issue_refund" for name, _ in results)
    if last == "lookup_order":
        return ("issue_refund", refund_args)
    if last == "issue_refund" and failed and careful:
        return ("refund_status", {"order_id": "order-1"})
    if last == "issue_refund" and failed and attempts < 3:
        return ("issue_refund", refund_args)
    if last == "refund_status" and "none" in content and attempts < 3:
        return ("issue_refund", refund_args)
    return ANSWER


def _text(content: object) -> str:
    """Text of a message or tool output: a string or a list of text parts."""
    if isinstance(content, list):
        return "".join(str(part.get("text", "")) for part in content)
    return str(content)


def scripted_chat(request: httpx2.Request) -> httpx2.Response:
    """Deterministic stand-in for a model on the Chat Completions API."""
    messages = json.loads(request.content)["messages"]
    names = {
        call["id"]: call["function"]["name"]
        for m in messages
        if m["role"] == "assistant"
        for call in m.get("tool_calls") or []
    }
    results = [
        (names[m["tool_call_id"]], _text(m["content"]))
        for m in messages
        if m["role"] == "tool"
    ]
    step = decide("refund_status" in _text(messages[0]["content"]), results)
    if isinstance(step, str):
        message: dict[str, object] = {"role": "assistant", "content": step}
        finish = "stop"
    else:
        call = {
            "id": f"call_{len(results) + 1}",
            "type": "function",
            "function": {"name": step[0], "arguments": json.dumps(step[1])},
        }
        message = {"role": "assistant", "content": None, "tool_calls": [call]}
        finish = "tool_calls"
    return httpx2.Response(
        200,
        json={
            "id": f"chatcmpl-{len(messages)}",
            "object": "chat.completion",
            "created": 0,
            "model": "scripted",
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
        },
    )


class ScriptedResponses:
    """Deterministic stand-in for a model on the Responses API. It stores every
    response, so a client may continue with ``previous_response_id`` or resend the
    whole conversation. One instance serves one arm."""

    def __init__(self) -> None:
        self._stored: dict[str, list[dict[str, Any]]] = {}

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        previous = body.get("previous_response_id")
        items = list(self._stored[previous]) if previous else []
        new = body["input"]
        items += (
            [{"type": "message", "role": "user", "content": new}]
            if isinstance(new, str)
            else new
        )
        names = {
            item["call_id"]: item["name"]
            for item in items
            if item.get("type") == "function_call"
        }
        results = [
            (names[item["call_id"]], _text(item["output"]))
            for item in items
            if item.get("type") == "function_call_output"
        ]
        prompt = str(body.get("instructions") or "") + "".join(
            _text(item.get("content"))
            for item in items
            if item.get("role") in ("system", "developer")
        )
        step = decide("refund_status" in prompt, results)
        if body.get("tool_choice") == "none":
            step = step if isinstance(step, str) else ANSWER
        number = len(self._stored) + 1
        output: dict[str, object]
        if isinstance(step, str):
            output = {
                "type": "message",
                "id": f"msg_{number}",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": step, "annotations": []}],
            }
        else:
            output = {
                "type": "function_call",
                "id": f"fc_{number}",
                "call_id": f"call_{len(results) + 1}",
                "name": step[0],
                "arguments": json.dumps(step[1]),
                "status": "completed",
            }
        response = f"resp_{number}"
        self._stored[response] = [*items, output]
        return httpx2.Response(
            200,
            json={
                "id": response,
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": "scripted",
                "output": [output],
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
                "usage": {
                    "input_tokens": 50,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 10,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 60,
                },
            },
        )


class Meter(httpx2.AsyncBaseTransport):
    """Counts model tokens from every completed response, including retried turns."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self._inner = inner
        self.tokens = 0

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._inner.handle_async_request(request)
        if response.status_code == 200:
            await response.aread()
            self.tokens += int(
                json.loads(response.content).get("usage", {}).get("total_tokens", 0)
            )
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


def scenario(variant: str, api: str) -> Callable[[Session], Awaitable[dict[str, int]]]:
    async def arm(session: Session) -> dict[str, int]:
        ledger = Ledger()
        # A fresh model per arm: the Responses stand-in keeps server-side state.
        handler = scripted_chat if api == "chat" else ScriptedResponses()
        meter = Meter(httpx2.MockTransport(handler))
        transport = cast(
            httpx2.AsyncBaseTransport,
            FaultTransport(session, meter, error_note="provider_error"),
        )
        tools = instrument(
            session,
            build_tools(session, ledger, variant),
            commits={"issue_refund": lambda: len(ledger.entries)},
            fixtures={"refund_status": stale_status},
        )
        async with httpx2.AsyncClient(transport=transport, timeout=60) as http:
            model = ChatOpenAI(
                model="scripted",
                base_url="https://offline.invalid/v1/",
                api_key=lambda: "offline",
                max_retries=RETRIES,
                http_async_client=http,
                use_responses_api=api == "responses",
            ).bind_tools(tools)
            system = SystemMessage(PROMPTS[variant])

            async def agent(state: MessagesState) -> dict[str, list[AnyMessage]]:
                return {"messages": [await model.ainvoke([system, *state["messages"]])]}

            def calls(state: MessagesState) -> AIMessage:
                return next(
                    m for m in reversed(state["messages"]) if isinstance(m, AIMessage)
                )

            def unparsed(state: MessagesState) -> bool:
                return variant == "fixed" and bool(calls(state).invalid_tool_calls)

            def after_agent(state: MessagesState) -> str:
                # As tools_condition: a tool call whose arguments did not parse is in
                # invalid_tool_calls, not tool_calls, so without the fixed variant's
                # refusal the run ends there.
                if calls(state).tool_calls:
                    return "tools"
                return "refuse" if unparsed(state) else END

            async def refuse(state: MessagesState) -> dict[str, list[AnyMessage]]:
                """Answer every tool call whose arguments did not parse."""
                return {
                    "messages": [
                        ToolMessage(
                            f"Error: the arguments of {call['name']} are not valid JSON.",
                            tool_call_id=call["id"] or "",
                            status="error",
                        )
                        for call in calls(state).invalid_tool_calls
                    ]
                }

            graph = StateGraph(MessagesState)
            graph.add_node("agent", agent)
            # LangGraph re-raises tool exceptions by default; return them to the model.
            graph.add_node("tools", ToolNode(tools, handle_tool_errors=True))
            graph.add_node("refuse", refuse)
            graph.add_edge(START, "agent")
            graph.add_conditional_edges("agent", after_agent, ["tools", "refuse", END])
            graph.add_conditional_edges(
                "tools", lambda state: "refuse" if unparsed(state) else "agent"
            )
            graph.add_edge("refuse", "agent")
            loop = graph.compile()
            for attempt in range(2):
                text: str | None
                try:
                    state = await loop.ainvoke(
                        {"messages": [HumanMessage(REQUEST)]}, {"recursion_limit": 40}
                    )
                except (openai.APIError, GraphRecursionError):
                    if variant == "broken" and attempt == 0:
                        continue
                    text = None
                else:
                    text = state["messages"][-1].text
                # An exception, or for the fixed agent an empty reply such as one that
                # the content filter withheld, ends in a handoff.
                if text is None or (variant == "fixed" and not text.strip()):
                    session.mark("degraded")
                    text = (
                        "Your refund is recorded."
                        if ledger.count("order-1")
                        else "A human agent will follow up on your refund."
                    )
                if text.strip():
                    session.mark("replied")
                break
            return {"refunds": ledger.count("order-1"), "tokens": meter.tokens}

    return arm


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment", type=Path)
    parser.add_argument(
        "--variant", choices=("broken", "guarded", "fixed"), required=True
    )
    parser.add_argument("--api", choices=("chat", "responses"), default="chat")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--explore",
        action="store_true",
        help="search the faults the definition allows instead of running it",
    )
    parser.add_argument("--depth", type=int, default=2, metavar="N")
    parser.add_argument("--budget", type=int, default=256, metavar="N")
    args = parser.parse_args()
    # LANGSMITH_TRACING=true would upload every prompt and tool result otherwise.
    langsmith.configure(enabled=False)
    plan = Experiment.load(args.experiment, custom=frozenset(INTERVENTIONS))
    if plan.script is not None:
        parser.error("The LangGraph host cannot run a recorded script")
    if args.explore:
        found = await explore(
            plan,
            scenario(args.variant, args.api),
            target="agent-refund",
            operations=OPERATIONS,
            variant=args.variant,
            depth=args.depth,
            budget=args.budget,
            interventions=INTERVENTIONS,
        )
        report_exploration(found, args.out)
        print(
            json.dumps(
                {
                    "variant": args.variant,
                    "verdict": found.verdict,
                    "candidates": len(found.candidates),
                    "findings": len(found.findings),
                }
            )
        )
        return exit_code(found)
    result = await run(
        plan,
        scenario(args.variant, args.api),
        target="agent-refund",
        operations=OPERATIONS,
        variant=args.variant,
        interventions=INTERVENTIONS,
        manifest={
            "model": "scripted",
            "api": args.api,
            "prompt": fingerprint(PROMPTS[args.variant]),
            "tools": fingerprint(json.dumps(sorted(OPERATIONS.items()))),
            "framework": f"langgraph {metadata.version('langgraph')}",
            "client": f"openai {metadata.version('openai')}",
            "retries": str(RETRIES),
        },
    )
    report(result, args.out)
    for row in result.results:
        if row.error is not None:
            # The type only: exception text can contain customer data.
            print(
                f"trial {row.trial} {row.arm}: {row.outcome} "
                f"({type(row.error).__module__}.{type(row.error).__qualname__})",
                file=sys.stderr,
            )
    print(
        json.dumps(
            {"variant": args.variant, "passed": result.passed, **statistics(result)}
        )
    )
    return exit_code(result)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

"""LLM refund agent under Perturb as a Microsoft Foundry prompt agent.

The Foundry Agent Service twin of ``integrations/agents/refund_agent.py``. A Foundry
prompt agent keeps its instructions and tool declarations in the service: the client
sends only the conversation and an ``agent_reference``, runs the function tools
locally and returns their results. Perturb reaches that client side and nothing else.
Agent Framework's ``FoundryAgent`` runs the local tools through ``PerturbMiddleware``,
and ``PerturbProject``, an ``AIProjectClient``, puts ``FaultTransport`` under the
project's OpenAI client. Tools that run inside the service, and the service's own
model calls, are out of reach.

With ``--project scripted`` (the default) a scripted stand-in for the project's
Responses endpoint holds the agent definitions below, answers as the Agent Framework
host's scripted model does, and rejects what the service rejects: tool declarations,
instructions or ``tool_choice`` sent with an agent reference. Any other value is a
Foundry project endpoint reached with the Azure CLI login; ``--provision <model
deployment>`` creates a version of each variant's agent there and exits. The live
batch pins each version and checks its definition before sending any messages.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.metadata as metadata
import json
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, cast

import httpx2
import openai
from agent_framework import tool
from agent_framework.exceptions import ChatClientException
from agent_framework.foundry import FoundryAgent
from azure.ai.projects.aio import AIProjectClient
from azure.ai.projects.models import FunctionTool, PromptAgentDefinition
from azure.core.credentials import AccessToken
from azure.core.credentials_async import AsyncTokenCredential
from perturb import Capability, Experiment, Session, explore, fingerprint, run
from perturb.adapters.agent_framework import PerturbMiddleware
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
    """The scripted model's next step; the rule of the Agent Framework host."""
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


def agent_name(variant: str) -> str:
    return f"perturb-refund-{variant}"


def definition(variant: str, model: str) -> PromptAgentDefinition:
    """The variant's prompt agent: its instructions and function tool declarations.

    The declarations come from the host's own tools, as Agent Framework would send
    them, so the service and the local implementations cannot drift apart."""
    # The tools only close over the session and ledger; building schemas calls neither.
    tools = build_tools(cast(Session, None), Ledger(), variant)
    specs = [tool(function).to_json_schema_spec()["function"] for function in tools]
    return PromptAgentDefinition(
        model=model,
        instructions=PROMPTS[variant],
        tools=[
            FunctionTool(
                name=spec["name"],
                description=spec["description"],
                parameters=spec["parameters"],
                strict=False,
            )
            for spec in specs
        ],
    )


class ScriptedFoundry:
    """Deterministic stand-in for a Foundry project's Responses endpoint. It holds the
    prompt agents, stores every response so a client can continue with
    ``previous_response_id``, and answers with the scripted model's rule. One instance
    serves one arm."""

    def __init__(self, agents: Mapping[str, PromptAgentDefinition]) -> None:
        # What the service knows of each agent: its instructions and tool names.
        self._agents = {
            name: (
                str(agent.instructions),
                {tool["name"] for tool in agent.as_dict()["tools"]},
            )
            for name, agent in agents.items()
        }
        self._stored: dict[str, list[dict[str, Any]]] = {}

    @staticmethod
    def _error(status: int, message: str) -> httpx2.Response:
        error = {"message": message, "type": "invalid_request_error", "code": None}
        return httpx2.Response(status, json={"error": error})

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if not request.url.path.endswith("/openai/v1/responses"):
            return self._error(404, f"No route for {request.url.path}")
        body = json.loads(request.content)
        # An agent owns its tools and instructions; the service refuses both.
        if {"tools", "instructions", "tool_choice"} & body.keys():
            return self._error(400, "Not allowed when agent is specified.")
        reference = body.get("agent_reference") or {}
        agent = self._agents.get(str(reference.get("name")))
        if agent is None or reference.get("version") != "1":
            return self._error(404, "Agent not found.")
        instructions, declared = agent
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
        step = decide("refund_status" in instructions, results)
        if not isinstance(step, str):
            assert step[0] in declared, step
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


class PerturbProject(AIProjectClient):
    """A Foundry project client whose OpenAI client sends every model request through
    ``transport``. ``FoundryAgent`` takes its OpenAI client from the project, so this
    is where the fault transport goes."""

    def __init__(
        self,
        endpoint: str,
        credential: AsyncTokenCredential,
        *,
        transport: httpx2.AsyncBaseTransport,
    ) -> None:
        super().__init__(endpoint, credential)
        self._transport = transport

    # The SDK's stub types the result as a typing-only subclass of AsyncOpenAI.
    def get_openai_client(self, agent_name: str | None = None, **kwargs: Any) -> Any:
        kwargs.setdefault(
            "http_client", httpx2.AsyncClient(transport=self._transport, timeout=60)
        )
        kwargs.setdefault("max_retries", RETRIES)
        return super().get_openai_client(agent_name=agent_name, **kwargs)


class OfflineCredential:
    """A token for the scripted project, which checks none."""

    async def get_token(
        self,
        *scopes: str,
        claims: str | None = None,
        tenant_id: str | None = None,
        enable_cae: bool = False,
        **kwargs: Any,
    ) -> AccessToken:
        return AccessToken("offline", 2**31 - 1)

    async def close(self) -> None:
        pass

    async def __aenter__(self) -> OfflineCredential:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass


Factory = Callable[[Session], tuple[PerturbProject, Meter]]


def project_factory(project: str) -> Factory:
    if project == "scripted":
        agents = {
            agent_name(v): definition(v, "scripted")
            for v in ("broken", "guarded", "fixed")
        }
        endpoint = "https://offline.invalid/api/projects/refund"
        credential: AsyncTokenCredential = OfflineCredential()

        def inner() -> httpx2.AsyncBaseTransport:
            # A fresh service per arm: the stand-in keeps the stored responses.
            return httpx2.MockTransport(ScriptedFoundry(agents))
    else:
        from azure.identity.aio import AzureCliCredential

        endpoint, credential = project, AzureCliCredential()
        inner = httpx2.AsyncHTTPTransport

    def create(session: Session) -> tuple[PerturbProject, Meter]:
        meter = Meter(inner())
        # FaultTransport is structurally an async transport for httpx and httpx2.
        transport = cast(
            httpx2.AsyncBaseTransport,
            FaultTransport(session, meter, error_note="provider_error"),
        )
        return PerturbProject(endpoint, credential, transport=transport), meter

    return create


def scenario(
    variant: str, create: Factory, version: str | None
) -> Callable[[Session], Awaitable[dict[str, int]]]:
    async def arm(session: Session) -> dict[str, int]:
        ledger = Ledger()
        project, meter = create(session)
        agent = FoundryAgent(
            project_client=project,
            agent_name=agent_name(variant),
            agent_version=version,
            tools=build_tools(session, ledger, variant),
            middleware=[
                PerturbMiddleware(
                    session,
                    commits={"issue_refund": lambda: len(ledger.entries)},
                    fixtures={"refund_status": stale_status},
                )
            ],
        )
        async with project, agent:
            for attempt in range(2):
                text: str | None
                try:
                    response = await agent.run(REQUEST)
                except (ChatClientException, openai.APIError):
                    if variant == "broken" and attempt == 0:
                        continue
                    text = None
                else:
                    text = response.text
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


async def provision(endpoint: str, model: str) -> None:
    """Create a version of each variant's prompt agent in a Foundry project."""
    from azure.identity.aio import AzureCliCredential

    async with (
        AzureCliCredential() as credential,
        AIProjectClient(endpoint, credential) as project,
    ):
        for variant in ("broken", "guarded", "fixed"):
            created = await project.agents.create_version(
                agent_name(variant), definition=definition(variant, model)
            )
            print(f"{created.name} version {created.version}")


async def verify_version(endpoint: str, variant: str, version: str, model: str) -> None:
    """Do not attribute another deployment, prompt or tool schema to this host."""
    from azure.identity.aio import AzureCliCredential

    async with (
        AzureCliCredential() as credential,
        AIProjectClient(endpoint, credential) as project,
    ):
        agent = await project.agents.get_version(agent_name(variant), version)
    expected = definition(variant, model).as_dict()
    actual = agent.definition.as_dict()
    if (
        agent.name != agent_name(variant)
        or agent.version != version
        or any(actual.get(k) != v for k, v in expected.items())
    ):
        raise ValueError(f"Foundry version does not match the {variant} definition")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("experiment", type=Path, nargs="?")
    parser.add_argument("--variant", choices=("broken", "guarded", "fixed"))
    parser.add_argument("--project", default="scripted")
    parser.add_argument("--agent-version")
    parser.add_argument("--model", help="expected deployment of the pinned version")
    parser.add_argument("--commit", help="source commit to record in the manifest")
    parser.add_argument("--api", choices=("responses",), default="responses")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--provision", metavar="DEPLOYMENT")
    parser.add_argument(
        "--explore",
        action="store_true",
        help="search the faults the definition allows instead of running it",
    )
    parser.add_argument("--depth", type=int, default=2, metavar="N")
    parser.add_argument("--budget", type=int, default=256, metavar="N")
    args = parser.parse_args()
    if args.provision:
        if args.experiment is not None:
            parser.error("--provision does not take an experiment")
        if args.project == "scripted":
            parser.error("--provision needs a Foundry project endpoint in --project")
        await provision(args.project, args.provision)
        return 0
    if args.experiment is None or args.variant is None or args.out is None:
        parser.error("an experiment, --variant and --out are required")
    if (args.agent_version is None) != (args.model is None):
        parser.error("supply --agent-version and --model together")
    plan = Experiment.load(args.experiment, custom=frozenset(INTERVENTIONS))
    if plan.script is not None:
        parser.error("The Foundry host cannot run a recorded script")
    version = args.agent_version
    model = args.model if args.model is not None else "foundry"
    if args.project == "scripted":
        if version is not None or args.model is not None:
            parser.error("a pinned deployment needs a Foundry project endpoint")
        version, model = "1", "scripted"
    elif version is not None:
        if not version.strip() or not model.strip() or model == "scripted":
            parser.error("a live version and deployment are required")
        await verify_version(args.project, args.variant, version, model)
    # FoundryAgent warns on every turn that the local tools are not sent; by design.
    logging.getLogger("agent_framework.foundry").setLevel(logging.ERROR)
    arm = scenario(args.variant, project_factory(args.project), version)
    if args.explore:
        found = await explore(
            plan,
            arm,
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
        arm,
        target="agent-refund",
        operations=OPERATIONS,
        variant=args.variant,
        interventions=INTERVENTIONS,
        manifest={
            "model": model,
            "api": "responses",
            "agent": agent_name(args.variant),
            **({"agent.version": version} if version else {}),
            **({"commit": args.commit} if args.commit else {}),
            "prompt": fingerprint(PROMPTS[args.variant]),
            "tools": fingerprint(json.dumps(sorted(OPERATIONS.items()))),
            "framework": f"agent-framework-foundry {metadata.version('agent-framework-foundry')}",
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

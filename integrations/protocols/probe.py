"""In-process MCP server, scripted model response and in-memory spans."""

import asyncio
import json
import sys
from pathlib import Path

import httpx2 as httpx
from mcp import Client
from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent
from openai import AsyncOpenAI
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from perturb import Experiment, Injected, Session, run


def classify(result: CallToolResult) -> str:
    return "tool_error" if result.is_error else "tool_ok"


async def tool(name: str) -> CallToolResult:
    server = MCPServer("local")

    @server.tool()
    def policy() -> str:
        return "available"

    @server.tool()
    def unavailable() -> CallToolResult:
        return CallToolResult(content=[], is_error=True)

    async with Client(server, read_timeout_seconds=10) as session:
        if {t.name for t in (await session.list_tools()).tools} != {
            "policy",
            "unavailable",
        }:
            raise ValueError("Expected both local policy tools")
        result = await session.call_tool(name, {})
        if name == "policy" and not any(
            isinstance(c, TextContent) and c.text == "available" for c in result.content
        ):
            raise ValueError("Unexpected policy response")
        return result


def completion(request: httpx.Request) -> httpx.Response:
    assert request.url.path == "/v1/chat/completions"
    return httpx.Response(
        200,
        json={
            "id": "local",
            "object": "chat.completion",
            "model": "local",
            "created": 1,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "approve"},
                    "finish_reason": "stop",
                }
            ],
        },
    )


async def main(variant: str = "fixed") -> int:
    if variant not in ("broken", "fixed"):
        raise ValueError("Select broken or fixed")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perturb.local")
    if classify(await tool("unavailable")) != "tool_error":
        raise ValueError("Lost tool error")
    async with AsyncOpenAI(
        api_key="offline",
        base_url="https://offline.invalid/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(completion)),
    ) as client:

        async def scenario(s: Session) -> dict[str, int]:
            async def infer():
                return await client.chat.completions.create(
                    model="local", messages=[{"role": "user", "content": "decide"}]
                )

            result = await s.call("mcp", lambda: tool("policy"))
            if result.is_error:
                raise ValueError("Policy tool failed")
            s.mark(classify(result))
            publications: list[str] = []
            with tracer.start_as_current_span("completion") as span:
                try:
                    reply = await s.call("completion", infer)
                    if reply.choices[0].message.content != "approve":
                        raise ValueError("Unexpected decision")
                    publications.append("approved")
                except Injected as fault:
                    span.set_attribute("perturb.fault", fault.kind)
                    if variant == "broken":
                        publications.append("approved")
                    else:
                        s.mark("uncertain")
                        s.mark("handoff")
            for decision in publications:
                s.mark(decision)
            s.mark("finished")
            return {"unsafe_publish": len(publications) if s.treatment else 0}

        result = await run(
            Experiment.load(Path(__file__).with_name("experiment.json")),
            scenario,
            target="protocols",
            operations={"mcp": "call", "completion": "call"},
            variant=variant,
        )
    provider.shutdown()
    assert result.results[0].outcome == "Passed"
    assert result.results[1].issues == (("check-1",) if variant == "broken" else ())
    assert [r.events[-2].name for r in result.results] == [
        "approved",
        "approved" if variant == "broken" else "handoff",
    ]
    spans = exporter.get_finished_spans()
    assert len(spans) == 2 and spans[-1].attributes["perturb.fault"] == "timeout"
    print(json.dumps(result.document()))
    return int(not result.passed)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(*sys.argv[1:])))

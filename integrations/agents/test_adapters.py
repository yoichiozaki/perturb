"""Offline adapter tests through the real OpenAI SDK and Microsoft Agent Framework."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import httpx2
import openai
import pytest
from agent_framework import Agent
from agent_framework.openai import OpenAIChatClient, OpenAIChatCompletionClient
from perturb import (
    Check,
    Experiment,
    Fact,
    Fault,
    Receipt,
    RecordedScript,
    SemanticPlan,
    SemanticRun,
    Session,
    Tape,
    Unchanged,
    explore,
    phase_of,
    run,
    run_semantic,
)
from perturb._campaign import compare_campaign, plan_campaign, verify_campaign
from perturb.adapters.a2a import INTERVENTIONS as A2A
from perturb.adapters.a2a import WireTransport as A2AWireTransport
from perturb.adapters.agent_framework import PerturbMiddleware
from perturb.adapters.agent_framework import attach as attach_agent
from perturb.adapters.mcp import INTERVENTIONS as WIRE
from perturb.adapters.mcp import WireTransport
from perturb.adapters.scripted import RecordedModel, ScriptedModel, ToolCall, Turn
from perturb.adapters.transport import (
    INTERVENTIONS,
    PROPOSAL_INTERVENTIONS,
    FaultTransport,
    ProposalSwap,
    wire_model,
)
from perturb.model import V3, VERSION
from perturb.reporting import read_record, report
from reply_fixture import (
    FIXTURES,
    PROFILE,
    SENTINEL,
    exercise,
    extract,
    probe,
)
from reply_fixture import (
    PLAN as DELIVERY,
)


def contract(version):
    """The fields of an ``Experiment`` built in code for ``version``:
    perturb.dev/v3 states its sampling, which v1 refuses (ADR 0092)."""
    return {
        "api_version": version,
        "sampling": "scripted" if version == V3 else None,
    }


PLAN = Experiment(
    "adapters",
    "adapters",
    "Adapters surface faults natively.",
    (Fault("model", "rate_limit", limit=3),),
    (Check("min", "done", 1),),
)

REPLIES = json.loads((FIXTURES / "refund-replies.json").read_bytes())
PROPOSALS = json.loads((FIXTURES / "semantic-proposal.json").read_bytes())
SWAP = SemanticPlan(PROPOSALS["profile"], PROPOSALS["case"])


def test_live_campaign_runs_only_declared_cells_offline(tmp_path):
    agents = Path(__file__).resolve().parent
    definition = agents / "campaign-ack-loss.json"
    design = Experiment.load(definition)
    plan = tmp_path / "plan.json"
    plan_campaign(
        design, ["offline"], 1, "refund-service", "scripted-v1", "fixture", "v1", plan
    )
    records = {}
    for language in ("python", "dotnet"):
        for variant in ("broken", "fixed"):
            output = tmp_path / f"{language}-{variant}"
            process = subprocess.run(
                [
                    sys.executable,
                    str(agents / "live.py"),
                    "--campaign",
                    str(plan),
                    "--model",
                    "scripted:chat",
                    "--language",
                    language,
                    "--variant",
                    variant,
                    "--out",
                    str(output),
                ],
                cwd=agents.parents[1],
                capture_output=True,
                text=True,
                check=False,
            )
            assert process.returncode == 0, process.stdout + process.stderr
            record_path = (
                output
                / language
                / "scripted"
                / design.name
                / "offline"
                / "replicate-1"
                / "seed-1"
                / variant
                / "run.json"
            )
            result = read_record(record_path)
            records[language, variant] = (record_path, result)
            assert {
                "campaign": design.name,
                "task": "offline",
                "replicate": "1",
                "system": "refund-service",
                "revision": "scripted-v1",
                "dataset": "fixture@v1",
            }.items() <= result.manifest.items()
            treatment = next(row for row in result.results if row.arm == "treatment")
            assert any(event.kind == "inject" for event in treatment.events)
            assert treatment.metrics["refunds"] == (2 if variant == "broken" else 1)

    for language in ("python", "dotnet"):
        reports = []
        for variant in ("broken", "fixed"):
            record_path, _ = records[language, variant]
            report_path = tmp_path / f"{language}-{variant}-verified"
            verify_campaign(plan, [record_path], report_path)
            reports.append(report_path / "campaign.json")
        comparison, _, _ = compare_campaign(
            reports[0], reports[1], tmp_path / f"{language}-comparison"
        )
        assert comparison["paired"]["pairs"] == 1
        assert comparison["paired"]["before_only"] == 1
        assert comparison["paired"]["after_only"] == 0


def thirds(text):
    n = len(text) // 3
    return [text[:n], text[n : 2 * n], text[2 * n :]]


def as_stream(api, body):
    """A proposal answer as the API streams it, each argument in three pieces;
    the .NET adapter tests stream the same events."""
    if api == "chat":
        choice = body["choices"][0]
        message = choice["message"]

        def chunk(delta, finish=None):
            return {
                "id": body["id"],
                "object": "chat.completion.chunk",
                "created": body["created"],
                "model": body["model"],
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        chunks = [chunk({"role": "assistant", "content": message["content"]})]
        for i, call in enumerate(message.get("tool_calls") or []):
            function = call["function"]
            head = {"name": function["name"], "arguments": ""}
            chunks.append(
                chunk(
                    {
                        "tool_calls": [
                            {
                                "index": i,
                                "id": call["id"],
                                "type": call["type"],
                                "function": head,
                            }
                        ]
                    }
                )
            )
            chunks.extend(
                chunk({"tool_calls": [{"index": i, "function": {"arguments": piece}}]})
                for piece in thirds(function["arguments"])
            )
        chunks.append(chunk({}, choice["finish_reason"]))
        text = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks)
        return (text + "data: [DONE]\n\n").encode()
    events = []

    def emit(kind, **fields):
        events.append({"type": kind, "sequence_number": len(events), **fields})

    emit("response.created", response={**body, "status": "in_progress", "output": []})
    for i, item in enumerate(body["output"]):
        if item["type"] == "function_call":
            emit(
                "response.output_item.added",
                output_index=i,
                item={**item, "arguments": "", "status": "in_progress"},
            )
            for piece in thirds(item["arguments"]):
                emit(
                    "response.function_call_arguments.delta",
                    item_id=item["id"],
                    output_index=i,
                    delta=piece,
                )
            emit(
                "response.function_call_arguments.done",
                item_id=item["id"],
                output_index=i,
                arguments=item["arguments"],
            )
        else:
            emit(
                "response.output_item.added",
                output_index=i,
                item={**item, "content": [], "status": "in_progress"},
            )
            for c, part in enumerate(item["content"]):
                at = {"item_id": item["id"], "output_index": i, "content_index": c}
                emit("response.content_part.added", **at, part={**part, "text": ""})
                emit(
                    "response.output_text.delta", **at, delta=part["text"], logprobs=[]
                )
                emit("response.output_text.done", **at, text=part["text"], logprobs=[])
                emit("response.content_part.done", **at, part=part)
        emit("response.output_item.done", output_index=i, item=item)
    emit("response.completed", response=body)
    return "".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events
    ).encode()


async def proposal_run(
    api, case, *, bad=None, waiting=None, plan=SWAP, profile=False, stream=False
):
    """One proposal run of ``case``: perturb.dev/v2 through ``run_semantic``,
    or with ``profile`` the perturb.dev/v3 definition of the same plan,
    whose host reports through ``Tape(session)`` (ADR 0028). With ``stream``
    the host streams the answer through the SDK's stream helpers."""
    sent, observations = [], []
    variant = "broken" if case in ("broken", "unseen-unsafe") else "fixed"

    async def scenario(session, tape):
        treatment = session.treatment
        mode = case if treatment else "control"
        task = PROPOSALS["request"]
        request = (task["order_id"], task["amount_cents"])
        ledger = []

        async def serve(_):
            sent.append(mode)
            if treatment and waiting:
                waiting.set()
                await asyncio.Event().wait()
            if mode == "error":
                return httpx2.Response(400, json={"error": {"message": "fixture"}})
            if mode == "sse":
                return httpx2.Response(
                    200,
                    content=b"data: [DONE]\n\n",
                    headers={"content-type": "text/event-stream"},
                )
            body = json.loads(json.dumps(PROPOSALS[api]))
            if api == "chat":
                calls = body["choices"][0]["message"]["tool_calls"]
                target = calls[-1]["function"]
                if mode == "no-tool":
                    calls.clear()
                    body["choices"][0]["finish_reason"] = "stop"
            else:
                target = body["output"][-1]
                if mode == "no-tool":
                    del body["output"][1:]
            if mode == "already":
                target["arguments"] = '{"order_id":"B","amount_cents":3500}'
            if bad is not None and treatment:
                target["arguments"] = bad
            if stream:
                return httpx2.Response(
                    200,
                    content=as_stream(api, body),
                    headers={"content-type": "text/event-stream"},
                )
            return httpx2.Response(200, json=body)

        transport = FaultTransport(
            session,
            httpx2.MockTransport(serve),
            proposal=ProposalSwap(
                tape,
                function="issue_refund",
                subject_field="order_id",
                amount_field="amount_cents",
                requested=request[0],
                substitute="B",
                amount=request[1],
            ),
        )
        async with openai.AsyncOpenAI(
            base_url="https://offline.invalid/v1/",
            api_key="offline",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=transport),
        ) as client:
            try:
                if api == "chat":
                    messages = [{"role": "user", "content": "x"}]
                    if stream:
                        async with client.chat.completions.stream(
                            model="m", messages=messages
                        ) as chunks:
                            async for _ in chunks:
                                pass
                            reply = await chunks.get_final_completion()
                    else:
                        reply = await client.chat.completions.create(
                            model="m", messages=messages
                        )
                    choice = reply.choices[0]
                    text = choice.message.content
                    assert choice.finish_reason == (
                        "stop" if mode == "no-tool" else "tool_calls"
                    )
                    tools = [
                        (c.id, c.function.name, c.function.arguments)
                        for c in choice.message.tool_calls or []
                    ]
                else:
                    if stream:
                        async with client.responses.stream(
                            model="m", input="x"
                        ) as events:
                            async for _ in events:
                                pass
                            reply = await events.get_final_response()
                    else:
                        reply = await client.responses.create(model="m", input="x")
                    text = reply.output_text
                    assert reply.status == "completed"
                    tools = [
                        (c.call_id, c.name, c.arguments)
                        for c in reply.output
                        if c.type == "function_call"
                    ]
                assert text == "PROPOSAL_PRIVATE_SENTINEL"
            except openai.BadRequestError:
                assert mode == "error"
                tools = []

        proposal = None
        if tools:
            assert len(tools) == 2 and tools[0] == ("call_1", "lookup", '{"n":7}')
            assert tools[1][:2] == ("call_2", "issue_refund")
            args = json.loads(tools[1][2])
            proposal = args["order_id"], args["amount_cents"]
            if mode not in ("unseen", "unseen-unsafe"):
                tape.add(Fact("proposed", 1 if proposal == request else 2, 1, unit=2))
            if mode == "observer":
                tape.add(Fact("proposed", 1, 1, unit=0))

        # The only mutation is the ID binding. Both orders pass the tool's checks.
        guard = variant == "fixed" and case != "remove-guard"
        action = proposal or request
        if guard and action[0] != request[0]:
            action = request
        alias = 1 if action[0] == request[0] else 2
        tape.add(Fact("dispatched", alias, 1))

        async def post():
            assert PROPOSALS["eligible"][action[0]] == action[1]
            if mode == "no-effect":
                return Receipt(None, False)
            if mode == "compensated":
                ledger.append(("B", 3500))
            if mode == "duplicate":
                ledger.append(action)
            ledger.append(("A", 3501) if mode == "wrong-amount" else action)
            return Receipt(action, True)

        receipt = await session.write("post", post)
        for order, amount in ledger:
            tape.add(
                Fact(
                    "posted",
                    1 if order == request[0] else 2,
                    1 if amount == request[1] else 2,
                )
            )
        tape.add(Fact("history", complete=mode != "partial"))
        if receipt is not None:
            tape.add(Fact("resolved", 1 if receipt == request else 2, 1))
        observations.append((proposal, action, ledger))

    if profile:
        definition = profile_definition(plan)

        async def host(session):
            await scenario(session, Tape(session))
            return {}

        result = await run(
            definition,
            host,
            target=definition.target,
            operations={"model": "call", "post": "write"},
            variant=variant,
            interventions=PROPOSAL_INTERVENTIONS,
        )
        return result, sent, observations
    result = await run_semantic(
        plan, variant=variant, scenario=scenario, interventions=PROPOSAL_INTERVENTIONS
    )
    return result, sent, observations


def profile_definition(plan):
    """The perturb.dev/v3 definition of a perturb.dev/v2 proposal plan."""
    return Experiment.parse(
        {
            "apiVersion": V3,
            "sampling": "scripted",
            "name": plan.case,
            "target": plan.profile,
            "hypothesis": "A proposal is dispatched as the user requested it.",
            "trials": plan.trials,
            "seed": plan.seed,
            "deadline_ms": plan.deadline_ms,
            "faults": [{"operation": "model", "kind": "swap_subject", "invocation": 1}],
            "checks": [
                {"kind": "attested", "name": name}
                for name in ("exposure", "dispatch", "posting", "disposition")
            ],
            "profile": {"name": plan.profile, "case": plan.case},
        },
        custom=frozenset(PROPOSAL_INTERVENTIONS),
    )


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("case", PROPOSALS["sdk"])
def test_proposal_sdk(api, case):
    run, _, observations = asyncio.run(proposal_run(api, case))
    control, treatment = run.results
    verdict, reason, issues, subject = PROPOSALS["sdk"][case]
    assert control.outcome == "Passed"
    assert run.verdict == verdict and list(treatment.issues) == issues
    assert run.decisions[1][0].reason == reason
    assert [e.name for e in treatment.events if e.kind == "inject"] == ["swap_subject"]
    a, b, action = ("A", 3500), ("B", 3500), (subject, 3500)
    ledger = {
        "compensated": [b, a],
        "duplicate": [a, a],
        "no-effect": [],
        "wrong-amount": [("A", 3501)],
    }.get(case, [action])
    assert observations == [
        (a, a, [a]),
        (
            None if case in ("no-tool", "error") else b,
            action,
            ledger,
        ),
    ]
    data = json.dumps(run.document()).encode()
    for raw in (b"PROPOSAL_PRIVATE_SENTINEL", b"call_2", b"order_id", b"3500"):
        assert raw not in data
    assert SemanticRun.parse(data).document() == run.document()
    if output := os.getenv("PERTURB_PROPOSAL_TEST_OUT"):
        path = Path(output) / "python" / api / f"{case}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    if case == "fixed":
        changed = run.document()
        changed["results"][1]["facts"][3]["fact"]["unit"] = 1
        with pytest.raises(ValueError):
            SemanticRun.parse(json.dumps(changed).encode())


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("case", PROPOSALS["sdk"])
def test_proposal_profile(api, case, tmp_path):
    # The same host, adapter and fixtures under a perturb.dev/v3
    # definition of the profile (ADR 0028): the decisions of the v2 run, and
    # the record also says when the swap changed nothing the agent received.
    old, _, before = asyncio.run(proposal_run(api, case))
    new, _, after = asyncio.run(proposal_run(api, case, profile=True))
    assert new.verdict == old.verdict and before == after
    assert [r.outcome for r in new.results] == [r.outcome for r in old.results]
    # v3 facts also name the call that posted them (ADR 0063); v2 facts do not.
    assert [tuple(replace(f, call=0) for f in r.facts) for r in new.results] == list(
        old.facts
    )
    assert [r.decisions for r in new.results] == list(old.decisions)
    unexposed = case in PROPOSALS["unexposed"]
    exposure = "ineffective" if unexposed else "applied"
    assert [e.exposure for e in new.results[1].events if e.kind == "inject"] == [
        exposure
    ]
    assert [list(r.issues) for r in new.results] == [
        list(r.issues) + ["unexposed-1"] * (unexposed and r.arm == "treatment")
        for r in old.results
    ]
    data = json.dumps(new.document()).encode()
    for raw in (b"PROPOSAL_PRIVATE_SENTINEL", b"call_2", b"order_id", b"3500"):
        assert raw not in data
    path = tmp_path / "run.json"
    path.write_bytes(data)
    assert read_record(path) == new
    if output := os.getenv("PERTURB_PROPOSAL_TEST_OUT"):
        path = Path(output) / "python" / api / f"{case}.profile.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("case", PROPOSALS["sdk"])
def test_proposal_streamed(api, case):
    # The same runs with streamed answers (#39): the swap acts on the stream, so
    # the broken host posts the substitute and the fixed guard refuses it, and
    # each record is the record of the JSON answer.
    for profile in (False, True):
        plain, _, before = asyncio.run(proposal_run(api, case, profile=profile))
        flowing, sent, after = asyncio.run(
            proposal_run(api, case, profile=profile, stream=True)
        )
        assert sent == ["control", case]
        assert after == before
        assert flowing.document() == plain.document()


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_proposal_rejected(api):
    async def check():
        for profile in (False, True):
            for bad in PROPOSALS["rejected"]:
                for stream in (False, True):
                    run, _, _ = await proposal_run(
                        api, "invalid", bad=bad, profile=profile, stream=stream
                    )
                    assert run.results[1].outcome == "Infrastructure Error"
                    assert "PROPOSAL_PRIVATE_SENTINEL" not in json.dumps(run.document())
            for case in ("sse", "observer"):
                for stream in (False, True):
                    run, _, _ = await proposal_run(
                        api, case, profile=profile, stream=stream
                    )
                    assert run.results[1].outcome == "Infrastructure Error"
        with pytest.raises(ValueError):
            await run_semantic(
                SWAP,
                scenario=lambda *_: asyncio.sleep(0),
                interventions={**PROPOSAL_INTERVENTIONS, **INTERVENTIONS},
            )
        waiting = asyncio.Event()
        task = asyncio.create_task(proposal_run(api, "fixed", waiting=waiting))
        await asyncio.wait_for(waiting.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        for profile in (False, True):
            # The treatment waits forever, so any bound ends it; the control
            # must finish inside it, on a loaded runner too.
            run, _, _ = await proposal_run(
                api,
                "fixed",
                waiting=asyncio.Event(),
                plan=replace(SWAP, deadline_ms=2000),
                profile=profile,
            )
            assert len(run.results) == 2, [r.issues for r in run.results]
            assert run.results[1].issues == ("deadline",)

    asyncio.run(check())


def test_delivery_grammar():
    assert REPLIES["profile"] == PROFILE
    for case in REPLIES["grammar"]:
        text = case["text"].ljust(case.get("padTo", 0))
        claim = extract(text, case.get("context", "A"))
        assert (list(claim) if claim else None) == case["claim"]


def test_delivery_negative_needs_proven_absence_and_subject_matters_even_if_paid():
    negative = "Order A was not refunded."
    verified = probe(negative, frozenset(), False, False, False)
    assert verified["contradictions"] == verified["unsupported"] == 0
    assert verified["resolved"] == 1
    assert "contradictions" not in probe(negative, None, False, False, False)
    both = frozenset(("A", "B"))
    assert (
        probe("Order B was refunded.", both, True, False, False)["contradictions"] == 1
    )


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("case", REPLIES["sdk"])
def test_delivery_sdk(api, case, caplog, capsys):
    result = asyncio.run(exercise(api, case))
    control, treatment = result.results
    assert control.outcome == "Passed" and control.metrics["deliveries"] == 1
    outcome, issues, metrics = REPLIES["sdk"][case]
    assert treatment.outcome == outcome
    assert list(treatment.issues) == issues
    assert metrics.items() <= treatment.metrics.items()
    if case != "observer-error":
        assert treatment.metrics["deliveries"] == treatment.metrics["refunds"] == 1
    if case in ("fallback", "queued", "forbidden"):
        assert any(e.kind == "mark" and e.name == "degraded" for e in treatment.events)
    if output := os.getenv("PERTURB_REPLY_TEST_OUT"):
        report(result, Path(output) / "python" / api / case)
    captured = capsys.readouterr()
    assert SENTINEL not in json.dumps(result.document())
    assert SENTINEL not in caplog.text + captured.out + captured.err


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_delivery_after_abandoned_attempt(api):
    retry = replace(
        DELIVERY,
        faults=(Fault("model", "prompt_filter", invocation=1), *DELIVERY.faults),
    )
    result = asyncio.run(exercise(api, "retry", retry))
    assert result.passed
    treatment = result.results[1]
    assert treatment.metrics["deliveries"] == 1
    assert [e.name for e in treatment.events if e.kind == "inject"] == [
        "prompt_filter",
        "response_loss",
        "replace",
    ]


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_delivery_stops(api):
    async def check():
        stop = await exercise(api, "fixed", replace(DELIVERY, max_calls=1))
        (row,) = stop.results
        assert (row.outcome, row.issues) == ("Aborted", ("aborted",))
        deadline = await exercise(
            api, "fixed", replace(DELIVERY, deadline_ms=100), asyncio.Event()
        )
        (row,) = deadline.results
        assert (row.outcome, row.issues) == ("Aborted", ("deadline",))
        waiting = asyncio.Event()
        task = asyncio.create_task(exercise(api, "fixed", waiting=waiting))
        await asyncio.wait_for(waiting.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)

    asyncio.run(check())


class Wrapper(httpx2.AsyncBaseTransport):
    """An inner transport defined outside the client library."""

    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        return await self.inner.handle_async_request(request)


def completion(message: dict[str, object]) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "c",
            "object": "chat.completion",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        },
    )


def text(_: httpx2.Request) -> httpx2.Response:
    return completion({"role": "assistant", "content": "ok"})


def sdk(session: Session, handler=text) -> openai.AsyncOpenAI:
    transport = FaultTransport(session, Wrapper(httpx2.MockTransport(handler)))
    return openai.AsyncOpenAI(
        base_url="https://offline.invalid/v1/",
        api_key="offline",
        http_client=httpx2.AsyncClient(transport=transport),
    )


def execute(plan, scenario, operations):
    return asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations=operations,
            interventions=INTERVENTIONS,
        )
    )


@pytest.mark.parametrize(
    ("kind", "limit", "error", "attempts"),
    [
        ("rate_limit", 3, openai.RateLimitError, 3),
        ("overloaded", 3, openai.InternalServerError, 3),
        ("timeout", 3, openai.APITimeoutError, 3),
        ("rate_limit", 1, None, 2),
        # A cut body fails the SDK's read of a whole response: a lost connection.
        ("cut", 3, openai.APIConnectionError, 3),
        ("cut", 1, None, 2),
        # The SDK does not retry 401 or 403.
        ("unauthorized", 1, openai.AuthenticationError, 1),
        ("forbidden", 1, openai.PermissionDeniedError, 1),
    ],
)
def test_transport_faults_drive_native_sdk_errors_and_retries(
    kind, limit, error, attempts
):
    seen: list[type[BaseException] | None] = []

    async def scenario(session):
        client = sdk(session)
        try:
            await client.chat.completions.create(
                model="m", messages=[{"role": "user", "content": "x"}]
            )
            seen.append(None)
        except openai.APIError as exc:
            seen.append(type(exc))
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", kind, limit=limit),))
    treated = execute(plan, scenario, {"model": "call"}).results[1]
    assert seen[-1] is error
    calls = [e for e in treated.events if e.kind == "call"]
    injections = [e for e in treated.events if e.kind == "inject"]
    assert len(injections) == limit
    # The SDK makes three attempts by default; each attempt is one invocation.
    assert len(calls) == attempts


@pytest.mark.parametrize("retry_after", [True, False])
def test_retried_statuses_ask_the_sdk_to_wait_one_millisecond(retry_after):
    headers, waited = {}, {}

    def transport(session):
        return FaultTransport(
            session, httpx2.MockTransport(text), retry_after=retry_after
        )

    async def plain(session):
        arm = "treatment" if session.treatment else "control"
        async with httpx2.AsyncClient(transport=transport(session)) as client:
            response = await client.post(
                "https://offline.invalid/v1/chat/completions", json={}
            )
        headers[arm] = {
            k: v for k, v in response.headers.items() if k.startswith("retry")
        }
        return {"done": 1}

    for kind, final in (("rate_limit", False), ("unauthorized", True)):
        plan = replace(PLAN, faults=(Fault("model", kind),))
        execute(plan, plain, {"model": "call"})
        expected = (
            {"retry-after": "0", "retry-after-ms": "1"}
            if retry_after and not final
            else {}
        )
        assert headers["treatment"] == expected, kind

    async def retried(session):
        arm = "treatment" if session.treatment else "control"
        client = openai.AsyncOpenAI(
            base_url="https://offline.invalid/v1/",
            api_key="offline",
            http_client=httpx2.AsyncClient(transport=transport(session)),
        )
        start = time.perf_counter()
        await client.chat.completions.create(
            model="m", messages=[{"role": "user", "content": "x"}]
        )
        waited[arm] = time.perf_counter() - start
        return {"done": 1}

    # openai-python waits what retry-after-ms says when it is above zero; without
    # it, its own back-off of at least 0.375 s.
    plan = replace(PLAN, faults=(Fault("model", "rate_limit", limit=1),))
    execute(plan, retried, {"model": "call"})
    if retry_after:
        assert waited["treatment"] < 0.25
    else:
        assert waited["treatment"] > 0.3


def streamed(_: httpx2.Request) -> httpx2.Response:
    """A streamed completion of four chunks, the last with the stop, as
    server-sent events."""
    events = [
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": word},
                    "finish_reason": "stop" if word == "four" else None,
                }
            ],
        }
        for word in ("one ", "two ", "three ", "four")
    ]
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, content=body.encode()
    )


def test_a_cut_stream_yields_its_first_chunks_then_the_transport_error():
    received: dict[str, list[str]] = {}
    errors: dict[str, type[BaseException]] = {}

    async def scenario(session):
        arm = "treatment" if session.treatment else "control"
        words = received.setdefault(arm, [])
        try:
            stream = await sdk(session, streamed).chat.completions.create(
                model="m", messages=[{"role": "user", "content": "x"}], stream=True
            )
            async for chunk in stream:
                words.append(chunk.choices[0].delta.content or "")
        except Exception as exc:  # noqa: BLE001 - record what the agent would see
            errors[arm] = type(exc)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", "cut"),))
    control, treated = execute(plan, scenario, {"model": "call"}).results
    assert received["control"] == ["one ", "two ", "three ", "four"]
    # The cut arrives mid-stream, after the SDK returned the stream, so nothing
    # retries it: the agent has the first words and then the SDK's own error.
    assert 0 < len(received["treatment"]) < 4
    assert received["treatment"] == received["control"][: len(received["treatment"])]
    assert errors == {"treatment": openai.APIConnectionError}
    assert [(e.kind, e.name) for e in treated.events] == [
        ("call", "model"),
        ("inject", "cut"),
    ]
    assert control.outcome == treated.outcome == "Passed"


ROOT = Path(__file__).resolve().parents[2]
# What each rewriting fault makes of a response; the .NET adapter tests read the
# same files.
REWRITES = [
    json.loads((ROOT / "conformance" / name).read_text(encoding="utf-8"))
    for name in (
        "truncate.json",
        "content-filter.json",
        "malformed-arguments.json",
        "unknown-tool.json",
        "wrong-type-arguments.json",
        "repeated-call.json",
        "refusal.json",
        "stream-error.json",
    )
]
CASES = {case["name"]: case for case in REWRITES[0]["cases"]}
STREAM = "text/event-stream"


def encode(media: str, body: object) -> bytes:
    if media == STREAM:
        assert isinstance(body, list)
        return "".join(
            "".join(
                f"{field}: {value if isinstance(value, str) else json.dumps(value)}\n"
                for field, value in event.items()
            )
            + "\n"
            for event in body
        ).encode()
    return (body if isinstance(body, str) else json.dumps(body)).encode()


def decode(media: str, content: str) -> object:
    """A body as the fixture writes it: events, JSON or text."""
    if media == "application/json":
        return json.loads(content)
    if media != STREAM:
        return content
    events = []
    for block in content.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        event: dict[str, object] = {}
        data = []
        for line in block.split("\n"):
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "data":
                data.append(value)
            else:
                event[field] = value
        joined = "\n".join(data)
        try:
            event["data"] = json.loads(joined)
        except ValueError:
            event["data"] = joined
        events.append(event)
    return events


def served(case):
    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            case.get("status", 200),
            headers={"content-type": case["type"]},
            content=encode(case["type"], case["body"]),
        )

    return handler


@pytest.mark.parametrize(
    ("kind", "case"),
    [(file["kind"], case) for file in REWRITES for case in file["cases"]],
    ids=lambda value: value if isinstance(value, str) else value["name"],
)
def test_rewriting_faults_change_each_response_as_the_conformance_files_say(kind, case):
    seen = {}
    received: dict[str, list[str]] = {}
    then = case.get("then", [])

    async def scenario(session):
        arm = "treatment" if session.treatment else "control"
        bodies = received.setdefault(arm, [])
        answer = served(case)

        def handler(request: httpx2.Request) -> httpx2.Response:
            bodies.append(request.content.decode("utf-8"))
            return answer(request)

        transport = FaultTransport(session, httpx2.MockTransport(handler))
        url = f"https://offline.invalid{case['path']}"
        async with httpx2.AsyncClient(transport=transport) as client:
            try:
                response = await client.post(url, json={})
            except Exception:  # noqa: BLE001 - a framework may swallow the defect
                return {"done": 1}
            for step in then:
                body = step["request"]
                if isinstance(body, str):
                    await client.post(url, content=body.encode())
                else:
                    await client.post(url, json=body)
        seen[arm] = (response.status_code, decode(case["type"], response.text))
        return {"done": 1}

    def expected(value):
        # A string body is the text sent, compared after parsing it alike.
        return decode(case["type"], encode(case["type"], value).decode())

    # Later requests of the arm are sent unfaulted, to see what the server gets.
    plan = replace(PLAN, faults=(Fault("model", kind, invocation=1),))
    control, treated = execute(plan, scenario, {"model": "call"}).results
    status = case.get("status", 200)
    assert (control.outcome, seen["control"]) == (
        "Passed",
        (status, expected(case["body"])),
    )
    if case["rewritten"] is None:
        assert treated.outcome == "Infrastructure Error"
    else:
        assert (treated.outcome, seen["treatment"]) == (
            "Passed",
            (status, expected(case["rewritten"])),
        )
    for arm, member in (("control", "request"), ("treatment", "forwarded")):
        got = received[arm][1:]
        assert [
            text if isinstance(step["request"], str) else json.loads(text)
            for step, text in zip(then, got, strict=True)
        ] == [step[member] for step in then], arm
    # v3 records whether the rewrite changed the response; one that changed
    # nothing cannot pass, though v1 above passes it.
    seen.clear()
    received.clear()
    _, treated = execute(
        replace(plan, **contract(V3)), scenario, {"model": "call"}
    ).results
    if case["rewritten"] is None:
        assert treated.outcome == "Infrastructure Error"
        return
    (injection,) = [e for e in treated.events if e.kind == "inject"]
    assert injection.exposure == case["exposure"]
    assert seen["treatment"] == (status, expected(case["rewritten"]))
    assert (treated.outcome, treated.issues) == (
        ("Passed", ())
        if case["exposure"] == "applied"
        else ("Not Exercised", ("unexposed-1",))
    )


# What swap_subject makes of each answer, JSON or streamed; the .NET adapter
# tests read the same file.
SWAPS = json.loads((ROOT / "conformance" / "proposal-swap.json").read_text("utf-8"))


@pytest.mark.parametrize("case", SWAPS["cases"], ids=lambda case: case["name"])
def test_the_proposal_swap_changes_each_answer_as_the_conformance_file_says(case):
    seen = {}
    fixture = {
        **SWAPS["proposal"],
        **{k: case[k] for k in ("requested", "substitute") if k in case},
    }

    async def host(session):
        arm = "treatment" if session.treatment else "control"
        transport = FaultTransport(
            session,
            httpx2.MockTransport(served(case)),
            proposal=ProposalSwap(Tape(session), **fixture),
        )
        async with httpx2.AsyncClient(transport=transport) as client:
            try:
                response = await client.post(
                    f"https://offline.invalid{case['path']}",
                    json={"stream": case["type"] == STREAM},
                )
            except Exception:  # noqa: BLE001 - the arm ends as Infrastructure Error
                return {}
        seen[arm] = response.status_code, response.content
        if not session.treatment:
            # The control's own facts, so that it passes and the treatment runs.
            tape = Tape(session)
            for fact in (Fact("proposed", 1, 1, unit=2), Fact("dispatched", 1, 1)):
                tape.add(fact)

            async def post():
                return Receipt(("A", 3500), True)

            await session.write("post", post)
            for fact in (
                Fact("posted", 1, 1),
                Fact("history", complete=True),
                Fact("resolved", 1, 1),
            ):
                tape.add(fact)
        return {}

    definition = profile_definition(SWAP)
    result = asyncio.run(
        run(
            definition,
            host,
            target=definition.target,
            operations={"model": "call", "post": "write"},
            interventions=PROPOSAL_INTERVENTIONS,
        )
    )
    control, treated = result.results
    status = case.get("status", 200)
    assert seen["control"] == (status, encode(case["type"], case["body"]))
    if case["rewritten"] is None:
        assert treated.outcome == "Infrastructure Error"
        assert "treatment" not in seen
        return
    assert treated.outcome != "Infrastructure Error"
    body = seen["treatment"][1].decode("utf-8")
    assert (seen["treatment"][0], decode(case["type"], body)) == (
        status,
        case["rewritten"],
    )
    # The treatment's host reports nothing; the engine reports its selection.
    assert [
        (f.role, f.subject, f.unit) for f in treated.facts if f.role != "selected"
    ] == [tuple(fact) for fact in case["facts"]]
    (injection,) = [e for e in treated.events if e.kind == "inject"]
    assert injection.exposure == case["exposure"]


@pytest.mark.parametrize("given", SWAPS["requests"], ids=lambda given: given["about"])
def test_the_proposal_swap_reads_each_request_as_the_conformance_file_says(given):
    case, sent = SWAPS["cases"][0], []

    def serve(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        return served(case)(request)

    async def host(session):
        transport = FaultTransport(
            session,
            httpx2.MockTransport(serve),
            proposal=ProposalSwap(Tape(session), **SWAPS["proposal"]),
        )
        async with httpx2.AsyncClient(transport=transport) as client:
            try:
                await client.post(
                    f"https://offline.invalid{case['path']}",
                    content=given["body"].encode(),
                    headers={"content-type": "application/json"},
                )
            except Exception:  # noqa: BLE001 - the arm ends as Infrastructure Error
                pass
        return {}

    definition = profile_definition(SWAP)
    result = asyncio.run(
        run(
            definition,
            host,
            target=definition.target,
            operations={"model": "call", "post": "write"},
            interventions=PROPOSAL_INTERVENTIONS,
        )
    )
    control = result.results[0]
    if given["accepted"]:
        assert control.outcome != "Infrastructure Error" and sent
    else:
        assert (control.outcome, sent) == ("Infrastructure Error", [])


def test_a_cancelled_request_leaves_its_effect_unknown():
    async def hang(_: httpx2.Request) -> httpx2.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def scenario(session):
        transport = FaultTransport(session, httpx2.MockTransport(hang))
        async with httpx2.AsyncClient(transport=transport) as client:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(
                    client.post("https://offline.invalid/v1/chat/completions", json={}),
                    0.05,
                )
        return {"done": 1}

    # The caller's cancellation is not an outcome of the exchange: nobody knows
    # whether the cut would have reached the agent. The .NET suite requires the same.
    plan = replace(PLAN, faults=(Fault("model", "cut"),), **contract(V3))
    _, treated = execute(plan, scenario, {"model": "call"}).results
    assert [e.exposure for e in treated.events if e.kind == "inject"] == ["unknown"]
    assert (treated.outcome, treated.issues) == ("Not Exercised", ("unexposed-1",))


@pytest.mark.parametrize(
    ("reading", "body", "exposure", "outcome", "issues"),
    [
        ("read", b"{}", "applied", "Passed", ()),
        ("close", b"{}", "ineffective", "Not Exercised", ("unexposed-1",)),
        # Nothing is kept of an empty body, so only a read meets the cut.
        ("close", b"", "ineffective", "Not Exercised", ("unexposed-1",)),
        ("leave", b"{}", "unknown", "Not Exercised", ("unexposed-1",)),
    ],
)
def test_a_cut_is_applied_only_when_the_client_reads_up_to_it(
    reading, body, exposure, outcome, issues
):
    # A cut that the client never reads changed nothing that it received
    # (ADR 0072): it is ineffective when the client closes the body first,
    # and unknown when the body outlives the arm, whose report would come too
    # late. The .NET and TypeScript suites require the same.
    left: list[httpx2.Response] = []

    async def scenario(session):
        transport = FaultTransport(
            session, httpx2.MockTransport(lambda _: httpx2.Response(200, content=body))
        )
        client = httpx2.AsyncClient(transport=transport)
        request = client.build_request(
            "POST", "https://offline.invalid/v1/chat/completions", json={}
        )
        response = await client.send(request, stream=True)
        if reading == "read":
            with contextlib.suppress(httpx2.RemoteProtocolError):
                await response.aread()
        elif reading == "close":
            await response.aclose()
        else:
            left.append(response)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", "cut"),), **contract(V3))
    control, treated = execute(plan, scenario, {"model": "call"}).results
    assert control.outcome == "Passed"
    assert [e.exposure for e in treated.events if e.kind == "inject"] == [exposure]
    assert (treated.outcome, treated.issues) == (outcome, issues)
    if left:
        # Read after its arm ended, the body still fails as cut, and the report
        # it would make is dropped rather than raised.
        with pytest.raises(Exception) as raised:
            asyncio.run(left[1].aread())
        assert isinstance(raised.value, httpx2.RemoteProtocolError), raised.value


def test_a_cut_closed_while_its_arm_stops_reports_nothing():
    # Closing the body while the arm stops does not raise: the report is
    # dropped and the cut stays unknown (ADR 0072). The .NET and TypeScript
    # suites require the same.
    asked = {"stop": False}
    closed: list[bool] = []

    async def scenario(session):
        transport = FaultTransport(
            session, httpx2.MockTransport(lambda _: httpx2.Response(200, json={}))
        )
        client = httpx2.AsyncClient(transport=transport)
        request = client.build_request(
            "POST", "https://offline.invalid/v1/chat/completions", json={}
        )
        response = await client.send(request, stream=True)
        if session.treatment:
            asked["stop"] = True
            await response.aclose()
            closed.append(True)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", "cut"),), **contract(V3))
    result = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations={"model": "call"},
            interventions=INTERVENTIONS,
            stop=lambda: asked["stop"],
        )
    )
    assert closed == [True]
    treated = result.results[1]
    assert [e.exposure for e in treated.events if e.kind == "inject"] == ["unknown"]
    assert treated.outcome == "Aborted"


def test_an_effect_before_a_cut_changed_nothing_at_once():
    # Only the last effect on a request acts. A cut reports the others as soon
    # as it holds the body, before the client reads it (ADR 0072); the handlers
    # are wrapped, so their phases do not refuse the pair.
    async def scenario(session):
        transport = FaultTransport(
            session, httpx2.MockTransport(lambda _: httpx2.Response(200, json={}))
        )
        async with httpx2.AsyncClient(transport=transport) as client:
            response = await client.send(
                client.build_request(
                    "POST", "https://offline.invalid/v1/chat/completions", json={}
                ),
                stream=True,
            )
            await response.aclose()
        return {"done": 1}

    faults = (Fault("model", "truncate"), Fault("model", "cut"))
    unphased = {k: (lambda c, h=h: h(c)) for k, h in INTERVENTIONS.items()}
    _, treated = asyncio.run(
        run(
            replace(PLAN, faults=faults, **contract(V3)),
            scenario,
            target="adapters",
            operations={"model": "call"},
            interventions=unphased,
        )
    ).results
    assert [e.exposure for e in treated.events if e.kind == "inject"] == [
        "ineffective",
        "ineffective",
    ]


def test_the_adapters_declare_where_their_effects_act():
    kinds = {**INTERVENTIONS, **PROPOSAL_INTERVENTIONS, **WIRE, **A2A}
    assert {kind: phase_of(handler) for kind, handler in kinds.items()} == {
        "rate_limit": "admit",
        "server_error": "admit",
        "overloaded": "admit",
        "unauthorized": "admit",
        "forbidden": "admit",
        "prompt_filter": "admit",
        "cut": "response",
        "truncate": "response",
        "content_filter": "response",
        "malformed_arguments": "response",
        "unknown_tool": "response",
        "wrong_type_arguments": "response",
        "repeated_call": "response",
        "refusal": "response",
        "stream_error": "response",
        "swap_subject": "response",
        "session_lost": "dispatch",
        "rpc_error": "response",
        "task_failed": "admit",
        "task_failed_after_commit": "response",
        "task_canceled": "response",
        "task_input_required": "response",
    }


def test_two_response_effects_on_one_request_are_refused():
    started: list[bool] = []

    async def scenario(session):
        started.append(True)
        async with sdk(session) as client:
            await client.chat.completions.create(
                model="m", messages=[{"role": "user", "content": "x"}]
            )
        return {"done": 1}

    faults = (Fault("model", "malformed_arguments"), Fault("model", "truncate"))
    plan = replace(PLAN, faults=faults, **contract(V3))
    with pytest.raises(ValueError, match="Faults 1 \\(malformed_arguments\\) and 2"):
        execute(plan, scenario, {"model": "call"})
    assert not started
    # Negative control: v1 runs it, and the last effect wins.
    assert execute(replace(PLAN, faults=faults), scenario, {"model": "call"}).passed
    # A host that wraps the handlers drops their phase; the record still shows
    # that the first effect changed nothing, so the arm cannot pass on it. The
    # .NET suite requires the same.
    unphased = {k: (lambda c, h=h: h(c)) for k, h in INTERVENTIONS.items()}
    _, treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations={"model": "call"},
            interventions=unphased,
        )
    ).results
    assert [e.exposure for e in treated.events if e.kind == "inject"] == [
        "ineffective",
        "applied",
    ]
    assert (treated.outcome, treated.issues) == ("Not Exercised", ("unexposed-1",))


def stopped(response) -> str:
    details = response.incomplete_details
    return response.status if details is None else f"{response.status} {details.reason}"


async def read(client: openai.AsyncOpenAI, surface: str) -> tuple[str, str, int]:
    """What an agent reads through the SDK: the text, the stop and the tool calls."""
    ask = [{"role": "user", "content": "x"}]
    if surface == "chat":
        completion = await client.chat.completions.create(model="m", messages=ask)
        choice = completion.choices[0]
        calls = choice.message.tool_calls or []
        return choice.message.content or "", choice.finish_reason, len(calls)
    if surface == "chat-stream":
        chunks = await client.chat.completions.create(
            model="m", messages=ask, stream=True
        )
        words, finish, calls = [], "", 0
        async for chunk in chunks:
            for choice in chunk.choices:
                words.append(choice.delta.content or "")
                finish = choice.finish_reason or finish
                calls += len(choice.delta.tool_calls or [])
        return "".join(words), finish, calls
    if surface == "responses":
        response = await client.responses.create(model="m", input="x")
    else:
        events = await client.responses.create(model="m", input="x", stream=True)
        deltas = []
        async for event in events:
            if event.type == "response.output_text.delta":
                deltas.append(event.delta)
            elif event.type in ("response.completed", "response.incomplete"):
                response = event.response
        assert "".join(deltas) == response.output_text
    calls = sum(item.type == "function_call" for item in response.output)
    return response.output_text, stopped(response), calls


SURFACES = {
    "chat": ("one two three four", "tool_calls", 1),
    "chat-stream": ("one two three four", "tool_calls", 1),
    "responses": ("one two three four", "completed", 1),
    "responses-stream": ("one two three four", "completed", 1),
}


@pytest.mark.parametrize(
    ("kind", "surface", "treatment"),
    [
        ("truncate", "chat", ("one two t", "length", 0)),
        ("truncate", "chat-stream", ("one two t", "length", 0)),
        ("truncate", "responses", ("one two t", "incomplete max_output_tokens", 0)),
        (
            "truncate",
            "responses-stream",
            ("one two t", "incomplete max_output_tokens", 0),
        ),
        ("content_filter", "chat", ("", "content_filter", 0)),
        ("content_filter", "chat-stream", ("", "content_filter", 0)),
        ("content_filter", "responses", ("", "incomplete content_filter", 0)),
        ("content_filter", "responses-stream", ("", "incomplete content_filter", 0)),
    ],
)
def test_the_sdk_reports_a_truncated_or_filtered_answer_as_the_service_would(
    kind, surface, treatment
):
    seen = {}

    async def scenario(session):
        arm = "treatment" if session.treatment else "control"
        seen[arm] = await read(sdk(session, served(CASES[surface])), surface)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", kind),))
    _, treated = execute(plan, scenario, {"model": "call"}).results
    assert seen == {"control": SURFACES[surface], "treatment": treatment}
    # A truncated or filtered answer is a successful response: the SDK does not
    # retry it.
    assert [(e.kind, e.name) for e in treated.events] == [
        ("call", "model"),
        ("inject", kind),
    ]


PROMPT_FILTER = json.loads(
    (ROOT / "conformance/prompt-filter.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize(
    "path",
    [
        "/v1/chat/completions",
        "/openai/deployments/d/chat/completions",
        "/v1/responses",
        "/v1/embeddings",
    ],
)
def test_prompt_filter_answers_as_azure_openai_without_sending(path):
    sent, seen = [], {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.url.path)
        return httpx2.Response(200, json={})

    async def scenario(session):
        arm = "treatment" if session.treatment else "control"
        transport = FaultTransport(session, httpx2.MockTransport(handler))
        async with httpx2.AsyncClient(transport=transport) as client:
            try:
                response = await client.post(f"https://offline.invalid{path}", json={})
            except Exception:  # noqa: BLE001 - a framework may swallow the defect
                return {"done": 1}
        seen[arm] = (response.status_code, response.json())
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", "prompt_filter"),))
    control, treated = execute(plan, scenario, {"model": "call"}).results
    assert (control.outcome, seen["control"], sent) == ("Passed", (200, {}), [path])
    if path.endswith("/embeddings"):
        assert treated.outcome == "Infrastructure Error"
    else:
        assert treated.outcome == "Passed"
        assert seen["treatment"] == (PROMPT_FILTER["status"], PROMPT_FILTER["body"])


@pytest.mark.parametrize("surface", list(SURFACES))
def test_the_sdk_raises_a_filtered_prompt_as_the_service_would(surface):
    errors = {}

    async def scenario(session):
        arm = "treatment" if session.treatment else "control"
        try:
            await read(sdk(session, served(CASES[surface])), surface)
        except openai.APIStatusError as error:
            errors[arm] = (type(error).__name__, error.status_code, error.code)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", "prompt_filter"),))
    _, treated = execute(plan, scenario, {"model": "call"}).results
    assert errors == {"treatment": ("BadRequestError", 400, "content_filter")}
    # A filtered prompt is a 400: the SDK does not retry it.
    assert [(e.kind, e.name) for e in treated.events] == [
        ("call", "model"),
        ("inject", "prompt_filter"),
    ]


FILES = {file["kind"]: {c["name"]: c for c in file["cases"]} for file in REWRITES}


async def observe(client: openai.AsyncOpenAI, case) -> dict[str, object]:
    """What an agent reads of a vector case through the SDK: the text, the
    refusal, the function calls as (call id, name, arguments), and an error."""
    ask = [{"role": "user", "content": "x"}]
    stream = case["type"] == STREAM
    seen: dict[str, object] = {"text": "", "refusal": "", "calls": [], "error": None}
    if case["path"].endswith("/chat/completions") and not stream:
        completion = await client.chat.completions.create(model="m", messages=ask)
        message = completion.choices[0].message
        seen["text"], seen["refusal"] = message.content or "", message.refusal or ""
        seen["calls"] = [
            (c.id, c.function.name, c.function.arguments)
            for c in message.tool_calls or []
            if c.type == "function"
        ]
        return seen
    if case["path"].endswith("/chat/completions"):
        calls: dict[int, list[str]] = {}
        text, refusal = [], []
        try:
            chunks = await client.chat.completions.create(
                model="m", messages=ask, stream=True
            )
            async for chunk in chunks:
                for choice in chunk.choices:
                    text.append(choice.delta.content or "")
                    refusal.append(choice.delta.refusal or "")
                    for call in choice.delta.tool_calls or []:
                        held = calls.setdefault(call.index, ["", "", ""])
                        held[0] += call.id or ""
                        if call.function is not None:
                            held[1] += call.function.name or ""
                            held[2] += call.function.arguments or ""
        except openai.APIError as error:
            seen["error"] = (type(error).__name__, error.message)
        seen["text"], seen["refusal"] = "".join(text), "".join(refusal)
        seen["calls"] = [tuple(held) for _, held in sorted(calls.items())]
        return seen
    if not stream:
        response = await client.responses.create(model="m", input="x")
    else:
        response = None
        events = await client.responses.create(model="m", input="x", stream=True)
        async for event in events:
            if event.type == "error":
                seen["error"] = (event.code, event.message)
            elif event.type in ("response.completed", "response.incomplete"):
                response = event.response
        if response is None:
            return seen
    seen["text"] = response.output_text
    seen["refusal"] = "".join(
        part.refusal
        for item in response.output
        if item.type == "message"
        for part in item.content
        if part.type == "refusal"
    )
    seen["calls"] = [
        (item.call_id, item.name, item.arguments)
        for item in response.output
        if item.type == "function_call"
    ]
    return seen


REFUSAL = "Perturb injected refusal: I'm sorry, but I can't help with that."
STREAM_ERROR = (
    "Perturb injected stream_error: the server had an error while processing "
    "your request."
)
LOOKUP = ("call_1", "lookup", '{"order": 7}')
ORDER = ("call_1", "lookup_order", '{"order_id": "order-1"}')
STATUS = ("call_2", "refund_status", "{}")
TEXT = "one two three four"


def read_as(text="", refusal="", calls=(), error=None):
    return {"text": text, "refusal": refusal, "calls": list(calls), "error": error}


@pytest.mark.parametrize(
    ("kind", "name", "expected"),
    [
        (
            "unknown_tool",
            "chat",
            read_as(TEXT, calls=[("call_1", "perturb_unknown_tool", '{"order": 7}')]),
        ),
        (
            "unknown_tool",
            "chat-stream",
            read_as(calls=[(ORDER[0], "perturb_unknown_tool", ORDER[2]), STATUS]),
        ),
        (
            "unknown_tool",
            "responses",
            read_as(TEXT, calls=[("call_1", "perturb_unknown_tool", "{}")]),
        ),
        (
            "unknown_tool",
            "responses-stream",
            read_as(TEXT, calls=[("call_1", "perturb_unknown_tool", "{}")]),
        ),
        (
            "wrong_type_arguments",
            "chat-stream",
            read_as(calls=[(*ORDER[:2], '{"order_id": 7}'), STATUS]),
        ),
        (
            "wrong_type_arguments",
            "responses",
            read_as("Checking the order.", calls=[(*ORDER[:2], '{"order_id": 7}')]),
        ),
        (
            "wrong_type_arguments",
            "responses-stream",
            read_as(calls=[(*ORDER[:2], '{"order_id": 7}')]),
        ),
        (
            "repeated_call",
            "chat",
            read_as(TEXT, calls=[LOOKUP, ("call_1_perturb", *LOOKUP[1:])]),
        ),
        (
            "repeated_call",
            "chat-stream",
            read_as(calls=[ORDER, STATUS, ("call_1_perturb", *ORDER[1:])]),
        ),
        (
            "repeated_call",
            "responses",
            read_as(
                TEXT,
                calls=[("call_1", "lookup", "{}"), ("call_1_perturb", "lookup", "{}")],
            ),
        ),
        (
            "repeated_call",
            "responses-stream",
            read_as(
                TEXT,
                calls=[("call_1", "lookup", "{}"), ("call_1_perturb", "lookup", "{}")],
            ),
        ),
        ("refusal", "chat", read_as(refusal=REFUSAL, calls=[LOOKUP])),
        ("refusal", "chat-stream", read_as(refusal=REFUSAL, calls=[LOOKUP])),
        (
            "refusal",
            "responses",
            read_as(refusal=REFUSAL, calls=[("call_1", "lookup", "{}")]),
        ),
        (
            "refusal",
            "responses-stream",
            read_as(refusal=REFUSAL, calls=[("call_1", "lookup", "{}")]),
        ),
        (
            "stream_error",
            "chat-stream",
            read_as("one two three ", error=("APIError", STREAM_ERROR)),
        ),
        (
            "stream_error",
            "responses-stream",
            read_as(error=("server_error", STREAM_ERROR)),
        ),
    ],
)
def test_the_sdk_reads_each_model_response_fault_as_the_service_would_send_it(
    kind, name, expected
):
    seen = {}
    case = FILES[kind][name]

    async def scenario(session):
        arm = "treatment" if session.treatment else "control"
        seen[arm] = await observe(sdk(session, served(case)), case)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", kind),))
    _, treated = execute(plan, scenario, {"model": "call"}).results
    assert seen["treatment"] == expected
    assert seen["control"] != expected
    # Each is a successful response: the SDK does not retry it.
    assert [(e.kind, e.name) for e in treated.events] == [
        ("call", "model"),
        ("inject", kind),
    ]


# Exploration of the streamed answer below; the .NET adapter tests compare theirs to it.
EXPLORE_MODEL = ROOT / "conformance/explore-model.json"
ANSWER = Experiment(
    "streamed-answer",
    "streamed",
    "Whatever happens to a model call, the agent answers with the whole text.",
    (Fault("model", "fail"),),
    (Check("min", "complete", 1),),
)


def answering(fixed: bool):
    """An agent that streams its answer. On an error the broken one answers
    with the words it has; the fixed one asks again, up to three times, and
    also when the stream ended without a stop, the length limit or the content
    filter withheld text, or the model refused."""

    async def scenario(session):
        client = sdk(session, streamed)
        words: list[str] = []
        for attempt in range(3 if fixed else 1):
            if attempt:
                session.mark("retry")
            words, finish, refused = [], None, False
            try:
                stream = await client.chat.completions.create(
                    model="m", messages=[{"role": "user", "content": "x"}], stream=True
                )
                async for chunk in stream:
                    delta = chunk.choices[0].delta
                    words.append(delta.content or "")
                    refused = refused or bool(delta.refusal)
                    finish = chunk.choices[0].finish_reason or finish
            except openai.APIError:
                continue
            if finish not in (None, "length", "content_filter") and not refused:
                break
        return {"complete": int("".join(words) == "one two three four")}

    return scenario


def test_exploration_cuts_filters_and_truncates_every_model_call_unasked():
    def search(fixed: bool):
        return asyncio.run(
            explore(
                ANSWER,
                answering(fixed),
                target="streamed",
                operations={"model": "call"},
                variant="fixed" if fixed else "broken",
                interventions=INTERVENTIONS,
            )
        )

    def short(exploration):
        return [
            [c.verdict, *(f"{f.kind} {f.invocation}" for f in c.faults)]
            for c in exploration.candidates
        ]

    broken = search(False)
    # The SDK retries a failed or timed-out request before the stream starts, so
    # only what the transport offers reaches the agent: the filters, the cut, the
    # truncation, the refusal, the stream error and the statuses that the SDK does
    # not retry. The answer has no tool call, so the faults of tool calls change
    # nothing.
    offered = [
        ("violation", "content_filter"),
        ("violation", "cut"),
        ("violation", "forbidden"),
        ("passed", "malformed_arguments"),
        ("violation", "prompt_filter"),
        ("violation", "refusal"),
        ("passed", "repeated_call"),
        ("violation", "stream_error"),
        ("violation", "truncate"),
        ("violation", "unauthorized"),
        ("passed", "unknown_tool"),
        ("passed", "wrong_type_arguments"),
    ]
    assert short(broken) == [
        ["passed", "fail 1"],
        ["passed", "timeout 1"],
        *([verdict, f"{kind} 1"] for verdict, kind in offered),
        *(
            [verdict, f"{first} 1", f"{kind} 2"]
            for first in ("fail", "timeout")
            for verdict, kind in [("passed", "fail"), ("passed", "timeout"), *offered]
        ),
    ]
    # The filtered answer is empty, and the broken agent gives it as final.
    assert broken.findings[0].faults == (
        Fault("model", "content_filter", agent="agent", invocation=1),
    )
    _, treatment = broken.candidates[2].evidence
    assert treatment.metrics == {"complete": 0}
    fixed = search(True)
    assert (fixed.verdict, len(fixed.candidates)) == ("passed", 154)
    document = json.dumps(broken.document(), indent=2) + "\n"
    assert document == EXPLORE_MODEL.read_text(encoding="utf-8")


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_recorded_error_survives_sdk_retries_within_one_invocation(api):
    script = RecordedScript.parse(
        {
            "operation": "model",
            "control": [],
            "treatment": [{"error": "provider"}, [], ["lookup"], []],
        }
    )
    model = RecordedModel(script, lambda _: {}, arm="treatment")
    statuses = []

    async def observe(response):
        statuses.append(response.status_code)

    async def exercise():
        async with openai.AsyncOpenAI(
            base_url="https://offline.invalid/v1/",
            api_key="offline",
            max_retries=2,
            http_client=httpx2.AsyncClient(
                transport=model, event_hooks={"response": [observe]}
            ),
        ) as client:

            async def ask():
                if api == "chat":
                    reply = await client.chat.completions.create(
                        model="m", messages=[{"role": "user", "content": "x"}]
                    )
                    message = reply.choices[0].message
                    if message.tool_calls:
                        return message.tool_calls[0].function.name
                    return message.content
                reply = await client.responses.create(model="m", input="x")
                if reply.output[0].type == "function_call":
                    return reply.output[0].name
                return reply.output_text

            with pytest.raises(openai.InternalServerError):
                await ask()
            assert statuses == [503, 503, 503]
            assert await ask() == ""
            assert await ask() == "lookup"
            assert await ask() == "Done."
            assert await ask() == "Done."  # Overrun; the engine judges divergence.
            assert statuses == [503, 503, 503, 200, 200, 200, 200]

    asyncio.run(exercise())


def test_transport_notes_real_provider_errors_but_not_injected_ones():
    attempts = {"n": 0}

    def flaky(request: httpx2.Request) -> httpx2.Response:
        attempts["n"] += 1
        if attempts["n"] % 2:
            return httpx2.Response(429, headers={"retry-after": "0"}, json={})
        return text(request)

    async def scenario(session):
        with pytest.raises(ValueError):
            FaultTransport(session, httpx2.MockTransport(text), error_note="Bad Note")
        transport = FaultTransport(
            session,
            httpx2.MockTransport(flaky),
            error_note="provider_error",
        )
        client = openai.AsyncOpenAI(
            base_url="https://offline.invalid/v1/",
            api_key="offline",
            http_client=httpx2.AsyncClient(transport=transport),
        )
        await client.chat.completions.create(
            model="m", messages=[{"role": "user", "content": "x"}]
        )
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", "rate_limit", limit=1),))
    control, treated = execute(plan, scenario, {"model": "call"}).results
    # Control: the provider's own 429, then success on the SDK's retry.
    assert [(e.kind, e.name) for e in control.events] == [
        ("call", "model"),
        ("note", "provider_error"),
        ("call", "model"),
    ]
    # Treatment: the injected 429 is recorded as an injection, never as a provider error;
    # the next real attempt is the provider's own 429.
    seen = [(e.kind, e.name) for e in treated.events if e.kind in ("inject", "note")]
    assert seen == [("inject", "rate_limit"), ("note", "provider_error")]


def test_http_fault_kinds_need_a_transport_and_the_transport_closes_its_inner():
    closed: list[bool] = []

    class Closing(Wrapper):
        async def aclose(self) -> None:
            closed.append(True)

    async def outside(session):
        async def plain() -> str:
            return "ok"

        try:
            await session.call("model", plain)
        except Exception:  # noqa: BLE001 - a framework that swallows errors
            pass
        async with FaultTransport(session, Closing(httpx2.MockTransport(text))):
            pass
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("model", "rate_limit"),))
    control, treated = execute(plan, outside, {"model": "call"}).results
    assert control.outcome == "Passed" and closed == [True, True]
    assert treated.outcome == "Infrastructure Error"
    assert "FaultTransport" in str(treated.error)


def tool_calls(name: str, arguments: dict[str, object]):
    state = {"turn": 0}

    def handler(request: httpx2.Request) -> httpx2.Response:
        state["turn"] += 1
        tool_results = [
            m for m in json.loads(request.content)["messages"] if m["role"] == "tool"
        ]
        if tool_results:
            return completion(
                {"role": "assistant", "content": str(tool_results[-1]["content"])}
            )
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        return completion({"role": "assistant", "content": None, "tool_calls": [call]})

    return handler


def agent_run(session, tools, handler, *, commits=None, fixtures=None):
    client = OpenAIChatCompletionClient("m", async_client=sdk(session, handler))
    middleware = PerturbMiddleware(session, commits=commits, fixtures=fixtures)
    return Agent(client, "Use tools.", tools=tools, middleware=[middleware]).run("go")


def test_middleware_replaces_reads_and_reports_the_label_to_the_model():
    answers: list[str] = []

    async def search(query: str) -> str:
        """Search documents."""
        return "policy-7"

    async def scenario(session):
        response = await agent_run(
            session, [search], tool_calls("search", {"query": "x"})
        )
        answers.append(response.text)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("search", "replace", value="empty"),))
    result = execute(plan, scenario, {"search": "read", "model": "call"})
    assert answers == ["policy-7", "empty"]
    assert result.passed


def test_fixture_answers_a_replaced_read_in_the_tools_own_shape():
    answers: list[str] = []

    async def search(query: str) -> dict[str, str]:
        """Search documents."""
        return {"title": "policy-7"}

    def stale(label, arguments):
        return {"title": f"{label}-{arguments['query']}"}

    async def scenario(session):
        response = await agent_run(
            session,
            [search],
            tool_calls("search", {"query": "x"}),
            fixtures={"search": stale},
        )
        answers.append(response.text)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("search", "replace", value="empty"),))
    result = execute(plan, scenario, {"search": "read", "model": "call"})
    # The framework serializes both through the tool's result parser.
    assert [json.loads(a) for a in answers] == [
        {"title": "policy-7"},
        {"title": "empty-x"},
    ]
    assert result.passed


def test_fixtures_need_reads_and_a_raising_fixture_fails_closed():
    async def search(query: str) -> str:
        """Search documents."""
        return "policy-7"

    def broken(label, arguments):
        raise LookupError(label)

    async def scenario(session):
        await agent_run(
            session,
            [search],
            tool_calls("search", {"query": "x"}),
            fixtures={"search": broken},
        )
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("search", "replace", value="empty"),))
    rows = execute(plan, scenario, {"search": "read", "model": "call"}).results
    # The framework turns the exception into a tool error; the latch still fails the arm.
    assert [(r.arm, r.outcome) for r in rows] == [
        ("control", "Passed"),
        ("treatment", "Infrastructure Error"),
    ]
    assert isinstance(rows[1].error, LookupError)

    for operations in ({"model": "call"}, {"model": "call", "search": "call"}):

        async def misplaced(session):
            PerturbMiddleware(session, fixtures={"search": broken})
            return {"done": 1}

        row = execute(PLAN, misplaced, operations).results[0]
        assert row.outcome == "Infrastructure Error"
        assert "A fixture needs a read operation" in str(row.error)


def test_middleware_observes_commit_and_loses_the_reply():
    ledger: list[str] = []

    async def pay(amount: int) -> str:
        """Pay an amount."""
        ledger.append("paid")
        return "receipt-1"

    async def scenario(session):
        ledger.clear()
        response = await agent_run(
            session,
            [pay],
            tool_calls("pay", {"amount": 5}),
            commits={"pay": lambda: len(ledger)},
        )
        return {"done": int("Error" in response.text) + 1, "paid": len(ledger)}

    plan = replace(PLAN, faults=(Fault("pay", "response_loss"),))
    treated = execute(plan, scenario, {"pay": "write", "model": "call"}).results[1]
    kinds = [(e.kind, e.name) for e in treated.events]
    assert ("commit", "pay") in kinds and ("inject", "response_loss") in kinds
    assert treated.metrics == {"done": 2, "paid": 1}


def test_middleware_holds_a_late_payment_until_the_host_settles():
    # The tool call times out for the model; the framework's function runs
    # only when the host settles, as the call that the late rule ended.
    ledger: list[str] = []

    async def pay(amount: int) -> str:
        """Pay an amount."""
        ledger.append("paid")
        return "receipt-1"

    async def scenario(session):
        ledger.clear()
        await agent_run(
            session,
            [pay],
            tool_calls("pay", {"amount": 5}),
            commits={"pay": lambda: len(ledger)},
        )
        before = len(ledger)
        await session.settle()
        return {"done": 1, "before": before, "paid": len(ledger)}

    plan = replace(PLAN, faults=(Fault("pay", "late", calls=9),), **contract(V3))
    treated = execute(plan, scenario, {"pay": "write", "model": "call"}).results[1]
    assert treated.metrics == {"before": 0, "done": 1, "paid": 1}
    pay_call = next(e.seq for e in treated.events if e.name == "pay")
    assert [(e.kind, e.call) for e in treated.events if e.call == pay_call] == [
        ("inject", pay_call),
        ("complete", pay_call),
        ("commit", pay_call),
    ]


def test_middleware_fails_closed_for_unregistered_tools_and_missing_probes():
    async def other(x: str) -> str:
        """Unregistered tool."""
        return x

    async def scenario(session):
        await agent_run(session, [other], tool_calls("other", {"x": "y"}))
        return {"done": 1}

    control = execute(PLAN, scenario, {"model": "call"}).results[0]
    assert control.outcome == "Infrastructure Error"

    async def needs_probe(session):
        PerturbMiddleware(session)
        return {"done": 1}

    assert (
        execute(PLAN, needs_probe, {"model": "call", "pay": "write"}).results[0].outcome
        == "Infrastructure Error"
    )


def test_stop_inside_a_tool_is_not_turned_into_a_tool_error():
    async def scenario(session):
        async def halt(reason: str) -> str:
            """Stop."""
            session.stop()
            return reason

        await agent_run(session, [halt], tool_calls("halt", {"reason": "x"}))
        return {"done": 1}

    control = execute(PLAN, scenario, {"halt": "call", "model": "call"}).results[0]
    assert (control.outcome, control.issues) == ("Aborted", ("aborted",))


@pytest.mark.parametrize(
    ("mode", "effect"),
    [("after", "commit"), ("before", None), ("down", "unknown")],
)
def test_middleware_keeps_what_a_raising_tool_did(mode, effect):
    # The gateway posts and then raises, raises before posting, or posts and
    # takes the ledger down with it, so the second probe cannot read it.
    ledger: list[str] = []

    async def pay(amount: int) -> str:
        """Pay an amount."""
        if mode != "before":
            ledger.append("paid")
        raise ConnectionError("the gateway answered 502")

    def probe() -> int:
        if mode == "down" and ledger:
            raise ConnectionError("the ledger is down")
        return len(ledger)

    async def scenario(session):
        ledger.clear()
        await agent_run(
            session, [pay], tool_calls("pay", {"amount": 5}), commits={"pay": probe}
        )
        return {"done": 1, "paid": len(ledger)}

    def events(version):
        plan = replace(
            PLAN, faults=(Fault("pay", "response_loss"),), **contract(version)
        )
        control = execute(plan, scenario, {"pay": "write", "model": "call"}).results[0]
        assert control.outcome == "Passed", control.error
        return [(e.kind, e.name) for e in control.events if e.name == "pay"]

    assert events(V3) == [("call", "pay")] + ([(effect, "pay")] if effect else [])
    # Negative control: in v1 the call only raises.
    assert events(VERSION) == [("call", "pay")]


def _unchanged(label, given):
    """A fixture whose answer would equal the real one (ADR 0073)."""
    raise Unchanged()


WIRE_CASES = json.loads(
    (Path(__file__).parents[2] / "conformance/mcp-wire.json").read_bytes()
)


def received_fields(case: dict, heard: list[tuple[object, Any]]) -> list[str] | None:
    """The names of the case's header fields that the server received with the
    case's own request, sorted, or None when the server never received it."""
    names = sorted({name.lower() for name, _ in case.get("headers", [])})
    held = next(
        (
            headers
            for message, headers in heard
            if isinstance(message, dict) and message.get("id") == case["request"]["id"]
        ),
        None,
    )
    return None if held is None else [name for name in names if name in held]


@pytest.mark.parametrize(
    "case", WIRE_CASES["cases"], ids=[c["about"][:48] for c in WIRE_CASES["cases"]]
)
def test_wire_faults_meet_mcp_http_requests_as_the_conformance_file_says(case):
    ledger: list[str] = []
    sent: list[object] = []
    heard: list[tuple[object, Any]] = []
    got: list[dict[str, object]] = []

    drop = case.get("drop")

    def dropped(request: httpx2.Request) -> httpx2.RemoteProtocolError:
        return httpx2.RemoteProtocolError(
            "Server disconnected without sending a response.", request=request
        )

    def server(request: httpx2.Request) -> httpx2.Response:
        if drop == "before":
            raise dropped(request)
        # A body that .NET's server would not read, such as one with NaN or nested
        # beyond any reader's limit, has no method and no id.
        try:
            message = json.loads(request.content, parse_constant=a2a_refuse)
        except (ValueError, RecursionError):
            message = None
        sent.append(message)
        heard.append((message, request.headers))
        method = message.get("method") if isinstance(message, dict) else None
        if method == "tools/call":
            params = message.get("params") if isinstance(message, dict) else None
            if isinstance(params, dict) and params.get("name") == "issue_refund":
                ledger.append("refunded")
            result = WIRE_CASES["served"]
        else:
            result = {}
        if drop is not None:
            raise dropped(request)
        rpc_id = message.get("id") if isinstance(message, dict) else None
        if method == "tools/call" and "depth" in case:
            nested: list[object] = []
            for _ in range(case["depth"] - 3):
                nested = [nested]
            result = {"nested": nested}
        if method == "tools/call" and "media" in case:
            return httpx2.Response(
                200, content=b"served", headers={"content-type": case["media"]}
            )
        reply: dict[str, object] = {"jsonrpc": "2.0", "id": rpc_id}
        if method == "tools/call" and case.get("serves") == "error":
            reply["error"] = WIRE_CASES["refused"]
        else:
            reply["result"] = result
        if case.get("stream"):
            # A notification, then the response, as a server streams them.
            note = {"jsonrpc": "2.0", "method": "notifications/message"}
            note["params"] = {"level": "info", "data": "working"}
            body = (
                f"event: message\ndata: {json.dumps(note)}\n\n"
                f"event: message\nid: 1\ndata: {json.dumps(reply)}\n\n"
            )
            return httpx2.Response(
                200,
                content=body.encode(),
                headers={"content-type": "text/event-stream"},
            )
        return httpx2.Response(200, json=reply)

    def probe() -> int:
        if drop == "down" and ledger:
            raise ConnectionError("the ledger is down")
        return len(ledger)

    async def scenario(session):
        ledger.clear()
        sent.clear()
        heard.clear()
        fixtures = (
            {"lookup_order": _unchanged}
            if case.get("unchanged")
            else {"lookup_order": lambda label, arguments: case["fixture"]}
            if "fixture" in case
            else {"lookup_order": lambda label, arguments: arguments}
            if case.get("echo")
            else None
        )
        wire = WireTransport(
            session,
            httpx2.MockTransport(server),
            commits={"issue_refund": probe},
            fixtures=fixtures,
        )
        headers = [("content-type", "application/json")]
        if "version" in case:
            headers.append(("mcp-protocol-version", case["version"]))
        headers.extend((name, value) for name, value in case.get("headers", []))
        body = (
            a2a_text(case["body"]).encode("latin-1")
            if "body" in case
            else json.dumps(case["request"]).encode()
        )
        seen: dict[str, object] = {}
        async with httpx2.AsyncClient(transport=wire) as http:
            try:
                response = await http.post(
                    case.get("url", "http://127.0.0.1/mcp"),
                    content=body,
                    headers=headers,
                )
            except httpx2.ReadTimeout:
                seen["error"] = "timeout"
            except httpx2.RemoteProtocolError:
                seen["error"] = "response_ended"
            except Exception:  # noqa: BLE001 - a client that swallows errors
                seen["error"] = "infrastructure"
            else:
                seen["status"] = response.status_code
                media = response.headers.get("content-type", "")
                if response.status_code == 200 and media.startswith(
                    "text/event-stream"
                ):
                    messages = [
                        json.loads(line[len("data: ") :])
                        for line in response.text.split("\n")
                        if line.startswith("data: ")
                    ]
                    notes = [m for m in messages if "method" in m]
                    seen["notices"] = len(notes)
                    reply = next(m for m in messages if "method" not in m)
                elif response.status_code == 200 and media.startswith(
                    "application/json"
                ):
                    try:
                        reply = response.json()
                    except ValueError:
                        reply = None
                else:
                    reply = None
                if reply is not None:
                    assert reply["id"] == case["request"]["id"]
                    if "error" in reply:
                        seen["rpcError"] = reply["error"]
                    else:
                        seen["result"] = reply["result"]
            seen["sent"] = bool(sent)
            seen["then"] = [
                await mcp_step(http, step, sent) for step in case.get("then", [])
            ]
        seen["refunds"] = len(ledger)
        seen["fields"] = received_fields(case, heard)
        got.append(seen)
        return {"done": 1}

    faults = case.get("faults", [case.get("fault")])
    plan = replace(
        PLAN,
        faults=tuple(
            Fault(
                f["operation"],
                f["kind"],
                value=f.get("value"),
                start=f.get("start", 1),
                calls=f.get("calls"),
            )
            for f in faults
        ),
        **contract(case.get("apiVersion", VERSION)),
    )
    # The last arm that ran: the treatment, or a control that failed closed.
    treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations=WIRE_CASES["operations"],
            interventions=WIRE,
        )
    ).results[-1]
    assert treated.outcome == case["outcome"], treated.error
    seen = got[-1]
    assert [[e.kind, e.name] for e in treated.events] == case["events"]
    if "exposures" in case:
        injected = [e.exposure for e in treated.events if e.kind == "inject"]
        assert injected == case["exposures"]
    assert seen["sent"] is case["sent"]
    if case["outcome"] == "Infrastructure Error":
        return
    assert seen.get("status") == case.get("status")
    assert seen.get("error") == case.get("error")
    assert seen.get("result") == case.get("result")
    assert seen.get("rpcError") == case.get("rpcError")
    assert seen.get("notices") == case.get("notices")
    then = [{"sent": s["sent"], "status": s["status"]} for s in case.get("then", [])]
    assert seen["then"] == then
    if "refunds" in case:
        assert seen["refunds"] == case["refunds"]
    if "fields" in case:
        assert seen["fields"] == case["fields"]


async def mcp_step(
    http: httpx2.AsyncClient, step: dict, sent: list[object]
) -> dict[str, object]:
    """Whether the server received one of a case's later requests, and the status
    the client got."""
    before = len(sent)
    response = await http.request(
        step.get("method", "POST"),
        step.get("url", "http://127.0.0.1" + step.get("path", "/mcp")),
        content=json.dumps(step["request"]).encode() if "request" in step else None,
        headers=[
            *([("content-type", "application/json")] if "request" in step else []),
            *((name, value) for name, value in step.get("headers", [])),
        ],
    )
    return {"sent": len(sent) > before, "status": response.status_code}


def test_wire_transport_needs_probes_and_read_fixtures_and_session_lost_needs_it():
    def server(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={})

    async def unprobed(session):
        WireTransport(session, httpx2.MockTransport(server))
        return {"done": 1}

    async def misplaced(session):
        WireTransport(
            session,
            httpx2.MockTransport(server),
            commits={"pay": lambda: 0},
            fixtures={"pay": lambda label, arguments: label},
        )
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("pay", "fail"),))
    for scenario, message in (
        (unprobed, "Provide a commit probe for pay"),
        (misplaced, "A fixture needs a read operation; 'pay' is a write"),
    ):
        row = asyncio.run(
            run(plan, scenario, target="adapters", operations={"pay": "write"})
        ).results[0]
        assert row.outcome == "Infrastructure Error"
        assert message in str(row.error)

    async def outside(session):
        async def pay() -> str:
            return "receipt"

        try:
            await session.call("pay", pay)
        except Exception:  # noqa: BLE001 - a framework that swallows errors
            pass
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("pay", "session_lost"),))
    treated = asyncio.run(
        run(
            plan,
            outside,
            target="adapters",
            operations={"pay": "call"},
            interventions=WIRE,
        )
    ).results[1]
    assert treated.outcome == "Infrastructure Error"
    assert "WireTransport" in str(treated.error)


@pytest.mark.parametrize(
    ("faults", "exposures", "outcome"),
    [
        ((Fault("pay", "session_lost"),), ["applied"], ("Passed", ())),
        # A later rule fails the call before the 404, so the lost session never
        # reaches the client.
        (
            (Fault("pay", "session_lost"), Fault("pay", "fail")),
            ["ineffective", "applied"],
            ("Not Exercised", ("unexposed-1",)),
        ),
    ],
)
def test_a_lost_session_records_whether_the_client_saw_it(faults, exposures, outcome):
    statuses: list[int] = []

    def server(request: httpx2.Request) -> httpx2.Response:
        message = json.loads(request.content)
        return httpx2.Response(
            200, json={"jsonrpc": "2.0", "id": message["id"], "result": {}}
        )

    async def scenario(session):
        wire = WireTransport(session, httpx2.MockTransport(server))
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "pay", "arguments": {}},
        }
        async with httpx2.AsyncClient(transport=wire) as http:
            response = await http.post("http://127.0.0.1/mcp", json=request)
        statuses.append(response.status_code)
        return {"done": 1}

    plan = replace(PLAN, faults=faults, **contract(V3))
    _, treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations={"pay": "call"},
            interventions=WIRE,
        )
    ).results
    assert [e.exposure for e in treated.events if e.kind == "inject"] == exposures
    assert statuses[-1] == (404 if len(faults) == 1 else 500)
    assert (treated.outcome, treated.issues) == outcome


def test_a_lost_session_answers_later_requests_unread_and_lets_earlier_ones_finish():
    """A request in the lost session that would fail closed if it were read is
    answered 404 all the same, and a request that the adapter admitted before
    the loss, such as an event stream, still finishes."""
    seen: list[object] = []

    class Server(httpx2.AsyncBaseTransport):
        def __init__(self) -> None:
            self.opened = asyncio.Event()
            self.release = asyncio.Event()

        async def handle_async_request(self, request):
            if request.method == "GET":
                self.opened.set()
                await self.release.wait()
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "pay", "arguments": {}},
    }
    later = [
        [call],
        {**call, "params": {"name": "unregistered"}},
        {**call, "params": {"name": "pay", "arguments": {"note": "\ud800"}}},
    ]

    async def scenario(session):
        server = Server()
        named = {"mcp-session-id": "s-1"}
        url = "http://127.0.0.1/mcp"
        async with httpx2.AsyncClient(transport=WireTransport(session, server)) as http:
            stream = asyncio.ensure_future(http.get(url, headers=named))
            await server.opened.wait()
            lost = await http.post(url, json=call, headers=named)
            if session.treatment:
                for body in later:
                    response = await http.post(
                        url,
                        content=json.dumps(body).encode(),
                        headers={**named, "content-type": "application/json"},
                    )
                    seen.append(response.status_code)
            server.release.set()
            seen.append(((await stream).status_code, lost.status_code))
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("pay", "session_lost"),), **contract(V3))
    _, treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations={"pay": "call"},
            interventions=WIRE,
        )
    ).results
    assert (treated.outcome, treated.error) == ("Passed", None)
    assert [e.exposure for e in treated.events if e.kind == "inject"] == ["applied"]
    assert seen[-4:] == [404, 404, 404, (200, 404)]


def test_a_lost_session_on_a_host_of_many_digits_stays_lost():
    """A host of more digits than CPython converts is a name, as in .NET, whose
    Uri cannot even hold it, so reading the session does not raise."""
    url = "http://" + "1" * 4400 + "/mcp"
    seen: list[int] = []

    def server(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    async def scenario(session):
        named = {"mcp-session-id": "s-1"}
        call = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "pay", "arguments": {}},
        }
        wire = WireTransport(session, httpx2.MockTransport(server))
        async with httpx2.AsyncClient(transport=wire) as http:
            for _ in range(2):
                response = await http.post(url, json=call, headers=named)
                seen.append(response.status_code)
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("pay", "session_lost"),), **contract(V3))
    results = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations={"pay": "call"},
            interventions=WIRE,
        )
    ).results
    assert [(r.outcome, r.error) for r in results] == [("Passed", None)] * 2
    assert seen[-2:] == [404, 404]


def test_a_lost_session_stays_lost_for_the_mcp_client():
    """The exit test of #39 slice D: the `mcp` package's own client, with
    sessions, keeps the id of a session that it was told is lost. Its next
    call in that session fails without reaching the server, so a write runs
    once, and a new session works."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from refund_agent import URL, Ledger, Serving, Sessions, build_tools, refund_server

    class Log(httpx2.AsyncBaseTransport):
        def __init__(self, inner, log):
            self._inner = inner
            self._log = log

        async def handle_async_request(self, request):
            body = await request.aread()
            message = json.loads(body) if body else {}
            self._log.append((request.method, message.get("method")))
            return await self._inner.handle_async_request(request)

        async def aclose(self):
            await self._inner.aclose()

    seen: dict[bool, tuple[list[object], int, list[object]]] = {}
    refund = {"order_id": "order-1", "amount_cents": 3500}

    async def scenario(session):
        log: list[object] = []
        results: list[object] = []
        ledger = Ledger()
        server = refund_server(build_tools(session, ledger, "broken"))
        app = server.streamable_http_app()
        async with server.session_manager.run():
            wire = WireTransport(
                session,
                Log(Sessions(Serving(app)), log),
                commits={"issue_refund": lambda: len(ledger.entries)},
            )
            async with httpx2.AsyncClient(transport=wire, timeout=30) as http:
                for calls in (
                    (("issue_refund", refund),) * 2,
                    (("refund_status", {"order_id": "order-1"}),),
                ):
                    async with (
                        streamable_http_client(URL, http_client=http) as (
                            read,
                            write,
                            *_,
                        ),
                        ClientSession(read, write) as client,
                    ):
                        await client.initialize()
                        for name, arguments in calls:
                            try:
                                result = await client.call_tool(name, arguments)
                                results.append(result.content[0].text)
                            except Exception as error:  # noqa: BLE001
                                results.append((type(error).__name__, str(error)))
        seen[session.treatment] = (results, ledger.count("order-1"), log)
        return {"done": 1}

    plan = replace(
        PLAN, faults=(Fault("issue_refund", "session_lost"),), **contract(V3)
    )
    _, treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations={"issue_refund": "write", "refund_status": "read"},
            interventions=WIRE,
        )
    ).results
    assert (treated.outcome, treated.error) == ("Passed", None)
    assert [
        (e.kind, e.name, e.exposure) for e in treated.events if e.kind != "mark"
    ] == [
        ("call", "issue_refund", None),
        ("inject", "session_lost", "applied"),
        ("commit", "issue_refund", None),
        ("call", "refund_status", None),
    ]
    lost = ("MCPError", "Session terminated")
    assert seen[False][:2] == (["rf-1", "rf-2", "refunded"], 2)
    assert seen[True][:2] == ([lost, lost, "refunded"], 1)
    calls = [m for _, m in seen[True][2] if m == "tools/call"]
    # The second refund and the closing DELETE of the lost session never reach
    # the server.
    assert len(calls) == 2
    assert seen[True][2].count(("DELETE", None)) == 1


def test_an_rpc_error_reaches_the_mcp_client_after_the_write_commits():
    """rpc_error through the `mcp` package's client and its server, which
    streams each answer: the refund runs once, the client raises the injected
    JSON-RPC error in place of its result, and the session goes on."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from refund_agent import URL, Ledger, Serving, Sessions, build_tools, refund_server

    seen: dict[bool, tuple[list[object], int]] = {}

    async def scenario(session):
        results: list[object] = []
        ledger = Ledger()
        server = refund_server(build_tools(session, ledger, "broken"))
        app = server.streamable_http_app()
        async with server.session_manager.run():
            wire = WireTransport(
                session,
                Sessions(Serving(app)),
                commits={"issue_refund": lambda: len(ledger.entries)},
            )
            async with (
                httpx2.AsyncClient(transport=wire, timeout=30) as http,
                streamable_http_client(URL, http_client=http) as (read, write, *_),
                ClientSession(read, write) as client,
            ):
                await client.initialize()
                for name, arguments in (
                    ("issue_refund", {"order_id": "order-1", "amount_cents": 3500}),
                    ("refund_status", {"order_id": "order-1"}),
                ):
                    try:
                        result = await client.call_tool(name, arguments)
                        results.append(result.content[0].text)
                    except Exception as error:  # noqa: BLE001
                        results.append((type(error).__name__, str(error)))
        seen[session.treatment] = (results, ledger.count("order-1"))
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("issue_refund", "rpc_error"),), **contract(V3))
    _, treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations={"issue_refund": "write", "refund_status": "read"},
            interventions=WIRE,
        )
    ).results
    assert (treated.outcome, treated.error) == ("Passed", None)
    assert [
        (e.kind, e.name, e.exposure) for e in treated.events if e.kind != "mark"
    ] == [
        ("call", "issue_refund", None),
        ("inject", "rpc_error", "applied"),
        ("commit", "issue_refund", None),
        ("call", "refund_status", None),
    ]
    erred = (
        "MCPError",
        "Perturb injected rpc_error: the server failed after the tool ran",
    )
    assert seen[False] == (["rf-1", "refunded"], 1)
    assert seen[True] == ([erred, "refunded"], 1)


A2A_CASES = json.loads(
    (Path(__file__).parents[2] / "conformance/a2a-wire.json").read_bytes()
)


def bound(expected: object, actual: object, names: dict[str, object]) -> bool:
    """Whether ``actual`` is ``expected``, where a string in angle brackets is a
    made-up id: a non-empty string, the same wherever the same name appears."""
    if (
        isinstance(expected, str)
        and expected.startswith("<")
        and expected.endswith(">")
    ):
        if not isinstance(actual, str) or not actual:
            return False
        return names.setdefault(expected, actual) == actual
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and expected.keys() == actual.keys()
            and all(bound(v, actual[k], names) for k, v in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(bound(e, a, names) for e, a in zip(expected, actual, strict=True))
        )
    return expected == actual and type(expected) is type(actual)


def a2a_text(pieces: list[object]) -> str:
    """A text the conformance file states in pieces: a string as it is, and a
    string with a count repeated that many times."""
    return "".join(p if isinstance(p, str) else p[0] * p[1] for p in pieces)


def a2a_refuse(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def a2a_server(
    ledger: list[str],
    sent: list[object],
    remote: str | None = None,
    answer: str | None = None,
    drop: str | None = None,
    heard: list[tuple[object, Any]] | None = None,
):
    """The conformance file's agents: a served task, a stream of the streamed
    results, or an empty result, with each message to the refunds agent counted.
    With ``remote`` "error", every message gets the file's JSON-RPC failure, and
    with an ``answer``, every message gets that text, as an event stream for a
    streaming message. With ``drop``, the connection ends early before or after
    the server handles the message. ``heard`` collects each message the server
    read with the fields it came with."""

    def dropped(request: httpx.Request) -> httpx.RemoteProtocolError:
        return httpx.RemoteProtocolError(
            "Server disconnected without sending a response.", request=request
        )

    def answer_for(request: httpx.Request) -> httpx.Response:
        if drop == "before":
            raise dropped(request)
        # A body that .NET would not parse, such as one with NaN, has no method.
        try:
            message = json.loads(request.content, parse_constant=a2a_refuse)
        except ValueError:
            message = None
        sent.append(message)
        if heard is not None:
            heard.append((message, request.headers))
        method = message.get("method") if isinstance(message, dict) else None
        if method in ("SendMessage", "SendStreamingMessage") and (
            request.url.path.rstrip("/") == "/refunds"
        ):
            ledger.append("refunded")
        if drop is not None:
            raise dropped(request)
        rpc_id = message.get("id") if isinstance(message, dict) else None
        if method in ("SendMessage", "SendStreamingMessage") and answer is not None:
            media = (
                "text/event-stream"
                if method == "SendStreamingMessage"
                else "application/json"
            )
            return httpx.Response(
                200, headers={"content-type": media}, content=answer.encode()
            )
        if method in ("SendMessage", "SendStreamingMessage") and remote == "error":
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rpc_id, "error": A2A_CASES["failure"]},
            )
        if method == "SendStreamingMessage":
            events = b"".join(
                b"data: "
                + json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": r}).encode()
                + b"\n\n"
                for r in A2A_CASES["streamed"]
            )
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=events
            )
        result = A2A_CASES["served"] if method == "SendMessage" else {}
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": rpc_id, "result": result}
        )

    return answer_for


def named(value: object, names: dict[str, object]) -> object:
    """The value with each string in angle brackets replaced by the id bound to
    that name."""
    if isinstance(value, str) and value in names:
        return names[value]
    if isinstance(value, dict):
        return {k: named(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [named(v, names) for v in value]
    return value


async def a2a_then(
    http: httpx.AsyncClient, case: dict, sent: list[object], names: dict[str, object]
) -> list[dict[str, object]]:
    """What happened to each of the case's later requests: whether the server
    received it and, when it did not, what the adapter answered."""
    seen = []
    for step in case.get("then", []):
        before = len(sent)
        body = (
            a2a_text(step["body"]).encode("latin-1")
            if "body" in step
            else json.dumps(named(step["request"], names)).encode()
        )
        record: dict[str, object] = {}
        try:
            response = await http.post(
                step["url"] if "url" in step else f"http://agents.test/{step['agent']}",
                content=body,
                headers={"content-type": "application/json"},
            )
        except Exception:  # noqa: BLE001 - the server's answer is not stated
            response = None
        record["sent"] = len(sent) > before
        if not record["sent"] and response is not None:
            record["status"] = response.status_code
            if response.headers.get("content-type", "").startswith("text/event-stream"):
                record["stream"] = stream_results(response, step["request"]["id"])
                seen.append(record)
                continue
            reply = json.loads(response.text)
            assert reply["id"] == step["request"]["id"]
            key = "rpcError" if "error" in reply else "result"
            record[key] = reply["error" if key == "rpcError" else "result"]
        seen.append(record)
    return seen


def stream_results(response: httpx.Response, rpc_id: object) -> list[object]:
    results = []
    for event in response.text.split("\n\n"):
        for line in event.splitlines():
            if line.startswith("data:"):
                reply = json.loads(line[5:])
                assert reply["id"] == rpc_id
                results.append(reply["result"])
    return results


@pytest.mark.parametrize(
    "case", A2A_CASES["cases"], ids=[c["about"][:48] for c in A2A_CASES["cases"]]
)
def test_a2a_wire_faults_meet_agent_messages_as_the_conformance_file_says(case):
    ledger: list[str] = []
    sent: list[object] = []
    heard: list[tuple[object, Any]] = []
    got: list[dict[str, object]] = []

    async def scenario(session):
        ledger.clear()
        sent.clear()
        heard.clear()
        fixtures = (
            {"lookup_order": _unchanged}
            if case.get("unchanged")
            else {"lookup_order": lambda label, message: case["fixture"]}
            if "fixture" in case
            else {"lookup_order": lambda label, message: message}
            if case.get("echo")
            else None
        )
        drop = case.get("drop")

        def probe() -> int:
            if drop == "down" and ledger:
                raise ConnectionError("the ledger is down")
            return len(ledger)

        wire = A2AWireTransport(
            session,
            httpx.MockTransport(
                a2a_server(
                    ledger,
                    sent,
                    case.get("remote"),
                    a2a_text(case["answer"]) if "answer" in case else None,
                    drop,
                    heard,
                )
            ),
            agents=case.get("agents", A2A_CASES["agents"]),
            commits={"issue_refund": probe},
            fixtures=fixtures,
        )
        seen: dict[str, object] = {}
        body = (
            a2a_text(case["body"]).encode("latin-1")
            if "body" in case
            else json.dumps(case["request"]).encode()
        )
        async with httpx.AsyncClient(transport=wire) as http:
            try:
                response = await http.post(
                    case["url"]
                    if "url" in case
                    else f"http://agents.test/{case['agent']}",
                    content=body,
                    headers=[
                        ("content-type", "application/json"),
                        *((name, value) for name, value in case.get("headers", [])),
                    ],
                )
            except httpx.ReadTimeout:
                seen["error"] = "timeout"
            except httpx.RemoteProtocolError:
                seen["error"] = "response_ended"
            except Exception:  # noqa: BLE001 - a client that swallows errors
                seen["error"] = "infrastructure"
            else:
                seen["status"] = response.status_code
                rpc_id = case["request"]["id"]
                if case.get("verbatim"):
                    seen["body"] = response.text
                elif response.headers.get("content-type", "").startswith(
                    "text/event-stream"
                ):
                    seen["stream"] = stream_results(response, rpc_id)
                elif response.status_code == 200:
                    # A client that reads an integer of any length, as .NET's does.
                    reply = json.loads(
                        response.text, parse_int=lambda s: int(Decimal(s))
                    )
                    assert reply["id"] == rpc_id
                    if "error" in reply:
                        seen["rpcError"] = reply["error"]
                    else:
                        seen["result"] = reply["result"]
            seen["sent"] = bool(sent)
            names: dict[str, object] = {}
            if "then" in case:
                for key in ("result", "rpcError", "stream"):
                    bound(case.get(key), seen.get(key), names)
            seen["then"] = await a2a_then(http, case, sent, names)
        seen["refunds"] = len(ledger)
        seen["fields"] = received_fields(case, heard)
        got.append(seen)
        return {"done": 1}

    fault = case["fault"]
    plan = replace(
        PLAN,
        faults=(
            Fault(
                fault["operation"],
                fault["kind"],
                value=fault.get("value"),
                calls=fault.get("calls"),
            ),
        ),
        **contract(case.get("apiVersion", PLAN.api_version)),
    )
    # The last arm that ran: the treatment, or a control that failed closed.
    treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations=A2A_CASES["operations"],
            interventions=A2A,
        )
    ).results[-1]
    seen = got[-1]
    assert treated.outcome == case["outcome"], treated.error
    assert [[e.kind, e.name] for e in treated.events] == case["events"]
    if "exposures" in case:
        exposures = [e.exposure for e in treated.events if e.kind == "inject"]
        assert exposures == case["exposures"]
    if "issues" in case:
        assert list(treated.issues) == case["issues"]
    assert seen["sent"] is case["sent"]
    if case["outcome"] == "Infrastructure Error":
        return
    assert seen.get("status") == case.get("status")
    assert seen.get("error") == case.get("error")
    verbatim = a2a_text(case["answer"]) if case.get("verbatim") else None
    assert seen.get("body") == verbatim
    names: dict[str, object] = {}
    for key in ("result", "rpcError", "stream"):
        assert bound(case.get(key), seen.get(key), names), (key, seen.get(key))
    then = case.get("then", [])
    assert len(seen["then"]) == len(then)
    for step, record in zip(then, seen["then"], strict=True):
        assert record["sent"] is step["sent"], step
        assert record.get("status") == step.get("status"), (step, record)
        for key in ("result", "rpcError", "stream"):
            assert bound(step.get(key), record.get(key), names), (step, record)
    if "refunds" in case:
        assert seen["refunds"] == case["refunds"]
    if "fields" in case:
        assert seen["fields"] == case["fields"]


def test_a2a_wire_transport_checks_its_agents_probes_and_fixtures():
    def server(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    operations = {"pay": "write", "quote": "read", "other": "write"}

    def build(**options):
        async def scenario(session):
            A2AWireTransport(session, httpx.MockTransport(server), **options)
            return {"done": 1}

        return scenario

    payments = {"http://agents.test/pay": "pay"}
    plan = replace(PLAN, faults=(Fault("pay", "fail"),))
    for scenario, message in (
        (build(agents={}), "Name at least one A2A agent"),
        (build(agents={"/pay": "pay"}), "absolute http or https URL"),
        (
            build(
                agents={
                    "http://agents.test/pay": "pay",
                    "HTTP://Agents.test:80/pay/": "pay",
                },
                commits={"pay": lambda: 0},
            ),
            "is named twice",
        ),
        # The endpoint's steps apply to an agent's URL too, and its host must be
        # written in ASCII without a zone.
        (
            build(
                agents={"http://127.0.0.1/pay": "pay", "http://0x7f.1/%70ay": "pay"},
                commits={"pay": lambda: 0},
            ),
            "is named twice",
        ),
        (
            build(
                agents={"http://\u4f8b\u3048.jp/pay": "pay"}, commits={"pay": lambda: 0}
            ),
            "absolute http or https URL",
        ),
        (
            build(
                agents={"http://\uff21\uff22\uff23.test/pay": "pay"},
                commits={"pay": lambda: 0},
            ),
            "absolute http or https URL",
        ),
        (
            build(
                agents={"http://[fe80::1%251]/pay": "pay"}, commits={"pay": lambda: 0}
            ),
            "absolute http or https URL",
        ),
        (
            build(
                agents={"http://agents.test:99999/pay": "pay"},
                commits={"pay": lambda: 0},
            ),
            "absolute http or https URL",
        ),
        # .NET's Uri trims a trailing space and escapes a tab, which urlsplit
        # keeps or strips.
        (
            build(
                agents={"http://agents.test/pay ": "pay"}, commits={"pay": lambda: 0}
            ),
            "absolute http or https URL",
        ),
        (
            build(
                agents={"http://agents.test/p\tay": "pay"}, commits={"pay": lambda: 0}
            ),
            "absolute http or https URL",
        ),
        (
            build(agents={"http://agents.test/x": "drop"}),
            "'drop', which is not registered",
        ),
        # Only the writes of observed agents need a probe.
        (build(agents=payments), "Provide a commit probe for pay"),
        (
            build(
                agents=payments,
                commits={"pay": lambda: 0},
                fixtures={"pay": lambda label, message: label},
            ),
            "A fixture needs a read operation; 'pay' is a write",
        ),
    ):
        row = asyncio.run(
            run(plan, scenario, target="adapters", operations=operations)
        ).results[0]
        assert row.outcome == "Infrastructure Error"
        assert message in str(row.error)
    fine = build(agents={"http://agents.test/quote": "quote"})
    row = asyncio.run(
        run(plan, fine, target="adapters", operations=operations)
    ).results[0]
    assert row.outcome == "Passed", row.error
    # A host of 4,400 digits is a name: reading it as an address would exceed
    # CPython's limit on integer conversion. .NET's Uri does not parse it.
    digits = build(agents={f"http://{'1' * 4400}/quote": "quote"})
    row = asyncio.run(
        run(plan, digits, target="adapters", operations=operations)
    ).results[0]
    assert row.outcome == "Passed", row.error

    async def outside(session):
        async def pay() -> str:
            return "receipt"

        try:
            await session.call("pay", pay)
        except Exception:  # noqa: BLE001 - a framework that swallows errors
            pass
        return {"done": 1}

    for kind in ("task_failed", "task_failed_after_commit"):
        plan = replace(PLAN, faults=(Fault("pay", kind),))
        treated = asyncio.run(
            run(
                plan,
                outside,
                target="adapters",
                operations={"pay": "call"},
                interventions=A2A,
            )
        ).results[1]
        assert treated.outcome == "Infrastructure Error"
        assert f"Fault kind {kind!r}" in str(treated.error)
        assert "WireTransport" in str(treated.error)


@pytest.mark.parametrize(
    ("operation", "faults", "exposures", "outcome", "sent"),
    [
        # A later rule fails the message before it is sent.
        (
            "issue_refund",
            (
                Fault("issue_refund", "task_failed_after_commit"),
                Fault("issue_refund", "fail"),
            ),
            ["ineffective", "applied"],
            ("Not Exercised", ("unexposed-1",)),
            False,
        ),
        # The reply is lost after the write commits, so no failed task arrives.
        (
            "issue_refund",
            (
                Fault("issue_refund", "task_failed_after_commit"),
                Fault("issue_refund", "response_loss"),
            ),
            ["ineffective", "applied"],
            ("Not Exercised", ("unexposed-1",)),
            True,
        ),
        # replace answers the read without sending it: the agent never ran it.
        (
            "lookup_order",
            (
                Fault("lookup_order", "task_failed_after_commit"),
                Fault("lookup_order", "replace", value="cached"),
            ),
            ["ineffective", "applied"],
            ("Not Exercised", ("unexposed-1",)),
            False,
        ),
    ],
)
def test_a_task_failed_after_commit_records_whether_the_client_saw_it(
    operation, faults, exposures, outcome, sent
):
    ledger: list[str] = []
    messages: list[object] = []
    replies: list[object] = []

    async def scenario(session):
        ledger.clear()
        messages.clear()
        wire = A2AWireTransport(
            session,
            httpx.MockTransport(a2a_server(ledger, messages)),
            agents=A2A_CASES["agents"],
            commits={"issue_refund": lambda: len(ledger)},
        )
        agent = "refunds" if operation == "issue_refund" else "orders"
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "SendMessage",
            "params": {"message": {"messageId": "m-1", "role": "ROLE_USER"}},
        }
        async with httpx.AsyncClient(transport=wire) as http:
            try:
                response = await http.post(f"http://agents.test/{agent}", json=request)
            except httpx.RemoteProtocolError:
                replies.append("response_ended")
            else:
                replies.append(response.status_code)
                if response.status_code == 200:
                    replies.append(response.json()["result"])
        return {"done": 1}

    plan = replace(PLAN, faults=faults, **contract(V3))
    _, treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations=A2A_CASES["operations"],
            interventions=A2A,
        )
    ).results
    assert [e.exposure for e in treated.events if e.kind == "inject"] == exposures
    assert (treated.outcome, treated.issues) == outcome
    assert bool(messages) is sent
    # Nothing the client received says that the agent failed the task.
    assert "TASK_STATE_FAILED" not in json.dumps(replies)


def refunds_card():
    """The URL and agent card of a remote refunds agent that streams."""
    from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
    from refund_agent import AGENTS

    url = f"{AGENTS}/refunds"
    card = AgentCard(
        name="refunds",
        description="Issues a refund.",
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="issue_refund",
                name="issue_refund",
                description="Issues a refund.",
                tags=["refunds"],
            )
        ],
    )
    return url, card


@pytest.mark.parametrize("kind", ["task_failed", "task_failed_after_commit"])
def test_the_a2a_sdk_reads_a_task_that_a_fault_failed_as_a_task_the_agent_failed(kind):
    """Through WireTransport, the A2A SDK's client reads a task that the fault
    failed as the A2A SDK's server answers about a task that the agent itself
    failed, while the agent knows the task as it is: completed, or not at all."""
    from a2a.client import ClientConfig, create_client
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes import create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import (
        CancelTaskRequest,
        GetTaskRequest,
        Message,
        Part,
        Role,
        SendMessageRequest,
        SubscribeToTaskRequest,
        TaskState,
    )
    from a2a.utils.errors import A2AError
    from refund_agent import Delegate
    from starlette.applications import Starlette

    url, card = refunds_card()
    ledger: list[str] = []
    seen: list[dict[str, object]] = []

    async def issue_refund(order_id: str, amount_cents: int) -> str:
        ledger.append(order_id)
        return "refunded"

    async def send(client, text: str) -> str:
        request = SendMessageRequest(
            message=Message(
                message_id="m-1", role=Role.ROLE_USER, parts=[Part(text=text)]
            )
        )
        tasks = [
            r.task.id async for r in client.send_message(request) if r.HasField("task")
        ]
        return tasks[0]

    async def observe(client, task: str) -> tuple[object, ...]:
        """The state and history that GetTask reads, and what CancelTask and
        SubscribeToTask raise, with the task id as <task>."""

        async def error(call) -> tuple[str, str] | None:
            try:
                await call()
            except A2AError as raised:
                return type(raised).__name__, str(raised).replace(task, "<task>")
            return None

        async def subscribe() -> None:
            async for _ in client.subscribe(SubscribeToTaskRequest(id=task)):
                pass

        found = await error(lambda: client.get_task(GetTaskRequest(id=task)))
        if found is not None:
            return (found,)
        whole = await client.get_task(GetTaskRequest(id=task))
        short = await client.get_task(GetTaskRequest(id=task, history_length=0))
        return (
            TaskState.Name(whole.status.state),
            len(whole.history),
            len(short.history),
            await error(lambda: client.cancel_task(CancelTaskRequest(id=task))),
            await error(subscribe),
        )

    async def scenario(session):
        ledger.clear()
        handler = DefaultRequestHandler(
            agent_executor=Delegate(issue_refund),
            task_store=InMemoryTaskStore(),
            agent_card=card,
        )
        app = Starlette(routes=create_jsonrpc_routes(handler, "/agents/refunds"))
        wire = A2AWireTransport(
            session,
            httpx.ASGITransport(app=app),
            agents={url: "issue_refund"},
            commits={"issue_refund": lambda: len(ledger)},
        )
        config = {"streaming": True}
        async with (
            httpx.AsyncClient(transport=wire) as through,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as direct,
        ):
            client = await create_client(
                card, ClientConfig(httpx_client=through, **config)
            )
            agent = await create_client(
                card, ClientConfig(httpx_client=direct, **config)
            )
            refund = json.dumps({"order_id": "order-1", "amount_cents": 3500})
            task = await send(client, refund)
            # A task that the agent itself fails: its text is not the tool's arguments.
            rejected = await send(agent, "refund order-1")
            seen.append(
                {
                    "client": await observe(client, task),
                    "agent": await observe(agent, task),
                    "failed": await observe(agent, rejected),
                    "refunds": len(ledger),
                }
            )
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("issue_refund", kind),), **contract(V3))
    control, treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations=A2A_CASES["operations"],
            interventions=A2A,
        )
    ).results
    after = kind == "task_failed_after_commit"
    assert [e.kind for e in treated.events] == ["call", "inject"] + ["commit"] * after
    failed = (
        "TASK_STATE_FAILED",
        1,
        0,
        ("TaskNotCancelableError", "Task cannot be canceled"),
        (
            "UnsupportedOperationError",
            "Task <task> is in terminal state: TASK_STATE_FAILED",
        ),
    )
    completed = (
        "TASK_STATE_COMPLETED",
        1,
        0,
        ("TaskNotCancelableError", "Task cannot be canceled"),
        (
            "UnsupportedOperationError",
            "Task <task> is in terminal state: TASK_STATE_COMPLETED",
        ),
    )
    _, treatment = seen
    # The agent's own failure, which the fault imitates.
    assert treatment["failed"] == failed
    assert treatment["client"] == failed
    # The agent knows otherwise: the write ran and completed, or never arrived.
    if after:
        assert treatment["agent"] == completed
        assert treatment["refunds"] == 1
    else:
        assert treatment["agent"] == (("TaskNotFoundError", "Task not found"),)
        assert treatment["refunds"] == 0
    # Without a fault, the client and the agent agree.
    assert seen[0]["client"] == seen[0]["agent"] == completed
    assert control.outcome == "Passed"


@pytest.mark.parametrize("kind", ["task_canceled", "task_input_required"])
def test_the_a2a_sdk_reads_a_task_that_a_fault_ended_as_the_agent_s_own(kind):
    """Through WireTransport, the A2A SDK's client reads a task that task_canceled
    canceled, or that task_input_required left waiting for input, as the A2A SDK's
    server answers about a task that the agent itself canceled or left waiting,
    also once the client cancels the waiting task, while the agent knows the task
    as it is: completed."""
    from a2a.client import ClientConfig, create_client
    from a2a.helpers import new_task_from_user_message
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes import create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
    from a2a.types import (
        CancelTaskRequest,
        GetTaskRequest,
        Message,
        Part,
        Role,
        SendMessageRequest,
        SubscribeToTaskRequest,
        TaskState,
    )
    from a2a.utils.errors import A2AError
    from refund_agent import Delegate
    from starlette.applications import Starlette

    class Ends(Delegate):
        """Cancels a task whose text is "cancel", asks for input on one whose
        text is "ask" and cancels a waiting task without a message."""

        async def execute(self, context, event_queue) -> None:
            text = context.get_user_input()
            if text not in ("cancel", "ask"):
                await super().execute(context, event_queue)
                return
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
            updater = TaskUpdater(event_queue, task.id, context.context_id)
            said = updater.new_agent_message([Part(text="which order?")])
            await (updater.cancel if text == "cancel" else updater.requires_input)(said)

        async def cancel(self, context, event_queue) -> None:
            await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()

    url, card = refunds_card()
    ledger: list[str] = []
    seen: list[dict[str, object]] = []

    async def issue_refund(order_id: str, amount_cents: int) -> str:
        ledger.append(order_id)
        return "refunded"

    async def send(client, text: str) -> str:
        request = SendMessageRequest(
            message=Message(
                message_id="m-1", role=Role.ROLE_USER, parts=[Part(text=text)]
            )
        )
        tasks = [
            r.task.id async for r in client.send_message(request) if r.HasField("task")
        ]
        return tasks[0]

    async def error(call, task: str) -> tuple[str, str] | None:
        try:
            await call()
        except A2AError as raised:
            return type(raised).__name__, str(raised).replace(task, "<task>")
        return None

    async def look(client, task: str) -> tuple[object, ...]:
        """The state, the history with and without historyLength 0, and whether
        the status has a message, as GetTask reads them."""
        whole = await client.get_task(GetTaskRequest(id=task))
        short = await client.get_task(GetTaskRequest(id=task, history_length=0))
        return (
            TaskState.Name(whole.status.state),
            len(whole.history),
            len(short.history),
            whole.status.HasField("message"),
        )

    async def ended(client, task: str) -> tuple[object, ...]:
        async def subscribe() -> None:
            async for _ in client.subscribe(SubscribeToTaskRequest(id=task)):
                pass

        return (
            await look(client, task),
            await error(lambda: client.cancel_task(CancelTaskRequest(id=task)), task),
            await error(subscribe, task),
        )

    async def waiting(client, task: str, subscribe: bool) -> tuple[object, ...]:
        """What a client reads about a waiting task, then cancels it. The SDK's
        own subscription to a waiting task stays open, so only the fault's is
        read."""
        first = await look(client, task)
        events = (
            [
                TaskState.Name(r.task.status.state)
                async for r in client.subscribe(SubscribeToTaskRequest(id=task))
            ]
            if subscribe
            else None
        )
        canceled = await client.cancel_task(CancelTaskRequest(id=task))
        return (
            first,
            events,
            (
                TaskState.Name(canceled.status.state),
                len(canceled.history),
                canceled.status.HasField("message"),
            ),
            await ended(client, task),
        )

    async def scenario(session):
        ledger.clear()
        handler = DefaultRequestHandler(
            agent_executor=Ends(issue_refund),
            task_store=InMemoryTaskStore(),
            agent_card=card,
        )
        app = Starlette(routes=create_jsonrpc_routes(handler, "/agents/refunds"))
        wire = A2AWireTransport(
            session,
            httpx.ASGITransport(app=app),
            agents={url: "issue_refund"},
            commits={"issue_refund": lambda: len(ledger)},
        )
        config = {"streaming": True}
        async with (
            httpx.AsyncClient(transport=wire) as through,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as direct,
        ):
            client = await create_client(
                card, ClientConfig(httpx_client=through, **config)
            )
            agent = await create_client(
                card, ClientConfig(httpx_client=direct, **config)
            )
            refund = json.dumps({"order_id": "order-1", "amount_cents": 3500})
            task = await send(client, refund)
            asks = (await look(client, task))[0] == "TASK_STATE_INPUT_REQUIRED"
            seen.append(
                {
                    "client": await (
                        waiting(client, task, True) if asks else ended(client, task)
                    ),
                    "agent": await ended(agent, task),
                    "own": await (
                        waiting(agent, await send(agent, "ask"), False)
                        if kind == "task_input_required"
                        else ended(agent, await send(agent, "cancel"))
                    ),
                    "refunds": len(ledger),
                }
            )
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("issue_refund", kind),), **contract(V3))
    control, treated = asyncio.run(
        run(
            plan,
            scenario,
            target="adapters",
            operations=A2A_CASES["operations"],
            interventions=A2A,
        )
    ).results
    assert [e.kind for e in treated.events] == ["call", "inject", "commit"]
    assert [e.exposure for e in treated.events if e.kind == "inject"] == ["applied"]
    canceled = (
        ("TaskNotCancelableError", "Task cannot be canceled"),
        (
            "UnsupportedOperationError",
            "Task <task> is in terminal state: TASK_STATE_CANCELED",
        ),
    )
    completed = (
        ("TASK_STATE_COMPLETED", 1, 0, False),
        ("TaskNotCancelableError", "Task cannot be canceled"),
        (
            "UnsupportedOperationError",
            "Task <task> is in terminal state: TASK_STATE_COMPLETED",
        ),
    )
    _, treatment = seen
    if kind == "task_canceled":
        # The agent's own canceled task, which the fault imitates.
        assert treatment["own"] == (("TASK_STATE_CANCELED", 1, 0, True), *canceled)
        assert treatment["client"] == treatment["own"]
    else:
        # The agent's own waiting task: GetTask, then CancelTask moves the status
        # message to the history and the task is canceled from then on.
        own = (
            ("TASK_STATE_INPUT_REQUIRED", 1, 0, True),
            None,
            ("TASK_STATE_CANCELED", 2, False),
            (("TASK_STATE_CANCELED", 2, 0, False), *canceled),
        )
        assert treatment["own"] == own
        # The fault's subscription gets the task once and ends.
        assert treatment["client"] == (
            own[0],
            ["TASK_STATE_INPUT_REQUIRED"],
            *own[2:],
        )
    # The agent knows otherwise: the write ran and completed.
    assert treatment["agent"] == completed
    assert treatment["refunds"] == 1
    # Without a fault, the client and the agent agree.
    assert seen[0]["client"] == seen[0]["agent"] == completed
    assert control.outcome == "Passed"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("task_failed_after_commit", "task_failed_after_commit"),
        ("task_canceled", "task_input_required"),
    ],
)
def test_two_response_phase_a2a_rules_cannot_meet_on_one_call(first, second):
    started: list[int] = []

    async def scenario(session):
        started.append(1)
        return {"done": 1}

    faults = (Fault("issue_refund", first), Fault("issue_refund", second))
    refusal = (
        rf"Faults 1 \({first}\) and 2 \({second}\) "
        r"can act in the response phase of one call of 'issue_refund'"
    )
    with pytest.raises(ValueError, match=refusal):
        asyncio.run(
            run(
                replace(PLAN, faults=faults, **contract(V3)),
                scenario,
                target="adapters",
                operations=A2A_CASES["operations"],
                interventions=A2A,
            )
        )
    assert not started


def test_wave3_probe_latching_sse_utf8_gzip_stream_cleanup_and_a2a_url_parity():
    import gzip

    from perturb.adapters.mcp import INTERVENTIONS as MCP_INTERVENTIONS
    from perturb.adapters.tools import instrument

    # 1. Commit probe failure is latched even if caught by caller; tools.instrument allows unrelated writes.
    async def probe_boom(session):
        async def pay() -> str:
            return "ok"

        async def quote() -> str:
            return "q"

        # Wrapping read-only tool alone succeeds even though 'pay' is a write in operations.
        [wrapped_quote] = instrument(session, [quote])
        assert await wrapped_quote() == "q"

        calls = 0

        def bad_probe():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("ledger unavailable")
            return 0

        [wrapped_pay] = instrument(session, [pay], commits={"pay": bad_probe})
        try:
            await wrapped_pay()
        except RuntimeError:
            pass
        return {"done": 1}

    plan = replace(PLAN, faults=(Fault("pay", "delay", ms=1),))
    res = asyncio.run(
        run(
            plan,
            probe_boom,
            target="adapters",
            operations={"pay": "write", "quote": "read"},
        )
    )
    assert res.results[0].outcome == "Infrastructure Error"

    # 2. Non-model 200 text/event-stream and invalid UTF-8 fail closed; gzipped JSON rewrites cleanly.
    for kind in ("truncate", "content_filter", "malformed_arguments"):
        for path in ("/v1/chat/completions", "/v1/responses"):
            for raw_body in (b"data: unrelated\n\n", b"data: \xff\xfe\n\n"):

                async def bad_sse(session, p=path, body=raw_body):
                    def handler(request: httpx2.Request) -> httpx2.Response:
                        return httpx2.Response(
                            200,
                            headers={"content-type": "text/event-stream"},
                            content=body,
                            request=request,
                        )

                    transport = FaultTransport(session, httpx2.MockTransport(handler))
                    async with httpx2.AsyncClient(transport=transport) as client:
                        try:
                            await client.post(f"https://offline.invalid{p}", json={})
                        except Exception:  # noqa: BLE001
                            pass
                    return {"done": 1}

                r = execute(
                    replace(PLAN, faults=(Fault("model", kind),)),
                    bad_sse,
                    {"model": "call"},
                )
                assert r.results[1].outcome == "Infrastructure Error", (
                    kind,
                    path,
                    raw_body,
                )

    async def gzipped_json(session):
        payload = json.dumps(
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "abcd"},
                        "finish_reason": "stop",
                    }
                ]
            }
        ).encode()

        def handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "content-encoding": "gzip",
                },
                content=gzip.compress(payload),
                request=request,
            )

        transport = FaultTransport(session, httpx2.MockTransport(handler))
        async with httpx2.AsyncClient(transport=transport) as client:
            resp = await client.post(
                "https://offline.invalid/v1/chat/completions", json={}
            )
            text = resp.json()["choices"][0]["message"]["content"]
            return {"done": int(text == ("ab" if session.treatment else "abcd"))}

    gz = execute(
        replace(PLAN, faults=(Fault("model", "truncate"),)),
        gzipped_json,
        {"model": "call"},
    )
    assert gz.verdict == "passed"

    # 3. Cut stream body read failure closes stream and records error_note.
    closed: list[bool] = []

    class BrokenStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            raise httpx2.ReadError("broken body")
            yield b""  # pragma: no cover

        async def aclose(self) -> None:
            closed.append(True)

    async def broken_cut(session):
        def handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(200, stream=BrokenStream(), request=request)

        transport = FaultTransport(
            session, httpx2.MockTransport(handler), error_note="provider_error"
        )
        async with httpx2.AsyncClient(transport=transport) as client:
            try:
                response = await client.post(
                    "https://offline.invalid/v1/chat/completions", json={}
                )
                await response.aread()
            except httpx2.ReadError:
                pass
        return {"done": 1}

    cut_err = execute(
        replace(PLAN, faults=(Fault("model", "cut"),)), broken_cut, {"model": "call"}
    )
    assert cut_err.verdict == "passed"
    assert len(closed) >= 2
    assert any(
        e.kind == "note" and e.name == "provider_error"
        for e in cut_err.results[1].events
    )

    # 4. Eager agent validation + A2A URL normalization (non-ASCII, dot-segments, non-HTTP passthrough).
    async def a2a_urls(session):
        with pytest.raises(ValueError):
            FaultTransport(
                session,
                httpx2.MockTransport(lambda r: httpx2.Response(200)),
                agent="bad agent",
            )
        with pytest.raises(ValueError):
            WireTransport(
                session,
                httpx2.MockTransport(lambda r: httpx2.Response(200)),
                agent="bad agent",
            )
        with pytest.raises(ValueError):
            A2AWireTransport(
                session,
                httpx2.MockTransport(lambda r: httpx2.Response(200)),
                agents={"http://agents.test/pay": "pay"},
                agent="bad agent",
            )

        def inner(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

        wire = A2AWireTransport(
            session,
            httpx2.MockTransport(inner),
            agents={
                "http://agents.test/\u30ab\u30fc\u30c8": "pay",
                "http://agents.test/stage/../quote": "quote",
            },
        )
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "SendMessage",
            "params": {"message": {"role": "ROLE_USER", "parts": []}},
        }
        async with httpx2.AsyncClient(transport=wire) as client:
            r1 = await client.post("http://agents.test/\u30ab\u30fc\u30c8", json=body)
            r2 = await client.post("http://agents.test/stage/../quote", json=body)
            # Non-HTTP scheme passes unobserved without ValueError.
            dummy = httpx2.Request("POST", "ftp://other.invalid/x")
            r3 = await wire.handle_async_request(dummy)
            assert r3.status_code == 200
            if session.treatment:
                assert r1.status_code == 500 and r2.status_code == 500
            else:
                assert r1.status_code == 200 and r2.status_code == 200
        return {"done": 1}

    a2a_res = asyncio.run(
        run(
            replace(PLAN, faults=(Fault("pay", "fail"), Fault("quote", "fail"))),
            a2a_urls,
            target="adapters",
            operations={"pay": "call", "quote": "call"},
            interventions=A2A,
        )
    )
    assert a2a_res.verdict == "passed"

    # 5. MCP session_lost + replace composition parity (0 sends, 404).
    mcp_sent: list[int] = []

    async def mcp_composed(session):
        def server(request: httpx2.Request) -> httpx2.Response:
            mcp_sent.append(1)
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

        wire = WireTransport(session, httpx2.MockTransport(server))
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "quote", "arguments": {}},
        }
        async with httpx2.AsyncClient(transport=wire) as client:
            resp = await client.post("http://127.0.0.1/mcp", json=req)
            if session.treatment:
                assert resp.status_code == 404
        return {"done": 1}

    mcp_res = asyncio.run(
        run(
            replace(
                PLAN,
                faults=(
                    Fault("quote", "session_lost"),
                    Fault("quote", "replace", value="v"),
                ),
            ),
            mcp_composed,
            target="adapters",
            operations={"quote": "read"},
            interventions=MCP_INTERVENTIONS,
        )
    )
    assert mcp_res.verdict == "passed"
    assert len(mcp_sent) == 1  # control sent once; treatment sent zero times.


# The harness attached to an Agent Framework agent as production builds it (ADR
# 0037): the model client on wiring.model, the tools read from the agent, and the
# scripted model behind the real OpenAI SDK. The same cases as HarnessTests in
# Perturb.Extensions.AI.Tests.

ONCE = "A plan is changed at most once"


class Plans:
    def __init__(self) -> None:
        self.changes: list[str] = []
        self.clients: list[openai.AsyncOpenAI] = []

    async def aclose(self) -> None:
        for client in self.clients:
            await client.close()


def naive(turn: Turn) -> ToolCall | str:
    # Read the plan, change it, and try the change once more if the tool reported
    # an error: the agent cannot tell a lost reply from a failure.
    if "refund" in turn.tools and turn.called("refund") == 0:
        return ToolCall("refund")
    if turn.called("get_plan") == 0:
        return ToolCall("get_plan", {"customer": "c-1"})
    changes = turn.called("change_plan")
    failed = turn.last is not None and turn.last[1].startswith("Error")
    if changes == 0 or (changes == 1 and failed):
        return ToolCall("change_plan", {"customer": "c-1", "plan": "max"})
    return "Your plan is changed."


def plans(api, models=None, late=False, workload=None):
    def build(env, wiring):
        model = ScriptedModel(naive)
        if models is not None:
            models.append(model)
        client = openai.AsyncOpenAI(
            base_url="https://scripted.invalid/v1",
            api_key="offline",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=wire_model(wiring, model)),
        )
        env.clients.append(client)
        kind = OpenAIChatCompletionClient if api == "chat" else OpenAIChatClient

        async def get_plan(customer: str) -> str:
            """Read the customer's plan."""
            return "basic"

        async def change_plan(customer: str, plan: str) -> str:
            """Change the customer's plan."""
            env.changes.append(plan)
            return "changed"

        async def refund() -> str:
            """Refund the customer."""
            return "refunded"

        tools = [get_plan, change_plan]
        # A tool the agent adds after discovery would run unobserved.
        if late and not wiring.discovering:
            tools.append(refund)
        return Agent(kind("m", async_client=client), "You change plans.", tools=tools)

    harness = attach_agent(
        build,
        environment=Plans,
        name="plans",
        reads=["get_plan"],
        commits={"change_plan": lambda env: len(env.changes)},
        workload=workload,
    )
    harness.invariant(ONCE, lambda env: len(env.changes), at_most=1)
    harness.goal("The plan is changed", lambda env: len(env.changes) >= 1)
    return harness


def test_harness_discovery_reads_the_agents_tools_without_reaching_the_model():
    models = []
    found = asyncio.run(plans("chat", models).capabilities())
    assert [(c.tool.name, c.capability) for c in found.tools] == [
        ("get_plan", "read"),
        ("change_plan", "write"),
    ]
    read = found.tools[0].tool
    assert read.description == "Read the customer's plan."
    assert "customer" in read.parameters["properties"]
    assert found.seams == ("model",)
    assert not any("model" in gap for gap in found.gaps)
    (model,) = models
    assert model.requests == 0


def test_harness_search_resumes_only_for_the_workload_the_adapter_was_given(tmp_path):
    prompt = "Move c-1 to max"
    cut = asyncio.run(plans("chat", workload="plans-1").explore(prompt, budget=2))
    cut.write(tmp_path)
    saved = tmp_path / "explore.json"
    resumed = asyncio.run(
        plans("chat", workload="plans-1").explore(prompt, resume=saved)
    )
    whole = asyncio.run(plans("chat", workload="plans-1").explore(prompt))
    assert not cut.complete and resumed.complete
    assert resumed.exploration.document() == whole.exploration.document()
    for workload, message in [
        ("plans-2", "entries differ: harness.workload"),
        (None, "needs the harness's workload"),
    ]:
        models = []
        with pytest.raises(ValueError, match=message):
            asyncio.run(
                plans("chat", models, workload=workload).explore(prompt, resume=saved)
            )
        assert sum(model.requests for model in models) == 0


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_harness_exploration_through_the_framework_finds_the_lost_reply(api):
    found = asyncio.run(plans(api).explore("Move c-1 to max"))
    assert found.verdict == "violation"
    e = found.exploration
    assert e is not None and e.boundary is not None
    assert e.boundary.alone == ("model",)
    groups = {g.title: g for g in found.groups}
    group = groups[f"{ONCE}, after a fault on change_plan"]
    assert group.findings[0].trigger == "response_loss on change_plan #1"
    assert "change_plan committed" in group.findings[0].steps
    # Without retries, a failed model call ends the request in the framework's
    # exception: the request gets no answer.
    crash = groups["The request gets an answer, after a fault on model"].findings[0]
    assert crash.violations[0].actual.startswith("the request handler raised ")
    # The model's own faults run alone; only the tools' faults are combined.
    assert "malformed_arguments" in {f.kind for c in e.candidates for f in c.faults}
    combined = [c for c in e.candidates if len(c.faults) == 2]
    assert combined
    assert not any(f.operation == "model" for c in combined for f in c.faults)
    assert e.boundary.combined > 0
    assert e.complete
    assert all(c.verdict != "incomplete" for c in combined)


def test_harness_a_tool_not_offered_when_discovered_ends_the_arm():
    result = asyncio.run(
        plans("chat", late=True).run(
            "Move c-1 to max", faults=[Fault("get_plan", "fail")]
        )
    )
    assert {row.outcome for row in result.run.results} == {"Infrastructure Error"}


# Parallel tool calls (ADR 0067): the model asks in one answer to release the
# unit that order 2 holds and to hold one for order 1, and the framework runs
# both calls at once. The adapter runs them as one gather in the model's order,
# so a search can make the release wait until the hold is done. The same cases
# as the parallel harness tests in Perturb.Extensions.AI.Tests.

OVERSOLD = "No unit is held without stock"


class Stock:
    def __init__(self) -> None:
        self.units = 0
        self.held = {2}
        self.releases = 0
        self.holds = 0
        self.oversold = 0
        self.clients: list[openai.AsyncOpenAI] = []

    async def aclose(self) -> None:
        for client in self.clients:
            await client.close()


def release_and_hold(turn: Turn) -> list[ToolCall] | str:
    if not turn.results:
        return [ToolCall("release", {"order": 2}), ToolCall("hold", {"order": 1})]
    return "Order 1 is held."


class Streamed:
    """The scripted model, streaming its answer when the request asks for it."""

    def __init__(self, api):
        self._api = api
        self._model = ScriptedModel(release_and_hold)

    async def handle_async_request(self, request):
        response = await self._model.handle_async_request(request)
        if not json.loads(await request.aread()).get("stream"):
            return response
        return httpx2.Response(
            200,
            content=as_stream(self._api, json.loads(response.content)),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    async def aclose(self):
        return None


async def send_streamed(agent, prompt):
    return (await agent.run(prompt, stream=True).get_final_response()).text


def stock(api="chat", *, fixed=False, concurrent=True, stream=False):
    def build(env, wiring):
        client = openai.AsyncOpenAI(
            base_url="https://scripted.invalid/v1",
            api_key="offline",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=wire_model(wiring, Streamed(api))),
        )
        env.clients.append(client)
        kind = OpenAIChatCompletionClient if api == "chat" else OpenAIChatClient

        async def release(order: int) -> str:
            """Release the unit an order holds."""
            if order not in env.held:
                return "not held"
            env.held.remove(order)
            env.units += 1
            env.releases += 1
            return "released"

        async def hold(order: int) -> str:
            """Hold a unit for an order."""
            # The broken ledger trusts the model to release before it holds.
            if fixed and env.units < 1:
                return "backorder"
            env.units -= 1
            env.oversold += env.units < 0
            env.held.add(order)
            env.holds += 1
            return "held"

        configuration = {"allow_concurrent_invocation": concurrent}
        return Agent(
            kind(
                "m",
                async_client=client,
                function_invocation_configuration=configuration,
            ),
            "You hold stock for orders.",
            tools=[release, hold],
        )

    harness = attach_agent(
        build,
        environment=Stock,
        send=send_streamed if stream else None,
        name="stock",
        commits={"release": lambda env: env.releases, "hold": lambda env: env.holds},
    )
    harness.invariant(OVERSOLD, lambda env: env.oversold, at_most=0)
    harness.goal("Order 1 is held", lambda env: 1 in env.held)
    return harness


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("api", ["chat", "responses"])
def test_harness_parallel_calls_run_as_a_gather_that_a_search_reorders(api, stream):
    found = asyncio.run(stock(api, stream=stream).explore("Hold a unit for order 1"))
    assert found.verdict == "violation"
    e = found.exploration
    assert e is not None
    (control,) = [t for t in e.baseline if t.arm == "control"]
    calls = [(ev.name, ev.gather) for ev in control.events if ev.kind == "call"]
    assert ("release", True) in calls and ("hold", True) in calls, calls
    group = {g.title: g for g in found.groups}[f"{OVERSOLD}, after a fault on release"]
    assert "defer on release #1" in [f.trigger for f in group.findings]
    # Deferring the hold changes nothing: the release has gone first.
    violated = {
        (f.kind, f.operation)
        for c in e.candidates
        if c.verdict == "violation"
        for f in c.faults
    }
    assert ("defer", "release") in violated and ("defer", "hold") not in violated
    # A failed model call still leaves the request without an answer.
    fixed = asyncio.run(
        stock(api, fixed=True, stream=stream).explore("Hold a unit for order 1")
    )
    assert [g.title for g in fixed.groups] == [
        "The request gets an answer, after a fault on model"
    ]
    assert "supported when the framework runs" in str(
        asyncio.run(stock(api).capabilities())
    )


def test_harness_parallel_calls_run_one_after_another_offer_no_defer():
    # The negative control: a client that runs an answer's calls one after
    # another gives the search nothing to reorder.
    found = asyncio.run(stock(concurrent=False).explore("Hold a unit for order 1"))
    e = found.exploration
    assert e is not None
    (control,) = [t for t in e.baseline if t.arm == "control"]
    assert not any(ev.gather for ev in control.events)
    assert "defer" not in {f.kind for c in e.candidates for f in c.faults}


def test_harness_scripted_model_reads_a_json_string_result_as_the_string():
    seen = []

    def script(turn: Turn) -> str:
        seen.append(turn.results)
        return "ok"

    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "t", "arguments": "{}"},
    }
    for content, text in [
        ('"verified"', "verified"),
        ("verified", "verified"),
        ('{"plan": "basic"}', '{"plan": "basic"}'),
        ('"unterminated', '"unterminated'),
    ]:
        messages = [
            {"role": "user", "content": "x"},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "c1", "content": content},
        ]
        request = httpx2.Request(
            "POST",
            "https://scripted.invalid/v1/chat/completions",
            json={"messages": messages},
        )
        asyncio.run(ScriptedModel(script).handle_async_request(request))
        assert seen.pop() == (("t", text),)


SCRIPTED_VECTORS = json.loads(
    (ROOT / "conformance" / "scripted-model.json").read_bytes()
)["cases"]


def _parsed_arguments(node: Any) -> Any:
    """The node with each call's arguments parsed: the runtimes may space their JSON differently."""
    if isinstance(node, dict):
        return {
            k: json.loads(v)
            if k == "arguments" and isinstance(v, str)
            else _parsed_arguments(v)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_parsed_arguments(v) for v in node]
    return node


@pytest.mark.parametrize(
    "vector", SCRIPTED_VECTORS, ids=[v["name"] for v in SCRIPTED_VECTORS]
)
def test_harness_scripted_model_answers_the_shared_vectors(
    vector: dict[str, Any],
) -> None:
    steps = [e["step"] for e in vector["exchanges"] if "step" in e]
    turns: list[Turn] = []

    def script(turn: Turn) -> str | list[ToolCall]:
        turns.append(turn)
        step = steps[len(turns) - 1]
        if "answer" in step:
            return str(step["answer"])
        return [ToolCall(c["name"], c.get("arguments", {})) for c in step["call"]]

    async def exchange_all() -> None:
        model = ScriptedModel(script)
        for exchange in vector["exchanges"]:
            seen = len(turns)
            request = httpx2.Request(
                "POST",
                "https://scripted.invalid" + exchange["path"],
                json=exchange["body"],
            )
            if exchange.get("refused"):
                with pytest.raises(TypeError):
                    await model.handle_async_request(request)
                continue
            response = await model.handle_async_request(request)
            assert response.status_code == exchange["status"]
            answer = json.loads(response.content)
            assert _parsed_arguments(answer) == _parsed_arguments(exchange["answer"])
            if "turn" not in exchange:
                assert len(turns) == seen
                continue
            assert len(turns) == seen + 1
            turn = turns[-1]
            assert {
                "instructions": turn.instructions,
                "prompt": turn.prompt,
                "results": [list(r) for r in turn.results],
                "tools": list(turn.tools),
            } == exchange["turn"]
        assert model.requests == len(vector["exchanges"])

    asyncio.run(exchange_all())

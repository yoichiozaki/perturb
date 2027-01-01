"""``FaultTransport`` under the real synchronous OpenAI and httpx clients (#90)."""

import asyncio
import json
import threading

import httpx
import httpx2
import openai
import pytest
from perturb import Check, Experiment, Fault, run
from perturb.adapters.scripted import ScriptedModel
from perturb.adapters.sync import scenario
from perturb.adapters.transport import INTERVENTIONS, FaultTransport
from perturb.model import V3

MESSAGES = [{"role": "user", "content": "hi"}]


def execute(kind, work, **fault):
    plan = Experiment(
        "sync-client",
        "adapters",
        "A model call finishes.",
        (Fault("model", kind, **fault),),
        (Check("min", "done", 1),),
        api_version=V3,
        sampling="scripted",
    )
    return asyncio.run(
        run(
            plan,
            scenario(work),
            target="adapters",
            operations={"model": "call"},
            interventions=INTERVENTIONS,
        )
    ).results


def sdk(transport, retries):
    return openai.OpenAI(
        api_key="test",
        base_url="https://offline.invalid/v1",
        max_retries=retries,
        http_client=httpx2.Client(transport=transport),
    )


@pytest.mark.parametrize("retries", [0, 2])
@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("timeout", openai.APITimeoutError),
        ("server_error", openai.InternalServerError),
        ("rate_limit", openai.RateLimitError),
        ("cut", openai.APIConnectionError),
    ],
)
def test_the_synchronous_sdk_raises_or_retries_each_fault(kind, error, retries):
    raised, threads = [], []

    def work(session):
        def answer(turn):
            threads.append(threading.get_ident() == here)
            return "done"

        here = threading.get_ident()
        with sdk(FaultTransport(session, ScriptedModel(answer)), retries) as client:
            try:
                reply = client.chat.completions.create(model="m", messages=MESSAGES)
            except openai.APIError as failure:
                raised.append(type(failure))
                return {"done": 0}
        assert reply.choices[0].message.content == "done"
        return {"done": 1}

    control, treated = execute(kind, work)
    assert control.outcome == "Passed"
    assert treated.outcome == ("Passed" if retries else "Failed"), treated.error
    assert raised == ([] if retries else [error])
    assert [e.exposure for e in treated.events if e.kind == "inject"] == ["applied"]
    assert threads and all(threads)


def test_the_synchronous_sdk_reads_a_rewritten_answer():
    texts = []

    def work(session):
        model = ScriptedModel(lambda turn: "one two three four")
        with sdk(FaultTransport(session, model), 0) as client:
            choice = client.chat.completions.create(
                model="m", messages=MESSAGES
            ).choices[0]
        texts.append((choice.finish_reason, choice.message.content))
        return {"done": 1}

    _, treated = execute("truncate", work)
    assert treated.outcome == "Passed", treated.error
    assert texts == [("stop", "one two three four"), ("length", "one two t")]


@pytest.mark.parametrize("whole", [True, False])
def test_a_synchronous_stream_is_cut_where_the_client_reads_it(whole):
    chunks = [
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": text}}],
        }
        for text in ("a", "b", "c", "d")
    ]
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    seen = []

    def work(session):
        inner = httpx2.MockTransport(
            lambda _: httpx2.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(body + "data: [DONE]\n\n").encode(),
            )
        )
        got = []
        with sdk(FaultTransport(session, inner), 0) as client:
            try:
                with client.chat.completions.create(
                    model="m", messages=MESSAGES, stream=True
                ) as stream:
                    for chunk in stream:
                        got.append(chunk.choices[0].delta.content)
                        if not whole:
                            break
            except (openai.APIConnectionError, httpx2.RemoteProtocolError):
                got.append("cut")
        seen.append(got)
        return {"done": 1}

    _, treated = execute("cut", work)
    assert seen[0] == (["a", "b", "c", "d"] if whole else ["a"])
    assert seen[1] == (["a", "b", "cut"] if whole else ["a"])
    assert [e.exposure for e in treated.events if e.kind == "inject"] == [
        "applied" if whole else "ineffective"
    ]
    assert treated.outcome == ("Passed" if whole else "Not Exercised")


@pytest.mark.parametrize(
    ("kind", "received", "sent"),
    [
        ("timeout", "ReadTimeout", 1),
        ("rate_limit", 429, 1),
        ("cut", "RemoteProtocolError", 2),
    ],
)
def test_a_plain_httpx_client_receives_each_fault_and_recovers(kind, received, sent):
    seen, requests = [], []

    def work(session):
        threads = []

        def answer(request):
            threads.append(threading.get_ident())
            return httpx.Response(200, json={"text": "done"})

        got = []
        transport = FaultTransport(session, httpx.MockTransport(answer))
        with httpx.Client(transport=transport) as client:
            for _ in range(2):
                try:
                    response = client.post("https://offline.invalid/model", json={})
                except httpx.TransportError as error:
                    got.append(type(error).__name__)
                else:
                    assert type(response) is httpx.Response
                    got.append(response.status_code)
        assert set(threads) == {threading.get_ident()}
        seen.append(got)
        requests.append(len(threads))
        return {"done": int(got[-1] == 200)}

    control, treated = execute(kind, work)
    assert (control.outcome, treated.outcome) == ("Passed", "Passed"), treated.error
    assert seen == [[200, 200], [received, 200]]
    # Only a cut sends the faulted request.
    assert requests == [2, sent]
    assert [e.exposure for e in treated.events if e.kind == "inject"] == ["applied"]

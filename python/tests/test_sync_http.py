"""``FaultTransport`` and ``ScriptedModel`` under a synchronous client (#90, ADR
0076): each exchange runs through its async twin too, and the records and answers
must be equal. The clients are a double of httpx; ``integrations/agents`` runs
the real ones."""

import asyncio
import contextvars
import json
import threading
from pathlib import Path

import http_double as http
import pytest
from contract import contract
from perturb import Check, Experiment, Fault, Tool, attach, run
from perturb.adapters.scripted import ScriptedModel, ToolCall
from perturb.adapters.sync import scenario
from perturb.adapters.sync import send as sync_send
from perturb.adapters.transport import (
    INTERVENTIONS,
    PROPOSAL_INTERVENTIONS,
    FaultTransport,
    ProposalSwap,
    wire_model,
)
from perturb.engine import Port
from perturb.evidence import Tape
from perturb.model import V3

ROOT = Path(__file__).resolve().parents[2]
CHAT = "/v1/chat/completions"
STREAM = "text/event-stream"
REWRITES = [
    (document["kind"], case)
    for document in (
        json.loads((ROOT / "conformance" / f"{name}.json").read_text("utf-8"))
        for name in (
            "truncate",
            "content-filter",
            "malformed-arguments",
            "unknown-tool",
            "wrong-type-arguments",
            "repeated-call",
            "refusal",
            "stream-error",
        )
    )
    for case in document["cases"]
]


def encode(media, body):
    if media != STREAM:
        return (body if isinstance(body, str) else json.dumps(body)).encode()
    return "".join(
        "".join(
            f"{field}: {value if isinstance(value, str) else json.dumps(value)}\n"
            for field, value in event.items()
        )
        + "\n"
        for event in body
    ).encode()


class Server:
    """An inner transport for both clients, which answers with ``answer`` and
    records the threads, requests and bodies it saw."""

    def __init__(self, answer):
        self.answer = answer
        self.threads = []
        self.requests = []
        self.bodies = []
        self.closed = 0

    def _handle(self, request):
        self.threads.append(threading.get_ident())
        self.requests.append(request.content)
        response = self.answer(request)
        self.bodies.append(response.stream)
        return response

    def handle_request(self, request):
        request.read()
        return self._handle(request)

    def close(self):
        self.closed += 1

    async def handle_async_request(self, request):
        await request.aread()
        return self._handle(request)

    async def aclose(self):
        self.closed += 1


def outcome(error):
    return f"{type(error).__name__}: {error}"


def sync_client(transport, requests, seen):
    """What a client that catches every ``Exception``, as an SDK does, receives."""
    for request in requests:
        try:
            response = transport.handle_request(request)
            seen.append((response.status_code, response.headers.multi_items()))
            seen.append(response.read())
        except Exception as error:  # noqa: BLE001
            seen.append(outcome(error))


async def async_client(transport, requests, seen):
    for request in requests:
        try:
            response = await transport.handle_async_request(request)
            seen.append((response.status_code, response.headers.multi_items()))
            seen.append(await response.aread())
        except Exception as error:  # noqa: BLE001
            seen.append(outcome(error))


def posts(path=CHAT, bodies=("{}",)):
    return [http.Request("POST", path, content=body.encode()) for body in bodies]


def plan(*faults, **options):
    return Experiment(
        "sync-http",
        "adapters",
        "A model call finishes.",
        faults,
        (Check("min", "done", 1),),
        **contract(options.pop("api_version", V3)),
        **options,
    )


def execute(experiment, work, interventions=INTERVENTIONS, **options):
    return asyncio.run(
        run(
            experiment,
            work,
            target="adapters",
            operations={"model": "call"},
            interventions=interventions,
            **options,
        )
    )


def both(experiment, answer, requests=posts, **options):
    """The async and the synchronous run of one definition: what each client
    received, what each server got and each record."""
    runs = []
    for blocking in (False, True):
        seen, servers = [], []

        def build(session, seen=seen, servers=servers):
            seen.append("treatment" if session.treatment else "control")
            servers.append(Server(answer))
            return FaultTransport(session, servers[-1], **options)

        async def asynchronous(session, seen=seen, build=build):
            await async_client(build(session), requests(), seen)
            return {"done": 1}

        def synchronous(session, seen=seen, build=build):
            sync_client(build(session), requests(), seen)
            return {"done": 1}

        work = scenario(synchronous) if blocking else asynchronous
        result = execute(experiment, work)
        runs.append(
            (
                seen,
                [server.requests for server in servers],
                [(r.outcome, r.issues, r.metrics, r.events) for r in result.results],
                [body.closed > 0 for server in servers for body in server.bodies],
            )
        )
    return runs


def ok(_):
    return http.Response(200, json={"choices": []})


@pytest.mark.parametrize(
    ("kind", "case"),
    REWRITES,
    ids=[f"{kind}-{case['name']}" for kind, case in REWRITES],
)
def test_each_rewrite_equals_the_async_one(kind, case):
    def answer(_):
        return http.Response(
            case.get("status", 200),
            headers={"content-type": case["type"]},
            content=encode(case["type"], case["body"]),
        )

    def requests():
        later = [encode("", step["request"]).decode() for step in case.get("then", [])]
        return posts(case["path"], ["{}", *later])

    expected, actual = both(plan(Fault("model", kind)), answer, requests)
    assert actual == expected
    (_, _, rows, _) = actual
    exposures = [e.exposure for e in rows[1][3] if e.kind == "inject"]
    if case["rewritten"] is None:
        assert rows[1][0] == "Infrastructure Error"
    else:
        assert exposures == [case["exposure"]]


@pytest.mark.parametrize("retry_after", [True, False])
@pytest.mark.parametrize(
    ("kind", "received"),
    [
        ("timeout", "ReadTimeout: Perturb injected a read timeout"),
        ("fail", 500),
        ("server_error", 500),
        ("rate_limit", 429),
        ("overloaded", 503),
        ("unauthorized", 401),
        ("forbidden", 403),
        ("prompt_filter", 400),
        (
            "cut",
            "RemoteProtocolError: Perturb cut the response body: "
            "the connection closed early",
        ),
    ],
)
def test_each_failure_equals_the_async_one(kind, received, retry_after):
    expected, actual = both(
        plan(Fault("model", kind)),
        ok,
        lambda: posts(bodies=["{}", "{}"]),
        retry_after=retry_after,
    )
    assert actual == expected
    seen, requests, rows, _ = actual
    treated = seen[seen.index("treatment") + 1 :]
    assert received in (treated[0][0], treated[0], treated[1])
    assert rows[1][0] == "Passed"
    assert [e.exposure for e in rows[1][3] if e.kind == "inject"] == ["applied"]
    # Only a cut sends the faulted request; the retry always goes out.
    assert [len(arm) for arm in requests] == [2, 2 if kind == "cut" else 1]


def test_a_delay_sends_the_real_request():
    expected, actual = both(plan(Fault("model", "delay", ms=1)), ok)
    assert actual == expected
    assert [len(arm) for arm in actual[1]] == [1, 1]


def test_real_errors_are_noted_and_injected_ones_are_not():
    def status(_):
        return http.Response(503, json={})

    def broken(_):
        raise http.RemoteProtocolError("refused")

    def torn(_):
        body = http.Body(b"{}", http.RemoteProtocolError("torn"))
        return http.Response(200, stream=body)

    for kind, answer in (
        ("rate_limit", status),
        ("rate_limit", broken),
        ("truncate", torn),
        ("cut", torn),
    ):
        expected, actual = both(
            plan(Fault("model", kind)), answer, error_note="provider_error"
        )
        assert actual == expected
        notes = [
            [e.name for e in events if e.kind == "note"]
            for _, _, _, events in actual[2]
        ]
        control = [] if answer is torn else ["provider_error"]
        treated = [] if kind == "rate_limit" else ["provider_error"]
        assert notes == [control, treated], (kind, answer)


@pytest.mark.parametrize("stream", [False, True])
def test_a_proposal_swap_reads_and_rewrites_as_the_async_one(stream):
    arguments = json.dumps({"subject": "a", "amount": 5})
    function = {"name": "pay", "arguments": arguments}
    call = {"index": 0, "id": "c", "type": "function", "function": function}
    part = {"role": "assistant", "content": None, "tool_calls": [call]}
    choice = {"index": 0, "finish_reason": "tool_calls"}
    media = STREAM if stream else http.JSON
    body = (
        [{"data": {"choices": [{**choice, "delta": part}]}}, {"data": "[DONE]"}]
        if stream
        else {"choices": [{**choice, "message": part}]}
    )
    experiment = plan(
        Fault("model", "swap_subject", invocation=1), api_version="perturb.dev/v1"
    )
    seen = {}

    def build(session, facts):
        class Recorder(Tape):
            def add(self, fact):
                facts.append((fact.role, fact.subject))

        proposal = ProposalSwap(
            Recorder(session),
            function="pay",
            subject_field="subject",
            amount_field="amount",
            requested="a",
            substitute="b",
            amount=5,
        )
        server = Server(
            lambda _: http.Response(
                200, headers={"content-type": media}, content=encode(media, body)
            )
        )
        return FaultTransport(session, server, proposal=proposal)

    def requests():
        return posts(bodies=[json.dumps({"stream": stream})])

    async def asynchronous(session):
        facts, got = seen.setdefault("async", ([], []))
        await async_client(build(session, facts), requests(), got)
        return {"done": 1}

    def synchronous(session):
        facts, got = seen.setdefault("sync", ([], []))
        sync_client(build(session, facts), requests(), got)
        return {"done": 1}

    for work in (asynchronous, scenario(synchronous)):
        result = execute(experiment, work, PROPOSAL_INTERVENTIONS)
        assert [(row.outcome, row.error) for row in result.results] == [
            ("Passed", None),
            ("Passed", None),
        ]
    assert seen["sync"] == seen["async"]
    facts, received = seen["sync"]
    assert facts == [("selected", 0), ("before", 1), ("after", 2)]
    assert b'\\"b\\"' in received[-1] and b'\\"b\\"' not in received[1]


@pytest.mark.parametrize(
    ("reading", "body", "exposure"),
    [
        ("read", b"0123", "applied"),
        ("close", b"0123", "ineffective"),
        ("first", b"0123", "ineffective"),
        ("close", b"", "ineffective"),
        ("leave", b"0123", "unknown"),
    ],
)
def test_a_cut_is_applied_only_when_the_client_reads_up_to_it(reading, body, exposure):
    left = []

    def work(session):
        server = Server(lambda _: http.Response(200, content=body))
        response = FaultTransport(session, server).handle_request(*posts())
        if not session.treatment:
            return {"done": 1}
        assert server.bodies[0].closed == 1
        chunks = iter(response.stream)
        if reading == "read":
            assert next(chunks) == b"01"
            with pytest.raises(http.RemoteProtocolError):
                next(chunks)
            response.close()
        elif reading == "first":
            assert next(chunks) == b"01"
            response.close()
        elif reading == "close":
            response.close()
        else:
            left.append(response)
        return {"done": 1}

    treated = execute(plan(Fault("model", "cut")), scenario(work)).results[1]
    assert [e.exposure for e in treated.events if e.kind == "inject"] == [exposure]
    for response in left:
        # The arm and its loop are gone: the body still fails as cut, and the
        # late report is dropped.
        with pytest.raises(http.RemoteProtocolError):
            response.read()
        response.close()


@pytest.mark.parametrize("read", [True, False])
def test_a_cut_reports_on_the_loop_not_in_the_worker(read, monkeypatch):
    reports, workers = [], []
    expose = Port.try_expose

    def recorded(self, *report):
        reports.append(threading.get_ident())
        return expose(self, *report)

    monkeypatch.setattr(Port, "try_expose", recorded)

    def work(session):
        workers.append(threading.get_ident())
        response = FaultTransport(session, Server(ok)).handle_request(*posts())
        if session.treatment and read:
            with pytest.raises(http.RemoteProtocolError):
                response.read()
        response.close()
        return {"done": 1}

    execute(plan(Fault("model", "cut")), scenario(work))
    assert set(reports) == {threading.get_ident()}
    assert threading.get_ident() not in workers


def test_a_cut_closed_on_the_loop_or_while_the_arm_stops_does_not_raise():
    stopping = threading.Event()
    exposures = []
    for stop in (False, True):

        async def work(session, stop=stop):
            transport = FaultTransport(session, Server(ok))
            response = await asyncio.to_thread(transport.handle_request, *posts())
            if session.treatment and stop:
                stopping.set()
                await asyncio.to_thread(response.close)
            else:
                response.close()
            return {"done": 1}

        result = execute(plan(Fault("model", "cut")), work, stop=stopping.is_set)
        treated = result.results[1]
        exposures += [
            (treated.outcome, e.exposure) for e in treated.events if e.kind == "inject"
        ]
    assert exposures == [("Not Exercised", "ineffective"), ("Aborted", "unknown")]


def test_the_io_and_its_context_stay_in_the_calling_thread():
    marker = contextvars.ContextVar("marker", default=None)
    seen = []

    def work(session):
        marker.set("worker")

        def answer(_):
            seen.append((marker.get(), session.attempt is not None))
            return ok(_)

        server = Server(answer)
        sync_client(FaultTransport(session, server), posts(), [])
        assert server.threads == [threading.get_ident()]
        return {"done": 1}

    result = execute(plan(Fault("model", "truncate")), scenario(work))
    assert [row.outcome for row in result.results] == ["Passed", "Not Exercised"]
    assert seen == [("worker", True), ("worker", True)]


def test_a_request_from_the_loops_own_thread_ends_the_arm():
    servers, seen = [], []

    async def work(session):
        servers.append(Server(ok))
        sync_client(FaultTransport(session, servers[-1]), posts(), seen)
        return {"done": 1}

    (row,) = execute(plan(Fault("model", "timeout")), work).results
    assert row.outcome == "Infrastructure Error"
    assert len(seen) == 1 and "event loop's own thread" in seen[0]
    assert servers[0].requests == []


@pytest.mark.parametrize("missing", ["handle_request", "handle_async_request"])
def test_an_inner_transport_of_the_other_kind_ends_the_arm(missing):
    class One:
        def handle_request(self, request):
            raise AssertionError("not reached")

        handle_async_request = handle_request

    setattr(One, missing, None)

    async def asynchronous(session):
        await async_client(FaultTransport(session, One()), posts(), [])
        return {"done": 1}

    def synchronous(session):
        sync_client(FaultTransport(session, One()), posts(), [])
        return {"done": 1}

    work = scenario(synchronous) if missing == "handle_request" else asynchronous
    row = execute(plan(Fault("model", "timeout")), work).results[0]
    assert row.outcome == "Infrastructure Error"
    assert missing in str(row.error)


def test_the_call_cap_stops_a_client_that_retries_every_exception():
    answered = []

    def work(session):
        transport = FaultTransport(
            session, Server(lambda _: answered.append(1) or ok(_))
        )
        for _ in range(50):
            sync_client(transport, posts(), [])
        return {"done": 1}

    result = execute(plan(Fault("model", "timeout"), max_calls=3), scenario(work))
    assert (result.results[0].outcome, result.results[0].issues) == (
        "Aborted",
        ("aborted",),
    )
    assert len(answered) == 3


def test_a_deadline_abandons_the_request_and_closes_its_response():
    release, finished = threading.Event(), threading.Event()
    raised, servers = [], []

    def work(session):
        class Broken(http.Body):
            def close(self):
                super().close()
                raise http.RemoteProtocolError("close")

        def slow(_):
            release.wait(5)
            return http.Response(200, stream=Broken(b"{}"))

        servers.append(Server(slow))
        transport = FaultTransport(session, servers[-1])
        try:
            sync_client(transport, posts(bodies=["{}", "{}"]), raised)
        except BaseException as error:
            raised.append(type(error))
            raise
        finally:
            finished.set()
        return {"done": 1}

    async def exercise():
        try:
            result = await asyncio.wait_for(
                run(
                    plan(Fault("model", "timeout"), deadline_ms=100),
                    scenario(work),
                    target="adapters",
                    operations={"model": "call"},
                ),
                5,
            )
            assert not finished.is_set()
        finally:
            release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        return result

    row = asyncio.run(exercise()).results[0]
    assert (row.outcome, row.issues) == ("Aborted", ("deadline",))
    # The cancellation is no Exception, so the client neither swallows it nor
    # sends its second request.
    assert raised == [asyncio.CancelledError]
    assert len(servers[0].requests) == 1
    assert [body.closed for body in servers[0].bodies] == [1]


def test_the_transport_enters_and_closes_its_inner():
    calls = []

    class Managed(Server):
        def __enter__(self):
            calls.append("enter")
            return self

        def __exit__(self, *error):
            calls.append(error[0])

    def work(session):
        if not session.treatment:
            with pytest.raises(KeyError), FaultTransport(session, Managed(ok)):
                raise KeyError
            server = Server(ok)
            with FaultTransport(session, server) as transport:
                assert isinstance(transport, FaultTransport)
            transport.close()
            calls.append(server.closed)
        return {"done": 1}

    execute(plan(Fault("model", "timeout")), scenario(work))
    assert calls == ["enter", KeyError, 2]


def script(turn):
    if turn.called("lookup") < 2:
        return ToolCall("lookup", {"order": turn.called("lookup")})
    return f"seen {turn.last[1]}"


@pytest.mark.parametrize("path", [CHAT, "/v1/responses", "/v1/other"])
def test_the_scripted_model_answers_both_clients_alike(path):
    first = [{"role": "user", "content": "hi"}]
    bodies = (
        [{"input": "hi"}]
        + [
            {
                "previous_response_id": f"resp_{n}",
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": f"call_{n}",
                        "output": f"r{n}",
                    }
                ],
            }
            for n in (1, 2)
        ]
        if path == "/v1/responses"
        else [
            {
                "messages": first
                + [
                    message
                    for k in range(1, n + 1)
                    for message in (
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {"id": f"call_{k}", "function": {"name": "lookup"}}
                            ],
                        },
                        {
                            "role": "tool",
                            "tool_call_id": f"call_{k}",
                            "content": f"r{k}",
                        },
                    )
                ]
            }
            for n in range(3)
        ]
    )
    texts = [json.dumps(body) for body in bodies]
    expected, actual = [], []
    asyncio.run(async_client(ScriptedModel(script), posts(path, texts), expected))
    model = ScriptedModel(script)
    sync_client(model, posts(path, texts), actual)
    model.close()
    assert actual == expected
    assert model.requests == 3
    assert b"seen r2" in actual[-1] or path == "/v1/other"


def test_the_scripted_model_serves_threads_one_at_a_time():
    inside, overlaps = [], []

    def slow(turn):
        inside.append(1)
        overlaps.append(len(inside))
        threading.Event().wait(0.02)
        inside.pop()
        return "done"

    model = ScriptedModel(slow)
    seen = []
    threads = [
        threading.Thread(
            target=sync_client,
            args=(model, posts("/v1/responses", ['{"input": "x"}']), seen),
        )
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert overlaps == [1, 1, 1, 1]
    ids = {json.loads(part)["id"] for part in seen if isinstance(part, bytes)}
    assert ids == {"resp_1", "resp_2", "resp_3", "resp_4"}


def test_wire_model_faults_a_synchronous_agent():
    built = []

    class Agent:
        def __init__(self, transport):
            self.transport = transport

    class World:
        pass

    def build(env, wiring):
        wiring.offer([Tool("unused")])
        model = ScriptedModel(lambda turn: "done")
        transport = wire_model(wiring, model)
        built.append(transport is model)
        return Agent(transport)

    def send(agent, prompt):
        body = json.dumps({"messages": [{"role": "user", "content": prompt}]})
        seen = []
        sync_client(agent.transport, posts(bodies=[body, body]), seen)
        env_answers.append(seen)

    env_answers = []
    harness = attach(build, environment=World, send=sync_send(send))
    harness.invariant("Answered", lambda env: True)
    result = asyncio.run(harness.run("hi", faults=(Fault("model", "rate_limit"),)))
    assert [row.outcome for row in result.run.results] == ["Passed", "Passed"]
    assert built[0] is True and built[1:] == [False, False]
    assert [seen[0][0] for seen in env_answers] == [200, 429]
    assert [seen[2][0] for seen in env_answers] == [200, 200]

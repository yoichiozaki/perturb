"""Payload-free model decisions, exact fault sites and divergence (#86)."""

import asyncio
import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from perturb import (
    Check,
    Experiment,
    Fault,
    Injected,
    Receipt,
    RecordedScript,
    Unchanged,
    cli,
    explore,
    run,
)
from perturb.adapters import scripted
from perturb.model import V3, VERSION
from perturb.reporting import distill, exit_code, read_record

BASE = Experiment(
    "record",
    "service",
    "Private hypothesis marker",
    (Fault("probe", "fail"),),
    (Check("max", "refunds", 1),),
    api_version=V3,
)
OPERATIONS = {"model": "call", "probe": "call", "a": "call", "b": "call"}


def _record(path, result):
    path.write_text(json.dumps(result.document()), encoding="utf-8")
    return path


async def _answer():
    return "private reply marker"


def _run(plan, host, operations=OPERATIONS, **kwargs):
    return asyncio.run(
        run(
            plan,
            host,
            target=plan.target,
            operations=operations,
            recorded=plan.script,
            **kwargs,
        )
    )


def _script(turns, operation="model"):
    return RecordedScript.parse({"operation": operation, "turns": turns})


@pytest.mark.parametrize(
    "turns",
    [
        [["a"]] * 257,
        [["a"] * 17],
        [{"unordered": ["a"] * 17}],
        [{"unordered": []}],
        None,
        [[None]],
    ],
)
def test_script_refuses_unrepresentable_turns(turns):
    with pytest.raises(ValueError):
        _script(turns)


def test_script_requires_v3_and_registered_operations():
    script = _script([["a"] * 16] * 256)
    plan = replace(BASE, script=script)
    plan.validate(plan.target, OPERATIONS)
    with pytest.raises(ValueError):
        Experiment.parse({**plan.definition(), "apiVersion": VERSION})
    for operation in ("a", "model"):
        with pytest.raises(ValueError):
            plan.validate(
                plan.target,
                {k: v for k, v in OPERATIONS.items() if k != operation},
            )


def test_ordinary_or_mismatched_hosts_refuse_before_running_an_arm():
    plan = replace(BASE, script=_script([["a"], []]))

    async def host(session):
        pytest.fail("An unbound host must not construct a client")

    for execute, options in (
        (run, {}),
        (run, {"recorded": _script([["b"], []])}),
        (explore, {}),
    ):
        with pytest.raises(ValueError, match="recorded script"):
            asyncio.run(
                execute(
                    plan,
                    host,
                    target=plan.target,
                    operations=OPERATIONS,
                    **options,
                )
            )


def test_builtins_validate_scripts_but_refuse_execution(tmp_path, monkeypatch, capsys):
    plan = replace(
        BASE,
        target="refund",
        faults=(Fault("issue_refund", "response_loss"),),
        script=_script([["issue_refund"], []], "lookup"),
    )
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan.definition()), encoding="utf-8")
    assert Experiment.load(path) == plan
    monkeypatch.setattr(sys, "argv", ["perturb", "validate", str(path)])
    assert cli.main() == 0 and "Valid:" in capsys.readouterr().out
    monkeypatch.setattr(cli, "builtin", lambda *_: pytest.fail("Host constructed"))
    out = tmp_path / "reports"
    for command in (["run"], ["run", "--dry-run"], ["explore"]):
        argv = ["perturb", *command, str(path), "--out", str(out)]
        monkeypatch.setattr(sys, "argv", argv)
        assert cli.main() == 2 and "recorded script" in capsys.readouterr().err
        assert not out.exists()


@pytest.mark.parametrize(
    ("turns", "calls", "diverged"),
    [
        ([["a", "b"], []], ["model", "a", "probe", "b", "model"], False),
        ([["a", "b"], []], ["model", "b", "a", "model"], True),
        ([["a", "a"], []], ["model", "a", "model"], True),
        ([{"unordered": ["a", "b"]}, []], ["model", "b", "a", "a", "model"], False),
        ([{"unordered": ["a", "a"]}, []], ["model", "a", "model"], True),
        ([["a"]], ["model", "a", "model"], True),
        ([["a"], []], ["model"], False),
        ([["a"], []], [], False),
    ],
)
def test_subsequent_answer_requires_prior_tools_and_another_turn(
    turns, calls, diverged, tmp_path
):
    plan = replace(BASE, script=_script(turns))

    async def host(session):
        try:
            await session.call("probe", _answer)
        except Injected:
            for call in calls:
                await session.call(call, _answer)
        return {"refunds": 1}

    result = _run(plan, host)
    treatment = result.results[-1]
    assert treatment.issues == (("diverged",) if diverged else ())
    assert exit_code(result) == (3 if diverged else 0)
    path = _record(tmp_path / "run.json", result)
    assert read_record(path) == result
    forged = replace(
        treatment,
        issues=() if diverged else ("diverged",),
        outcome="Passed" if diverged else "Inconclusive",
    )
    _record(path, replace(result, results=(result.results[0], forged)))
    with pytest.raises(ValueError):
        read_record(path)


def test_divergence_does_not_hide_a_failure_or_skip_the_control(tmp_path):
    plan = replace(BASE, script=_script([["a"], []]))

    async def host(session):
        await session.call("model", _answer)
        await session.call("model", _answer)
        return {"refunds": 2}

    result = _run(plan, host)
    assert len(result.results) == 1
    assert result.results[0].issues == ("check-1", "diverged")
    assert exit_code(result) == 1
    assert read_record(_record(tmp_path / "run.json", result)) == result


def test_stopped_and_provider_error_requests_do_not_consume_a_pending_turn(tmp_path):
    plan = replace(
        BASE,
        faults=(Fault("model", "timeout", invocation=2),),
        script=_script([["a"]]),
    )

    async def host(session):
        await session.call("model", _answer)
        if session.treatment:
            try:
                await session.call("model", _answer)
            except Injected:
                await session.call("model", _answer)
                session.note("provider_error")
        return {"refunds": 1}

    result = _run(plan, host)
    assert result.passed
    assert read_record(_record(tmp_path / "run.json", result)) == result


@pytest.mark.parametrize("names", [("b", "a", "a"), ("a",)])
def test_v3_distill_groups_a_gather_and_skips_stopped_and_provider_errors(
    names, tmp_path, monkeypatch
):
    plan = replace(
        BASE,
        faults=(Fault("reply", "timeout", agent="bot", after="ready"),),
        sampling="independent",
        tolerance=500,
    )

    async def host(session):
        await session.call("reply", _answer, agent="other")
        session.note("provider_error")
        await session.call("reply", _answer, agent="bot")
        await session.gather(
            *(lambda name=name: session.call(name, _answer) for name in names),
            _answer,
        )
        session.mark("ready")
        try:
            await session.call("reply", _answer, agent="bot")
        except Injected:
            await session.call("reply", _answer, agent="bot")
            return {"refunds": 2}
        return {"refunds": 1}

    result = _run(
        plan,
        host,
        {**OPERATIONS, "reply": "call"},
        manifest={
            "model": "private model marker",
            "endpoint": "private endpoint marker",
            "prompt": "private prompt marker",
        },
    )
    source = _record(tmp_path / "run.json", result)
    output = tmp_path / "offline.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "perturb",
            "distill",
            str(source),
            "--trial=1",
            "--model=reply",
            "--out",
            str(output),
        ],
    )
    assert cli.main() == 0
    replay = Experiment.load(output)
    assert replay.script == _script([{"unordered": sorted(names)}, []], "reply")
    assert replay.faults == (Fault("reply", "timeout", agent="bot", invocation=2),)
    assert replay.sampling == "scripted" and replay.tolerance is None
    assert b"marker" not in output.read_bytes()
    assert cli.main() == 2  # Never overwrite an existing file.
    output.unlink()
    forged = result.document()
    forged["results"][1]["metrics"]["refunds"] = 0
    source.write_text(json.dumps(forged), encoding="utf-8")
    assert cli.main() == 2
    assert not output.exists()


@pytest.mark.parametrize(
    ("fault", "ended"),
    [
        (Fault("probe", "fail", invocation=2), "miss-1"),
        (Fault("probe", "defer"), "unexposed-1"),
        (Fault("probe", "fail"), "unhandled"),
        (Fault("probe", "fail", limit=17), "check-1"),
    ],
)
def test_distill_refuses_missing_evidence_and_more_than_sixteen_injections(
    tmp_path, fault, ended
):
    async def host(session):
        await session.call("model", _answer)
        for index in range(fault.limit):
            if index == 8:
                await session.call("model", _answer)
            try:
                await session.call("probe", _answer)
            except Injected:
                if ended == "unhandled":
                    raise
        return {"refunds": 2 if session.treatment else 1}

    result = _run(replace(BASE, faults=(fault,)), host)
    assert ended in result.results[-1].issues
    with pytest.raises(ValueError):
        distill(_record(tmp_path / "run.json", result), 1)


def test_no_successful_model_call_cannot_supply_a_script(tmp_path):
    async def host(session):
        try:
            await session.call("probe", _answer)
        except Injected:
            return {"refunds": 2}
        return {"refunds": 1}

    path = _record(tmp_path / "run.json", _run(BASE, host))
    with pytest.raises(ValueError, match="no answered model request"):
        distill(path, 1, model="probe")


@pytest.mark.parametrize("second", [Fault("b", "fail"), Fault("model", "defer")])
def test_one_applied_rule_does_not_excuse_another_rule(tmp_path, second):
    async def host(session):
        await session.call("model", _answer)
        try:
            await session.call("probe", _answer)
        except Injected:
            return {"refunds": 2}
        return {"refunds": 1}

    plan = replace(BASE, faults=(*BASE.faults, second))
    result = _run(plan, host)
    assert result.results[-1].issues[0] == "check-1"
    with pytest.raises(ValueError):
        distill(_record(tmp_path / "run.json", result), 1)


def test_distill_projects_only_applied_hits_and_their_parameters(tmp_path):
    plan = replace(
        BASE,
        faults=(
            Fault("model", "delay", ms=1),
            Fault("a", "replace", value="stale", limit=2),
        ),
    )

    async def host(session):
        def unchanged(value):
            raise Unchanged()

        await session.call("model", _answer)
        await session.read("a", _answer, replacement=unchanged)
        reply = await session.read("a", _answer)
        return {"refunds": 2 if reply == "stale" else 1}

    result = _run(plan, host, {**OPERATIONS, "a": "read"})
    replay = distill(_record(tmp_path / "run.json", result), 1)
    assert replay.faults == (
        Fault("model", "delay", agent="agent", invocation=1, ms=1),
        Fault("a", "replace", agent="agent", invocation=2, value="stale"),
    )
    assert replay.script == _script([["a", "a"]])


def test_v1_lost_response_belongs_to_the_deferred_write(tmp_path):
    plan = replace(
        BASE,
        api_version=VERSION,
        faults=(Fault("post", "defer"), Fault("post", "response_loss")),
    )

    async def write():
        return Receipt("ok", True)

    async def host(session):
        await session.call("model", _answer)
        try:
            await session.gather(
                lambda: session.write("post", write),
                lambda: session.call("a", _answer),
            )
        except Injected:
            return {}
        return {"refunds": 1}

    result = _run(plan, host, {**OPERATIONS, "post": "write"})
    assert result.results[-1].issues == ("missing-1",)
    replay = distill(_record(tmp_path / "run.json", result), 1)
    assert replay.faults == (
        Fault("post", "defer", agent="agent", invocation=1),
        Fault("post", "response_loss", agent="agent", invocation=1),
    )


@pytest.mark.parametrize("route", ["chat/completions", "responses"])
def test_recorded_model_replays_ack_loss_with_synthetic_arguments(
    route, monkeypatch, tmp_path
):
    async def body():
        return b'{"input":"private prompt marker","messages":[]}'

    request = SimpleNamespace(url=SimpleNamespace(path="/" + route), aread=body)
    library = SimpleNamespace(Response=lambda status, *, json, request: json)
    monkeypatch.setattr(scripted, "_library", lambda request: library)
    plan = replace(
        BASE,
        faults=(Fault("post", "response_loss"),),
        script=_script([["post"], ["post"], []]),
    )

    def arguments(name):
        assert name == "post"
        return {"order": "private argument marker"}

    for fixed in (False, True):

        async def host(session, fixed=fixed):
            model = scripted.RecordedModel(plan.script, arguments)
            ledger = set()

            async def answer():
                return await model.handle_async_request(request)

            while True:
                reply = await session.call("model", answer)
                if route == "responses":
                    call = reply["output"][0]
                    if call["type"] == "message":
                        break
                else:
                    message = reply["choices"][0]["message"]
                    if "tool_calls" not in message:
                        break
                    call = message["tool_calls"][0]["function"]
                order = json.loads(call["arguments"])["order"]

                async def post(order=order):
                    original = len(ledger)
                    ledger.add(order if fixed else (order, original))
                    return Receipt("private reply marker", len(ledger) > original)

                try:
                    await session.write(call["name"], post)
                except Injected:
                    continue
                if not session.treatment:
                    break
            return {"refunds": len(ledger)}

        result = _run(plan, host, {"model": "call", "post": "write"})
        treatment = result.results[-1]
        assert treatment.metrics["refunds"] == (1 if fixed else 2)
        assert exit_code(result) == (0 if fixed else 1)
        if not fixed:
            replay = distill(_record(tmp_path / "run.json", result), 1)
            assert replay.script == plan.script
            assert "marker" not in json.dumps(replay.definition())

import asyncio
import base64
import hashlib
import json
import re
import time
import tracemalloc
from dataclasses import replace
from pathlib import Path

import pytest
from contract import under
from hypothesis import given, settings
from hypothesis import strategies as st
from perturb import Check, Experiment, Fault, Injected, Receipt, run
from perturb.reporting import (
    read_exploration,
    read_record,
    report,
    report_exploration,
    statistics,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
REFUND = Experiment.load(ROOT / "experiments/refund.json")
PLAN = Experiment(
    "demo",
    "demo",
    "No extra writes.",
    (Fault("post", "response_loss"),),
    (Check("max", "count", 1),),
)


def execute(scenario, plan=PLAN, **kwargs):
    return asyncio.run(
        run(
            plan,
            scenario,
            target="demo",
            operations={"post": "write", "get": "read"},
            **kwargs,
        )
    )


@given(st.lists(st.booleans(), min_size=1, max_size=12), st.integers(1, 13))
@settings(max_examples=55, deadline=None)
def test_receipt_is_necessary_for_loss(fresh, invocation):
    async def scenario(s):
        for flag in fresh:

            async def post(flag=flag):
                return Receipt(True, flag)

            try:
                await s.write("post", post)
            except Injected:
                s.mark("lost")
        return {"count": 0}

    row = execute(
        scenario,
        replace(PLAN, faults=(replace(PLAN.faults[0], invocation=invocation),)),
    ).results[1]
    hit = invocation <= len(fresh) and fresh[invocation - 1]
    assert row.outcome == ("Passed" if hit else "Not Exercised")
    assert sum(e.kind == "commit" for e in row.events) == sum(fresh)
    assert sum(e.name == "lost" for e in row.events) == int(hit)


def test_control_inconclusive_and_evaluator_failure_do_not_pass():
    async def scenario(s):
        return {"other": 1}

    result = execute(scenario)
    assert len(result.results) == 1 and result.results[0].outcome == "Inconclusive"
    assert statistics(result)["failure_rate"] is None

    def invalid(obs):
        raise RuntimeError("customer-details")

    judged = replace(PLAN, checks=(*PLAN.checks, Check("evaluator", name="invalid")))
    failed = execute(scenario, judged, evaluators={"invalid": invalid})
    assert isinstance(failed.results[0].error, RuntimeError)
    assert failed.results[0].outcome == "Infrastructure Error"
    assert "customer-details" not in json.dumps(failed.document())


def test_nested_and_unjoined_work_fails_closed():
    async def nested(s):
        async def inner():
            return await asyncio.create_task(s.read("get", inner))

        await s.read("get", inner)
        return {"count": 0}

    async def orphan(s):
        s.spawn(lambda: asyncio.sleep(1))
        return {"count": 0}

    for scenario in (nested, orphan):
        assert execute(scenario).results[0].outcome == "Infrastructure Error"


def test_replacement_builds_the_result_and_a_raising_one_fails_closed():
    plan = replace(PLAN, faults=(Fault("get", "replace", value="alternate"),))
    seen: list[int] = []

    async def read():
        return 1

    async def scenario(s):
        seen.append(await s.read("get", read, replacement=len))
        return {"count": 0}

    assert execute(scenario, plan).passed and seen == [1, 9]

    def broken(label):
        raise LookupError(label)

    async def swallowing(s):
        try:
            await s.read("get", read, replacement=broken)
        except LookupError:
            pass
        return {"count": 0}

    rows = execute(swallowing, plan).results
    assert [(r.arm, r.outcome) for r in rows] == [
        ("control", "Passed"),
        ("treatment", "Infrastructure Error"),
    ]
    assert isinstance(rows[1].error, LookupError)


def test_joined_tasks_and_parallel_runs_are_independent():
    async def scenario(s):
        ledger = []

        async def issue():
            async def post():
                await asyncio.sleep(0)
                fresh = not ledger
                if fresh:
                    ledger.append("payment")
                return Receipt(True, fresh)

            try:
                await s.write("post", post)
            except Injected:
                s.mark("lost")

        await asyncio.gather(s.spawn(issue), s.spawn(issue))
        return {"count": len(ledger)}

    async def batch():
        return await asyncio.gather(
            *(
                run(PLAN, scenario, target="demo", operations={"post": "write"})
                for _ in range(16)
            )
        )

    results = asyncio.run(batch())
    assert all(r.passed and r == results[0] for r in results)
    assert [e.kind for e in results[0].results[1].events] == [
        "call",
        "commit",
        "inject",
        "mark",
        "call",
    ]


def test_a_cancellation_inside_the_scenario_is_an_arm_error_and_kill_switch_stops(
    monkeypatch,
):
    async def cancelled(s):
        raise asyncio.CancelledError

    # Only the caller's cancellation cancels the run (see
    # test_caller_cancellation_cancels_managed_children); one the scenario
    # raises, such as a leaked cancel scope, is an error of the arm (R-OUT-7).
    result = execute(cancelled)
    assert [(r.outcome, r.issues) for r in result.results] == [
        ("Infrastructure Error", ("infrastructure",))
    ]
    assert isinstance(result.results[0].error.__cause__, asyncio.CancelledError)
    monkeypatch.setenv("PERTURB_STOP", "1")
    assert execute(cancelled).results[0].outcome == "Aborted"


def test_decorator_preserves_arguments_and_timeout_is_not_cancellation():
    async def demo(s):
        @s.instrument("generate")
        async def generate(value, *, factor):
            return value * factor

        try:
            result = await generate(2, factor=3)
        except Injected as exc:
            s.mark(exc.kind)
            result = 0
        return {"count": result}

    plan = replace(
        PLAN, faults=(Fault("generate", "timeout"),), checks=(Check("max", "count", 6),)
    )
    result = asyncio.run(
        run(plan, demo, target="demo", operations={"generate": "call"})
    )
    result.assert_passed()
    assert [row.metrics["count"] for row in result.results] == [6, 0]
    assert result.results[1].events[-1].name == "timeout"


def test_plugin_and_trace_trigger():
    seen = []

    async def effect(ctx):
        seen.append((ctx.call, ctx.agent))
        return "fail"

    async def scenario(s):
        async def read():
            return "empty"

        for i in range(4):
            try:
                if await s.read("get", read, agent="worker") == "empty" and i == 0:
                    s.mark("empty")
            except Injected:
                s.mark("review")
        return {"count": 0}

    plan = replace(
        PLAN,
        faults=(Fault("get", "stale", agent="worker", after="empty", invocation=3),),
        checks=(*PLAN.checks, Check("evaluator", name="review")),
    )
    with pytest.raises(ValueError):
        execute(scenario, plan)
    result = execute(
        scenario,
        plan,
        interventions={"stale": effect},
        evaluators={
            "review": lambda o: not o.treatment or o.events[-1].name == "review"
        },
    )
    assert result.passed and seen == [(4, "worker")]


@pytest.mark.parametrize(
    "bad",
    [
        '"seed":true',
        '"seed":1.5',
        '"seed":1,"seed":2',
        '"seed":0,"expression":"execute()"',
        '"seed":null',
    ],
)
def test_strict_definition(tmp_path, bad):
    path = tmp_path / "case.json"
    path.write_text(
        (ROOT / "experiments/refund.json").read_text().replace('"seed": 42', bad)
    )
    with pytest.raises(ValueError):
        Experiment.load(path)


def test_replay_rejects_truncation_changed_metrics_and_incompatible_comparison(
    tmp_path,
):
    scenario, ops = builtin("refund", "fixed")

    def simulate(plan):
        return asyncio.run(run(plan, scenario, target="refund", operations=ops))

    result = simulate(REFUND)
    report(result, tmp_path)
    record = tmp_path / "run.json"
    assert read_record(record) == result
    assert statistics(result)["wilson95"] is None
    with pytest.raises(ValueError):
        report(result, tmp_path, simulate(replace(REFUND, checks=REFUND.checks[1:])))
    for edit in ("truncated", "metric", "commit"):
        raw = json.loads(json.dumps(result.document()))
        if edit == "truncated":
            del raw["results"][-2:]
        elif edit == "metric":
            raw["results"][1]["metrics"]["refunds"] = 2
        else:
            raw["results"][1]["events"][4]["kind"] = "mark"
        record.write_text(json.dumps(raw))
        with pytest.raises(ValueError):
            read_record(record)


def test_report_scripts_permitted_and_init_in_sync():
    for name in ("report.html", "explore.html", "changes.html"):
        template = (ROOT / "python/perturb" / name).read_text(encoding="utf-8")
        assert template.count("__PERTURB_DATA__") == 1
        blocks = re.findall(
            r"<(?:script|style)>(.*?)</(?:script|style)>", template, re.S
        )
        assert blocks
        for block in blocks:
            digest = base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()
            assert f"'sha256-{digest}'" in template, name
    assert (ROOT / "python/perturb/refund.json").read_bytes() == (
        ROOT / "experiments/refund.json"
    ).read_bytes()


def test_deadline_aborts_a_hung_arm_instead_of_passing():
    async def scenario(s):
        async def post():
            return Receipt(1, True)

        try:
            await s.write("post", post)
        except Injected:
            await asyncio.Event().wait()
        return {"count": 1}

    # The deadline also binds the control arm in real time, so it leaves a busy machine room.
    result = execute(scenario, replace(PLAN, deadline_ms=1000))
    assert [(r.arm, r.outcome, r.issues) for r in result.results] == [
        ("control", "Passed", ()),
        ("treatment", "Aborted", ("deadline",)),
    ]
    assert [e.kind for e in result.results[1].events] == ["call", "commit", "inject"]
    assert not result.passed


def test_stop_signal_is_not_swallowed_by_broad_handlers():
    async def scenario(s):
        try:
            s.stop()
        except Exception:  # noqa: BLE001 - simulates a framework absorbing tool errors
            s.mark("swallowed")
        return {"count": 0}

    assert execute(scenario).results[0].issues == ("aborted",)


def test_manifest_is_recorded_but_not_part_of_design(tmp_path):
    async def scenario(s):
        async def post():
            return Receipt(1, True)

        try:
            await s.write("post", post)
        except Injected:
            pass
        return {"count": 1}

    first = execute(scenario, manifest={"model": "gpt-5.4-nano"})
    second = execute(scenario, manifest={"model": "gpt-6-luna"})
    assert first.manifest["model"] == "gpt-5.4-nano"
    assert first.manifest["perturb.sdk"] == "python"
    report(second, tmp_path, first)
    change = json.loads((tmp_path / "comparison.json").read_text())
    assert change["verdict"] == "unchanged" and change["difference"] == 0
    assert read_record(tmp_path / "run.json").manifest == second.manifest
    for bad in (
        {"perturb.sdk": "x"},
        {"model": "two\nlines"},
        {"bad key": "x"},
        {"api_key": "x"},
        {"sessionToken": "x"},
        {"endpoint": "https://x.invalid/?sig=abc"},
        {"model": "sk-" + "a" * 24},
    ):
        with pytest.raises(ValueError):
            execute(scenario, manifest=bad)


def test_newcombe_interval_matches_published_example():
    # Newcombe (1998), method 10, example (a): 56/70 versus 48/80.
    from perturb.engine import Run, Trial
    from perturb.reporting import comparison

    def runs(failures, evaluated, total=80):
        rows = []
        for n in range(1, total + 1):
            if n > evaluated:
                # A failed control suppresses its treatment: same design, smaller n.
                rows.append(
                    Trial(n, "control", "Failed", ("check-1",), {"count": 2}, ())
                )
                continue
            control = Trial(n, "control", "Passed", (), {"count": 0}, ())
            event = (Event(1, "inject", "fail", "agent", 1),)
            treated = Trial(
                n,
                "treatment",
                "Failed" if n <= failures else "Passed",
                ("check-1",) if n <= failures else (),
                {"count": n % 7},
                event,
            )
            rows += [control, treated]
        return Run("demo", "demo", "x", tuple(rows), replace(PLAN, trials=total))

    from perturb import Event

    change = comparison(runs(48, 80), runs(56, 70))
    assert change["warnings"] == ["attrition"] and change["method"] == "newcombe"
    low, high = change["newcombe95"]
    assert change["difference"] == pytest.approx(0.2)
    assert (round(low, 4), round(high, 4)) == (0.0524, 0.3339)
    assert change["verdict"] == "regressed"


@pytest.mark.parametrize(
    "path",
    sorted((ROOT / "conformance/corpus/v1alpha1/records").glob("*.json")),
    ids=lambda p: p.stem,
)
def test_previous_contract_records_remain_readable_and_unchanged(path, tmp_path):
    record = read_record(path)
    assert record.api_version == "perturb.dev/v1alpha1"
    original = json.loads(path.read_text(encoding="utf-8"))
    assert json.loads(json.dumps(record.document())) == original
    # The legacy contract has no verdict field.
    tampered = tmp_path / "run.json"
    tampered.write_text(json.dumps({**original, "verdict": record.verdict}))
    with pytest.raises(ValueError):
        read_record(tampered)


V1_CORPUS = sorted((ROOT / "conformance/corpus/v1/records").glob("*.json"))
# Each 1.0.0 record's verdict, from its file name: language-scenario-variant.
INCOMPLETE = {"limit", "miss", "missing", "window"}


@pytest.mark.parametrize("path", V1_CORPUS, ids=lambda p: p.stem)
def test_records_written_by_1_0_gain_only_the_derived_verdict(path, tmp_path):
    record = read_record(path)
    assert record.api_version == "perturb.dev/v1"
    original = json.loads(path.read_text(encoding="utf-8"))
    assert "verdict" not in original
    emitted = json.loads(json.dumps(record.document()))
    verdict = emitted.pop("verdict")
    assert emitted == original
    expected = (
        "incomplete"
        if path.stem.split("-")[1] in INCOMPLETE
        else "violation"
        if path.stem.endswith("broken")
        else "passed"
    )
    assert verdict == record.verdict == expected
    # The re-emitted record carries the verdict and reads back as the same run.
    report(record, tmp_path)
    assert read_record(tmp_path / "run.json") == record


V3_CORPUS = ROOT / "conformance/corpus/v3"
# The kinds that the delivery target and the distilled agent's host register.
CUSTOM = frozenset({"lost_key", "rate_limit"})


def _frozen(evidence, path):
    """Each file is named <runtime>-<definition>-<variant>.json."""
    runtime, *name, variant = path.stem.split("-")
    assert evidence.manifest["perturb.sdk"] == runtime
    assert evidence.variant == variant
    definition = V3_CORPUS / "definitions" / f"{'-'.join(name)}.json"
    design = Experiment.load(definition, custom=CUSTOM)
    assert design.api_version == "perturb.dev/v3"
    assert evidence.design == replace(design, hypothesis="redacted")


@pytest.mark.parametrize(
    "path", sorted((V3_CORPUS / "records").glob("*.json")), ids=lambda p: p.stem
)
def test_v3_records_stay_readable_and_keep_their_bytes(path, tmp_path):
    record = read_record(path)
    _frozen(record, path)
    report(record, tmp_path)
    assert (tmp_path / "run.json").read_bytes() == path.read_bytes()


@pytest.mark.parametrize(
    "path", sorted((V3_CORPUS / "searches").glob("*.json")), ids=lambda p: p.stem
)
def test_v3_searches_stay_readable_and_keep_their_bytes(path, tmp_path):
    found = read_exploration(path)
    _frozen(found, path)
    report_exploration(found, tmp_path)
    assert (tmp_path / "explore.json").read_bytes() == path.read_bytes()


def test_the_v3_corpus_is_whole_and_its_definitions_keep_their_design():
    # 15 definitions in two variants and 6 searches of them, by three runtimes.
    counts = {
        d: len(list((V3_CORPUS / d).glob("*.json")))
        for d in ("definitions", "records", "searches")
    }
    assert counts == {"definitions": 18, "records": 90, "searches": 36}
    for path in sorted((V3_CORPUS / "definitions").glob("*.json")):
        plan = Experiment.load(path, custom=CUSTOM)
        assert plan.definition()["apiVersion"] == "perturb.dev/v3"
        assert Experiment.parse(plan.definition(), custom=CUSTOM) == plan


def test_first_release_definitions_still_parse_to_the_same_design():
    paths = sorted((ROOT / "conformance/corpus/v1/definitions").glob("*.json"))
    assert len(paths) == 8
    for path in paths:
        plan = Experiment.load(path, custom=frozenset({"rate_limit"}))
        assert plan.definition()["apiVersion"] == "perturb.dev/v1"
        again = Experiment.parse(plan.definition(), custom=frozenset({"rate_limit"}))
        assert again == plan


def test_previous_contract_definitions_migrate_with_explicit_deadline():
    for path in sorted(
        (ROOT / "conformance/corpus/v1alpha1/definitions").glob("*.json")
    ):
        plan = Experiment.load(path, custom=frozenset({"rate_limit"}))
        assert plan.definition()["apiVersion"] == "perturb.dev/v1"
        assert plan.definition()["deadline_ms"] == 300000
        assert "deadline_ms" not in plan.definition("perturb.dev/v1alpha1")
    legacy = json.loads(
        (ROOT / "conformance/corpus/v1alpha1/definitions/refund.json").read_text()
    )
    with pytest.raises(ValueError):
        Experiment.parse({**legacy, "deadline_ms": 1000})
    current = Experiment.parse(
        {**legacy, "apiVersion": "perturb.dev/v1", "deadline_ms": 1000}
    )
    # The legacy contract cannot express a non-default deadline; emitting it would change the design.
    with pytest.raises(ValueError):
        current.definition("perturb.dev/v1alpha1")
    with pytest.raises(ValueError):
        current.definition("perturb.dev/v2")


def test_pytest_plugin_writes_report_and_records_its_path(perturb_report, request):
    agent, operations = builtin("refund", "fixed")
    result = asyncio.run(
        run(REFUND, agent, target="refund", operations=operations, variant="fixed")
    )
    directory = perturb_report(result)
    assert (directory / "report.html").is_file()
    assert read_record(directory / "run.json").passed
    assert (
        "perturb_report",
        str(directory / "report.html"),
    ) in request.node.user_properties


def test_sdk_version_matches_package_metadata():
    from perturb.model import SDK_VERSION

    text = (ROOT / "python/pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{SDK_VERSION}"' in text


def test_swallowed_defects_still_end_the_arm_as_infrastructure_error():
    async def broken(ctx):
        raise RuntimeError("handler bug")

    async def unregistered(s):
        async def read():
            return "ok"

        try:
            await s.read("lookup", read)
        except Exception:  # noqa: BLE001 - simulates a framework absorbing tool errors
            s.mark("swallowed")
        return {"count": 0}

    result = execute(unregistered)
    row = result.results[0]
    assert (row.outcome, row.issues) == ("Infrastructure Error", ("infrastructure",))
    assert isinstance(row.error, ValueError) and "'lookup'" in str(row.error)
    with pytest.raises(AssertionError, match="lookup"):
        result.assert_passed()
    assert "lookup" not in json.dumps(result.document())

    async def handled(s):
        async def read():
            return "ok"

        try:
            await s.read("get", read)
        except Exception:  # noqa: BLE001
            s.mark("swallowed")
        return {"count": 0}

    plan = replace(PLAN, faults=(Fault("get", "stale"),))
    rows = execute(handled, plan, interventions={"stale": broken}).results
    assert [(r.arm, r.outcome) for r in rows] == [
        ("control", "Passed"),
        ("treatment", "Infrastructure Error"),
    ]
    assert str(rows[1].error) == "handler bug"


def test_deadline_covers_children_that_ignore_cancellation():
    async def main():
        release = asyncio.Event()

        async def stubborn():
            while not release.is_set():
                try:
                    await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    continue

        async def scenario(s):
            s.spawn(stubborn)
            await asyncio.sleep(0.01)
            return {"count": 0}

        started = time.monotonic()
        result = await run(
            replace(PLAN, deadline_ms=100),
            scenario,
            target="demo",
            operations={"post": "write"},
        )
        elapsed = time.monotonic() - started
        release.set()
        return result, elapsed

    result, elapsed = asyncio.run(main())
    assert [(r.outcome, r.issues) for r in result.results] == [
        ("Aborted", ("deadline",))
    ]
    assert 1.0 <= elapsed < 3.0


def test_caller_cancellation_cancels_managed_children():
    async def main():
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def child():
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def scenario(s):
            await s.spawn(child)
            return {"count": 0}

        outer = asyncio.create_task(
            run(PLAN, scenario, target="demo", operations={"post": "write"})
        )
        await started.wait()
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
        return cancelled.is_set()

    assert asyncio.run(main())


def test_notes_never_change_a_verdict(tmp_path):
    from perturb import Event
    from perturb.engine import evaluate

    events = (
        Event(1, "mark", "lost", "agent"),
        Event(2, "note", "provider_error", "agent"),
        Event(3, "mark", "review", "agent"),
    )
    plan = replace(
        PLAN,
        checks=(
            Check("within", event="lost", then="review", steps=1),
            Check("require", event="provider_error"),
        ),
    )
    assert evaluate(plan, events, {}, treatment=False) == ("Failed", ("check-2",))

    async def scenario(s):
        async def post():
            return Receipt(1, True)

        s.note("provider_error")
        try:
            await s.write("post", post)
        except Injected:
            s.note("lost")
        return {"count": 1}

    result = execute(scenario)
    assert result.passed
    assert [e.kind for e in result.results[1].events] == [
        "note",
        "call",
        "commit",
        "inject",
        "note",
    ]
    report(result, tmp_path)
    assert read_record(tmp_path / "run.json") == result
    legacy = replace(
        result, design=replace(result.design), api_version="perturb.dev/v1alpha1"
    )
    (tmp_path / "legacy.json").write_text(json.dumps(legacy.document()))
    with pytest.raises(ValueError):
        read_record(tmp_path / "legacy.json")


def test_evaluator_checks_are_declared_registered_and_attested(tmp_path):
    async def scenario(s):
        async def post():
            return Receipt(1, True)

        try:
            await s.write("post", post)
        except Injected:
            s.mark("lost")
        return {"count": 1}

    plan = replace(PLAN, checks=(*PLAN.checks, Check("evaluator", name="calm")))
    with pytest.raises(ValueError, match="register it"):
        execute(scenario, plan)
    with pytest.raises(ValueError, match="no check uses it"):
        execute(scenario, evaluators={"calm": lambda o: True})
    with pytest.raises(TypeError):
        execute(scenario, plan, evaluators=(lambda o: True,))
    result = execute(scenario, plan, evaluators={"calm": lambda o: not o.treatment})
    assert [(r.outcome, r.issues) for r in result.results] == [
        ("Passed", ()),
        ("Failed", ("check-2",)),
    ]
    report(result, tmp_path)
    assert read_record(tmp_path / "run.json") == result
    assert Experiment.parse(plan.definition()) == plan
    with pytest.raises(ValueError):
        plan.definition("perturb.dev/v1alpha1")
    legacy = {**plan.definition(), "apiVersion": "perturb.dev/v1alpha1"}
    del legacy["deadline_ms"]
    with pytest.raises(ValueError, match="Evaluator checks need"):
        Experiment.parse(legacy)
    wrong = execute(scenario, plan, evaluators={"calm": lambda o: "yes"})
    assert wrong.results[0].outcome == "Infrastructure Error"
    assert isinstance(wrong.results[0].error, TypeError)


def test_replay_requires_every_selected_post_commit_loss(tmp_path):
    async def scenario(s):
        async def post():
            return Receipt(1, True)

        for _ in range(3):
            try:
                await s.write("post", post)
            except Injected:
                s.mark("lost")
        return {"count": 1}

    plan = replace(PLAN, faults=(Fault("post", "response_loss", limit=2),))
    result = execute(scenario, plan)
    assert result.passed
    raw = json.loads(json.dumps(result.document()))
    events = raw["results"][1]["events"]
    second = [i for i, e in enumerate(events) if e["kind"] == "inject"][1]
    del events[second]
    for seq, event in enumerate(events, 1):
        event["seq"] = seq
    (tmp_path / "run.json").write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="response_loss"):
        read_record(tmp_path / "run.json")


def test_legacy_definitions_have_built_in_kinds_and_short_delays():
    legacy = json.loads(
        (ROOT / "conformance/corpus/v1alpha1/definitions/refund.json").read_text()
    )
    custom = {**legacy, "faults": [{"kind": "rate_limit", "operation": "issue_refund"}]}
    with pytest.raises(ValueError, match="built-in kinds only"):
        Experiment.parse(custom, custom=frozenset({"rate_limit"}))
    slow = {
        **legacy,
        "faults": [{"kind": "delay", "operation": "issue_refund", "ms": 2000}],
    }
    with pytest.raises(ValueError):
        Experiment.parse(slow)
    current = Experiment.parse(
        {**slow, "apiVersion": "perturb.dev/v1", "deadline_ms": 300000}
    )
    assert current.faults[0].ms == 2000
    with pytest.raises(ValueError):
        current.definition("perturb.dev/v1alpha1")


def test_exit_codes_and_junit_separate_violations_from_missing_evidence(tmp_path):
    from xml.etree import ElementTree as ET

    from perturb.reporting import exit_code

    async def violating(s):
        return {"count": 2}

    async def unexercised(s):
        return {"count": 0}

    assert exit_code(execute(violating)) == 1
    missing = execute(unexercised)
    assert exit_code(missing) == 3
    report(missing, tmp_path)
    suite = ET.parse(tmp_path / "junit.xml").getroot()
    assert (suite.get("failures"), suite.get("errors")) == ("0", "1")
    assert suite.find("testcase/error").get("message") == "Not Exercised"


def test_record_states_a_verdict_that_readers_verify(tmp_path):
    async def violating(s):
        return {"count": 2}

    async def unexercised(s):
        return {"count": 0}

    async def exercised(s):
        try:
            await s.write("post", _committed)
        except Injected:
            s.mark("lost")
        return {"count": 1}

    for scenario, verdict in (
        (violating, "violation"),
        (unexercised, "incomplete"),
        (exercised, "passed"),
    ):
        result = execute(scenario)
        assert result.verdict == verdict == result.document()["verdict"]
        report(result, tmp_path)
        written = json.loads((tmp_path / "run.json").read_bytes())
        assert written["verdict"] == verdict
    path = tmp_path / "run.json"
    for forged in ("violation", "incomplete", "Passed", None, 0):
        path.write_text(json.dumps({**written, "verdict": forged}))
        with pytest.raises(ValueError):
            read_record(path)
    # Records written by 1.0.0 have no verdict; readers derive it.
    del written["verdict"]
    path.write_text(json.dumps(written))
    assert read_record(path).verdict == "passed"


async def _committed():
    return Receipt(1, True)


def test_report_replaces_a_stale_comparison(tmp_path):
    scenario, ops = builtin("refund", "fixed")
    broken, _ = builtin("refund", "broken")
    fixed = asyncio.run(run(REFUND, scenario, target="refund", operations=ops))
    before = asyncio.run(run(REFUND, broken, target="refund", operations=ops))
    report(fixed, tmp_path, before)
    assert (tmp_path / "comparison.json").is_file()
    report(before, tmp_path)
    assert not (tmp_path / "comparison.json").exists()
    assert read_record(tmp_path / "run.json") == before


def test_reader_rejects_amplifying_records_before_decoding(tmp_path):
    path = tmp_path / "run.json"
    path.write_text('{"results": [' + ",".join(["{}"] * 440_000) + "]}")
    with pytest.raises(ValueError, match="more entries"):
        read_record(path)


def test_a_gathers_members_count_before_they_start_so_spawns_stay_within_256():
    async def zero():
        return 0

    def fan(count):
        async def scenario(s):
            async def first():
                await asyncio.gather(*[s.spawn(zero) for _ in range(count)])

            async def second():
                return None

            await s.gather(first, second)
            return {"count": 0}

        return scenario

    assert execute(fan(254)).results[0].outcome == "Passed"
    assert execute(fan(255)).results[0].outcome == "Aborted"


def test_an_arm_has_at_most_256_metrics_so_every_record_stays_readable(tmp_path):
    async def scenario(s):
        return {f"m{i}": 0 for i in range(count)} | {"count": 0}

    count = 256
    row = execute(scenario).results[0]
    assert (row.outcome, row.issues) == ("Infrastructure Error", ("infrastructure",))
    assert "at most 256 metrics" in str(row.error)
    count = 255
    result = execute(scenario)
    report(result, tmp_path)
    assert read_record(tmp_path / "run.json") == result
    document = json.loads((tmp_path / "run.json").read_bytes())
    document["results"][0]["metrics"]["extra"] = 0
    (tmp_path / "run.json").write_text(json.dumps(document))
    with pytest.raises(ValueError, match="evidence"):
        read_record(tmp_path / "run.json")


def test_reading_a_record_costs_memory_in_proportion_to_its_size(tmp_path):
    report(execute(lambda s: asyncio.sleep(0, {"count": 0})), tmp_path)
    tracemalloc.start()
    try:
        read_record(tmp_path / "run.json")
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # It once allocated the whole 96 MiB limit up front.
    assert peak < 4 * 1024 * 1024


def test_stop_cancels_managed_children():
    async def main():
        cancelled = asyncio.Event()

        async def child():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def scenario(s):
            s.spawn(child)
            await asyncio.sleep(0)
            try:
                s.stop()
            finally:
                await asyncio.sleep(0)
            return {"count": 0}

        result = await run(PLAN, scenario, target="demo", operations={"post": "write"})
        return result, cancelled.is_set()

    result, cancelled = asyncio.run(main())
    assert result.results[0].issues == ("aborted",) and cancelled


CART = Experiment(
    "cart",
    "cart",
    "Two items added at once both stay in the cart.",
    (Fault("post", "defer", invocation=1),),
    (Check("min", "items", 2),),
)


def cart(defer_reads=False):
    """Two members add an item each by reading the cart and writing it back."""

    async def scenario(s):
        stored: list[str] = []

        async def add(item, agent, pause):
            # Member 1 waits longer before its first call: the schedule, not
            # timing, decides the order.
            await asyncio.sleep(pause)

            async def get():
                return list(stored)

            seen = await s.read("get", get, agent=agent)

            async def post():
                stored[:] = [*seen, item]
                return Receipt(None, True)

            await s.write("post", post, agent=agent)
            return item

        added = await s.gather(
            lambda: add("tea", "first", 0.02), lambda: add("milk", "second", 0)
        )
        assert added == ["tea", "milk"]
        return {"items": len(stored)}

    plan = (
        replace(CART, faults=(Fault("get", "defer", invocation=1),))
        if defer_reads
        else CART
    )
    return asyncio.run(
        run(
            plan,
            scenario,
            target="cart",
            operations={"get": "read", "post": "write"},
        )
    )


def test_concurrent_members_run_in_schedule_order_and_defer_reorders_them(tmp_path):
    result = cart()
    control, treatment = result.results
    trace = lambda row: [(e.kind, e.name, e.agent) for e in row.events]  # noqa: E731
    # Without a fault the first member's calls go first, whatever the timing.
    assert trace(control) == [
        ("call", "get", "first"),
        ("call", "post", "first"),
        ("commit", "post", "first"),
        ("call", "get", "second"),
        ("call", "post", "second"),
        ("commit", "post", "second"),
    ]
    # Deferring the first write lets the second member read and write in
    # between: the first write then commits a cart without the second item.
    assert trace(treatment) == [
        ("call", "get", "first"),
        ("call", "post", "first"),
        ("inject", "defer", "first"),
        ("call", "get", "second"),
        ("call", "post", "second"),
        ("commit", "post", "second"),
        ("commit", "post", "first"),
    ]
    assert (control.outcome, treatment.outcome) == ("Passed", "Failed")
    assert (control.metrics, treatment.metrics) == ({"items": 2}, {"items": 1})
    assert result.verdict == "violation"
    report(result, tmp_path)
    assert read_record(tmp_path / "run.json") == result
    # Deferring the first read instead lets it see the second item: no loss.
    assert cart(defer_reads=True).passed


def test_a_commit_out_of_call_order_needs_a_deferred_call(tmp_path):
    raw = json.loads(json.dumps(cart().document()))
    # The control has no fault, so its first commit cannot wait for the
    # second member's calls.
    events = raw["results"][0]["events"]
    events.append(events.pop(2))
    for seq, event in enumerate(events, 1):
        event["seq"] = seq
    (tmp_path / "run.json").write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="Commit"):
        read_record(tmp_path / "run.json")


def test_gather_fails_closed_when_nested_or_when_a_member_overlaps_itself():
    async def nested(s):
        async def inner():
            return await s.gather(lambda: asyncio.sleep(0))

        await s.gather(inner)
        return {"items": 2}

    async def overlapping(s):
        async def get():
            await asyncio.sleep(0)
            return []

        async def twice():
            await asyncio.gather(s.read("get", get), s.read("get", get))

        await s.gather(twice)
        return {"items": 2}

    async def failing(s):
        async def boom():
            raise LookupError("first")

        async def fine():
            return await s.read("get", lambda: asyncio.sleep(0, []))

        try:
            await s.gather(fine, boom)
        except LookupError:
            return {"items": 2}
        return {"items": 0}

    def outcome(scenario):
        return asyncio.run(
            run(
                CART,
                scenario,
                target="cart",
                operations={"get": "read", "post": "write"},
            )
        ).results[0]

    assert outcome(nested).outcome == "Infrastructure Error"
    assert outcome(overlapping).outcome == "Infrastructure Error"
    # A failing member does not stop the others; the gather raises its error after.
    assert outcome(failing).outcome == "Passed"


def test_synchronous_overrun_hits_deadline_and_unjoined_gather_is_rejected():
    async def blocking(s):
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            pass
        if s.treatment:
            time.sleep(0.16)  # noqa: ASYNC251 - deliberate synchronous overrun test
        return {"ok": 1}

    plan = Experiment(
        "sync-deadline",
        "probe",
        "Synchronous overruns cannot pass a deadline.",
        (Fault("get", "fail"),),
        (Check("min", "ok", 1),),
        trials=1,
        deadline_ms=100,
    )
    overrun = asyncio.run(
        run(plan, blocking, target="probe", operations={"get": "read"})
    )
    assert overrun.results[1].outcome == "Aborted"
    assert overrun.results[1].issues == ("deadline",)

    mutated = []

    async def unjoined_gather(s):
        async def slow():
            await asyncio.sleep(0.15)
            mutated.append(s.treatment)
            return "late"

        async def fast():
            return "fast"

        bg = asyncio.create_task(s.gather(slow, fast))
        await asyncio.sleep(0.01)
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            pass
        # Return without awaiting bg.
        _ = bg
        return {"ok": 1}

    leaked = asyncio.run(
        run(
            Experiment(
                "unjoined-gather",
                "probe",
                "Unjoined gather members fail the arm.",
                (Fault("get", "fail"),),
                (Check("min", "ok", 1),),
                trials=1,
            ),
            unjoined_gather,
            target="probe",
            operations={"get": "read"},
        )
    )
    assert leaked.results[0].outcome == "Infrastructure Error"
    assert not mutated


def test_spawn_injected_gather_abort_cancel_retry_and_exception_values():
    async def caught_child_injected(s):
        async def worker():
            return await s.read("get", lambda: asyncio.sleep(0, "ok"))

        task = s.spawn(worker)
        try:
            await task
        except Injected:
            return {"ok": 1}
        return {"ok": 1}

    plan = Experiment(
        "child-injected",
        "probe",
        "Handled injected faults in spawned children do not become infrastructure errors.",
        (Fault("get", "fail"),),
        (Check("min", "ok", 1),),
        trials=1,
    )
    handled = asyncio.run(
        run(plan, caught_child_injected, target="probe", operations={"get": "read"})
    )
    assert [r.outcome for r in handled.results] == ["Passed", "Passed"]

    async def unhandled_with_child(s):
        s.spawn(lambda: asyncio.sleep(1))
        await s.read("get", lambda: asyncio.sleep(0, "ok"))
        return {"ok": 1}

    unhandled = asyncio.run(
        run(plan, unhandled_with_child, target="probe", operations={"get": "read"})
    )
    assert unhandled.results[0].outcome == "Infrastructure Error"

    async def unhandled_treatment_with_child(s):
        if s.treatment:
            s.spawn(lambda: asyncio.sleep(1))
        await s.read("get", lambda: asyncio.sleep(0, "ok"))
        return {"ok": 1}

    unhandled_t = asyncio.run(
        run(
            plan,
            unhandled_treatment_with_child,
            target="probe",
            operations={"get": "read"},
        )
    )
    assert unhandled_t.results[1].outcome == "Failed"
    assert unhandled_t.results[1].issues == ("unhandled",)

    # Cap abort inside gather cancels sibling immediately (aborted, not deadline).
    async def cap_in_gather(s):
        async def m1():
            for _ in range(2050):
                s.mark("tick")

        async def m2():
            await asyncio.sleep(5)

        await s.gather(m1, m2)
        return {"ok": 1}

    capped = asyncio.run(
        run(
            Experiment(
                "cap-gather",
                "probe",
                "Cap abort cancels gather siblings immediately.",
                (Fault("get", "fail"),),
                (Check("min", "ok", 1),),
                trials=1,
                deadline_ms=500,
            ),
            cap_in_gather,
            target="probe",
            operations={"get": "read"},
        )
    )
    assert capped.results[0].outcome == "Aborted"
    assert capped.results[0].issues == ("aborted",)

    # Cancelled gather admission unwinds state so a retry succeeds.
    async def cancelled_admission(s):
        async def slow_first():
            await asyncio.sleep(0.04)
            return await s.read("get", lambda: asyncio.sleep(0, "ok"))

        async def timed_second():
            try:
                async with asyncio.timeout(0.01):
                    return await s.read("get", lambda: asyncio.sleep(0, "ok"))
            except TimeoutError:
                return await s.read("get", lambda: asyncio.sleep(0, "ok"))

        try:
            await s.gather(slow_first, timed_second)
        except Injected:
            pass
        return {"ok": 1}

    retried = asyncio.run(
        run(plan, cancelled_admission, target="probe", operations={"get": "read"})
    )
    assert [r.outcome for r in retried.results] == ["Passed", "Passed"]

    # Returning Exception instances as values in gather/spawn is not a failure.
    async def exception_values(s):
        async def make():
            return ValueError("data")

        t = s.spawn(make)
        v1 = await t
        v2, v3 = await s.gather(make, make)
        try:
            await s.read("get", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            pass
        assert all(isinstance(v, ValueError) for v in (v1, v2, v3))
        return {"ok": 1}

    valued = asyncio.run(
        run(plan, exception_values, target="probe", operations={"get": "read"})
    )
    assert [r.outcome for r in valued.results] == ["Passed", "Passed"]


def test_deferred_write_response_loss_v1_entry_snapshot_behavior():
    # Documents v1 entry-snapshotting parity with C# (issue #11 / ASTRA-01).
    from perturb.scenarios import builtin

    plan = Experiment(
        "deferred-limit",
        "cart",
        "Deferred writes retain entry-snapshotted response_loss eligibility in v1.",
        (
            Fault("save", "defer", agent="add_tea"),
            Fault("save", "response_loss", limit=1),
        ),
        (Check("min", "items", 2),),
        trials=1,
    )
    workload, ops = builtin("cart", "broken")
    result = asyncio.run(run(plan, workload, target="cart", operations=ops))
    losses = [
        e
        for e in result.results[1].events
        if e.kind == "inject" and e.name == "response_loss"
    ]
    assert len(losses) == 2
    assert [e.agent for e in losses] == ["add_milk", "add_tea"]


def _binding_workload(commits: set[int]):
    async def workload(s):
        postings = []

        async def attempt(n: int) -> None:
            async def post():
                if n not in commits:
                    return Receipt(False, False)
                postings.append(n)
                return Receipt(True, True)

            try:
                await s.write("post", post, agent="worker")
            except Injected:
                pass

        await s.gather(lambda: attempt(1), lambda: attempt(2))
        return {"postings": len(postings)}

    return workload


def test_commit_binds_to_the_attempt_whose_selection_follows_it():
    # Two deferred writes of one operation and agent: the record does not name
    # the committing attempt, so the reader must not assume the older one.
    from perturb.reporting import _read_document

    vector = json.loads((ROOT / "conformance/commit-binding.json").read_bytes())
    assert sum(c["valid"] for c in vector["cases"]) == 4
    for case in vector["cases"]:
        if not case["valid"]:
            with pytest.raises(ValueError):
                _read_document(case["record"])
            continue
        _read_document(case["record"])
        plan = Experiment(
            "commit-binding",
            "ledger",
            "A commit binds to the attempt that made it.",
            (
                Fault("post", "defer", agent="worker", limit=case["defer_limit"]),
                Fault("post", "response_loss", invocation=case["loss_invocation"]),
            ),
            (Check("max", "postings", 2),),
            trials=1,
        )
        result = asyncio.run(
            run(
                plan,
                _binding_workload(set(case["commits"])),
                target="ledger",
                operations={"post": "write"},
            )
        )
        document = json.loads(json.dumps(result.document()))
        assert document["results"] == case["record"]["results"], case["name"]


def test_readers_reject_impossible_commits_evaluators_unhandled_and_schema_violations(
    tmp_path,
):
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    # 1. Delay >= deadline_ms and replace + response_loss on same operation rejected at parse.
    base_def = {
        "apiVersion": "perturb.dev/v1",
        "name": "bad",
        "target": "probe",
        "hypothesis": "Check parse rules.",
        "trials": 1,
        "seed": 0,
        "deadline_ms": 100,
        "faults": [{"operation": "op", "kind": "delay", "ms": 100}],
        "checks": [{"kind": "require", "event": "ok"}],
    }
    with pytest.raises(ValueError, match="shorter than deadline_ms"):
        Experiment.parse(base_def)
    conflict_def = {
        **base_def,
        "deadline_ms": 1000,
        "faults": [
            {"operation": "op", "kind": "replace", "value": "v"},
            {"operation": "op", "kind": "response_loss"},
        ],
    }
    with pytest.raises(ValueError, match="both a read"):
        Experiment.parse(conflict_def)
    # A committed check makes its operation a write as well (#61).
    checked_def = {
        **base_def,
        "deadline_ms": 1000,
        "faults": [{"operation": "op", "kind": "replace", "value": "v"}],
        "checks": [{"kind": "committed", "operation": "op", "metric": "ok"}],
    }
    with pytest.raises(ValueError, match="both a read"):
        Experiment.parse(under("perturb.dev/v3", checked_def))

    # 2. Record reader checks: impossible reordered commit, read commit, malformed evaluator issues,
    #    impossible unhandled/deadline, legacy evaluator index bound, and large formatted design.
    async def good_scenario(s):
        try:
            await s.read("op", lambda: asyncio.sleep(0, "ok"))
        except Injected:
            pass
        s.mark("ok")
        return {"m": 1}

    plan = Experiment(
        "reader-check",
        "probe",
        "Verify strict record reading.",
        (Fault("op", "replace", value="v"),),
        (Check("evaluator", name="ev"), Check("max", "m", 1)),
        trials=1,
    )
    good = asyncio.run(
        run(
            plan,
            good_scenario,
            target="probe",
            operations={"op": "read"},
            evaluators={"ev": lambda obs: True},
        )
    )
    raw = good.document()

    # Large formatted whitespace in embedded design stays readable.
    padded = json.dumps(raw).replace(
        '"hypothesis":"redacted"', '"hypothesis":"redacted"' + " " * 66000
    )
    (tmp_path / "padded.json").write_text(padded, encoding="utf-8")
    assert read_record(tmp_path / "padded.json").verdict == "passed"

    # Commit on operation proven to be read by replace is rejected.
    bad_read_commit = json.loads(json.dumps(raw))
    bad_read_commit["results"][0]["events"] = [
        {"seq": 1, "kind": "call", "name": "op", "agent": "agent", "rule": 0},
        {"seq": 2, "kind": "commit", "name": "op", "agent": "agent", "rule": 0},
        {"seq": 3, "kind": "mark", "name": "ok", "agent": "agent", "rule": 0},
    ]
    (tmp_path / "read-commit.json").write_text(
        json.dumps(bad_read_commit), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="read"):
        read_record(tmp_path / "read-commit.json")

    # Duplicate, conflicting, and out-of-order evaluator issues are rejected.
    for bad_issues, outcome in [
        (["check-1", "check-1"], "Failed"),
        (["check-1", "missing-1"], "Failed"),
        (["miss-1", "check-1"], "Failed"),
    ]:
        bad_ev = json.loads(json.dumps(raw))
        bad_ev["verdict"] = "violation"
        bad_ev["results"][1]["outcome"] = outcome
        bad_ev["results"][1]["issues"] = bad_issues
        (tmp_path / "ev.json").write_text(json.dumps(bad_ev), encoding="utf-8")
        with pytest.raises(ValueError):
            read_record(tmp_path / "ev.json")

    # Control unhandled and uninjected treatment unhandled are rejected.
    for idx in (0, 1):
        bad_unh = json.loads(json.dumps(raw))
        bad_unh["verdict"] = "violation"
        bad_unh["results"][idx]["outcome"] = "Failed"
        bad_unh["results"][idx]["issues"] = ["unhandled"]
        bad_unh["results"][idx]["metrics"] = {}
        bad_unh["results"][idx]["events"] = []
        if idx == 0:
            bad_unh["results"] = [bad_unh["results"][0]]
        (tmp_path / "unh.json").write_text(json.dumps(bad_unh), encoding="utf-8")
        with pytest.raises(ValueError, match="Unhandled"):
            read_record(tmp_path / "unh.json")

    # Impossible reordered commit across distinct actors (call A, defer A, call B, commit A, commit B).
    reordered = {
        "apiVersion": "perturb.dev/v1",
        "verdict": "passed",
        "name": "order",
        "target": "probe",
        "variant": "custom",
        "manifest": {"perturb.sdk": "python"},
        "design": Experiment(
            "order",
            "probe",
            "redacted",
            (Fault("w", "defer", agent="a"),),
            (Check("max", "m", 1),),
            trials=1,
        ).definition(),
        "results": [
            {
                "trial": 1,
                "arm": "control",
                "outcome": "Passed",
                "issues": [],
                "metrics": {"m": 1},
                "events": [],
            },
            {
                "trial": 1,
                "arm": "treatment",
                "outcome": "Passed",
                "issues": [],
                "metrics": {"m": 1},
                "events": [
                    {"seq": 1, "kind": "call", "name": "w", "agent": "a", "rule": 0},
                    {
                        "seq": 2,
                        "kind": "inject",
                        "name": "defer",
                        "agent": "a",
                        "rule": 1,
                    },
                    {"seq": 3, "kind": "call", "name": "w", "agent": "b", "rule": 0},
                    {"seq": 4, "kind": "commit", "name": "w", "agent": "a", "rule": 0},
                    {"seq": 5, "kind": "commit", "name": "w", "agent": "b", "rule": 0},
                ],
            },
        ],
    }
    (tmp_path / "reorder.json").write_text(json.dumps(reordered), encoding="utf-8")
    with pytest.raises(ValueError, match="Commit"):
        read_record(tmp_path / "reorder.json")

    # Legacy v1alpha1 rejects deadline and huge unnamed evaluator index.
    legacy_path = ROOT / "conformance/corpus/v1alpha1/records/python-refund-fixed.json"
    legacy_raw = json.loads(legacy_path.read_bytes())
    bad_deadline = json.loads(json.dumps(legacy_raw))
    bad_deadline["results"] = [
        {
            **bad_deadline["results"][0],
            "outcome": "Aborted",
            "issues": ["deadline"],
            "metrics": {},
        }
    ]
    (tmp_path / "legacy-dl.json").write_text(json.dumps(bad_deadline), encoding="utf-8")
    with pytest.raises(ValueError, match="deadline"):
        read_record(tmp_path / "legacy-dl.json")

    bad_big = json.loads(json.dumps(legacy_raw))
    bad_big["results"][0]["outcome"] = "Failed"
    bad_big["results"][0]["issues"] = ["check-999999999999999999999"]
    bad_big["results"] = [bad_big["results"][0]]
    (tmp_path / "legacy-big.json").write_text(json.dumps(bad_big), encoding="utf-8")
    with pytest.raises(ValueError):
        read_record(tmp_path / "legacy-big.json")

    # 3. JSON Schema checks (issue #17): trailing newline, unexpanded run design, contradictory passed exploration.
    exp_schema = json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
    run_schema = json.loads((ROOT / "spec/run.schema.json").read_bytes())
    explore_schema = json.loads((ROOT / "spec/explore.schema.json").read_bytes())
    reg = Registry().with_resources(
        [
            ("experiment.schema.json", Resource.from_contents(exp_schema)),
            ("run.schema.json", Resource.from_contents(run_schema)),
        ]
    )
    exp_val = Draft202012Validator(exp_schema)
    run_val = Draft202012Validator(run_schema, registry=reg)
    explore_val = Draft202012Validator(explore_schema, registry=reg)

    assert list(exp_val.iter_errors({**base_def, "deadline_ms": 1000, "name": "bad\n"}))
    bad_run = json.loads(json.dumps(raw))
    del bad_run["design"]["max_calls"]
    assert list(run_val.iter_errors(bad_run))
    bad_run2 = json.loads(json.dumps(raw))
    bad_run2["results"][0]["events"][0]["rule"] = 1
    assert list(run_val.iter_errors(bad_run2))

    ex_doc = json.loads((ROOT / "conformance/explore-model.json").read_bytes())
    assert not list(explore_val.iter_errors(ex_doc))
    assert list(
        explore_val.iter_errors({**ex_doc, "verdict": "passed", "complete": False})
    )
    bad_delay_cand = json.loads(json.dumps(ex_doc))
    bad_delay_cand["candidates"][0]["faults"][0]["kind"] = "delay"
    assert list(explore_val.iter_errors(bad_delay_cand))


def test_cli_strict_dry_run_pool_cardinality_and_report_directory_guards(tmp_path):
    import subprocess
    import sys

    from perturb.reporting import report, report_pool
    from perturb.scenarios import builtin

    refund_path = ROOT / "experiments/refund.json"
    for bad_args in (
        [
            "run",
            str(refund_path),
            "--dry-run",
            "--variant",
            "broken",
            "--variant",
            "fixed",
        ],
        ["run", str(refund_path), "--dry-run", "--var", "fixed"],
        ["run", str(refund_path), "--dry-run", "--seed", "1_0"],
        ["run", str(refund_path), "--dry-run", "--manifest", "bad"],
        ["run", str(refund_path), "--dry-run", "--manifest", "invalid label=yes"],
        ["run", str(refund_path), "--stop-file", "", "--out", str(tmp_path / "x")],
        [
            "semantic",
            "run",
            str(ROOT / "samples/semantic-refund.json"),
            "--stop-file",
            "",
            "--out",
            str(tmp_path / "x"),
        ],
        ["pool", *[str(tmp_path / f"missing-{i}.json") for i in range(101)]],
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "perturb.cli", *bad_args],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 2, (
            bad_args,
            proc.returncode,
            proc.stdout,
            proc.stderr,
        )
        if bad_args[0] == "pool":
            assert "1 to 100" in proc.stderr

    # Both report() and report_pool() refuse a folder that holds explore.json.
    plan = Experiment.load(refund_path)
    workload, ops = builtin("refund", "fixed")
    res = asyncio.run(run(plan, workload, target="refund", operations=ops))
    explore_dir = tmp_path / "explored"
    explore_dir.mkdir()
    (explore_dir / "explore.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="explore.json"):
        report(res, explore_dir)
    with pytest.raises(ValueError, match="exploration"):
        report_pool([res], explore_dir)

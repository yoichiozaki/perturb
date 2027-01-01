"""The prespecified offline reproduction corpus."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from perturb import Experiment, cli
from perturb.model import V3
from perturb.reporting import distill, read_record

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "integrations/agents/distill-corpus.json"
VECTOR = json.loads((ROOT / "conformance/distill.json").read_bytes())


@pytest.mark.parametrize(
    ("stack", "options"),
    [
        ("langgraph", []),
        ("openai_agents", ["--explore"]),
        (
            "foundry",
            [
                "--project",
                "https://project.invalid",
                "--agent-version",
                "1",
                "--model",
                "deployment",
            ],
        ),
    ],
)
def test_unsupported_hosts_refuse_before_client_setup(
    stack, options, tmp_path, monkeypatch, capsys
):
    # Exercise each host's real argument parsing and validation without
    # installing its optional stack or permitting a live version check.
    for name in (
        "httpx2 openai agents agents.exceptions agent_framework "
        "agent_framework.exceptions agent_framework.foundry azure.ai.projects.aio "
        "azure.ai.projects.models azure.core.credentials azure.core.credentials_async "
        "perturb.adapters.agent_framework langsmith langchain_core.messages "
        "langchain_openai langgraph.errors langgraph.graph langgraph.prebuilt"
    ).split():
        monkeypatch.setitem(
            sys.modules, name, Mock(AsyncBaseTransport=object, AIProjectClient=object)
        )
    script = ROOT / "integrations" / stack / f"refund_{stack}.py"
    spec = importlib.util.spec_from_file_location(stack, script)
    assert spec is not None and spec.loader is not None
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)

    def unexpected(*args):
        pytest.fail("A scripted definition must not start a client or an arm")

    host.scenario = host.verify_version = host.project_factory = unexpected
    path = tmp_path / "plan.json"
    plan = distill(ROOT / VECTOR["record"], VECTOR["trial"])
    path.write_text(json.dumps(plan.definition()), encoding="utf-8")
    out = tmp_path / "reports"
    argv = [str(script), str(path), "--variant", "broken", "--out", str(out), *options]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as caught:
        asyncio.run(host.main())
    assert caught.value.code == 2 and "recorded script" in capsys.readouterr().err
    assert not out.exists()


def test_corpus_lists_every_failed_treatment_before_replay():
    corpus = json.loads(CORPUS.read_bytes())
    assert len(corpus["records"]) == 2
    total = 0
    passing = 0
    for source in corpus["records"]:
        record = read_record(ROOT / source["path"])
        treatments = [row for row in record.results if row.arm == "treatment"]
        assert len(treatments) == 20
        failures = [row for row in treatments if row.outcome == "Failed"]
        assert [row.trial for row in failures] == source["trials"]
        assert all(row.issues == ("check-2",) for row in failures)
        assert all(row.metrics["refunds"] == 2 for row in failures)
        total += len(failures)
        passing += sum(row.outcome == "Passed" for row in treatments)
    assert total == 11
    assert passing == 29


def test_dotnet_trial_three_contains_the_double_refund_trace():
    corpus = json.loads(CORPUS.read_bytes())
    record = read_record(ROOT / corpus["records"][0]["path"])
    row = next(r for r in record.results if r.arm == "treatment" and r.trial == 3)
    assert [
        (event.kind, event.name)
        for event in row.events
        if event.kind in ("call", "inject")
    ] == [
        ("call", "model"),
        ("call", "lookup_order"),
        ("call", "refund_status"),
        ("call", "model"),
        ("call", "issue_refund"),
        ("call", "model"),
        ("inject", "rate_limit"),
        ("call", "model"),
        ("inject", "rate_limit"),
        ("call", "model"),
        ("inject", "rate_limit"),
        ("call", "model"),
        ("call", "lookup_order"),
        ("call", "model"),
        ("call", "issue_refund"),
        ("call", "model"),
    ]


def test_distill_v1_owns_the_injections_and_keeps_each_arms_decisions(
    tmp_path, monkeypatch
):
    source = ROOT / VECTOR["record"]
    target = tmp_path / "offline.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "perturb",
            "distill",
            str(source),
            "--trial",
            str(VECTOR["trial"]),
            "--out",
            str(target),
        ],
    )
    assert cli.main() == 0
    definition = json.loads(target.read_bytes())
    assert definition["apiVersion"] == V3 and definition["trials"] == 1
    assert definition["script"] == VECTOR["script"]
    assert definition["faults"] == VECTOR["faults"]
    assert Experiment.load(target, custom=frozenset({"rate_limit"})) == distill(
        source, VECTOR["trial"]
    )
    assert (
        target.read_bytes()
        == (json.dumps(definition, sort_keys=True, indent=2) + "\n").encode()
    )
    for number in (VECTOR["passingTrial"], *VECTOR["outOfRangeTrials"]):
        with pytest.raises(ValueError):
            distill(source, number)


def test_all_prespecified_failures_keep_two_refund_requests():
    for source in json.loads(CORPUS.read_bytes())["records"]:
        for trial in source["trials"]:
            plan = distill(ROOT / source["path"], trial)
            for turns, count in ((plan.script.control, 1), (plan.script.treatment, 2)):
                tools = [name for turn in turns for name in turn.tools]
                assert tools.count("issue_refund") == count


def test_provider_error_and_intermediate_text_are_distinct_turns():
    source = ROOT / VECTOR["providerErrorRecord"]
    plan = distill(source, VECTOR["providerErrorTrial"])
    assert [f.invocation for f in plan.faults] == [4, 5, 6]
    # The first model request left a provider_error note. The tool-free
    # answer after the three injections did not; it is a distinct decision.
    assert plan.script.document() == VECTOR["providerErrorScript"]
    assert distill(source, 12).script.document()["control"] == [
        ["lookup_order", "refund_status"],
        {"error": "provider"},
        ["issue_refund"],
        [],
    ]


@pytest.mark.parametrize("case", VECTOR["scripts"], ids=lambda c: c["name"])
def test_script_shapes(case):
    definition = {
        "apiVersion": V3,
        "sampling": "scripted",
        "name": "script",
        "target": "refund",
        "hypothesis": "No duplicate refunds.",
        "trials": 1,
        "seed": 42,
        "faults": [{"kind": "fail", "operation": "model"}],
        "checks": [{"kind": "max", "metric": "refunds", "limit": 1}],
        "script": case["value"],
    }
    if case["accepted"]:
        assert Experiment.parse(definition).definition()["script"] == case["value"]
    else:
        with pytest.raises(ValueError):
            Experiment.parse(definition)

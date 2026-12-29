"""Privacy of records, reports and summaries (#68, ADR 0050): the manifest
refuses the credential forms of conformance/manifest.json, and synthetic
markers planted in a prompt, a tool argument, a reply, an exception, a
hypothesis and a test id reach no file, path or summary
(conformance/markers.py)."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest
from perturb import Experiment, Receipt, run
from perturb.model import Check, Fault, check_manifest

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/manifest.json").read_bytes())


def pieces(parts: list[object]) -> str:
    """A value the vectors state in pieces: a string, or [string, count]."""
    return "".join(p if isinstance(p, str) else p[0] * p[1] for p in parts)  # type: ignore[index,operator]


def refusal(entry: dict[str, str]) -> str | None:
    """Why check_manifest refuses ``entry``, or None when it accepts it."""
    try:
        assert check_manifest(entry) == entry
    except ValueError as error:
        return str(error)
    return None


@pytest.mark.parametrize("case", VECTORS["refused"], ids=lambda c: c["why"])
def test_the_manifest_refuses_each_credential_form(case):
    value = pieces(case["value"])
    message = refusal({case["key"]: value})
    assert message is not None and "looks like a credential" in message
    # The message names the key and never the value.
    assert repr(case["key"]) in message and value not in message


def test_the_manifest_accepts_each_near_miss():
    refused = [
        case["why"]
        for case in VECTORS["accepted"]
        if refusal({case["key"]: pieces(case["value"])}) is not None
    ]
    assert refused == []


def _markers():
    spec = importlib.util.spec_from_file_location(
        "markers", ROOT / "conformance/markers.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_marker_reaches_a_file_a_path_or_a_summary(tmp_path):
    markers = _markers()
    summaries = markers.plant(tmp_path)
    assert markers.scan(tmp_path, summaries) == []
    # The summaries still name each exception's type.
    joined = "\n".join(summaries)
    for name in (
        "RuntimeError",
        "LookupError",
        "KeyError",
        "ValueError",
        "ConnectionError",
    ):
        assert f"{name} (message not shown; read the row's error)" in joined


def _summary(result):
    try:
        result.assert_passed()
    except AssertionError as failed:
        return str(failed)
    raise AssertionError("the run passed")


def test_a_summary_prints_only_the_messages_the_core_wrote():
    plan = Experiment(
        "demo",
        "demo",
        "No extra writes.",
        (Fault("post", "fail"),),
        (Check("max", "count", 1),),
    )

    async def unhandled(session):
        await session.write("post", lambda: _receipt())
        return {"count": 0}

    async def unregistered(session):
        try:
            await session.read("lookup", lambda: _reply())
        except ValueError:
            pass
        return {"count": 0}

    async def metric(session):
        return {"count": 2000000}

    def execute(scenario):
        return asyncio.run(
            run(plan, scenario, target="demo", operations={"post": "write"})
        )

    # An injected fault, a rule the host broke and a metric out of range are
    # the core's messages.
    assert "caused by Injected: fail" in _summary(execute(unhandled))
    assert "caused by ValueError: Operation 'lookup' is not registered" in _summary(
        execute(unregistered)
    )
    assert "caused by ValueError: Expected an integer from 0 to 1000000" in _summary(
        execute(metric)
    )


async def _receipt():
    return Receipt(1, True)


async def _reply():
    return "ok"


@pytest.mark.parametrize(
    "payload",
    [
        json.loads((ROOT / "conformance/markers.json").read_bytes())["markers"][
            "test id"
        ]
    ],
)
def test_the_pytest_plugin_keeps_parameters_out_of_paths(
    payload, request, monkeypatch, tmp_path
):
    import hashlib

    monkeypatch.setattr(request.config.option, "perturb_out", str(tmp_path / "out"))
    write = request.getfixturevalue("perturb_report")

    async def scenario(session):
        return {"count": 0}

    plan = Experiment(
        "demo", "demo", "x", (Fault("post", "fail"),), (Check("max", "count", 1),)
    )
    result = asyncio.run(
        run(plan, scenario, target="demo", operations={"post": "write"})
    )
    directory = write(result)
    folder = directory.parent.name
    digest = hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:8]
    assert payload not in folder and folder.endswith(
        "test_the_pytest_plugin_keeps_parameters_out_of_paths-" + digest
    )
    (written,) = [v for k, v in request.node.user_properties if k == "perturb_report"]
    assert payload not in written.removeprefix(str(tmp_path))

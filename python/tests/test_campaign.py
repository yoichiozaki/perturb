"""Predeclared task cohorts and the outage acceptance test (#88)."""

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from perturb import Experiment, cli, run
from perturb._campaign import _parse
from perturb.model import VERSION
from perturb.reporting import pool
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/campaign.json").read_bytes())
OUTAGE = ROOT / "experiments/outage/outage.json"


def _cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["perturb", *map(str, args)])
    return cli.main()


def _plan(monkeypatch, tmp_path, design, *tasks, replicates=1):
    source = tmp_path / "definition.json"
    source.write_bytes(json.dumps(design.definition()).encode())
    path = tmp_path / "plan.json"
    code = _cli(
        monkeypatch,
        "plan-campaign",
        source,
        *(arg for task in tasks for arg in ("--task", task)),
        "--replicates",
        replicates,
        "--system",
        "refund",
        "--revision",
        "123",
        "--dataset",
        "orders",
        "--version",
        "v1",
        "--out",
        path,
    )
    return code, path


def _run(design, variant, task="retail", manifest=None, scenario=None, **kwargs):
    workload, ops = builtin(design.target, variant)
    return asyncio.run(
        run(
            design,
            scenario or workload,
            target=design.target,
            operations=ops,
            variant=variant,
            manifest={
                "campaign": design.name,
                "task": task,
                "replicate": "1",
                "system": "refund",
                "revision": "123",
                "dataset": "orders@v1",
                **(manifest or {}),
            },
            **kwargs,
        )
    )


def _verify(monkeypatch, path, *runs):
    paths = []
    for index, result in enumerate(runs):
        record = path.parent / f"record-{index}.json"
        record.write_bytes(json.dumps(result.document()).encode())
        paths.append(record)
    output = path.parent / "output"
    return _cli(monkeypatch, "verify-campaign", path, *paths, "--out", output)


def _summary(tmp_path):
    return json.loads((tmp_path / "output/campaign.json").read_bytes())


@pytest.mark.parametrize("case", VECTORS["valid"], ids=lambda c: c["name"])
def test_valid_plan(case):
    _parse(case["plan"])


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_invalid_plan(case):
    try:
        _parse(case["plan"])
    except ValueError:
        return
    raise AssertionError(f"accepted invalid campaign {case['name']}")


@pytest.mark.parametrize(
    "variant,trials,failed,exit_code",
    [
        ("broken", 59, 4, 1),
        ("fixed", 59, 0, 0),
        ("fixed", 58, 0, 3),
        ("fixed", 20, 0, 3),
    ],
)
def test_outage(monkeypatch, tmp_path, variant, trials, failed, exit_code):
    design = replace(Experiment.load(OUTAGE), trials=trials)
    code, path = _plan(monkeypatch, tmp_path, design, "retail")
    assert code == 0
    result = _run(design, variant)
    assert sum(row.metrics["refunds"] == 2 for row in result.results) == failed
    assert _verify(monkeypatch, path, result) == exit_code
    summary = _summary(tmp_path)
    assert summary["assurance"] == result.assurance
    assert summary["verdict"] == result.verdict
    assert summary["reasons"] == (
        ["failure"] if failed else ["too_few"] if trials < 59 else []
    )


def test_plan_order_and_overflow(monkeypatch, tmp_path):
    design = replace(Experiment.load(OUTAGE), trials=2, seed=999997)
    code, path = _plan(monkeypatch, tmp_path, design, "z", "1", replicates=2)
    assert code == 0
    plan = json.loads(path.read_bytes())
    assert plan["cells"] == [
        {"task": task, "replicate": replicate, "seed": seed, "trial": trial}
        for task, replicate, seed in (
            ("z", 1, 999997),
            ("z", 2, 999998),
            ("1", 1, 999999),
            ("1", 2, 1000000),
        )
        for trial in (1, 2)
    ]
    assert design.hypothesis not in path.read_text(encoding="utf-8")
    path.unlink()
    overflow = replace(design, seed=999998)
    assert _plan(monkeypatch, tmp_path, overflow, "z", "1", replicates=2)[0] == 2
    assert not path.exists()


def test_duplicate_tasks_cannot_inflate_a_campaign(monkeypatch, tmp_path):
    design = Experiment.load(OUTAGE)
    code, path = _plan(monkeypatch, tmp_path, design, "retail", "retail")
    assert code == 2
    assert not path.exists()


def test_comparison_preserves_unevaluated_passed_cells(monkeypatch, tmp_path):
    design = replace(Experiment.load(OUTAGE), trials=1)
    code, path = _plan(monkeypatch, tmp_path, design, "retail")
    assert code == 0
    assert _verify(monkeypatch, path, _run(design, "fixed")) == 3
    before = tmp_path / "before.json"
    before.write_bytes((tmp_path / "output/campaign.json").read_bytes())
    assert (
        _verify(
            monkeypatch, path, _run(design, "fixed", manifest={"revision": "wrong"})
        )
        == 3
    )
    after = tmp_path / "output/campaign.json"
    assert json.loads(after.read_bytes())["cells"][0]["evaluated"] is False
    assert (
        _cli(
            monkeypatch, "compare-campaign", before, after, "--out", tmp_path / "change"
        )
        == 3
    )
    paired = json.loads((tmp_path / "change/comparison.json").read_bytes())["paired"]
    assert paired["pairs"] == 0
    assert paired["verdict"] == "insufficient"


def test_failed_before_injection_is_not_paired(monkeypatch, tmp_path):
    async def missed(session):
        session.mark("replied")
        return {"refunds": 0 if session.treatment else 1}

    design = replace(Experiment.load(OUTAGE), trials=1)
    code, path = _plan(monkeypatch, tmp_path, design, "retail")
    assert code == 0
    result = _run(design, "fixed", scenario=missed)
    assert result.results[1].issues == ("check-1", "miss-1")
    assert _verify(monkeypatch, path, result) == 1
    after = tmp_path / "output/campaign.json"
    cell = json.loads(after.read_bytes())["cells"][0]
    assert cell["outcome"] == "Failed" and cell["evaluated"] is False
    assert (
        _cli(
            monkeypatch, "compare-campaign", after, after, "--out", tmp_path / "change"
        )
        == 1
    )
    paired = json.loads((tmp_path / "change/comparison.json").read_bytes())["paired"]
    assert paired["pairs"] == 0 and paired["verdict"] == "insufficient"


def test_a_convenient_subset_cannot_pass(monkeypatch, tmp_path):
    # At seed 884 the broken host happens not to retry, but the next draw
    # produces five duplicate refunds under the very same design and host.
    design = replace(Experiment.load(OUTAGE), seed=884)
    code, path = _plan(monkeypatch, tmp_path, design, "retail", "business")
    assert code == 0
    clean = _run(design, "broken")
    adverse = _run(replace(design, seed=885), "broken", "business")
    assert sum(row.metrics["refunds"] == 2 for row in adverse.results) == 5
    assert _verify(monkeypatch, path, clean, adverse) == 1
    assert _summary(tmp_path)["counts"]["failed"] == 5
    assert pool([clean])["verdict"] == "passed"
    assert _verify(monkeypatch, path, clean) == 3
    assert _summary(tmp_path)["reasons"] == ["absent"]


def test_cell_identity_and_interrupted_controls(monkeypatch, tmp_path, capsys):
    design = Experiment.load(OUTAGE)
    code, path = _plan(monkeypatch, tmp_path, design, "retail", "business")
    assert code == 0
    clean = _run(design, "fixed")
    interrupted = _run(replace(design, seed=2), "fixed", "business", stop=lambda: True)
    assert _verify(monkeypatch, path, clean, clean) == 3
    assert _summary(tmp_path)["reasons"] == ["absent", "duplicated"]
    assert capsys.readouterr().out.splitlines()[-2] == "Reasons: absent, duplicated"
    assert _summary(tmp_path)["counts"]["evaluated"] == 0
    assert _verify(monkeypatch, path, interrupted, clean) == 3
    assert _summary(tmp_path)["reasons"] == ["absent", "control", "excluded"]
    assert _verify(monkeypatch, path, interrupted, interrupted) == 3
    assert _summary(tmp_path)["reasons"] == [
        "absent",
        "duplicated",
        "control",
        "excluded",
    ]
    stopped = _run(design, "fixed", stop=lambda: True)
    assert _verify(monkeypatch, path, interrupted, stopped) == 3
    assert _summary(tmp_path)["reasons"] == ["absent", "control", "excluded"]
    wrong_task = _run(replace(design, seed=2), "fixed", "retail")
    assert _verify(monkeypatch, path, clean, wrong_task) == 3
    assert _summary(tmp_path)["reasons"] == ["absent", "task"]
    assert _verify(monkeypatch, path, wrong_task, wrong_task) == 3
    assert _summary(tmp_path)["reasons"] == ["absent", "duplicated", "task"]
    other = _run(replace(design, seed=2), "fixed", "business")
    assert _verify(monkeypatch, path, other, clean) == 0
    assert _summary(tmp_path)["cells"][0]["task"] == "retail"


@pytest.mark.parametrize(
    "manifest,reason",
    [
        ({"revision": "124"}, "revision"),
        ({"system": "other"}, "system"),
        ({"dataset": "orders@v2"}, "dataset"),
        ({"excluded": "yes"}, "excluded"),
        ({"campaign": "other"}, "task"),
    ],
)
def test_binding(monkeypatch, tmp_path, manifest, reason):
    design = Experiment.load(OUTAGE)
    code, path = _plan(monkeypatch, tmp_path, design, "retail")
    assert code == 0
    result = _run(design, "fixed", manifest=manifest)
    assert _verify(monkeypatch, path, result) == 3
    assert _summary(tmp_path)["reasons"] == [reason]
    assert _summary(tmp_path)["counts"]["evaluated"] == 0


def test_definition_and_exposure(monkeypatch, tmp_path):
    original = Experiment.load(OUTAGE)
    missed = replace(original, faults=(replace(original.faults[0], after="never"),))
    code, path = _plan(monkeypatch, tmp_path, missed, "retail")
    assert code == 0
    assert _verify(monkeypatch, path, _run(original, "fixed")) == 3
    assert _summary(tmp_path)["reasons"] == ["definition"]
    assert _verify(monkeypatch, path, _run(missed, "fixed")) == 3
    assert _summary(tmp_path)["reasons"] == ["exposure"]


def test_repeated_draws_and_plan_order(monkeypatch, tmp_path):
    design = replace(Experiment.load(OUTAGE), trials=30)
    code, path = _plan(monkeypatch, tmp_path, design, "retail", "business")
    assert code == 0
    plan = json.loads(path.read_bytes())
    plan["cells"].reverse()
    for cell in plan["cells"]:
        if cell["task"] == "business":
            cell["seed"] = 10001
    path.write_bytes(json.dumps(plan).encode())
    other = _run(replace(design, seed=10001), "fixed", "business")
    assert _verify(monkeypatch, path, _run(design, "fixed"), other) == 3
    summary = _summary(tmp_path)
    assert summary["reasons"] == ["repeated_seed"]
    assert summary["cells"] == [
        {**cell, "outcome": "Passed", "evaluated": True} for cell in plan["cells"]
    ]


def test_a_duplicate_cannot_hide_a_failure(monkeypatch, tmp_path):
    design = Experiment.load(OUTAGE)
    code, path = _plan(monkeypatch, tmp_path, design, "retail")
    assert code == 0
    broken = _run(design, "broken")
    assert _verify(monkeypatch, path, broken, broken) == 1
    summary = _summary(tmp_path)
    assert summary["reasons"] == ["duplicated"]
    assert summary["counts"]["evaluated"] == 0
    assert summary["verdict"] == "violation"


def test_campaign_comparison_pairs_task_cells_not_seeds(monkeypatch, tmp_path):
    results = []
    for seed, variant in ((1, "broken"), (2, "fixed")):
        folder = tmp_path / str(seed)
        folder.mkdir()
        design = replace(Experiment.load(OUTAGE), seed=seed)
        code, path = _plan(monkeypatch, folder, design, "retail")
        assert code == 0
        run = _run(design, variant)
        assert _verify(monkeypatch, path, run) == (1 if variant == "broken" else 0)
        results.append(path.parent / "output/campaign.json")

    output = tmp_path / "comparison"
    assert _cli(monkeypatch, "compare-campaign", *results, "--out", output) == 0
    paired = json.loads((output / "comparison.json").read_bytes())["paired"]
    assert paired["pairs"] == 59
    assert paired["before_only"] == 4
    assert paired["after_only"] == 0
    assert paired["mcnemar_p"] == 0.125

    after = json.loads(results[1].read_bytes())
    after["cells"][0]["task"] = "other"
    results[1].write_text(json.dumps(after), encoding="utf-8")
    assert _cli(monkeypatch, "compare-campaign", *results, "--out", output) == 2


def test_invalid_input_leaves_the_previous_report_untouched(monkeypatch, tmp_path):
    design = replace(Experiment.load(OUTAGE), trials=1)
    code, path = _plan(monkeypatch, tmp_path, design, "retail")
    assert code == 0
    valid = _run(design, "fixed")
    assert _verify(monkeypatch, path, valid) == 3
    previous = _summary(tmp_path)
    legacy = replace(
        design, api_version=VERSION, sampling=None, tolerance=None, confidence=None
    )
    assert _verify(monkeypatch, path, valid, _run(legacy, "fixed")) == 2
    assert _summary(tmp_path) == previous
    path.write_bytes(b'{"name":"x",' + path.read_bytes()[1:])
    assert _verify(monkeypatch, path, valid) == 2
    assert _summary(tmp_path) == previous


@pytest.mark.parametrize(
    "collision", ["plan", "receipt", "hardlink", "symlink", "copy"]
)
def test_campaign_output_cannot_replace_an_input(monkeypatch, tmp_path, collision):
    design = replace(Experiment.load(OUTAGE), trials=1)
    code, plan = _plan(monkeypatch, tmp_path, design, "retail")
    assert code == 0
    receipt = tmp_path / "receipt.json"
    receipt.write_bytes(json.dumps(_run(design, "fixed").document()).encode())
    output = tmp_path / "campaign.json"
    if collision == "plan":
        plan = plan.rename(output)
    elif collision == "receipt":
        receipt = receipt.rename(output)
    elif collision == "copy":
        output.write_bytes(receipt.read_bytes())
        assert not output.samefile(receipt)
    else:
        try:
            if collision == "hardlink":
                output.hardlink_to(plan)
            else:
                output.symlink_to(receipt)
        except OSError as error:
            pytest.skip(f"{collision} unavailable: {error}")
    original = output.read_bytes()
    assert _cli(monkeypatch, "verify-campaign", plan, receipt, "--out", tmp_path) == 2
    assert output.read_bytes() == original

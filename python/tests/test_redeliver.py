"""Redelivery and same-site placement (ADR 0066, #82): the shared vectors of
conformance/redeliver.json and conformance/explore-same-site.json, and the
delivery target."""

import asyncio
import copy
import json
import sys
from contextvars import ContextVar
from functools import cache
from pathlib import Path

import pytest
from contract import under
from jsonschema import Draft202012Validator
from perturb import Experiment, Injected, Receipt, cli, explore, phased, run
from perturb.reporting import read_exploration, read_record
from perturb.scenarios import builtin, kinds

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/redeliver.json").read_bytes())
RUNS = {r["name"]: r for r in VECTORS["runs"]}
SITES = json.loads((ROOT / "conformance/explore-same-site.json").read_bytes())
SCHEMA = Draft202012Validator(
    json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
)


def workload(steps):
    """The scripted agent of the vectors: each step writes pay with a key, or
    reads status. ``pay`` posts a key the ledger does not hold, ``post``
    always posts and ``post?`` returns an unknown receipt; on a key the
    ledger holds ``post!`` raises and ``post~`` returns no receipt, ``post2``
    does not commit its first delivery and posts after, and ``fail`` always
    raises."""

    async def scenario(s):
        ledger = []
        tried = set()
        deliveries = 0

        def pay(key, verb):
            async def post():
                nonlocal deliveries
                deliveries += 1
                held = key in ledger
                if verb == "post2" and key not in tried:
                    tried.add(key)
                    return Receipt(False, False)
                if verb == "fail" or (held and verb == "post!"):
                    raise RuntimeError("refused")
                if held and verb == "post~":
                    return "malformed"
                if held and verb == "pay":
                    return Receipt(True, False)
                ledger.append(key)
                return Receipt.unknown(True) if verb == "post?" else Receipt(True, True)

            return post

        async def status():
            return "paid" if ledger else "missing"

        for step in steps:
            verb, _, arg = step.partition(":")
            if verb == "status":
                s.mark(await s.read("status", status))
                continue
            try:
                await s.write("pay", pay(arg, verb))
                s.mark("done")
            except Injected as error:
                s.mark(error.kind)
            except RuntimeError:
                s.mark("error")
        return {"payments": len(ledger), "deliveries": deliveries}

    return scenario


def definition(changes):
    """The base definition with the changes applied; a null value removes the field."""
    document = {**VECTORS["base"], **changes}
    for key, value in changes.items():
        if value is None:
            del document[key]
    return document


def record(case):
    plan = Experiment.parse(definition(case["changes"]))
    return asyncio.run(
        run(
            plan,
            workload(case["steps"]),
            target="pay",
            operations=VECTORS["operations"],
        )
    )


def _refusal(read):
    try:
        read()
    except ValueError as error:
        return str(error)
    return None


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_a_redelivered_write_is_recorded_as_two_deliveries(case, tmp_path):
    result = record(case)
    document = json.loads(json.dumps(result.document()))
    assert document["results"] == case["results"]
    assert document["verdict"] == case["verdict"]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _refusal(lambda: read_record(path)) is None
    assert read_record(path).verdict == case["verdict"]


@pytest.mark.parametrize("forgery", VECTORS["forgeries"], ids=lambda f: f["name"])
def test_a_forged_redelivery_is_refused(forgery, tmp_path):
    document = json.loads(json.dumps(record(RUNS[forgery["run"]]).document()))
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _refusal(lambda: read_record(path)) is None
    for edit in forgery["edits"]:
        *parents, last = edit["path"]
        node = document
        for key in parents:
            node = node[key]
        node[last] = edit["value"]
    path.write_text(json.dumps(document), encoding="utf-8")
    assert _refusal(lambda: read_record(path)) is not None


@pytest.mark.parametrize("case", VECTORS["definitions"], ids=lambda c: c["name"])
def test_a_redeliver_definition_writes_its_canonical_form(case):
    written = Experiment.parse(definition(case["changes"])).definition()
    assert written["faults"] == case["faults"]
    assert SCHEMA.is_valid(written)


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_an_invalid_redeliver_definition_is_refused(case):
    document = definition(case["changes"])
    assert _refusal(lambda: Experiment.parse(document)) is not None
    assert SCHEMA.is_valid(document) is not case["schema"]


@pytest.mark.parametrize("case", VECTORS["unrunnable"], ids=lambda c: c["name"])
def test_a_redeliver_rule_binds_to_one_write(case):
    plan = Experiment.parse(definition(case["changes"]))
    custom = frozenset([case["custom"]]) if "custom" in case else frozenset()
    refusal = _refusal(
        lambda: plan.validate("pay", VECTORS["operations"], custom=custom)
    )
    assert refusal is not None


def test_a_dispatch_kind_after_a_redelivery_is_refused_and_before_it_is_not():
    # The redelivery runs the action twice after the call's dispatch effects:
    # a later dispatch rule on the call could act after it, so it is refused.
    plan = Experiment.parse(
        definition(
            {
                "faults": [
                    {"kind": "redeliver", "operation": "pay"},
                    {"kind": "reorder", "operation": "pay"},
                ]
            }
        ),
        custom=frozenset({"reorder"}),
    )
    refusal = _refusal(
        lambda: plan.validate(
            "pay",
            VECTORS["operations"],
            custom=frozenset({"reorder"}),
            phases={"reorder": "dispatch"},
        )
    )
    assert refusal is not None and "dispatch phase" in refusal
    # A custom dispatch rule before it keeps the phase open as well.
    first = Experiment.parse(
        definition(
            {
                "faults": [
                    {"kind": "reorder", "operation": "pay"},
                    {"kind": "redeliver", "operation": "pay"},
                ]
            }
        ),
        custom=frozenset({"reorder"}),
    )
    refusal = _refusal(
        lambda: first.validate(
            "pay",
            VECTORS["operations"],
            custom=frozenset({"reorder"}),
            phases={"reorder": "dispatch"},
        )
    )
    assert refusal is not None and "dispatch phase" in refusal
    # Negative control: an admit kind after it acts before the deliveries.
    assert (
        _refusal(
            lambda: plan.validate(
                "pay", VECTORS["operations"], custom=frozenset({"reorder"})
            )
        )
        is None
    )


def _delivery(name, variant, faults=None):
    raw = json.loads((ROOT / "experiments/delivery" / f"{name}.json").read_bytes())
    if faults is not None:
        raw["faults"] = faults
    hosted = kinds("delivery")
    plan = Experiment.parse(raw, custom=frozenset(hosted))
    workload, operations = builtin("delivery", variant)
    return asyncio.run(
        run(
            plan,
            workload,
            target="delivery",
            operations=operations,
            interventions=hosted,
        )
    )


def test_the_key_lost_on_a_redelivered_refund_posts_it_twice():
    broken = _delivery("refund", "broken")
    assert broken.verdict == "violation"
    treatment = broken.results[1]
    assert (treatment.outcome, treatment.metrics) == ("Failed", {"refunds": 2})
    assert [(e.kind, e.name, e.exposure) for e in treatment.events[:5]] == [
        ("call", "send_refund", None),
        ("inject", "lost_key", "applied"),
        ("inject", "redeliver", "applied"),
        ("commit", "send_refund", None),
        ("commit", "send_refund", None),
    ]
    fixed = _delivery("refund", "fixed")
    assert (fixed.verdict, fixed.results[1].metrics) == ("passed", {"refunds": 1})
    # Negative controls: each fault alone posts one refund through both
    # consumers.
    for fault in ("lost_key", "redeliver"):
        for variant in ("broken", "fixed"):
            alone = _delivery(
                "refund", variant, [{"kind": fault, "operation": "send_refund"}]
            )
            assert alone.verdict == "passed", (fault, variant)
            assert alone.results[1].metrics == {"refunds": 1}


def test_the_lost_key_handler_needs_the_delivery_target():
    plan = Experiment.parse(
        definition({"faults": [{"kind": "lost_key", "operation": "pay"}]}),
        custom=frozenset({"lost_key"}),
    )
    result = asyncio.run(
        run(
            plan,
            workload(["post:a"]),
            target="pay",
            operations=VECTORS["operations"],
            interventions=kinds("delivery"),
        )
    )
    assert result.results[1].outcome == "Infrastructure Error"


@cache
def _search(name):
    settings = SITES["searches"][name]
    raw = json.loads((ROOT / settings["definition"]).read_bytes())
    if "faults" in settings:
        raw["faults"] = settings["faults"]
    hosted = kinds(raw["target"])
    plan = Experiment.parse(raw, custom=frozenset(hosted))
    workload, operations = builtin(plan.target, settings["variant"])
    return asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=operations,
            variant=settings["variant"],
            depth=settings["depth"],
            budget=settings["budget"],
            interventions=hosted,
        )
    )


def _edit(document, edits):
    for edit in edits:
        *parents, last = edit["path"]
        node = document
        for key in parents:
            node = node[key]
        if edit.get("remove"):
            del node[last]
        else:
            node[last] = copy.deepcopy(edit["value"])
    return document


@pytest.mark.parametrize("case", SITES["cases"], ids=lambda c: c["name"])
def test_same_site_vectors(case, tmp_path):
    searched = _search(case["search"])
    document = _edit(copy.deepcopy(searched.document()), case["edits"])
    path = tmp_path / "explore.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    # Only a v3 exploration can be read back and verified.
    if document["apiVersion"] == "perturb.dev/v3":
        try:
            found = read_exploration(path)
        except ValueError as error:
            assert "accepted" not in case, f"refused {case['name']}: {error}"
            return
        assert found.document() == document
    else:
        found = searched
    assert "accepted" in case, f"accepted the forgery {case['name']}"
    expected = case["accepted"]
    assert found.verdict == expected["verdict"]
    assert len(document["candidates"]) == expected["candidates"]
    assert [
        [[f["kind"], f["operation"], f["invocation"]] for f in c["faults"]]
        for c in document["candidates"]
        if c["verdict"] == "violation"
    ] == expected["findings"]
    if "calls" in expected:
        assert [
            [c["after"], c["operation"], c["agent"], c["invocation"], c.get("phase")]
            for c in document["boundary"]["calls"]
        ] == expected["calls"]
    else:
        assert "boundary" not in document


def test_a_lost_key_after_a_redelivery_is_not_placed():
    # The redelivery acts in dispatch, after the admit phase where lost_key
    # acts: the search does not put lost_key on the call it redelivered.
    found = _search("broken")
    pairs = [
        tuple(f.kind for f in c.faults) for c in found.candidates if len(c.faults) == 2
    ]
    assert ("lost_key", "redeliver") in pairs
    assert ("redeliver", "lost_key") not in pairs
    assert ("redeliver", "response_loss") in pairs


def test_a_phased_kind_keeps_its_phase_at_the_same_site():
    # A response kind that continues leaves only acknowledge (response_loss)
    # to its call; a v1 search places nothing at the same call.
    rewritten = ContextVar("rewritten")

    async def scenario(s):
        noted = {}
        rewritten.set(noted)

        async def post():
            if s.attempt in noted:
                s.expose(s.attempt, noted.pop(s.attempt), True)
            return Receipt(True, True)

        try:
            await s.write("pay", post)
        except Injected:
            pass
        return {"payments": 1}

    async def rewrite(context):
        rewritten.get()[context.attempt] = context.rule
        return "continue"

    plan = Experiment.parse(
        definition(
            {
                "faults": [{"kind": "rewrite", "operation": "pay"}],
                "checks": [{"kind": "max", "metric": "payments", "limit": 1}],
            }
        ),
        custom=frozenset({"rewrite"}),
    )

    def search(version):
        return asyncio.run(
            explore(
                Experiment.parse(
                    under(version, plan.definition()),
                    custom=frozenset({"rewrite"}),
                ),
                scenario,
                target="pay",
                operations={"pay": "write"},
                interventions={"rewrite": phased("response", rewrite)},
            )
        )

    found = search("perturb.dev/v3")
    assert found.boundary is not None
    assert [(c.after, c.phase) for c in found.boundary.calls if c.phase] == [
        (4, "response")
    ]
    pairs = [tuple(f.kind for f in c.faults) for c in found.candidates]
    assert ("rewrite", "response_loss") in pairs
    legacy = search("perturb.dev/v1")
    assert all(len(c.faults) == 1 for c in legacy.candidates)


def test_the_command_line_registers_the_target_s_kinds(tmp_path, monkeypatch, capsys):
    # A definition of the delivery target names lost_key, which its host
    # registers: validate, run and explore read it with that kind.
    refund = str(ROOT / "experiments/delivery/refund.json")

    def main(*args):
        monkeypatch.setattr(sys, "argv", ["perturb", *args])
        code = cli.main()
        capsys.readouterr()
        return code

    assert main("validate", refund) == 0
    assert main("run", refund, "--variant", "broken", "--out", str(tmp_path / "b")) == 1
    assert main("run", refund, "--variant", "fixed", "--out", str(tmp_path / "f")) == 0
    found = ["explore", refund, "--variant", "broken", "--out", str(tmp_path / "e")]
    assert main(*found) == 1
    assert main("verify-search", str(tmp_path / "e/explore.json")) == 1
    # Another target registers no kinds, so lost_key is unknown there.
    other = json.loads((ROOT / "experiments/delivery/refund.json").read_bytes())
    other["target"] = "refund"
    other["faults"][1]["operation"] = other["faults"][0]["operation"] = "issue_refund"
    path = tmp_path / "other.json"
    path.write_text(json.dumps(other), encoding="utf-8")
    assert main("validate", str(path)) == 2


def test_a_search_redelivers_only_a_write_that_committed():
    # A redelivery repeats what a delivery did, so a search places it only
    # where the write committed in every arm, as it places late.
    def search(commits):
        async def scenario(s):
            async def post():
                return Receipt(True, commits)

            await s.write("pay", post)
            return {"payments": 0}

        return asyncio.run(
            explore(
                Experiment.parse(definition({})),
                scenario,
                target="pay",
                operations=VECTORS["operations"],
                depth=1,
            )
        )

    placed = [c.faults[0].kind for c in search(False).candidates]
    assert "redeliver" not in placed
    # Negative control: the same write that commits is redelivered.
    assert "redeliver" in [c.faults[0].kind for c in search(True).candidates]


def test_the_same_call_is_offered_only_when_every_arm_continued_it():
    # The handler continues the call in trial 1 and fails it in trial 2: the
    # candidate passes, but only one arm holds the call open after it.
    noted = ContextVar("noted")

    def search(fails):
        async def scenario(s):
            mine = {}
            noted.set(mine)

            async def post():
                if s.attempt in mine:
                    s.expose(s.attempt, mine.pop(s.attempt), True)
                return Receipt(True, True)

            try:
                await s.write("pay", post)
            except Injected:
                pass
            return {"payments": 1}

        async def tag(context):
            if context.trial in fails:
                return "fail"
            noted.get()[context.attempt] = context.rule
            return "continue"

        plan = Experiment.parse(
            definition({"trials": 2, "faults": [{"kind": "tag", "operation": "pay"}]}),
            custom=frozenset({"tag"}),
        )
        found = asyncio.run(
            explore(
                plan,
                scenario,
                target="pay",
                operations={"pay": "write"},
                interventions={"tag": tag},
            )
        )
        assert found.boundary is not None
        return [(c.after, c.phase) for c in found.boundary.calls if c.phase]

    assert search({2}) == []
    # Negative control: when both arms continue it, the call is offered again.
    assert search(set()) == [(4, "admit")]

"""The search boundary of a perturb.dev/v3 exploration (#38)."""

import asyncio
import copy
import json
from functools import cache
from pathlib import Path

import pytest
from contract import contract
from perturb import Check, Experiment, Fault, Injected, exploration, explore, run
from perturb.cli import _findings
from perturb.model import V3
from perturb.reporting import (
    read_exploration,
    read_record,
    report,
    report_exploration,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/boundary.json").read_bytes())


@cache
def _search(name):
    settings = VECTORS["searches"][name]
    definition = json.loads(
        (ROOT / settings.get("definition", VECTORS["definition"])).read_bytes()
    )
    definition.update({k: settings[k] for k in ("trials", "faults") if k in settings})
    plan = Experiment.parse(definition)
    workload, ops = builtin(plan.target, settings["variant"])
    return asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant=settings["variant"],
            depth=settings["depth"],
            budget=settings["budget"],
            alone=settings.get("alone", ()),
        )
    )


def _edit(document, edits):
    for edit in edits:
        *parents, last = edit["path"]
        node = document
        for key in parents:
            node = node[key]
        if "move" in edit:
            source, target = edit["move"]
            node[last].insert(target, node[last].pop(source))
        elif edit.get("remove"):
            del node[last]
        else:
            node[last] = copy.deepcopy(edit["value"])
    return document


def _read(document, tmp_path):
    path = tmp_path / "explore.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return read_exploration(path)


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_boundary_vectors(case, tmp_path):
    document = _edit(copy.deepcopy(_search(case["search"]).document()), case["edits"])
    try:
        found = _read(document, tmp_path)
    except ValueError as error:
        assert "accepted" not in case, f"refused {case['name']}: {error}"
        return
    assert "accepted" in case, f"accepted the forgery {case['name']}"
    expected = case["accepted"]
    assert found.document() == document
    boundary = document["boundary"]
    assert (found.verdict, found.complete) == (
        expected["verdict"],
        expected["complete"],
    )
    assert {k: boundary[k] for k in expected if k in boundary} == {
        k: v for k, v in expected.items() if k not in ("verdict", "complete")
    }


def test_a_budget_cut_search_reports_what_it_left_unrun(tmp_path):
    cut, full = _search("cut"), _search("full")
    assert cut.boundary is not None and full.boundary is not None
    # The cut search found the same eligible sets the full search ran, and
    # says that the budget left all but two of them unrun.
    assert cut.boundary.eligible == full.boundary.attempted == 9
    assert (cut.boundary.attempted, cut.boundary.budget, cut.complete) == (2, 7, False)
    assert cut.verdict == "incomplete"
    # Negative control: a budget the search does not reach omits nothing.
    assert (full.boundary.budget, full.boundary.stopped, full.complete) == (0, 0, True)
    report_exploration(cut, tmp_path)
    assert read_exploration(tmp_path / "explore.json").boundary == cut.boundary


def test_a_fault_on_an_operation_tried_alone_is_never_combined():
    # #72: the search tries every fault on stock by itself and extends no
    # candidate that holds one; the rest of the search still combines.
    every, alone = _search("hold"), _search("hold-alone")
    assert every.boundary is not None and alone.boundary is not None
    combined = [c.faults for c in alone.candidates if len(c.faults) > 1]
    assert combined and not any(f.operation == "stock" for s in combined for f in s)
    singles = [c.faults for c in every.candidates if len(c.faults) == 1]
    assert [c.faults for c in alone.candidates if len(c.faults) == 1] == singles
    assert any(f.operation == "stock" for (f,) in singles)
    assert (alone.boundary.alone, alone.boundary.combined) == (("stock",), 12)
    # Negative control: the same search without it combines stock faults.
    assert any(
        f.operation == "stock"
        for c in every.candidates
        if len(c.faults) > 1
        for f in c.faults
    )
    assert (every.boundary.alone, every.boundary.combined) == ((), 0)


def test_only_a_v3_search_tries_registered_operations_alone():
    workload, ops = builtin("inflight", "fixed")

    def refusal(name, alone):
        plan = Experiment.load(ROOT / "experiments/attempts" / name)
        try:
            asyncio.run(
                explore(plan, workload, target=plan.target, operations=ops, alone=alone)
            )
        except ValueError as error:
            return str(error)
        raise AssertionError(f"explored {name} with {alone} alone")

    assert "'transfer' is tried alone but not registered" in refusal(
        "inflight.json", ["transfer"]
    )
    assert "records the operations it tries alone" in refusal(
        "inflight-v1.json", ["refund"]
    )


def test_a_v1_search_records_no_boundary():
    plan = Experiment.load(ROOT / "experiments/attempts/inflight-v1.json")
    workload, ops = builtin(plan.target, "fixed")
    found = asyncio.run(
        explore(plan, workload, target=plan.target, operations=ops, depth=1)
    )
    assert found.boundary is None
    assert all(c.exposed == 0 for c in found.candidates)
    document = found.document()
    assert "boundary" not in document
    assert all("exposed" not in c for c in document["candidates"])
    # The refunds are made inside a gather, which only a v3 record states.
    events = [
        e
        for c in document["candidates"]
        for row in c["evidence"]
        for e in row["events"]
    ]
    assert events and not any("gather" in e for e in events)
    baseline = _search("full").document()["boundary"]["baseline"]
    stated = {e["name"] for row in baseline for e in row["events"] if e.get("gather")}
    assert stated == {"refund"}


def _read_back(path):
    """The exploration a reader reads from the file, or the assertion that it
    refused a record its own search wrote."""
    try:
        return read_exploration(path)
    except ValueError as error:
        raise AssertionError(f"refused its own record: {error}") from None


def test_a_search_ends_before_its_record_outgrows_what_a_reader_reads(
    tmp_path, monkeypatch
):
    full = _search("full")
    whole = len(json.dumps(full.document(), separators=(",", ":")))
    # The search bounds its record from above: its fourteen counts may still
    # take nine digits each, false and incomplete are a byte longer than true
    # and violation, and the first entry of each list it filled has no comma.
    # Every runtime stops at the same candidate.
    monkeypatch.setattr(exploration, "RECORD_LIMIT", whole + 14 * 9 + 2 + 3)
    assert _search.__wrapped__("full").document() == full.document()
    monkeypatch.setattr(exploration, "RECORD_LIMIT", whole + 14 * 9 + 2 + 2)
    last = _search.__wrapped__("full")
    assert last.boundary is not None
    assert (len(last.candidates), last.boundary.size) == (8, 1)
    monkeypatch.setattr(exploration, "RECORD_LIMIT", whole // 2)
    cut = _search.__wrapped__("full")
    assert cut.boundary is not None and full.boundary is not None
    # The search ran a candidate it could not record: that set and the ones
    # after it are omitted by size, not by the budget or a stop (#62).
    count = len(cut.candidates)
    assert 0 < count < len(full.candidates)
    assert cut.candidates == full.candidates[:count]
    assert (cut.complete, cut.verdict) == (False, "incomplete")
    assert (cut.boundary.budget, cut.boundary.stopped) == (0, 0)
    assert cut.boundary.size == full.boundary.attempted - count
    assert cut.boundary.eligible == full.boundary.eligible
    report_exploration(cut, tmp_path)
    written = (tmp_path / "explore.json").read_bytes()
    assert len(written) <= whole // 2
    assert _read_back(tmp_path / "explore.json").boundary == cut.boundary
    summary = _findings(cut)
    assert "the size of explore.json ended the search" in summary[0]
    assert f", {cut.boundary.size} past the size limit;" in summary[-1]
    assert "past the size limit" not in _findings(full)[-1]


def _padded(path: Path, size: int) -> None:
    """Pad a record with spaces to size bytes: its JSON value is unchanged."""
    with path.open("ab") as stream:
        missing = size - stream.tell()
        while missing > 0:
            stream.write(b" " * min(missing, 1 << 20))
            missing -= min(missing, 1 << 20)


def _refusal(read, path: Path) -> str | None:
    try:
        read(path)
    except ValueError as error:
        return str(error)
    return None


def test_a_reader_takes_a_record_up_to_its_version_s_limit(tmp_path):
    # A v1 record may take 96 MiB and a v3 record 128 MiB, whose densest
    # form has more values per event (#74). Each is read at its limit and
    # refused one byte over; the v3 record is read past 96 MiB.
    async def scenario(session):
        return {"count": 0}

    mib = 1024 * 1024
    for version, limit, refused in (
        (
            "perturb.dev/v1",
            96 * mib,
            "Record too large: only a perturb.dev/v3 record may exceed 96 MiB",
        ),
        (V3, 128 * mib, "Record too large"),
    ):
        plan = Experiment(
            "demo",
            "demo",
            "No extra writes.",
            (Fault("post", "response_loss"),),
            (Check("max", "count", 1),),
            **contract(version),
        )
        operations = {"post": "write"}
        result = asyncio.run(run(plan, scenario, target="demo", operations=operations))
        report(result, tmp_path)
        path = tmp_path / "run.json"
        _padded(path, limit)
        assert _refusal(read_record, path) is None, version
        _padded(path, limit + 1)
        assert _refusal(read_record, path) == refused, version
        path.unlink()


def test_a_reader_takes_an_exploration_up_to_128_mib(tmp_path):
    # An explore.json is v3, so it may take what a v3 record may
    # (#74).
    report_exploration(_search("full"), tmp_path)
    path = tmp_path / "explore.json"
    _padded(path, 128 * 1024 * 1024)
    assert _refusal(read_exploration, path) is None
    _padded(path, 128 * 1024 * 1024 + 1)
    assert _refusal(read_exploration, path) == "Exploration too large"


def test_every_trial_s_varied_calls_are_read_back(tmp_path):
    # Each trial's control makes one call as another agent, so the one
    # frontier lists three varied calls: more than budget + 1 times the
    # calls an arm may make, the bound before #62.
    async def scenario(s):
        await s.call("tell", lambda: asyncio.sleep(0), agent=f"a{s.number}")
        return {"count": 0}

    plan = Experiment(
        "varied",
        "probe",
        "Each trial calls as another agent.",
        (Fault("tell", "fail"),),
        (Check("max", "count", 0),),
        trials=3,
        max_calls=1,
        **contract(V3),
    )
    found = asyncio.run(
        explore(plan, scenario, target="probe", operations={"tell": "call"}, budget=1)
    )
    assert [(v.agent, v.trials) for v in found.varied] == [
        ("a1", 1),
        ("a2", 1),
        ("a3", 1),
    ]
    report_exploration(found, tmp_path)
    assert _read_back(tmp_path / "explore.json").varied == found.varied


def _lasting(looks, api_version=V3):
    """A search of trials that look ``looks(n)`` times and then tell, with
    failures tolerated, for a definition whose fail on tell lasts."""

    async def quiet(s, name):
        try:
            await s.call(name, lambda: asyncio.sleep(0))
        except Injected:
            pass

    async def scenario(s):
        for _ in range(looks(s.number)):
            await quiet(s, "look")
        await quiet(s, "tell")
        return {"count": 0}

    plan = Experiment(
        "lasting",
        "probe",
        "A failing tell is tolerated.",
        (Fault("tell", "fail", limit=2),),
        (Check("max", "count", 0),),
        trials=2,
        **contract(api_version),
    )
    return asyncio.run(
        explore(
            plan,
            scenario,
            target="probe",
            operations={"look": "call", "tell": "call"},
            depth=1,
        )
    )


def test_a_failure_that_lasts_starts_only_where_every_arm_made_the_call(tmp_path):
    """#76: tell is the second call of trial 1 and the third of trial 2, so
    the search lists it without an ordinal and places the failure that lasts
    only from a call every arm made at the same one."""
    varied = _lasting(lambda n: n)
    assert varied.boundary is not None
    assert [(c.operation, c.invocation, c.ordinal) for c in varied.boundary.calls] == [
        ("look", 1, 1),
        ("tell", 1, 0),
    ]
    placed = [f for c in varied.candidates for f in c.faults]
    assert Fault("tell", "fail", agent="agent", invocation=1) in placed
    assert [f for f in placed if f.invocation is None] == []
    report_exploration(varied, tmp_path)
    assert read_exploration(tmp_path / "explore.json").document() == varied.document()
    # Negative control: when every arm tells second, the failure lasts from
    # call 2.
    steady = _lasting(lambda n: 1)
    assert steady.boundary is not None
    assert [c.ordinal for c in steady.boundary.calls] == [1, 2]
    assert [f for c in steady.candidates for f in c.faults if f.invocation is None] == [
        Fault("tell", "fail", agent="agent", start=2, limit=2)
    ]
    # A v1 search places only faults at one call, as before.
    legacy = _lasting(lambda n: 1, "perturb.dev/v1")
    assert legacy.candidates
    assert all(f.invocation for c in legacy.candidates for f in c.faults)


def _permits(scope, hypothesis, domains=0):
    """A definition of 32 permits checks over 24 roles with 64-character names,
    and as many failure domains of 16 such operations: the largest definitions
    a reader takes."""
    roles = [f"r{i:02d}".ljust(64, "x") for i in range(24)]
    return Experiment.parse(
        {
            "apiVersion": "perturb.dev/v3",
            "sampling": "scripted",
            "name": "permits",
            "target": "probe",
            "hypothesis": hypothesis,
            "trials": 1,
            "seed": 0,
            "faults": [{"operation": "tell", "kind": "fail"}],
            "facts": [{"role": r} for r in roles],
            "checks": [
                {
                    "kind": "permits",
                    **{
                        kind: [roles[(k + j * 8 + i) % 24] for i in range(8)]
                        for j, kind in enumerate(("grant", "consume", "revoke"))
                    },
                    "scope": ["subject", "value", "revision", "actor", "unit"][:scope],
                }
                for k in range(32)
            ],
            **(
                {
                    "domains": {
                        f"d{i}".ljust(64, "d"): [
                            f"o{i}{j:02d}".ljust(64, "y") for j in range(16)
                        ]
                        for i in range(domains)
                    }
                }
                if domains
                else {}
            ),
        }
    )


def _tells(plan, agent="agent"):
    async def scenario(s):
        await s.call("tell", lambda: asyncio.sleep(0), agent=agent)
        return {}

    operations = {
        "tell": "call",
        **{o: "call" for d in plan.domains for o in d.operations},
    }
    return asyncio.run(explore(plan, scenario, target="probe", operations=operations))


def test_a_finding_past_64_kib_indented_is_written_compact(tmp_path):
    found = _tells(_permits(5, "No role uses a permit it was not granted."))
    assert found.findings
    finding = found.findings[0]
    assert len(json.dumps(finding.definition(), indent=2)) > 65536
    # run reads a definition of at most 64 KiB: the finding is written so that
    # run reads it back as the design that found the violation (#62).
    report_exploration(found, tmp_path)
    assert len((tmp_path / "finding-1.json").read_bytes()) <= 65536
    assert Experiment.load(tmp_path / "finding-1.json") == finding


def test_a_finding_past_64_kib_even_compact_is_refused(tmp_path):
    # The definition fits in 65,491 bytes; its finding adds an agent, an
    # invocation and a name suffix, and takes 65,591 even compact. Every
    # runtime derives it, and refuses it before any file is written (#62).
    plan = _permits(2, "h" * 240, domains=8)
    compact = json.dumps(plan.definition(), separators=(",", ":"))
    assert len(compact) == 65491
    found = _tells(plan, agent="a" * 64)
    assert [c.verdict for c in found.candidates] == ["violation", "violation"]
    try:
        report_exploration(found, tmp_path / "wide")
    except ValueError as error:
        assert str(error) == (
            "Finding 1 takes 65591 bytes even compact, and run reads a definition "
            "of at most 65,536; nothing was written"
        )
    else:
        raise AssertionError("wrote a finding run cannot read")
    assert not (tmp_path / "wide").exists()

"""Outages of failure domains in virtual time (ADR 0030, #37)."""

import asyncio
import copy
import json
import time
from dataclasses import replace
from functools import cache
from pathlib import Path

import pytest
from perturb import Experiment, Injected, Receipt, Session, explore, run
from perturb.reporting import (
    compare_searches,
    comparison,
    pool,
    read_exploration,
    read_record,
    report_exploration,
)
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/outage.json").read_bytes())
BASE = json.loads((ROOT / VECTORS["base"]).read_bytes())
# Forgeries the run schema accepts: only readers, which replay the outages,
# can refuse them.
CROSS_FIELD = {
    "release-late",
    "release-early",
    "release-wrong-rule",
    "release-wrong-domain",
    "release-as-outage",
    "release-missing",
    "outage-missing",
    "outage-late",
    "transition-not-due",
    "member-call-not-failed",
    "other-call-failed",
    "struck-call-continues",
    "time-backwards",
    "domain-shrunk",
    "duration-shortened",
    "start-moved",
    "limit-raised",
    "handover-reordered",
    "opening-dropped",
    "unstruck-outage-dropped",
    "delay-cut-short",
    "delay-release-dropped",
    "release-inside-struck-call",
    "mark-before-outage-failure",
    "injection-later-than-call",
    "defer-applied-by-release",
    "trailing-outage-dropped",
}


def _definition(changes):
    definition = copy.deepcopy(BASE)
    for key, value in changes.items():
        if value is None:
            definition.pop(key, None)
        else:
            definition[key] = value
    return definition


def _execute(changes, variant):
    plan = Experiment.parse(_definition(changes))
    workload, ops = builtin(plan.target, variant)
    return asyncio.run(
        run(plan, workload, target=plan.target, operations=ops, variant=variant)
    )


@cache
def _run(name):
    case = next(r for r in VECTORS["runs"] if r["name"] == name)
    return _execute(case["changes"], case["variant"])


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


def _plan(faults, domains, **extra):
    return Experiment.parse(
        {
            "apiVersion": "perturb.dev/v3alpha1",
            "name": "clock",
            "target": "clock",
            "hypothesis": "The clock behaves as the contract says.",
            "trials": 1,
            "seed": 1,
            "faults": faults,
            "checks": [{"kind": "require", "event": "done"}],
            **({"domains": domains} if domains else {}),
            **extra,
        }
    )


OPS = {"read": "read", "other": "read"}
DOMAINS = {"store": ["read"]}


def _go(plan, workload):
    return asyncio.run(run(plan, workload, target="clock", operations=OPS))


async def _value(s: Session, name: str = "read") -> str:
    return await s.read(name, _ok)


async def _ok() -> str:
    return "ok"


def _refused(action, name):
    """Fails by assertion unless ``action`` raises ValueError."""
    try:
        action()
    except ValueError as error:
        return str(error)
    raise AssertionError(f"accepted {name}")


@pytest.mark.parametrize("case", VECTORS["definitions"], ids=lambda c: c["name"])
def test_definitions(case):
    plan = Experiment.parse(_definition(case["changes"]))
    canonical = plan.definition()
    assert canonical["faults"] == case["canonical"]["faults"]
    assert canonical["domains"] == case["canonical"]["domains"]
    # The domains follow the ordinal order of their names, whatever order the
    # definition gives them (#56).
    assert list(canonical["domains"]) == list(case["canonical"]["domains"])
    # The domains close the canonical definition.
    assert list(canonical)[-1] == "domains"
    assert Experiment.parse(canonical) == plan
    assert plan.timed


@pytest.mark.parametrize("case", VECTORS["invalid"], ids=lambda c: c["name"])
def test_invalid_definitions(case):
    _refused(lambda: Experiment.parse(_definition(case["changes"])), case["name"])


@pytest.mark.parametrize("case", VECTORS["unrunnable"], ids=lambda c: c["name"])
def test_unrunnable_definitions(case):
    message = _refused(lambda: _execute(case["changes"], "broken"), case["name"])
    assert "ledger" in message


@pytest.mark.parametrize("case", VECTORS["runs"], ids=lambda c: c["name"])
def test_runs(case, tmp_path):
    result = _run(case["name"])
    assert result.verdict == case["verdict"]
    treatments = [r for r in result.results if r.arm == "treatment"]
    assert len(treatments) == result.design.trials
    for row in treatments:
        assert (row.outcome, list(row.issues), row.metrics) == (
            case["treatment"]["outcome"],
            case["treatment"]["issues"],
            case["treatment"]["metrics"],
        )
        transitions = [
            [e.seq, e.kind, e.rule, e.time]
            for e in row.events
            if e.kind in ("outage", "release")
        ]
        assert transitions == case["transitions"]
        assert all(
            e.agent == "perturb" and e.name == result.design.faults[e.rule - 1].domain
            for e in row.events
            if e.kind in ("outage", "release")
        )
        struck = [e for e in row.events if e.kind == "inject" and e.name == "outage"]
        assert len(struck) == case["struck"]
    timed = result.design.timed
    for row in result.results:
        # Every event of a timed record has a time, and it never runs backwards.
        times = [e.time for e in row.events]
        assert all((t is not None) == timed for t in times)
        if timed:
            assert times == sorted(times)
        if row.arm == "control":
            assert not [e for e in row.events if e.kind in ("outage", "release")]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(result.document()), encoding="utf-8")
    try:
        found = read_record(path)
    except ValueError as error:
        raise AssertionError(f"refused its own record: {error}") from error
    assert found == result


def test_an_outage_fails_what_independent_rules_pass():
    # The exit test: the broken agent refunds twice through a thirty-second
    # outage; the fixed one reconciles from the status once payments return.
    broken, fixed = _run("broken"), _run("fixed")
    assert (broken.verdict, fixed.verdict) == ("violation", "passed")
    # Negative control: independent per-call rules cannot hold both operations
    # down together, and the same broken agent passes.
    old = _run("v1-broken")
    assert old.verdict == "passed"
    for variant in ("broken", "fixed"):
        plan = Experiment.load(ROOT / "experiments/domains/reconcile-v1.json")
        workload, ops = builtin(plan.target, variant)
        result = asyncio.run(
            run(plan, workload, target=plan.target, operations=ops, variant=variant)
        )
        assert result.verdict == "passed"


@pytest.mark.parametrize("case", VECTORS["forgeries"], ids=lambda c: c["name"])
def test_forgeries(case, tmp_path):
    document = _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    _refused(lambda: read_record(path), case["name"])


CLOCK = VECTORS["clock"]


def _clock_host(script):
    async def answer() -> str:
        return "ok"

    async def commit() -> Receipt[bool]:
        return Receipt(True, True)

    async def host(s: Session) -> dict[str, int]:
        calls = 0
        for step, argument in script:
            if step == "sleep":
                await s.clock.sleep(argument)
                continue
            calls += 1
            try:
                if step == "call":
                    await s.call(argument, answer)
                else:
                    await s.write(argument, commit)
            except Injected:
                pass
        return {"calls": calls}

    return host


@cache
def _clock(name):
    case = next(r for r in CLOCK["runs"] if r["name"] == name)
    plan = Experiment.parse({**CLOCK["definition"], **case["changes"]})
    result = asyncio.run(
        run(
            plan,
            _clock_host(case["script"]),
            target=plan.target,
            operations=CLOCK["operations"],
        )
    )
    return json.loads(json.dumps(result.document()))


@pytest.mark.parametrize("case", CLOCK["runs"], ids=lambda c: c["name"])
def test_the_clock_stops_at_its_limit(case, tmp_path):
    # A delay that reaches the limit, and a release due at it, are recorded; one
    # past it aborts the arm at the delay; a response_loss keeps its commit's
    # time even when time passes afterwards (#61).
    document = _clock(case["name"])
    assert (document["verdict"], document["results"]) == (
        case["verdict"],
        case["results"],
    )
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert read_record(path).verdict == case["verdict"]


@pytest.mark.parametrize("case", CLOCK["forgeries"], ids=lambda c: c["name"])
def test_clock_forgeries(case, tmp_path):
    document = _edit(copy.deepcopy(_clock(case["run"])), case["edits"])
    path = tmp_path / "run.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    _refused(lambda: read_record(path), case["name"])


def test_the_schemas_describe_outages():
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    plan = json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
    schema = json.loads((ROOT / "spec/run.schema.json").read_bytes())
    definitions = Draft202012Validator(plan)
    records = Draft202012Validator(
        schema,
        registry=Registry().with_resource(
            "experiment.schema.json", Resource.from_contents(plan)
        ),
    )
    for path in sorted((ROOT / "experiments/domains").glob("*.json")):
        assert not list(definitions.iter_errors(json.loads(path.read_bytes()))), path
    for case in VECTORS["definitions"]:
        definition = _definition(case["changes"])
        assert definitions.is_valid(definition), case
        assert definitions.is_valid(Experiment.parse(definition).definition()), case
    # The schema cannot relate an outage to its domains or its marks.
    relational = {"undeclared-domains", "unknown-domain", "outage-same-marks"}
    relational |= {"outage-end-before-start"}
    for case in VECTORS["invalid"]:
        valid = definitions.is_valid(_definition(case["changes"]))
        assert valid == (case["name"] in relational), case
    for case in VECTORS["runs"]:
        assert not list(records.iter_errors(_run(case["name"]).document())), case
    accepted = set()
    for case in VECTORS["forgeries"]:
        document = _edit(copy.deepcopy(_run(case["run"]).document()), case["edits"])
        if records.is_valid(document):
            accepted.add(case["name"])
    assert accepted == CROSS_FIELD


def test_the_explore_schema_states_the_row_rules_of_the_run_schema():
    """#67: a search's rows hold time exactly with domains, and facts and
    decisions exactly with facts or a profile, as a run's rows do; before,
    explore.schema.json accepted a search row that run.schema.json refused."""
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    names = ("experiment", "run", "explore")
    schemas = {
        n: json.loads((ROOT / f"spec/{n}.schema.json").read_bytes()) for n in names
    }
    searches = Draft202012Validator(
        schemas["explore"],
        registry=Registry().with_resources(
            (f"{n}.schema.json", Resource.from_contents(schemas[n])) for n in names
        ),
    )

    def search(path):
        # At depth 2 the search extends each candidate that passed to its
        # later trials, so every kind of row is present.
        plan = Experiment.load(ROOT / path)
        workload, operations = builtin(plan.target, "fixed")
        found = asyncio.run(
            explore(
                plan,
                workload,
                target=plan.target,
                operations=operations,
                variant="fixed",
                depth=2,
                budget=4,
            )
        )
        return found.document()

    timed = search("experiments/domains/reconcile.json")
    factual = search("experiments/stock/hold.json")
    assert searches.is_valid(timed) and searches.is_valid(factual)

    def rows(document):
        boundary = document["boundary"]
        yield from boundary["baseline"]
        for extension in boundary["extended"]:
            yield from extension["rows"]
        for candidate in document["candidates"]:
            yield from candidate["evidence"]

    def refused(document, change):
        for n, _ in enumerate(rows(document)):
            forged = copy.deepcopy(document)
            change(list(rows(forged))[n])
            assert not searches.is_valid(forged), n

    refused(timed, lambda row: row["events"][0].pop("time"))
    refused(timed, lambda row: row.update(facts=[], decisions=[]))
    refused(factual, lambda row: row["events"][0].update(time=0))
    refused(factual, lambda row: row.pop("facts"))
    refused(factual, lambda row: row.pop("decisions"))
    assert list(factual["boundary"]["extended"]), "no extended rows to check"
    # The design, as in a run record, states every default the readers require.
    for change in (
        lambda d: d["design"].pop("max_calls"),
        lambda d: d["design"].pop("deadline_ms"),
        lambda d: d["design"]["faults"][0].pop("chance"),
        lambda d: d["design"]["faults"][0].pop("limit"),
    ):
        forged = copy.deepcopy(timed)
        change(forged)
        assert not searches.is_valid(forged)


def test_a_delay_advances_virtual_time_without_waiting():
    async def workload(s: Session) -> dict[str, int]:
        await _value(s)
        s.mark("done")
        return {"now": s.clock.now}

    delay = [{"kind": "delay", "operation": "read", "ms": 50000}]
    began = time.monotonic()
    result = _go(_plan(delay, DOMAINS), workload)
    assert time.monotonic() - began < 10
    treatment = result.results[1]
    assert treatment.metrics == {"now": 50000}
    assert [e.time for e in treatment.events] == [0, 0, 50000]
    assert result.results[0].metrics == {"now": 0}
    # Without domains the clock still advances, but the delay waits in real
    # time and no event records the clock.
    short = [{"kind": "delay", "operation": "read", "ms": 200}]
    began = time.monotonic()
    untimed = _go(_plan(short, None), workload)
    # asyncio runs a timer up to one clock resolution early: about 16 ms on
    # Windows, where a 200 ms delay measured 187 ms in CI.
    early = time.get_clock_info("monotonic").resolution
    assert time.monotonic() - began >= 0.2 - early
    assert untimed.results[1].metrics == {"now": 200}
    assert all(e.time is None for e in untimed.results[1].events)


def test_waits_release_timed_outages_on_the_way():
    async def workload(s: Session) -> dict[str, int]:
        failures = 0
        while True:
            try:
                await _value(s)
                break
            except Injected:
                failures += 1
                await s.clock.sleep(400)
        s.mark("done")
        return {"failures": failures, "now": s.clock.now}

    outage = [{"kind": "outage", "domain": "store", "ms": 1000}]
    treatment = _go(_plan(outage, DOMAINS), workload).results[1]
    assert treatment.metrics == {"failures": 3, "now": 1200}
    release = next(e for e in treatment.events if e.kind == "release")
    # Recorded when the clock passed it, during the wait from 800 to 1200.
    assert release.time == 1000
    assert treatment.events[release.seq].time == 1200


async def _member_waits(s: Session) -> dict[str, int]:
    async def member() -> None:
        await s.clock.sleep(1)

    await s.gather(member)
    return {}


async def _child_waits(s: Session) -> dict[str, int]:
    async def child() -> None:
        await s.clock.sleep(1)

    await s.spawn(child)
    return {}


async def _waits_beside_child(s: Session) -> dict[str, int]:
    async def child() -> None:
        await asyncio.sleep(0.05)

    task = s.spawn(child)
    await s.clock.sleep(1)
    await task
    return {}


async def _waits_too_long(s: Session) -> dict[str, int]:
    await s.clock.sleep(86_400_001)
    return {}


async def _waits_backwards(s: Session) -> dict[str, int]:
    await s.clock.sleep(-1)
    return {}


async def _waits_true(s: Session) -> dict[str, int]:
    await s.clock.sleep(True)
    return {}


@pytest.mark.parametrize(
    "workload",
    [
        _member_waits,
        _child_waits,
        _waits_beside_child,
        _waits_too_long,
        _waits_backwards,
        _waits_true,
    ],
)
def test_waits_that_timing_could_reorder_are_host_defects(workload):
    result = _go(_plan([{"kind": "fail", "operation": "read"}], DOMAINS), workload)
    for row in result.results:
        assert (row.outcome, row.issues) == (
            "Infrastructure Error",
            ("infrastructure",),
        )


def test_a_wait_inside_an_operation_is_allowed():
    async def workload(s: Session) -> dict[str, int]:
        async def slow() -> str:
            await s.clock.sleep(700)
            return "ok"

        async def member() -> str:
            return await s.read("read", slow)

        await s.gather(member, member)
        s.mark("done")
        return {"now": s.clock.now}

    result = _go(_plan([{"kind": "fail", "operation": "other"}], DOMAINS), workload)
    assert [r.metrics for r in result.results] == [{"now": 1400}, {"now": 1400}]


def test_the_clock_stops_the_arm_past_a_day():
    async def workload(s: Session) -> dict[str, int]:
        for _ in range(2):
            await s.clock.sleep(50_000_000)
        s.mark("done")
        return {}

    result = _go(_plan([{"kind": "fail", "operation": "read"}], DOMAINS), workload)
    for row in result.results:
        assert (row.outcome, row.issues) == ("Aborted", ("aborted",))


def test_stop_and_deadline_end_an_arm_inside_an_outage(tmp_path):
    asked = {"stop": False}

    async def stuck(s: Session) -> dict[str, int]:
        failures = 0
        while True:
            try:
                await _value(s)
                s.mark("done")
                return {}
            except Injected:
                failures += 1
                asked["stop"] = failures == 3
                await asyncio.sleep(0.01)

    outage = [{"kind": "outage", "domain": "store"}]
    # The deadline is real time and also binds the control arm, so it leaves a busy
    # machine room; at 10 ms a failure the treatment still stays under max_calls.
    plan = _plan(outage, DOMAINS, deadline_ms=1000, max_calls=256)
    deadline = _go(plan, stuck)
    # The deadline can end that treatment just after its third failure, on a busy
    # machine, and leave the flag set.
    asked["stop"] = False
    stopped = asyncio.run(
        run(
            _plan(outage, DOMAINS),
            stuck,
            target="clock",
            operations=OPS,
            stop=lambda: asked["stop"],
        )
    )
    for result, issue, calls in ((deadline, "deadline", None), (stopped, "aborted", 3)):
        control = result.results[0]
        assert (issue, control.outcome, control.issues) == (issue, "Passed", ())
        treatment = result.results[1]
        assert (treatment.outcome, treatment.issues) == ("Aborted", (issue,))
        # The outage is still down when the arm ends; nothing releases it.
        assert [e.kind for e in treatment.events if e.rule][0] == "outage"
        assert not [e for e in treatment.events if e.kind == "release"]
        if calls is not None:
            assert len([e for e in treatment.events if e.kind == "call"]) == calls
        path = tmp_path / f"{issue}.json"
        path.write_text(json.dumps(result.document()), encoding="utf-8")
        assert read_record(path) == result


def test_a_search_places_the_definitions_outage_from_each_call_into_its_domain(
    tmp_path,
):
    """#76: a search takes the definition's outage down from each call into
    its domain, with the rule's duration and limit, and places none when the
    definition names none."""
    plan = Experiment.parse(_definition({}))
    result = _explore({})
    outages = [f for c in result.candidates for f in c.faults if f.kind == "outage"]
    stated = next(f for f in plan.faults if f.kind == "outage")
    # The control calls issue_refund and then notify; only the first is in
    # payments.
    assert outages == [replace(stated, start=1)]
    report_exploration(result, tmp_path)
    assert read_exploration(tmp_path / "explore.json").design.domains == plan.domains
    unplaced = _explore(
        {"faults": [f for f in BASE["faults"] if f["kind"] != "outage"]}
    )
    placed = [f for c in unplaced.candidates for f in c.faults]
    assert placed
    assert all(f.kind != "outage" for f in placed)


def _explore(changes):
    plan = Experiment.parse(_definition(changes))
    workload, ops = builtin(plan.target, "fixed")
    return asyncio.run(
        explore(
            plan,
            workload,
            target=plan.target,
            operations=ops,
            variant="fixed",
            depth=1,
        )
    )


@pytest.mark.parametrize("case", VECTORS["designs"], ids=lambda c: c["name"])
def test_designs(case):
    """compare, pool and compare-search take two definitions that differ only
    in the order of their domains as one executable design, and refuse other
    members or another order of the faults (#56)."""
    before, after = (_execute(case[side], "fixed") for side in ("before", "after"))
    searches = [_explore(case[side]) for side in ("before", "after")]
    actions = (
        lambda: comparison(before, after),
        lambda: pool([before, after]),
        lambda: compare_searches(*searches),
    )
    if case["same"]:
        # One executable design writes one record.
        assert json.dumps(before.document()) == json.dumps(after.document())
        for action in actions:
            action()
    else:
        for action in actions:
            with pytest.raises(ValueError, match="same executable experiment"):
                action()

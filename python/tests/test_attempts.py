"""perturb.dev/v3: every injection and commit names the attempt it belongs to."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from contract import under
from perturb import Experiment, Exposure, Injected, Receipt, explore, run
from perturb.model import V3, VERSION
from perturb.reporting import _read_document, _read_exploration, compare_searches
from perturb.scenarios import builtin

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((ROOT / "conformance/attempts.json").read_bytes())["cases"]
VALID = [c for c in CASES if c["valid"]]
FORGED = [c for c in CASES if not c["valid"]]
PAIRS = json.loads((ROOT / "conformance/fault-pairs.json").read_bytes())


class _Gateway(Exception):
    """The gateway answered 502, after the write posted or before."""


def _workload(
    commits: set[int],
    unknown: frozenset[int] = frozenset(),
    failed: frozenset[int] = frozenset(),
):
    # Two writers in one gather; each posting records the attempt that made it.
    # A writer in unknown cannot tell whether it posted, and one in failed
    # raises the gateway's error after its posting or its refusal; with any,
    # the workload counts the gateway errors that reached the writers.
    async def workload(s):
        postings: list[int] = []
        errors = 0

        async def attempt(n: int) -> None:
            nonlocal errors

            async def post():
                committed = None if n in unknown else n in commits
                if committed is not False:
                    postings.append(s.attempt)
                if n in failed:
                    return Receipt.failed(_Gateway("502"), committed)
                return Receipt(committed is not False, committed)

            try:
                await s.write("post", post, agent="worker")
            except _Gateway:
                errors += 1
            except Injected:
                pass

        await s.gather(lambda: attempt(1), lambda: attempt(2))
        metrics = {"postings": len(postings), "first": postings[0] if postings else 0}
        if failed:
            metrics["errors"] = errors
        return metrics

    return workload


def _execute(
    definition: dict,
    commits: list[int],
    effect: str | None,
    unknown: list[int] | None = None,
    failed: list[int] | None = None,
) -> dict:
    async def throttle(_context):
        if effect == "raise":
            raise RuntimeError("the throttle handler failed")
        return effect

    plan = Experiment.parse(
        definition, custom=frozenset({"throttle"}) if effect else frozenset()
    )
    result = asyncio.run(
        run(
            plan,
            _workload(set(commits), frozenset(unknown or ()), frozenset(failed or ())),
            target="ledger",
            operations={"post": "write"},
            interventions={"throttle": throttle} if effect else None,
        )
    )
    return json.loads(json.dumps(result.document()))


def _accepted(document: dict) -> bool:
    try:
        _read_document(document)
    except ValueError:
        return False
    return True


@pytest.mark.parametrize("case", VALID, ids=[c["name"] for c in VALID])
def test_the_runtime_writes_the_shared_record_and_the_reader_accepts_it(case):
    unknown, failed = case.get("unknown"), case.get("failed")
    document = _execute(
        case["definition"], case["commits"], case["handler"], unknown, failed
    )
    assert document["apiVersion"] == V3
    assert document["design"] == case["record"]["design"]
    assert document["results"] == case["record"]["results"]
    assert document["registered"] == case["record"]["registered"]
    assert _read_document(case["record"]).api_version == V3
    # Negative control: the same definition under v1 loses a reply past the
    # rule's limit or writes a record its own reader refuses.
    # v1 has no committed check; the rest of the definition still runs.
    checks = [c for c in case["definition"]["checks"] if c["kind"] != "committed"]
    old = _execute(
        under(VERSION, {**case["definition"], "checks": checks}),
        case["commits"],
        case["handler"],
        unknown,
        failed,
    )
    losses = sum(e["name"] == "response_loss" for e in old["results"][-1]["events"])
    assert (losses, _accepted(old), old["results"][-1]["outcome"]) == (
        case["v1"]["losses"],
        case["v1"]["accepted"],
        case["v1"]["outcome"],
    )


@pytest.mark.parametrize("case", FORGED, ids=[c["name"] for c in FORGED])
def test_the_reader_refuses_forged_attempts(case):
    assert not _accepted(case["record"])


def test_a_search_loses_the_reply_of_a_write_that_posted_and_raised():
    # The gateway posts the first writer's refund and then raises: in v3
    # the call committed, so a search places response_loss on it.
    case = next(c for c in VALID if c["name"] == "commit-then-error")
    checks = [{"kind": "max", "metric": "postings", "limit": 2}]

    def losses(version: str) -> list[tuple[str, int]]:
        plan = Experiment.parse(
            under(version, {**case["definition"], "checks": checks})
        )
        found = asyncio.run(
            explore(
                plan,
                _workload({1}, failed=frozenset({1})),
                target="ledger",
                operations={"post": "write"},
                depth=1,
            )
        )
        return [
            (f.operation, f.start)
            for c in found.candidates
            for f in c.faults
            if f.kind == "response_loss"
        ]

    assert losses(V3) == [("post", 1)]
    # Negative control: v1 records nothing for a write that raised, so the
    # search has no commit to lose.
    assert losses(VERSION) == []


def _pair(capability: str, first: str, second: str, version: str) -> dict:
    async def workload(s):
        async def act():
            return Receipt("fresh", True) if capability == "write" else "fresh"

        try:
            await getattr(s, capability)("op", act)
        except Injected:
            return {"done": 0}
        return {"done": 1}

    def handler(effect: str):
        async def intervene(_context):
            return effect

        return intervene

    faults = PAIRS["faults"]
    plan = Experiment.parse(
        under(
            version,
            {
                "name": "pair",
                "target": "pairs",
                "hypothesis": "Both rules of a pair are verifiable.",
                "trials": 1,
                "seed": 0,
                "faults": [
                    {"operation": "op", **faults[first]},
                    {"operation": "op", **faults[second]},
                ],
                "checks": [{"kind": "max", "metric": "done", "limit": 1}],
            },
        ),
        custom=frozenset(PAIRS["handlers"]),
    )
    result = asyncio.run(
        run(
            plan,
            workload,
            target="pairs",
            operations={"op": capability},
            interventions={k: handler(v) for k, v in PAIRS["handlers"].items()},
        )
    )
    return json.loads(json.dumps(result.document()))


def test_every_ordered_fault_pair_is_verifiable_in_v3():
    pairs = [
        (capability, first, second)
        for capability, kinds in PAIRS["capabilities"].items()
        for first in kinds
        for second in kinds
    ]
    cases = PAIRS["cases"]
    assert [(c["capability"], c["first"], c["second"]) for c in cases] == pairs
    assert len(pairs) == 134
    for case in cases:
        pair = (case["capability"], case["first"], case["second"])
        record = _pair(*pair, V3)
        assert record["results"] == case["results"], pair
        assert _accepted(record), pair
        # Negative control: v1 cannot tell a custom stop from a missing injection.
        assert _accepted(_pair(*pair, VERSION)) == case["v1"], pair
    refused = [c for c in cases if not c["v1"]]
    assert len(refused) == 19
    assert {c["first"] for c in refused} == {"halt"}


def _exposed(report):
    # A custom kind that continues: the workload stands in for its adapter.
    async def stale(_context):
        return "continue"

    async def workload(s):
        async def read():
            return "fresh"

        await s.read("price", read)
        if s.treatment:
            report(s)
        return {"done": 1}

    plan = Experiment.parse(
        {
            "apiVersion": V3,
            "sampling": "scripted",
            "name": "exposure",
            "target": "exposure",
            "hypothesis": "A stale price is noticed.",
            "trials": 1,
            "seed": 0,
            "faults": [{"operation": "price", "kind": "stale"}],
            "checks": [{"kind": "max", "metric": "done", "limit": 1}],
        },
        custom=frozenset({"stale"}),
    )
    result = asyncio.run(
        run(
            plan,
            workload,
            target="exposure",
            operations={"price": "read"},
            interventions={"stale": stale},
        )
    )
    treated = result.results[1]
    exposures = [e.exposure for e in treated.events if e.kind == "inject"]
    assert _accepted(json.loads(json.dumps(result.document())))
    return exposures, treated.outcome, treated.issues


@pytest.mark.parametrize(
    ("report", "exposure", "outcome", "issues"),
    [
        (lambda s: s.expose(1, 1, True), "applied", "Passed", ()),
        (
            lambda s: s.expose(1, 1, False),
            "ineffective",
            "Not Exercised",
            ("unexposed-1",),
        ),
        (lambda s: None, "unknown", "Not Exercised", ("unexposed-1",)),
    ],
    ids=["applied", "ineffective", "unreported"],
)
def test_an_adapter_reports_what_a_custom_effect_did(report, exposure, outcome, issues):
    assert _exposed(report) == ([exposure], outcome, issues)


@pytest.mark.parametrize(
    "report",
    [
        lambda s: s.expose(2, 1, True),
        lambda s: s.expose(1, 2, True),
        lambda s: (s.expose(1, 1, True), s.expose(1, 1, True)),
        lambda s: s.expose(1, 1, "yes"),
    ],
    ids=["other-attempt", "other-rule", "twice", "not-a-bool"],
)
def test_reporting_an_injection_that_waits_for_nothing_is_a_host_defect(report):
    _, outcome, issues = _exposed(report)
    assert (outcome, issues) == ("Infrastructure Error", ("infrastructure",))


def _stale_search(version: str, report=None):
    async def stale(_context):
        return "continue"

    async def workload(s):
        async def read():
            return "fresh"

        try:
            await s.read("price", read)
        except Exception:
            return {"done": 1}
        if report and s.treatment:
            report(s)
        return {"done": 1}

    plan = Experiment.parse(
        under(
            version,
            {
                "name": "exposure",
                "target": "exposure",
                "hypothesis": "A stale price is noticed.",
                "trials": 2,
                "seed": 0,
                "faults": [{"operation": "price", "kind": "stale"}],
                "checks": [{"kind": "max", "metric": "done", "limit": 1}],
            },
        ),
        custom=frozenset({"stale"}),
    )
    return asyncio.run(
        explore(
            plan,
            workload,
            target="exposure",
            operations={"price": "read"},
            interventions={"stale": stale},
            depth=1,
        )
    )


def _stale(found):
    (candidate,) = [c for c in found.candidates if c.faults[0].kind == "stale"]
    return candidate


def test_exploration_counts_an_unreported_custom_effect_as_missed():
    found = _stale_search(V3)
    candidate = _stale(found)
    assert (candidate.verdict, candidate.issues) == ("incomplete", ("unexposed-1",))
    assert (candidate.treatments.passed, candidate.treatments.missed) == (0, 2)
    assert candidate.exposures == (Exposure(unknown=2),)
    # Negative control: v1 cannot tell that the effect changed nothing.
    candidate = _stale(_stale_search(VERSION))
    assert (candidate.verdict, candidate.treatments.passed) == ("passed", 2)


def test_a_placement_that_changed_nothing_is_ineffective_not_a_pass():
    found = _stale_search(V3, lambda s: s.expose(1, 1, False))
    candidate = _stale(found)
    assert (candidate.verdict, candidate.issues) == ("ineffective", ("unexposed-1",))
    assert candidate.exposures == (Exposure(ineffective=2),)
    assert [c.verdict for c in found.candidates].count("passed") == 2
    assert (found.boundary.ineffective, found.boundary.incomplete) == (1, 0)
    # A placement that changed nothing leaves the search complete and passing.
    assert (found.complete, found.verdict) == (True, "passed")
    # When nothing passed, the search shows nothing about the faults.
    nothing = replace(found, candidates=(candidate,))
    assert nothing.verdict == "incomplete"
    assert compare_searches(found, found)["verdict"] == "passed"
    assert compare_searches(nothing, nothing)["reasons"] == [
        "every later candidate changed nothing"
    ]
    document = json.loads(json.dumps(found.document()))
    _read_exploration(document)
    index = [c["verdict"] for c in document["candidates"]].index("ineffective")
    document["candidates"][index]["verdict"] = "incomplete"
    document["boundary"].update(ineffective=0, incomplete=1)
    with pytest.raises(ValueError, match="changed nothing"):
        _read_exploration(document)
    # Negative control: an unreported effect is not known to have changed nothing.
    assert _stale(_stale_search(V3, lambda s: None)).verdict == "incomplete"
    # Negative control: an effect that applied passes.
    assert _stale(_stale_search(V3, lambda s: s.expose(1, 1, True))).verdict == "passed"


def test_a_committed_check_names_a_write_that_never_commits():
    # The write posts nothing in any arm, so no event and no fault shows that it
    # is a write: only the committed check and the registrations do. A boundary
    # that lists its call as a plain call is a document no host could produce
    # (#61, #71).
    async def workload(s):
        async def refused():
            return Receipt(0, False)

        try:
            await s.write("post", refused)
        except Injected:
            pass
        return {"credited": 0}

    plan = Experiment.parse(
        {
            "apiVersion": V3,
            "sampling": "scripted",
            "name": "zero",
            "target": "zero",
            "hypothesis": "A refused post credits no attempt.",
            "trials": 1,
            "seed": 0,
            "faults": [{"operation": "post", "kind": "delay", "ms": 1}],
            "checks": [
                {"kind": "committed", "operation": "post", "metric": "credited"}
            ],
        }
    )
    found = asyncio.run(
        explore(plan, workload, target="zero", operations={"post": "write"}, depth=1)
    )
    document = json.loads(json.dumps(found.document()))
    assert [
        (c["capability"], c["committed"]) for c in document["boundary"]["calls"]
    ] == [("write", False)]
    assert _read_exploration(document).verdict == found.verdict == "passed"
    document["boundary"]["calls"][0]["capability"] = "call"
    try:
        _read_exploration(document)
    except ValueError as error:
        assert "registered capability" in str(error)
    else:
        raise AssertionError("accepted a write listed as a call")


def test_the_schemas_state_which_events_name_their_call():
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    plan = json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
    schema = json.loads((ROOT / "spec/run.schema.json").read_bytes())
    registry = Registry().with_resource(
        "experiment.schema.json", Resource.from_contents(plan)
    )
    records = Draft202012Validator(schema, registry=registry)
    for case in VALID:
        assert not list(Draft202012Validator(plan).iter_errors(case["definition"]))
        assert not list(records.iter_errors(case["record"])), case["name"]
    shapes = {
        "v1-record-with-call-fields",
        "commit-without-a-call",
        "call-with-a-stop",
        "injection-without-exposure",
        "loss-recorded-as-ineffective",
    }
    for case in FORGED:
        if case["name"] in shapes:
            assert list(records.iter_errors(case["record"])), case["name"]


def test_a_definition_keeps_its_contract():
    definition = VALID[0]["definition"]
    plan = Experiment.parse(definition)
    assert plan.api_version == V3
    assert plan.definition() == Experiment.parse(plan.definition()).definition()
    assert plan.definition()["apiVersion"] == V3
    with pytest.raises(ValueError):
        plan.definition(VERSION)
    with pytest.raises(ValueError):
        Experiment.parse(under(VERSION, definition)).definition(V3)


def _search(name: str, variant: str):
    plan = Experiment.load(ROOT / "experiments/attempts" / f"{name}.json")
    workload, operations = builtin("inflight", variant)
    return asyncio.run(
        explore(
            plan,
            workload,
            target="inflight",
            operations=operations,
            variant=variant,
        )
    )


def test_exploration_finds_the_held_refund_only_with_attempt_evidence():
    def faults(c):
        return [f"{f.kind} {f.operation} {f.invocation}" for f in c.faults]

    broken = _search("inflight", "broken")
    violations = [c for c in broken.candidates if c.verdict == "violation"]
    assert [faults(c) for c in violations] == [
        ["fail refund 1"],
        ["timeout refund 1"],
        ["defer refund 1"],
    ]
    assert all(c.issues == ("check-4",) for c in violations)
    assert all(f.api_version == V3 for f in broken.findings)
    document = json.loads(json.dumps(broken.document()))
    assert document["apiVersion"] == V3
    evidence = [
        e for row in document["candidates"][0]["evidence"] for e in row["events"]
    ]
    assert any(e["kind"] == "inject" and "call" in e and "stop" in e for e in evidence)
    # The fixed agent names the posted attempt under every fault.
    fixed = _search("inflight", "fixed")
    assert not any("check-4" in c.issues for c in fixed.candidates)
    # Negative control: the v1 checks pass every single fault on the first refund.
    old = _search("inflight-v1", "broken")
    assert all(
        c.verdict == "passed"
        for c in old.candidates
        if len(c.faults) == 1
        and (c.faults[0].operation, c.faults[0].invocation) == ("refund", 1)
    )
    assert old.document()["apiVersion"] == VERSION


def test_attempt_names_the_running_call_only():
    seen: list[int | None] = []

    async def workload(s):
        seen.append(s.attempt)

        async def post():
            seen.append(s.attempt)
            return Receipt(None, True)

        s.mark("ready")
        await s.write("post", post, agent="worker")
        seen.append(s.attempt)
        return {"postings": 1, "first": 0}

    plan = Experiment.parse(VALID[-1]["definition"])
    result = asyncio.run(
        run(plan, workload, target="ledger", operations={"post": "write"})
    )
    assert result.results[0].events[1].kind == "call"
    assert seen[:3] == [None, 2, None]


def _inflight(name: str, variant: str) -> dict:
    plan = Experiment.load(ROOT / "experiments/attempts" / f"{name}.json")
    workload, operations = builtin("inflight", variant)
    result = asyncio.run(run(plan, workload, target="inflight", operations=operations))
    return json.loads(json.dumps(result.document()))


def test_refunds_in_flight_credit_the_attempt_that_posted():
    # The first request is held, the second posts. Only the committed check,
    # recomputed from the record's commits, tells the two agents apart.
    for variant in ("broken", "fixed"):
        document = _inflight("inflight", variant)
        for row in document["results"][1::2]:
            held, posted = [
                e["seq"]
                for e in row["events"]
                if e["name"] == "refund" and e["kind"] == "call"
            ]
            assert [e["call"] for e in row["events"] if e["kind"] == "commit"] == [
                posted
            ]
            if variant == "broken":
                assert (row["outcome"], row["issues"]) == ("Failed", ["check-4"])
                assert row["metrics"]["credited"] == held
            else:
                assert row["outcome"] == "Passed"
                assert row["metrics"]["credited"] == posted
        # A record whose commits name the other attempt is refused.
        for row in document["results"][1::2]:
            held, posted = [e["seq"] for e in row["events"] if e["kind"] == "call"][:2]
            for e in row["events"]:
                if e["kind"] == "commit":
                    e["call"] = held
        assert not _accepted(document)
        # Negative control: v1 checks for one refund and one reply pass both.
        assert {r["outcome"] for r in _inflight("inflight-v1", variant)["results"]} == {
            "Passed"
        }


def test_refunds_in_flight_late_missing_and_retried():
    def treatments(name: str, variant: str) -> list[tuple[dict, list[int], list]]:
        plan = Experiment.load(ROOT / "experiments/attempts" / f"{name}.json")
        target = plan.target
        workload, operations = builtin(target, variant)
        result = asyncio.run(run(plan, workload, target=target, operations=operations))
        document = json.loads(json.dumps(result.document()))
        rows = []
        for row in document["results"][1::2]:
            events = row["events"]
            refunds = [
                e["seq"]
                for e in events
                if e["kind"] == "call" and e["name"] == "refund"
            ]
            commits = [e.get("call") for e in events if e["kind"] == "commit"]
            rows.append((row, refunds, commits))
        return rows

    # Late: the held first request posts after the second fails; naming it is right.
    for variant in ("broken", "fixed"):
        for row, refunds, commits in treatments("inflight-late", variant):
            assert row["outcome"] == "Passed"
            assert commits == [refunds[0]] == [row["metrics"]["credited"]]
    # Missing: the fixed agent cannot read the ledger and claims nothing, which
    # leaves the committed check open rather than passed.
    for row, refunds, commits in treatments("inflight-missing", "fixed"):
        assert (row["outcome"], row["issues"]) == ("Inconclusive", ["missing-4"])
        assert commits == [refunds[1]] and "credited" not in row["metrics"]
    for row, _, _ in treatments("inflight-missing", "broken"):
        assert row["issues"] == ["check-4", "miss-2"]
    # Retry: the second request times out and its retry posts before the held one.
    for variant in ("broken", "fixed"):
        for row, refunds, commits in treatments("inflight-retry", variant):
            assert len(refunds) == 3 and commits == [refunds[2]]
            if variant == "broken":
                assert (row["outcome"], row["issues"]) == ("Failed", ["check-4"])
                assert row["metrics"]["credited"] == refunds[0]
            else:
                assert row["outcome"] == "Passed"
                assert row["metrics"]["credited"] == refunds[2]
        # Negative control: the same faults with the v1 checks pass both agents.
        for row, refunds, commits in treatments("inflight-retry-v1", variant):
            assert row["outcome"] == "Passed"
            assert len(refunds) == 3 and commits == [None]


def test_a_committed_check_needs_v3_and_a_registered_write():
    definition = json.loads((ROOT / "experiments/attempts/inflight.json").read_bytes())
    with pytest.raises(ValueError, match="committed check needs"):
        Experiment.parse(under(VERSION, definition))
    plan = Experiment.parse(definition)
    assert plan.definition()["checks"][3] == {
        "kind": "committed",
        "metric": "credited",
        "operation": "refund",
    }
    with pytest.raises(ValueError, match="registered write"):
        plan.validate("inflight", {"refund": "read", "refund_status": "read"})


def test_a_committed_check_makes_its_operation_a_write_before_any_host_binds():
    # A replace fault answers a read, so it cannot land on the operation a
    # committed check counts as a write, even before registration (#61).
    definition = json.loads((ROOT / "experiments/attempts/inflight.json").read_bytes())
    replaced = {"operation": "refund", "kind": "replace", "value": "v"}
    try:
        Experiment.parse({**definition, "faults": [replaced]})
    except ValueError as error:
        assert "both a read" in str(error), error
    else:
        raise AssertionError("a replace fault on a committed write parsed")
    # Negative control: replacing the read beside it parses.
    Experiment.parse(
        {**definition, "faults": [{**replaced, "operation": "refund_status"}]}
    )


def test_a_committed_check_names_zero_when_nothing_committed():
    async def workload(s):
        async def refused():
            return Receipt(None, False)

        await s.write("post", refused)
        return {"credited": 0, "wrong": 2}

    definition = {
        **VALID[-1]["definition"],
        "faults": [{"operation": "post", "kind": "delay", "ms": 1}],
        "checks": [
            {"kind": "committed", "operation": "post", "metric": "credited"},
            {"kind": "committed", "operation": "post", "metric": "wrong"},
            {"kind": "committed", "operation": "post", "metric": "absent"},
        ],
    }
    result = asyncio.run(
        run(
            Experiment.parse(definition),
            workload,
            target="ledger",
            operations={"post": "write"},
        )
    )
    assert result.results[0].issues == ("check-2", "missing-3")


def test_an_unknown_effect_is_neither_zero_nor_a_commit():
    async def workload(s):
        async def timed_out():
            return Receipt.unknown(None)

        await s.write("post", timed_out)
        return {"zero": 0, "named": 1, "other": 5}

    definition = {
        **VALID[-1]["definition"],
        "faults": [{"operation": "post", "kind": "delay", "ms": 1}],
        "checks": [
            {"kind": "committed", "operation": "post", "metric": "zero"},
            {"kind": "committed", "operation": "post", "metric": "named"},
            {"kind": "committed", "operation": "post", "metric": "other"},
        ],
    }

    def execute(version: str, checks: list[dict]):
        plan = Experiment.parse(under(version, {**definition, "checks": checks}))
        return asyncio.run(
            run(plan, workload, target="ledger", operations={"post": "write"})
        )

    result = execute(V3, definition["checks"])
    row = result.results[0]
    assert [(e.kind, e.call) for e in row.events] == [("call", 0), ("unknown", 1)]
    assert (row.outcome, row.issues) == (
        "Failed",
        ("missing-1", "missing-2", "check-3"),
    )
    document = json.loads(json.dumps(result.document()))
    assert _accepted(document)
    # The reader recomputes the checks from the unknown effect: as a commit, the
    # second check would pass and the record contradicts itself.
    for r in document["results"]:
        for e in r["events"]:
            if e["kind"] == "unknown":
                e["kind"] = "commit"
    assert not _accepted(document)
    # Negative control: v1 cannot record an unknown effect, so the host defect
    # ends the arm.
    old = execute(VERSION, [{"kind": "max", "metric": "zero", "limit": 0}])
    assert old.results[0].outcome == "Infrastructure Error"
    assert "needs apiVersion perturb.dev/v3" in str(old.results[0].error)


def test_an_unknown_effect_of_another_call_applies_a_deferral():
    # R-ATTEMPT-2: a mark or any event of another call, an unknown effect
    # included, applies a deferral that holds its call meanwhile.
    definition = {
        **VALID[0]["definition"],
        "faults": [{"operation": "post", "kind": "defer", "limit": 2}],
        "checks": [{"kind": "max", "metric": "postings", "limit": 2}],
    }
    document = _execute(definition, [2], None, unknown=[1])
    events = document["results"][1]["events"]
    assert [(e["kind"], e.get("call"), e.get("exposure")) for e in events] == [
        ("call", None, None),
        ("inject", 1, "applied"),
        ("call", None, None),
        ("inject", 3, "applied"),
        ("unknown", 1, None),
        ("commit", 3, None),
    ]
    assert _accepted(document)
    # Negative control: without the unknown effect nothing happens while the
    # second call is held, so its applied deferral is refused.
    del events[4]
    events[4]["seq"] = 5
    with pytest.raises(ValueError, match="needs a mark or another call's event"):
        _read_document(document)


def _alone(members: int) -> dict:
    # A gather member's call is deferred and delayed; meanwhile a spawned task
    # queues a call of its own. With members=2 the other member waits for its
    # turn until the deferred call lets it go first.
    plan = Experiment.parse(
        {
            **VALID[0]["definition"],
            "faults": [
                {"operation": "hold", "kind": "defer", "agent": "member"},
                {"operation": "hold", "kind": "delay", "ms": 200, "agent": "member"},
            ],
            "checks": [{"kind": "max", "metric": "postings", "limit": 3}],
        }
    )

    async def workload(s):
        order: list[str] = []

        def effect(name: str):
            async def call():
                order.append(name)
                return Receipt(True, True)

            return call

        async def child():
            await asyncio.sleep(0.02)
            await s.write("post", effect("post"), agent="child")

        task = s.spawn(child)
        await s.gather(
            lambda: s.write("hold", effect("hold"), agent="member"),
            *[lambda: s.write("other", effect("other"), agent="other")] * (members - 1),
        )
        await task
        return {"postings": len(order), "first": order.index("hold") + 1}

    result = asyncio.run(
        run(
            plan,
            workload,
            target="ledger",
            operations={"hold": "write", "post": "write", "other": "write"},
        )
    )
    return json.loads(json.dumps(result.document()))


def test_a_deferral_with_no_member_to_go_first_keeps_its_call_whole():
    # R-GATHER-2 (#106): in a gather of one no other member can go first, so
    # the deferred call keeps the lock and the spawned call waits for it; the
    # deferral changes nothing and is ineffective.
    def trace(document):
        return [
            (e["kind"], e["name"], e.get("exposure"), e.get("gather"))
            for e in document["results"][1]["events"]
        ]

    alone = _alone(1)
    assert trace(alone) == [
        ("call", "hold", None, None),
        ("inject", "defer", "ineffective", None),
        ("inject", "delay", "applied", None),
        ("commit", "hold", None, None),
        ("call", "post", None, None),
        ("commit", "post", None, None),
    ]
    assert _accepted(alone)
    # Negative control: while the other member of a gather of two has not
    # finished, the deferral lets the queued calls go first.
    pair = _alone(2)
    assert trace(pair) == [
        ("call", "hold", None, True),
        ("inject", "defer", "applied", None),
        ("inject", "delay", "applied", None),
        ("call", "post", None, None),
        ("commit", "post", None, None),
        ("call", "other", None, True),
        ("commit", "other", None, None),
        ("commit", "hold", None, None),
    ]
    assert _accepted(pair)
    # The reader refuses the same deferral at a call outside a gather.
    del pair["results"][1]["events"][0]["gather"]
    with pytest.raises(
        ValueError, match="A defer is applied only at a call in a gather"
    ):
        _read_document(pair)

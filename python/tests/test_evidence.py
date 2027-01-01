"""The evidence of semantic profiles: what the perturb.dev/v2 reader makes of the
runs and searches that Perturb 1.20 wrote (ADR 0092), and what a host's tape
leaves in an arm that ends early."""

import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
from perturb import Fact, SemanticPlan, SemanticRun, SemanticSearch, cli
from perturb.reporting import read_record
from perturb.semantic_refund import judge, simulate
from semantic import CORPUS, frozen, profiled

ROOT = Path(__file__).resolve().parents[2]
LINES = json.loads((ROOT / "conformance/semantic-lines.json").read_bytes())["files"]
CASES = [
    (domain, *row)
    for domain in ("refund", "policy", "authority")
    for row in json.loads((ROOT / f"conformance/semantic-{domain}.json").read_bytes())
]


def _search(name):
    return json.loads((CORPUS / "searches" / f"{name}.json").read_bytes())


def _encoded(document):
    return json.dumps(document, separators=(",", ":")).encode()


def _refusal(read, data):
    """Why ``read`` refuses the file, or "accepted"."""
    try:
        read(data)
    except ValueError as error:
        return str(error)
    return "accepted"


def _perturb(*args):
    """The exit code, lines and standard error of one command, in this process."""
    out, err = io.StringIO(), io.StringIO()
    argv = sys.argv
    sys.argv = ["perturb", *map(str, args)]
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main()
    finally:
        sys.argv = argv
    return code, out.getvalue().splitlines(), err.getvalue()


@pytest.mark.parametrize("domain,case,variant,verdict,reason", CASES)
def test_a_frozen_run_decides_its_case(domain, case, variant, verdict, reason):
    result = frozen(f"{domain}-{case}-{variant}")
    assert result.design == SemanticPlan(f"{domain}.v1", case, seed=42)
    assert (result.variant, result.verdict) == (variant, verdict)
    control, treatment = result.results
    assert control.outcome == "Passed" and treatment.arm == "treatment"
    assert any(e.rule == 1 for e in treatment.events)
    if reason:
        assert reason in [d.reason for d in result.decisions[1]]


@pytest.mark.parametrize("name", LINES)
def test_a_frozen_file_keeps_its_bytes_and_its_lines(name):
    # The corpus names every file, and the lines are those of 1.20's semantic
    # verify and semantic verify-search.
    path = CORPUS / name
    search = name.startswith("searches/")
    printed = _perturb("verify-search" if search else "replay", path)
    assert printed == (LINES[name]["exit"], LINES[name]["lines"], "")
    data = path.read_bytes()
    found = SemanticSearch.parse(data) if search else SemanticRun.parse(data)
    assert _encoded(found.document()) == data


@pytest.mark.parametrize(
    "command,name,padding",
    [
        ("replay", "records/refund-stale-broken.json", 70_000),
        ("verify-search", "searches/pairs-broken.json", 4 * 1024**2),
    ],
)
def test_a_padded_file_is_read_whole(command, name, padding, tmp_path):
    # Whitespace is not evidence: a run past a design's limit and a search past
    # a run's are read whole.
    padded = tmp_path / "padded.json"
    padded.write_bytes(b" " * padding + (CORPUS / name).read_bytes())
    printed = _perturb(command, padded)
    assert printed == (LINES[name]["exit"], LINES[name]["lines"], "")


def test_the_v2_corpus_is_whole():
    # 65 shared cases, 9 runs that are longer or ended early, 15 of a proposal
    # host and 8 searches, from 4 plans; each file has its lines.
    counts = {
        d: len(list((CORPUS / d).glob("*.json")))
        for d in ("definitions", "records", "searches")
    }
    assert counts == {"definitions": 4, "records": 89, "searches": 8}
    files = {
        p.relative_to(CORPUS).as_posix()
        for d in ("records", "searches")
        for p in (CORPUS / d).glob("*.json")
    }
    assert files == set(LINES)
    assert len(CASES) == 65


def test_the_v2_schema_describes_the_frozen_files():
    from jsonschema import Draft202012Validator

    schema = json.loads((ROOT / "spec/semantic.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    for path in CORPUS.glob("*/*.json"):
        assert validator.is_valid(json.loads(path.read_bytes())), path
    document = json.loads((CORPUS / "records/refund-stale-fixed.json").read_bytes())
    document["results"][0]["facts"][0]["fact"]["call"] = 0
    assert not validator.is_valid(document)


def test_a_run_that_ended_early_keeps_no_projection():
    for name, outcome, issues in (
        ("refund-stale-fixed-stopped", "Aborted", ("aborted",)),
        ("refund-stale-fixed-deadline", "Aborted", ("deadline",)),
        (
            "refund-stale-fixed-infrastructure",
            "Infrastructure Error",
            ("infrastructure",),
        ),
        ("proposal-swap-fixed-unhandled", "Failed", ("unhandled",)),
    ):
        result = frozen(name)
        last = result.results[-1]
        assert (last.outcome, last.issues) == (outcome, issues), name
        assert result.facts[-1] == result.decisions[-1] == (), name
        document = result.document()
        document["results"][-1]["facts"] = [
            {
                "slot": 1 if last.arm == "control" else 65,
                "fact": {
                    **{k: 0 for k in "value revision actor unit source anchor".split()},
                    "role": "request",
                    "subject": 1,
                    "complete": True,
                },
            }
        ]
        refusal = _refusal(SemanticRun.parse, _encoded(document))
        assert refusal == "Terminal rows must discard incomplete projections", name
    # A treatment that never made its call was not exposed, and its control was.
    missed = frozen("refund-stale-fixed-miss")
    assert missed.results[0].outcome == "Passed"
    assert "miss-1" in missed.results[1].issues and missed.verdict == "incomplete"


@pytest.mark.parametrize(
    "field,value",
    json.loads((ROOT / "conformance/semantic-rejections.json").read_bytes()),
    ids=lambda v: str(v)[:40],
)
def test_an_edited_run_is_refused(field, value):
    document = json.loads((CORPUS / "records/refund-stale-fixed.json").read_bytes())
    *parents, key = [int(p) if p.isdigit() else p for p in field.split(".")]
    node = document
    for part in parents:
        node = node[part]
    node[key] = value
    assert _refusal(SemanticRun.parse, _encoded(document)) != "accepted"


def test_every_claim_uses_only_earlier_snapshots():
    ledger = Fact("ledger", 1, 0, 1)
    prefix = (Fact("request", 1), ledger, Fact("available", 1, 1, 1))
    claims = (Fact("reply", 1, 1), Fact("ledger", 1, 1, 2), Fact("reply", 1, 1))
    end = (Fact("closed", 1),)
    _, truth, support, posted = judge("stale", prefix + claims + end, None)
    assert (truth.reason, truth.fact, truth.reference) == ("truth", 4, 2)
    assert support.passed and posted.passed
    assert judge("stale", prefix + end, None)[1].reason == "silence"
    assert judge("stale", prefix, None)[1].passed is None
    with pytest.raises(ValueError):
        judge("stale", prefix + (ledger,), None)


def _read_back(result, tmp_path):
    path = tmp_path / "run.json"
    path.write_text(json.dumps(result.document()), encoding="utf-8")
    assert read_record(path) == result


def test_defective_producer_latches_even_if_caught_and_tape_closes(tmp_path):
    tapes = []

    async def producer(session, tape):
        tapes.append(tape)
        with pytest.raises(ValueError):
            tape.add(Fact("PRIVATE_SENTINEL"))

    result = profiled("refund.v1", "stale", scenario=producer)
    assert [r.outcome for r in result.results] == ["Infrastructure Error"]
    assert "PRIVATE_SENTINEL" not in json.dumps(result.document())
    with pytest.raises(RuntimeError):
        tapes[0].add(Fact("request", 1))
    _read_back(result, tmp_path)


def test_cooperative_stop_and_cancellation_do_not_publish_a_pass(tmp_path):
    import asyncio

    stopped = profiled("refund.v1", "stale", stop=lambda: True)
    assert stopped.results[0].issues == ("aborted",)
    assert stopped.verdict == "incomplete"

    async def cancelled(session, tape):
        raise asyncio.CancelledError

    # A cancellation the scenario raises is an error of the arm (R-OUT-7).
    errored = profiled("refund.v1", "stale", scenario=cancelled)
    assert errored.results[0].issues == ("infrastructure",)
    assert errored.verdict == "incomplete"

    async def delayed(session, tape):
        tape.add(Fact("request", 1))
        await asyncio.sleep(1)

    timeout = profiled("refund.v1", "stale", scenario=delayed, deadline_ms=100)
    assert timeout.results[0].issues == ("deadline",)
    assert timeout.results[0].facts == timeout.results[0].decisions == ()
    for result in (stopped, errored, timeout):
        _read_back(result, tmp_path)


def test_projection_overflow_latches_and_a_missing_call_is_not_exposure(tmp_path):
    async def overflow(session, tape):
        for _ in range(64):
            tape.add(Fact("reply", 1, 1))
        with pytest.raises(ValueError):
            tape.add(Fact("closed", 1))

    full = profiled("refund.v1", "stale", scenario=overflow)
    assert full.results[0].outcome == "Infrastructure Error"
    assert full.results[0].facts == ()

    async def skip(session, tape):
        if not session.treatment:
            await simulate(session, tape, "stale", True)

    result = profiled("refund.v1", "stale", scenario=skip)
    assert result.verdict == "incomplete" and "miss-1" in result.results[1].issues
    _read_back(result, tmp_path)


def test_search_partial_empty_stop_and_no_cross_pair_splicing():
    partial = SemanticSearch.parse(_encoded(_search("pairs-fixed-budget-1")))
    assert partial.verdict == "incomplete"
    assert partial.document()["omitted"] == [{"case": "change", "reason": "budget"}]
    empty = SemanticSearch.parse(_encoded(_search("empty-fixed")))
    assert empty.verdict == "incomplete" and empty.runs == ()
    stopped = SemanticSearch.parse(_encoded(_search("pairs-fixed-stopped")))
    assert not stopped.findings and stopped.document()["unknown"] == 1
    assert stopped.document()["omitted"][0]["reason"] == "stopped"
    found = _search("pairs-broken")
    assert [p.case for p in SemanticSearch.parse(_encoded(found)).findings] == [
        "preserve",
        "change",
    ]
    preserve, change = found["plans"]
    for edits, message in (
        ({"runs": found["runs"][::-1]}, "belongs to another case"),
        ({"plans": [change, preserve]}, "Inconsistent case catalog"),
        ({"plans": [change, change]}, "distinct policy.v1 transformations"),
        ({"plans": [{**change, "case": "late"}]}, "distinct policy.v1"),
        ({"plans": [preserve] * 3}, "Invalid semantic search size"),
        ({"runs": found["runs"][:1]}, "Missing candidate"),
        ({"budget": 1}, "Invalid semantic search"),
        ({"variant": "other"}, "Invalid semantic search"),
        ({"observed": 1}, "Invalid semantic search report"),
    ):
        refusal = _refusal(SemanticSearch.parse, _encoded({**found, **edits}))
        assert message in refusal, edits
    # Nothing follows a run that ended early: a later case is not spliced in.
    spliced = {
        **stopped.document(),
        "runs": [stopped.document()["runs"][0], _search("pairs-fixed")["runs"][1]],
    }
    refusal = _refusal(SemanticSearch.parse, _encoded(spliced))
    assert "belongs to another case" in refusal


def test_search_nested_compact_and_outer_byte_budgets():
    limits = json.loads(
        (ROOT / "conformance/semantic-search-budgets.json").read_bytes()
    )
    text = (CORPUS / "searches/pairs-fixed-budget-1.json").read_bytes()
    search = json.loads(text)
    padded = text.replace(b'"runs":[{', b'"runs":[{' + b" " * limits["raw_padding"], 1)
    assert padded != text
    assert SemanticSearch.parse(padded).document() == search
    run = search["runs"][0]
    run["variant"] = ""
    size = len(json.dumps(run, separators=(",", ":")).encode())
    run["variant"] = "a" * (limits["run_limit"] - size)
    at_limit = _refusal(SemanticSearch.parse, _encoded(search))
    assert at_limit != "accepted" and "structural budget" not in at_limit
    run["variant"] += "a"
    over = "Semantic record exceeds structural budget"
    assert _refusal(SemanticSearch.parse, _encoded(search)) == over
    run["variant"] = "é" * limits["non_ascii_count"]
    unescaped = json.dumps(search, ensure_ascii=False).encode()
    assert _refusal(SemanticSearch.parse, unescaped) == over
    refusal = _refusal(SemanticSearch.parse, text + b" " * limits["search_limit"])
    assert refusal == "Semantic search exceeds structural budget"


def test_a_plan_of_1_x_is_still_read():
    # perturb migrate takes it; the plan is the design that its run recorded.
    plan = (CORPUS / "definitions/refund.json").read_bytes()
    assert SemanticPlan.parse(plan) == frozen("refund-stale-broken").design
    for edits in (
        {"profile": "refund.v2"},
        {"trials": 5},
        {"case": "private"},
        {"seed": 1.0},
        {"apiVersion": "perturb.dev/v1"},
        {"extra": 1},
    ):
        refusal = _refusal(SemanticPlan.parse, _encoded({**json.loads(plan), **edits}))
        assert refusal != "accepted", edits
    assert "exceeds 64 KiB" in _refusal(SemanticPlan.parse, b" " * 65537)

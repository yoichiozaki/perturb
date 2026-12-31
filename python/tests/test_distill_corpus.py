"""The prespecified offline reproduction corpus."""

import json
from pathlib import Path

from perturb.reporting import read_record

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "integrations/agents/distill-corpus.json"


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

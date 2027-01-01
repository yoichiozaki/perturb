"""stats.json, pool.json and comparison.json follow their schemas (#95)."""

import copy
import json
from dataclasses import replace
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from perturb import Registered
from perturb.engine import Trial
from perturb.reporting import _read_document, comparison, pool, report, report_pool
from perturb.reporting import statistics as stats
from referencing import Registry, Resource
from test_registered import _record
from test_sampling import VECTORS, _execute, _run
from test_statistics import TABLE_III, cells, record, suppressed

ROOT = Path(__file__).resolve().parents[2]


def _schema(name):
    return json.loads((ROOT / f"spec/{name}.schema.json").read_bytes())


REGISTRY = Registry().with_resource(
    "stats.schema.json", Resource.from_contents(_schema("stats"))
)
SCHEMAS = {
    name: Draft202012Validator(_schema(name), registry=REGISTRY)
    for name in ("stats", "pool", "comparison")
}


def _valid(name, document):
    SCHEMAS[name].validate(json.loads(json.dumps(document)))


def _errors(name, document):
    return list(SCHEMAS[name].iter_errors(json.loads(json.dumps(document))))


def _nothing_evaluated():
    control = Trial(1, "control", "Failed", ("check-1",), {"count": 2}, ())
    return replace(record(set(), 1), results=(control,))


def _statistics():
    yield from (stats(_run(case["name"])) for case in VECTORS["runs"])
    yield stats(record(set(), 100))
    yield stats(record(set(range(1, 11)), 10))
    yield stats(record(set(range(1, 11)), 10, varied=False))
    yield stats(suppressed(3, 7, 38))
    yield stats(_nothing_evaluated())


def _pools():
    for case in VECTORS["pools"]:
        if not case.get("refused"):
            runs = [
                _execute(case["changes"], case["variant"], seed)
                for seed in case["seeds"]
            ]
            yield pool(runs)
    no_tolerance = next(c for c in VECTORS["runs"] if c["name"] == "no-tolerance")
    yield pool([_execute(no_tolerance["changes"], "fixed", s) for s in (1, 2)])
    clean = [record(set(), 100, seed=seed) for seed in range(1, 6)]
    yield pool(clean, bound=500)
    yield pool(clean[:1], bound=100, confidence=9900)
    yield pool([*clean[:4], record({7}, 100, seed=5)], bound=500)
    yield pool([record(set(), 100, seed=s, varied=False) for s in (1, 2)], bound=500)
    chance = replace(clean[0].design.faults[0], chance=5000)
    drawn = [
        replace(r, design=replace(r.design, faults=(chance,), seed=s))
        for r, s in zip(clean, (7, 10007), strict=False)
    ]
    yield pool(drawn, bound=500)
    aborted = record(set(), 100)
    last = replace(aborted.results[-1], outcome="Aborted", issues=("deadline",))
    yield pool([replace(aborted, results=(*aborted.results[:-1], last))], bound=500)


def _comparisons():
    yield from (comparison(*cells(*table)) for table, _ in TABLE_III)
    yield comparison(*cells(40, 0, 8, 52))
    yield comparison(*cells(0, 0, 0, 5))
    flat = record(set(range(1, 11)), 10, varied=False)
    yield comparison(flat, record(set(), 10, varied=False))
    yield comparison(record(set(), 10, varied=False), flat)
    yield comparison(flat, flat)
    yield comparison(_nothing_evaluated(), record(set(), 1))
    yield comparison(suppressed(1, 3, 20), suppressed(8, 20, 20))
    yield comparison(suppressed(3, 7, 38), suppressed(4, 38, 38))
    yield comparison(
        [record(set(range(1, 11)), 10, seed=s) for s in (1, 2)],
        [record(set(), 10, seed=s) for s in (2, 3)],
    )
    for case in VECTORS["comparisons"]:
        yield comparison(
            _execute(case["changes"], "broken"), _execute(case["changes"], "fixed")
        )
    scripted = {"sampling": "scripted", "tolerance": None, "confidence": None}
    fixed = _execute(scripted, "fixed")
    short = replace(fixed, results=fixed.results[:-1])
    yield comparison(_execute(scripted, "broken"), short)
    before = _read_document(json.loads(_record("hold")))
    after = replace(
        before,
        registered=Registered({**before.registered.operations, "audit": "call"}, {}),
    )
    yield comparison(before, after)


def test_every_output_follows_its_schema(tmp_path):
    outputs = {
        "stats": list(_statistics()),
        "pool": list(_pools()),
        "comparison": list(_comparisons()),
    }
    for name, documents in outputs.items():
        for document in documents:
            _valid(name, document)
    # The outputs cover each branch the schemas condition on.
    found = outputs["stats"]
    assert {s["evaluated"] == 0 for s in found} == {True, False}
    assert {s["wilson95"] is None for s in found if s["evaluated"]} == {True, False}
    assurances = [p["assurance"] for p in outputs["pool"] if "assurance" in p]
    assert {a["reason"] for a in assurances} == {
        None,
        "failure",
        "attrition",
        "no_tolerance",
        "repeated_seed",
        "too_few",
        "uniform",
    }
    changes = outputs["comparison"]
    assert {(c["method"], c["verdict"]) for c in changes} >= {
        (None, "insufficient"),
        ("exact", "regressed"),
        ("exact", "improved"),
        ("exact", "unchanged"),
        ("exact", "insufficient"),
        ("newcombe", "regressed"),
        ("newcombe", "improved"),
        ("newcombe", "no_detectable_change"),
    }
    assert {c["paired"]["verdict"] for c in changes} == {
        "regressed",
        "improved",
        "unchanged",
        "no_detectable_change",
        "insufficient",
    }
    assert any("registered" in c for c in changes)
    # The files as the writers put them, v1 and v3alpha1 alike.
    for name in ("broken", "v1-broken"):
        report(_run(name), tmp_path / name)
        _valid("stats", json.loads((tmp_path / name / "stats.json").read_bytes()))
    runs = [_execute({"trials": 20}, "fixed", seed) for seed in (1, 2)]
    report_pool(runs, tmp_path / "pool", runs[::-1])
    for name in ("pool", "comparison"):
        _valid(name, json.loads((tmp_path / "pool" / f"{name}.json").read_bytes()))
    # What live runs of the reference agents wrote in each runtime.
    live = [
        path
        for path in sorted((ROOT / "integrations/agents/results").rglob("*.json"))
        if path.stem in SCHEMAS
    ]
    assert live
    for path in live:
        _valid(path.stem, json.loads(path.read_bytes()))


def _stats():
    return stats(record({1, 2}, 10))


def _pool():
    return pool([record(set(), 100, seed=s) for s in (1, 2)], bound=500)


def _comparison():
    return comparison(*cells(40, 0, 8, 52))


def _exact():
    flat = record(set(range(1, 11)), 10, varied=False)
    return comparison(flat, record(set(), 10, varied=False))


FORGERIES = [
    ("stats", _stats, "interval of three", {"wilson95": [0.1, 0.2, 0.3]}),
    ("stats", _stats, "interval of one", {"wilson95": [0.1]}),
    ("stats", _stats, "rate above one", {"failure_rate": 1.5}),
    ("stats", _stats, "nothing planned", {"planned": 0}),
    ("stats", _stats, "extra field", {"variance": 0.1}),
    (
        "stats",
        lambda: stats(_nothing_evaluated()),
        "a rate of nothing",
        {"failure_rate": 0},
    ),
    (
        "stats",
        lambda: stats(_nothing_evaluated()),
        "an interval of nothing",
        {"wilson95": [0, 1]},
    ),
    ("stats", _stats, "evaluated without a pattern", {"distinct": 0}),
    (
        "stats",
        lambda: stats(record(set(), 10)),
        "no failure, a rate",
        {"failure_rate": 0.1},
    ),
    (
        "stats",
        lambda: stats(record(set(), 10)),
        "no failure, a lower end",
        {"wilson95": [0.01, 0.3]},
    ),
    ("pool", _pool, "no record", {"runs": 0}),
    ("pool", _pool, "warnings reordered", {"warnings": ["attrition", "stopped_early"]}),
    ("pool", _pool, "warning repeated", {"warnings": ["attrition", "attrition"]}),
    ("pool", _pool, "unknown warning", {"warnings": ["slow"]}),
    ("pool", _pool, "statistics broken", {"statistics": {"wilson95": [0.5]}}),
    ("pool", _pool, "passed with a reason", {"assurance": {"reason": "too_few"}}),
    ("pool", _pool, "passed with a failure", {"assurance": {"failed": 1}}),
    (
        "pool",
        _pool,
        "violation without a failure",
        {"assurance": {"verdict": "violation"}},
    ),
    (
        "pool",
        _pool,
        "incomplete by a failure",
        {"assurance": {"verdict": "incomplete", "reason": "failure"}},
    ),
    (
        "pool",
        _pool,
        "a bound without a confidence",
        {"assurance": {"confidence": None}},
    ),
    (
        "pool",
        _pool,
        "no bound but too few",
        {
            "assurance": {
                "bound": None,
                "confidence": None,
                "required": None,
                "verdict": "incomplete",
                "reason": "too_few",
            }
        },
    ),
    (
        "pool",
        _pool,
        "a bound but no tolerance",
        {"assurance": {"verdict": "incomplete", "reason": "no_tolerance"}},
    ),
    ("comparison", _comparison, "unknown verdict", {"verdict": "worse"}),
    ("comparison", _comparison, "unknown method", {"method": "bayes"}),
    ("comparison", _comparison, "interval of three", {"newcombe95": [-1, 0, 1]}),
    ("comparison", _comparison, "difference below -1", {"difference": -1.5}),
    (
        "comparison",
        _comparison,
        "no method, a difference",
        {"method": None, "newcombe95": None, "verdict": "insufficient"},
    ),
    (
        "comparison",
        _comparison,
        "no method though both sides evaluated",
        {
            "method": None,
            "difference": None,
            "newcombe95": None,
            "verdict": "insufficient",
            "paired": {
                "pairs": 0,
                "both": 0,
                "before_only": 0,
                "after_only": 0,
                "neither": 0,
                "difference": None,
                "newcombe95": None,
                "mcnemar_p": None,
                "verdict": "insufficient",
            },
        },
    ),
    (
        "comparison",
        lambda: comparison(_nothing_evaluated(), record(set(), 1)),
        "a method without a side",
        {"method": "exact", "difference": 0, "verdict": "unchanged"},
    ),
    ("comparison", _comparison, "newcombe without an interval", {"newcombe95": None}),
    ("comparison", _comparison, "newcombe unchanged", {"verdict": "unchanged"}),
    (
        "comparison",
        _comparison,
        "no change outside the interval",
        {"newcombe95": [0.01, 0.2]},
    ),
    ("comparison", _comparison, "regressed below 0", {"verdict": "regressed"}),
    ("comparison", _exact, "exact with an interval", {"newcombe95": [-1, -0.5]}),
    ("comparison", _exact, "exact without change", {"verdict": "no_detectable_change"}),
    ("comparison", _exact, "improved upward", {"difference": 0.5}),
    ("comparison", _exact, "unchanged with a difference", {"verdict": "unchanged"}),
    (
        "comparison",
        _exact,
        "insufficient upward",
        {"verdict": "insufficient", "difference": 0.5},
    ),
    (
        "comparison",
        _exact,
        "exact pairs with a p-value",
        {"paired": {"mcnemar_p": 0.5}},
    ),
    (
        "comparison",
        _comparison,
        "newcombe pairs without a p-value",
        {"paired": {"mcnemar_p": None}},
    ),
    (
        "comparison",
        _comparison,
        "no pairs but a verdict",
        {
            "paired": {
                "pairs": 0,
                "both": 0,
                "before_only": 0,
                "after_only": 0,
                "neither": 0,
                "difference": None,
                "newcombe95": None,
                "mcnemar_p": None,
                "verdict": "improved",
            }
        },
    ),
    (
        "comparison",
        _comparison,
        "no pairs but counts",
        {
            "paired": {
                "pairs": 0,
                "both": 3,
                "before_only": 0,
                "after_only": 0,
                "neither": 0,
                "difference": None,
                "newcombe95": None,
                "mcnemar_p": None,
                "verdict": "insufficient",
            }
        },
    ),
    (
        "comparison",
        _comparison,
        "pairs regressed downward",
        {"paired": {"verdict": "regressed"}},
    ),
    (
        "comparison",
        _comparison,
        "pairs without a difference",
        {"paired": {"difference": None}},
    ),
    ("comparison", _comparison, "extra field", {"pooled": True}),
    (
        "comparison",
        _comparison,
        "registration of a fault kind",
        {
            "registered": {
                "added": {"operations": {}, "kinds": {"x": "fail"}},
                "removed": {"operations": {}, "kinds": {}},
            }
        },
    ),
]


def _merge(document, edit):
    for key, value in edit.items():
        if isinstance(value, dict) and isinstance(document.get(key), dict):
            _merge(document[key], value)
        else:
            document[key] = copy.deepcopy(value)
    return document


@pytest.mark.parametrize(
    "name, make, edit",
    [(n, m, e) for n, m, _, e in FORGERIES],
    ids=[f[2] for f in FORGERIES],
)
def test_the_schemas_refuse_what_no_writer_states(name, make, edit):
    document = json.loads(json.dumps(make()))
    # Negative control: the document is valid before the edit.
    assert _errors(name, document) == []
    assert _errors(name, _merge(document, edit)) != []


def _conditions(schema, path=()):
    """The paths of every allOf item in ``schema``."""
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "allOf":
                yield from ((*path, key, n) for n in range(len(value)))
            yield from _conditions(value, (*path, key))
    elif isinstance(schema, list):
        for n, value in enumerate(schema):
            yield from _conditions(value, (*path, n))


def test_every_condition_refuses_a_forgery_the_others_accept():
    # Each condition of the schemas is tested: without it, a forgery passes.
    documents = [
        (name, _merge(json.loads(json.dumps(make())), edit))
        for name, make, _, edit in FORGERIES
    ]
    schemas = {name: _schema(name) for name in SCHEMAS}
    conditions = [
        (name, path) for name in schemas for path in _conditions(schemas[name])
    ]
    assert len(conditions) == 16
    for name, path in conditions:
        weakened = copy.deepcopy(schemas)
        node = weakened[name]
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = True
        registry = Registry().with_resource(
            "stats.schema.json", Resource.from_contents(weakened["stats"])
        )
        validators = {
            n: Draft202012Validator(s, registry=registry) for n, s in weakened.items()
        }
        assert any(
            not list(validators[n].iter_errors(document)) for n, document in documents
        ), (name, path)


def test_the_written_fields_follow_the_order_of_the_schemas(tmp_path):
    # Canonical bytes write declared fields in the schema's order (ADR 0080).
    runs = [_execute({"trials": 20}, "fixed", seed) for seed in (1, 2)]
    report_pool(runs, tmp_path, runs[::-1])
    report(runs[0], tmp_path / "run")
    written = {
        name: json.loads((tmp_path / f"{name}.json").read_bytes())
        for name in ("pool", "comparison")
    }
    statistics = json.loads((tmp_path / "run" / "stats.json").read_bytes())
    order = {name: _schema(name) for name in SCHEMAS}
    pool_order, change_order = order["pool"], order["comparison"]["properties"]
    assert list(statistics) == list(order["stats"]["properties"])
    assert list(written["pool"]) == list(pool_order["properties"])
    assert list(written["pool"]["statistics"]) == list(order["stats"]["properties"])
    assert list(written["pool"]["assurance"]) == list(
        pool_order["$defs"]["assurance"]["properties"]
    )
    assert list(written["comparison"]) == list(change_order)
    for field in ("paired", "registered"):
        assert list(written["comparison"][field]) == list(
            change_order[field]["properties"]
        )


def test_copied_definitions_stay_equal():
    changes = _schema("changes")["$defs"]
    copied = _schema("comparison")["$defs"]
    assert copied["registrations"] == changes["registrations"]
    assert copied["label"] == changes["label"]
    assert _schema("pool")["$defs"]["assurance"]["properties"]["reason"]["enum"] == [
        None,
        "failure",
        "attrition",
        "no_tolerance",
        "repeated_seed",
        "too_few",
        "uniform",
    ]

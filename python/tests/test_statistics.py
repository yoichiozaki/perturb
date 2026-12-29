"""Pooled runs and paired comparisons (roadmap 1.2)."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from perturb import Check, Event, Experiment, Fault
from perturb.engine import Run, Trial, _assurance
from perturb.reporting import comparison, pool, report, report_pool

PLAN = Experiment(
    "demo",
    "demo",
    "No extra writes.",
    (Fault("post", "response_loss"),),
    (Check("max", "count", 1),),
)
INJECTED = (Event(1, "inject", "response_loss", "agent", 1),)
Z2 = 1.959963984540054**2


def record(failures, trials, *, seed=0, variant="x", manifest=None, varied=True):
    """A run whose treatment in trial n fails when n is in ``failures``."""
    rows = []
    for n in range(1, trials + 1):
        failed = n in failures
        rows += [
            Trial(n, "control", "Passed", (), {"count": 0}, ()),
            Trial(
                n,
                "treatment",
                "Failed" if failed else "Passed",
                ("check-1",) if failed else (),
                {"count": n % 7 if varied else 0},
                INJECTED,
            ),
        ]
    design = replace(PLAN, trials=trials, seed=seed)
    return Run("demo", "demo", variant, tuple(rows), design, manifest or {})


def cells(e, f, g, h, **kwargs):
    """Before and after runs whose pairs fall in Newcombe's 2x2 cells: e fail on
    both sides, f only after, g only before, h on neither."""
    n = e + f + g + h
    after = set(range(1, e + f + 1))
    before = set(range(1, e + 1)) | set(range(e + f + 1, e + f + g + 1))
    return record(before, n, **kwargs), record(after, n, **kwargs)


# Newcombe (1998), "Improved confidence intervals for the difference between
# binomial proportions based on paired data", Table III, method 10. The row
# (1, 97, 1, 1) is left out: its method 10 lower limit is printed as 0.8736,
# but there eh < fg, so by the paper's own definition method 10 equals method 8,
# printed as 0.8737, which is what this implementation gives.
TABLE_III = [
    ((36, 12, 2, 0), (0.0569, 0.3404)),
    ((20, 12, 2, 16), (0.0562, 0.3292)),
    ((18, 12, 2, 18), (0.0562, 0.3290)),
    ((36, 14, 0, 0), (0.1528, 0.4167)),
    ((35, 14, 0, 1), (0.1461, 0.4175)),
    ((18, 14, 0, 18), (0.1441, 0.3963)),
    ((2, 97, 1, 0), (0.8721, 0.9854)),
    ((0, 29, 1, 0), (0.6666, 0.9882)),
    ((2, 98, 0, 0), (0.9178, 0.9945)),
    ((1, 98, 0, 1), (0.9171, 0.9916)),
    ((0, 30, 0, 0), (0.8395, 1.0)),
    ((54, 0, 0, 0), (-0.0664, 0.0664)),
    ((53, 0, 0, 1), (-0.0729, 0.0729)),
    ((30, 0, 0, 24), (-0.0358, 0.0358)),
    ((29, 0, 0, 25), (-0.0354, 0.0354)),
    ((28, 0, 0, 26), (-0.0352, 0.0352)),
    ((27, 0, 0, 27), (-0.0351, 0.0351)),
]


@pytest.mark.parametrize("table, limits", TABLE_III, ids=str)
def test_paired_interval_matches_newcombe_method_10(table, limits):
    e, f, g, h = table
    paired = comparison(*cells(*table))["paired"]
    assert [paired[k] for k in ("pairs", "both", "after_only", "before_only")] == [
        e + f + g + h,
        e,
        f,
        g,
    ]
    assert paired["neither"] == h
    assert paired["difference"] == pytest.approx((f - g) / (e + f + g + h))
    assert tuple(round(x, 4) for x in paired["newcombe95"]) == limits


def test_pairing_detects_a_change_the_unpaired_interval_cannot():
    # 48% failed before and 40% after; the eight that recovered drive the change.
    change = comparison(*cells(40, 0, 8, 52))
    assert change["verdict"] == "no_detectable_change"
    paired = change["paired"]
    assert paired["verdict"] == "improved" and paired["newcombe95"][1] < 0
    # Exact McNemar: 0 against 8 discordant pairs, 2 / 2^8.
    assert paired["mcnemar_p"] == 0.0078125
    assert comparison(*cells(36, 12, 2, 0))["paired"]["mcnemar_p"] == 212 / 16384
    assert comparison(*cells(27, 0, 0, 27))["paired"]["mcnemar_p"] == 1.0


def test_deterministic_pairs_give_the_sign_without_inference():
    before = record(set(range(1, 11)), 10, varied=False)
    paired = comparison(before, record(set(), 10, varied=False))["paired"]
    assert paired == {
        "pairs": 10,
        "both": 0,
        "before_only": 10,
        "after_only": 0,
        "neither": 0,
        "difference": -1.0,
        "newcombe95": None,
        "mcnemar_p": None,
        "verdict": "improved",
    }
    # A failed control suppresses its treatment, so nothing can be paired.
    control = Trial(1, "control", "Failed", ("check-1",), {"count": 2}, ())
    suppressed = replace(record(set(), 1), results=(control,))
    assert comparison(suppressed, record(set(), 1))["paired"]["verdict"] == (
        "insufficient"
    )


def test_pool_sums_runs_and_bounds_a_rare_failure():
    runs = [record(set(), 100, seed=seed) for seed in range(1, 6)]
    summary = pool(runs)
    stats = summary["statistics"]
    assert (summary["runs"], summary["seeds"], summary["verdict"]) == (
        5,
        [1, 2, 3, 4, 5],
        "passed",
    )
    assert (stats["planned"], stats["evaluated"], stats["failed"]) == (500, 500, 0)
    # No failure in 500 independent trials bounds the rate below 0.77%.
    assert stats["wilson95"][0] == 0
    assert stats["wilson95"][1] == pytest.approx(Z2 / (500 + Z2), abs=1e-12)
    assert summary["warnings"] == []
    runs[2] = record({7}, 100, seed=3)
    assert pool(runs)["verdicts"][2] == pool(runs)["verdict"] == "violation"
    assert pool(runs)["statistics"]["failed"] == 1


def test_pool_accepts_only_samples_of_one_system():
    one, two = record(set(), 3, seed=1), record(set(), 3, seed=2)
    other = replace(two, design=replace(two.design, checks=(Check("max", "count", 2),)))
    with pytest.raises(ValueError, match="definition"):
        pool([one, other])
    with pytest.raises(ValueError, match="variant"):
        pool([one, replace(two, variant="y")])
    with pytest.raises(ValueError, match="model"):
        pool(
            [
                replace(one, manifest={"model": "a"}),
                replace(two, manifest={"model": "b"}),
            ]
        )
    pool([replace(one, manifest={"perturb.os": "linux"}), two])
    with pytest.raises(ValueError, match="1 to 100"):
        pool([])
    with pytest.raises(ValueError, match="1 to 100"):
        pool([record(set(), 1, seed=s) for s in range(101)])


def test_a_repeated_seed_is_flagged_only_when_draws_repeat():
    same = [record(set(), 3, seed=1), record(set(), 3, seed=1)]
    assert pool(same)["warnings"] == []
    chance = replace(PLAN.faults[0], chance=5000)
    drawn = [replace(r, design=replace(r.design, faults=(chance,))) for r in same]
    assert pool(drawn)["warnings"] == ["repeated_seed"]


def test_pooled_comparison_pairs_by_seed():
    before = [record(set(range(1, 11)), 10, seed=s) for s in (1, 2)]
    after = [record(set(), 10, seed=s) for s in (2, 3)]
    change = comparison(before, after)
    assert (change["before"]["evaluated"], change["after"]["evaluated"]) == (20, 20)
    assert change["verdict"] == "improved" and change["method"] == "newcombe"
    paired = change["paired"]
    assert (paired["pairs"], paired["before_only"], paired["after_only"]) == (10, 10, 0)
    other = replace(PLAN, checks=(Check("max", "count", 2),))
    with pytest.raises(ValueError, match="definition"):
        comparison(before, [replace(after[0], design=replace(other, trials=10))])


def suppressed(failures, evaluated, total):
    """A run whose first ``failures`` of ``evaluated`` treatments fail; a failed
    control suppresses each later treatment, so the design stays the same."""
    rows = []
    for n in range(1, total + 1):
        if n > evaluated:
            rows.append(Trial(n, "control", "Failed", ("check-1",), {"count": 2}, ()))
            continue
        failed = n <= failures
        rows += [
            Trial(n, "control", "Passed", (), {"count": 0}, ()),
            Trial(
                n,
                "treatment",
                "Failed" if failed else "Passed",
                ("check-1",) if failed else (),
                {"count": n % 7},
                INJECTED,
            ),
        ]
    return Run("demo", "demo", "x", tuple(rows), replace(PLAN, trials=total))


@pytest.mark.parametrize(
    "before, after, limits",
    [
        ((1, 3, 20), (8, 20, 20), [-0.42680932993743326, 0.4122751104001815]),
        ((3, 7, 38), (4, 38, 38), [-0.6505112987949018, -0.020657622066037384]),
    ],
)
def test_newcombe_squares_are_products_rounded_once(before, after, limits):
    # The Windows C runtime's pow(x, 2) is not correctly rounded for some of the
    # squares here; with it these limits moved by up to 16 units in the last place.
    change = comparison(suppressed(*before), suppressed(*after))
    assert change["method"] == "newcombe" and change["newcombe95"] == limits


def test_pool_report_replaces_its_outputs_and_never_mixes_with_a_run(tmp_path):
    runs = [record({1}, 4, seed=s) for s in (1, 2)]
    report_pool(runs, tmp_path, [record({1, 2}, 4, seed=s) for s in (1, 2)])
    assert json.loads((tmp_path / "pool.json").read_text())["runs"] == 2
    change = json.loads((tmp_path / "comparison.json").read_text())
    assert change["paired"]["pairs"] == 8
    report_pool(runs, tmp_path)
    assert not (tmp_path / "comparison.json").exists()
    report(runs[0], tmp_path)
    assert not (tmp_path / "pool.json").exists()
    with pytest.raises(ValueError, match="run record"):
        report_pool(runs, tmp_path)


def test_seed_modulo_10000_collision_warns_and_subnormal_mcnemar_matches_ieee754():
    import struct

    from perturb.reporting import _mcnemar

    chance_plan = replace(PLAN, faults=(Fault("op", "fail", chance=5000),), trials=2)
    r1 = replace(record({1}, 2, seed=7), design=replace(chance_plan, seed=7))
    r2 = replace(record({1}, 2, seed=10007), design=replace(chance_plan, seed=10007))
    assert "repeated_seed" in pool([r1, r2])["warnings"]
    r3 = replace(record({1}, 2, seed=8), design=replace(chance_plan, seed=8))
    assert "repeated_seed" not in pool([r1, r3])["warnings"]
    # Nothing coarser than the residue modulo 10,000 repeats the draws.
    r4 = replace(record({1}, 2, seed=1007), design=replace(chance_plan, seed=1007))
    assert "repeated_seed" not in pool([r1, r4])["warnings"]
    # Exact single rounding into binary64 subnormal range for (7, 1078).
    bits = struct.unpack(">Q", struct.pack(">d", _mcnemar(7, 1078)))[0]
    assert bits == 0x000133F309C0CE73


ASSURANCE = json.loads(
    (Path(__file__).resolve().parents[2] / "conformance/assurance.json").read_bytes()
)


@pytest.mark.parametrize("case", ASSURANCE, ids=[c["name"] for c in ASSURANCE])
def test_assurance_matches_the_conformance_vectors(case):
    keys = ("planned", "evaluated", "failed", "distinct", "pool_verdict")
    got = _assurance(
        case["bound"],
        case["confidence"],
        *(case[k] for k in keys),
        repeated=case.get("repeated", False),
    )
    assert got == {
        "bound": case["bound"],
        "confidence": case["confidence"],
        "evaluated": case["evaluated"],
        "failed": case["failed"],
        "required": case["required"],
        "verdict": case["verdict"],
        "reason": case["reason"],
    }


def test_a_passed_pool_too_small_for_the_bound_is_incomplete(tmp_path):
    runs = [record(set(), 20)]
    assert pool(runs)["verdict"] == "passed"
    assert "assurance" not in pool(runs)
    summary = report_pool(runs, tmp_path, bound=500)
    assert summary["assurance"] == {
        "bound": 500,
        "confidence": 9500,
        "evaluated": 20,
        "failed": 0,
        "required": 59,
        "verdict": "incomplete",
        "reason": "too_few",
    }
    written = json.loads((tmp_path / "pool.json").read_text())
    assert list(written)[-1] == "assurance" and written == summary
    enough = [record(set(), 30, seed=s) for s in (1, 2)]
    assert pool(enough, bound=500)["assurance"]["verdict"] == "passed"
    uniform = [record(set(), 30, seed=s, varied=False) for s in (1, 2)]
    assert pool(uniform, bound=500)["assurance"]["reason"] == "uniform"


@pytest.mark.parametrize(
    "bound, confidence", [(9, 9500), (10000, 9500), (500, 4999), (500, 10000)]
)
def test_assurance_rejects_out_of_range_basis_points(bound, confidence):
    with pytest.raises(ValueError):
        pool([record(set(), 3)], bound=bound, confidence=confidence)


def test_confidence_without_a_bound_is_refused():
    with pytest.raises(ValueError, match="bound"):
        pool([record(set(), 3)], confidence=9900)


def test_treatments_that_differ_only_in_facts_or_decisions_are_distinct():
    from perturb.obligations import Decision, Fact

    def row(n, facts, decisions):
        return (
            Trial(n, "control", "Passed", (), {}, ()),
            Trial(n, "treatment", "Passed", (), {}, INJECTED, None, facts, decisions),
        )

    def of(*rows):
        design = replace(PLAN, trials=len(rows))
        flat = tuple(t for pair in rows for t in pair)
        return Run("demo", "demo", "x", flat, design, {})

    ok = Decision(True, "ok")
    varied = of(
        row(1, (Fact("hold", subject=1),), (ok,)),
        row(2, (Fact("hold", subject=2),), (ok,)),
        row(3, (Fact("hold", subject=2),), (Decision(True, "ok", 1),)),
    )
    assert pool([varied])["statistics"]["distinct"] == 3
    # Negative control: the same facts and decisions are one pattern, which
    # states no interval.
    same = pool([of(row(1, (Fact("hold"),), (ok,)), row(2, (Fact("hold"),), (ok,)))])
    assert (same["statistics"]["distinct"], same["statistics"]["wilson95"]) == (1, None)

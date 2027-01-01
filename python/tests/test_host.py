import json
from pathlib import Path

import pytest
from perturb.host import main
from test_harness import Clerk, _cased, shop

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/host.json").read_bytes())
VARIANTS = tuple(VECTORS["variants"])


def factory(variant, **options):
    return _cased(retries=variant == "naive", **options)


def stated(variant):
    """A harness whose searches can be resumed: each variant is a workload."""
    return factory(variant, workload=f"agent-1/{variant}")


def host(capsys, *args, build=factory, variants=VARIANTS):
    """Run the host; returns its exit code, standard output and error."""
    code = main(build, variants=variants, args=[str(a) for a in args])
    out, err = capsys.readouterr()
    return code, out, err


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_the_host_reads_the_shared_arguments(case, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code, out, err = host(capsys, *case["args"])
    assert code == case["exit"], (out, err)
    if "stdout" in case:
        assert case["stdout"] in out
    if "error" in case:
        assert case["error"] in err
    if "parser" in case:
        assert err.rstrip("\n").splitlines()[-1] == (
            f"{case['parser']}: error: {case['error']}"
        )
    assert list(tmp_path.iterdir()) == []


def test_explore_writes_a_folder_per_case_and_reports_progress(capsys, tmp_path):
    out_dir = tmp_path / "found"
    code, out, err = host(capsys, "explore", "--out", out_dir)
    assert code == 1
    assert out.startswith("Perturb explored 2 cases of shop (naive): violation.\n")
    assert out.endswith(f"{out_dir}\n")
    for name in ("charge", "again"):
        assert (out_dir / name / "explore.json").is_file()
        assert (out_dir / name / "finding-1.json").is_file()
    assert not (out_dir / "explore.json").exists()
    # A line for every tenth candidate of each case, on standard error.
    assert "perturb-host: charge: 10 candidates\n" in err
    assert "perturb-host: again: 10 candidates\n" in err
    assert "perturb-host: charge: 1 candidates" not in err


def test_explore_searches_only_the_named_cases_with_the_manifest(capsys, tmp_path):
    code, out, err = host(
        capsys,
        "explore",
        "--case",
        "again",
        "--variant",
        "fixed",
        "--manifest",
        "model=scripted",
        "--minutes",
        "5",
        "--out",
        tmp_path,
    )
    assert code == 0, err
    assert [p.name for p in tmp_path.iterdir()] == ["again"]
    written = json.loads((tmp_path / "again" / "explore.json").read_bytes())
    assert written["manifest"].get("model") == "scripted"
    assert "perturb-host: again: 10 candidates, " in err
    assert " minutes left\n" in err


def test_accept_writes_a_complete_search_as_the_baseline(capsys, tmp_path):
    baseline = tmp_path / "baseline"
    # Known findings are accepted too: the gate fails only on a new one.
    code, out, _ = host(capsys, "accept", "--baseline", baseline)
    assert code == 0
    assert out.endswith(f"Accepted: {baseline}\n")
    assert (baseline / "again" / "finding-1.json").is_file()


def test_accept_refuses_an_incomplete_search(capsys, tmp_path):
    baseline = tmp_path / "baseline"
    code, out, _ = host(capsys, "accept", "--baseline", baseline, "--budget", "1")
    assert code == 3
    assert out.endswith(
        f"Not accepted: the search is not complete, so nothing was written to "
        f"{baseline}.\n"
    )
    assert not baseline.exists()
    stop = tmp_path / "stop"
    stop.touch()
    code, out, _ = host(capsys, "accept", "--baseline", baseline, "--stop-file", stop)
    assert code == 3
    assert "the search was stopped before the control finished" in out
    assert not baseline.exists()


def test_accept_refuses_a_failed_control_as_a_violation(capsys, tmp_path):
    def broken(variant):
        return _cased(agent=Raising)

    code, out, _ = host(capsys, "accept", "--baseline", tmp_path / "b", build=broken)
    assert code == 1
    assert "the agent did not pass without faults" in out
    assert not (tmp_path / "b").exists()


class Raising(Clerk):
    """A clerk whose request handler raises, so the control fails."""

    async def run(self, prompt):
        raise RuntimeError("down")


def test_the_gate_compares_each_case_with_the_baseline(capsys, tmp_path, monkeypatch):
    baseline = tmp_path / "baseline"
    assert host(capsys, "accept", "--baseline", baseline, "--variant", "fixed")[0] == 0
    summary = tmp_path / "summary.md"
    summary.write_text("# Job\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    gate = tmp_path / "gate"
    code, out, _ = host(capsys, "gate", "--baseline", baseline, "--out", gate)
    assert code == 1
    lines = out.splitlines()
    assert lines[0] == (
        "charge fixed to naive: violation; 1 new, 0 persisting, 0 moved, 0 masked, "
        "0 unsearched, 0 fixed, 0 unresolved, 0 lost"
    )
    assert "  new finding-1: response_loss on charge #1 by shop (before: passed): " in (
        out
    )
    assert lines[-1] == str(gate / "changes")
    for name in ("charge", "again"):
        assert (gate / "search" / name / "explore.json").is_file()
        assert (gate / "changes" / name / "changes.json").is_file()
    published = summary.read_text(encoding="utf-8")
    assert published.startswith(
        "# Job\n## Perturb gate: shop naive: violation\n\n```text\ncharge fixed to naive"
    )
    assert published.endswith("```\n\n")
    # The fixed agent against its own baseline: nothing new.
    code, out, _ = host(
        capsys, "gate", "--baseline", baseline, "--variant", "fixed", "--out", gate
    )
    assert code == 0, out


def test_explore_and_accept_resume_a_cut_of_the_same_workload(capsys, tmp_path):
    def run(*args, build=stated):
        return host(capsys, *args, build=build)

    def record(name):
        return (tmp_path / name / "again" / "explore.json").read_bytes()

    one = ("--case", "again", "--variant", "fixed")
    saved = tmp_path / "cut" / "again" / "explore.json"
    resume = (*one, "--parallel", "4", "--resume", saved)
    assert run("explore", *one, "--out", tmp_path / "serial")[0] == 0
    assert run("explore", *one, "--budget", "3", "--out", tmp_path / "cut")[0] == 3
    assert run("explore", *resume, "--out", tmp_path / "resumed")[0] == 0
    assert run("accept", *resume, "--baseline", tmp_path / "baseline")[0] == 0
    assert record("serial") == record("resumed") == record("baseline")
    refused = tmp_path / "refused"
    for args, message in (
        ((*resume, "--depth", "1"), "depth"),
        ((*resume, "--manifest", "model=other"), "entries differ: model"),
        ((*resume, "--manifest", "harness.workload=x"), "harness.workload"),
        (("--case", "charge", *resume[2:]), "entries differ: harness.prompt"),
        (
            ("--case", "again", "--variant", "naive", "--resume", saved),
            "entries differ: harness.workload",
        ),
    ):
        for command in (("explore", "--out"), ("accept", "--baseline")):
            code, _, err = run(*command, refused, *args)
            assert code == 2, err
            assert message in err
            assert not refused.exists()
    code, _, err = run("explore", *resume, "--out", refused, build=factory)
    assert code == 2
    assert "Resume needs the harness's workload" in err
    assert not refused.exists()


def test_the_host_bounds_proposals_in_each_search_command(capsys, tmp_path):
    one = ("--case", "again", "--variant", "fixed")
    small = (*one, "--work", "1")
    cut, base, gate = (tmp_path / name for name in ("cut", "base", "gate"))
    code, text, _ = host(capsys, "explore", *small, "--out", cut)
    assert code == 3 and "the proposal budget ran out" in text
    found = json.loads((cut / "again" / "explore.json").read_bytes())
    assert (found["work"], found["halt"]) == (1, "work")
    assert host(capsys, "accept", *small, "--baseline", base)[0] == 3
    assert not base.exists()
    assert host(capsys, "accept", *one, "--baseline", base)[0] == 0
    assert host(capsys, "gate", *small, "--baseline", base, "--out", gate)[0] == 3
    change = json.loads((gate / "changes" / "again" / "changes.json").read_bytes())
    assert (change["after"]["work"], change["after"]["halt"]) == (1, "work")


def test_the_gate_refuses_to_resume_even_a_matching_search(capsys, tmp_path):
    def run(*args):
        return host(capsys, *args, build=stated)

    baseline, cut, gate = (tmp_path / name for name in ("baseline", "cut", "gate"))
    one = ("--case", "again", "--variant", "fixed")
    assert run("accept", *one, "--baseline", baseline)[0] == 0
    assert run("explore", *one, "--budget", "3", "--out", cut)[0] == 3
    # The arms may be those of an earlier agent, or the baseline's own.
    for source in (cut, baseline):
        saved = source / "again" / "explore.json"
        code, _, err = run(
            "gate", *one, "--baseline", baseline, "--resume", saved, "--out", gate
        )
        assert code == 2
        assert err.endswith(
            f"perturb-host: error: unrecognized arguments: --resume {saved}\n"
        )
        assert not gate.exists()
    # Without --resume, the same gate runs its own arms and passes.
    code, out, err = run("gate", *one, "--baseline", baseline, "--out", gate)
    assert code == 0, (out, err)


def test_the_gate_refuses_a_baseline_that_does_not_match_the_cases(capsys, tmp_path):
    baseline = tmp_path / "baseline"
    gate = tmp_path / "gate"
    host(capsys, "accept", "--baseline", baseline, "--case", "charge")
    code, _, err = host(capsys, "gate", "--baseline", baseline, "--out", gate)
    assert code == 2
    assert f"The baseline {baseline} has no search of case 'again'; run accept" in err
    assert not gate.exists()
    # Only the named case is compared, once however often it is named.
    code, out, _ = host(
        capsys,
        "gate",
        "--baseline",
        baseline,
        "--case",
        "charge",
        "--case",
        "charge",
        "--out",
        gate,
    )
    assert out.startswith("charge naive to naive: ")
    assert sum(line.startswith("charge ") for line in out.splitlines()) == 1
    (baseline / "refund").mkdir()
    (baseline / "refund" / "explore.json").write_bytes(
        (baseline / "charge" / "explore.json").read_bytes()
    )
    code, _, err = host(capsys, "gate", "--baseline", baseline, "--case", "charge")
    assert code == 2
    assert "The baseline holds case 'refund', which the harness does not state" in err
    (baseline / "explore.json").write_text("{}", encoding="utf-8")
    code, _, err = host(capsys, "accept", "--baseline", baseline)
    assert code == 2
    assert "holds explore.json; a baseline holds one folder per case" in err


def test_reproduce_runs_a_finding_with_its_case_prompt(capsys, tmp_path):
    found = tmp_path / "found"
    host(capsys, "explore", "--case", "again", "--out", found)
    finding = found / "again" / "finding-1.json"
    assert json.loads(finding.read_bytes())["name"] == "again-finding-1"
    out_dir = tmp_path / "out"
    code, out, _ = host(capsys, "reproduce", finding, "--out", out_dir)
    assert code == 1
    assert out.startswith("shop naive: violation\n")
    assert (out_dir / "run.json").is_file()
    code, out, _ = host(
        capsys, "reproduce", finding, "--variant", "fixed", "--out", out_dir
    )
    assert (code, out.splitlines()[0]) == (0, "shop fixed: passed")
    named = json.loads(finding.read_bytes())
    named["name"] = "refund-finding-1"
    other = tmp_path / "other.json"
    other.write_text(json.dumps(named), encoding="utf-8")
    code, _, err = host(capsys, "reproduce", other)
    assert code == 2
    assert "names no case of this harness; its cases are charge, again" in err
    # A definition is read as the command line reads one: at most 64 KiB.
    big = tmp_path / "big.json"
    big.write_bytes(b" " * 65536 + b"{}")
    code, _, err = host(capsys, "reproduce", big)
    assert code == 2
    assert "big.json exceeds 64 KiB" in err


def test_a_host_needs_cases_and_distinct_variants(capsys):
    code, _, err = host(capsys, "explore", build=lambda variant: shop())
    assert code == 2
    assert "The harness states no case" in err
    # Capabilities need no case.
    assert host(capsys, "capabilities", build=lambda variant: shop())[0] == 0
    for variants, message in (
        ((), "Give the host's variants"),
        ("main", "Give the host's variants"),
        (("main", "main"), "named twice"),
        (("Main branch",), "label"),
    ):
        with pytest.raises(ValueError, match=message):
            main(factory, variants=variants, args=["capabilities"])

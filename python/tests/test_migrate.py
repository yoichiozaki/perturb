"""perturb migrate: earlier definitions in the current contract (ADR 0083)."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from perturb import cli
from perturb.migration import TARGET, migrate

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/migrate.json").read_bytes())
CASES = VECTORS["cases"]


def _compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def test_the_vectors_target_this_contract() -> None:
    assert VECTORS["target"] == TARGET


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_migrate(case: dict[str, Any]) -> None:
    data = json.dumps(case["input"]).encode()
    if case.get("refused"):
        with pytest.raises(ValueError) as refused:
            migrate(data)
        assert case.get("error", "") in str(refused.value), refused.value
        return
    found = migrate(data)
    assert found.source == case["source"]
    assert found.current == case["current"]
    assert list(found.changes) == case["changes"]
    # The written text, keys in order.
    assert _compact(json.loads(found.text())) == _compact(case["output"])
    assert found.text() == json.dumps(case["output"], indent=2)
    # Migrating the result changes nothing more.
    again = migrate(found.text().encode())
    assert again.current, again.changes


def _main(
    args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[Any, str, str]:
    monkeypatch.setattr(sys, "argv", ["perturb", *args])
    try:
        code: Any = cli.main()
    except SystemExit as exit:
        code = exit.code
    out, err = capsys.readouterr()
    return code, out, err


def _folder(tmp_path: Path) -> Path:
    """A folder with one definition of each case that migrates."""
    folder = tmp_path / "in"
    folder.mkdir()
    for n, case in enumerate(c for c in CASES if not c.get("refused")):
        (folder / f"{n:02}.json").write_text(json.dumps(case["input"]))
    return folder


def test_check_writes_nothing_and_exits_1_when_a_definition_would_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path)
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    code, out, err = _main(["migrate", str(folder), "--check"], monkeypatch, capsys)
    assert code == 1, err
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
    heads = [line for line in out.splitlines() if not line.startswith("  ")]
    migrating = [c for c in CASES if not c.get("refused")]
    assert heads == [
        f"Current: {folder / f'{n:02}.json'}"
        if c["current"]
        else f"Outdated: {folder / f'{n:02}.json'} ({c['source']})"
        for n, c in enumerate(migrating)
    ]
    assert [line[2:] for line in out.splitlines() if line.startswith("  ")] == [
        line for c in migrating for line in c["changes"]
    ]


def test_migrate_in_place_then_check_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path)
    current = folder / "06.json"
    assert json.loads(current.read_bytes())["sampling"] == "independent"
    untouched = current.read_bytes()
    code, out, err = _main(["migrate", str(folder)], monkeypatch, capsys)
    assert code == 0, err
    assert f"Current: {current}\n" in out
    # A current definition is left as written; the others are rewritten.
    assert current.read_bytes() == untouched
    for path in folder.iterdir():
        assert json.loads(path.read_bytes())["apiVersion"] == TARGET
    code, out, err = _main(["migrate", str(folder), "--check"], monkeypatch, capsys)
    assert code == 0, (out, err)
    assert [p.name for p in folder.iterdir() if p.name.startswith(".")] == []


def test_out_writes_every_file_and_leaves_the_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path)
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    out_dir = tmp_path / "out" / "nested"
    code, out, err = _main(
        ["migrate", str(folder), "--out", str(out_dir)], monkeypatch, capsys
    )
    assert code == 0, err
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
    assert sorted(p.name for p in out_dir.iterdir()) == sorted(before)
    assert f"Current: {folder / '06.json'}, copied to {out_dir / '06.json'}\n" in out
    assert (
        f"Migrated: {folder / '00.json'} (perturb.dev/v1) to {out_dir / '00.json'}\n"
        in out
    )
    # One file into a file, and into a folder that exists.
    single = tmp_path / "single.json"
    code, _, err = _main(
        ["migrate", str(folder / "00.json"), "--out", str(single)], monkeypatch, capsys
    )
    assert code == 0, err
    assert single.read_bytes() == (out_dir / "00.json").read_bytes()
    code, _, err = _main(
        ["migrate", str(folder / "00.json"), "--out", str(tmp_path)],
        monkeypatch,
        capsys,
    )
    assert code == 0, err
    assert (tmp_path / "00.json").read_bytes() == single.read_bytes()


def test_an_invalid_definition_leaves_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _folder(tmp_path)
    refused = next(c for c in CASES if c["name"] == "a record is never migrated")
    (folder / "99.json").write_text(json.dumps(refused["input"]))
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    code, out, err = _main(["migrate", str(folder)], monkeypatch, capsys)
    assert code == 2
    assert out == ""
    assert f"{folder / '99.json'}: " in err and refused["error"] in err
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
    code, _, err = _main(
        ["migrate", str(folder), "--check", "--out", str(tmp_path / "x")],
        monkeypatch,
        capsys,
    )
    assert code == 2 and "--check writes nothing" in err
    assert not (tmp_path / "x").exists()

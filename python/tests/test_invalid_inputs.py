"""The invalid-input matrix of #95: every reader refuses each case of
conformance/invalid-inputs.json with exit 2 and writes nothing."""

import io
import json
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest
from perturb import cli

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "conformance/invalid-inputs.json").read_bytes())
TEXTUAL = {"text", "bytes", "append", "whole"}


def _perturb(args: list[str]) -> tuple[Any, str, str]:
    out, err = io.StringIO(), io.StringIO()
    argv = sys.argv
    sys.argv = ["perturb", *args]
    try:
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code: Any = cli.main()
            except SystemExit as exit:
                code = exit.code
            except Exception:
                # A reader that crashes would end the process with exit 1.
                traceback.print_exc()
                code = 1
    finally:
        sys.argv = argv
    return code, out.getvalue(), err.getvalue()


def _compact(document: Any) -> bytes:
    return json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode()


def _parent(document: Any, pointer: str) -> tuple[Any, Any]:
    *parents, last = [int(p) if p.isdigit() else p for p in pointer.split("/")[1:]]
    for part in parents:
        document = document[part]
    return document, last


def edited(base: bytes, edits: list[dict[str, Any]]) -> bytes:
    """The base with the case's edits, as the vector file describes them."""
    document = json.loads(base)
    data: bytes | None = None
    for edit in edits:
        if TEXTUAL.isdisjoint(edit):
            assert data is None, "a structural edit follows a textual one"
            before = _compact(document)
            if "set" in edit:
                parent, key = _parent(document, edit["set"])
                parent[key] = edit["value"]
            elif "remove" in edit:
                parent, key = _parent(document, edit["remove"])
                del parent[key]
            elif "swap" in edit:
                (a, i), (b, j) = (_parent(document, p) for p in edit["swap"])
                a[i], b[j] = b[j], a[i]
            elif "repeat" in edit:
                parent, key = _parent(document, edit["repeat"])
                parent[key] = parent[key] * edit["times"]
            else:
                assert edit == {"wrap": "array"}, edit
                document = [document]
            assert _compact(document) != before, edit
            continue
        if data is None:
            data = _compact(document)
        if "text" in edit:
            old, new = (part.encode() for part in edit["text"])
        elif "bytes" in edit:
            old, new = (bytes.fromhex(part) for part in edit["bytes"])
        elif "append" in edit:
            data += bytes.fromhex(edit["append"])
            continue
        else:
            data = edit["whole"].encode()
            continue
        assert old in data, edit
        data = data.replace(old, new, 1)
    return _compact(document) if data is None else data


def _arguments(template: list[str], names: dict[str, str]) -> list[str]:
    args = []
    for part in template:
        for name, value in names.items():
            part = part.replace("{" + name + "}", value)
        args.append(str(ROOT / part) if part.startswith("experiments/") else part)
    return args


@pytest.fixture(scope="module")
def bases(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """Each base file, written by this command line or of this repository."""
    folder = tmp_path_factory.mktemp("bases")
    files = {}
    for name, base in VECTORS["bases"].items():
        if "args" not in base:
            files[name] = str(ROOT / base["file"])
            continue
        out = folder / name
        code, _, err = _perturb(_arguments(base["args"], {"out": str(out)}))
        assert code == base["exit"], (name, code, err)
        files[name] = str(out / base["file"])
    return files


def _refused(
    case: dict[str, Any], bases: dict[str, str], tmp_path: Path
) -> list[tuple[list[str], Any, str, str, bool]]:
    data = edited(Path(bases[case["base"]]).read_bytes(), case["edits"])
    path = tmp_path / "input.json"
    path.write_bytes(data)
    readers = case.get("readers") or VECTORS["readers"][case["base"]]
    results = []
    for index, template in enumerate(readers):
        out = tmp_path / f"out-{index}"
        args = _arguments(template, {**bases, "input": str(path), "out": str(out)})
        code, stdout, stderr = _perturb(args)
        results.append((args, code, stdout, stderr, out.exists()))
    return results


@pytest.mark.parametrize(
    "case", VECTORS["cases"], ids=[c["name"] for c in VECTORS["cases"]]
)
def test_every_reader_refuses_the_case_and_writes_nothing(
    case: dict[str, Any], bases: dict[str, str], tmp_path: Path
) -> None:
    for args, code, stdout, stderr, written in _refused(case, bases, tmp_path):
        assert code == 2, (args, code, stderr)
        lines = stderr.splitlines()
        assert len(lines) == 1 and lines[0].startswith("perturb: "), (args, stderr)
        assert lines[0] == f"perturb: {case.get('message', lines[0][9:])}", args
        assert stdout == "", (args, stdout)
        assert not written, args


@pytest.mark.parametrize("base", sorted(VECTORS["readers"]))
def test_every_reader_takes_the_unedited_base(
    base: str, bases: dict[str, str], tmp_path: Path
) -> None:
    # The negative control: the base, written as the cases write it, is not
    # refused, so a refusal above comes from the case's edit.
    case = {"base": base, "edits": []}
    for args, code, _, stderr, _ in _refused(case, bases, tmp_path):
        assert code in (0, 1, 3), (args, code, stderr)


def test_the_edits_are_applied_as_the_vectors_state() -> None:
    base = b'{"a":[1,2],"b":"x"}'
    assert edited(base, [{"swap": ["/a/0", "/a/1"]}]) == b'{"a":[2,1],"b":"x"}'
    assert edited(base, [{"remove": "/a/0"}, {"remove": "/b"}]) == b'{"a":[2]}'
    assert (
        edited(base, [{"set": "/c", "value": None}]) == b'{"a":[1,2],"b":"x","c":null}'
    )
    assert edited(base, [{"repeat": "/a", "times": 2}]) == b'{"a":[1,2,1,2],"b":"x"}'
    assert edited(base, [{"wrap": "array"}]) == b'[{"a":[1,2],"b":"x"}]'
    assert (
        edited(base, [{"text": ['"x"', '"\u00e9"']}])
        == '{"a":[1,2],"b":"\u00e9"}'.encode()
    )
    assert edited(base, [{"bytes": ["7b", "efbbbf7b"]}]) == b"\xef\xbb\xbf" + base
    assert edited(base, [{"append": "2078"}]) == base + b" x"
    assert edited(base, [{"whole": ""}]) == b""
    with pytest.raises(AssertionError):
        edited(base, [{"set": "/b", "value": "x"}])
    with pytest.raises(AssertionError):
        edited(base, [{"text": ["absent", "x"]}])

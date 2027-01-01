"""The three readers on generated inputs (#94).

The bases are those of conformance/invalid-inputs.json, which the Python
command line writes or the frozen v3 corpus holds, and two definitions, which
are only validated and resolved. Each mutant edits one base at random,
from a seed, and goes to every reader of its kind in the three command lines,
which must reach the same decision: the same exit code; on a refusal (exit 2)
one line on stderr that starts 'perturb: ', nothing on stdout and no output
folder; otherwise the same standard streams and the same files, apart from the
manifest. conformance/invalid-inputs.json holds the cases someone wrote; this
finds the ones nobody did. Each unedited base is the negative control: it must
meet the same test with an exit code other than 2.

Usage: python conformance/readers.py [--seed N] [--count N] [--keep DIR]
                                    [--base NAME ...]
Run from the repository root after the Release build and the TypeScript build.
A disagreement leaves its input and the command lines' answers in --keep.
"""

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from compare import PY, THREE, file_evidence

VECTORS = json.loads(Path("conformance/invalid-inputs.json").read_bytes())
# Definitions, which every command line reads before it runs anything. A mutant
# of one is not run: what it asks for could take minutes.
DEFINITIONS = {
    "hold": "experiments/stock/hold.json",
    "refund": "experiments/refund.json",
}
EXECUTED = {"definition", "campaign"}
DEFINITION_READERS = [["validate", "{input}"], ["run", "{input}", "--dry-run"]]
# The values a replacement or an added member takes: every JSON type, integers
# at the edges of 32 bits and of a double's exact range, and text beyond ASCII.
VALUES = [
    None,
    True,
    False,
    0,
    1,
    -1,
    2,
    255,
    2**31,
    2**53 + 1,
    1.5,
    1e300,
    "",
    "x",
    "\u00e9",
    "\U0001f600",
    [],
    {},
    [1],
    {"a": 1},
]
KEYS = ["zz", "note", "extra", "Name", "verdict", "manifest"]


def compact(document):
    return json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode()


def pointers(document, path=()):
    """Every node of ``document`` as a path of keys and indexes, root first."""
    yield path
    if isinstance(document, dict):
        for key, value in document.items():
            yield from pointers(value, (*path, key))
    elif isinstance(document, list):
        for index, value in enumerate(document):
            yield from pointers(value, (*path, index))


def node(document, path):
    for part in path:
        document = document[part]
    return document


def duplicated(document, path, key):
    """Compact bytes of ``document`` with member ``key`` of the object at
    ``path`` written twice, which no JSON library writes by itself."""
    if path == () and isinstance(document, dict):
        members = []
        for name, value in document.items():
            member = compact(name) + b":" + compact(value)
            members.append(member)
            if name == key:
                members.append(member)
        return b"{" + b",".join(members) + b"}"
    head, *rest = path
    if isinstance(document, dict):
        members = [
            compact(name)
            + b":"
            + (duplicated(value, tuple(rest), key) if name == head else compact(value))
            for name, value in document.items()
        ]
        return b"{" + b",".join(members) + b"}"
    items = [
        duplicated(value, tuple(rest), key) if index == head else compact(value)
        for index, value in enumerate(document)
    ]
    return b"[" + b",".join(items) + b"]"


STRUCTURAL = ("remove", "replace", "number", "string", "add", "repeat", "swap", "cut")
TEXTUAL = ("truncate", "insert", "duplicate", "indent")
# Each base's first mutants apply each operator once, so that none depends on
# the seed; the others draw theirs.
OPERATORS = (*STRUCTURAL, *TEXTUAL)


def fits(kind, path, target):
    """Whether structural edit ``kind`` applies to the node at ``path``."""
    if kind == "remove":
        return bool(path)
    if kind == "number":
        return isinstance(target, (int, float)) and not isinstance(target, bool)
    if kind == "string":
        return isinstance(target, str)
    if kind == "add":
        return isinstance(target, dict)
    if kind == "swap":
        return isinstance(target, list) and len(target) > 1
    if kind in ("repeat", "cut"):
        return isinstance(target, list) and bool(target)
    return kind == "replace"


def mutate(base, rng, force=None):
    """One mutant of ``base``: its bytes and the edits that made them. A
    mutant either edits the parsed document one to three times or edits the
    base's bytes once, so that no structural edit hides a textual one.
    ``force`` names the one operator to apply."""
    document = json.loads(base)
    if force in TEXTUAL or (force is None and rng.random() < 0.3):
        return textual(base, document, rng, force)
    edits = []
    for _ in range(1 if force else rng.choice((1, 1, 1, 2, 3))):
        paths = list(pointers(document))
        fitting = [p for p in paths if force and fits(force, p, node(document, p))]
        if fitting:
            kind, path = force, rng.choice(fitting)
        else:
            path = rng.choice(paths)
            target = node(document, path)
            kind = rng.choice([k for k in STRUCTURAL if fits(k, path, target)])
        target = node(document, path)
        pointer = "/" + "/".join(str(part) for part in path)
        if kind == "remove":
            del node(document, path[:-1])[path[-1]]
            edits.append({"remove": pointer})
            continue
        if kind == "add":
            key = rng.choice([*KEYS, *(k + "_" for k in target)])
            target[key] = rng.choice(VALUES)
            edits.append({"add": pointer, "key": key, "value": target[key]})
            continue
        if kind == "repeat":
            index = rng.randrange(len(target))
            target.insert(index, json.loads(compact(target[index])))
            edits.append({"repeat": f"{pointer}/{index}"})
            continue
        if kind == "swap":
            i, j = rng.sample(range(len(target)), 2)
            target[i], target[j] = target[j], target[i]
            edits.append({"swap": [f"{pointer}/{i}", f"{pointer}/{j}"]})
            continue
        if kind == "cut":
            del target[rng.randrange(len(target)) :]
            edits.append({"cut": pointer, "keep": len(target)})
            continue
        if kind == "number":
            value = rng.choice(
                (target + 1, target - 1, 0, target * 2, -target, target + 0.5)
            )
        elif kind == "string":
            value = rng.choice(
                (
                    "",
                    target + "x",
                    target.upper(),
                    target[:-1],
                    target * 2,
                    " " + target,
                )
            )
        else:
            value = rng.choice(VALUES)
        if path:
            node(document, path[:-1])[path[-1]] = value
        else:
            document = value
        edits.append({"set": pointer, "value": value})
    return compact(document), edits


def textual(base, document, rng, kind=None):
    """One edit of the bytes of ``base``, whose parsed form is ``document``."""
    kind = kind or rng.choice(
        ("truncate", "insert", "insert", "duplicate", "duplicate", "indent")
    )
    objects = [p for p in pointers(document) if isinstance(node(document, p), dict)]
    objects = [p for p in objects if node(document, p)]
    if kind == "duplicate" and objects:
        path = rng.choice(objects)
        key = rng.choice(list(node(document, path)))
        pointer = "/" + "/".join(str(part) for part in path)
        return duplicated(document, path, key), [{"duplicate": pointer, "key": key}]
    if kind == "indent":
        data = json.dumps(document, indent=2, ensure_ascii=False).encode()
        return data, [{"indent": 2}]
    if kind == "insert":
        at = rng.randrange(len(base) + 1)
        byte = rng.choice((b" ", b"\n", b"\xff", b"\x00", b"\\", b'"', b"0", b","))
        return base[:at] + byte + base[at:], [{"insert": at, "byte": byte.hex()}]
    cut = rng.randrange(len(base))
    return base[:cut], [{"truncate": cut}]


def arguments(template, names):
    args = []
    for part in template:
        for name, value in names.items():
            part = part.replace("{" + name + "}", value)
        args.append(part)
    return args


def outcome(cli, args, out):
    """What one command line answered: its exit code, streams and files."""
    result = subprocess.run([*cli, *args], capture_output=True, timeout=120)
    files = {}
    if out.is_dir():
        for path in sorted(out.rglob("*")):
            if path.is_file():
                files[path.relative_to(out).as_posix()] = path.read_bytes()
    return {
        "exit": result.returncode,
        "stdout": result.stdout.replace(str(out).encode(), b"{out}"),
        "stderr": result.stderr.replace(str(out).encode(), b"{out}"),
        "written": out.exists(),
        "files": files,
    }


def same_bytes(name, ours, theirs):
    if ours == theirs:
        return True
    try:
        return file_evidence(ours, name) == file_evidence(theirs, name)
    except (AssertionError, ValueError):
        return False


def disagreement(answers):
    """Why the answers of the three command lines differ, or None."""
    codes = {name: answer["exit"] for name, answer in answers.items()}
    if len(set(codes.values())) > 1:
        return f"exit codes {codes}"
    (code,) = set(codes.values())
    for name, answer in answers.items():
        if code == 2:
            lines = answer["stderr"].decode("utf-8", "replace").splitlines()
            if len(lines) != 1 or not lines[0].startswith("perturb: "):
                return f"{name} refused with {lines}"
            if answer["stdout"] or answer["written"]:
                return f"{name} refused but printed or wrote"
        elif code not in (0, 1, 3):
            return f"{name} exited {code}"
    if code == 2:
        return None
    (first, ours), *others = answers.items()
    for name, theirs in others:
        for stream in ("stdout", "stderr"):
            if ours[stream].replace(b"\r\n", b"\n") != theirs[stream].replace(
                b"\r\n", b"\n"
            ):
                return f"{stream} of {first} and {name} differ"
        if ours["files"].keys() != theirs["files"].keys():
            return f"{first} wrote {sorted(ours['files'])}, {name} {sorted(theirs['files'])}"
        for file, data in ours["files"].items():
            if not same_bytes(file, data, theirs["files"][file]):
                return f"{file} of {first} and {name} differ"
    return None


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=94)
    parser.add_argument("--count", type=int, default=176)
    parser.add_argument("--keep", type=Path, default=Path("artifacts/readers"))
    parser.add_argument("--base", action="append", help="only these bases")
    options = parser.parse_args(argv)
    rng = random.Random(options.seed)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        bases, readers = {}, {}
        for name, base in VECTORS["bases"].items():
            if name in EXECUTED:
                continue
            readers[name] = VECTORS["readers"][name]
            if "args" not in base:
                bases[name] = Path(base["file"])
                continue
            out = root / "bases" / name
            result = subprocess.run(
                [*PY, *arguments(base["args"], {"out": str(out)})],
                capture_output=True,
                timeout=300,
            )
            assert result.returncode == base["exit"], (name, result)
            bases[name] = out / base["file"]
        for name, path in DEFINITIONS.items():
            bases[name] = Path(path)
            readers[name] = DEFINITION_READERS
        names = {name: str(path) for name, path in bases.items()}
        inputs = [
            (f"unedited-{name}", name, bases[name].read_bytes(), []) for name in bases
        ]
        kinds = sorted(options.base or bases)
        assert set(kinds) <= set(bases), kinds
        for number in range(options.count):
            kind = kinds[number % len(kinds)]
            turn = number // len(kinds)
            force = OPERATORS[turn] if turn < len(OPERATORS) else None
            original = bases[kind].read_bytes()
            data, edits = mutate(original, rng, force)
            if data != original:
                inputs.append((f"{number:04}-{kind}", kind, data, edits))
        runs = []
        for label, kind, data, _ in inputs:
            path = root / "inputs" / label / Path(bases[kind]).name
            path.parent.mkdir(parents=True)
            path.write_bytes(data)
            for index, template in enumerate(readers[kind]):
                for name, cli in THREE:
                    out = root / "out" / label / str(index) / name
                    args = arguments(
                        template, {**names, "input": str(path), "out": str(out)}
                    )
                    runs.append((label, index, name, cli, args, out))
        with ThreadPoolExecutor(min(os.cpu_count() or 4, 8)) as pool:
            answers = list(pool.map(lambda run: outcome(*run[3:]), runs))
        grouped = {}
        for (label, index, name, _, args, _), answer in zip(runs, answers, strict=True):
            grouped.setdefault((label, index), {})[name] = (args, answer)
        problems, decisions = [], {}
        details = {label: (kind, data, edits) for label, kind, data, edits in inputs}
        for (label, index), by_name in grouped.items():
            kind, data, edits = details[label]
            answers = {name: answer for name, (_, answer) in by_name.items()}
            why = disagreement(answers)
            code = next(iter(answers.values()))["exit"]
            if why is None and label.startswith("unedited-") and code == 2:
                why = "the unedited base was refused"
            decisions[code] = decisions.get(code, 0) + (why is None)
            if why is None:
                continue
            template = readers[kind][index]
            problems.append((label, template, why))
            keep = options.keep / label
            keep.mkdir(parents=True, exist_ok=True)
            (keep / Path(bases[kind]).name).write_bytes(data)
            (keep / f"reader-{index}.json").write_text(
                json.dumps(
                    {
                        "seed": options.seed,
                        "base": kind,
                        "edits": edits,
                        "reader": template,
                        "why": why,
                        "answers": {
                            name: {
                                "exit": answer["exit"],
                                "stdout": answer["stdout"].decode("utf-8", "replace"),
                                "stderr": answer["stderr"].decode("utf-8", "replace"),
                                "files": sorted(answer["files"]),
                            }
                            for name, answer in answers.items()
                        },
                    },
                    indent=2,
                    ensure_ascii=False,
                    default=str,
                ),
                encoding="utf-8",
            )
    mutants = len(inputs) - len(bases)
    for label, template, why in problems:
        print(f"{label} {' '.join(template)}: {why}")
    if problems:
        print(
            f"Readers: {len(problems)} of {len(grouped)} decisions differ across the "
            f"three command lines (seed {options.seed}); inputs in {options.keep}"
        )
        return 1
    shutil.rmtree(options.keep, ignore_errors=True)
    summary = ", ".join(
        f"{count} exit {code}" for code, count in sorted(decisions.items())
    )
    print(
        f"Readers: the three command lines decide {mutants} mutants of {len(bases)} "
        f"bases alike with every reader, {len(grouped)} decisions ({summary}), "
        f"seed {options.seed}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

# 0046 - One command line in three runtimes

**Accepted.** The Python, C# and TypeScript command lines read arguments by one
grammar, argparse's, and write and print the same bytes: the files of a run,
report, comparison and pool, the JSON lines they print, and UTF-8 on a pipe on
every system. `conformance/compare.py` compares all three where it compared
Python and TypeScript
([#58](https://github.com/yoichiozaki/perturb/issues/58)).

## Context

The .NET command line had its own option reader, and its files their own
serializer:

| Command | Python, TypeScript | C# |
|---|---|---|
| `run experiments/refund.json --seed +5 --dry-run` | exit 2 | exit 0, seed 5 |
| `run experiments/refund.json --seed=5 --dry-run` | exit 0 | exit 2 |
| `run --dry-run experiments/refund.json` | exit 0 | exit 2 |
| `run --help` | exit 0, usage | exit 2, `Could not find file '...\--help'` |

- C# read help only as the first argument and integers with a leading `+` in
  one place and not in another. TypeScript's reader, which copied argparse,
  still differed in corners: it read `-5` and `-x y` as options, reported an
  unknown option before a later `--help`, and refused a bad integer only after
  reading every option.
- A `--stop-file` of spaces was accepted, naming a file or, on Windows, where
  trailing spaces are dropped, the current folder; `explore` had no
  `--stop-file`; there was no `--version`.
- `validate <folder>` listed definitions in the file system's order on .NET and
  in UTF-16 order in TypeScript, and read a folder named `x.json` as a file.
- C# wrote `stats.json`, `pool.json` and `comparison.json` as compact JSON
  with `1` for the float `1.0`, `run.json` with the design's fields in another
  order, `junit.xml` with another declaration and escaping, `\uXXXX` in upper
  case for `<`, `>`, `&`, `'` and `+`, and its own line ends; it printed the
  summaries compact. On Windows, Python and .NET wrote a pipe in the locale's or
  console's code page, so a name outside it failed (Python) or became `?`
  (.NET). `compare.py` compared files only between Python and TypeScript.

## Decision

- **Grammar.** Each command line reads its arguments as Python 3.11 to 3.13's
  argparse reads the Python parser's, with abbreviations off (ADR 0049 holds
  the messages to that grammar on every supported Python minor):
  - options before or after the paths, as `--name value` or `--name=value`;
    `--` ends the options;
  - a value is an argument that does not start with `-`, is `-`, is a negative
    number (`^-\d+$|^-\d*\.\d+$`) or holds a space;
  - an option given twice is an error, except `--manifest`;
  - `-h` or `--help` prints the usage and exits 0 where argparse meets it: an
    invalid value, choice or repeated option before it is an error, an unknown
    option before it is not;
  - an integer is `^-?[0-9]+$`, checked when its option is read; its range is
    checked by the command;
  - unknown options and extra positional arguments are reported together, in
    their order, after the required arguments, as `unrecognized arguments:`.

  The C# command line has an option reader of its own,
  `Perturb.Cli.Arguments`, with these rules; TypeScript's follows them.
- **Options.** `--version` prints `perturb <SDK version>` and exits 0.
  `explore` takes `--stop-file`. A `--stop-file` of only spaces, tabs and line
  breaks is a usage error in every command that takes one.
- **Validate.** `validate <folder>` reads the regular files whose names end in
  `.json`, in the order of the names' code points, as Python compares `str`.
- **Bytes.** The .NET and TypeScript writers write what the Python SDK writes:
  `json.dumps` with only printable ASCII and `\uXXXX` in lower case per UTF-16
  unit; a float as Python's `repr` (`1.0`, `1e-05`); compact `run.json` with
  the fields in the order of Python's record and definition; `stats.json`,
  `pool.json` and `comparison.json` indented by two spaces; `junit.xml` with
  `<?xml version='1.0' encoding='utf-8'?>` and ElementTree's escaping; the
  report's embedded data as compact JSON with `<` as `\u003c`; and the
  platform's line ends in every text file. The JSON lines a command prints use
  `json.dumps`'s default separators. C#'s `Run.ToJson()` and the `ToJson()` of
  `Statistics`, `Pool` and `Comparison` write Python's floats; `Run.ToJson()`
  writes the whole record as Python does.
- **Encoding.** A command line that writes to a pipe or a file writes UTF-8 on
  every system; a terminal keeps its own encoding.

## Consequences

- [`conformance/arguments.json`](../../conformance/arguments.json) holds 41
  cases of arguments and a folder of names that sort differently by code point,
  UTF-16 unit and case. The three suites run them, and `compare.py` runs them
  through the three command lines, which must exit alike and print the same
  dry-run plans and `validate` lines.
- `compare.py`'s `same_files` compares the files of every command line, so a
  run, report, comparison or pool from .NET is the bytes Python writes, apart
  from the manifest.
- `perturb run --help` prints the usage in every command line; a script that
  relied on C# reading `+5` as a seed, or on `--version` being unknown, now
  gets exit 2 or a version.
- Each command line prints its own SDK's version: Python and .NET `1.0.0`,
  TypeScript `0.1.0`. ADR 0049 later made TypeScript's version the release
  with `-preview`, `1.0.0-preview`.
- `stats.json`, `pool.json` and `comparison.json` written by .NET are indented
  and hold `1.0` where they held `1`; a reader that parses JSON sees the same
  values. Earlier files are read as before.

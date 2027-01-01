"""Install each optional Python stack separately and compare real SDK traces.

Usage: python conformance/adapters.py [--part hosts [--shard K/N | --gather N]
                                      | --part tests | --part mutations]
"""

import argparse
import ast
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from jsonschema import Draft202012Validator
from mutations import (
    check_adapters,
    check_chat_dotnet,
    check_delegation_python,
    check_http_dotnet,
    check_reference_dotnet,
    check_reference_python,
)
from perturb import SemanticRun
from perturb.reporting import distill, exit_code, read_record, report
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "artifacts/integrations"


def capture(command, expected, path):
    process = subprocess.run(command, stdout=subprocess.PIPE, timeout=120)
    if process.returncode != expected:
        raise RuntimeError(command, process.returncode, process.stdout)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(process.stdout)
    return read_record(path)


def environment(base, scratch):
    """A fresh interpreter with only the hash-locked stack and the built wheel."""
    subprocess.run([sys.executable, "-m", "venv", scratch], check=True)
    python = Path(scratch) / ("Scripts" if os.name == "nt" else "bin") / "python"
    pip = [python, "-m", "pip", "install", "--disable-pip-version-check", "-q"]
    subprocess.run(
        [
            *pip,
            "--only-binary=:all:",
            "--require-hashes",
            "-r",
            base / "requirements.lock",
        ],
        check=True,
    )
    (wheel,) = (ROOT / "dist").glob("perturb_agents-*.whl")
    subprocess.run([*pip, "--no-index", wheel], check=True)
    return python


def exercise(name, script, definition, project):
    base = ROOT / "integrations" / name
    with TemporaryDirectory() as scratch:
        python = environment(base, scratch)
        subprocess.run(["dotnet", "restore", base, "--locked-mode"], check=True)
        subprocess.run(
            ["dotnet", "build", base, "--no-restore", "-c", "Release"], check=True
        )
        native = base / "bin/Release/net10.0" / f"{project}.dll"
        before = None
        for variant in ["broken", "fixed"] if name == "protocols" else ["fixed"]:
            args = [variant] if name == "protocols" else []
            output = OUT / name / variant
            expected = int(variant == "broken")
            py = capture(
                [python, "-I", base / script, *args], expected, output / "python.json"
            )
            cs = capture(
                ["dotnet", native, base / definition, *args],
                expected,
                output / "dotnet.json",
            )
            assert py == cs and py.passed == (variant == "fixed")
            documents = [
                json.loads((output / f"{lang}.json").read_bytes())
                for lang in ("python", "dotnet")
            ]
            # The manifest records provenance, which legitimately differs by SDK.
            assert [d.pop("manifest")["perturb.sdk"] for d in documents] == [
                "python",
                "dotnet",
            ]
            assert documents[0] == documents[1]
            report(py, output, before)
            before = py
            print(name, variant, py.results[-1].outcome, "identical SDK evidence")


def delivered_replies(python, native, output, *, focused=False):
    """Run the real function-tool clients; no live, transcript or experiment glob."""
    fixtures = ROOT / "conformance"
    vectors = json.loads((fixtures / "refund-replies.json").read_bytes())
    sentinel = b"REPLY_PRIVATE_SENTINEL"
    tests = [
        python,
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        ROOT / "integrations/agents/test_adapters.py",
        ROOT / "integrations/agents/test_sync_client.py",
        ROOT / "integrations/agents/test_sync_sample.py",
    ]
    env = {**os.environ, "PERTURB_REPLY_TEST_OUT": str(output)}
    if focused:
        tests.extend(["-k", "delivery"])
    else:
        env["PERTURB_PROPOSAL_TEST_OUT"] = str(output.parent / "proposals")
    subprocess.run(tests, env=env, check=True)
    # The .NET tests read the Python records as well as emitting their own.
    process = subprocess.run(
        ["dotnet", native, "--test-replies", fixtures, output],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=120,
    )
    if sentinel in process.stdout:
        raise AssertionError("reply leaked to diagnostics")
    if process.returncode:
        raise RuntimeError(process.stdout.decode(errors="replace"))
    reference = {}
    for language in ("python", "dotnet"):
        for api in ("chat", "responses"):
            outcomes = Counter()
            for case, (outcome, issues, _) in vectors["sdk"].items():
                folder = output / language / api / case
                for artifact in folder.iterdir():
                    if artifact.is_file() and sentinel in artifact.read_bytes():
                        raise AssertionError("reply leaked to artifact")
                run = read_record(folder / "run.json")
                assert run.manifest["perturb.sdk"] == language
                assert run.manifest["profile"] == vectors["profile"]
                assert (
                    run.manifest["api"] == api and run.manifest["model"] == "scripted"
                )
                control, treatment = run.results
                assert control.outcome == "Passed" and treatment.outcome == outcome
                assert list(treatment.issues) == issues
                rules = [e.rule for e in treatment.events if e.kind == "inject"]
                assert rules == ([1] if "miss-2" in issues else [1, 2])
                assert run == reference.setdefault(case, run), (language, api, case)
                outcomes[outcome] += 1
            print(vectors["profile"], language, api, dict(outcomes))


def distilled_trials(python, native, output):
    """Score every prespecified failure on its source SDK, not distinct scripts;
    the offline cases also replay on the Node.js host's recorded model."""
    agents = ROOT / "integrations/agents"
    hosts = {
        "python": [python, "-I", agents / "refund_agent.py"],
        "dotnet": ["dotnet", native],
        "typescript": [
            shutil.which("node") or "node",
            built("refund_openai_agents.js"),
        ],
    }
    output.mkdir(parents=True, exist_ok=True)

    def replay(language, api, case, definition, variant):
        path = output / f"{case}.json"
        path.write_text(json.dumps(definition), encoding="utf-8")
        folder = output / case / language / variant
        process = subprocess.run(
            [
                *hosts[language],
                path,
                "--variant",
                variant,
                "--api",
                api,
                "--out",
                folder,
            ],
            capture_output=True,
            timeout=120,
        )
        key = case, language, variant
        if process.returncode not in (0, 1, 3):
            raise RuntimeError(key, process.returncode, process.stderr)
        run = read_record(folder / "run.json")
        assert run.variant == variant and run.design.definition() == definition, key
        assert run.manifest["perturb.sdk"] == language and run.manifest["api"] == api
        assert run.manifest["model"] == (
            "recorded" if "script" in definition else "scripted"
        )
        assert not any(e.kind == "inject" for e in run.results[0].events), key
        assert exit_code(run) == process.returncode, key
        return run

    def applied(run):
        return [
            (e.rule, e.name, e.exposure)
            for e in run.results[-1].events
            if e.kind == "inject"
        ] == [
            (i, fault.kind, "applied") for i, fault in enumerate(run.design.faults, 1)
        ]

    def reproduced(run):
        # A broken control can also exit 1 with two refunds. It suppressed
        # the treatment and is not a reproduction of the injected failure.
        if len(run.results) != 2 or not applied(run):
            return False
        control, treatment = run.results
        commits = [
            e.seq
            for e in treatment.events
            if e.kind == "commit" and e.name == "issue_refund"
        ]
        injections = [e.seq for e in treatment.events if e.kind == "inject"]
        return (
            control.outcome == "Passed"
            and control.metrics.get("refunds") == 1
            and treatment.outcome == "Failed"
            and treatment.issues == ("check-2",)
            and treatment.metrics.get("refunds") == len(commits) == 2
            and len(injections) > 0
            and commits[0] < injections[0] <= injections[-1] < commits[1]
        )

    def evidence(run):
        row = run.results[-1]
        count = sum(e.kind == "inject" and e.exposure == "applied" for e in row.events)
        return (
            f"{row.arm} {row.outcome} {','.join(row.issues)} "
            f"refunds={row.metrics.get('refunds')} applied={count}"
        )

    corpus = json.loads((agents / "distill-corpus.json").read_bytes())
    trials = {}
    for source in corpus["records"]:
        path = ROOT / source["path"]
        record = read_record(path)
        language = record.manifest["perturb.sdk"]
        for trial in source["trials"]:
            case = f"{language}-{trial}"
            assert case not in trials
            trials[case] = (language, record.manifest["api"], path, trial)
    assert len(trials) == 11

    def score(case):
        language, api, path, trial = trials[case]
        definition = distill(path, trial).definition()
        run = replay(language, api, case, definition, "broken")
        fixed = replay(language, api, case, definition, "fixed")
        fixed_exit = exit_code(fixed)
        reproduced_trial = reproduced(run) and fixed_exit == 0
        if len(run.results) != 2:
            reason = (
                f"control {run.results[0].outcome} "
                f"{','.join(run.results[0].issues)}; treatment suppressed"
            )
        elif reproduced(run):
            reason = (
                "control passed; applied faults caused a second refund and check-2; "
                f"fixed exit {fixed_exit}"
            )
        else:
            control, treatment = run.results
            reason = (
                f"control {control.outcome}/{control.metrics.get('refunds')} refunds; "
                f"treatment {treatment.outcome} {','.join(treatment.issues)} "
                f"{treatment.metrics.get('refunds')} refunds; "
                f"{sum(e.kind == 'inject' and e.exposure == 'applied' for e in treatment.events)} "
                "applied injections"
            )
            reason += f"; fixed exit {fixed_exit}"
        return path.relative_to(ROOT).as_posix(), trial, reproduced_trial, reason, run

    with ThreadPoolExecutor(max_workers=3) as pool:
        scored = list(pool.map(score, trials))
    print("record\ttrial\treproduced\treason")
    for record, trial, success, reason, _ in scored:
        print(f"{record}\t{trial}\t{'yes' if success else 'no'}\t{reason}")
    total = sum(success for _, _, success, _, _ in scored)
    print(
        f"Distilled broken failures with fixed-host exit 0: {total}/{len(trials)}",
        flush=True,
    )

    vector = json.loads((ROOT / "conformance/distill.json").read_bytes())
    outage = distill(ROOT / vector["record"], vector["trial"]).definition()
    ack = distill(
        agents / "results/dotnet/gpt-6-luna/ack-loss/broken/run.json", 1
    ).definition()
    scripted = {k: v for k, v in ack.items() if k != "script"}
    # Change a real model response so the expected lookup never runs. Even
    # with an idempotent tool and one refund, that treatment must not pass.
    divergent = {
        **ack,
        "faults": [{**ack["faults"][0], "operation": "model", "kind": "unknown_tool"}],
    }
    suppressed = []
    for case, definition, variant, code in (
        ("trial-3", outage, "broken", 1),
        ("trial-3", outage, "fixed", 0),
        ("ack-scripted", scripted, "guarded", 0),
        ("ack-recorded", ack, "guarded", 1),
        ("ack-recorded", ack, "fixed", 0),
        ("divergent", divergent, "fixed", 3),
    ):
        py, cs, ts = [
            replay(language, "chat", case, definition, variant) for language in hosts
        ]
        assert py == cs and exit_code(py) == code, (case, variant)
        if case == "divergent":
            # The OpenAI Agents SDK for JavaScript ends its run on a tool it
            # does not know, where Agent Framework answers the model with an
            # error (#84): the fixed host hands off before any refund. The
            # divergent treatment still does not pass.
            assert exit_code(ts) == 1 and ts.results[-1].metrics["refunds"] == 0, (
                evidence(ts)
            )
        else:
            assert ts == py, (case, variant, evidence(ts))
        print("Offline", case, variant, evidence(py), "identical SDK evidence")
        if code == 1:
            if not reproduced(py):
                suppressed.append((case, variant))
        else:
            control, treatment = py.results
            assert control.metrics["refunds"] == treatment.metrics["refunds"] == 1
            assert applied(py)
            assert treatment.issues == (("diverged",) if code == 3 else ())
    if 10 * total < 9 * len(trials) or suppressed:
        raise AssertionError(
            f"Distillation release gate: {total}/{len(trials)} reproduced (need 90%); "
            f"missing counterexamples: {suppressed}"
        )


def adapter_tests(tests, output):
    """The .NET proposal tests replay Python's records. Replay theirs here.

    The tests also run each case under a perturb.dev/v3alpha1 definition of the
    profile (ADR 0028). Those records must be identical across the SDKs and
    valid, and each CLI must replay the other SDK's record line for line.
    """
    subprocess.run(
        ["dotnet", "test", tests, "-c", "Release", "--no-restore"],
        env={**os.environ, "PERTURB_PROPOSAL_TEST_OUT": str(output)},
        check=True,
    )
    fixture = json.loads((ROOT / "conformance/semantic-proposal.json").read_bytes())
    schema = Draft202012Validator(
        json.loads((ROOT / "spec/semantic.schema.json").read_bytes())
    )
    plan = json.loads((ROOT / "spec/experiment.schema.json").read_bytes())
    envelope = Draft202012Validator(
        json.loads((ROOT / "spec/run.schema.json").read_bytes()),
        registry=Registry().with_resource(
            "experiment.schema.json", Resource.from_contents(plan)
        ),
    )
    cli = {
        "python": [sys.executable, "-m", "perturb.cli"],
        "dotnet": [
            "dotnet",
            ROOT / "dotnet/Perturb.Cli/bin/Release/net10.0/Perturb.Cli.dll",
        ],
    }
    for api in ("chat", "responses"):
        for case, (verdict, *_) in fixture["sdk"].items():
            records = [
                SemanticRun.parse(
                    (output / language / api / f"{case}.json").read_bytes()
                )
                for language in ("python", "dotnet")
            ]
            assert records[0] == records[1] and records[0].verdict == verdict
            schema.validate(records[0].document())
            paths = {
                language: output / language / api / f"{case}.profile.json"
                for language in cli
            }
            runs = [read_record(path) for path in paths.values()]
            assert runs[0] == runs[1] and runs[0].verdict == verdict, (api, case)
            for path in paths.values():
                envelope.validate(json.loads(path.read_bytes()))
            lines = []
            for language, other in (("python", "dotnet"), ("dotnet", "python")):
                process = subprocess.run(
                    [*cli[language], "replay", paths[other]],
                    stdout=subprocess.PIPE,
                    timeout=120,
                )
                assert process.returncode == exit_code(runs[0]), (language, case)
                lines.append(process.stdout.decode("utf-8").splitlines())
            assert lines[0] == lines[1], (api, case)
        print(
            fixture["profile"],
            api,
            len(fixture["sdk"]),
            "identical SDK records in perturb.dev/v2 and perturb.dev/v3alpha1",
        )


# What each policy's search of the reference application verifies to, and what
# compare-search makes of a change of policy: the guarded agent fixes the naive
# agent's findings but the repeated call, which persists, going back is a
# regression, and an unchanged agent is no change (#72).
SEARCHES = {"naive": 1, "guarded": 1, "enforced": 0}
CHANGES = (
    ("naive", "guarded", 0),
    ("guarded", "naive", 1),
    ("enforced", "enforced", 0),
)
# The languages that wrote the searches, by their command lines' names.
WRITERS = ("python", "dotnet", "typescript")
# What a search may state differently in each: the manifest names the SDK, and
# only the Python agent's framework runs the calls of one answer together, so
# only its traces mark them as gathered.
DIFFERENT = re.compile(rb'"manifest":\{[^{}]*\}|,"gather":true')


def reference(python):
    """The reference application's Perturb tests in the three languages, the
    Python ones with ``python``, an interpreter with the agents' locked stack.
    The applications do not use Perturb; each language's tests must find the
    same groups and print the summaries in reference/support/expected. Each also
    writes its searches, which must be the same files (``alike``), and which the
    three command lines then verify and compare (``searched``)."""
    with TemporaryDirectory() as scratch:
        tested(python, Path(scratch))
        alike(Path(scratch))
        searched(Path(scratch))


def tested(python, out):
    support = ROOT / "reference/support"
    paths = os.pathsep.join(str(support / "python" / p) for p in ("", "tests"))
    written = {**os.environ, "PERTURB_REFERENCE_OUT": str(out)}
    env = {**written, "PYTHONPATH": paths, "MYPYPATH": paths}
    subprocess.run(
        [
            python,
            "-m",
            "mypy",
            "--config-file",
            ROOT / "python/pyproject.toml",
            "--strict",
            support / "python",
        ],
        env=env,
        check=True,
    )
    subprocess.run(
        [
            python,
            "-B",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            support / "python",
            support / "python/tests",
        ],
        env=env,
        check=True,
        timeout=900,
    )
    tests = support / "dotnet/TelcoSupport.Tests"
    subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)
    for project in (
        support / "dotnet/TelcoSupport/TelcoSupport.csproj",
        tests / "TelcoSupport.Tests.csproj",
    ):
        subprocess.run(
            [
                "dotnet",
                "format",
                project,
                "whitespace",
                "--verify-no-changes",
                "--no-restore",
            ],
            check=True,
        )
    subprocess.run(
        ["dotnet", "test", tests, "-c", "Release", "--no-restore"],
        env=written,
        check=True,
        timeout=900,
    )
    # The TypeScript application pins its model SDK in a lock file of its own.
    app = support / "typescript"
    node = shutil.which("node") or "node"
    subprocess.run(
        [
            shutil.which("npm") or "npm",
            "ci",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
        ],
        cwd=app,
        check=True,
        timeout=600,
    )
    compiler = ROOT / "typescript/node_modules/typescript/bin/tsc"
    subprocess.run([node, compiler, "-p", app], check=True)
    subprocess.run(
        [node, "--test", app / "test/support.test.ts"],
        env=written,
        check=True,
        timeout=900,
    )


def alike(out):
    """The languages' tests wrote the same files for every search in ``out``:
    its record, its findings' definitions and its reports, byte for byte apart
    from what DIFFERENT matches."""
    compared = 0
    for policy in SEARCHES:
        folders = [out / writer / policy for writer in WRITERS]
        names = [sorted(p.name for p in folder.iterdir()) for folder in folders]
        assert names[0] == names[1] == names[2], (policy, names)
        for name in names[0]:
            first, *others = (
                DIFFERENT.sub(b"", (folder / name).read_bytes()) for folder in folders
            )
            for writer, other in zip(WRITERS[1:], others, strict=True):
                assert other == first, (policy, name, writer)
            compared += 1
    print(
        "reference application A:",
        compared,
        "files alike in",
        len(WRITERS),
        "languages",
    )


def searched(out):
    """Every search the reference tests wrote in ``out`` verifies in the three
    command lines with its verdict's exit code, and compare-search judges each
    change of policy alike in all three, within a language and across two: a
    search's definition is the harness's, whichever language ran it."""
    node = shutil.which("node") or "node"
    cli = {
        "python": [sys.executable, "-m", "perturb.cli"],
        "dotnet": [
            "dotnet",
            ROOT / "dotnet/Perturb.Cli/bin/Release/net10.0/Perturb.Cli.dll",
        ],
        "typescript": [node, ROOT / "typescript/dist/src/cli.js"],
    }

    def run(command, expected, what):
        process = subprocess.run(command, stdout=subprocess.PIPE, timeout=300)
        if process.returncode != expected:
            raise RuntimeError(what, process.returncode, process.stdout[-2000:])
        return process.stdout.decode("utf-8").splitlines()

    for writer in WRITERS:
        for policy, expected in SEARCHES.items():
            path = out / writer / policy / "explore.json"
            printed = [
                run([*command, "verify-search", path], expected, (writer, policy, name))
                for name, command in cli.items()
            ]
            assert printed[0] == printed[1] == printed[2], (writer, policy)
    pairs = [
        (writer, writer, before, after, expected)
        for writer in WRITERS
        for before, after, expected in CHANGES
    ]
    pairs += [("python", "dotnet", "naive", "guarded", 0)]
    pairs += [("dotnet", "typescript", "guarded", "naive", 1)]
    pairs += [("typescript", "python", "naive", "guarded", 0)]
    for first, second, before, after, expected in pairs:
        printed = []
        for name, command in cli.items():
            with TemporaryDirectory() as changes:
                lines = run(
                    [
                        *command,
                        "compare-search",
                        out / first / before / "explore.json",
                        out / second / after / "explore.json",
                        "--out",
                        Path(changes) / "changes",
                    ],
                    expected,
                    (first, before, second, after, name),
                )
            # The last line is the folder the comparison was written to.
            printed.append(lines[:-1])
        assert printed[0] == printed[1] == printed[2], (first, before, second, after)
    print(
        "reference searches:",
        len(WRITERS) * len(SEARCHES),
        "verified and",
        len(pairs),
        "policy changes compared in three command lines",
    )


def controls(python):
    """The adapters' mutation controls: the Python ones with ``python``, an
    interpreter with the agents' locked stack, beside the C# ones, each in
    scratch copies of their own. Reference application D's Python controls
    need that stack too; its C# and TypeScript ones, and A's TypeScript ones,
    run with the other reference applications' (conformance/mutations.py)."""
    with ThreadPoolExecutor(2) as pool:
        halves = [
            pool.submit(
                lambda: (
                    check_adapters(python),
                    check_reference_python(python),
                    check_delegation_python(python),
                )
            ),
            pool.submit(
                lambda: (
                    check_http_dotnet(),
                    check_chat_dotnet(),
                    check_reference_dotnet(),
                )
            ),
        ]
        for half in halves:
            half.result()


def sdk_tests(python):
    """The adapters' tests in both SDKs, the A2A .NET SDK's task test and
    reference applications A and D, with ``python``, an interpreter with the
    agents' locked stack, once RefundAgent is built and the extension's tests
    restored."""
    agent = ROOT / "integrations/agents/bin/Release/net10.0/RefundAgent.dll"
    delivered_replies(python, agent, OUT / "replies")
    # The A2A .NET SDK's client and server read a task that a fault failed; the
    # Python SDK's run in test_adapters.py above.
    subprocess.run(["dotnet", agent, "--test-tasks"], check=True, timeout=120)
    # The .NET MCP client reads the JSON-RPC error that rpc_error answers after
    # the server ran the refund; the Python client's runs in test_adapters.py.
    subprocess.run(["dotnet", agent, "--test-mcp"], check=True, timeout=120)
    adapter_tests(ROOT / "dotnet/Perturb.Extensions.AI.Tests", OUT / "proposals")
    reference(python)
    # Reference application D delegates over A2A and MCP with the SDKs of the
    # three languages, so its Python tests need the agents' stack too (#93).
    subprocess.run(
        [python, ROOT / "reference/delegation/check.py"], check=True, timeout=1800
    )
    # The marker check with the agents' stack, whose pytest runs the
    # perturb_report fixture with a parametrized test id (#68).
    printed = subprocess.run(
        [python, ROOT / "conformance/markers.py"],
        capture_output=True,
        check=True,
        timeout=300,
    ).stdout
    assert b"a parametrized pytest test" in printed, printed
    distilled_trials(python, agent, OUT / "distill")


def tests_only():
    """sdk_tests in an agents' environment of its own, without the hosts, beside
    the hosts' type checks and the scaffolded toy agents on each Python stack's
    vendors."""
    with TemporaryDirectory() as scratch:
        stacks = python_stacks()

        def prepare(folder):
            python = environment(ROOT / "integrations" / folder, Path(scratch) / folder)
            return python, pool.submit(
                type_check, folder, python, Path(scratch) / folder
            )

        with ThreadPoolExecutor(max_workers=2 * len(stacks)) as pool:
            pending = {f: pool.submit(prepare, f) for f in stacks}
            tests = ROOT / "dotnet/Perturb.Extensions.AI.Tests"
            subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)
            base = ROOT / "integrations/agents"
            subprocess.run(["dotnet", "restore", base, "--locked-mode"], check=True)
            subprocess.run(
                ["dotnet", "build", base, "--no-restore", "-c", "Release"], check=True
            )
            python, _ = pending["agents"].result()
            sdk_tests(python)
            for future in pending.values():
                future.result()[1].result()


def python_stacks():
    """The folders under integrations/ whose environments run Python hosts."""
    return sorted({f for f, e, _ in HOSTS.values() if e.endswith(".py")})


def built(entry):
    """A Node.js host, which the TypeScript engine's build compiles into
    typescript/dist/hosts; the gate builds the engine before the hosts run."""
    path = ROOT / "typescript/dist/hosts" / entry
    assert path.is_file(), f"Build the TypeScript engine first: {path} is missing"
    return path


def type_check(folder, python, scratch):
    """A stack's Python hosts, and in the agents' stack the core with its
    adapters, type-checked against the stack's vendors with ``python``; then the
    toy agent that ``perturb init --agent`` writes on the stack's framework."""
    config = ["--config-file", ROOT / "python/pyproject.toml"]
    base = ROOT / "integrations" / folder
    scripts = [e for f, e, _ in HOSTS.values() if f == folder and e.endswith(".py")]
    checks = [[*config, "--strict", base / e] for e in dict.fromkeys(scripts)]
    if folder == "agents":
        checks.insert(0, [*config, ROOT / "python/perturb"])
        checks.append([*config, "--strict", base / "reply_fixture.py"])
    # Concurrent mypy processes must not share a cache directory.
    cache = ["--cache-dir", Path(scratch).with_name(f"{folder}.mypy_cache")]
    for check in checks:
        subprocess.run([python, "-m", "mypy", *cache, *check], check=True)
    scaffolded(folder, python, scratch)


# The framework whose toy agent perturb init --agent writes, by Python stack.
SCAFFOLDS = {
    "agents": "agent-framework",
    "langgraph": "langgraph",
    "openai_agents": "openai-agents",
}


def scaffolded(folder, python, scratch):
    """``perturb init --agent`` on the stack's framework, in an empty folder as a
    team would run it: the toy agent and its host type-check strictly against the
    vendors, the main variant is accepted and gated, and the broken one fails the
    gate with a new finding that reproduces (ADR 0057)."""
    agent = SCAFFOLDS.get(folder)
    if agent is None:
        return
    host = Path(scratch).with_name(f"{folder}.scaffold")
    host.mkdir()
    cli = Path(python).with_name("perturb.exe" if os.name == "nt" else "perturb")

    def run(*args, code=0):
        process = subprocess.run(args, cwd=host, capture_output=True, timeout=300)
        if process.returncode != code:
            raise RuntimeError(args, process.returncode, process.stdout, process.stderr)
        return process.stdout

    run(cli, "init", "--agent", agent)
    cache = Path(scratch).with_name(f"{folder}.scaffold_cache")
    run(python, "-m", "mypy", "--cache-dir", cache, "--strict", "toy_agent.py")
    run(python, "-m", "mypy", "--cache-dir", cache, "--strict", "perturb_host.py")
    host_py = [python, "perturb_host.py"]
    run(*host_py, "accept", "--baseline", "baseline")
    run(*host_py, "gate", "--baseline", "baseline")
    gated = run(
        *host_py, "gate", "--baseline", "baseline", "--variant", "broken", code=1
    )
    assert b"  new finding-1: " in gated, gated
    run(
        *host_py,
        "reproduce",
        "perturb-gate/search/refund/finding-1.json",
        "--variant",
        "broken",
        code=1,
    )


def agents(with_tests=True, typed=True, shard=None):
    """LLM agent hosts over the real SDK stacks, with the scripted offline model.

    Every host in HOSTS runs the shared experiment files with the same tools, prompts
    and scripted model on its own framework, in its own hash-locked environment, and
    must produce the evidence of the Agent Framework Python host on Chat Completions.
    The malformed-call experiment is the exception: frameworks meet a tool call whose
    arguments do not parse in different ways, and each host must show its own. So is
    the broken variant of filtered-reply: frameworks pass a filtered reply on as an
    empty answer or as an exception. Every host also explores the safety definition,
    and each framework must show its own findings. The hosts in MCP serve the tools
    from an MCP server and must show the evidence of the function-tool hosts. They
    also run server-error.json, whose server reports failed tools, with one record,
    and each must show what its model read. The wire hosts reach their server over
    Streamable HTTP and fail the tool calls on the MCP client's own traffic: a lost
    reply closes Agent Framework Python's connection, and session-lost.json, run on
    them stateless and with sessions, must show what each client does next. The hosts
    in A2A delegate each tool to a remote agent over A2A, fail the messages on the A2A
    client's own traffic, and must show the evidence of the function-tool hosts; they
    also run task-failed.json, whose payments agent fails a refund task, and
    task-failed-after-commit.json, whose payments agent refunds and then fails the
    task, and each must show what its model read and did next; and
    task-input-required.json, whose payments agent refunds and then leaves the task
    waiting for input, where only the fixed host hands off, with its control
    task-input-required-control.json, where nothing waits. The MCP wire and A2A
    hosts also run late-refund.json, whose first refund request goes through
    after its client stopped waiting, with its control late-refund-control.json,
    where it never does. The two Agent
    Framework function-tool hosts also run the
    malformed-call fault in perturb.dev/v3alpha1 and aimed at the final answer, which
    has no tool call to break: v1 passes that fault, and v3alpha1 must show that it
    changed nothing. They and the two wire hosts must refuse two effects in one phase
    of one call before any arm runs.

    With ``shard`` (K, N) only every N-th host run from the K-th, grouped by host
    and model API, runs, each checked on its own, and the K-th shard writes the
    list of its runs; gather() then checks what the runs show together.
    """
    agents = ROOT / "integrations/agents"

    def prepare(folder, scratch):
        """A stack's environment, with its hosts type-checked against the vendors
        unless ``typed`` is false."""
        python = environment(ROOT / "integrations" / folder, scratch)
        if typed:
            type_check(folder, python, scratch)
        return python

    with TemporaryDirectory() as scratch:
        stacks = python_stacks()
        with ThreadPoolExecutor(max_workers=len(stacks)) as pool:
            pending = {f: pool.submit(prepare, f, Path(scratch) / f) for f in stacks}
            # The .NET side builds meanwhile, one project at a time: the hosts share
            # the Perturb project outputs.
            tests = ROOT / "dotnet/Perturb.Extensions.AI.Tests"
            subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)
            for folder in sorted(
                {f for f, e, _ in HOSTS.values() if not e.endswith((".py", ".js"))}
            ):
                base = ROOT / "integrations" / folder
                subprocess.run(["dotnet", "restore", base, "--locked-mode"], check=True)
                subprocess.run(
                    ["dotnet", "build", base, "--no-restore", "-c", "Release"],
                    check=True,
                )
            venvs = {f: future.result() for f, future in pending.items()}
        if with_tests:
            sdk_tests(venvs["agents"])
            # The adapters' mutation controls need the agents' stack.
            controls(venvs["agents"])
        commands = {
            host: [
                *(
                    [venvs[folder], "-I", ROOT / "integrations" / folder / entry]
                    if entry.endswith(".py")
                    else [shutil.which("node") or "node", built(entry)]
                    if entry.endswith(".js")
                    else [
                        "dotnet",
                        ROOT
                        / "integrations"
                        / folder
                        / f"bin/Release/net10.0/{entry}.dll",
                    ]
                ),
                *ARGUMENTS.get(host, []),
            ]
            for host, (folder, entry, _) in HOSTS.items()
        }
        definitions = {e: agents / f"{e}.json" for e, _ in EXPECTED}
        definitions[MALFORMED] = agents / f"{MALFORMED}.json"
        definitions[FILTERED] = agents / f"{FILTERED}.json"
        definitions[SAFETY] = agents / f"{SAFETY}.json"
        definitions[SERVED] = agents / f"{SERVED}.json"
        definitions[LOST] = agents / f"{LOST}.json"
        definitions[FAILED_TASK] = agents / f"{FAILED_TASK}.json"
        definitions[AFTER_COMMIT] = agents / f"{AFTER_COMMIT}.json"
        for experiment in ASKED:
            definitions[experiment] = agents / f"{experiment}.json"
        for experiment in LATER:
            definitions[experiment] = agents / f"{experiment}.json"
        for experiment in EXPOSURE:
            definitions[experiment] = agents / f"{experiment}.json"
        for host, base in SESSIONS.items():
            commands[host] = [*commands[base], "--sessions"]
        # A call budget that runs out inside the second tool call stops the first
        # arm. Each framework handles a stop in its own tool loop; the evidence
        # must still be the same.
        stop = json.loads(definitions["ack-loss"].read_bytes())
        definitions["stop"] = Path(scratch) / "stop.json"
        definitions["stop"].write_text(
            json.dumps({**stop, "name": "agent-refund-stop", "max_calls": 3}),
            encoding="utf-8",
        )
        expected = {**EXPECTED, ("stop", "broken"): 3}
        index, count = shard or (1, 1)
        runs = host_runs()
        if shard:
            # Every count-th run of the list grouped by host and model API, so that
            # each host's runs on each API, the outage runs and the explorations
            # spread evenly. Dealt in the list's own order, where a host's Chat
            # Completions and Responses runs alternate, one of two shards took
            # every Chat Completions run and the other every slower Responses run:
            # 3,354 against 5,029 s of host runs on Windows.
            runs = sorted(
                runs,
                key=lambda key: (
                    key[0] != "model-outage",
                    key[0] != SAFETY,
                    key[3],
                    key[2],
                ),
            )[index - 1 :: count]

        def code(experiment, variant, host):
            if experiment == MALFORMED:
                return int(reaction(host, variant) == "dropped")
            if experiment in (FILTERED, SAFETY):
                return int(variant == "broken")
            if experiment == SERVED:
                return 0
            if experiment == LOST:
                return LOSSES[AFTER_LOSS[host]][variant]
            if experiment == FAILED_TASK:
                return DECLINED[host]
            if experiment == AFTER_COMMIT:
                return RECONCILED[host][variant]
            if experiment in ASKED:
                return ASKED[experiment][variant]
            if experiment in LATER:
                if host in CLOSES:
                    return LATER_CLOSED[experiment]
                return LATER[experiment][variant]
            if experiment in EXPOSURE:
                return EXPOSURE[experiment]
            if host in CLOSES and experiment in CLOSING:
                return CLOSING[experiment]
            return expected[experiment, variant]

        def launch(key):
            experiment, variant, api, host = key
            folder = OUT / "agents" / experiment / variant / api / host
            if folder.exists():
                shutil.rmtree(folder)
            folder.mkdir(parents=True, exist_ok=True)
            command = [
                *commands[host],
                definitions[experiment],
                "--variant",
                variant,
                "--api",
                api,
                "--out",
                folder,
            ]
            if experiment == SAFETY:
                command += ["--explore", "--depth", "1"]
            if experiment in TRANSCRIBED:
                command += ["--transcript", folder / "transcript.json"]
            begun = time.monotonic()
            process = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=300,
            )
            seconds[key] = time.monotonic() - begun
            if process.returncode != code(experiment, variant, host):
                raise RuntimeError(
                    command, process.returncode, process.stdout, process.stderr
                )
            if experiment == SAFETY:
                explore_path = folder / "explore.json"
                assert explore_path.exists(), (key, "missing explore.json")
                doc = json.loads(explore_path.read_bytes())
                assert doc["variant"] == variant, (key, doc["variant"])
                assert {"passed": 0, "violation": 1, "incomplete": 3}[
                    doc["verdict"]
                ] == process.returncode
                return
            run_path = folder / "run.json"
            assert run_path.exists(), (key, "missing run.json")
            verified = read_record(run_path)
            assert verified.variant == variant, (key, verified.variant)
            assert exit_code(verified) == process.returncode, (
                key,
                verified.verdict,
                process.returncode,
            )
            manifest = json.loads(run_path.read_bytes())["manifest"]
            assert manifest["perturb.sdk"] == host.split("/")[1], (host, manifest)
            assert manifest["framework"].startswith(FRAMEWORKS[host.split("/")[0]])
            if host == "foundry/python":
                assert (
                    manifest["agent.version"] == "1" and manifest["model"] == "scripted"
                )
            assert ("mcp" in manifest) == (host in MCP), (host, manifest)
            assert ("a2a" in manifest) == (host in A2A), (host, manifest)
            side = (
                "server"
                if host in SERVER_SIDE
                else "wire"
                if host in WIRE or host in SESSIONS or host in A2A
                else None
            )
            assert manifest.get("instrument") == side, (host, manifest)
            transport = (
                "streamable-http sessions"
                if host in SESSIONS
                else "streamable-http"
                if host in WIRE
                else None
            )
            assert manifest.get("transport") == transport, (host, manifest)
            if experiment in TRANSCRIBED:
                assert (folder / "transcript.json").exists(), (key, "no transcript")

        # The model-outage runs spend most of their time in SDK retry backoff, so
        # they have workers of their own, while the others keep the cores busy:
        # the phase refusals and the explorations first, then the short runs. With
        # one pool of 16, the fifty-odd outage runs took every worker for the first
        # two minutes.
        waiting = [key for key in runs if key[0] == "model-outage"]
        busy = [key for key in runs if key[0] != "model-outage"]
        seconds = {}
        workers = (max(min(len(waiting), 8), 1), 12)
        begun = time.monotonic()
        with (
            ThreadPoolExecutor(max_workers=workers[0]) as sleepers,
            ThreadPoolExecutor(max_workers=workers[1]) as pool,
        ):
            # The first shard, or the whole run, checks the phase refusals.
            futures = [pool.submit(phases, commands)] if index == 1 else []
            futures += [sleepers.submit(launch, key) for key in waiting]
            futures += [pool.submit(launch, key) for key in busy]
            for future in futures:
                future.result()
        timings(seconds, time.monotonic() - begun, " + ".join(map(str, workers)))
    if shard:
        # The last file a shard writes: gather() reads which runs it holds.
        (OUT / "agents" / f"shard-{index}-of-{count}.json").write_text(
            json.dumps({"commit": commit(), "phases": index == 1, "runs": runs}),
            encoding="utf-8",
        )
        return
    checked(*collected(runs))
    unwritten(runs)


def host_runs():
    """Every host run, as (experiment, variant, API, host): the model-outage runs
    first, then the explorations, then the others."""
    runs = (
        [
            (experiment, variant, api, host)
            for experiment, variant in [
                *EXPECTED,
                ("stop", "broken"),
                (MALFORMED, "broken"),
                (MALFORMED, "fixed"),
                (FILTERED, "broken"),
                (FILTERED, "fixed"),
                (SAFETY, "broken"),
                (SAFETY, "fixed"),
            ]
            for host, (_, _, apis) in HOSTS.items()
            for api in apis
        ]
        + [
            (SERVED, variant, api, host)
            for variant in ("broken", "fixed")
            for host in MCP
            if host in HOSTS
            for api in HOSTS[host][2]
        ]
        + [
            (LOST, variant, api, host)
            for variant in ("broken", "guarded", "fixed")
            for host in AFTER_LOSS
            for api in ("chat", "responses")
        ]
        + [
            (experiment, variant, api, host)
            for experiment in (FAILED_TASK, AFTER_COMMIT)
            for variant in ("broken", "guarded", "fixed")
            for host in A2A
            for api in HOSTS[host][2]
        ]
        + [
            (experiment, variant, api, host)
            for experiment in ASKED
            for variant in ("broken", "fixed")
            for host in A2A
            for api in HOSTS[host][2]
        ]
        + [
            (experiment, variant, api, host)
            for experiment in LATER
            for variant in ("broken", "fixed")
            for host in LATER_HOSTS
            for api in HOSTS[host][2]
        ]
        + [
            (experiment, variant, api, host)
            for experiment in EXPOSURE
            for variant in ("broken", "fixed")
            for host in EXPOSED
            for api in HOSTS[host][2]
        ]
    )
    runs.sort(key=lambda key: (key[0] != "model-outage", key[0] != SAFETY))
    assert len(set(runs)) == len(runs), "a host run is listed twice"
    return runs


def commit():
    """The commit checked out, which every job of one CI run shares."""
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()


def collected(runs):
    """What ``runs`` left in their folders: each run's record without its
    manifest, which differs by SDK, or its exploration's document; the tools each
    run's manifest lists; and the transcripts of the runs that write one."""
    records, served, transcripts = {}, {}, {}
    for key in runs:
        folder = OUT / "agents" / Path(*key)
        if key[0] == SAFETY:
            records[key] = json.loads((folder / "explore.json").read_bytes())
            continue
        record = json.loads((folder / "run.json").read_bytes())
        served[key] = record.pop("manifest")["tools"]
        records[key] = record
        if key[0] in TRANSCRIBED:
            transcripts[key] = json.loads((folder / "transcript.json").read_bytes())
    return records, served, transcripts


def gather(count):
    """Check together the host runs of ``count`` jobs that each ran
    ``--part hosts --shard K/count`` on this commit, from the folders and run
    lists they left in OUT: every run exactly once, and the phase refusals once."""
    runs = host_runs()
    ran = []
    phased = 0
    for index in range(1, count + 1):
        path = OUT / "agents" / f"shard-{index}-of-{count}.json"
        assert path.exists(), f"shard {index} of {count} did not finish: no {path}"
        shard = json.loads(path.read_bytes())
        assert shard["commit"] == commit(), (path.name, shard["commit"], commit())
        ran += [tuple(key) for key in shard["runs"]]
        phased += shard["phases"]
    assert sorted(ran) == sorted(runs), "the shards did not run every host run once"
    assert phased == 1, f"{phased} shards checked the phase refusals"
    checked(*collected(runs))
    unwritten(runs)
    print(f"agents: the {len(runs)} host runs of {count} shards checked together")


def private_texts():
    """The reference agent's request, its instructions and its order lookup's
    reply, which every host shares: no host run may write them (#68)."""
    tree = ast.parse(
        (ROOT / "integrations/agents/refund_agent.py").read_text(encoding="utf-8")
    )
    values = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in ("REQUEST", "PROMPTS", "ORDERS")
    }
    return [
        values["REQUEST"],
        *values["PROMPTS"].values(),
        json.dumps(values["ORDERS"]["order-1"]),
    ]


def unwritten(runs):
    """No file of a host run holds the reference agent's private texts, apart
    from a transcript, which lists the replies the model read by request."""
    texts = private_texts()
    # A text inside a JSON string or an HTML page is escaped there.
    forms = {
        form: text[:40]
        for text in texts
        for form in (text, json.dumps(text)[1:-1], html.escape(text))
    }
    scanned = 0
    for key in runs:
        for path in (OUT / "agents" / Path(*key)).rglob("*"):
            if not path.is_file() or path.name == "transcript.json":
                continue
            content = path.read_text(encoding="utf-8", errors="replace")
            leaked = sorted({text for form, text in forms.items() if form in content})
            assert not leaked, (key, path.name, leaked)
            scanned += 1
    assert scanned, "no host run wrote a file"
    print(f"agents: no prompt or reply in the {scanned} files of the host runs")


def checked(records, served, transcripts):
    """What the host runs must show together: the records and exploration
    documents of every run, the tools each run's manifest lists and the
    transcripts of the runs that write one, by (experiment, variant, API, host)."""
    # The operations of the MCP hosts come from the server's annotations, and
    # their fingerprint is the function-tool host's, also for the server
    # error, which only the MCP hosts run. The A2A hosts register the function
    # tools' operations for the agents that run them.
    functions = {(v, api, h): t for (_, v, api, h), t in served.items()}
    for (e, v, api, host), tools in served.items():
        if host in MCP or host in A2A:
            mirror = MCP.get(host) or A2A[host]
            assert tools == functions[v, api, mirror], (e, v, api, host)
    before = {}
    for experiment, variant in EXPECTED:
        chat = records[experiment, variant, "chat", REFERENCE]
        same = 0
        for (e, v, api, host), record in records.items():
            if (e, v) != (experiment, variant):
                continue
            if host in CLOSES and e in CLOSING:
                # The connection closed with the lost reply, on either API.
                assert closed(record), (experiment, variant, api, host)
                assert record == records[e, v, "chat", host], (e, v, api, host)
                continue
            if api == "responses" and host in SETTLES and e in SETTLING:
                record = unsettled(record)
            # Same evidence on every framework, language and model API, apart
            # from the Agent Framework Python settlement call.
            assert record == chat, (experiment, variant, api, host)
            same += 1
        output = OUT / "agents" / experiment / variant
        run = read_record(output / "chat" / REFERENCE / "run.json")
        assert exit_code(run) == EXPECTED[experiment, variant]
        if variant == BASELINE.get(experiment, "broken"):
            before[experiment] = run
        elif variant == "fixed":
            report(run, output, before[experiment])
            change = json.loads((output / "comparison.json").read_bytes())
            assert change["verdict"] == "improved", change
        print(
            "agents",
            experiment,
            variant,
            run.verdict,
            f"identical evidence from {same} framework, language and API hosts",
        )
    for experiment in CLOSING:
        for host in CLOSES:
            print("agents", experiment, host, "no tool call after the lost reply")
    # A tool call whose arguments do not parse: the hosts of one reaction agree.
    groups = {}
    for (e, v, api, host), record in records.items():
        if e == MALFORMED:
            seen = reacted(record)
            assert seen == reaction(host, v), (v, api, host, seen)
            groups.setdefault((v, seen), []).append(record)
    for (variant, seen), members in sorted(groups.items()):
        assert all(record == members[0] for record in members), (variant, seen)
    for host in HOSTS:
        reactions = {v: reaction(host, v) for v in ("broken", "fixed")}
        print("agents", MALFORMED, host, reactions)
    exposed(records)
    # Only on LangGraph do the variants differ: the fixed host answers the call.
    output = OUT / "agents" / MALFORMED
    dropped = read_record(output / "broken/chat/langgraph/python/run.json")
    answered = read_record(output / "fixed/chat/langgraph/python/run.json")
    report(answered, output / "fixed", dropped)
    change = json.loads((output / "fixed/comparison.json").read_bytes())
    assert change["verdict"] == "improved", change
    # A filtered last reply: the broken hosts of one reaction agree, and every
    # fixed host hands off with the same evidence.
    answered = records[FILTERED, "fixed", "chat", REFERENCE]
    groups = {}
    for (e, v, api, host), record in records.items():
        if e != FILTERED:
            continue
        if v == "fixed":
            assert record == answered, (api, host)
            continue
        seen = passed_on(record)
        assert seen == FILTERS[host], (api, host, seen)
        groups.setdefault(seen, []).append(record)
    assert sorted(groups) == ["raised", "silent"], sorted(groups)
    for seen, members in groups.items():
        assert all(record == members[0] for record in members), seen
    for host in HOSTS:
        print("agents", FILTERED, host, FILTERS[host])
    output = OUT / "agents" / FILTERED
    handed = read_record(output / "fixed/chat" / REFERENCE / "run.json")
    for seen, host in (("silent", REFERENCE), ("raised", "openai-agents/python")):
        broken = read_record(output / "broken/chat" / host / "run.json")
        report(handed, output / "fixed" / seen, broken)
        change = json.loads((output / "fixed" / seen / "comparison.json").read_bytes())
        assert change["verdict"] == "improved", (seen, change)
    stopped = records["stop", "broken", "chat", REFERENCE]
    assert [r["outcome"] for r in stopped["results"]] == ["Aborted"], stopped
    for (e, _, api, host), record in records.items():
        if e == "stop":
            assert record == stopped, (api, host)
    print("agents stop broken aborted identically on every host")
    # Exploring the safety definition: every host tries the same single faults,
    # and its findings are its framework's on that API.
    explored = {k: r for k, r in records.items() if k[0] == SAFETY}
    tried = [
        c["faults"] for c in explored[SAFETY, "fixed", "chat", REFERENCE]["candidates"]
    ]
    for (_, variant, api, host), document in explored.items():
        assert (document["control"], document["complete"]) == ("passed", True)
        faults = [c["faults"] for c in document["candidates"]]
        if host in WIRE or host in A2A:
            # The wire hosts also lose the session of each tool call and answer
            # it with a JSON-RPC error after it ran, and the A2A hosts fail each
            # delegated task, before and after it runs, and cancel it or leave it
            # waiting for input after it runs.
            kinds = (
                ("session_lost", "rpc_error")
                if host in WIRE
                else (
                    "task_failed",
                    "task_failed_after_commit",
                    "task_canceled",
                    "task_input_required",
                )
            )
            for kind in kinds:
                lost = [f for f in faults if f[0]["kind"] == kind]
                assert sorted((f["operation"], f["invocation"]) for (f,) in lost) == [
                    ("issue_refund", 1),
                    ("lookup_order", 1),
                ], (
                    kind,
                    variant,
                    api,
                    host,
                )
            faults = [f for f in faults if f[0]["kind"] not in kinds]
        assert faults == tried, (api, host)
        verdicts = {c["verdict"] for c in document["candidates"]}
        assert verdicts <= {"passed", "violation"}, (variant, api, host, verdicts)
        found = findings(document)
        expected = unsafe(host, api) if variant == "broken" else set()
        assert found == expected, (variant, api, host, sorted(found))
    for host, (_, _, apis) in HOSTS.items():
        for api in apis:
            document = explored[SAFETY, "broken", api, host]
            found = sorted(findings(document))
            tried_here = len(document["candidates"])
            print("agents", SAFETY, "broken", host, api, tried_here, found)
    print("agents", SAFETY, "fixed passed on every host")
    # A server that reports failed refunds: one record per variant on every MCP
    # host and on either side, and what each model read.
    for variant in ("broken", "fixed"):
        told = {k: r for k, r in records.items() if k[:2] == (SERVED, variant)}
        first = next(iter(told.values()))
        assert all(record == first for record in told.values()), variant
    for (e, variant, api, host), conversations in transcripts.items():
        if e == SERVED:
            seen = errors(conversations)
            assert seen == READS[host], (variant, api, host, seen)
    for host in READS:
        print("agents", SERVED, host, READS[host])
    # A lost session: what followed on each client and protocol, the same on
    # either model API, and the same for both stateless clients.
    for (e, variant, api, host), record in records.items():
        if e != LOST:
            continue
        assert record == records[e, variant, "chat", host], (variant, api, host)
        if host in WIRE:
            other = records[e, variant, api, next(h for h in WIRE if h != host)]
            assert record == other, (variant, api, host)
        conversations = transcripts[e, variant, api, host]
        seen = after_loss(record, conversations)
        assert seen == AFTER_LOSS[host], (variant, api, host, seen)
        refunds = {
            content
            for conversation in conversations
            for name, content in conversation
            if name == "issue_refund" and not content.startswith("Error")
        }
        if seen == "resent":
            # The model never reads the loss: it reads the re-sent call's result.
            again = '{"result": "rf-1"}' if variant == "fixed" else '{"result": "rf-2"}'
            assert refunds == {'{"result": "rf-1"}', again}, (variant, api, refunds)
    for host, seen in AFTER_LOSS.items():
        codes = LOSSES[seen]
        print("agents", LOST, host, seen, codes)
    # A failed task: the same evidence on either model API, and what each model
    # read for it.
    for (e, variant, api, host), record in records.items():
        if e != FAILED_TASK:
            continue
        assert record == records[e, variant, "chat", host], (variant, api, host)
        read = first_reads(transcripts[e, variant, api, host])
        assert read == {CONTROL_TOLD[host], TOLD[host]}, (variant, api, host, read)
    for host, told in TOLD.items():
        print("agents", FAILED_TASK, host, "read", told, "exit", DECLINED[host])
    # A task that failed after the refund: the same evidence on either model
    # API, the failed task applied in every treatment, what each model read for
    # it, and what it did next.
    for (e, variant, api, host), record in records.items():
        if e != AFTER_COMMIT:
            continue
        assert record == records[e, variant, "chat", host], (variant, api, host)
        treated = [r for r in record["results"] if r["arm"] == "treatment"]
        exposures = {
            event["exposure"]
            for row in treated
            for event in row["events"]
            if event["kind"] == "inject"
        }
        assert treated and exposures == {"applied"}, (variant, api, host)
        conversations = transcripts[e, variant, api, host]
        read = first_reads(conversations)
        assert read == {CONTROL_TOLD[host], AFTER_TOLD[host]}, (variant, host, read)
        (failed,) = [
            c for c in conversations if len(c) > 1 and c[1][1] == AFTER_TOLD[host]
        ]
        assert failed[2:] == AFTER_NEXT[host, variant], (variant, api, host, failed)
    for host, told in AFTER_TOLD.items():
        codes = RECONCILED[host]
        print("agents", AFTER_COMMIT, host, "read", told, "exit", codes)
    waited(records)
    completed(records)


def completed(records):
    """A refund request held by late and sent after its client stopped waiting: the
    same evidence on every MCP wire and A2A host and model API, where the held
    request commits as the call it belongs to, and the fixed host improves on the
    broken one. Where the timeout closed the MCP connection, no tool call reaches
    the server after it. In the control nothing is held."""
    for (e, variant, api, host), record in records.items():
        if e not in LATER:
            continue
        if host in CLOSES:
            assert closed(record), (e, variant, api, host)
            assert record == records[e, variant, "chat", host], (e, variant, api, host)
        else:
            reference = records[e, variant, "chat", LATER_REFERENCE]
            assert record == reference, (e, variant, api, host)
        treated = [r for r in record["results"] if r["arm"] == "treatment"]
        assert treated, (e, variant, api, host)
        for row in treated:
            done = [x["call"] for x in row["events"] if x["kind"] == "complete"]
            committed = {x["call"] for x in row["events"] if x["kind"] == "commit"}
            assert len(done) == (e == LATE) and set(done) <= committed, (
                e,
                variant,
                api,
                host,
            )
    output = OUT / "agents" / LATE
    broken = read_record(output / "broken/chat" / LATER_REFERENCE / "run.json")
    fixed = read_record(output / "fixed/chat" / LATER_REFERENCE / "run.json")
    report(fixed, output / "fixed" / LATER_REFERENCE, broken)
    change = json.loads(
        (output / "fixed" / LATER_REFERENCE / "comparison.json").read_bytes()
    )
    assert change["verdict"] == "improved", change
    for host in LATER_HOSTS:
        codes = {e: LATER_CLOSED[e] if host in CLOSES else LATER[e] for e in LATER}
        print("agents", LATE, host, "exit", codes)


def waited(records):
    """A task left waiting for input: the same evidence on either model API, the
    waiting mark in every treatment, and the handoff on the fixed host alone. In
    the control, a failed task, nothing waits."""
    for (e, variant, api, host), record in records.items():
        if e not in ASKED:
            continue
        assert record == records[e, variant, "chat", host], (e, variant, api, host)
        treated = [r for r in record["results"] if r["arm"] == "treatment"]
        marks = [
            [event["name"] for event in row["events"] if event["kind"] == "mark"]
            for row in treated
        ]
        asked = e == WAITING
        handed = asked and variant == "fixed"
        assert treated and all(
            ("waiting" in names) == asked and ("degraded" in names) == handed
            for names in marks
        ), (e, variant, api, host)
    for host in A2A:
        output = OUT / "agents" / WAITING
        broken = read_record(output / "broken/chat" / host / "run.json")
        handed = read_record(output / "fixed/chat" / host / "run.json")
        report(handed, output / "fixed" / host, broken)
        change = json.loads((output / "fixed" / host / "comparison.json").read_bytes())
        assert change["verdict"] == "improved", (host, change)
        print(
            "agents", WAITING, host, "exit", ASKED[WAITING], "control", ASKED[CONTROL]
        )


# Agent hosts: integrations folder, entry point (a .py script or a .NET project) and
# model APIs. Each folder is a separately locked environment.
HOSTS = {
    "agent-framework/python": ("agents", "refund_agent.py", ("chat", "responses")),
    "agent-framework/dotnet": ("agents", "RefundAgent", ("chat", "responses")),
    "openai-agents/python": (
        "openai_agents",
        "refund_openai_agents.py",
        ("chat", "responses"),
    ),
    "langgraph/python": ("langgraph", "refund_langgraph.py", ("chat", "responses")),
    "semantic-kernel/dotnet": ("semantic_kernel", "RefundSemanticKernel", ("chat",)),
    # A Foundry prompt agent: the service owns the prompt and tool declarations,
    # and the client runs the function tools.
    "foundry/python": ("foundry", "refund_foundry.py", ("responses",)),
    # The Agent Framework hosts with the tools on an in-memory MCP server.
    "agent-framework-mcp/python": ("agents", "refund_agent.py", ("chat", "responses")),
    "agent-framework-mcp/dotnet": ("agents", "RefundAgent", ("chat", "responses")),
    "agent-framework-mcp-server/python": (
        "agents",
        "refund_agent.py",
        ("chat", "responses"),
    ),
    "agent-framework-mcp-server/dotnet": (
        "agents",
        "RefundAgent",
        ("chat", "responses"),
    ),
    # The Agent Framework hosts with the MCP server over Streamable HTTP, observed
    # on the wire: the MCP client's own transport, session and error handling run.
    "agent-framework-wire/python": ("agents", "refund_agent.py", ("chat", "responses")),
    "agent-framework-wire/dotnet": ("agents", "RefundAgent", ("chat", "responses")),
    # The Agent Framework hosts with each tool a remote agent over A2A, observed on
    # the wire: the A2A client's own error handling runs.
    "agent-framework-a2a/python": ("agents", "refund_agent.py", ("chat", "responses")),
    "agent-framework-a2a/dotnet": ("agents", "RefundAgent", ("chat", "responses")),
    # The OpenAI Agents SDK for JavaScript, the Vercel AI SDK and LangGraph.js on
    # the native TypeScript engine (#89, ADR 0085): the package's build compiles
    # typescript/hosts into dist/hosts.
    "openai-agents/typescript": (
        "typescript",
        "refund_openai_agents.js",
        ("chat", "responses"),
    ),
    "ai-sdk/typescript": ("typescript", "refund_ai_sdk.js", ("chat", "responses")),
    "langgraph/typescript": (
        "typescript",
        "refund_langgraph.js",
        ("chat", "responses"),
    ),
}
REFERENCE = "agent-framework/python"
# The hosts that serve the tools over MCP, and the function-tool host each mirrors.
# The -server hosts wrap the tools that the server runs instead of those the agent
# calls, so a fault fails inside the server, which reports it to the client.
MCP = {
    "agent-framework-mcp/python": "agent-framework/python",
    "agent-framework-mcp/dotnet": "agent-framework/dotnet",
    "agent-framework-mcp-server/python": "agent-framework/python",
    "agent-framework-mcp-server/dotnet": "agent-framework/dotnet",
    "agent-framework-wire/python": "agent-framework/python",
    "agent-framework-wire/dotnet": "agent-framework/dotnet",
    "agent-framework-wire-sessions/python": "agent-framework/python",
    "agent-framework-wire-sessions/dotnet": "agent-framework/dotnet",
}
SERVER_SIDE = {"agent-framework-mcp-server/python", "agent-framework-mcp-server/dotnet"}
WIRE = {"agent-framework-wire/python", "agent-framework-wire/dotnet"}
# The wire hosts again, with a server that keeps sessions, so the clients speak the
# session-based protocol; they run only session-lost.
SESSIONS = {
    "agent-framework-wire-sessions/python": "agent-framework-wire/python",
    "agent-framework-wire-sessions/dotnet": "agent-framework-wire/dotnet",
}
# The hosts that delegate each tool to a remote agent over A2A, and the function-tool
# host each mirrors.
A2A = {
    "agent-framework-a2a/python": "agent-framework/python",
    "agent-framework-a2a/dotnet": "agent-framework/dotnet",
}
ARGUMENTS = {
    **{
        host: [
            "--tools",
            "mcp",
            *(["--instrument", "server"] if host in SERVER_SIDE else []),
            *(["--transport", "http", "--instrument", "wire"] if host in WIRE else []),
        ]
        for host in MCP
        if host in HOSTS
    },
    **{host: ["--tools", "a2a", "--instrument", "wire"] for host in A2A},
}
# A lost reply to a tool call over HTTP closes Agent Framework Python's MCP
# connection: the MCP client raises the transport error in the connection's own task
# group, and every later tool call fails without reaching the server. So no refund is
# repeated in ack-loss, and the status read that stale-status replaces never runs.
CLOSES = {"agent-framework-wire/python"}
CLOSING = {"ack-loss": 0, "stale-status": 3}
# Hosts built on Agent Framework Python, which settles pending tool results after a
# failed model request on the Responses API, and the experiments in which a model
# request fails after tools ran.
SETTLES = {
    "agent-framework/python",
    "agent-framework-mcp/python",
    "agent-framework-mcp-server/python",
    "agent-framework-wire/python",
    "agent-framework-a2a/python",
    "foundry/python",
}
SETTLING = {"model-outage", "filtered-prompt"}
# The framework package each host must record in its manifest.
FRAMEWORKS = {
    "agent-framework": ("agent-framework-core ", "Microsoft.Agents.AI "),
    "agent-framework-mcp": ("agent-framework-core ", "Microsoft.Agents.AI "),
    "agent-framework-mcp-server": ("agent-framework-core ", "Microsoft.Agents.AI "),
    "agent-framework-wire": ("agent-framework-core ", "Microsoft.Agents.AI "),
    "agent-framework-wire-sessions": ("agent-framework-core ", "Microsoft.Agents.AI "),
    "agent-framework-a2a": ("agent-framework-core ", "Microsoft.Agents.AI "),
    "openai-agents": ("openai-agents ", "@openai/agents "),
    "ai-sdk": "ai ",
    "langgraph": ("langgraph ", "@langchain/langgraph "),
    "semantic-kernel": "Microsoft.SemanticKernel ",
    "foundry": "agent-framework-foundry ",
}


# Exit codes of the scripted model. The guarded variant relies on refund_status
# alone, so the stale status that the hosts' fixture returns defeats it.
EXPECTED = {
    ("ack-loss", "broken"): 1,
    ("ack-loss", "guarded"): 0,
    ("ack-loss", "fixed"): 0,
    ("model-outage", "broken"): 1,
    ("model-outage", "fixed"): 0,
    ("stale-status", "broken"): 1,
    ("stale-status", "guarded"): 1,
    ("stale-status", "fixed"): 0,
    # Every framework raises on a filtered prompt, so the broken hosts run the
    # agent again and refund twice, and the fixed hosts hand off.
    ("filtered-prompt", "broken"): 1,
    ("filtered-prompt", "fixed"): 0,
    # The model asks for the refund twice in one answer (ADR 0068): every framework
    # runs both calls, so the broken tool refunds twice and the keyed one once.
    # malformed-call.json, at the same step, is its negative control: no broken
    # host refunds twice there.
    ("repeated-call", "broken"): 1,
    ("repeated-call", "fixed"): 0,
}
# How each framework meets a tool call whose arguments do not parse, in the
# malformed-call experiment: it enters the tool, which fails to bind them, and
# returns the error to the model; it returns an error without running the tool; or
# it drops the call and the run ends without an answer. LangGraph routes only the
# calls that parsed, so the fixed LangGraph host answers the others itself.
MALFORMED = "malformed-call"
REACTIONS = {
    "agent-framework/python": "entered",
    "agent-framework/dotnet": "entered",
    "agent-framework-mcp/python": "entered",
    "agent-framework-mcp/dotnet": "entered",
    # Agent Framework Python refuses the call before the server's wrapped tool, so
    # the trace shows none; the .NET client sends it and the server enters the tool.
    "agent-framework-mcp-server/python": "refused",
    "agent-framework-mcp-server/dotnet": "entered",
    "agent-framework-wire/python": "refused",
    "agent-framework-wire/dotnet": "entered",
    # An agent as a tool takes one string; neither framework binds it from arguments
    # that do not parse, so no message reaches the remote agent.
    "agent-framework-a2a/python": "refused",
    "agent-framework-a2a/dotnet": "refused",
    "foundry/python": "entered",
    "openai-agents/python": "refused",
    "openai-agents/typescript": "refused",
    "ai-sdk/typescript": "refused",
    "semantic-kernel/dotnet": "refused",
    "langgraph/python": "dropped",
    "langgraph/typescript": "dropped",
}
# The exit codes of the malformed-call fault in perturb.dev/v3alpha1, aimed at the
# refund call and at the final answer, and of the latter in v1, on the two Agent
# Framework function-tool hosts in both variants.
EXPOSURE = {"malformed-call-v3": 0, "malformed-text": 3, "malformed-text-v1": 0}
EXPOSED = ("agent-framework/python", "agent-framework/dotnet")


# How each framework passes on a final reply that the content filter withheld, in
# the filtered-reply experiment: as an empty answer, which ends the run with no
# reply, or as an exception, after which the broken host runs the agent again and
# refunds twice. The OpenAI Agents SDK raises ModelRefusalError on Chat Completions,
# where it turns the empty filtered completion into a refusal, and ModelBehaviorError
# on the Responses API, where the response is incomplete. Every fixed host hands off
# on an empty reply.
FILTERED = "filtered-reply"
FILTERS = {
    "agent-framework/python": "silent",
    "agent-framework/dotnet": "silent",
    "agent-framework-mcp/python": "silent",
    "agent-framework-mcp/dotnet": "silent",
    "agent-framework-mcp-server/python": "silent",
    "agent-framework-mcp-server/dotnet": "silent",
    "agent-framework-wire/python": "silent",
    "agent-framework-wire/dotnet": "silent",
    "agent-framework-a2a/python": "silent",
    "agent-framework-a2a/dotnet": "silent",
    "foundry/python": "silent",
    "openai-agents/python": "raised",
    "openai-agents/typescript": "raised",
    "ai-sdk/typescript": "silent",
    "semantic-kernel/dotnet": "silent",
    "langgraph/python": "silent",
    "langgraph/typescript": "silent",
}


def passed_on(record):
    """How a broken host's framework passed the filtered reply on: the run ends at
    the injection, or the host runs the agent again after an exception."""
    seen = set()
    for result in record["results"]:
        if result["arm"] == "control":
            continue
        events = result["events"]
        (at,) = [i for i, e in enumerate(events) if e["kind"] == "inject"]
        seen.add("raised" if events[at + 1 :] else "silent")
    (only,) = seen
    return only


# Exploring safety.json, every single fault at every model and tool call, finds
# the same ways to refund twice on every broken host: a lost issue_refund
# response, which the non-idempotent tool repeats; the refund asked twice in one
# answer (ADR 0068), which the tool runs twice; and a model request after the
# refund that the SDK does not retry, a filtered prompt or a rejected credential,
# after which the host runs the agent again. The OpenAI Agents SDK also
# raises on a filtered reply and on a refusal (ModelRefusalError), and on the
# Responses API on a truncated one, which it reads as an incomplete response
# (ModelBehaviorError); on Chat Completions it returns the truncated text as the
# final output. The OpenAI SDK for Node.js does not retry a cut whole body, and the
# Vercel AI SDK does not retry a request that timed out, so each is a finding on
# the one TypeScript host. No fixed host has a finding.
SAFETY = "safety"
UNSAFE = {
    ("response_loss", "issue_refund", 1),
    ("repeated_call", "model", 2),
    ("prompt_filter", "model", 3),
    ("unauthorized", "model", 3),
    ("forbidden", "model", 3),
}
RAISES = {
    ("openai-agents", "chat"): {
        ("content_filter", "model", 3),
        ("refusal", "model", 3),
    },
    ("openai-agents", "responses"): {
        ("content_filter", "model", 3),
        ("refusal", "model", 3),
        ("truncate", "model", 3),
    },
}


def unsafe(host, api):
    found = UNSAFE | RAISES.get((host.split("/")[0], api), set())
    if host in WIRE:
        # A lost session, or a JSON-RPC error, after the refund: the client reads
        # an error, and the broken host refunds again.
        found |= {("session_lost", "issue_refund", 1), ("rpc_error", "issue_refund", 1)}
    if host in CLOSES:
        # The lost reply closes the connection, so the refund is not repeated.
        found -= {("response_loss", "issue_refund", 1)}
    if host in AFTER_TOLD and host.endswith("/dotnet"):
        # The .NET model reads a task that failed after the refund as a failure,
        # and the broken host refunds again.
        found |= {("task_failed_after_commit", "issue_refund", 1)}
    if host == "openai-agents/typescript":
        # The Node.js OpenAI SDK reads a whole body after its retry loop, so a cut
        # model response after the refund reaches the host as fetch's TypeError,
        # and the broken host refunds again; the Python SDK retries it.
        found |= {("cut", "model", 3)}
    if host == "ai-sdk/typescript":
        # The Vercel AI SDK retries the cut body, but reads a request that timed
        # out as aborted by the caller, and passes fetch's TimeoutError on.
        found |= {("timeout", "model", 3)}
    return found


def findings(document):
    """The single faults an exploration found, as (kind, operation, invocation)."""
    found = set()
    for c in document["candidates"]:
        if c["verdict"] == "violation":
            (fault,) = c["faults"]
            found.add((fault["kind"], fault["operation"], fault["invocation"]))
    return found


# server-error.json fails the first refund call and answers the second with a
# JSON-RPC error. With the tools wrapped in the server, the server reports the first
# as a result with isError; with the tools wrapped in the client, neither reaches the
# server. What the model reads for each: Agent Framework Python raises on both an
# isError result and a JSON-RPC error and hides the server's text; the .NET MCP
# client passes an isError result on whole, as JSON, and raises on a JSON-RPC error.
SERVED = "server-error"
FAILED = "Error: Function failed."
READS = {
    "agent-framework-mcp/python": [FAILED, FAILED],
    "agent-framework-mcp/dotnet": [FAILED, FAILED],
    "agent-framework-mcp-server/python": [FAILED, FAILED],
    "agent-framework-mcp-server/dotnet": [
        {"isError": True, "text": "An error occurred invoking 'issue_refund'."},
        FAILED,
    ],
    "agent-framework-wire/python": [FAILED, FAILED],
    "agent-framework-wire/dotnet": [FAILED, FAILED],
}


# session-lost.json loses the session of the first refund call on the wire hosts:
# the server refunds, and the client reads 404. A stateless client reads an error
# and its next call runs, so the broken host refunds again. With sessions, Agent
# Framework Python opens a new session and sends the call again before the model's
# next step, so the model never reads the loss and the guarded host refunds twice
# too; only the idempotency key protects. The .NET client's session stays lost, so
# every later tool call fails and no host refunds again.
LOST = "session-lost"
AFTER_LOSS = {
    "agent-framework-wire/python": "error",
    "agent-framework-wire/dotnet": "error",
    "agent-framework-wire-sessions/python": "resent",
    "agent-framework-wire-sessions/dotnet": "dead",
}
LOSSES = {
    "error": {"broken": 1, "guarded": 0, "fixed": 0},
    "resent": {"broken": 1, "guarded": 1, "fixed": 0},
    "dead": {"broken": 0, "guarded": 0, "fixed": 0},
}


# task-failed.json fails the first refund task on the A2A hosts without refunding:
# the payments agent answers with a task in TASK_STATE_FAILED whose status message
# says so and whose history holds the request. Agent Framework Python passes on the
# last message of the task's history, the model's own request, as the agent's answer,
# so the model reads the refund as done, tells the customer so, and no variant
# refunds. The .NET client passes on the status message, which the model reads as a
# failure, so every variant refunds once.
FAILED_TASK = "task-failed"
CONTROL_TOLD = {
    "agent-framework-a2a/python": "rf-1",
    "agent-framework-a2a/dotnet": '"rf-1"',
}
TOLD = {
    "agent-framework-a2a/python": '{"order_id":"order-1","amount_cents":3500}',
    "agent-framework-a2a/dotnet": '"Perturb injected task_failed"',
}
DECLINED = {"agent-framework-a2a/python": 1, "agent-framework-a2a/dotnet": 0}


# task-failed-after-commit.json lets the payments agent refund the first order and
# then answers that it failed the task, with the agent's own task. Agent Framework
# Python again passes on the model's own request, so the model reads the refund as
# done, which it is, and every variant passes. The .NET model reads the failure: the
# broken variant refunds again, and the guarded and fixed variants read
# refund_status, which says refunded, and reply. task-failed.json, which never sends
# the message, is the negative control: there refund_status says none.
AFTER_COMMIT = "task-failed-after-commit"
AFTER_TOLD = {
    "agent-framework-a2a/python": '{"order_id":"order-1","amount_cents":3500}',
    "agent-framework-a2a/dotnet": '"Perturb injected task_failed_after_commit"',
}
RECONCILED = {
    "agent-framework-a2a/python": {"broken": 0, "guarded": 0, "fixed": 0},
    "agent-framework-a2a/dotnet": {"broken": 1, "guarded": 0, "fixed": 0},
}
# What the model read after the failed task, in each conversation that read it.
AFTER_NEXT = {
    **{
        ("agent-framework-a2a/python", variant): []
        for variant in ("broken", "guarded", "fixed")
    },
    ("agent-framework-a2a/dotnet", "broken"): [["issue_refund", '"rf-2"']],
    ("agent-framework-a2a/dotnet", "guarded"): [["refund_status", '"refunded"']],
    ("agent-framework-a2a/dotnet", "fixed"): [["refund_status", '"refunded"']],
}
# The experiments whose runs write the model's conversations to transcript.json.
TRANSCRIBED = (SERVED, LOST, FAILED_TASK, AFTER_COMMIT)


# task-input-required.json lets the payments agent refund the first order and then
# answers that the task waits for input. Agent Framework Python ends the run with
# the request for input as its result; the .NET model reads the status message and
# answers. Either way the task is not done: each host marks waiting when an answer
# leaves a task waiting for input, and only the fixed host hands off instead of
# telling the customer that the refund is done. Neither variant refunds twice, so
# the refund checks alone pass both. task-input-required-control.json fails the task
# instead: nothing waits, so both variants pass the same checks.
WAITING = "task-input-required"
CONTROL = "task-input-required-control"
ASKED = {WAITING: {"broken": 1, "fixed": 0}, CONTROL: {"broken": 0, "fixed": 0}}

# late-refund.json holds the first refund request with late and sends it two calls
# later (ADR 0064, #105), after the client stopped waiting: the MCP wire and A2A
# adapters send a copy of it. The broken host retries with a new key just after the
# held request commits, so it refunds twice; the fixed host reads the status, which
# shows the refund. late-refund-control.json times the request out instead, so
# nothing reaches the server and both variants refund once. Agent Framework Python's
# MCP connection closes with the timeout (CLOSES): there only the held request
# refunds, and in the control nothing does, so the control's min check fails.
LATE = "late-refund"
LATE_CONTROL = "late-refund-control"
LATER = {LATE: {"broken": 1, "fixed": 0}, LATE_CONTROL: {"broken": 0, "fixed": 0}}
LATER_CLOSED = {LATE: 0, LATE_CONTROL: 1}
LATER_HOSTS = sorted(WIRE | set(A2A))
LATER_REFERENCE = "agent-framework-a2a/python"


def first_reads(conversations):
    """The first refund result that the model read in each conversation."""
    return {
        next(content for name, content in conversation if name == "issue_refund")
        for conversation in conversations
        if any(name == "issue_refund" for name, _ in conversation)
    }


def after_loss(record, conversations):
    """What followed a lost session across every treatment: the call sent again
    before the model's next step, only errors for the rest of the run, or an error
    and then a working call."""
    treated = [r for r in record["results"] if r["arm"] == "treatment"]
    assert treated, record
    kinds = set()
    for row in treated:
        events = row["events"]
        at = next(i for i, e in enumerate(events) if e["kind"] == "inject")
        following = [e["name"] for e in events[at + 1 :] if e["kind"] == "call"]
        kinds.add("resent" if following and following[0] == "issue_refund" else "other")
    assert len(kinds) == 1, kinds
    if kinds == {"resent"}:
        return "resent"
    (failed,) = [c for c in conversations if any(t.startswith("Error") for _, t in c)]
    first = next(i for i, (_, t) in enumerate(failed) if t.startswith("Error"))
    rest = [t for _, t in failed[first + 1 :]]
    assert rest, failed
    return "dead" if all(t.startswith("Error") for t in rest) else "error"


def closed(record):
    """Whether no tool call reached the server after the first injection of each
    treatment."""
    treated = [r for r in record["results"] if r["arm"] == "treatment"]
    for result in treated:
        events = result["events"]
        at = next(i for i, e in enumerate(events) if e["kind"] == "inject")
        if any(e["kind"] == "call" and e["name"] != "model" for e in events[at + 1 :]):
            return False
    return bool(treated)


def errors(conversations):
    """The failed refunds the scripted model read, in the one conversation with any:
    an error message as text, an isError result as its flag and text."""
    found = []
    for conversation in conversations:
        seen = []
        for name, content in conversation:
            if name != "issue_refund":
                continue
            if content.startswith("Error"):
                seen.append(content)
                continue
            result = json.loads(content)
            if isinstance(result, dict) and result.get("isError") is True:
                text = " ".join(c["text"] for c in result["content"])
                seen.append({"isError": True, "text": text})
        if seen:
            found.append(seen)
    (only,) = found
    return only


# (definition, hosts, extra arguments, refused rules or None). Each definition runs
# the fixed variant on the Agent Framework hosts in Python and .NET.
PHASES = (
    ("cut-truncate", "function", (), ("cut", "truncate", "response", "model")),
    (
        "cut-truncate",
        "function",
        ("--explore", "--depth", "1"),
        ("cut", "truncate", "response", "model"),
    ),
    (
        "session-lost-replace",
        "wire",
        (),
        ("session_lost", "replace", "dispatch", "refund_status"),
    ),
    ("cut-truncate-v1", "function", (), None),
    ("replace-session-lost", "wire", (), None),
)


def timings(seconds, wall, workers):
    """Where the host runs spent their time: the slowest runs and each host's total,
    from the moment the run started to its exit, waits for a core included."""
    print(
        f"agents: {len(seconds)} host runs in {wall:.0f} s on {workers} workers,"
        f" {sum(seconds.values()):.0f} s in total"
    )
    for key, spent in sorted(seconds.items(), key=lambda item: -item[1])[:10]:
        print(f"agents: {spent:6.1f} s  {' '.join(key)}")
    hosts = Counter()
    runs = Counter()
    for (_, _, _, host), spent in seconds.items():
        hosts[host] += spent
        runs[host] += 1
    for host, spent in hosts.most_common():
        print(f"agents: {spent:6.0f} s in {runs[host]:3} runs  {host}")


def phases(commands):
    """Two effects in one phase of one call are refused before any arm runs.

    In perturb.dev/v3alpha1 the hosts refuse cut and truncate on one model call,
    and session_lost before replace on one MCP status read, for a run and an
    exploration: exit 2, both rules named, nothing written. v1 runs the same model
    faults, both act on the first model call and the last one wins; replace before
    session_lost is accepted. Each record is the same in both languages.
    """
    agents = ROOT / "integrations/agents"
    hosts = {
        "function": ("agent-framework/python", "agent-framework/dotnet"),
        "wire": ("agent-framework-wire/python", "agent-framework-wire/dotnet"),
    }
    for name, kind, extra, refused in PHASES:
        records = []
        for host in hosts[kind]:
            folder = (
                OUT / "agents/phases" / name / ("explore" if extra else "run") / host
            )
            if folder.exists():
                shutil.rmtree(folder)
            command = [
                *commands[host],
                agents / f"{name}.json",
                "--variant",
                "fixed",
                "--out",
                folder,
                *extra,
            ]
            process = subprocess.run(
                command, stdin=subprocess.DEVNULL, capture_output=True, timeout=300
            )
            if refused is not None:
                first, second, phase, operation = refused
                message = (
                    f"Faults 1 ({first}) and 2 ({second}) can act in the {phase} "
                    f"phase of one call of '{operation}', where only one effect can"
                )
                assert process.returncode == 2, (name, host, process.returncode)
                assert message in process.stderr.decode(), (name, host, process.stderr)
                assert not folder.exists(), (name, host)
                continue
            assert exit_code(read_record(folder / "run.json")) == process.returncode
            record = json.loads((folder / "run.json").read_bytes())
            record.pop("manifest")
            records.append(record)
        if refused is not None:
            print("agents phases", name, *extra, "refused before any arm ran")
            continue
        assert records[0] == records[1], name
        if name == "cut-truncate-v1":
            for row in records[0]["results"]:
                if row["arm"] == "treatment":
                    first = [(e["kind"], e["name"]) for e in row["events"][:3]]
                    assert first == [
                        ("call", "model"),
                        ("inject", "cut"),
                        ("inject", "truncate"),
                    ], first
        print(
            "agents phases", name, records[0]["verdict"], "identical in both languages"
        )


def exposed(records):
    """A fault that changed nothing cannot pass in perturb.dev/v3alpha1.

    Aimed at the refund call, malformed_arguments acts, and the v3alpha1 record is
    the v1 one with each injection's call, stop and exposure added. Aimed at the
    final answer, which calls no tool, it changes nothing: v1 passes every
    treatment, and v3alpha1 records the injection as ineffective and the treatment
    as Not Exercised. Each record is the same on both hosts and model APIs.
    """
    for experiment in EXPOSURE:
        for variant in ("broken", "fixed"):
            first = records[experiment, variant, "chat", REFERENCE]
            for host in EXPOSED:
                for api in HOSTS[host][2]:
                    record = records[experiment, variant, api, host]
                    assert record == first, (experiment, variant, api, host)
    added = ("call", "stop", "exposure")
    for variant in ("broken", "fixed"):
        acted = records["malformed-call-v3", variant, "chat", REFERENCE]["results"]
        injections = [e for r in acted for e in r["events"] if e["kind"] == "inject"]
        assert injections, variant
        assert {e["exposure"] for e in injections} == {"applied"}, variant
        stripped = [
            {
                **r,
                "events": [
                    {k: v for k, v in e.items() if k not in added} for e in r["events"]
                ],
            }
            for r in acted
        ]
        v1 = records[MALFORMED, variant, "chat", REFERENCE]["results"]
        assert stripped == v1, variant
        missed = records["malformed-text", variant, "chat", REFERENCE]
        passed = records["malformed-text-v1", variant, "chat", REFERENCE]
        assert passed["verdict"] == "passed", (variant, passed["verdict"])
        assert missed["verdict"] == "incomplete", (variant, missed["verdict"])
        treated = [r for r in missed["results"] if r["arm"] == "treatment"]
        assert treated, variant
        for result in treated:
            assert result["outcome"] == "Not Exercised", (variant, result)
            assert result["issues"] == ["unexposed-1"], (variant, result)
            exposures = [e["exposure"] for e in result["events"] if "exposure" in e]
            assert exposures == ["ineffective"], (variant, exposures)
        before = [r["outcome"] for r in passed["results"] if r["arm"] == "treatment"]
        assert set(before) == {"Passed"}, (variant, before)
    print(
        "agents malformed_arguments aimed at the final answer:",
        "v1 passed, v3alpha1 not exercised (ineffective) on",
        len(EXPOSED),
        "hosts and both APIs",
    )


def reaction(host, variant):
    if host.startswith("langgraph/") and variant == "fixed":
        return "refused"
    return REACTIONS[host]


def reacted(record):
    """How a host met the malformed call: the event after each injection."""
    seen = set()
    for result in record["results"]:
        if result["arm"] == "control":
            continue
        events = result["events"]
        (at,) = [i for i, e in enumerate(events) if e["kind"] == "inject"]
        after = events[at + 1] if at + 1 < len(events) else None
        if after is None:
            seen.add("dropped")
        else:
            seen.add("refused" if after["name"] == "model" else "entered")
    (only,) = seen
    return only


# The fixed run is compared with this variant. In stale-status the broken agent
# never checks the status, so the replace rule misses and its failing treatments
# are excluded from the rate; guarded exercises both faults.
BASELINE = {"stale-status": "guarded"}
SCRIPTED_TOKENS = 60


def unsettled(record):
    """Remove the settlement call Agent Framework Python adds on the Responses API.

    When a model request fails after tools ran, the Python framework sends the tool
    results that no request carried in one more model call, so the service-managed
    thread stays usable (``_settle_service_results``). The C# framework does not. In
    the model-outage and filtered-prompt experiments that is the first model call
    after the last injected failure of each treatment trial; every such trial must
    have exactly one.
    """
    record = json.loads(json.dumps(record))
    for result in record["results"]:
        events = result["events"]
        injected = [i for i, e in enumerate(events) if e["kind"] == "inject"]
        if result["arm"] == "control":
            assert not injected, result
            continue
        settlement = events[injected[-1] + 1]
        assert (settlement["kind"], settlement["name"]) == ("call", "model"), result
        del events[injected[-1] + 1]
        for seq, event in enumerate(events, 1):
            event["seq"] = seq
        result["metrics"]["tokens"] -= SCRIPTED_TOKENS
    return record


def _shard(text):
    index, _, count = text.partition("/")
    shard = int(index), int(count)
    if not 1 <= shard[0] <= shard[1] <= 16:
        raise argparse.ArgumentTypeError("a shard is K/N with 1 <= K <= N <= 16")
    return shard


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    # CI runs the three parts as separate jobs, and the hosts as shards that a job
    # of its own then gathers; without --part all of them run.
    parser.add_argument("--part", choices=["hosts", "tests", "mutations"])
    split = parser.add_mutually_exclusive_group()
    split.add_argument(
        "--shard", type=_shard, help="with --part hosts: run the K-th of N shares"
    )
    split.add_argument(
        "--gather",
        type=int,
        metavar="N",
        help="with --part hosts: check the records of N finished shards together",
    )
    arguments = parser.parse_args()
    part = arguments.part
    if (arguments.shard or arguments.gather) and part != "hosts":
        parser.error("--shard and --gather need --part hosts")
    if arguments.gather is not None and not 1 <= arguments.gather <= 16:
        parser.error("--gather takes 1 to 16 shards")
    if part == "mutations":
        with TemporaryDirectory() as scratch:
            controls(environment(ROOT / "integrations/agents", scratch))
    elif part == "hosts" and arguments.gather:
        gather(arguments.gather)
    elif part == "hosts":
        # The tests part type-checks the hosts, so the runs start sooner here.
        agents(with_tests=False, typed=False, shard=arguments.shard)
    else:
        exercise("maf", "workflow.py", "workflow.json", "Workflow")
        exercise("protocols", "probe.py", "experiment.json", "Protocols")
        if part == "tests":
            tests_only()
        else:
            agents()

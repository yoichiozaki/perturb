"""Install each optional Python stack separately and compare real SDK traces."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from perturb.reporting import exit_code, read_record, report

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


def agents():
    """LLM agent adapters over the real SDK stacks, with the scripted offline model.

    Python (Agent Framework + openai) and C# (Agent Framework + OpenAI .NET) hosts
    share the experiment files and must produce identical evidence.
    """
    base = ROOT / "integrations/agents"
    with TemporaryDirectory() as scratch:
        python = environment(base, scratch)
        # Type-check the optional adapters and the host against the real vendor packages.
        config = ["--config-file", ROOT / "python/pyproject.toml"]
        subprocess.run(
            [python, "-m", "mypy", *config, ROOT / "python/perturb"], check=True
        )
        subprocess.run(
            [python, "-m", "mypy", *config, "--strict", base / "refund_agent.py"],
            check=True,
        )
        subprocess.run(
            [
                python,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                base / "test_adapters.py",
            ],
            check=True,
        )
        tests = ROOT / "dotnet/Perturb.Extensions.AI.Tests"
        subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)
        subprocess.run(
            ["dotnet", "test", tests, "-c", "Release", "--no-restore"], check=True
        )
        subprocess.run(["dotnet", "restore", base, "--locked-mode"], check=True)
        subprocess.run(
            ["dotnet", "build", base, "--no-restore", "-c", "Release"], check=True
        )
        native = base / "bin/Release/net10.0/RefundAgent.dll"
        hosts = {
            "python": [python, "-I", base / "refund_agent.py"],
            "dotnet": ["dotnet", native],
        }
        runs = [
            (experiment, variant, api, lang)
            for experiment, variant in EXPECTED
            for api in ("chat", "responses")
            for lang in hosts
        ]

        def launch(key):
            experiment, variant, api, lang = key
            folder = OUT / "agents" / experiment / variant / api / lang
            command = [
                *hosts[lang],
                base / f"{experiment}.json",
                "--variant",
                variant,
                "--api",
                api,
                "--out",
                folder,
            ]
            process = subprocess.run(command, stdout=subprocess.PIPE, timeout=300)
            if process.returncode != EXPECTED[experiment, variant]:
                raise RuntimeError(command, process.returncode, process.stdout)
            record = json.loads((folder / "run.json").read_bytes())
            assert record.pop("manifest")["perturb.sdk"] == lang
            return record

        # The model-outage runs spend most of their time in SDK retry backoff, so
        # they start first and the short runs fill the remaining workers.
        runs.sort(key=lambda key: key[0] != "model-outage")
        with ThreadPoolExecutor(max_workers=8) as pool:
            records = dict(zip(runs, pool.map(launch, runs), strict=True))
        before = {}
        for experiment, variant in EXPECTED:
            chat = records[experiment, variant, "chat", "python"]
            assert chat == records[experiment, variant, "chat", "dotnet"]
            responses = records[experiment, variant, "responses", "python"]
            if experiment == "model-outage":
                responses = unsettled(responses)
            # The Responses path continues a service-managed thread and yields
            # the same evidence as Chat Completions, apart from the settlement.
            assert responses == chat, (experiment, variant)
            assert records[experiment, variant, "responses", "dotnet"] == chat
            output = OUT / "agents" / experiment / variant
            run = read_record(output / "chat/python/run.json")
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
                "identical SDK evidence on chat and responses",
            )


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
}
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
    the model-outage experiment that is the first model call after the last injected
    failure of each treatment trial; every such trial must have exactly one.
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


if __name__ == "__main__":
    exercise("maf", "workflow.py", "workflow.json", "Workflow")
    exercise("protocols", "probe.py", "experiment.json", "Protocols")
    agents()

"""Run the live reference batch against Azure OpenAI or Foundry prompt agents.

Usage, from the repository root after ``az login``::

    python integrations/agents/live.py --model gpt-6-luna:responses --language python

``PERTURB_AZURE_OPENAI_ENDPOINT`` must name the account's ``/openai/v1/`` endpoint.
For Foundry use ``AZURE_AI_PROJECT_ENDPOINT`` and ``--foundry-versions`` instead.
The driver needs Perturb installed; use ``--python`` for the host's locked Python
environment. The C# host needs the .NET 10 SDK. Run one batch at a time on a
deployment: concurrent batches share its rate limit and can cause 429 responses.

Each run is written to ``results/<host>/<model>/<experiment>/<variant>/`` with the
source commit in its manifest, and a line with the exit code and wall-clock seconds
is appended to ``results/<host>/<model>/runs.jsonl``. The working tree must be
clean outside ``results``. The batch runs from a temporary git worktree of that
commit, so edits made while it runs cannot change the code under test.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from perturb import Experiment
from perturb._campaign import _Campaign
from perturb._campaign import _definition as campaign_definition
from perturb._campaign import _parse as parse_campaign
from perturb.model import decode
from perturb.reporting import exit_code, read_record

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BATCH = (
    ("ack-loss", "broken"),
    ("ack-loss", "guarded"),
    ("ack-loss", "fixed"),
    ("model-outage", "broken"),
    ("model-outage", "fixed"),
    ("stale-status", "broken"),
    ("stale-status", "guarded"),
    ("stale-status", "fixed"),
)


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.rstrip()


def load_agent_definition(path: Path) -> Experiment:
    document = decode(path.read_text(encoding="utf-8"))
    faults = document.get("faults", [])
    custom = frozenset(
        fault["kind"]
        for fault in faults
        if isinstance(fault, dict) and isinstance(fault.get("kind"), str)
    )
    return Experiment.load(path, custom=custom)


def campaign_definition_path(root: Path, campaign: _Campaign) -> Path:
    manifest = campaign.manifest
    digest = campaign.definition
    matches = []
    for path in sorted((root / "integrations" / "agents").glob("*.json")):
        try:
            document = decode(path.read_text(encoding="utf-8"))
            if document.get("name") != manifest["campaign"]:
                continue
            design = load_agent_definition(path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if design.target == "agent-refund" and campaign_definition(design) == digest:
            matches.append(path)
    if len(matches) != 1:
        raise ValueError("plan does not identify one committed agent-refund definition")
    return matches[0]


def campaign_groups(
    campaign: _Campaign, design: Experiment
) -> list[tuple[str, int, int]]:
    grouped: dict[tuple[str, int, int], list[int]] = {}
    for cell in campaign.cells:
        grouped.setdefault((cell.task, cell.replicate, cell.seed), []).append(
            cell.trial
        )
    expected = list(range(1, design.trials + 1))
    if not grouped or any(sorted(trials) != expected for trials in grouped.values()):
        raise ValueError(
            "each task/replicate/seed group must contain every definition trial"
        )
    return list(grouped)


def campaign_output(
    root: Path, campaign: _Campaign, group: tuple[str, int, int], variant: str
) -> Path:
    task, replicate, seed = group
    return (
        root
        / campaign.manifest["campaign"]
        / task
        / f"replicate-{replicate}"
        / f"seed-{seed}"
        / variant
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model", required=True, metavar="DEPLOYMENT:API")
    parser.add_argument("--language", choices=("python", "dotnet"), required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--out", type=Path, default=HERE / "results")
    parser.add_argument("--experiment", choices=sorted({name for name, _ in BATCH}))
    parser.add_argument("--campaign", type=Path, metavar="PLAN")
    parser.add_argument(
        "--variant", choices=("broken", "guarded", "fixed"), default="fixed"
    )
    parser.add_argument(
        "--foundry-versions",
        nargs=3,
        metavar=("BROKEN", "GUARDED", "FIXED"),
        help="use these prompt agent versions on AZURE_AI_PROJECT_ENDPOINT",
    )
    args = parser.parse_args()
    deployment, _, api = args.model.partition(":")
    if not re.fullmatch(r"\w[\w.-]*", deployment, re.ASCII) or api not in (
        "chat",
        "responses",
    ):
        parser.error("--model needs DEPLOYMENT:chat or DEPLOYMENT:responses")
    if args.campaign and (args.experiment or args.foundry_versions):
        parser.error(
            "--campaign cannot be combined with --experiment or --foundry-versions"
        )
    if deployment == "scripted" and not args.campaign:
        parser.error("scripted runs are not live evidence")
    campaign = None
    definition_relative = None
    groups = None
    if args.campaign:
        try:
            data = args.campaign.read_bytes()
            if len(data) > 16 * 1024 * 1024:
                raise ValueError("plan exceeds 16 MiB")
            campaign = parse_campaign(decode(data.decode("utf-8")))
            definition_path = campaign_definition_path(ROOT, campaign)
            definition_relative = definition_path.relative_to(ROOT)
            groups = campaign_groups(campaign, load_agent_definition(definition_path))
        except (OSError, ValueError) as error:
            parser.error(f"invalid campaign plan: {error}")
    if args.foundry_versions:
        if args.language != "python" or api != "responses":
            parser.error("Foundry requires --language python and the responses API")
        variable = "AZURE_AI_PROJECT_ENDPOINT"
        resource = "https://ai.azure.com"
    else:
        variable = "PERTURB_AZURE_OPENAI_ENDPOINT"
        resource = "https://cognitiveservices.azure.com"
    if deployment != "scripted":
        endpoint = urlsplit(os.environ.get(variable, ""))
        if (
            endpoint.scheme != "https"
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.query
            or endpoint.fragment
        ):
            parser.error(
                f"set {variable} to the HTTPS test endpoint without credentials"
            )
    elif args.foundry_versions:
        parser.error("scripted campaigns cannot use Foundry")
    if args.language == "python":
        interpreter = shutil.which(args.python)
        if not interpreter:
            parser.error("--python must name the host's Python interpreter")
        args.python = os.path.abspath(interpreter)
    dirty = [
        line
        for line in git("status", "--porcelain").splitlines()
        if not line[3:].startswith("integrations/agents/results/")
    ]
    if dirty:
        parser.error("commit or stash changes first, so the manifest names the code")
    commit = git("rev-parse", "HEAD")
    host = "foundry" if args.foundry_versions else args.language
    root = args.out.resolve() / host / deployment
    cells = [(e, v) for e, v in BATCH if not args.experiment or args.experiment == e]
    if campaign is None and any((root / e / v).exists() for e, v in cells):
        parser.error("a selected run already exists; use a fresh --out folder")
    if campaign is not None and any(
        campaign_output(root, campaign, group, args.variant).exists()
        for group in groups or ()
    ):
        parser.error(
            "a selected campaign cell already exists; use a fresh --out folder"
        )
    if deployment != "scripted":
        az = shutil.which("az")
        if not az:
            parser.error("install Azure CLI and run az login first")
        if subprocess.run(
            [
                az,
                "account",
                "get-access-token",
                "--resource",
                resource,
                "--output",
                "none",
            ],
            stdout=subprocess.DEVNULL,
            check=False,
        ).returncode:
            parser.error(
                "Azure CLI authentication failed; check az login and the tenant"
            )
    with tempfile.TemporaryDirectory() as scratch:
        # Resolved: macOS reaches its temporary folders through a link, and
        # dotnet then names the core's sources by another path than the agent
        # project's, so the agent could not see the core's types.
        tree = Path(scratch).resolve() / "src"
        git("worktree", "add", "--detach", str(tree), commit)
        try:
            if campaign is not None:
                assert definition_relative is not None and groups is not None
                return campaign_batch(
                    args,
                    tree,
                    commit,
                    deployment,
                    api,
                    root,
                    campaign,
                    definition_relative,
                    groups,
                )
            return batch(args, tree, commit, deployment, api, root, cells)
        finally:
            git("worktree", "remove", "--force", str(tree))


def campaign_batch(
    args: argparse.Namespace,
    tree: Path,
    commit: str,
    deployment: str,
    api: str,
    root: Path,
    campaign: _Campaign,
    definition_relative: Path,
    groups: list[tuple[str, int, int]],
) -> int:
    agents = tree / "integrations" / "agents"
    definition_path = tree / definition_relative
    env = dict(os.environ)
    if args.language == "dotnet":
        subprocess.run(
            ["dotnet", "build", str(agents), "-c", "Release", "-v:q"], check=True
        )
        host = ["dotnet", str(agents / "bin/Release/net10.0/RefundAgent.dll")]
    else:
        env["PYTHONPATH"] = str(tree / "python")
        host = [args.python, str(agents / "refund_agent.py")]

    base = json.loads(definition_path.read_bytes())
    custom = frozenset(
        fault["kind"]
        for fault in base.get("faults", ())
        if isinstance(fault, dict) and isinstance(fault.get("kind"), str)
    )
    status = 0
    with tempfile.TemporaryDirectory(prefix="perturb-campaign-") as scratch_name:
        scratch = Path(scratch_name)
        for index, group in enumerate(groups):
            task, replicate, seed = group
            destination = campaign_output(root, campaign, group, args.variant)
            out = scratch / str(index)
            out.mkdir()
            document = dict(base)
            document["seed"] = seed
            source = scratch / f"definition-{index}.json"
            source.write_text(
                json.dumps(document, separators=(",", ":")), encoding="utf-8"
            )
            requested = Experiment.load(source, custom=custom)
            manifest = {
                **campaign.manifest,
                "task": task,
                "replicate": str(replicate),
            }
            command = [
                *host,
                str(source),
                "--variant",
                args.variant,
                "--model",
                deployment,
                "--api",
                api,
                "--out",
                str(out),
                "--commit",
                commit,
            ]
            for key, value in manifest.items():
                command += ["--manifest", f"{key}={value}"]
            expected = {
                **manifest,
                "model": deployment,
                "api": api,
                "perturb.sdk": args.language,
                "commit": commit,
            }
            started = time.monotonic()
            code = subprocess.run(command, cwd=tree, env=env, check=False).returncode
            seconds = round(time.monotonic() - started)
            try:
                result = read_record(out / "run.json")
            except (OSError, ValueError) as error:
                print(
                    f"{task}/{replicate}/{seed}: cannot verify run.json "
                    f"({type(error).__name__}, exit {code})",
                    file=sys.stderr,
                )
                return 2
            if (
                code != exit_code(result)
                or result.variant != args.variant
                or result.name != requested.name
                or result.design != replace(requested, hypothesis="redacted")
                or not expected.items() <= result.manifest.items()
                or len(result.results) != 2 * requested.trials
            ):
                print(
                    f"{task}/{replicate}/{seed}: mismatched run evidence",
                    file=sys.stderr,
                )
                return 2
            shutil.copytree(out, destination)
            line = {
                "campaign": campaign.manifest["campaign"],
                "task": task,
                "replicate": replicate,
                "seed": seed,
                "variant": args.variant,
                "exit": code,
                "seconds": seconds,
            }
            root.mkdir(parents=True, exist_ok=True)
            with (root / "runs.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps(line) + "\n")
            print(root.parent.name, deployment, line, flush=True)
            if any(
                row.outcome in ("Aborted", "Infrastructure Error")
                for row in result.results
            ) or not any(row.arm == "treatment" for row in result.results):
                print(
                    f"{task}/{replicate}/{seed}: incomplete campaign cell",
                    file=sys.stderr,
                )
                status = 3
    return status


def batch(
    args: argparse.Namespace,
    tree: Path,
    commit: str,
    deployment: str,
    api: str,
    root: Path,
    cells: list[tuple[str, str]],
) -> int:
    agents = tree / "integrations" / "agents"
    env = dict(os.environ)
    versions: dict[str, str] = {}
    if args.language == "dotnet":
        subprocess.run(
            ["dotnet", "build", str(agents), "-c", "Release", "-v:q"], check=True
        )
        host = ["dotnet", str(agents / "bin/Release/net10.0/RefundAgent.dll")]
    else:
        # Ahead of an editable install of the working tree.
        env["PYTHONPATH"] = str(tree / "python")
        if args.foundry_versions:
            versions = dict(
                zip(("broken", "guarded", "fixed"), args.foundry_versions, strict=True)
            )
            host = [args.python, str(agents.parent / "foundry" / "refund_foundry.py")]
        else:
            host = [args.python, str(agents / "refund_agent.py")]
    status = 0
    for experiment, variant in cells:
        out = tree / "artifacts" / experiment / variant
        out.mkdir(parents=True)
        command = [
            *host,
            str(agents / f"{experiment}.json"),
            "--variant",
            variant,
            "--model",
            deployment,
            "--api",
            api,
            "--out",
            str(out),
            "--commit",
            commit,
        ]
        expected = {
            "model": deployment,
            "api": api,
            "perturb.sdk": args.language,
            "commit": commit,
        }
        if versions:
            command += [
                "--project",
                env["AZURE_AI_PROJECT_ENDPOINT"],
                "--agent-version",
                versions[variant],
            ]
            expected["agent"] = f"perturb-refund-{variant}"
            expected["agent.version"] = versions[variant]
        started = time.monotonic()
        code = subprocess.run(command, cwd=tree, env=env, check=False).returncode
        seconds = round(time.monotonic() - started)
        # A Python crash and a real violation both exit 1. Only a new, verified
        # record from the requested host matching the requested definition can distinguish them.
        record = out / "run.json"
        try:
            result = read_record(record)
        except (OSError, ValueError) as error:
            print(
                f"{experiment}/{variant}: cannot verify run.json "
                f"({type(error).__name__}, exit {code})",
                file=sys.stderr,
            )
            return 2
        definition_path = agents / f"{experiment}.json"
        if not definition_path.exists():
            definition_path = HERE / f"{experiment}.json"
        raw_def = json.loads(definition_path.read_bytes())
        custom_kinds = frozenset(
            f["kind"]
            for f in raw_def.get("faults", ())
            if isinstance(f, dict) and isinstance(f.get("kind"), str)
        )
        requested = Experiment.load(definition_path, custom=custom_kinds)
        if (
            code != exit_code(result)
            or result.variant != variant
            or result.name != requested.name
            or result.design != replace(requested, hypothesis="redacted")
            or not expected.items() <= result.manifest.items()
        ):
            print(f"{experiment}/{variant}: mismatched run evidence", file=sys.stderr)
            return 2
        shutil.copytree(out, root / experiment / variant)
        line = {
            "experiment": experiment,
            "variant": variant,
            "exit": code,
            "seconds": seconds,
        }
        with (root / "runs.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(line) + "\n")
        print(root.parent.name, deployment, line, flush=True)
        if result.results[-1].outcome in ("Aborted", "Infrastructure Error") or not any(
            row.arm == "treatment" for row in result.results
        ):
            print(f"{experiment}/{variant}: incomplete batch", file=sys.stderr)
            return 3
        if code == 3:
            status = 3
    return status


if __name__ == "__main__":
    sys.exit(main())

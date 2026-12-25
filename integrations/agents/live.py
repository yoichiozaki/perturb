"""Run the live reference batch against Azure OpenAI deployments.

Usage, from the repository root after ``az login``::

    python integrations/agents/live.py --model gpt-6-luna:responses --language python

``PERTURB_AZURE_OPENAI_ENDPOINT`` must name the account's ``/openai/v1/`` endpoint. The
Python host runs in the interpreter given by ``--python`` (an environment with
``integrations/agents/requirements.lock`` installed); the C# host needs the .NET 10
SDK. Runs are sequential. Start one invocation per deployment, because parallel
batches on one deployment share its rate limit and turn each other's requests into
429 responses.

Each run is written to ``results/<language>/<model>/<experiment>/<variant>/`` with the
source commit in its manifest, and a line with the exit code and wall-clock seconds
is appended to ``results/<language>/<model>/runs.jsonl``. The working tree must be
clean outside ``results``. The batch runs from a temporary git worktree of that
commit, so edits made while it runs cannot change the code under test.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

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
    ).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model", required=True, metavar="DEPLOYMENT:API")
    parser.add_argument("--language", choices=("python", "dotnet"), required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--out", type=Path, default=HERE / "results")
    args = parser.parse_args()
    deployment, _, api = args.model.partition(":")
    if api not in ("chat", "responses"):
        parser.error("--model needs DEPLOYMENT:chat or DEPLOYMENT:responses")
    dirty = [
        line
        for line in git("status", "--porcelain").splitlines()
        if not line[3:].startswith("integrations/agents/results/")
    ]
    if dirty:
        parser.error("commit or stash changes first, so the manifest names the code")
    commit = git("rev-parse", "HEAD")
    root = args.out.resolve() / args.language / deployment
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as scratch:
        tree = Path(scratch) / "src"
        git("worktree", "add", "--detach", str(tree), commit)
        try:
            batch(args, tree, commit, deployment, api, root)
        finally:
            git("worktree", "remove", "--force", str(tree))
    return 0


def batch(
    args: argparse.Namespace,
    tree: Path,
    commit: str,
    deployment: str,
    api: str,
    root: Path,
) -> None:
    agents = tree / "integrations" / "agents"
    env = dict(os.environ)
    if args.language == "dotnet":
        subprocess.run(
            ["dotnet", "build", str(agents), "-c", "Release", "-v:q"], check=True
        )
        host = ["dotnet", str(agents / "bin/Release/net10.0/RefundAgent.dll")]
    else:
        # Ahead of an editable install of the working tree.
        env["PYTHONPATH"] = str(tree / "python")
        host = [args.python, str(agents / "refund_agent.py")]
    for experiment, variant in BATCH:
        out = root / experiment / variant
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
        started = time.monotonic()
        code = subprocess.run(command, cwd=tree, env=env, check=False).returncode
        seconds = round(time.monotonic() - started)
        line = {
            "experiment": experiment,
            "variant": variant,
            "exit": code,
            "seconds": seconds,
        }
        with (root / "runs.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(line) + "\n")
        print(args.language, deployment, line, flush=True)


if __name__ == "__main__":
    sys.exit(main())

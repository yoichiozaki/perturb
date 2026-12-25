"""Run real oracle tests on isolated mutations, never editing the checkout."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]


def check():
    cases = [
        ("engine.py", "if result.committed:", "if not result.committed:"),
        ("engine.py", "metrics[c.metric] <= c.limit", "metrics[c.metric] < c.limit"),
        ("scenarios.py", "key = order if fixed else", "key = order if True else"),
    ]
    with TemporaryDirectory() as scratch:
        package = Path(scratch) / "perturb"
        shutil.copytree(
            ROOT / "python/perturb",
            package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )

        def verify():
            return subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    str(ROOT / "python/tests/test_refund.py"),
                ],
                cwd=scratch,
                env={**os.environ, "PYTHONPATH": scratch},
                capture_output=True,
                timeout=90,
            )

        baseline = verify()
        assert baseline.returncode == 0, baseline.stdout
        for file, old, new in cases:
            path = package / file
            content = path.read_text(encoding="utf-8")
            assert content.count(old) == 1, old
            path.write_text(content.replace(old, new), encoding="utf-8")
            result = verify()
            assert result.returncode == 1 and b"AssertionError" in result.stdout, (
                old,
                result.stdout,
            )
            path.write_text(content, encoding="utf-8")
            print("Rejected mutation:", old)


def check_dotnet():
    cases = [
        ("Trial.cs", "if (receipt.Committed)", "if (!receipt.Committed)"),
        ("Runner.cs", "value <= check.Limit", "value < check.Limit"),
        (
            "RefundScenario.cs",
            'variant == "fixed" ? Order',
            'variant != "fixed" ? Order',
        ),
    ]
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        shutil.copytree(
            ROOT / "dotnet",
            root / "dotnet",
            ignore=shutil.ignore_patterns("bin", "obj", "TestResults"),
        )
        for resource in (
            "experiments/refund.json",
            "python/perturb/report.html",
            "python/perturb/explore.html",
        ):
            (root / resource).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / resource, root / resource)
        tests = root / "dotnet/Perturb.Tests"
        subprocess.run(["dotnet", "restore", tests, "--locked-mode"], check=True)

        def verify():
            trx = root / "oracle.trx"
            trx.unlink(missing_ok=True)
            process = subprocess.run(
                [
                    "dotnet",
                    "test",
                    tests,
                    "--no-restore",
                    "-c",
                    "Release",
                    "--filter",
                    "FullyQualifiedName~RefundReconcilesAnActualLostAcknowledgement",
                    "--logger",
                    "trx;LogFileName=oracle.trx",
                    "--results-directory",
                    root,
                ],
                capture_output=True,
                timeout=120,
            )
            assert trx.exists(), (process.stdout, process.stderr)
            results = ET.parse(trx).findall(".//{*}UnitTestResult")
            assert len(results) == 2
            return process.returncode, [r.get("outcome") for r in results]

        assert verify() == (0, ["Passed", "Passed"])
        for file, old, new in cases:
            path = root / "dotnet/Perturb" / file
            content = path.read_text(encoding="utf-8")
            assert content.count(old) == 1, old
            path.write_text(content.replace(old, new), encoding="utf-8")
            code, outcomes = verify()
            assert code == 1 and "Failed" in outcomes, (old, code, outcomes)
            path.write_text(content, encoding="utf-8")
            print("Rejected mutation:", old)


if __name__ == "__main__":
    check()
    check_dotnet()

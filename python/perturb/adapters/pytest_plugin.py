"""pytest plugin: ``perturb_report`` fixture and ``--perturb-out`` option.

Loaded automatically through the ``pytest11`` entry point when Perturb is installed.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from ..engine import Run
from ..reporting import report


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--perturb-out",
        default=None,
        help="Directory for Perturb records and HTML reports (default: tmp_path)",
    )


@pytest.fixture
def perturb_report(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Callable[..., Path]:
    """Write ``run.json``, ``report.html``, ``junit.xml`` and statistics for a run.

    Each call writes into its own numbered folder, ``1``, ``2`` and so on, under
    the test's folder, so a test that reports twice keeps both reports. The
    report path is attached to the test as the ``perturb_report`` user
    property, which pytest copies into JUnit XML for CI systems.
    """
    base = request.config.getoption("--perturb-out")
    calls = 0

    def write(result: Run, *, before: Run | None = None) -> Path:
        nonlocal calls
        calls += 1
        folder = Path(base) / _folder(request.node) if base else tmp_path / "perturb"
        directory = folder / str(calls)
        report(result, directory, before)
        request.node.user_properties.append(
            ("perturb_report", str(directory / "report.html"))
        )
        return directory

    return write


def _folder(node: pytest.Item | pytest.Collector) -> str:
    """The test's folder: its id without its parameters, whose ids can hold
    test data that a path and the JUnit property would keep (ADR 0050), and a
    digest of the whole id, which keeps parametrized tests and truncated ids
    apart."""
    nodeid, name = node.nodeid, node.name
    test = (nodeid[: -len(name)] if nodeid.endswith(name) else "") + name.partition(
        "["
    )[0]
    digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:8]
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", test)[-100:] + "-" + digest

"""Plant synthetic markers where a host's private data lives and require that
none reaches a file, a path or a summary that Perturb writes (#68, ADR 0050).

Usage: python conformance/markers.py

The markers stand for a prompt, a tool argument, a reply, an exception
message, a hypothesis and a test id. The check drives the importable perturb
package, installed or on PYTHONPATH, through its public API: a run and an
exploration of a scenario, and a run, an exploration and a reproduction with
the harness, each written to files; then, when pytest is importable, a
parametrized test whose id holds a marker writes its reports with the
perturb_report fixture and a JUnit file. A finding file is the author's
definition narrowed to one fault set, so it keeps the hypothesis (the
contract's finding-N.json); every other file, every path and every summary
holds no marker. conformance/adapters.py runs it in the agents' locked
environment and conformance/install.py with the installed wheel, and
python/tests/test_privacy.py runs plant() and scan()."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from perturb import Experiment, Injected, Port, Receipt, attach, explore, run
from perturb.adapters.tools import wire_tools
from perturb.model import Check, Fault
from perturb.reporting import report, report_exploration

MARKERS: dict[str, str] = json.loads(
    (Path(__file__).with_name("markers.json")).read_bytes()
)["markers"]
# A finding-N.json file keeps the definition's hypothesis by contract.
FINDING_KEEPS = {"hypothesis"}
PLAN = Experiment(
    "markers",
    "markers",
    f"An order is charged once ({MARKERS['hypothesis']}).",
    (Fault("charge", "response_loss"),),
    (Check("max", "charges", 1),),
)
OPERATIONS = {"lookup": "read", "charge": "write", "notify": "call", "audit": "call"}


async def _retrying(session):
    """Looks an order up with a private argument, reads a private reply and
    charges again when a charge seems to fail: a lost reply charges twice."""
    charges = []
    argument = MARKERS["argument"]

    async def lookup():
        return f"{MARKERS['reply']} for {argument}"

    reply = await session.read("lookup", lookup)

    async def charge():
        charges.append(argument)
        return Receipt(reply, True)

    for _ in range(2):
        try:
            await session.write("charge", charge)
            break
        except Injected:
            continue
    return {"charges": len(charges)}


async def _raising(session):
    """Ends a faulted call in the host's own exception, whose message holds
    a marker."""
    try:
        await session.call("notify", lambda: asyncio.sleep(0))
    except Injected:
        raise RuntimeError(f"cannot notify: {MARKERS['exception']}") from None
    return {"charges": 0}


async def _handled(context):
    """A custom fault whose handler raises the host's own exception."""
    raise LookupError(MARKERS["exception"])


def _stale(value):
    raise KeyError(MARKERS["exception"])


async def _replaced(session):
    """A read whose replacement, the host's code, raises its own exception."""

    async def lookup():
        return MARKERS["reply"]

    await session.read("lookup", lookup, replacement=_stale)
    return {"charges": 0}


async def _defective(session):
    """An adapter that latches the host's exception as a defect."""
    port = Port(session)
    try:
        await port.call("audit", lambda: asyncio.sleep(0))
    except Injected:
        raise port.defect(ValueError(MARKERS["exception"])) from None
    return {"charges": 0}


class _Shop:
    def __init__(self):
        self.charges = []


class _Clerk:
    """An agent that reads the order, charges it, retries a failed charge and
    raises its own exception when it cannot tell the customer."""

    def __init__(self, tools):
        self.tools = {t.__name__: t for t in tools}

    async def run(self, prompt):
        reply = await self.tools["lookup"](order=MARKERS["argument"])
        for _ in range(2):
            try:
                await self.tools["charge"](order=MARKERS["argument"], amount=5)
                break
            except Injected:
                continue
        try:
            await self.tools["notify"](text=f"{prompt} {reply}")
        except Injected:
            raise RuntimeError(f"{MARKERS['exception']} {prompt}") from None
        return f"{MARKERS['reply']}: done"


def _toolbox(shop):
    async def lookup(order: str) -> str:
        """Read an order."""
        return f"{MARKERS['reply']} {order}"

    async def charge(order: str, amount: int) -> str:
        """Charge an order."""
        shop.charges.append(order)
        return f"{MARKERS['reply']} charged"

    async def notify(text: str) -> str:
        """Tell the customer."""
        return MARKERS["reply"]

    return [lookup, charge, notify]


def _harness(send=lambda clerk, prompt: clerk.run(prompt)):
    harness = attach(
        lambda shop, wiring: _Clerk(wire_tools(wiring, _toolbox(shop))),
        environment=_Shop,
        send=send,
        name="markers",
        reads=["lookup"],
        commits={"charge": lambda shop: len(shop.charges)},
    )
    harness.invariant(
        "An order is charged once", lambda shop: len(shop.charges), at_most=1
    )
    harness.goal("The order is charged", lambda shop: len(shop.charges) >= 1)
    return harness


async def _unreachable(clerk, prompt):
    """A request handler that fails before it charges, even without faults."""
    await clerk.tools["lookup"](order=MARKERS["argument"])
    raise ConnectionError(f"{MARKERS['exception']} {prompt}")


def _summary(result) -> str:
    try:
        result.assert_passed()
    except AssertionError as failed:
        return str(failed)
    raise AssertionError(f"{result.name} passed; the markers need a failure")


async def _plant(directory: Path) -> list[str]:
    summaries = []
    operations = OPERATIONS
    retried = await run(PLAN, _retrying, target="markers", operations=operations)
    report(retried, directory / "retried")
    summaries.append(_summary(retried))
    for name, scenario, fault, interventions in (
        ("raised", _raising, Fault("notify", "fail"), None),
        ("handled", _retrying, Fault("lookup", "leak"), {"leak": _handled}),
        ("replaced", _replaced, Fault("lookup", "replace", value="stale"), None),
        ("defect", _defective, Fault("audit", "fail"), None),
    ):
        plan = Experiment(
            PLAN.name, PLAN.target, PLAN.hypothesis, (fault,), PLAN.checks
        )
        result = await run(
            plan,
            scenario,
            target="markers",
            operations=operations,
            interventions=interventions,
        )
        assert result.results[-1].outcome == "Infrastructure Error", (name, result)
        report(result, directory / name)
        summaries.append(_summary(result))
    explored = await explore(PLAN, _retrying, target="markers", operations=operations)
    assert explored.findings, "the exploration found nothing to write"
    report_exploration(explored, directory / "explored")
    harness = _harness()
    prompt = f"Charge the order. {MARKERS['prompt']}"
    search = await harness.explore(prompt)
    assert search.verdict == "violation", search.summary()
    search.write(directory / "harness")
    summaries.append(search.summary())
    for found in (f for g in search.groups for f in g.findings):
        reproduced = await harness.reproduce(
            directory / "harness" / f"finding-{found.number}.json", prompt
        )
        reproduced.write(directory / "reproduced" / str(found.number))
        summaries.append(reproduced.summary())
    crashed = await harness.run(prompt, faults=[Fault("notify", "fail")])
    assert crashed.verdict != "passed", crashed.summary()
    crashed.write(directory / "crashed")
    summaries.append(crashed.summary())
    # A control that fails names its exception, but not the agent's message.
    failed = await _harness(_unreachable).explore(prompt)
    assert failed.control == "violation", failed.summary()
    failed.write(directory / "failed-control")
    summaries.append(failed.summary())
    return summaries


def plant(directory: Path) -> list[str]:
    """Write every file of the scenarios and the harness under ``directory``
    and return the summaries they print."""
    return asyncio.run(_plant(directory))


def scan(directory: Path, summaries: list[str]) -> list[str]:
    """Each marker found in a path, a file or a summary, as "marker in place"."""
    found = []
    files = sorted(directory.rglob("*"))
    assert any(p.is_file() for p in files), f"nothing was written under {directory}"
    for path in files:
        where = path.relative_to(directory).as_posix()
        for marker, text in MARKERS.items():
            if text in where:
                found.append(f"{marker} in the path {where}")
        if not path.is_file():
            continue
        content = path.read_bytes().decode("utf-8", "replace")
        for marker, text in MARKERS.items():
            keeps = path.name.startswith("finding-") and marker in FINDING_KEEPS
            if text in content and not keeps:
                found.append(f"{marker} in {where}")
    for n, summary in enumerate(summaries, 1):
        for marker, text in MARKERS.items():
            if text in summary:
                found.append(f"{marker} in summary {n}")
    return found


TEST = """
import asyncio
import json
from pathlib import Path

import pytest
from perturb import Experiment, run
from perturb.model import Check, Fault

# The markers come from a file, so that no traceback quotes them as source.
MARKERS = json.loads((Path(__file__).parent / "markers.json").read_text())


@pytest.mark.parametrize("order", [MARKERS["test id"]])
def test_charges_once(order, perturb_report):
    plan = Experiment(
        "markers", "markers", "An order is charged once.",
        (Fault("notify", "fail"),), (Check("max", "charges", 1),),
    )

    async def scenario(session):
        try:
            await session.call("notify", lambda: asyncio.sleep(0))
        except Exception:
            raise RuntimeError(MARKERS["exception"]) from None
        return {"charges": 0}

    result = asyncio.run(
        run(plan, scenario, target="markers", operations={"notify": "call"})
    )
    perturb_report(result)
    result.assert_passed()
"""


def test_ids(directory: Path, python: str = sys.executable) -> list[str]:
    """Run a parametrized test whose id holds a marker and which fails with
    the host's exception; scan the reports the fixture wrote, their paths and
    the JUnit file, where only pytest's own test name may hold the id."""
    (directory / "test_markers.py").write_text(TEST, encoding="utf-8")
    (directory / "markers.json").write_text(json.dumps(MARKERS), encoding="utf-8")
    reports, junit = directory / "reports", directory / "junit.xml"
    process = subprocess.run(
        [
            python,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            # The plugin by module, whether or not its entry point is installed.
            "-p",
            "no:perturb",
            "-p",
            "perturb.adapters.pytest_plugin",
            f"--perturb-out={reports}",
            f"--junitxml={junit}",
            "test_markers.py",
        ],
        cwd=directory,
        capture_output=True,
        timeout=300,
    )
    assert process.returncode == 1, process.stdout[-4000:]
    assert any(reports.rglob("run.json")), "the fixture wrote no report"
    found = scan(reports, [])
    named = False
    for element in ElementTree.parse(junit).iter():
        texts = [(f"{element.tag} text", element.text or "")]
        texts += [(f"{element.tag} {k}", v) for k, v in element.attrib.items()]
        for place, value in texts:
            for marker, text in MARKERS.items():
                # pytest names the test case with its parameters and quotes
                # the test's arguments in the failure's traceback.
                if marker == "test id" and place in ("testcase name", "failure text"):
                    named |= place == "testcase name" and text in value
                elif text in value:
                    found.append(f"{marker} in junit.xml ({place})")
    assert named, "pytest did not name the test case with its id"
    return found


def main() -> int:
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        found = scan(root / "files", plant(root / "files"))
        checked = "a run, an exploration, the harness"
        try:
            import pytest  # noqa: F401
        except ImportError:
            print(
                "markers: test ids not checked: pytest is not installed with "
                "this interpreter; python/tests/test_privacy.py checks them"
            )
        else:
            (root / "pytest").mkdir()
            found += test_ids(root / "pytest")
            checked += ", a parametrized pytest test"
    for line in found:
        print("markers: found", line)
    if found:
        return 1
    print(f"markers: no marker in any file, path or summary of {checked}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from perturb import Fault, FaultContext, HarnessError, Injected, Port, Tool, attach
from perturb.adapters.tools import wire_tools
from perturb.exploration import VariedCall
from perturb.harness import Search, slug
from perturb.migration import migrate
from perturb.model import V3, Experiment

CHARGED = "A customer is charged at most once"
RULE_IDS = json.loads(
    (Path(__file__).resolve().parents[2] / "conformance/rule-ids.json").read_bytes()
)["cases"]


class Shop:
    """A fresh system of record for every arm."""

    closed = 0

    def __init__(self):
        self.charges = []

    def close(self):
        Shop.closed += 1


def toolbox(shop):
    async def lookup(order: str) -> str:
        """Read an order."""
        return "open"

    async def charge(order: str, amount: int) -> str:
        """Charge an order."""
        shop.charges.append(order)
        return "charged"

    async def notify(text: str) -> str:
        """Tell the customer."""
        return "sent"

    return [lookup, charge, notify]


class Clerk:
    """An agent that calls its tools in order and, if ``retries``, tries a
    failed charge once more: it cannot tell a lost reply from a failure."""

    def __init__(self, tools, retries, think=None):
        self.tools = {t.__name__: t for t in tools}
        self.retries = retries
        self.think = think

    async def run(self, prompt):
        await self._quietly("lookup", order="o-1")
        for _ in range(2 if self.retries else 1):
            try:
                if self.think is not None:
                    await self.think()
                await self.tools["charge"](order="o-1", amount=5)
                break
            except Injected:
                continue
        await self._quietly("notify", text="done")

    async def _quietly(self, name, **arguments):
        try:
            await self.tools[name](**arguments)
        except Injected:
            pass


def shop(retries=True, *, seam=False, agent=None, **options):
    def build(env, wiring):
        think = None
        if seam:

            async def thought():
                return "ok"

            async def garble(context: FaultContext):
                return "fail"

            wiring.seam("model", {"garble": garble})
            if wiring.faulted("model"):
                port = Port(wiring.session)

                async def think():
                    await port.call(
                        "model", thought, agent=wiring.agent, offers=["garble"]
                    )

        return (agent or Clerk)(wire_tools(wiring, toolbox(env)), retries, think)

    harness = attach(
        build,
        environment=Shop,
        send=lambda clerk, prompt: clerk.run(prompt),
        name="shop",
        reads=["lookup"],
        commits={"charge": lambda env: len(env.charges)},
        **options,
    )
    harness.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
    harness.goal("The order is charged", lambda env: len(env.charges) >= 1)
    return harness


@pytest.mark.parametrize("case", RULE_IDS, ids=lambda c: ascii(c["text"]))
def test_a_rule_id_is_the_slug_of_its_ascii_words(case):
    # The same vectors as HarnessTests.cs: only ASCII letters are lowered, so a
    # Turkish dotted I or a Kelvin sign separates words in both SDKs (#59).
    if case["id"] is None:
        with pytest.raises(ValueError, match="id"):
            slug(case["text"])
    else:
        assert slug(case["text"]) == case["id"]
        assert len(case["id"]) <= 48


def test_a_text_without_ascii_words_needs_an_id():
    with pytest.raises(ValueError, match="id"):
        slug("二重請求しない")
    harness = shop()
    harness.invariant("二重請求しない", lambda env: True, id="no-double-charge")
    assert harness.rules[-1].id == "no-double-charge"


def test_capabilities_say_how_each_tool_is_registered_and_what_is_missing():
    def build(env, wiring):
        wiring.offer([Tool("search", read_only=True), Tool("delete", read_only=False)])
        return Clerk(wire_tools(wiring, toolbox(env)), retries=False)

    harness = attach(
        build,
        environment=Shop,
        send=lambda clerk, prompt: clerk.run(prompt),
        commits={"charge": lambda env: len(env.charges)},
    )
    harness.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
    found = asyncio.run(harness.capabilities())
    assert [(c.tool.name, c.capability, c.source) for c in found.tools] == [
        ("search", "read", "metadata"),
        ("delete", "call", "metadata"),
        ("lookup", "call", "unknown"),
        ("charge", "write", "declared"),
        ("notify", "call", "unknown"),
    ]
    gaps = "\n".join(found.gaps)
    assert "delete: its framework says it may write" in gaps
    assert "lookup: side effects unknown" in gaps
    assert "the model is not wired" in gaps
    assert "no goal" in gaps
    assert "charge  write  declared  commit probe" in str(found)


def test_a_name_the_agent_does_not_offer_is_refused():
    harness = shop(calls=["refund"])
    with pytest.raises(ValueError, match="refund is not offered by the agent"):
        asyncio.run(harness.capabilities())


def test_a_tool_cannot_be_both_a_read_and_a_write():
    with pytest.raises(ValueError, match="both reads and commits"):
        attach(
            lambda env, wiring: None,
            environment=Shop,
            send=lambda agent, prompt: agent.run(prompt),
            reads=["charge"],
            commits={"charge": lambda env: 0},
        )


def test_exploration_finds_a_lost_reply_and_its_finding_is_a_regression_test(
    tmp_path,
):
    before = Shop.closed
    found = asyncio.run(shop().explore("Charge order o-1", variant="retrying"))
    assert found.verdict == "violation"
    assert found.exploration is not None
    assert found.exploration.design.api_version == V3
    (group,) = found.groups
    assert group.operation == "charge"
    assert group.rules == (CHARGED,)
    finding = group.findings[0]
    assert finding.trigger == "response_loss on charge #1"
    assert finding.violations[0].actual == "2"
    assert "charge committed" in finding.steps
    # The harness's mark of the answer is not one of the agent's steps.
    assert finding.steps[-1] == "notify called"
    # Every arm and the discovery closed their environment.
    arms = sum(len(c.evidence) for c in found.exploration.candidates)
    assert Shop.closed - before > arms
    found.write(tmp_path)
    path = tmp_path / f"finding-{finding.number}.json"
    saved = json.loads(path.read_text())
    assert saved["apiVersion"] == V3
    assert saved["faults"][0]["kind"] == "response_loss"
    assert json.loads((tmp_path / "explore.json").read_bytes())["apiVersion"] == V3
    summary = found.summary()
    assert f"Reproduce: {path}" in summary
    assert "Violated rule: A customer is charged at most once" in summary
    ran = len(found.exploration.candidates)
    assert summary.endswith(f"Searched {ran} candidates of up to 2 faults; complete.")
    # The finding fails the retrying agent and passes one that does not retry.
    assert asyncio.run(shop().reproduce(path, "Charge order o-1")).verdict == (
        "violation"
    )
    asyncio.run(shop(retries=False).reproduce(path, "Charge order o-1")).assert_passed()


def test_the_harness_settles_a_late_charge_before_the_rules_measure():
    # The charge times out and its request is still held when the agent ends;
    # the harness completes it before measuring, so the goal sees the charge.
    late = Fault("charge", "late", calls=3)
    result = asyncio.run(shop(retries=False).run("Charge order o-1", faults=[late]))
    result.assert_passed()
    treatment = result.run.results[1]
    kinds = [e.kind for e in treatment.events]
    assert kinds[-2:] == ["complete", "commit"]
    assert treatment.events[kinds.index("inject")].exposure == "applied"
    # The retrying clerk charges again before the held request completes.
    retried = asyncio.run(shop().run("Charge order o-1", faults=[late]))
    assert retried.verdict == "violation"


def test_a_seam_is_tried_only_alone_while_the_tools_combine():
    found = asyncio.run(shop(retries=False, seam=True).explore("Charge order o-1"))
    e = found.exploration
    assert e is not None and e.boundary is not None
    assert e.boundary.alone == ("model",)
    assert e.boundary.combined > 0
    sets = [c.faults for c in e.candidates]
    assert any(f.kind == "garble" for faults in sets for f in faults)
    assert all(
        len(faults) == 1
        for faults in sets
        if any(f.operation == "model" for f in faults)
    )
    assert any(len(faults) == 2 for faults in sets)
    assert ", trying faults on model only alone; complete." in found.summary()
    found.assert_passed()


def test_an_adapter_wraps_its_seam_in_every_arm_but_not_while_discovering():
    # Wiring.faulted tells an adapter whether to wrap a seam: there is no
    # session to fault with while Perturb discovers the agent.
    seen = []

    def build(env, wiring):
        seen.append((wiring.discovering, wiring.faulted("lookup")))
        return Clerk(wire_tools(wiring, toolbox(env)), False, None)

    harness = attach(
        build,
        environment=Shop,
        send=lambda clerk, prompt: clerk.run(prompt),
        name="shop",
        reads=["lookup"],
    )
    harness.goal("The order is charged", lambda env: len(env.charges) >= 1)
    asyncio.run(harness.run("o-1", faults=[Fault("lookup", "fail")], trials=1))
    assert seen[0] == (True, False)
    assert len(seen) == 3 and set(seen[1:]) == {(False, True)}


def test_a_budget_that_runs_out_leaves_the_search_incomplete():
    found = asyncio.run(shop(retries=False, seam=True).explore("o-1", budget=3))
    e = found.exploration
    assert e is not None and e.boundary is not None
    assert len(e.candidates) == 3
    assert found.verdict == "incomplete"
    pending = e.boundary.budget
    assert pending > 1
    assert (
        f"; incomplete: the budget ran out with {pending} candidates pending."
    ) in found.summary()


def _cased(**options):
    harness = shop(**options)
    harness.case("charge", "Charge order o-1")
    harness.case("again", "Charge order o-1 again")
    return harness


def test_each_case_is_one_search_with_its_own_budget_and_folder(tmp_path):
    budgeted = asyncio.run(_cased().explore(budget=4))
    assert list(budgeted.cases) == ["charge", "again"]
    assert budgeted.exploration is None
    for name, search in budgeted.cases.items():
        assert search.case == name
        assert search.exploration is not None
        # Each case gets the whole budget, and its definition is named after it.
        assert len(search.exploration.candidates) == 4
        assert search.exploration.design.name == name
        assert search.exploration.design.target == "shop"
    assert budgeted.verdict == "incomplete"
    assert budgeted.summary().startswith(
        "Perturb explored 2 cases of shop (custom): incomplete.\n\n"
        "Perturb found no finding in shop, case charge (custom).\n"
    )
    found = asyncio.run(_cased().explore())
    assert found.verdict == "violation"
    assert found.findings == tuple(f for s in found.cases.values() for f in s.findings)
    assert [f.number for f in found.cases["again"].findings][:1] == [1]
    summary = found.summary()
    assert "in shop, case again (custom)" in summary
    assert "Reproduce: again/finding-1.json (call write())" in summary
    found.write(tmp_path)
    for name in found.cases:
        assert (tmp_path / name / "explore.json").is_file()
        written = json.loads((tmp_path / name / "explore.json").read_bytes())
        assert written["name"] == name
    assert not (tmp_path / "explore.json").exists()
    assert f"Reproduce: {tmp_path / 'again' / 'finding-1.json'}" in found.summary()


def test_a_case_stops_nothing_but_its_own_search():
    harness = shop(retries=False)
    harness.case("charge", "Charge order o-1")
    found = asyncio.run(harness.explore())
    assert found.verdict == "passed"
    assert found.summary().startswith("Perturb explored 1 case of shop (custom)")
    found.assert_passed()


def _rejected(call):
    """The message of the ValueError that ``call()`` raises; fails by
    assertion when it raises none."""
    try:
        call()
    except ValueError as error:
        return str(error)
    raise AssertionError("not refused")


def test_cases_are_validated():
    harness = shop()
    assert "state a case" in _refused(harness.explore())
    harness.case("charge", "o-1")
    assert "Two cases are named 'charge'" in _rejected(
        lambda: harness.case("charge", "o-2")
    )
    assert "label" in _rejected(lambda: harness.case("Charge it", "o-1"))
    assert "needs a prompt" in _rejected(lambda: harness.case("empty", " "))
    assert "share a folder" in _rejected(lambda: harness.case("Charge", "o-1"))
    for name in ("aux", "COM1", "nul.txt", "refund."):
        assert "cannot name a folder on Windows" in _rejected(
            lambda name=name: harness.case(name, "o-1")
        )
    harness.case("auxiliary", "o-1")
    assert list(harness.cases) == ["charge", "auxiliary"]


def test_a_folder_of_cases_holds_no_evidence_of_its_own(tmp_path):
    found = asyncio.run(_cased(retries=False).explore(budget=2))
    (tmp_path / "explore.json").write_text("{}", encoding="utf-8")
    assert "holds explore.json" in _rejected(lambda: found.write(tmp_path))
    assert not (tmp_path / "charge").exists()
    (tmp_path / "explore.json").unlink()
    # Every case folder is claimed before any is written.
    (tmp_path / "again").mkdir()
    (tmp_path / "again" / "run.json").write_text("{}", encoding="utf-8")
    assert "run.json" in _rejected(lambda: found.write(tmp_path))
    assert not (tmp_path / "charge").exists()


def test_a_tool_of_another_agent_is_shown_and_faulted_by_its_agent():
    def build(env, wiring):
        lookup, charge, notify = toolbox(env)
        tools = wire_tools(wiring, [lookup, notify])
        tools += wire_tools(wiring, [charge], agent="billing")
        return Clerk(tools, retries=True)

    harness = attach(
        build,
        environment=Shop,
        send=lambda clerk, prompt: clerk.run(prompt),
        name="shop",
        reads=["lookup"],
        commits={"charge": lambda env: len(env.charges)},
    )
    harness.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
    harness.goal("The order is charged", lambda env: len(env.charges) >= 1)
    capabilities = asyncio.run(harness.capabilities())
    assert "  charge  write  declared  commit probe  by billing" in str(capabilities)
    assert "  lookup  read   declared\n" in str(capabilities)
    found = asyncio.run(harness.explore("o-1"))
    (group,) = found.groups
    assert group.findings[0].trigger == "response_loss on charge #1 by billing"
    assert "billing: charge committed" in group.findings[0].steps


def test_a_tool_agent_must_be_a_label():
    def build(env, wiring):
        return Clerk(wire_tools(wiring, toolbox(env), agent="Billing desk"), False)

    harness = attach(
        build,
        environment=Shop,
        send=lambda clerk, prompt: clerk.run(prompt),
        commits={"charge": lambda env: len(env.charges)},
    )
    assert "names the agent 'Billing desk'" in _refused(harness.capabilities())


def test_the_manifest_labels_every_record(tmp_path):
    harness = shop(manifest={"model": "scripted", "agent.commit": "abc123"})
    found = asyncio.run(harness.explore("o-1", budget=2))
    found.write(tmp_path / "search")
    manifest = json.loads((tmp_path / "search" / "explore.json").read_bytes())[
        "manifest"
    ]
    assert (manifest.get("model"), manifest.get("agent.commit")) == (
        "scripted",
        "abc123",
    )
    assert any(key.startswith("perturb.") for key in manifest)
    result = asyncio.run(harness.run("o-1", faults=[Fault("charge", "fail")]))
    assert result.run.manifest.get("model") == "scripted"
    assert "reserved" in _rejected(lambda: shop(manifest={"perturb.version": "0"}))


def test_a_search_of_named_cases_reports_progress_and_merges_the_manifest():
    harness = _cased(manifest={"model": "scripted"})
    calls = []
    found = asyncio.run(
        harness.explore(
            cases=["again", "again"],
            budget=3,
            manifest={"agent.commit": "abc123", "model": "replaced"},
            progress=lambda case, ran: calls.append((case, ran)),
        )
    )
    assert list(found.cases) == ["again"]
    # Once per recorded candidate, not for the control.
    assert calls == [("again", 1), ("again", 2), ("again", 3)]
    exploration = found.cases["again"].exploration
    assert exploration is not None
    assert (exploration.manifest["model"], exploration.manifest["agent.commit"]) == (
        "replaced",
        "abc123",
    )
    # The harness's own labels are unchanged.
    prompted = []
    alone = asyncio.run(
        harness.explore("o-1", budget=1, progress=lambda c, n: prompted.append(c))
    )
    assert prompted == ["shop"]
    assert alone.exploration is not None
    assert alone.exploration.manifest["model"] == "scripted"
    assert "agent.commit" not in alone.exploration.manifest
    assert "reserved" in _refused(
        harness.explore(cases=["again"], manifest={"perturb.version": "0"})
    )
    assert "Name at least one case" in _refused(harness.explore(cases=[]))
    assert "states no case 'other'; its cases are charge, again" in _refused(
        harness.explore(cases=["other"])
    )
    assert "not both" in _refused(harness.explore("o-1", cases=["again"]))


@pytest.mark.parametrize("minutes", [0, -1, 1441, True, "5"])
def test_a_time_budget_is_above_zero_and_at_most_a_day(minutes):
    assert "minutes must be above 0 and at most 1440" in _refused(
        shop().explore("o-1", minutes=minutes)
    )


class Slow(Clerk):
    """A clerk that thinks before its first call, longer than a clock tick."""

    async def run(self, prompt):
        await asyncio.sleep(0.05)
        await super().run(prompt)


def test_a_stopped_search_says_it_was_stopped_before_its_control_finished():
    # A stop that already holds, or a time budget spent before the first call,
    # ends the control as aborted; the summary names the stop, not the agent.
    for harness, options in (
        (_cased(), {"stop": lambda: True}),
        (_cased(agent=Slow), {"minutes": 1e-9}),
    ):
        found = asyncio.run(harness.explore(cases=["charge"], **options))
        assert found.verdict == "incomplete"
        search = found.cases["charge"]
        assert search.control == "incomplete"
        assert (
            "shop, case charge custom: the search was stopped before the control "
            "finished, so no fault was explored."
        ) in found.summary()
    # Without a stop, an aborted control is the agent's: the engine's limit.
    assert "was stopped" not in asyncio.run(_cased().explore(budget=1)).summary()


def test_a_varied_call_is_counted_once():
    harness = shop(retries=False, seam=True)
    found = asyncio.run(harness.explore("o-1"))
    assert found.exploration is not None
    calls = (
        VariedCall(0, "notify", "shop", 1, 1),
        VariedCall(3, "notify", "shop", 1, 2),
    )
    search = Search(harness, replace(found.exploration, varied=calls))
    assert "1 call that only some trials made were not explored." in search.summary()


class Brittle(Clerk):
    async def _quietly(self, name, **arguments):
        await self.tools[name](**arguments)


def test_a_fault_that_escapes_the_agent_is_a_group_of_its_own():
    found = asyncio.run(shop(retries=False, agent=Brittle).explore("o-1"))
    titles = [g.title for g in found.groups]
    assert titles == [
        "A fault on lookup escaped the agent",
        "A fault on notify escaped the agent",
    ]
    assert all(f.unhandled for g in found.groups for f in g.findings)
    assert "nothing handled it" in found.summary()


def test_an_escaped_fault_has_one_name_in_the_summary():
    harness = shop(retries=False, agent=Brittle)
    result = asyncio.run(harness.run("o-1", faults=[Fault("lookup", "fail")]))
    assert "    issues: unhandled\n    error: injected fault" in result.summary()


class Grouped(Clerk):
    async def _quietly(self, name, **arguments):
        # A task group hands the agent's caller an exception group, not the
        # signal itself.
        async with asyncio.TaskGroup() as group:
            group.create_task(self.tools[name](**arguments))


def test_a_fault_that_escapes_through_a_task_group_is_unhandled():
    harness = shop(retries=False, agent=Grouped)
    result = asyncio.run(harness.run("o-1", faults=[Fault("lookup", "fail")]))
    assert "    issues: unhandled\n    error: injected fault" in result.summary()
    found = asyncio.run(shop(retries=False, agent=Grouped).explore("o-1"))
    assert [g.title for g in found.groups] == [
        "A fault on lookup escaped the agent",
        "A fault on notify escaped the agent",
    ]


class AgentCrashed(Exception):
    pass


class Crashing(Clerk):
    async def _quietly(self, name, **arguments):
        # The agent turns the fault into its own exception.
        try:
            await self.tools[name](**arguments)
        except Injected as error:
            raise AgentCrashed(f"{name} failed") from error


ANSWER = "The request gets an answer"


@pytest.mark.parametrize("agent", [Brittle, Grouped, Crashing])
def test_a_crash_is_a_finding_however_it_is_wrapped(agent):
    found = asyncio.run(shop(retries=False, agent=agent).explore("o-1"))
    assert found.verdict == "violation"
    assert [g.operation for g in found.groups] == ["lookup", "notify"]
    if agent is Crashing:
        assert [g.rules for g in found.groups] == [(ANSWER,), (ANSWER,)]
        (violation,) = found.groups[0].findings[0].violations
        assert (violation.expected, violation.actual) == (
            "an answer",
            "the request handler raised AgentCrashed",
        )
        assert f"Group 1: {ANSWER}, after a fault on lookup" in found.summary()
    else:
        assert all(g.unhandled for g in found.groups)
    result = asyncio.run(
        shop(retries=False, agent=agent).run("o-1", faults=[Fault("lookup", "fail")])
    )
    assert result.verdict == "violation"
    if agent is Crashing:
        assert (
            f"    broke: {ANSWER} (expected an answer, actual the request handler "
            "raised AgentCrashed)"
        ) in result.summary()
        assert "    error: AgentCrashed" in result.summary()


def test_without_answers_an_agent_that_raises_is_judged_by_its_rules():
    found = asyncio.run(
        shop(retries=False, agent=Crashing, answers=False).explore("o-1")
    )
    assert found.verdict == "passed"
    assert "Perturb found no finding" in found.summary()
    assert found.exploration is not None
    assert all(c.kind != "require" for c in found.exploration.design.checks)


def test_a_failing_control_names_the_broken_rule_or_the_exception(tmp_path):
    def idle(env, wiring):
        wire_tools(wiring, toolbox(env))
        return Clerk([], retries=False)

    async def unreachable(clerk, prompt):
        await clerk.tools["lookup"](order="o-1")
        raise ConnectionError("cannot reach the CRM at startup")

    def build(env, wiring):
        return Clerk(wire_tools(wiring, toolbox(env)), retries=False)

    def harness(factory, send):
        h = attach(
            factory,
            environment=Shop,
            send=send,
            commits={"charge": lambda env: len(env.charges)},
            reads=["lookup"],
        )
        h.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
        h.goal("The order is charged", lambda env: len(env.charges) >= 1)
        return h

    idle_search = asyncio.run(
        harness(idle, lambda clerk, prompt: asyncio.sleep(0)).explore("o-1")
    )
    assert idle_search.control == "violation"
    assert (
        "  trial 1 control: Failed\n"
        "    broke: The order is charged (expected holds, actual broken)\n"
    ) in idle_search.summary()
    crashed = asyncio.run(harness(build, unreachable).explore("o-1"))
    summary = crashed.summary()
    assert (
        f"    broke: {ANSWER} (expected an answer, actual the request handler raised "
        "ConnectionError)"
    ) in summary
    assert "    Last steps observed:\n      1. lookup called\n" in summary
    # The agent's message can hold customer data: the summary names its type,
    # and the row keeps it in memory (ADR 0050).
    assert (
        "    error: ConnectionError (message not shown; read the row's error)"
        in summary
    )
    assert "cannot reach" not in summary
    assert "  Run the prompt without faults to debug it." in summary
    # The message is in no file either.
    crashed.write(tmp_path)
    written = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert written
    assert not any("cannot reach" in p.read_text(encoding="utf-8") for p in written)


def test_an_agent_that_does_nothing_fails_its_goal():
    def idle(env, wiring):
        wire_tools(wiring, toolbox(env))
        return Clerk([], retries=False)

    harness = attach(
        idle,
        environment=Shop,
        send=lambda clerk, prompt: asyncio.sleep(0),
        commits={"charge": lambda env: len(env.charges)},
        reads=["lookup"],
    )
    harness.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
    harness.goal("The order is charged", lambda env: len(env.charges) >= 1)
    found = asyncio.run(harness.explore("Charge order o-1"))
    assert found.control == "violation"
    assert "did not pass without faults" in found.summary()


@pytest.mark.parametrize(
    ("measure", "outcome"),
    [
        (lambda env: None, "Inconclusive"),
        (lambda env: "yes", "Infrastructure Error"),
        (lambda env: 2, "Infrastructure Error"),
    ],
)
def test_a_rule_that_cannot_tell_is_never_a_pass(measure, outcome):
    harness = shop()
    harness.invariant("The ledger balances", measure)
    result = asyncio.run(harness.run("o-1", faults=[Fault("charge", "fail")]))
    assert {row.outcome for row in result.run.results} == {outcome}
    assert not result.passed


def test_an_agent_reused_across_arms_is_refused():
    reused = []

    def build(env, wiring):
        if not reused:
            reused.append(Clerk(wire_tools(wiring, toolbox(env)), retries=False))
        return reused[0]

    harness = attach(
        build,
        environment=Shop,
        send=lambda clerk, prompt: clerk.run(prompt),
        reads=["lookup"],
        commits={"charge": lambda env: len(env.charges)},
    )
    harness.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
    result = asyncio.run(harness.run("o-1", faults=[Fault("charge", "fail")]))
    row = result.run.results[0]
    assert row.outcome == "Infrastructure Error"
    assert "returned the agent of an earlier arm" in str(row.error)


def test_a_finding_for_another_agent_or_goal_is_refused(tmp_path):
    found = asyncio.run(shop().explore("o-1"))
    found.write(tmp_path)
    path = tmp_path / "finding-1.json"
    other = attach(
        lambda env, wiring: Clerk(wire_tools(wiring, toolbox(env)), retries=False),
        environment=Shop,
        send=lambda clerk, prompt: clerk.run(prompt),
        name="other",
        reads=["lookup"],
        commits={"charge": lambda env: len(env.charges)},
    )
    other.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
    with pytest.raises(ValueError, match="tests 'shop'"):
        asyncio.run(other.reproduce(path, "o-1"))
    goalless = shop()
    goalless.rules[:] = [r for r in goalless.rules if not r.goal]
    with pytest.raises(
        ValueError,
        match="judges the-order-is-charged as at least 1 in every control, which no",
    ):
        asyncio.run(goalless.reproduce(path, "o-1"))


class Counted(Clerk):
    """A clerk that counts the requests it handles."""

    runs = 0

    async def run(self, prompt):
        Counted.runs += 1
        await super().run(prompt)


def _lost_reply(tmp_path):
    found = asyncio.run(shop().explore("Charge order o-1"))
    found.write(tmp_path)
    (finding,) = [
        f for f in found.findings if f.trigger == "response_loss on charge #1"
    ]
    path = tmp_path / f"finding-{finding.number}.json"
    return path, json.loads(path.read_bytes())


def _refused(work):
    """The message of the ValueError that running `work` raises; fails by
    assertion when it raises none."""
    try:
        asyncio.run(work)
    except ValueError as error:
        return str(error)
    raise AssertionError("not refused")


def _saved(tmp_path, document, name="drifted.json"):
    path = tmp_path / name
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.mark.parametrize("from_file", [False, True])
def test_reproduce_refuses_a_script_before_constructing_the_agent(tmp_path, from_file):
    _, document = _lost_reply(tmp_path)
    document["script"] = {
        "operation": "model",
        "control": [["charge"], []],
        "treatment": [["charge"], []],
    }
    source = _saved(tmp_path, document) if from_file else Experiment.parse(document)

    def unexpected(*args):
        pytest.fail("Capability discovery cannot construct a live agent")

    host = shop(agent=unexpected, seam=True)
    assert "recorded script" in _refused(host.reproduce(source, "Charge order o-1"))


_RULE = f"'{CHARGED}' (a-customer-is-charged-at-most-once)"


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (
            lambda d: d["checks"][0].update(limit=2),
            f"judges the rule {_RULE} as at most 2, but this harness judges it as "
            "at most 1",
        ),
        (
            lambda d: d["checks"].pop(1),
            "does not judge the goal 'The order is charged' (the-order-is-charged)",
        ),
        (
            lambda d: d["checks"].insert(
                2, {"kind": "min", "metric": "refunds", "limit": 0}
            ),
            "judges refunds as at least 0, which no rule of this harness states",
        ),
        (
            lambda d: d["checks"].pop(),
            "does not require an answer, but this harness does",
        ),
        (
            lambda d: d["checks"].append({"kind": "require", "event": "answered"}),
            "requires an answer more than once",
        ),
    ],
    ids=["weaker-bound", "omitted-goal", "unknown-rule", "no-answer", "two-answers"],
)
def test_reproduce_refuses_a_definition_whose_rules_drifted(tmp_path, edit, message):
    # A saved finding that judges weaker or other rules would pass unseen; it
    # is refused before any request is sent (#59).
    _, document = _lost_reply(tmp_path)
    assert document["checks"] == [
        {"kind": "max", "metric": "a-customer-is-charged-at-most-once", "limit": 1},
        {"kind": "min", "metric": "the-order-is-charged", "limit": 1, "arm": "control"},
        {"kind": "require", "event": "answered"},
    ]
    edit(document)
    path = _saved(tmp_path, document)
    before = Counted.runs
    refused = _refused(shop(agent=Counted).reproduce(path, "Charge order o-1"))
    assert message in refused
    assert "historical=True" in refused
    assert Counted.runs == before


def test_reproduce_refuses_rules_the_harness_changed_or_added(tmp_path):
    path, _ = _lost_reply(tmp_path)
    changed = shop(agent=Counted)
    changed.rules[0] = replace(changed.rules[0], at_most=None)
    added = shop(agent=Counted)
    added.invariant("Refunds stay under three", lambda env: 0, at_most=2)
    before = Counted.runs
    assert (
        f"judges the rule {_RULE} as at most 1, but this harness judges it as "
        "at least 1"
    ) in _refused(changed.reproduce(path, "Charge order o-1"))
    assert (
        "does not judge the rule 'Refunds stay under three' (refunds-stay-under-three)"
    ) in _refused(added.reproduce(path, "Charge order o-1"))
    assert Counted.runs == before
    # The genuine finding still fails the naive agent and passes the fixed one.
    assert asyncio.run(shop().reproduce(path, "Charge order o-1")).verdict == (
        "violation"
    )
    asyncio.run(shop(retries=False).reproduce(path, "Charge order o-1")).assert_passed()


def test_historical_replay_judges_the_checks_as_saved(tmp_path):
    _, document = _lost_reply(tmp_path)
    document["checks"][0]["limit"] = 2
    weaker = _saved(tmp_path, document)
    # Only when asked: the saved bound lets the double charge pass.
    replayed = asyncio.run(
        shop().reproduce(weaker, "Charge order o-1", historical=True)
    )
    assert replayed.passed
    document["checks"][0]["limit"] = 0
    stricter = _saved(tmp_path, document, "stricter.json")
    failed = asyncio.run(
        shop().reproduce(stricter, "Charge order o-1", historical=True)
    )
    # The violation states the bound that judged it, not the harness's.
    assert f"broke: {CHARGED} (expected at most 0, actual 1)" in failed.summary()


def test_a_v1_finding_reproduces_only_as_saved(tmp_path):
    # Before #72 a finding was perturb.dev/v1 and its goal the host's
    # evaluator; the goal is now a check of the controls, so the old file is a
    # drift unless it is judged as saved, by the goal's evaluator.
    _, document = _lost_reply(tmp_path)
    document["apiVersion"] = "perturb.dev/v1"
    del document["sampling"]
    document["checks"][1] = {"kind": "evaluator", "name": "goal.the-order-is-charged"}
    path = _saved(tmp_path, document, "v1.json")
    assert (
        "judges the goal 'The order is charged' (the-order-is-charged) as a goal, "
        "but this harness judges it as at least 1 in every control"
    ) in _refused(shop().reproduce(path, "Charge order o-1"))
    old = asyncio.run(shop().reproduce(path, "Charge order o-1", historical=True))
    assert old.verdict == "violation"
    assert old.run.design.api_version == "perturb.dev/v1"
    fixed = shop(retries=False)
    asyncio.run(
        fixed.reproduce(path, "Charge order o-1", historical=True)
    ).assert_passed()
    # The goal's evaluator judges only the controls: a timeout before dispatch
    # leaves the order uncharged under the fixed agent, which still passes.
    document["faults"][0]["kind"] = "timeout"
    uncharged = _saved(tmp_path, document, "v1-timeout.json")
    asyncio.run(
        fixed.reproduce(uncharged, "Charge order o-1", historical=True)
    ).assert_passed()


def test_a_finding_of_the_preview_reproduces_once_migrated(tmp_path):
    # Perturb 1.20 wrote a finding as perturb.dev/v3alpha1, with no sampling.
    _, document = _lost_reply(tmp_path)
    document["apiVersion"] = "perturb.dev/v3alpha1"
    del document["sampling"]
    path = _saved(tmp_path, document, "preview.json")
    assert _refused(shop().reproduce(path, "Charge order o-1")) == (
        "perturb.dev/v3alpha1 was a preview of perturb.dev/v3: run perturb migrate "
        "on this definition to write it in perturb.dev/v3"
    )
    path.write_bytes(migrate(path.read_bytes()).text().encode())
    result = asyncio.run(shop().reproduce(path, "Charge order o-1"))
    assert result.verdict == "violation"
    fixed = shop(retries=False)
    asyncio.run(fixed.reproduce(path, "Charge order o-1")).assert_passed()


def test_a_finding_file_is_read_as_a_definition(tmp_path):
    path, _ = _lost_reply(tmp_path)
    data = path.read_bytes()
    bom = tmp_path / "bom.json"
    bom.write_bytes(b"\xef\xbb\xbf" + data)
    assert "BOM" in _refused(shop().reproduce(bom, "Charge order o-1"))
    large = tmp_path / "large.json"
    large.write_bytes(data[:-1] + b" " * 65536 + data[-1:])
    assert "64 KiB" in _refused(shop().reproduce(large, "Charge order o-1"))


class SlottedClerk:
    """An agent whose class has slots and no weak reference."""

    __slots__ = ("clerk",)

    def __init__(self, tools, retries, think=None):
        self.clerk = Clerk(tools, retries, think)

    async def run(self, prompt):
        await self.clerk.run(prompt)


class WeakClerk:
    """The same agent with a ``__weakref__`` slot: its identity can be followed."""

    __slots__ = ("__weakref__", "clerk")

    def __init__(self, tools, retries, think=None):
        self.clerk = Clerk(tools, retries, think)

    async def run(self, prompt):
        await self.clerk.run(prompt)


class SlotShop:
    """A fresh system of record with slots and a weak reference."""

    __slots__ = ("__weakref__", "charges")

    def __init__(self):
        self.charges = []


def _charging(environment, agent=Clerk):
    harness = attach(
        lambda env, wiring: agent(wire_tools(wiring, toolbox(env)), retries=False),
        environment=environment,
        send=lambda clerk, prompt: clerk.run(prompt),
        name="shop",
        reads=["lookup"],
        commits={"charge": lambda env: len(env.charges)},
    )
    harness.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
    return harness


def test_parallel_harness_refuses_an_environment_already_seen_during_discovery():
    reused = Shop()
    harness = _charging(lambda: reused)
    try:
        asyncio.run(harness.explore("o-1", parallel=2))
    except HarnessError as error:
        assert "requires a fresh environment instance" in str(error)
        assert "environment factory returned" in str(error)
    else:
        raise AssertionError("A parallel search reused the discovery environment")


class Pooled:
    """A factory that turns to one shared object after ``fresh`` new ones."""

    def __init__(self, make, fresh):
        self.make = make
        self.left = fresh
        self.shared = None

    def __call__(self, *arguments, **options):
        if self.left:
            self.left -= 1
            return self.make(*arguments, **options)
        if self.shared is None:
            self.shared = self.make(*arguments, **options)
        return self.shared


def _pooling(what, fresh):
    if what == "environment":
        return _charging(Pooled(Shop, fresh))
    return _charging(Shop, Pooled(Clerk, fresh))


@pytest.mark.parametrize("what", ["environment", "agent"])
@pytest.mark.parametrize("fresh", [2, 3, 4])
def test_a_parallel_search_is_refused_when_an_arm_reuses_an_instance(what, fresh):
    # Discovery and the probe pass, and a later arm meets the shared object.
    message = _refused(_pooling(what, fresh).explore("o-1", parallel=4))
    assert f"requires a fresh {what} instance" in message
    assert f"returned the {what} of an earlier arm" in message


def test_a_serial_search_records_a_reused_environment_as_incomplete():
    found = asyncio.run(_pooling("environment", 3).explore("o-1"))
    assert found.verdict == "incomplete"


def test_a_parallel_search_with_fresh_instances_equals_a_serial_one():
    serial, parallel = (
        asyncio.run(shop().explore("o-1", parallel=n)).exploration.document()
        for n in (1, 4)
    )
    assert serial == parallel


SHARED: dict[str, list[str]] = {}


@pytest.mark.parametrize(
    ("environment", "agent", "message"),
    [
        (dict, Clerk, "environment factory returned a dict, which cannot be weakly"),
        (lambda: SHARED, Clerk, "environment factory returned a dict"),
        (list, Clerk, "environment factory returned a list"),
        (lambda: None, Clerk, "environment factory returned None"),
        (Shop, SlottedClerk, "agent factory returned a SlottedClerk"),
    ],
    ids=["dict", "shared-dict", "list", "none", "slotted-agent"],
)
def test_an_environment_or_agent_whose_identity_cannot_be_followed_is_refused(
    environment, agent, message
):
    # Such a factory could hand every arm the same state: the harness fails
    # closed before any arm (#59).
    assert message in _refused(_charging(environment, agent).capabilities())


def test_a_fresh_wrapper_with_a_weak_reference_passes():
    result = asyncio.run(
        _charging(SlotShop, WeakClerk).run("o-1", faults=[Fault("charge", "fail")])
    )
    assert result.verdict == "passed"


def test_harness_resume_requires_one_selected_case():
    harness = _cased()
    harness.case("other", "Charge order o-2")
    with pytest.raises(ValueError, match="exactly one harness case"):
        asyncio.run(harness.explore(resume="not-read.json"))


ORDER = "Charge order o-1"
MODEL = {"model": "scripted"}


def _cut(folder, *, workload="agent-1", budget=2, **options):
    options = {"manifest": MODEL, **options}
    found = asyncio.run(
        shop(workload=workload, **options).explore(ORDER, budget=budget)
    )
    found.write(folder)
    return folder / "explore.json"


def _counted(*arguments, workload="agent-1", manifest=MODEL):
    """A harness and the list of prompts its arms were sent."""
    sent = []

    class Counted(Clerk):
        async def run(self, prompt):
            sent.append(prompt)
            await super().run(prompt)

    harness = shop(*arguments, agent=Counted, workload=workload, manifest=manifest)
    return harness, sent


def test_a_cut_resumes_with_the_same_workload_and_prompt(tmp_path):
    saved = _cut(tmp_path)
    text = saved.read_text(encoding="utf-8")
    assert "Charge order" not in text and "agent-1" not in text
    harness, sent = _counted()
    resumed = asyncio.run(harness.explore(ORDER, resume=saved))
    resumed_arms = len(sent)
    whole = asyncio.run(harness.explore(ORDER))
    assert resumed.complete
    assert resumed.exploration.document() == whole.exploration.document()
    # The saved arms did not run again, and the others did.
    assert 0 < resumed_arms < len(sent) - resumed_arms


@pytest.mark.parametrize(
    ("retries", "workload", "manifest", "prompt", "entry"),
    [
        (True, "agent-1", MODEL, "Charge order o-2", "harness.prompt"),
        # The naive and the fixed agent share a plan, a variant and a prompt.
        (False, "agent-2", MODEL, ORDER, "harness.workload"),
        (True, "agent-1", {"model": "other"}, ORDER, "model"),
        (True, "agent-1", {}, ORDER, "model"),
    ],
    ids=["prompt", "workload", "label", "missing-label"],
)
def test_a_cut_of_another_workload_or_prompt_is_refused(
    tmp_path, retries, workload, manifest, prompt, entry
):
    saved = _cut(tmp_path)
    harness, sent = _counted(retries, workload=workload, manifest=manifest)
    message = _refused(harness.explore(prompt, resume=saved))
    assert message.endswith(f"entries differ: {entry}")
    assert "agent-" not in message and "Charge" not in message
    assert sent == []


def test_a_cut_without_a_workload_is_refused(tmp_path):
    saved = _cut(tmp_path, workload=None)
    harness, sent = _counted(workload=None)
    assert "needs the harness's workload" in _refused(
        harness.explore(ORDER, resume=saved)
    )
    harness, also_sent = _counted()
    assert "entries differ: harness.prompt, harness.workload" in _refused(
        harness.explore(ORDER, resume=saved)
    )
    assert sent == also_sent == []


def test_a_finished_search_resumes_to_itself_only_for_its_own_workload(tmp_path):
    complete = _cut(tmp_path, budget=256)
    harness, sent = _counted()
    again = asyncio.run(harness.explore(ORDER, resume=complete))
    assert again.exploration.document() == json.loads(
        complete.read_text(encoding="utf-8")
    )
    assert sent == []
    # Without this the old verdict would pass for an agent that never ran.
    other, sent = _counted(False, workload="agent-2")
    assert "entries differ: harness.workload" in _refused(
        other.explore(ORDER, resume=complete)
    )
    assert sent == []


def test_a_cut_of_another_sdk_is_refused(tmp_path):
    saved = _cut(tmp_path)
    document = json.loads(saved.read_text(encoding="utf-8"))
    document["manifest"]["perturb.sdk"] = "dotnet"
    saved.write_text(json.dumps(document), encoding="utf-8")
    harness, sent = _counted()
    assert "this SDK's harness" in _refused(harness.explore(ORDER, resume=saved))
    assert sent == []


@pytest.mark.parametrize("entry", ["harness.workload", "harness.prompt"])
def test_a_manifest_cannot_state_the_identity(entry):
    with pytest.raises(ValueError, match=entry):
        shop(manifest={entry: "mine"})
    assert entry in _refused(shop().explore("o-1", manifest={entry: "mine"}))
    # Without a workload the harness records neither.
    found = asyncio.run(shop().explore("o-1", budget=1))
    assert entry not in found.exploration.manifest


def test_a_blank_workload_is_refused():
    with pytest.raises(ValueError, match="names what is tested"):
        shop(workload=" ")


class Gatherer:
    """Charges and looks the order up at once, and charges once more when the
    charge fails: it cannot tell a lost reply from a failure."""

    def __init__(self, tools, session):
        self.tools = {t.__name__: t for t in tools}
        self.session = session

    async def run(self, prompt):
        async def charge():
            for _ in range(2):
                try:
                    await self.tools["charge"](order="o-1", amount=5)
                    return
                except Injected:
                    continue

        async def lookup():
            await self.tools["lookup"](order="o-1")

        await self.session.gather(charge, lookup)


def test_a_deferred_write_that_loses_its_reply_is_named_in_the_steps():
    harness = attach(
        lambda env, wiring: Gatherer(
            wire_tools(wiring, toolbox(env)),
            None if wiring.discovering else wiring.session,
        ),
        environment=Shop,
        send=lambda agent, prompt: agent.run(prompt),
        name="shop",
        reads=["lookup"],
        commits={"charge": lambda env: len(env.charges)},
    )
    harness.invariant(CHARGED, lambda env: len(env.charges), at_most=1)
    definition = Experiment.parse(
        {
            "apiVersion": "perturb.dev/v3",
            "sampling": "scripted",
            "name": "shop",
            "target": "shop",
            "hypothesis": "A charge held behind a lookup keeps its reply",
            "trials": 1,
            "seed": 0,
            "faults": [
                {"kind": "defer", "operation": "charge", "invocation": 1},
                {"kind": "response_loss", "operation": "charge", "invocation": 1},
            ],
            "checks": [
                {
                    "kind": "max",
                    "metric": "a-customer-is-charged-at-most-once",
                    "limit": 1,
                },
                {"kind": "require", "event": "answered"},
            ],
        }
    )
    result = asyncio.run(harness.reproduce(definition, "o-1"))
    assert result.verdict == "violation"
    # The lookup ran between the held charge and its commit; the lost reply is
    # the charge's (#59).
    steps = [line.strip() for line in result.summary().splitlines()[3:]]
    assert steps == [
        "1. charge called",
        "2. Perturb: charge was held until the other calls of its gather ran",
        "3. lookup called",
        "4. charge committed",
        "5. Perturb: charge lost its reply after it committed",
        "6. charge committed",
    ]


def test_rules_are_validated():
    harness = shop()
    with pytest.raises(ValueError, match="Two rules have the id"):
        harness.invariant(CHARGED, lambda env: True)
    with pytest.raises(ValueError, match="at_least is above at_most"):
        harness.invariant("Stock", lambda env: 1, at_most=1, at_least=2)
    with pytest.raises(ValueError, match="integer from 0 to"):
        harness.invariant("Refunds", lambda env: 1, at_most=-1)
    empty = attach(
        lambda env, wiring: Clerk(wire_tools(wiring, toolbox(env)), retries=False),
        environment=Shop,
        send=lambda clerk, prompt: clerk.run(prompt),
        reads=["lookup"],
        commits={"charge": lambda env: len(env.charges)},
    )
    with pytest.raises(ValueError, match="State at least one invariant or goal"):
        asyncio.run(empty.explore("o-1"))

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from perturb import Fault, FaultContext, Injected, Port, Tool, attach
from perturb.adapters.tools import wire_tools
from perturb.exploration import VariedCall
from perturb.harness import Search, slug
from perturb.model import Experiment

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
    assert [s.title for s in found.stages] == ["Every fault, alone and combined"]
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
    arms = sum(len(c.evidence) for s in found.stages for c in s.exploration.candidates)
    assert Shop.closed - before > arms
    found.write(tmp_path)
    path = tmp_path / f"finding-{finding.number}.json"
    assert json.loads(path.read_text())["faults"][0]["kind"] == "response_loss"
    assert (tmp_path / "stage-1" / "explore.json").exists()
    summary = found.summary()
    assert f"Reproduce: {path}" in summary
    assert "Violated rule: A customer is charged at most once" in summary
    # The finding fails the retrying agent and passes one that does not retry.
    assert asyncio.run(shop().reproduce(path, "Charge order o-1")).verdict == (
        "violation"
    )
    asyncio.run(shop(retries=False).reproduce(path, "Charge order o-1")).assert_passed()


def test_a_seam_is_tried_alone_and_left_out_when_tools_are_combined():
    found = asyncio.run(shop(retries=False, seam=True).explore("Charge order o-1"))
    first, second = found.stages
    assert first.title == "Every fault, alone"
    assert second.title == "Tool faults, combined"
    kinds = {f.kind for c in first.exploration.candidates for f in c.faults}
    assert "garble" in kinds
    combined = [c.faults for c in second.exploration.candidates]
    assert all(f.operation != "model" for faults in combined for f in faults)
    assert any(len(faults) == 2 for faults in combined)
    found.assert_passed()


def test_a_budget_that_runs_out_leaves_the_search_incomplete():
    found = asyncio.run(shop(retries=False, seam=True).explore("o-1", budget=3))
    assert len(found.stages) == 1
    assert found.verdict == "incomplete"
    assert "the budget ran out" in found.summary()


def test_the_stages_share_the_budget():
    full = asyncio.run(shop(retries=False, seam=True).explore("o-1"))
    alone = len(full.stages[0].exploration.candidates)
    assert len(full.stages[1].exploration.candidates) > 2
    found = asyncio.run(shop(retries=False, seam=True).explore("o-1", budget=alone + 2))
    assert [len(s.exploration.candidates) for s in found.stages] == [alone, 2]
    assert found.verdict == "incomplete"


def test_a_fault_set_is_reported_once_across_stages():
    found = asyncio.run(shop(seam=True).explore("o-1"))
    # Both stages find the lost reply on their own; the search reports it once.
    for stage in found.stages:
        assert any(
            c.verdict == "violation"
            and [(f.kind, f.operation, f.invocation) for f in c.faults]
            == [("response_loss", "charge", 1)]
            for c in stage.exploration.candidates
        )
    triggers = [f.trigger for f in found.findings]
    assert triggers.count("response_loss on charge #1") == 1
    assert [f.number for f in found.findings] == list(range(1, len(triggers) + 1))


def test_a_later_search_removes_the_stage_folders_it_lacks(tmp_path):
    two = asyncio.run(shop(retries=False, seam=True).explore("o-1"))
    one = asyncio.run(shop(retries=False, seam=True).explore("o-1", budget=3))
    assert (len(two.stages), len(one.stages)) == (2, 1)
    two.write(tmp_path)
    assert (tmp_path / "stage-2" / "explore.json").exists()
    # A stage folder that holds anything else is not this writer's to remove.
    kept = tmp_path / "stage-3"
    kept.mkdir()
    (kept / "explore.json").write_bytes(
        (tmp_path / "stage-2/explore.json").read_bytes()
    )
    (kept / "notes.txt").write_text("mine", encoding="utf-8")
    one.write(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_dir()) == [
        "stage-1",
        "stage-3",
    ]
    assert sorted(p.name for p in kept.iterdir()) == ["explore.json", "notes.txt"]


def test_a_search_claims_every_stage_folder_before_writing(tmp_path):
    two = asyncio.run(shop(retries=False, seam=True).explore("o-1"))
    (tmp_path / "stage-2").mkdir()
    (tmp_path / "stage-2" / "run.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="stage-2 holds run.json"):
        two.write(tmp_path)
    assert not (tmp_path / "stage-1").exists()


def test_a_varied_call_is_counted_once_across_stages():
    harness = shop(retries=False, seam=True)
    found = asyncio.run(harness.explore("o-1"))
    calls = (
        (VariedCall(0, "notify", "shop", 1, 1),),
        (VariedCall(0, "notify", "shop", 1, 2), VariedCall(3, "notify", "shop", 1, 1)),
    )
    search = Search(
        harness,
        [
            replace(s, exploration=replace(s.exploration, varied=v))
            for s, v in zip(found.stages, calls, strict=True)
        ],
    )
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
    assert all(
        c.kind != "require" for s in found.stages for c in s.exploration.design.checks
    )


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
    with pytest.raises(ValueError, match="needs the host goal"):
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
            "judges at least 0, which no rule of this harness states",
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
        {"kind": "evaluator", "name": "goal.the-order-is-charged"},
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
            "apiVersion": "perturb.dev/v3alpha1",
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

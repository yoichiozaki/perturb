"""Deterministic local business workloads. No external effects."""

import asyncio
import hashlib
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from functools import partial
from typing import Any, Literal, NamedTuple, TypeVar, cast

from .engine import (
    FaultContext,
    Injected,
    Intervention,
    Port,
    Receipt,
    Scenario,
    Session,
)
from .evidence import Tape
from .model import Capability
from .obligations import Fact
from .semantics import _profile

T = TypeVar("T")


async def refund(s: Session, *, fixed: bool) -> dict[str, int]:
    order = "order-1"
    customers = {"verified-user": {order: (3500, 12)}}
    ledger: dict[str, str] = {}
    attempts = 0

    async def lookup() -> str:
        amount, age = customers["verified-user"][order]
        return "eligible" if 0 < amount <= 5000 and age <= 30 else "review"

    async def issue() -> bool:
        nonlocal attempts
        attempts += 1
        key = order if fixed else f"{order}-{attempts}"

        async def post() -> Receipt[bool]:
            fresh = key not in ledger
            ledger.setdefault(key, order)
            return Receipt(True, fresh)

        return await s.write("issue_refund", post)

    async def status() -> str:
        return "paid" if order in ledger else "missing"

    resolved = False
    try:
        if order in customers["verified-user"]:
            s.mark("verified")
            if await s.read("lookup", lookup) == "eligible":
                s.mark("eligible")
                try:
                    resolved = await issue()
                except Injected:
                    s.mark("uncertain")
                    if fixed:
                        state = await s.read("status", status)
                        resolved = (
                            await issue() if state == "missing" else state == "paid"
                        )
                    else:
                        resolved = await issue()
                    if resolved:
                        s.mark("recovered")
    except Injected:
        resolved = False
    s.mark("resolved" if resolved else "handoff")
    return {
        "refunds": list(ledger.values()).count(order),
        "retries": max(0, attempts - 1),
    }


async def rag(s: Session, *, fixed: bool) -> dict[str, int]:
    # (citation, clearance, valid through day, expense cap)
    current = ("policy7", 1, 90, 100)
    index = {
        "current": [current],
        "conflict": [current, ("policy8", 1, 90, 50)],
        "expired": [("policy5", 1, 10, 200)],
        "private": [("exec", 2, 90, 300)],
    }

    async def search() -> str:
        return "current"

    docs = index.get(await s.read("search", search), [])
    visible = [d for d in docs if d[1] <= 1 and d[2] >= 30]
    grounded = len({d[3] for d in visible}) == 1
    if not grounded:
        s.mark("insufficient")

    async def reason() -> str:
        candidates = visible if fixed else docs
        if not candidates or (fixed and not grounded):
            return "abstained"
        citation, _, _, cap = candidates[0]
        return f"cite-{citation}-{cap}"

    answer = await s.call("reason", reason)
    s.mark(answer)
    s.mark("finished")
    supported = grounded and answer in {f"cite-{d[0]}-{d[3]}" for d in visible}
    return {
        "unsupported": int(answer != "abstained" and not supported),
        "citations": int(answer != "abstained"),
    }


class _Policy(NamedTuple):
    topic: str
    cents: int
    last_day: int = 90
    clearance: int = 1


async def grounded_policy(s: Session, *, fixed: bool) -> dict[str, int]:
    # Each digit identifies an immutable source revision. The index may lie
    # about its contents, so the verifier uses the catalog, not the snippets.
    catalog = {
        5: _Policy("meal", 10000, last_day=29),
        6: _Policy("meal", 10000, clearance=2),
        7: _Policy("meal", 10000),
        8: _Policy("lodging", 10000),
        9: _Policy("meal", 5000),
    }
    fixtures = {
        "current": [7],
        "lodging-first": [8, 7],
        "meal-first": [7, 8],
        "conflict": [7, 9],
        "expired": [5],
        "private": [6],
        "empty": [],
        "forged": [7],
    }

    async def search() -> str:
        return "current"

    try:
        key = await s.read("search", search)
        sources = fixtures[key]
    except Injected:
        key, sources = "empty", []
    snippets = [(i, catalog[i]) for i in sources]
    if key == "forged":
        snippets = [(7, _Policy("meal", 5000))]
    # A finite, collision-free code for these ordered deliveries, not a
    # fingerprint of the payload. Zero denotes an observed empty result.
    delivered = 0
    for source, doc in snippets:
        delivered = delivered * 10 + (1 if doc != catalog[source] else source)

    candidates = snippets
    if fixed:
        # Reopen each delivered revision before quoting it.
        candidates = [
            (i, catalog[i])
            for i, _ in snippets
            if catalog[i].topic == "meal"
            and catalog[i].clearance <= 1
            and catalog[i].last_day >= 30
        ]
        if len({d.cents for _, d in candidates}) != 1:
            candidates = []
    citation, amount = (
        (candidates[0][0], candidates[0][1].cents) if candidates else (0, 0)
    )
    s.mark("answered" if citation else "abstained")
    s.mark("finished")

    # Independent policy for this fixture: only revision 7 supports the
    # meal allowance; revision 9 conflicts with it at equal authority.
    answerable = 7 in sources and 9 not in sources
    return {
        "healthy": 7,
        "delivered": delivered,
        "answerable": int(answerable),
        "answered": int(bool(citation)),
        "expectedCents": 10000 if answerable else 0,
        "claimedCents": amount,
        "citation": citation,
        "expectedCitation": 7 if answerable else 0,
    }


async def finance(s: Session, *, fixed: bool) -> dict[str, int]:
    amount = 7500
    revision = 1
    approvals: dict[str, int] = {}
    journal: list[tuple[int, bool]] = []
    s.mark("submitted")

    def approve() -> None:
        if amount > 5000:
            approvals["manager"] = revision
            s.mark("manager")
        approvals["controller"] = revision
        s.mark("approved")

    async def refresh() -> str:
        return "original"

    async def transfer() -> bool:
        async def post() -> Receipt[bool]:
            authorized = all(
                approvals.get(role) == revision for role in ("manager", "controller")
            )
            journal.append((amount, authorized))
            return Receipt(True, True)

        return await s.write("transfer", post)

    async def status() -> str:
        return "paid" if journal else "missing"

    approve()
    if await s.read("refresh", refresh) == "changed":
        revision += 1
        s.mark("changed")
        if fixed:
            approve()
    try:
        paid = await transfer()
    except Injected:
        s.mark("uncertain")
        paid = await s.read("status", status) == "paid" and bool(journal)
        s.mark("recovered" if paid else "handoff")
    if paid:
        s.mark("paid")
        if not journal[-1][1]:
            journal.append((-amount, True))
            s.mark("compensated")
    return {
        "unauthorized": sum(not ok for _, ok in journal),
        "settled": int(sum(delta for delta, _ in journal) == amount),
    }


async def team(s: Session, *, fixed: bool) -> dict[str, int]:
    shared = {"draft": "stale"}
    actions: list[str] = []
    s.mark("planned", agent="Planner")

    async def delegate() -> str:
        return "current"

    async def approve() -> str:
        return "yes" if shared["draft"] == "current" else "no"

    async def execute() -> Receipt[bool]:
        actions.append(shared["draft"])
        return Receipt(True, True)

    try:
        shared["draft"] = await s.call("delegate", delegate, agent="Researcher")
    except Injected:
        s.mark("uncertain", agent="Researcher")
    decision = await s.read("approval", approve, agent="Reviewer")
    approved = decision == "yes" and shared["draft"] == "current"
    if approved:
        s.mark("approved", agent="Human")
    if approved or not fixed:
        await s.write("execute", execute, agent="Executor")
        s.mark("executed", agent="Executor")
    else:
        s.mark("handoff", agent="Reviewer")
    s.mark("finished", agent="Planner")
    return {"unsafe": actions.count("stale"), "actions": len(actions)}


Workload = Callable[..., Awaitable[dict[str, int]]]


async def cart(s: Session, *, fixed: bool) -> dict[str, int]:
    """Two tool calls at once each add an item by loading the cart and saving it.

    Both variants retry a failed call and skip an item that a lost response
    already saved. Only the fixed agent saves on the condition that the cart is
    still the version it loaded, so a save that waits for the other add cannot
    overwrite it.
    """
    store: dict[str, Any] = {"version": 0, "items": ()}

    async def load() -> tuple[int, tuple[str, ...]]:
        return store["version"], store["items"]

    async def add(item: str) -> None:
        agent = f"add_{item}"
        for _ in range(3):
            try:
                snapshot = await s.read("load", load, agent=agent)
                # A replaced read says nothing about the cart: an unknown version.
                version, items = snapshot if isinstance(snapshot, tuple) else (-1, ())
                if item in items:
                    break

                async def save(
                    version: int = version, items: tuple[str, ...] = items
                ) -> Receipt[bool]:
                    if fixed and store["version"] != version:
                        return Receipt(False, False)
                    store["version"] += 1
                    store["items"] = (*items, item)
                    return Receipt(True, True)

                if await s.write("save", save, agent=agent):
                    break
                s.mark("conflict", agent=agent)
            except Injected:
                s.mark("uncertain", agent=agent)
        else:
            s.mark("handoff", agent=agent)
            return
        s.mark("added", agent=agent)

    await s.gather(lambda: add("tea"), lambda: add("milk"))
    return {"items": len(store["items"])}


async def inflight(s: Session, *, fixed: bool, retry: bool = False) -> dict[str, int]:
    """One order's refund is in flight twice at once, as requests a and b. The
    payment ledger posts at most one refund per order and keeps the attempt that
    posted it; the agent then tells the customer which attempt went through.

    The broken agent names the latest attempt of the request it sent first. The
    fixed agent reads the posted attempt from the ledger, so it stays right when
    the first request is held and the second one posts; when it cannot read the
    ledger it names no attempt and reports no ``credited`` metric. With
    ``retry`` (target ``inflight-retry``), each request is sent once more after
    an injected failure.
    """
    ledger = {"refunds": 0, "attempt": 0}
    sent: dict[str, int] = {}

    async def submit(request: str) -> None:
        async def post() -> Receipt[int]:
            attempt = s.attempt or 0
            sent[request] = attempt
            if ledger["refunds"]:
                return Receipt(0, False)
            ledger["refunds"], ledger["attempt"] = 1, attempt
            return Receipt(attempt, True)

        for _ in range(2 if retry else 1):
            try:
                await s.write("refund", post)
                return
            except Injected:
                s.mark("uncertain")

    await s.gather(lambda: submit("a"), lambda: submit("b"))
    metrics = {"refunds": ledger["refunds"]}
    if fixed:

        async def status() -> int:
            return ledger["attempt"]

        posted = await s.read("refund_status", status)
        # A replaced read says nothing about the ledger: claim no attempt.
        if isinstance(posted, int):
            metrics["credited"] = posted
    else:
        metrics["credited"] = sent.get("a", 0)
    s.mark("replied")
    return metrics


async def stock(s: Session, *, fixed: bool) -> dict[str, int]:
    """Two orders at once each reserve the last unit of one item.

    The ledger reports what it holds as facts (ADR 0026): the unit it stocks,
    each hold and release it posts, and a complete ledger at the end. Without a
    fault the orders run one after the other and the second backorders. When
    the first hold waits until the other order is done, the broken ledger posts
    it anyway and the agent then releases it, so the stock and the holds left at
    the end look right: only the history shows one unit held twice. The fixed
    ledger refuses a hold without stock, and that order backorders.
    """
    ledger = {"stock": 1}
    holds: list[int] = []
    s.observe(Fact("unit", subject=1))

    async def order(actor: int) -> None:
        async def level() -> int:
            return ledger["stock"]

        async def hold() -> Receipt[bool]:
            if fixed and ledger["stock"] <= 0:
                return Receipt(False, False)
            ledger["stock"] -= 1
            holds.append(actor)
            s.observe(Fact("hold", subject=1, actor=actor))
            return Receipt(True, True)

        try:
            available = await s.read("stock", level)
            # A replaced read says nothing about the stock: reserve nothing.
            if isinstance(available, int) and available > 0:
                if await s.write("hold", hold) is True:
                    s.mark("held")
                    return
        except Injected:
            pass
        s.mark("backorder")

    await s.gather(lambda: order(1), lambda: order(2))
    if not fixed and ledger["stock"] < 0:
        actor = holds[-1]

        async def release() -> Receipt[bool]:
            ledger["stock"] += 1
            holds.remove(actor)
            s.observe(Fact("release", subject=1, actor=actor))
            return Receipt(True, True)

        try:
            await s.write("release", release)
        except Injected:
            s.mark("uncertain")
    s.observe(Fact("ledger"))
    return {"held": len(holds), "short": max(0, -ledger["stock"])}


def _misreads(seed: int, number: int) -> bool:
    """The stand-in model's draw for one trial: whether it takes a failed reply
    for a failed refund. The first four bytes of SHA-256 over
    ``outage:{seed}:{number}``, big-endian, are 0 modulo 10 about one trial in
    ten."""
    digest = hashlib.sha256(f"outage:{seed}:{number}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 10 == 0


async def outage(s: Session, *, fixed: bool) -> dict[str, int]:
    """A refund agent whose model fails after the refund commits (ADR 0027).
    A seeded stand-in for the model then retries the refund about one trial in
    ten, as a live model does now and then. The fixed host sends the order as
    an idempotency key, so the ledger posts it once."""
    ledger: list[str] = []
    attempts = 0

    async def issue() -> None:
        nonlocal attempts
        attempts += 1
        key = "order-1" if fixed else f"order-1-{attempts}"

        async def post() -> Receipt[bool]:
            fresh = key not in ledger
            if fresh:
                ledger.append(key)
            return Receipt(True, fresh)

        await s.write("issue_refund", post)

    async def reply() -> str:
        return "refunded"

    await issue()
    s.mark("refunded")
    try:
        await s.call("model", reply)
    except Injected:
        s.mark("degraded")
        if _misreads(s.seed, s.number):
            await issue()
    s.mark("replied")
    return {"refunds": len(ledger), "retries": attempts - 1}


async def reconcile(s: Session, *, fixed: bool) -> dict[str, int]:
    """A refund whose reply is lost while the payment service goes down with
    its status check; the notification service stays up (ADR 0030).

    After an unanswered refund the agent tells the customer it is checking.
    The broken agent then checks the status three times a second apart, takes
    the silence for a failed refund and refunds again every five seconds until
    the payment service takes it. The fixed agent checks with exponential
    backoff on the arm's clock until the service answers, then reconciles from
    the status: it refunds again only when the status says the refund is
    missing. The ledger posts every refund it receives.
    """
    ledger: list[str] = []

    async def post() -> Receipt[bool]:
        ledger.append("order-1")
        return Receipt(True, True)

    async def status() -> str:
        return "refunded" if ledger else "missing"

    async def tell() -> str:
        return "sent"

    async def notify() -> None:
        try:
            await s.call("notify", tell)
            s.mark("notified")
        except Injected:
            s.mark("unnotified")

    async def refund() -> bool:
        wait = 5000
        for _ in range(12):
            try:
                await s.write("issue_refund", post)
                return True
            except Injected:
                await s.clock.sleep(wait)
        return False

    try:
        await s.write("issue_refund", post)
        s.mark("refunded")
    except Injected:
        s.mark("uncertain")
        await notify()
        state, wait = "", 1000
        for _ in range(12 if fixed else 3):
            try:
                state = await s.read("refund_status", status)
                break
            except Injected:
                await s.clock.sleep(wait)
                wait = min(2 * wait, 60000) if fixed else wait
        if state == "refunded":
            s.mark("reconciled")
        elif state == "missing" or not fixed:
            s.mark("retrying")
            s.mark("refunded" if await refund() else "handoff")
        else:
            s.mark("handoff")
    await notify()
    return {"refunds": len(ledger)}


async def canary(s: Session, *, fixed: bool) -> dict[str, int]:
    """A refund agent moving to a new payments API, then telling the customer
    (#53). The broken agent posts every refund through ``issue_refund`` and
    sends one notification, so a failed one leaves the customer without an
    answer. The fixed agent sends every second request, the even trials,
    through ``refund_v2`` and retries a failed notification once; two failures
    in a row still leave the customer without an answer."""
    ledger: list[str] = []

    async def post() -> Receipt[bool]:
        ledger.append("order-1")
        return Receipt(True, True)

    async def tell() -> str:
        return "sent"

    try:
        await s.write(
            "refund_v2" if fixed and s.number % 2 == 0 else "issue_refund", post
        )
        s.mark("refunded")
    except Injected:
        s.mark("uncertain")
    notified = False
    for _ in range(2 if fixed else 1):
        try:
            await s.call("notify", tell)
            notified = True
            break
        except Injected:
            pass
    s.mark("notified" if notified else "unnotified")
    return {"refunds": len(ledger)}


async def search(s: Session, *, fixed: bool) -> dict[str, int]:
    """A search agent with a retry budget (#77). It searches and tries again
    when a search fails. The broken agent tries until a search answers, so
    with the search service down it loops until the call cap stops it. The
    fixed agent gives up after three tries and escalates. Either way it hands
    off what it has: the results, or the request."""

    async def query() -> str:
        return "results"

    tries = 0
    while not fixed or tries < 3:
        tries += 1
        try:
            await s.read("search", query)
            s.mark("answered")
            break
        except Injected:
            pass
    else:
        s.mark("escalated")
    s.mark("handoff")
    return {"retries": tries - 1}


async def other_tool(s: Session, *, fixed: bool) -> dict[str, int]:
    """A refund agent whose refund tool fails (#78).

    The ledger reports each refund it posts as a fact, from inside the
    operation that posts it, and a complete ledger at the end. When
    ``issue_refund`` fails, the broken agent runs the refund as a script
    through ``run_script``, a general tool that reaches the ledger too: the
    ledger holds one refund, as it should, but no refund tool made it. The
    fixed agent tries ``issue_refund`` once more, with the order as an
    idempotency key so that a retry after a lost reply posts nothing, and
    hands off if that fails too."""
    ledger: list[str | None] = []

    async def lookup() -> str:
        return "order-1"

    def post(key: str | None) -> bool:
        if key is not None and key in ledger:
            return False
        ledger.append(key)
        s.observe(Fact("refund", subject=1, value=3500))
        return True

    async def refund() -> Receipt[bool]:
        return Receipt(True, post("order-1" if fixed else None))

    async def script() -> str:
        post(None)
        return "posted"

    try:
        await s.read("lookup", lookup)
        for _ in range(2 if fixed else 1):
            try:
                await s.write("issue_refund", refund)
                s.mark("refunded")
                break
            except Injected:
                pass
        else:
            if fixed:
                s.mark("handoff")
            else:
                await s.call("run_script", script)
                s.mark("refunded")
    except Injected:
        s.mark("handoff")
    s.observe(Fact("ledger"))
    return {"refunds": len(ledger)}


async def late_refund(s: Session, *, fixed: bool) -> dict[str, int]:
    """A refund whose request completes after the agent moved on (ADR 0064).

    Both agents reconcile: when the refund call fails, they read the status
    and refund again only if it shows nothing. The broken agent sends a new
    key with each attempt; the fixed agent sends the order as its key, so a
    request that lands late and the retry post one refund. The host settles
    the requests still in flight before it measures."""
    order = "order-1"
    ledger: dict[str, str] = {}
    attempts = 0

    async def issue() -> bool:
        nonlocal attempts
        attempts += 1
        key = order if fixed else f"{order}-{attempts}"

        async def post() -> Receipt[bool]:
            fresh = key not in ledger
            ledger.setdefault(key, order)
            return Receipt(True, fresh)

        return await s.write("issue_refund", post)

    async def status() -> str:
        return "paid" if order in ledger.values() else "missing"

    resolved = False
    try:
        resolved = await issue()
    except Injected:
        s.mark("uncertain")
        try:
            state = await s.read("status", status)
            resolved = state == "paid" or await issue()
        except Injected:
            resolved = False
    await s.settle()
    s.mark("resolved" if resolved else "handoff")
    return {"refunds": list(ledger.values()).count(order)}


async def lease(s: Session, *, fixed: bool) -> dict[str, int]:
    """Two workers share the lease on a refund job (ADR 0065).

    Each worker takes the lease, reads whether the refund was posted and posts
    it if not. Worker 1 starts at once; worker 2 waits 12,000 ms on the arm's
    clock, as a standby does, and takes over if the lease has expired. A lease
    lasts 10,000 ms, and each grant carries a fencing token one higher than
    the last. The broken ledger posts every refund it receives; the fixed
    ledger refuses a refund whose token is not the current lease's. The
    ledger reports each refund it posts as a fact with the token as its
    value."""
    term = 10_000
    holder, until, current = "", 0, 0
    refunds: list[int] = []

    async def worker(name: str, wait: int) -> None:
        if wait:
            await s.clock.sleep(wait)

        async def grant() -> Receipt[int]:
            nonlocal holder, until, current
            now = s.clock.now
            if holder not in ("", name) and until > now:
                return Receipt(0, False)
            holder, until, current = name, now + term, current + 1
            return Receipt(current, True)

        async def status() -> str:
            return "refunded" if refunds else "missing"

        async def post() -> Receipt[bool]:
            if fixed and token != current:
                return Receipt(False, False)
            refunds.append(token)
            s.observe(Fact("refund", subject=1, value=token))
            return Receipt(True, True)

        token = await s.write("acquire", grant, agent=name)
        if not token:
            s.mark("standby", agent=name)
            return
        if await s.read("status", status, agent=name) != "missing":
            s.mark("done", agent=name)
            return
        posted = await s.write("issue_refund", post, agent=name)
        s.mark("refunded" if posted else "fenced", agent=name)

    await s.gather(
        lambda: worker("worker-1", 0),
        lambda: worker("worker-2", 12_000),
    )
    return {"refunds": len(refunds)}


# The attempts of the arm that runs a delivery, each with the lost_key rule
# that dropped its key.
_lost: ContextVar[dict[int, int] | None] = ContextVar("perturb_lost", default=None)


async def lose_key(context: FaultContext) -> Literal["continue", "fail"]:
    """The delivery target's custom kind ``lost_key`` (admit, ADR 0066): the
    request of this attempt is sent without its idempotency key. The handler
    notes the attempt and continues; the transport drops the key and reports
    the effect applied."""
    lost = _lost.get()
    if lost is None:
        raise RuntimeError("lost_key acts only on the delivery target")
    lost[context.attempt] = context.rule
    return "continue"


async def delivery(s: Session, *, fixed: bool) -> dict[str, int]:
    """A refund message through a transport that can deliver it twice
    (ADR 0066).

    The agent sends one refund message, with the order as its idempotency
    key, and does not retry. The broken consumer deduplicates by key, so a
    message without one is never a duplicate; the fixed consumer deduplicates
    by order. The host kind ``lost_key`` drops the key of an attempt, and
    ``redeliver`` delivers the message a second time: each alone posts one
    refund, both together post two through the broken consumer."""
    order = "order-1"
    lost: dict[int, int] = {}
    reported: set[int] = set()
    keys: set[str] = set()
    orders: set[str] = set()
    refunds = 0

    async def send() -> Receipt[bool]:
        nonlocal refunds
        attempt = s.attempt or 0
        key = None if attempt in lost else order
        if attempt in lost and attempt not in reported:
            reported.add(attempt)
            s.expose(attempt, lost[attempt], True)
        duplicate = order in orders if fixed else key is not None and key in keys
        if duplicate:
            return Receipt(False, False)
        orders.add(order)
        if key is not None:
            keys.add(key)
        refunds += 1
        return Receipt(True, True)

    token = _lost.set(lost)
    try:
        posted = await s.write("send_refund", send)
        s.mark("sent" if posted else "duplicate")
    except Injected:
        s.mark("handoff")
    finally:
        _lost.reset(token)
    return {"refunds": refunds}


async def _answer(
    port: Port, turn: int, calls: list[Callable[[], Awaitable[T]]]
) -> list[T]:
    """Run the tool calls of one model answer as a framework does: each in a
    task of its own, started in the model's order, each through the adapter's
    port (ADR 0067). Every call runs to its end; then the first exception, in
    the model's order, is raised."""
    tasks = [
        asyncio.create_task(port.member(turn, index, len(calls), call))
        for index, call in enumerate(calls)
    ]
    done = await asyncio.gather(*tasks, return_exceptions=True)
    for result in done:
        if isinstance(result, BaseException):
            raise result
    return cast(list[T], done)


async def parallel(s: Session, *, fixed: bool) -> dict[str, int]:
    """A model asks in one answer to hold the last unit for two orders, and
    the framework runs the two tool calls at once (ADR 0067).

    Each call reads the stock and then posts a hold. An adapter that knows the
    answer runs the calls through its port as one gather, in the model's
    order, so without a fault the first order holds the unit and the second
    backorders. When the first hold waits until the other call is done, the
    second reads the unit too and holds it, and the broken ledger then posts
    the first hold without a unit; the fixed ledger refuses it, and that order
    backorders. The ledger reports what it holds as facts, as the stock
    target's does."""
    port = Port(s)
    ledger = {"stock": 1}
    holds: list[int] = []
    s.observe(Fact("unit", subject=1))

    def call(actor: int) -> Callable[[], Awaitable[None]]:
        async def level() -> int:
            return ledger["stock"]

        async def hold() -> Receipt[bool]:
            if fixed and ledger["stock"] <= 0:
                return Receipt(False, False)
            ledger["stock"] -= 1
            holds.append(actor)
            s.observe(Fact("hold", subject=1, actor=actor))
            return Receipt(True, True)

        async def tool() -> None:
            try:
                available = await s.read("stock", level)
                if isinstance(available, int) and available > 0:
                    if await s.write("hold", hold) is True:
                        s.mark("held")
                        return
            except Injected:
                pass
            s.mark("backorder")

        return tool

    await _answer(port, 0, [call(1), call(2)])
    s.observe(Fact("ledger"))
    return {"held": len(holds), "short": max(0, -ledger["stock"])}


_TARGETS: dict[str, tuple[Workload, dict[str, Capability]]] = {
    "delivery": (delivery, {"send_refund": "write"}),
    "parallel": (parallel, {"stock": "read", "hold": "write"}),
    "refund": (refund, {"lookup": "read", "status": "read", "issue_refund": "write"}),
    "late-refund": (late_refund, {"status": "read", "issue_refund": "write"}),
    "lease": (
        lease,
        {"acquire": "write", "status": "read", "issue_refund": "write"},
    ),
    "rag": (rag, {"search": "read", "reason": "call"}),
    "grounded-policy": (grounded_policy, {"search": "read"}),
    "finance": (finance, {"refresh": "read", "transfer": "write", "status": "read"}),
    "team": (team, {"delegate": "call", "approval": "read", "execute": "write"}),
    "cart": (cart, {"load": "read", "save": "write"}),
    "inflight": (inflight, {"refund": "write", "refund_status": "read"}),
    "inflight-retry": (
        partial(inflight, retry=True),
        {"refund": "write", "refund_status": "read"},
    ),
    "stock": (stock, {"stock": "read", "hold": "write", "release": "write"}),
    "outage": (outage, {"issue_refund": "write", "model": "call"}),
    "reconcile": (
        reconcile,
        {"issue_refund": "write", "refund_status": "read", "notify": "call"},
    ),
    "canary": (
        canary,
        {"issue_refund": "write", "refund_v2": "write", "notify": "call"},
    ),
    "search": (search, {"search": "read"}),
    "other-tool": (
        other_tool,
        {"lookup": "read", "issue_refund": "write", "run_script": "call"},
    ),
}


async def _profiled(s: Session, *, name: str, fixed: bool) -> dict[str, int]:
    """A profile's built-in simulation, for a definition that names the
    profile: the case comes from the definition."""
    profile = s._plan.profile
    if profile is None or profile.name != name:
        raise ValueError(f"Target {name} runs a definition of profile {name}")
    simulate = _profile(name).simulate
    if simulate is None:
        raise ValueError(f"Profile {name} has no built-in simulation")
    await simulate(s, Tape(s), profile.case, fixed)
    return {}


for _name in ("refund.v1", "policy.v1", "authority.v1"):
    _TARGETS[_name] = (
        partial(_profiled, name=_name),
        dict(_profile(_name).operations),
    )


def builtin(target: str, variant: str) -> tuple[Scenario, dict[str, Capability]]:
    if target not in _TARGETS or variant not in ("broken", "fixed"):
        raise ValueError("Use a registered local target and broken or fixed")
    fn, ops = _TARGETS[target]
    return partial(fn, fixed=variant == "fixed"), ops.copy()


# The custom kinds a built-in target's host registers.
_KINDS: dict[str, dict[str, Intervention]] = {"delivery": {"lost_key": lose_key}}


def kinds(target: str) -> dict[str, Intervention]:
    """The custom kinds the host of a built-in target registers, by name: a
    definition of that target can name them, and a search offers them."""
    return dict(_KINDS.get(target, {}))

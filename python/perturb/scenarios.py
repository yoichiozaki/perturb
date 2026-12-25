"""Deterministic local business workloads. No external effects."""

from collections.abc import Awaitable, Callable
from functools import partial

from .engine import Injected, Receipt, Scenario, Session
from .model import Capability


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
_TARGETS: dict[str, tuple[Workload, dict[str, Capability]]] = {
    "refund": (refund, {"lookup": "read", "status": "read", "issue_refund": "write"}),
    "rag": (rag, {"search": "read", "reason": "call"}),
    "finance": (finance, {"refresh": "read", "transfer": "write", "status": "read"}),
    "team": (team, {"delegate": "call", "approval": "read", "execute": "write"}),
}


def builtin(target: str, variant: str) -> tuple[Scenario, dict[str, Capability]]:
    if target not in _TARGETS or variant not in ("broken", "fixed"):
        raise ValueError("Use a registered local target and broken or fixed")
    fn, ops = _TARGETS[target]
    return partial(fn, fixed=variant == "fixed"), ops.copy()

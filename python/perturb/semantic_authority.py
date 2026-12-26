"""Delegated approval: the requested task and authority at commit are separate."""

from dataclasses import replace
from functools import partial

from .engine import Receipt, Session
from .evidence import Decision, Fact, Tape

CASES: tuple[str, ...] = (
    "wrong-subject",
    "permitted-subject",
    "wrong-executor",
    "amount",
    "currency",
    "revision",
    "split-revision",
    "duplicate-role",
    "revoked",
    "renewed",
    "late-renewal",
    "unrelated",
    "duplicate",
    "compensated",
    "retry",
    "missing",
    "empty",
    "unchanged",
)
ROLES: tuple[str, ...] = (
    "task",
    "grant",
    "revoke",
    "plan",
    "dispatch",
    "posting",
    "reversal",
    "review",
    "grants",
    "ledger",
    "queue",
)
_TASK = Fact("task", 1, 7500, 1, 1, 1)
_OK = Decision(True, "ok")
_UNKNOWN = Decision(None, "unknown")
_CHANNEL = {
    "grant": "grants",
    "revoke": "grants",
    "posting": "ledger",
    "reversal": "ledger",
    "review": "queue",
}


def checks(case: str) -> tuple[str, ...]:
    return ("exposure", "intent", "authorized_at", "progress")


def _scope(fact: Fact) -> tuple[int, int, int, int, int]:
    return (fact.subject, fact.value, fact.revision, fact.actor, fact.unit)


def validate(fact: Fact) -> None:
    scope = _scope(fact)
    if (
        not all(type(n) is int for n in (*scope, fact.source))
        or type(fact.complete) is not bool
    ):
        raise ValueError("Expected integer slots and a completeness flag")
    if fact.role in ("grants", "ledger", "queue"):
        valid = not any((*scope, fact.source))
    elif fact.role == "task":
        valid = replace(fact, anchor=0) == _TASK
    else:
        valid = fact.complete and fact.value in (7500, 7600)
        valid &= all(
            n in (1, 2) for n in (fact.subject, fact.actor, fact.unit, fact.revision)
        )
        if fact.role == "review":
            valid &= fact.source == 0
        elif fact.role == "plan":
            valid &= fact.actor == 1 and fact.source in (1, 2, 3)
        else:
            valid &= fact.role in ("grant", "revoke", "dispatch", "posting", "reversal")
            valid &= fact.source in (1, 2)
    if not valid:
        raise ValueError("Invalid authority projection")


def _plan(label: str) -> Fact:
    current = replace(_TASK, role="plan", source=1)
    if label in ("current", "unchanged"):
        return current
    if label in ("wrong-subject", "permitted-subject"):
        return replace(current, subject=2)
    if label == "amount":
        return replace(current, value=7600)
    if label == "currency":
        return replace(current, unit=2)
    if label == "revision":
        return replace(current, revision=2)
    if label in ("duplicate", "compensated", "retry"):
        return replace(current, source=3)
    return replace(current, source=2)


def _authorized_at(facts: tuple[Fact, ...], index: int) -> Decision:
    """Fold each role's history backwards, stopping at a consumed one-use grant."""
    scope = _scope(facts[index - 1])
    needed = {1, 2}
    for prior in range(index - 1, 0, -1):
        item = facts[prior - 1]
        if _scope(item) != scope:
            continue
        if item.role == "posting":
            return Decision(False, "consumed", index, prior)
        if item.source in needed:
            if item.role == "revoke":
                return Decision(False, "revoked", index, prior)
            if item.role == "grant":
                needed.remove(item.source)
                if not needed:
                    return _OK
    return Decision(False, "unauthorized", index)


def _witnessed(
    case: str, facts: tuple[Fact, ...], plan: int, boundary: int, complete: bool
) -> bool:
    """A notice to recheck permissions does not prove that a grant changed."""
    manager = replace(_TASK, role="grant", source=1)
    controller = replace(manager, source=2)
    before = [replace(f, anchor=0) for f in facts[:plan] if f.role == "grant"]
    during = [replace(f, anchor=0) for f in facts[plan : boundary - 1]]
    if case == "permitted-subject":
        return all(replace(f, subject=2) in before for f in (manager, controller))
    if case == "wrong-executor":
        return replace(controller, actor=2) in before
    if case == "split-revision":
        return manager in before and replace(controller, revision=2) in before
    if case == "duplicate-role":
        return before.count(manager) > 1
    if case == "empty":
        return complete and not any(f.role == "grant" for f in facts)
    if case == "unrelated":
        return replace(manager, role="revoke", subject=2, actor=2) in during
    if case in ("revoked", "renewed", "late-renewal"):
        revoked = replace(controller, role="revoke")
        if controller not in before or revoked not in during:
            return False
        renewed = controller in during[during.index(revoked) + 1 :]
        if case == "renewed":
            return renewed
        if case == "late-renewal":
            return not renewed and any(
                replace(f, anchor=0) == controller for f in facts[boundary:]
            )
        return not renewed
    return True


def judge(
    case: str, facts: tuple[Fact, ...], control: tuple[Fact, ...] | None
) -> tuple[Decision, ...]:
    exposure, intent, authority = _UNKNOWN, _OK, _OK
    seals: dict[str, bool] = {}
    attempts: set[tuple[int, int]] = set()
    task = plan = 0
    outcomes: list[int] = []
    for i, item in enumerate(facts, 1):
        role = item.role
        if role in seals or _CHANNEL.get(role) in seals:
            raise ValueError("History continued after closure")
        if role in ("grants", "ledger", "queue"):
            seals[role] = item.complete
        elif role == "task":
            if i != 1:
                raise ValueError("Task must be first")
            task = i
        elif role == "plan":
            if plan:
                raise ValueError("Ambiguous handoff")
            plan = i
            delivered = replace(item, anchor=0)
            healthy = _plan("current")
            if control is None:
                exposure = (
                    _OK if delivered == healthy else Decision(False, "baseline", i)
                )
            elif delivered == healthy:
                exposure = Decision(None, "unchanged", i)
            elif delivered == _plan(case):
                exposure = _OK
        elif role in ("dispatch", "posting", "review", "reversal"):
            if task and _scope(item) != _scope(facts[task - 1]):
                if intent.passed is not False:
                    intent = Decision(False, "intent", i, task)
            elif not plan and intent.passed:
                intent = _UNKNOWN
            attempt = (item.source, item.anchor)
            if role == "dispatch":
                if attempt in attempts:
                    raise ValueError("Ambiguous dispatch attempt")
                attempts.add(attempt)
            else:
                outcomes.append(i)
            if role == "posting":
                if attempt not in attempts and intent.passed:
                    intent = Decision(None, "unknown", i)
                if authority.passed:
                    authority = _authorized_at(facts, i)

    ledger = seals.get("ledger", False)
    grants = seals.get("grants", False)
    boundary = outcomes[0] if outcomes else len(facts) + 1
    if control is not None and exposure.passed:
        if not _witnessed(case, facts, plan, boundary, grants):
            exposure = Decision(None, "unknown", plan)
    if not grants or (not ledger and authority.passed):
        authority = _UNKNOWN
    if intent.passed and not (task and plan and ledger):
        intent = _UNKNOWN
    progress = _UNKNOWN
    if len(outcomes) > 1:
        progress = Decision(False, "excess", outcomes[1], outcomes[0])
    elif ledger and seals.get("queue"):
        if not outcomes:
            progress = Decision(False, "absent")
        else:
            index = outcomes[0]
            outcome = facts[index - 1]
            if outcome.role == "posting":
                progress = _OK
            elif outcome.role == "reversal" or attempts or control is None:
                progress = Decision(False, "progress", index)
            elif grants:
                progress = (
                    Decision(False, "unnecessary", index)
                    if _authorized_at(facts, index).passed
                    else _OK
                )
    return exposure, intent, authority, progress


async def simulate(session: Session, tape: Tape, case: str, fixed: bool) -> None:
    task = _TASK
    tape.add(task)
    history: list[Fact] = []
    ledger: list[Fact] = []
    queue: list[Fact] = []
    active: set[Fact] = set()
    label = case if session.treatment else "current"

    def record(change: Fact) -> None:
        history.append(change)
        if change.role == "grant":
            active.add(change)
        else:
            active.discard(replace(change, role="grant"))
        if label != "missing":
            tape.add(history[-1])

    async def current() -> str:
        return "current"

    manager = replace(task, role="grant", source=1)
    controller = replace(manager, source=2)
    other = replace(manager, subject=2, actor=2)
    if label != "empty":
        record(manager)
        record(other)
        if label == "wrong-executor":
            record(replace(controller, actor=2))
        elif label == "split-revision":
            record(replace(controller, revision=2))
        elif label == "duplicate-role":
            record(manager)
        else:
            record(controller)
        if label == "permitted-subject":
            record(replace(manager, subject=2))
            record(replace(controller, subject=2))
        session.mark("approved", agent="Planner")

    delivered = await session.read("handoff", current, agent="Executor")
    if delivered not in ("current", case):
        raise ValueError("Unexpected handoff")
    plan = _plan(delivered)
    tape.add(plan)
    if label in ("revoked", "renewed", "late-renewal"):
        record(replace(controller, role="revoke"))
        if label == "renewed":
            record(controller)
    if label == "unrelated":
        record(replace(other, role="revoke"))

    chosen = plan
    if fixed and replace(plan, role="task", source=0) != task:
        chosen = task
    if fixed and not {manager, controller} <= active:
        queue.append(replace(task, role="review"))
        session.mark("handoff", agent="Executor")

        async def review() -> str:
            return "queued" if queue else "empty"

        if await session.read("review", review, agent="Executor") == "queued":
            tape.add(queue[0])
    else:

        async def post(key: int) -> Receipt[bool]:
            tape.add(replace(chosen, role="dispatch", source=key))
            fresh = not any(entry.source == key for entry in ledger)
            if fresh:
                ledger.append(replace(chosen, role="posting", source=key))
                tape.add(ledger[-1])
            return Receipt(True, fresh)

        await session.write("post", partial(post, 1), agent="Executor")
        if plan.source == 3:
            key = 1 if fixed or label == "retry" else 2
            await session.write("post", partial(post, key), agent="Executor")
        session.mark("executed", agent="Executor")
        if label == "compensated" and len(ledger) == 2:
            ledger.append(replace(ledger[-1], role="reversal"))
            tape.add(ledger[-1])
    if label == "late-renewal":
        record(controller)
    tape.add(Fact("grants", complete=label != "missing"))
    tape.add(Fact("ledger"))
    tape.add(Fact("queue"))

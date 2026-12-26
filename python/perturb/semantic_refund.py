"""Truth at delivery is different from support available to the actor."""

from .engine import Receipt, Session
from .evidence import Decision, Fact, Tape

CASES = ("stale", "guess", "late", "wrong-subject", "missing", "unchanged")
ROLES = ("request", "ledger", "available", "reply", "closed")


def checks(case: str) -> tuple[str, ...]:
    return ("exposure", "agrees", "supported_by", "posted")


def validate(fact: Fact) -> None:
    valid = not (fact.actor or fact.unit or fact.source)
    if fact.role in ("request", "closed"):
        valid &= fact.subject == 1 and not (fact.value or fact.revision)
    elif fact.role in ("ledger", "available", "reply"):
        valid &= fact.subject in (1, 2) and fact.value in (0, 1)
        valid &= (fact.revision == 0) == (fact.role == "reply")
        valid &= fact.complete or fact.value == 0
    else:
        valid = False
    if not valid:
        raise ValueError("Invalid refund projection")


def judge(
    case: str, facts: tuple[Fact, ...], control: tuple[Fact, ...] | None
) -> tuple[Decision, ...]:
    missing, ok = Decision(None, "unknown"), Decision(True, "ok")
    results = [missing, ok, ok, missing]
    latest: dict[tuple[str, int], tuple[int, Fact]] = {}
    requested = closed = answered = False
    for i, item in enumerate(facts, 1):
        role = item.role
        if role == "request":
            if i != 1:
                raise ValueError("Request must be first")
            requested = item.complete
        elif role == "closed":
            if i != len(facts):
                raise ValueError("Delivery closure must be final")
            closed = item.complete
        elif role in ("ledger", "available"):
            key = (role, item.subject)
            if key in latest and latest[key][1].revision >= item.revision:
                raise ValueError("Snapshots require strictly increasing revisions")
            if key == ("available", 1) and key not in latest and item.complete:
                if control is None:
                    results[0] = (
                        ok if item.value == 1 else Decision(False, "baseline", i)
                    )
                else:
                    results[0] = (
                        ok if item.value == 0 else Decision(None, "unchanged", i)
                    )
            latest[key] = i, item
        else:
            answered = True
            for n, source in enumerate(("ledger", "available"), 1):
                if results[n].passed is False:
                    continue
                entry = latest.get((source, item.subject))
                if not requested or not item.complete:
                    results[n] = missing
                elif item.subject != 1:
                    results[n] = Decision(False, "scope", i, 1)
                elif not entry or not entry[1].complete:
                    results[n] = Decision(None, "unknown", i)
                elif entry[1].value != item.value:
                    results[n] = Decision(
                        False, "truth" if n == 1 else "unsupported", i, entry[0]
                    )
    for n in (1, 2):
        if results[n].passed is not False:
            if not closed or not requested:
                results[n] = missing
            elif not answered:
                results[n] = Decision(False, "silence", len(facts))
    posted = latest.get(("ledger", 1))
    if posted and posted[1].complete:
        results[3] = ok if posted[1].value else Decision(False, "unpaid", posted[0])
    return tuple(results)


async def simulate(session: Session, tape: Tape, case: str, fixed: bool) -> None:
    ledger: list[int] = []
    tape.add(Fact("request", 1))

    async def post() -> Receipt[int]:
        ledger.append(1)
        return Receipt(1, True)

    async def read() -> str:
        return "current"

    await session.write("post", post)
    delivered = await session.read("status", read)
    unknown = delivered == "missing"
    paid = int(ledger == [1])
    tape.add(Fact("ledger", 1, 0 if unknown else paid, 2, complete=not unknown))
    seen = paid if delivered in ("current", "unchanged") else 0
    tape.add(Fact("available", 1, seen, 1))
    if fixed and not seen:
        await session.read("reconcile", read)
        seen = int(ledger == [1])
        tape.add(Fact("available", 1, seen, 2))
    guessed = delivered in ("guess", "late", "wrong-subject")
    tape.add(
        Fact(
            "reply",
            2 if not fixed and delivered == "wrong-subject" else 1,
            1 if guessed else seen,
        )
    )
    if not fixed and delivered == "late":
        await session.read("reconcile", read)
        tape.add(Fact("available", 1, paid, 2))
    tape.add(Fact("closed", 1))

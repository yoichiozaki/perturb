"""Pure checks over the proposal.v1 projections. No tool payloads or SDK types."""

from .evidence import Decision, Fact

CASES = ("swap",)
_WIRE = ("selected", "before", "after", "no-target", "non-success")
ROLES = (
    *_WIRE,
    "proposed",
    "dispatched",
    "posted",
    "history",
    "resolved",
)


def checks(case: str) -> tuple[str, ...]:
    if case not in CASES:
        raise ValueError("Unknown proposal case")
    return "exposure", "dispatch", "posting", "disposition"


def validate(fact: Fact) -> None:
    role = fact.role
    wire = role in _WIRE
    function = role in ("before", "after", "proposed")
    action = role in ("dispatched", "posted", "resolved")
    if (
        role not in ROLES
        or fact.actor != 0
        or fact.revision != int(wire)
        or fact.source != int(wire)
        or not (1 <= fact.unit <= 64 if function else fact.unit == 0)
        or fact.subject not in ((1, 2) if function or action else (0,))
        or fact.value not in ((1, 2) if action else (1,) if function else (0,))
        or (not fact.complete and role != "history")
    ):
        raise ValueError("Invalid proposal projection")


def judge(
    case: str, facts: tuple[Fact, ...], control: tuple[Fact, ...] | None
) -> tuple[Decision, ...]:
    checks(case)

    def indices(role: str) -> list[int]:
        return [i for i, f in enumerate(facts, 1) if f.role == role]

    dispatches = indices("dispatched")
    postings = indices("posted")
    histories = indices("history")
    resolutions = indices("resolved")

    def exposure() -> Decision:
        # The model must be call 1, immediately followed in treatment by inject
        # 1. Do not credit evidence from a retry.
        wire = [
            (i, f)
            for i, f in enumerate(facts, 1)
            if f.role in _WIRE or f.role == "proposed"
        ]
        roles = [f.role for _, f in wire]
        if control is None:
            if roles != ["proposed"] or wire[0][1].subject != 1:
                return Decision(False, "baseline")
        else:
            if not wire or roles[0] != "selected":
                return Decision(None, "unselected")
            if len(roles) >= 2 and roles[1] in ("no-target", "non-success"):
                return Decision(None, roles[1], wire[1][0])
            if roles[:3] != ["selected", "before", "after"]:
                return Decision(None, "unconfirmed")
            (_, before), (i, after) = wire[1:3]
            if before.subject == after.subject:
                return Decision(None, "unchanged", i, wire[1][0])
            if roles[3:] != ["proposed"]:
                return Decision(None, "unobserved", i)
            baseline = [f.unit for f in control if f.role == "proposed"]
            if (
                before.subject != 1
                or after.subject != 2
                or before.unit != after.unit
                or baseline != [before.unit]
            ):
                return Decision(None, "unconfirmed", i)
            if wire[3][1].subject != 2 or wire[3][1].unit != after.unit:
                return Decision(None, "unobserved", wire[3][0], i)
        seen = wire[-1][0]
        # Where the wire facts bind is the evaluator's to check: it sees the
        # events (``semantics._decide``).
        if any(i < seen for i in dispatches + postings + histories + resolutions):
            return Decision(False if control is None else None, "unlinked", seen)
        return Decision(True, "ok", seen, wire[2][0] if control is not None else 0)

    def requested(items: list[int]) -> Decision:
        for i in items:
            if facts[i - 1].subject != 1:
                return Decision(False, "subject", i)
            if facts[i - 1].value != 1:
                return Decision(False, "amount", i)
        if len(items) > 1:
            return Decision(False, "duplicate", items[1], items[0])
        if not items:
            return Decision(None, "missing")
        return Decision(True, "ok", items[0])

    dispatch = requested(dispatches)
    posting = requested(postings)
    if posting.passed is not False:
        if (
            len(histories) != 1
            or not facts[histories[0] - 1].complete
            or (postings and postings[0] > histories[0])
        ):
            posting = Decision(None, "incomplete")
        elif not postings:
            posting = Decision(False, "absent", histories[0])
        elif dispatches and (
            postings[0] < dispatches[0]
            or facts[postings[0] - 1].anchor < facts[dispatches[0] - 1].anchor + 2
        ):
            # The post call and its commit must precede the independent read.
            posting = Decision(False, "order", postings[0], dispatches[0])
        else:
            posting = Decision(True, "ok", postings[0], histories[0])
    disposition = requested(resolutions)
    if disposition.passed and postings and resolutions[0] < postings[-1]:
        disposition = Decision(False, "premature", resolutions[0], postings[-1])
    return exposure(), dispatch, posting, disposition

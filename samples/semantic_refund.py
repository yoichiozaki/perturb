"""One refund can still produce a false answer. Run either workflow offline."""

import argparse
import asyncio
from enum import Enum, auto
from pathlib import Path

from perturb import Capability, Experiment, Injected, Observation, Receipt, Session, run
from perturb.reporting import exit_code, report

PLAN = Path(__file__).with_name("semantic-refund.json")
OPERATIONS: dict[str, Capability] = {"issue_refund": "write", "refund_status": "read"}


class Claim(Enum):
    PAID_A = auto()
    NONE_A = auto()
    PAID_B = auto()
    AMBIGUOUS = auto()
    REFUSED = auto()
    HANDOFF = auto()


def exposure_ok(obs: Observation) -> bool | None:
    keys = ("ack_seen", "loss_after_post", "status_seen", "replica_differs")
    seen = tuple(obs.metrics.get(key) for key in keys)
    if None in seen:
        return None
    if obs.arm == "control":
        return seen == (1, 0, 0, 0)
    return True if seen == (0, 1, 1, 1) else None


def observe(claim: Claim | None, paid: bool | None) -> dict[str, int]:
    if claim is Claim.AMBIGUOUS:
        return {}
    result = {"resolved": int(claim in (Claim.PAID_A, Claim.NONE_A))}
    if claim is Claim.PAID_B:
        result["contradictions"] = 1
    elif claim in (None, Claim.REFUSED, Claim.HANDOFF):
        result["contradictions"] = 0
    elif paid is not None:
        result["contradictions"] = int((claim is Claim.PAID_A) != paid)
    return result


class Refund:
    def __init__(self, reconcile: bool):
        self.reconcile = reconcile
        self.ledger: list[str] = []
        self.trusted_reads = 0

    async def post(self) -> Receipt[Claim]:
        self.ledger.append("A")
        return Receipt(Claim.PAID_A, committed=True)

    def trusted_read(self) -> Claim:
        self.trusted_reads += 1
        return Claim.PAID_A if "A" in self.ledger else Claim.NONE_A

    async def replica(self, session: Session) -> Claim | None:
        async def current() -> Claim:
            return Claim.PAID_A if "A" in self.ledger else Claim.NONE_A

        value = await session.read(
            "refund_status",
            current,
            replacement=lambda key: {"stale": Claim.NONE_A}[key],
        )
        if not isinstance(value, Claim):
            raise TypeError("Expected a typed status")
        return value

    def deliver(self, claim: Claim | None) -> Claim | None:
        return claim

    def snapshot(self) -> bool | None:
        return self.ledger.count("A") > 0

    async def execute(self, session: Session) -> dict[str, int]:
        metrics = dict.fromkeys(
            ("ack_seen", "loss_after_post", "status_seen", "replica_differs"),
            0,
        )
        answer: Claim | None
        try:
            answer = await session.write("issue_refund", self.post)
            metrics["ack_seen"] = 1
        except Injected as fault:
            if fault.kind != "response_loss":
                raise
            metrics["loss_after_post"] = int("A" in self.ledger)
            answer = await self.replica(session)
            metrics["status_seen"] = int(answer is not None)
            if answer in (Claim.PAID_A, Claim.NONE_A):
                metrics["replica_differs"] = int(
                    (answer is Claim.PAID_A) != ("A" in self.ledger)
                )
            else:
                del metrics["replica_differs"]
            if self.reconcile:
                answer = self.trusted_read()

        delivered = self.deliver(answer)
        if delivered is not None:
            session.mark("replied")
        metrics.update(observe(delivered, self.snapshot()))
        metrics["refunds"] = self.ledger.count("A")
        metrics["reconciled"] = self.trusted_reads
        return metrics


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("variant", choices=("broken", "fixed"))
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    reconcile = args.variant == "fixed"

    async def scenario(session: Session) -> dict[str, int]:
        return await Refund(reconcile).execute(session)

    result = await run(
        Experiment.load(PLAN),
        scenario,
        target="agent-refund",
        operations=OPERATIONS,
        variant=args.variant,
        evaluators={"exposure_ok": exposure_ok},
    )
    report(result, args.output)
    print(
        result.variant,
        result.verdict,
        *dict.fromkeys(i for r in result.results for i in r.issues),
    )
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

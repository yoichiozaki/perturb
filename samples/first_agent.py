"""Put your own agent under test: a lost refund acknowledgement must not cause a
second refund. Runs offline with only the perturb-agents package installed."""

import asyncio
from typing import Literal

from perturb import Check, Experiment, Fault, Injected, Receipt, Scenario, Session, run
from perturb.reporting import explain

PLAN = Experiment(
    "first-agent",
    "refund-agent",
    "A lost refund acknowledgement never causes a second refund.",
    (Fault("issue_refund", "response_loss", invocation=1),),
    (Check("max", "refunds", 1),),
    trials=5,
)
OPERATIONS: dict[str, Literal["read", "write", "call"]] = {
    "issue_refund": "write",
    "refund_status": "read",
}


def refund_agent(check_before_retry: bool) -> Scenario:
    async def scenario(session: Session) -> dict[str, int]:
        ledger: list[str] = []  # the system of record, created fresh for every arm

        async def issue_refund() -> Receipt[int]:
            ledger.append("order-1")
            return Receipt(len(ledger), committed=True)

        async def refund_status() -> str:
            return "refunded" if "order-1" in ledger else "none"

        for _ in range(2):  # retry once when the refund call fails
            try:
                await session.write("issue_refund", issue_refund)
                break
            except Injected:
                if (
                    check_before_retry
                    and await session.read("refund_status", refund_status) == "refunded"
                ):
                    break
        return {"refunds": len(ledger)}

    return scenario


async def main() -> None:
    for variant, fixed in (("broken", False), ("fixed", True)):
        result = await run(
            PLAN,
            refund_agent(fixed),
            target="refund-agent",
            operations=OPERATIONS,
            variant=variant,
        )
        print(variant, "passed" if result.passed else "failed")
        for row in result.results:
            if row.outcome != "Passed":
                print("  " + explain(row, result.design))


if __name__ == "__main__":
    asyncio.run(main())

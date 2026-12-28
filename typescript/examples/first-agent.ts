// Put your own agent under test: a lost refund acknowledgement must not cause a
// second refund. Runs offline with only the perturb-agents package installed.
import { Experiment, Injected, Receipt, run, type Scenario } from "perturb-agents";

const plan = Experiment.parse({
  apiVersion: "perturb.dev/v1",
  name: "first-agent",
  target: "refund-agent",
  hypothesis: "A lost refund acknowledgement never causes a second refund.",
  trials: 5,
  seed: 7,
  faults: [{ kind: "response_loss", operation: "issue_refund", invocation: 1 }],
  checks: [{ kind: "max", metric: "refunds", limit: 1 }],
});
const operations = { issue_refund: "write", refund_status: "read" } as const;

function refundAgent(checkBeforeRetry: boolean): Scenario {
  return async (session) => {
    const ledger: string[] = []; // the system of record, created fresh for every arm
    const issueRefund = async () => {
      ledger.push("order-1");
      return new Receipt(ledger.length, true);
    };
    const refundStatus = async () => (ledger.includes("order-1") ? "refunded" : "none");

    for (let attempt = 0; attempt < 2; attempt++) {
      // retry once when the refund call fails
      try {
        await session.write("issue_refund", issueRefund);
        break;
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
        if (checkBeforeRetry && (await session.read("refund_status", refundStatus)) === "refunded") {
          break;
        }
      }
    }
    return { refunds: ledger.length };
  };
}

for (const [variant, fixed] of [["broken", false], ["fixed", true]] as const) {
  const result = await run(plan, refundAgent(fixed), { target: "refund-agent", operations, variant });
  console.log(variant, result.passed ? "passed" : "failed");
  for (const row of result.results) {
    if (row.outcome !== "Passed") {
      console.log(`  trial ${row.trial} ${row.arm}: ${row.issues.join(", ")}, refunds=${row.metrics.get("refunds")}`);
    }
  }
}

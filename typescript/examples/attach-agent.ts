// Attach Perturb to the agent you already have: its factory, a fresh ledger for
// every run and two business rules. Runs offline with only perturb-agents.
import { attach } from "perturb-agents";
import { wireTools } from "perturb-agents/tools";

// The production code: tools over a ledger, and an agent that retries a refund.
function makeTools(ledger: string[]) {
  return {
    refund_status: {
      description: "Read whether an order was refunded.",
      execute: async (order: string) => (ledger.includes(order) ? "refunded" : "none"),
    },
    issue_refund: {
      description: "Refund an order.",
      execute: async (order: string) => {
        ledger.push(order);
        return "refunded";
      },
    },
  };
}

function createAgent(tools: ReturnType<typeof makeTools>, checkBeforeRetry: boolean) {
  return async (order: string) => {
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        if (attempt > 0 && checkBeforeRetry && (await tools.refund_status.execute(order)) === "refunded") break;
        await tools.issue_refund.execute(order);
        break;
      } catch {
        // The call failed: try once more.
      }
    }
    return "Your refund is on its way.";
  };
}

// Perturb: wire the tools, then state the rules over the ledger.
function refunds(checkBeforeRetry: boolean) {
  const harness = attach(
    (ledger: string[], wiring) => createAgent(wireTools(wiring, makeTools(ledger)), checkBeforeRetry),
    {
      environment: (): string[] => [],
      send: (agent, prompt) => agent(prompt),
      name: "refunds",
      reads: ["refund_status"],
      commits: { issue_refund: (ledger) => ledger.length },
    },
  );
  harness.invariant("An order is refunded at most once", (ledger) => ledger.length, { atMost: 1 });
  harness.goal("The order is refunded", (ledger) => ledger.length === 1);
  return harness;
}

for (const [variant, checkBeforeRetry] of [["broken", false], ["fixed", true]] as const) {
  const search = await refunds(checkBeforeRetry).explore("order-1", { variant });
  console.log(`${search.summary()}\n`);
}

/**
 * The shop that the harness and host suites attach to, with its clerk and the
 * variants of it, as python/tests/test_harness.py and HarnessTests.cs build
 * them, so that one definition, one summary and conformance/host.json fit all
 * three.
 */

import { Injected, Port, attach, type Harness, type HarnessOptions } from "../src/index.js";
import { wireTools } from "../src/tools.js";

export const CHARGED = "A customer is charged at most once";
export const ANSWER = "The request gets an answer";

/** A fresh system of record for every arm. */
export class Shop {
  static closed = 0;
  readonly charges: unknown[] = [];

  close(): void {
    Shop.closed += 1;
  }
}

export type Input = Readonly<Record<string, unknown>>;
export type Tools = Record<string, { readonly description: string; readonly execute: (input: Input) => Promise<unknown> }>;

export function toolbox(shop: Shop): Tools {
  return {
    lookup: { description: "Read an order.", execute: async () => "open" },
    charge: {
      description: "Charge an order.",
      execute: async ({ order }) => {
        shop.charges.push(order);
        return "charged";
      },
    },
    notify: { description: "Tell the customer.", execute: async () => "sent" },
  };
}

/**
 * An agent that calls its tools in order and, if it retries, tries a failed
 * charge once more: it cannot tell a lost reply from a failure.
 */
export class Clerk {
  constructor(
    private readonly tools: Tools,
    private readonly retries: boolean,
    private readonly think: (() => Promise<unknown>) | null = null,
  ) {}

  async run(_prompt: string): Promise<void> {
    await this.quietly("lookup", { order: "o-1" });
    for (let attempt = 0; attempt < (this.retries ? 2 : 1); attempt += 1) {
      try {
        await this.think?.();
        await this.call("charge", { order: "o-1", amount: 5 });
        break;
      } catch (error) {
        if (!(error instanceof Injected)) throw error;
      }
    }
    await this.quietly("notify", { text: "done" });
  }

  async call(name: string, input: Input): Promise<unknown> {
    const tool = this.tools[name];
    if (tool === undefined) throw new Error(`The clerk has no tool ${name}`);
    return tool.execute(input);
  }

  protected async quietly(name: string, input: Input): Promise<void> {
    try {
      await this.call(name, input);
    } catch (error) {
      if (!(error instanceof Injected)) throw error;
    }
  }
}

/** A clerk that handles no fault of a tool it only reads or tells with. */
export class Brittle extends Clerk {
  protected override async quietly(name: string, input: Input): Promise<void> {
    await this.call(name, input);
  }
}

/** A clerk whose framework hands its caller an AggregateError, not the signal itself. */
export class Grouped extends Clerk {
  protected override async quietly(name: string, input: Input): Promise<void> {
    await Promise.any([this.call(name, input)]);
  }
}

export class AgentCrashed extends Error {}

/** A clerk that turns the fault into its own exception. */
export class Crashing extends Clerk {
  protected override async quietly(name: string, input: Input): Promise<void> {
    try {
      await this.call(name, input);
    } catch (cause) {
      throw new AgentCrashed(`no ${name} for customer C-7`, { cause });
    }
  }
}

/** A clerk whose request handler throws, so the control fails. */
export class Raising extends Clerk {
  override async run(_prompt: string): Promise<void> {
    throw new Error("down");
  }
}

export interface ShopOptions extends Partial<HarnessOptions<Shop, Clerk>> {
  /** Whether the clerk retries a failed charge; true by default. */
  readonly retries?: boolean;
  /** Whether the clerk thinks before each charge, through a model seam with a fault kind of its own. */
  readonly seam?: boolean;
  readonly clerk?: typeof Clerk;
  /** Whether the harness states its goal; true by default. */
  readonly goal?: boolean;
}

export function shop({
  retries = true,
  seam = false,
  clerk = Clerk,
  goal = true,
  ...options
}: ShopOptions = {}): Harness<Shop, Clerk> {
  const harness = attach<Shop, Clerk>(
    (env, wiring) => {
      let think: (() => Promise<unknown>) | null = null;
      if (seam) {
        wiring.seam("model", { garble: async () => "fail" });
        if (wiring.faulted("model")) {
          const port = new Port(wiring.session);
          think = () => port.call("model", async () => "ok", { agent: wiring.agent, offers: ["garble"] });
        }
      }
      return new clerk(wireTools(wiring, toolbox(env)), retries, think);
    },
    {
      environment: () => new Shop(),
      send: (agent, prompt) => agent.run(prompt),
      name: "shop",
      reads: ["lookup"],
      commits: { charge: (env) => env.charges.length },
      ...options,
    },
  );
  harness.invariant(CHARGED, (env) => env.charges.length, { atMost: 1 });
  if (goal) harness.goal("The order is charged", (env) => env.charges.length >= 1);
  return harness;
}

/** The shop with the two cases that the host suites search. */
export function cased(options: ShopOptions = {}): Harness<Shop, Clerk> {
  const harness = shop(options);
  harness.case("charge", "Charge order o-1");
  harness.case("again", "Charge order o-1 again");
  return harness;
}

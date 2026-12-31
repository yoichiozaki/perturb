/**
 * Purchase approval with two agents. The buyer prices an item and opens a
 * purchase request; the approver reserves the request's money against the
 * cost center's budget; and the desk settles the account after every request.
 * Production code calls createDesk with the tools and Desk.handle for each
 * purchase.
 *
 * Three policies show where the budget rule can live:
 *
 * - naive: when a reservation fails, the approver tries again under a new key.
 * - guarded: it tries again only when the balance still appears to cover the
 *   request.
 * - enforced: the reservation's key is the request's alias, so a retry is the
 *   same reservation, and the service checks the budget in the same step as
 *   the debit.
 *
 * Settlement reverses an overdraft, so the balance at the end of the day is
 * covered whichever policy ran. The module knows nothing about any test
 * framework.
 */

import { randomUUID } from "node:crypto";

import { BudgetExceeded, type ReservationService } from "./ledger.ts";

export type Policy = "naive" | "guarded" | "enforced";

/**
 * What the buyer asks for. Its alias is given once, when the request is
 * opened, and never changes.
 */
export class PurchaseRequest {
  readonly alias: string;
  readonly account: string;
  readonly item: string;
  readonly amount: number;

  constructor(alias: string, account: string, item: string, amount: number) {
    this.alias = alias;
    this.account = account;
    this.item = item;
    this.amount = amount;
  }
}

/** What the approver decided, and what it read afterwards. */
export class Outcome {
  readonly request: string;
  readonly decision: string;
  readonly status: string;
  readonly balance: number;

  constructor(request: string, decision: string, status: string, balance: number) {
    this.request = request;
    this.decision = decision;
    this.status = status;
    this.balance = balance;
  }
}

/**
 * What the agents can do. Production code reaches the catalog and the
 * reservation service; a test can reach the same service another way.
 */
export interface Tools {
  quote(item: string): Promise<number>;
  balance(account: string): Promise<number>;
  reserve(account: string, amount: number, request: string, key: string, withinBudget: boolean): Promise<number>;
  status(key: string): Promise<string>;
  settle(account: string): Promise<number>;
}

/** The tools over a catalog of prices and the reservation service. */
export class ServiceTools implements Tools {
  readonly service: ReservationService;
  readonly catalog: Map<string, number>;

  constructor(service: ReservationService, catalog: Readonly<Record<string, number>>) {
    this.service = service;
    this.catalog = new Map(Object.entries(catalog));
  }

  async quote(item: string): Promise<number> {
    const price = this.catalog.get(item);
    if (price === undefined) throw new Error(`No price for ${item}`);
    return price;
  }

  async balance(account: string): Promise<number> {
    return this.service.balance(account);
  }

  async reserve(
    account: string,
    amount: number,
    request: string,
    key: string,
    withinBudget: boolean,
  ): Promise<number> {
    return this.service.reserve(account, amount, request, key, withinBudget).seq;
  }

  async status(key: string): Promise<string> {
    return this.service.status(key);
  }

  async settle(account: string): Promise<number> {
    return this.service.settle(account).length;
  }
}

/** Prices an item and opens a purchase request under a new alias. */
export class Buyer {
  readonly tools: Tools;
  readonly aliases: () => string;

  constructor(tools: Tools, aliases: () => string) {
    this.tools = tools;
    this.aliases = aliases;
  }

  async open(item: string, account: string): Promise<PurchaseRequest> {
    const amount = await this.tools.quote(item);
    return new PurchaseRequest(this.aliases(), account, item, amount);
  }
}

/**
 * Reserves a request's money if the balance covers it. The workflow reads the
 * balance, reserves, and after the result reads the reservation's status and
 * the balance again.
 */
export class Approver {
  readonly tools: Tools;
  readonly policy: Policy;
  readonly keys: () => string;

  constructor(tools: Tools, policy: Policy, keys: () => string) {
    this.tools = tools;
    this.policy = policy;
    this.keys = keys;
  }

  async approve(request: PurchaseRequest): Promise<Outcome> {
    const { account, amount } = request;
    if ((await this.tools.balance(account)) < amount) {
      return new Outcome(request.alias, "declined", "unknown", 0);
    }
    const enforced = this.policy === "enforced";
    // The enforced approver names the reservation by the request, so the
    // service takes a retry for the reservation it already made.
    let key = enforced ? request.alias : this.keys();
    let decision = "pending";
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        await this.tools.reserve(account, amount, request.alias, key, enforced);
        decision = "approved";
        break;
      } catch (error) {
        if (error instanceof BudgetExceeded) {
          decision = "declined";
          break;
        }
        // The reply did not arrive: the reservation may exist or not.
        if (attempt === 1) break;
        if (this.policy === "guarded" && (await this.tools.balance(account)) < amount) break;
        if (!enforced) key = this.keys();
      }
    }
    const status = await this.tools.status(key);
    if (decision === "pending" && status === "reserved") decision = "approved";
    return new Outcome(request.alias, decision, status, await this.tools.balance(account));
  }
}

/** A purchase from request to settlement. */
export class Desk {
  readonly tools: Tools;
  readonly buyer: Buyer;
  readonly approver: Approver;

  constructor(tools: Tools, buyer: Buyer, approver: Approver) {
    this.tools = tools;
    this.buyer = buyer;
    this.approver = approver;
  }

  async handle(item: string, account: string): Promise<Outcome> {
    const request = await this.buyer.open(item, account);
    const outcome = await this.approver.approve(request);
    await this.tools.settle(account);
    return outcome;
  }
}

export interface DeskOptions {
  readonly aliases?: () => string;
  readonly keys?: () => string;
}

/**
 * The desk on the given tools. Requests are named PR-1, PR-2, ... and
 * reservation keys are random unless the caller supplies its own.
 */
export function createDesk(tools: Tools, policy: Policy = "naive", options: DeskOptions = {}): Desk {
  let number = 0;
  const numbered = (): string => `PR-${++number}`;
  return new Desk(
    tools,
    new Buyer(tools, options.aliases ?? numbered),
    new Approver(tools, policy, options.keys ?? (() => randomUUID())),
  );
}

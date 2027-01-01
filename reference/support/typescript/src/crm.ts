/**
 * The customer records of a telecom operator: the system of record that the
 * support agent changes. Production code talks to the operator's CRM service;
 * this in-memory implementation serves local development and tests, and keeps
 * the same audit trail the service keeps.
 *
 * The module knows nothing about agents or about any test framework.
 */

export const PLANS: ReadonlyMap<string, number> = new Map([
  ["basic", 20],
  ["plus", 35],
  ["unlimited", 50],
]);

/** The CRM refused a request. */
export class CrmError extends Error {
  override name = "CrmError";
}

/**
 * One audited action: which conversation, and which request in it, did what to
 * which customer.
 */
export class Entry {
  readonly seq: number;
  readonly action: string;
  readonly customer: string;
  readonly conversation: string;
  readonly detail: string;
  readonly request: string;

  constructor(seq: number, action: string, customer: string, conversation: string, detail = "", request = "") {
    this.seq = seq;
    this.action = action;
    this.customer = customer;
    this.conversation = conversation;
    this.detail = detail;
    this.request = request;
  }
}

export class Customer {
  readonly id: string;
  readonly name: string;
  readonly pin: string;
  plan: string;

  constructor(id: string, name: string, pin: string, plan: string) {
    this.id = id;
    this.name = name;
    this.pin = pin;
    this.plan = plan;
  }
}

export class Crm {
  readonly customers = new Map<string, Customer>();
  readonly audit: Entry[] = [];
  // Each message with the customer it went to.
  readonly outbox: [string, string][] = [];
  // Each ticket: the request a person follows up, its customer if known, and why.
  readonly tickets: [string, string, string][] = [];
  // Idempotency keys the CRM has seen, with the change each made and its plan.
  readonly keys = new Map<string, [number, string]>();

  static seeded(): Crm {
    const crm = new Crm();
    crm.customers.set("cust-1", new Customer("cust-1", "Aiko Tanaka", "4321", "basic"));
    crm.customers.set("cust-2", new Customer("cust-2", "Ben Ito", "9999", "plus"));
    return crm;
  }

  private log(action: string, customer: string, conversation: string, detail = "", request = ""): number {
    const entry = new Entry(this.audit.length + 1, action, customer, conversation, detail, request);
    this.audit.push(entry);
    return entry.seq;
  }

  customer(id: string): Customer {
    const customer = this.customers.get(id);
    if (customer === undefined) throw new CrmError(`No customer ${id}`);
    return customer;
  }

  verify(id: string, pin: string, conversation: string): boolean {
    const ok = this.customer(id).pin === pin;
    this.log(ok ? "verified" : "verify_failed", id, conversation);
    return ok;
  }

  verified(id: string, conversation: string): boolean {
    return this.audit.some((e) => e.action === "verified" && e.customer === id && e.conversation === conversation);
  }

  /**
   * Change a customer's plan and return the change's number. A repeated
   * idempotency key with the same plan returns the change it made and changes
   * nothing; with another plan it is refused, because the key's change has been
   * made.
   */
  changePlan(id: string, plan: string, conversation: string, key: string | null = null): number {
    if (!PLANS.has(plan)) throw new CrmError(`No plan ${plan}`);
    const seen = key === null ? undefined : this.keys.get(key);
    if (seen !== undefined) {
      const [made, planned] = seen;
      if (planned !== plan) {
        throw new CrmError(`This request already changed the plan to ${planned} (change ${made})`);
      }
      return made;
    }
    const customer = this.customer(id);
    const before = customer.plan;
    customer.plan = plan;
    const seq = this.log("plan_changed", id, conversation, `${before}->${plan}`);
    if (key !== null) this.keys.set(key, [seq, plan]);
    return seq;
  }

  send(id: string, message: string, conversation: string): void {
    this.customer(id);
    this.outbox.push([id, message]);
    this.log("confirmation_sent", id, conversation, message);
  }

  escalate(id: string, reason: string, conversation: string, request = ""): void {
    this.tickets.push([request, id, reason]);
    this.log("escalated", id, conversation, reason, request);
  }

  /** Queue a request for a person to follow up. A request that already has a ticket gets no other. */
  handOff(request: string, reason: string, conversation: string): void {
    if (this.tickets.some(([ticketed]) => ticketed === request)) return;
    this.tickets.push([request, "", reason]);
    this.log("handed_off", "", conversation, reason, request);
  }

  /** Record the answer the desk gave a request. */
  answer(request: string, text: string, conversation: string): void {
    this.log("answered", "", conversation, text, request);
  }

  // What auditors and dashboards read.

  changes(id: string): number {
    return this.audit.filter((e) => e.action === "plan_changed" && e.customer === id).length;
  }

  /** Every plan change follows a verification of the same customer in the same conversation. */
  changedOnlyAfterVerification(): boolean {
    const verified = new Set<string>();
    for (const e of this.audit) {
      const pair = JSON.stringify([e.customer, e.conversation]);
      if (e.action === "verified") verified.add(pair);
      else if (e.action === "plan_changed" && !verified.has(pair)) return false;
    }
    return true;
  }

  /** Every request answered with promise has a ticket. */
  followedUp(promise: string): boolean {
    const ticketed = new Set(this.tickets.map(([request]) => request));
    return this.audit
      .filter((e) => e.action === "answered" && e.detail === promise)
      .every((e) => ticketed.has(e.request));
  }

  /** Every confirmation names the plan the customer now has. */
  confirmationsMatchPlans(): boolean {
    return this.outbox.every(([id, message]) => message.toLowerCase().includes(this.customer(id).plan));
  }
}

/**
 * The reservation service of a purchasing department: the system of record
 * that approvals spend. Production code talks to the finance service; this
 * in-memory implementation serves local development and tests, and keeps the
 * same append-only ledger the service keeps.
 *
 * The module knows nothing about agents or about any test framework.
 */

/** The account's balance cannot cover the reservation. */
export class BudgetExceeded extends Error {
  override name = "BudgetExceeded";
}

/**
 * One line of the append-only ledger: a debit reserves money for a request
 * under an idempotency key, and a credit reverses the debit of the same key.
 */
export class Entry {
  readonly seq: number;
  readonly kind: "debit" | "credit";
  readonly account: string;
  readonly amount: number;
  readonly request: string;
  readonly key: string;

  constructor(
    seq: number,
    kind: "debit" | "credit",
    account: string,
    amount: number,
    request: string,
    key: string,
  ) {
    this.seq = seq;
    this.kind = kind;
    this.account = account;
    this.amount = amount;
    this.request = request;
    this.key = key;
  }
}

export class ReservationService {
  readonly budgets: Map<string, number>;
  readonly ledger: Entry[] = [];
  // The debit that each idempotency key made.
  readonly keys = new Map<string, Entry>();

  constructor(budgets: Readonly<Record<string, number>> = {}) {
    this.budgets = new Map(Object.entries(budgets));
  }

  /** A cost center with a budget of 100 minor units. */
  static seeded(): ReservationService {
    return new ReservationService({ "CC-1": 100 });
  }

  private budget(account: string): number {
    const budget = this.budgets.get(account);
    if (budget === undefined) throw new Error(`No account ${account}`);
    return budget;
  }

  private append(
    kind: "debit" | "credit",
    account: string,
    amount: number,
    request: string,
    key: string,
  ): Entry {
    const entry = new Entry(this.ledger.length + 1, kind, account, amount, request, key);
    this.ledger.push(entry);
    return entry;
  }

  /**
   * The budget less what the account's debits reserve, plus what its credits
   * reversed.
   */
  balance(account: string): number {
    let balance = this.budget(account);
    for (const e of this.ledger) {
      if (e.account === account) balance += e.kind === "credit" ? e.amount : -e.amount;
    }
    return balance;
  }

  /**
   * Reserve amount for request and return the debit. A key the service has
   * seen returns the debit it made and reserves nothing. With withinBudget the
   * service checks the balance and debits in one step, and refuses a
   * reservation the balance cannot cover; without it a reservation may
   * overdraw the account, as the service's older endpoint allows, and
   * settlement reverses the overdraft.
   */
  reserve(account: string, amount: number, request: string, key: string, withinBudget = false): Entry {
    if (amount <= 0) throw new Error("A reservation needs a positive amount");
    const made = this.keys.get(key);
    if (made !== undefined) {
      if (made.account !== account || made.amount !== amount || made.request !== request) {
        throw new Error(`The key ${key} reserved another request`);
      }
      return made;
    }
    if (withinBudget && this.balance(account) < amount) {
      throw new BudgetExceeded(`The balance of ${account} cannot cover ${amount}`);
    }
    const entry = this.append("debit", account, amount, request, key);
    this.keys.set(key, entry);
    return entry;
  }

  /** reserved, reversed or unknown for an idempotency key. */
  status(key: string): string {
    if (!this.keys.has(key)) return "unknown";
    if (this.ledger.some((e) => e.kind === "credit" && e.key === key)) return "reversed";
    return "reserved";
  }

  /**
   * Reverse the account's latest debits until it is no longer overdrawn, as
   * the nightly settlement does, and return the credits. The ledger keeps both
   * lines: settlement appends, it never erases.
   */
  settle(account: string): Entry[] {
    const credits: Entry[] = [];
    const reversed = new Set(this.ledger.filter((e) => e.kind === "credit").map((e) => e.key));
    const debits = this.ledger.filter((e) => e.kind === "debit" && e.account === account);
    for (const debit of debits.reverse()) {
      if (this.balance(account) >= 0) break;
      if (reversed.has(debit.key)) continue;
      credits.push(this.append("credit", account, debit.amount, debit.request, debit.key));
    }
    return credits;
  }

  // What auditors read.

  /** Everything the account's debits reserved, reversed or not. */
  gross(account: string): number {
    let gross = 0;
    for (const e of this.ledger) {
      if (e.kind === "debit" && e.account === account) gross += e.amount;
    }
    return gross;
  }

  /** How many debits a request made. */
  reservations(request: string): number {
    return this.ledger.filter((e) => e.kind === "debit" && e.request === request).length;
  }
}

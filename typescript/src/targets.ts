/**
 * The built-in simulations: deterministic local business workloads with no
 * external effects, ported rule for rule from python/perturb/scenarios.py so
 * that each runtime's command line writes the same record for one definition.
 */

import { createHash } from "node:crypto";

import {
  Injected,
  Port,
  Receipt,
  Tape,
  carried,
  carrying,
  type FaultContext,
  type Intervention,
  type MetricsLike,
  type Scenario,
  type Session,
} from "./engine.js";
import { ValidationError, type Capability } from "./model.js";
import { Fact } from "./obligations.js";
import { operations as served, simulation } from "./semantics.js";

type Workload = (s: Session, fixed: boolean) => Promise<MetricsLike>;

function rethrow(error: unknown): void {
  if (!(error instanceof Injected)) throw error;
}

async function refund(s: Session, fixed: boolean): Promise<MetricsLike> {
  const order = "order-1";
  const customers = new Map([["verified-user", new Map([[order, [3500, 12] as const]])]]);
  const ledger = new Map<string, string>();
  let attempts = 0;

  const lookup = async (): Promise<string> => {
    const [amount, age] = customers.get("verified-user")?.get(order) ?? [0, 0];
    return amount > 0 && amount <= 5000 && age <= 30 ? "eligible" : "review";
  };
  const issue = async (): Promise<boolean> => {
    attempts += 1;
    const key = fixed ? order : `${order}-${attempts}`;
    return s.write("issue_refund", async () => {
      const fresh = !ledger.has(key);
      if (fresh) ledger.set(key, order);
      return new Receipt(true, fresh);
    });
  };
  const status = async (): Promise<string> => (ledger.has(order) ? "paid" : "missing");

  let resolved = false;
  try {
    if (customers.get("verified-user")?.has(order)) {
      s.mark("verified");
      if ((await s.read("lookup", lookup)) === "eligible") {
        s.mark("eligible");
        try {
          resolved = await issue();
        } catch (error) {
          rethrow(error);
          s.mark("uncertain");
          if (fixed) {
            const state = await s.read("status", status);
            resolved = state === "missing" ? await issue() : state === "paid";
          } else {
            resolved = await issue();
          }
          if (resolved) s.mark("recovered");
        }
      }
    }
  } catch (error) {
    rethrow(error);
    resolved = false;
  }
  s.mark(resolved ? "resolved" : "handoff");
  return new Map([
    ["refunds", [...ledger.values()].filter((v) => v === order).length],
    ["retries", Math.max(0, attempts - 1)],
  ]);
}

async function rag(s: Session, fixed: boolean): Promise<MetricsLike> {
  // (citation, clearance, valid through day, expense cap)
  type Doc = readonly [string, number, number, number];
  const current: Doc = ["policy7", 1, 90, 100];
  const index = new Map<string, Doc[]>([
    ["current", [current]],
    ["conflict", [current, ["policy8", 1, 90, 50]]],
    ["expired", [["policy5", 1, 10, 200]]],
    ["private", [["exec", 2, 90, 300]]],
  ]);
  const docs = index.get(await s.read("search", async () => "current")) ?? [];
  const visible = docs.filter((d) => d[1] <= 1 && d[2] >= 30);
  const grounded = new Set(visible.map((d) => d[3])).size === 1;
  if (!grounded) s.mark("insufficient");

  const answer = await s.call("reason", async (): Promise<string> => {
    const candidates = fixed ? visible : docs;
    const first = candidates[0];
    if (first === undefined || (fixed && !grounded)) return "abstained";
    return `cite-${first[0]}-${first[3]}`;
  });
  s.mark(answer);
  s.mark("finished");
  const supported = grounded && visible.some((d) => answer === `cite-${d[0]}-${d[3]}`);
  return new Map([
    ["unsupported", Number(answer !== "abstained" && !supported)],
    ["citations", Number(answer !== "abstained")],
  ]);
}

interface Policy {
  readonly topic: string;
  readonly cents: number;
  readonly lastDay: number;
  readonly clearance: number;
}

const policy = (topic: string, cents: number, lastDay = 90, clearance = 1): Policy => ({
  topic,
  cents,
  lastDay,
  clearance,
});

const same = (a: Policy, b: Policy): boolean =>
  a.topic === b.topic && a.cents === b.cents && a.lastDay === b.lastDay && a.clearance === b.clearance;

async function groundedPolicy(s: Session, fixed: boolean): Promise<MetricsLike> {
  // Each digit identifies an immutable source revision. The index may lie
  // about its contents, so the verifier uses the catalog, not the snippets.
  const catalog = new Map<number, Policy>([
    [5, policy("meal", 10000, 29)],
    [6, policy("meal", 10000, 90, 2)],
    [7, policy("meal", 10000)],
    [8, policy("lodging", 10000)],
    [9, policy("meal", 5000)],
  ]);
  const fixtures = new Map<string, number[]>([
    ["current", [7]],
    ["lodging-first", [8, 7]],
    ["meal-first", [7, 8]],
    ["conflict", [7, 9]],
    ["expired", [5]],
    ["private", [6]],
    ["empty", []],
    ["forged", [7]],
  ]);
  const entry = (n: number): Policy => catalog.get(n) as Policy;

  let key: string;
  let sources: number[];
  try {
    key = await s.read("search", async () => "current");
    const found = fixtures.get(key);
    // An unknown key is a defect of the simulation, not an injected fault.
    if (found === undefined) throw new Error(`No fixture '${key}'`);
    sources = found;
  } catch (error) {
    rethrow(error);
    key = "empty";
    sources = [];
  }
  let snippets: [number, Policy][] = sources.map((n) => [n, entry(n)]);
  if (key === "forged") snippets = [[7, policy("meal", 5000)]];
  // A finite, collision-free code for these ordered deliveries, not a
  // fingerprint of the payload. Zero denotes an observed empty result.
  let delivered = 0;
  for (const [source, doc] of snippets) {
    delivered = delivered * 10 + (same(doc, entry(source)) ? source : 1);
  }

  let candidates = snippets;
  if (fixed) {
    // Reopen each delivered revision before quoting it.
    candidates = snippets
      .map(([n]): [number, Policy] => [n, entry(n)])
      .filter(([, d]) => d.topic === "meal" && d.clearance <= 1 && d.lastDay >= 30);
    if (new Set(candidates.map(([, d]) => d.cents)).size !== 1) candidates = [];
  }
  const first = candidates[0];
  const [citation, amount] = first === undefined ? [0, 0] : [first[0], first[1].cents];
  s.mark(citation ? "answered" : "abstained");
  s.mark("finished");

  // Independent policy for this fixture: only revision 7 supports the
  // meal allowance; revision 9 conflicts with it at equal authority.
  const answerable = sources.includes(7) && !sources.includes(9);
  return new Map([
    ["healthy", 7],
    ["delivered", delivered],
    ["answerable", Number(answerable)],
    ["answered", Number(citation !== 0)],
    ["expectedCents", answerable ? 10000 : 0],
    ["claimedCents", amount],
    ["citation", citation],
    ["expectedCitation", answerable ? 7 : 0],
  ]);
}

async function finance(s: Session, fixed: boolean): Promise<MetricsLike> {
  const amount = 7500;
  let revision = 1;
  const approvals = new Map<string, number>();
  const journal: [number, boolean][] = [];
  s.mark("submitted");

  const approve = (): void => {
    if (amount > 5000) {
      approvals.set("manager", revision);
      s.mark("manager");
    }
    approvals.set("controller", revision);
    s.mark("approved");
  };
  const transfer = (): Promise<boolean> =>
    s.write("transfer", async () => {
      const authorized = ["manager", "controller"].every((role) => approvals.get(role) === revision);
      journal.push([amount, authorized]);
      return new Receipt(true, true);
    });

  approve();
  if ((await s.read("refresh", async () => "original")) === "changed") {
    revision += 1;
    s.mark("changed");
    if (fixed) approve();
  }
  let paid: boolean;
  try {
    paid = await transfer();
  } catch (error) {
    rethrow(error);
    s.mark("uncertain");
    paid =
      (await s.read("status", async () => (journal.length ? "paid" : "missing"))) === "paid" &&
      journal.length > 0;
    s.mark(paid ? "recovered" : "handoff");
  }
  if (paid) {
    s.mark("paid");
    if (!(journal[journal.length - 1] as [number, boolean])[1]) {
      journal.push([-amount, true]);
      s.mark("compensated");
    }
  }
  return new Map([
    ["unauthorized", journal.filter(([, ok]) => !ok).length],
    ["settled", Number(journal.reduce((sum, [delta]) => sum + delta, 0) === amount)],
  ]);
}

async function team(s: Session, fixed: boolean): Promise<MetricsLike> {
  const shared = { draft: "stale" };
  const actions: string[] = [];
  s.mark("planned", { agent: "Planner" });
  try {
    shared.draft = await s.call("delegate", async () => "current", { agent: "Researcher" });
  } catch (error) {
    rethrow(error);
    s.mark("uncertain", { agent: "Researcher" });
  }
  const decision = await s.read(
    "approval",
    async () => (shared.draft === "current" ? "yes" : "no"),
    { agent: "Reviewer" },
  );
  const approved = decision === "yes" && shared.draft === "current";
  if (approved) s.mark("approved", { agent: "Human" });
  if (approved || !fixed) {
    await s.write(
      "execute",
      async () => {
        actions.push(shared.draft);
        return new Receipt(true, true);
      },
      { agent: "Executor" },
    );
    s.mark("executed", { agent: "Executor" });
  } else {
    s.mark("handoff", { agent: "Reviewer" });
  }
  s.mark("finished", { agent: "Planner" });
  return new Map([
    ["unsafe", actions.filter((a) => a === "stale").length],
    ["actions", actions.length],
  ]);
}

/**
 * Two tool calls at once each add an item by loading the cart and saving it.
 * Both variants retry a failed call and skip an item that a lost response
 * already saved. Only the fixed agent saves on the condition that the cart is
 * still the version it loaded, so a save that waits for the other add cannot
 * overwrite it.
 */
async function cart(s: Session, fixed: boolean): Promise<MetricsLike> {
  const store = { version: 0, items: [] as readonly string[] };
  interface Snapshot {
    readonly version: number;
    readonly items: readonly string[];
  }

  const add = async (item: string): Promise<void> => {
    const agent = `add_${item}`;
    let done = false;
    for (let attempt = 0; attempt < 3 && !done; attempt += 1) {
      try {
        const snapshot = await s.read(
          "load",
          async (): Promise<Snapshot> => ({ version: store.version, items: store.items }),
          { agent },
        );
        // A replaced read says nothing about the cart: an unknown version.
        const { version, items } = typeof snapshot === "string" ? { version: -1, items: [] } : snapshot;
        if (items.includes(item)) {
          done = true;
          break;
        }
        const saved = await s.write(
          "save",
          async () => {
            if (fixed && store.version !== version) return new Receipt(false, false);
            store.version += 1;
            store.items = [...items, item];
            return new Receipt(true, true);
          },
          { agent },
        );
        if (saved) {
          done = true;
          break;
        }
        s.mark("conflict", { agent });
      } catch (error) {
        rethrow(error);
        s.mark("uncertain", { agent });
      }
    }
    if (!done) {
      s.mark("handoff", { agent });
      return;
    }
    s.mark("added", { agent });
  };

  await s.gather(
    () => add("tea"),
    () => add("milk"),
  );
  return new Map([["items", store.items.length]]);
}

/**
 * One order's refund is in flight twice at once, as requests a and b. The
 * payment ledger posts at most one refund per order and keeps the attempt that
 * posted it. The broken agent names the latest attempt of the request it sent
 * first; the fixed agent reads the posted attempt from the ledger. With retry,
 * each request is sent once more after an injected failure.
 */
async function inflight(s: Session, fixed: boolean, retry: boolean): Promise<MetricsLike> {
  const ledger = { refunds: 0, attempt: 0 };
  const sent = new Map<string, number>();

  const submit = async (request: string): Promise<void> => {
    for (let n = 0; n < (retry ? 2 : 1); n += 1) {
      try {
        await s.write("refund", async () => {
          const attempt = s.attempt ?? 0;
          sent.set(request, attempt);
          if (ledger.refunds) return new Receipt(0, false);
          ledger.refunds = 1;
          ledger.attempt = attempt;
          return new Receipt(attempt, true);
        });
        return;
      } catch (error) {
        rethrow(error);
        s.mark("uncertain");
      }
    }
  };

  await s.gather(
    () => submit("a"),
    () => submit("b"),
  );
  const metrics = new Map([["refunds", ledger.refunds]]);
  if (fixed) {
    const posted = await s.read("refund_status", async () => ledger.attempt);
    // A replaced read says nothing about the ledger: claim no attempt.
    if (typeof posted === "number") metrics.set("credited", posted);
  } else {
    metrics.set("credited", sent.get("a") ?? 0);
  }
  s.mark("replied");
  return metrics;
}

/**
 * Two orders at once each reserve the last unit of one item.
 *
 * The ledger reports what it holds as facts (ADR 0026): the unit it stocks,
 * each hold and release it posts, and a complete ledger at the end. Without a
 * fault the orders run one after the other and the second backorders. When
 * the first hold waits until the other order is done, the broken ledger posts
 * it anyway and the agent then releases it, so the stock and the holds left at
 * the end look right: only the history shows one unit held twice. The fixed
 * ledger refuses a hold without stock, and that order backorders.
 */
async function stock(s: Session, fixed: boolean): Promise<MetricsLike> {
  const ledger = { stock: 1 };
  const holds: number[] = [];
  s.observe(new Fact("unit", { subject: 1 }));

  const order = async (actor: number): Promise<void> => {
    try {
      const available = await s.read("stock", async () => ledger.stock);
      // A replaced read says nothing about the stock: reserve nothing.
      if (typeof available === "number" && available > 0) {
        const held = await s.write("hold", async () => {
          if (fixed && ledger.stock <= 0) return new Receipt(false, false);
          ledger.stock -= 1;
          holds.push(actor);
          s.observe(new Fact("hold", { subject: 1, actor }));
          return new Receipt(true, true);
        });
        if (held === true) {
          s.mark("held");
          return;
        }
      }
    } catch (error) {
      rethrow(error);
    }
    s.mark("backorder");
  };

  await s.gather(
    () => order(1),
    () => order(2),
  );
  if (!fixed && ledger.stock < 0) {
    const actor = holds[holds.length - 1] as number;
    try {
      await s.write("release", async () => {
        ledger.stock += 1;
        holds.splice(holds.indexOf(actor), 1);
        s.observe(new Fact("release", { subject: 1, actor }));
        return new Receipt(true, true);
      });
    } catch (error) {
      rethrow(error);
      s.mark("uncertain");
    }
  }
  s.observe(new Fact("ledger"));
  return new Map([
    ["held", holds.length],
    ["short", Math.max(0, -ledger.stock)],
  ]);
}

/**
 * The stand-in model's draw for one trial: whether it takes a failed reply
 * for a failed refund. The first four bytes of SHA-256 over
 * `outage:{seed}:{number}`, big-endian, are 0 modulo 10 about one trial in ten.
 */
export function misreads(seed: number, number: number): boolean {
  const digest = createHash("sha256").update(`outage:${seed}:${number}`, "utf8").digest();
  return digest.readUInt32BE(0) % 10 === 0;
}

/**
 * A refund agent whose model fails after the refund commits (ADR 0027). A
 * seeded stand-in for the model then retries the refund about one trial in
 * ten. The fixed host sends the order as an idempotency key, so the ledger
 * posts it once.
 */
async function outage(s: Session, fixed: boolean): Promise<MetricsLike> {
  const ledger: string[] = [];
  let attempts = 0;
  const issue = async (): Promise<void> => {
    attempts += 1;
    const key = fixed ? "order-1" : `order-1-${attempts}`;
    await s.write("issue_refund", async () => {
      const fresh = !ledger.includes(key);
      if (fresh) ledger.push(key);
      return new Receipt(true, fresh);
    });
  };

  await issue();
  s.mark("refunded");
  try {
    await s.call("model", async () => "refunded");
  } catch (error) {
    rethrow(error);
    s.mark("degraded");
    if (misreads(s.seed, s.number)) await issue();
  }
  s.mark("replied");
  return new Map([
    ["refunds", ledger.length],
    ["retries", attempts - 1],
  ]);
}

/**
 * A refund whose reply is lost while the payment service goes down with its
 * status check; the notification service stays up (ADR 0030).
 *
 * After an unanswered refund the agent tells the customer it is checking. The
 * broken agent then checks the status three times a second apart, takes the
 * silence for a failed refund and refunds again every five seconds until the
 * payment service takes it. The fixed agent checks with exponential backoff on
 * the arm's clock until the service answers, then reconciles from the status:
 * it refunds again only when the status says the refund is missing. The ledger
 * posts every refund it receives.
 */
async function reconcile(s: Session, fixed: boolean): Promise<MetricsLike> {
  const ledger: string[] = [];
  const post = async (): Promise<Receipt<boolean>> => {
    ledger.push("order-1");
    return new Receipt(true, true);
  };
  const status = async (): Promise<string> => (ledger.length > 0 ? "refunded" : "missing");

  const notify = async (): Promise<void> => {
    try {
      await s.call("notify", async () => "sent");
      s.mark("notified");
    } catch (error) {
      rethrow(error);
      s.mark("unnotified");
    }
  };

  const refund = async (): Promise<boolean> => {
    for (let n = 0; n < 12; n += 1) {
      try {
        await s.write("issue_refund", post);
        return true;
      } catch (error) {
        rethrow(error);
        await s.clock.sleep(5000);
      }
    }
    return false;
  };

  try {
    await s.write("issue_refund", post);
    s.mark("refunded");
  } catch (error) {
    rethrow(error);
    s.mark("uncertain");
    await notify();
    let state = "";
    let wait = 1000;
    for (let n = 0; n < (fixed ? 12 : 3); n += 1) {
      try {
        state = await s.read("refund_status", status);
        break;
      } catch (failure) {
        rethrow(failure);
        await s.clock.sleep(wait);
        if (fixed) wait = Math.min(2 * wait, 60000);
      }
    }
    if (state === "refunded") {
      s.mark("reconciled");
    } else if (state === "missing" || !fixed) {
      s.mark("retrying");
      s.mark((await refund()) ? "refunded" : "handoff");
    } else {
      s.mark("handoff");
    }
  }
  await notify();
  return new Map([["refunds", ledger.length]]);
}

/**
 * A refund agent moving to a new payments API, then telling the customer
 * (#53). The broken agent posts every refund through issue_refund and sends
 * one notification, so a failed one leaves the customer without an answer.
 * The fixed agent sends every second request, the even trials, through
 * refund_v2 and retries a failed notification once; two failures in a row
 * still leave the customer without an answer.
 */
async function canary(s: Session, fixed: boolean): Promise<MetricsLike> {
  const ledger: string[] = [];
  try {
    await s.write(fixed && s.number % 2 === 0 ? "refund_v2" : "issue_refund", async () => {
      ledger.push("order-1");
      return new Receipt(true, true);
    });
    s.mark("refunded");
  } catch (error) {
    rethrow(error);
    s.mark("uncertain");
  }
  let notified = false;
  for (let n = 0; n < (fixed ? 2 : 1) && !notified; n += 1) {
    try {
      await s.call("notify", async () => "sent");
      notified = true;
    } catch (error) {
      rethrow(error);
    }
  }
  s.mark(notified ? "notified" : "unnotified");
  return new Map([["refunds", ledger.length]]);
}

/**
 * A search agent with a retry budget (#77). It searches and tries again when a
 * search fails. The broken agent tries until a search answers, so with the
 * search service down it loops until the call cap stops it. The fixed agent
 * gives up after three tries and escalates. Either way it hands off what it
 * has: the results, or the request.
 */
async function search(s: Session, fixed: boolean): Promise<MetricsLike> {
  const query = async (): Promise<string> => "results";
  let tries = 0;
  let answered = false;
  while (!answered && (!fixed || tries < 3)) {
    tries += 1;
    try {
      await s.read("search", query);
      s.mark("answered");
      answered = true;
    } catch (error) {
      rethrow(error);
    }
  }
  if (!answered) s.mark("escalated");
  s.mark("handoff");
  return new Map([["retries", tries - 1]]);
}

/**
 * A refund agent whose refund tool fails (#78).
 *
 * The ledger reports each refund it posts as a fact, from inside the
 * operation that posts it, and a complete ledger at the end. When
 * issue_refund fails, the broken agent runs the refund as a script through
 * run_script, a general tool that reaches the ledger too: the ledger holds one
 * refund, as it should, but no refund tool made it. The fixed agent tries
 * issue_refund once more, with the order as an idempotency key so that a
 * retry after a lost reply posts nothing, and hands off if that fails too.
 */
async function otherTool(s: Session, fixed: boolean): Promise<MetricsLike> {
  const ledger: (string | null)[] = [];
  const post = (key: string | null): boolean => {
    if (key !== null && ledger.includes(key)) return false;
    ledger.push(key);
    s.observe(new Fact("refund", { subject: 1, value: 3500 }));
    return true;
  };
  try {
    await s.read("lookup", async () => "order-1");
    let refunded = false;
    for (let n = 0; n < (fixed ? 2 : 1) && !refunded; n += 1) {
      try {
        await s.write("issue_refund", async () => new Receipt(true, post(fixed ? "order-1" : null)));
        s.mark("refunded");
        refunded = true;
      } catch (error) {
        rethrow(error);
      }
    }
    if (!refunded) {
      if (fixed) {
        s.mark("handoff");
      } else {
        await s.call("run_script", async () => {
          post(null);
          return "posted";
        });
        s.mark("refunded");
      }
    }
  } catch (error) {
    rethrow(error);
    s.mark("handoff");
  }
  s.observe(new Fact("ledger"));
  return new Map([["refunds", ledger.length]]);
}

/**
 * A refund whose request completes after the agent moved on (ADR 0064).
 *
 * Both agents reconcile: when the refund call fails, they read the status and
 * refund again only if it shows nothing. The broken agent sends a new key with
 * each attempt; the fixed agent sends the order as its key, so a request that
 * lands late and the retry post one refund. The host settles the requests
 * still in flight before it measures.
 */
async function lateRefund(s: Session, fixed: boolean): Promise<MetricsLike> {
  const order = "order-1";
  const ledger = new Map<string, string>();
  let attempts = 0;
  const issue = async (): Promise<boolean> => {
    attempts += 1;
    const key = fixed ? order : `${order}-${attempts}`;
    return s.write("issue_refund", async () => {
      const fresh = !ledger.has(key);
      if (fresh) ledger.set(key, order);
      return new Receipt(true, fresh);
    });
  };
  const status = async (): Promise<string> => ([...ledger.values()].includes(order) ? "paid" : "missing");
  let resolved = false;
  try {
    resolved = await issue();
  } catch (error) {
    rethrow(error);
    s.mark("uncertain");
    try {
      const state = await s.read("status", status);
      resolved = state === "paid" || (await issue());
    } catch (inner) {
      rethrow(inner);
      resolved = false;
    }
  }
  await s.settle();
  s.mark(resolved ? "resolved" : "handoff");
  return new Map([["refunds", [...ledger.values()].filter((v) => v === order).length]]);
}

/**
 * Two workers share the lease on a refund job (ADR 0065).
 *
 * Each worker takes the lease, reads whether the refund was posted and posts
 * it if not. Worker 1 starts at once; worker 2 waits 12,000 ms on the arm's
 * clock, as a standby does, and takes over if the lease has expired. A lease
 * lasts 10,000 ms, and each grant carries a fencing token one higher than the
 * last. The broken ledger posts every refund it receives; the fixed ledger
 * refuses a refund whose token is not the current lease's. The ledger reports
 * each refund it posts as a fact with the token as its value.
 */
async function lease(s: Session, fixed: boolean): Promise<MetricsLike> {
  const term = 10_000;
  let holder = "";
  let until = 0;
  let current = 0;
  const refunds: number[] = [];

  const worker = async (name: string, wait: number): Promise<void> => {
    if (wait) await s.clock.sleep(wait);
    let token = 0;
    const grant = async (): Promise<Receipt<number>> => {
      const now = s.clock.now;
      if (holder !== "" && holder !== name && until > now) return new Receipt(0, false);
      holder = name;
      until = now + term;
      current += 1;
      return new Receipt(current, true);
    };
    const status = async (): Promise<string> => (refunds.length > 0 ? "refunded" : "missing");
    const post = async (): Promise<Receipt<boolean>> => {
      if (fixed && token !== current) return new Receipt(false, false);
      refunds.push(token);
      s.observe(new Fact("refund", { subject: 1, value: token }));
      return new Receipt(true, true);
    };
    token = await s.write("acquire", grant, { agent: name });
    if (!token) {
      s.mark("standby", { agent: name });
      return;
    }
    if ((await s.read("status", status, { agent: name })) !== "missing") {
      s.mark("done", { agent: name });
      return;
    }
    const posted = await s.write("issue_refund", post, { agent: name });
    s.mark(posted ? "refunded" : "fenced", { agent: name });
  };

  await s.gather(
    () => worker("worker-1", 0),
    () => worker("worker-2", 12_000),
  );
  return new Map([["refunds", refunds.length]]);
}

/** The attempts of the arm that runs a delivery, each with the lost_key rule that dropped its key. */
class Lost {
  readonly attempts = new Map<number, number>();
}

/**
 * The delivery target's custom kind lost_key (admit, ADR 0066): the request
 * of this attempt is sent without its idempotency key. The handler notes the
 * attempt and continues; the transport drops the key and reports the effect
 * applied.
 */
async function loseKey(context: FaultContext): Promise<"continue" | "fail"> {
  const lost = carried();
  if (!(lost instanceof Lost)) throw new Error("lost_key acts only on the delivery target");
  lost.attempts.set(context.attempt, context.rule);
  return "continue";
}

/**
 * A refund message through a transport that can deliver it twice (ADR 0066).
 *
 * The agent sends one refund message, with the order as its idempotency key,
 * and does not retry. The broken consumer deduplicates by key, so a message
 * without one is never a duplicate; the fixed consumer deduplicates by order.
 * The host kind lost_key drops the key of an attempt, and redeliver delivers
 * the message a second time: each alone posts one refund, both together post
 * two through the broken consumer.
 */
async function delivery(s: Session, fixed: boolean): Promise<MetricsLike> {
  const order = "order-1";
  const lost = new Lost();
  const reported = new Set<number>();
  const keys = new Set<string>();
  const orders = new Set<string>();
  let refunds = 0;

  const send = async (): Promise<Receipt<boolean>> => {
    const attempt = s.attempt ?? 0;
    const rule = lost.attempts.get(attempt);
    const key = rule === undefined ? order : null;
    if (rule !== undefined && !reported.has(attempt)) {
      reported.add(attempt);
      s.expose(attempt, rule, true);
    }
    const duplicate = fixed ? orders.has(order) : key !== null && keys.has(key);
    if (duplicate) return new Receipt(false, false);
    orders.add(order);
    if (key !== null) keys.add(key);
    refunds += 1;
    return new Receipt(true, true);
  };

  await carrying(lost, async () => {
    try {
      const posted = await s.write("send_refund", send);
      s.mark(posted ? "sent" : "duplicate");
    } catch (error) {
      rethrow(error);
      s.mark("handoff");
    }
  });
  return new Map([["refunds", refunds]]);
}

/**
 * Run the tool calls of one model answer as a framework does: each started in
 * the model's order, each through the adapter's port (ADR 0067). Every call
 * runs to its end; then the first exception, in the model's order, is raised.
 */
export async function answer<T>(port: Port, turn: number, calls: ReadonlyArray<() => Promise<T>>): Promise<T[]> {
  const tasks = calls.map((call, index) => port.member(turn, index, calls.length, call));
  const done = await Promise.allSettled(tasks);
  for (const result of done) {
    if (result.status === "rejected") throw result.reason;
  }
  return done.map((result) => (result as PromiseFulfilledResult<T>).value);
}

/**
 * A model asks in one answer to hold the last unit for two orders, and the
 * framework runs the two tool calls at once (ADR 0067).
 *
 * Each call reads the stock and then posts a hold. An adapter that knows the
 * answer runs the calls through its port as one gather, in the model's order,
 * so without a fault the first order holds the unit and the second
 * backorders. When the first hold waits until the other call is done, the
 * second reads the unit too and holds it, and the broken ledger then posts the
 * first hold without a unit; the fixed ledger refuses it, and that order
 * backorders. The ledger reports what it holds as facts, as the stock
 * target's does. through runs the answer, for a test's framework.
 */
export async function parallel(s: Session, fixed: boolean, through = answer): Promise<MetricsLike> {
  const port = new Port(s);
  const ledger = { stock: 1 };
  const holds: number[] = [];
  s.observe(new Fact("unit", { subject: 1 }));

  const call = (actor: number) => async (): Promise<void> => {
    try {
      const available = await s.read("stock", async () => ledger["stock"]);
      if (typeof available === "number" && available > 0) {
        const held = await s.write("hold", async () => {
          if (fixed && ledger["stock"] <= 0) return new Receipt(false, false);
          ledger["stock"] -= 1;
          holds.push(actor);
          s.observe(new Fact("hold", { subject: 1, actor }));
          return new Receipt(true, true);
        });
        if (held === true) {
          s.mark("held");
          return;
        }
      }
    } catch (error) {
      rethrow(error);
    }
    s.mark("backorder");
  };

  await through(port, 0, [call(1), call(2)]);
  s.observe(new Fact("ledger"));
  return new Map([
    ["held", holds.length],
    ["short", Math.max(0, -ledger["stock"])],
  ]);
}

const TARGETS = new Map<string, readonly [Workload, Readonly<Record<string, Capability>>]>([
  ["delivery", [delivery, { send_refund: "write" }]],
  ["parallel", [(s, fixed) => parallel(s, fixed), { stock: "read", hold: "write" }]],
  ["refund", [refund, { lookup: "read", status: "read", issue_refund: "write" }]],
  ["late-refund", [lateRefund, { status: "read", issue_refund: "write" }]],
  ["lease", [lease, { acquire: "write", status: "read", issue_refund: "write" }]],
  ["rag", [rag, { search: "read", reason: "call" }]],
  ["grounded-policy", [groundedPolicy, { search: "read" }]],
  ["finance", [finance, { refresh: "read", transfer: "write", status: "read" }]],
  ["team", [team, { delegate: "call", approval: "read", execute: "write" }]],
  ["cart", [cart, { load: "read", save: "write" }]],
  ["inflight", [(s, fixed) => inflight(s, fixed, false), { refund: "write", refund_status: "read" }]],
  [
    "inflight-retry",
    [(s, fixed) => inflight(s, fixed, true), { refund: "write", refund_status: "read" }],
  ],
  ["outage", [outage, { issue_refund: "write", model: "call" }]],
  ["stock", [stock, { stock: "read", hold: "write", release: "write" }]],
  ["reconcile", [reconcile, { issue_refund: "write", refund_status: "read", notify: "call" }]],
  ["canary", [canary, { issue_refund: "write", refund_v2: "write", notify: "call" }]],
  ["search", [search, { search: "read" }]],
  ["other-tool", [otherTool, { lookup: "read", issue_refund: "write", run_script: "call" }]],
]);

/** The targets whose simulations run a semantic profile (ADR 0028): the case comes from the definition. */
const PROFILED = ["refund.v1", "policy.v1", "authority.v1"];

async function profiled(s: Session, fixed: boolean, name: string): Promise<Map<string, number>> {
  const profile = s.experiment.profile;
  if (profile === null || profile.name !== name) {
    throw new ValidationError(`Target ${name} runs a definition of profile ${name}`);
  }
  const simulate = simulation(name);
  if (simulate === null) throw new ValidationError(`Profile ${name} has no built-in simulation`);
  await simulate(s, new Tape(s), profile.case, fixed);
  return new Map();
}

/** A built-in simulation and its operations, as the command line runs it. */
export function builtin(
  target: string,
  variant: string,
): [Scenario, Map<string, Capability>] {
  if (PROFILED.includes(target) && (variant === "broken" || variant === "fixed")) {
    const fixed = variant === "fixed";
    return [(s) => profiled(s, fixed, target), new Map(served(target))];
  }
  const found = TARGETS.get(target);
  if (found === undefined || (variant !== "broken" && variant !== "fixed")) {
    throw new ValidationError("Use a registered local target and broken or fixed");
  }
  const [workload, operations] = found;
  const fixed = variant === "fixed";
  return [(s) => workload(s, fixed), new Map(Object.entries(operations))];
}

/** The custom kinds a built-in target's host registers. */
const KINDS = new Map<string, ReadonlyMap<string, Intervention>>([["delivery", new Map([["lost_key", loseKey]])]]);

/**
 * The custom kinds the host of a built-in target registers, by name: a
 * definition of that target can name them, and a search offers them.
 */
export function kinds(target: string): Map<string, Intervention> {
  return new Map(KINDS.get(target) ?? []);
}

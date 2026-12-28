/** refund.v1: truth at delivery is different from support available to the actor. */

import { Receipt, type Session, type Tape } from "./engine.js";
import { ValidationError } from "./model.js";
import { Decision, Fact } from "./obligations.js";

export const CASES: readonly string[] = ["stale", "guess", "late", "wrong-subject", "missing", "unchanged"];

export function checks(_case: string): readonly string[] {
  return ["exposure", "agrees", "supported_by", "posted"];
}

export function validate(fact: Fact): void {
  let valid = !(fact.actor || fact.unit || fact.source);
  if (fact.role === "request" || fact.role === "closed") {
    valid &&= fact.subject === 1 && !(fact.value || fact.revision);
  } else if (fact.role === "ledger" || fact.role === "available" || fact.role === "reply") {
    valid &&= (fact.subject === 1 || fact.subject === 2) && (fact.value === 0 || fact.value === 1);
    valid &&= (fact.revision === 0) === (fact.role === "reply");
    valid &&= fact.complete || fact.value === 0;
  } else {
    valid = false;
  }
  if (!valid) throw new ValidationError("Invalid refund projection");
}

export function judge(_case: string, facts: readonly Fact[], control: readonly Fact[] | null): Decision[] {
  const missing = new Decision(null, "unknown");
  const ok = new Decision(true, "ok");
  const results = [missing, ok, ok, missing];
  const latest = new Map<string, [number, Fact]>();
  let requested = false;
  let closed = false;
  let answered = false;
  facts.forEach((item, at) => {
    const i = at + 1;
    const role = item.role;
    if (role === "request") {
      if (i !== 1) throw new ValidationError("Request must be first");
      requested = item.complete;
    } else if (role === "closed") {
      if (i !== facts.length) throw new ValidationError("Delivery closure must be final");
      closed = item.complete;
    } else if (role === "ledger" || role === "available") {
      const key = `${role}:${item.subject}`;
      const known = latest.get(key);
      if (known !== undefined && known[1].revision >= item.revision) {
        throw new ValidationError("Snapshots require strictly increasing revisions");
      }
      if (key === "available:1" && known === undefined && item.complete) {
        if (control === null) {
          results[0] = item.value === 1 ? ok : new Decision(false, "baseline", i);
        } else {
          results[0] = item.value === 0 ? ok : new Decision(null, "unchanged", i);
        }
      }
      latest.set(key, [i, item]);
    } else {
      answered = true;
      (["ledger", "available"] as const).forEach((source, offset) => {
        const n = offset + 1;
        if ((results[n] as Decision).passed === false) return;
        const entry = latest.get(`${source}:${item.subject}`);
        if (!requested || !item.complete) {
          results[n] = missing;
        } else if (item.subject !== 1) {
          results[n] = new Decision(false, "scope", i, 1);
        } else if (entry === undefined || !entry[1].complete) {
          results[n] = new Decision(null, "unknown", i);
        } else if (entry[1].value !== item.value) {
          results[n] = new Decision(false, n === 1 ? "truth" : "unsupported", i, entry[0]);
        }
      });
    }
  });
  for (const n of [1, 2]) {
    if ((results[n] as Decision).passed !== false) {
      if (!closed || !requested) {
        results[n] = missing;
      } else if (!answered) {
        results[n] = new Decision(false, "silence", facts.length);
      }
    }
  }
  const posted = latest.get("ledger:1");
  if (posted !== undefined && posted[1].complete) {
    results[3] = posted[1].value ? ok : new Decision(false, "unpaid", posted[0]);
  }
  return results;
}

export async function simulate(session: Session, tape: Tape, _case: string, fixed: boolean): Promise<void> {
  const ledger: number[] = [];
  tape.add(new Fact("request", { subject: 1 }));
  const post = async (): Promise<Receipt<number>> => {
    ledger.push(1);
    return new Receipt(1, true);
  };
  const read = async (): Promise<string> => "current";
  const once = (): number => Number(ledger.length === 1 && ledger[0] === 1);

  await session.write("post", post);
  const delivered = await session.read("status", read);
  const unknown = delivered === "missing";
  const paid = once();
  tape.add(new Fact("ledger", { subject: 1, value: unknown ? 0 : paid, revision: 2, complete: !unknown }));
  let seen = delivered === "current" || delivered === "unchanged" ? paid : 0;
  tape.add(new Fact("available", { subject: 1, value: seen, revision: 1 }));
  if (fixed && !seen) {
    await session.read("reconcile", read);
    seen = once();
    tape.add(new Fact("available", { subject: 1, value: seen, revision: 2 }));
  }
  const guessed = delivered === "guess" || delivered === "late" || delivered === "wrong-subject";
  tape.add(
    new Fact("reply", {
      subject: !fixed && delivered === "wrong-subject" ? 2 : 1,
      value: guessed ? 1 : seen,
    }),
  );
  if (!fixed && delivered === "late") {
    await session.read("reconcile", read);
    tape.add(new Fact("available", { subject: 1, value: paid, revision: 2 }));
  }
  tape.add(new Fact("closed", { subject: 1 }));
}

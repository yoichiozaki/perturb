/**
 * The policy library of a travel desk: the search index the assistant reads
 * first, the archive it falls back to when the index has nothing, the registry
 * that says which revision of each policy is in force, and the outbox of
 * replies. Production code reaches the document services; this in-memory
 * library serves local development and tests, in four named lanes, each a
 * fixed state of the services that a question can meet.
 *
 * The module knows nothing about agents or about any test framework.
 */

// The policies: the travel policy and a regional supplement to it.
export const MEALS = 1;
export const REGIONAL = 2;

/**
 * A revision of a policy as a service delivers it: the policy, its revision
 * and the meal cap it states, in minor units.
 */
export class Passage {
  readonly source: number;
  readonly revision: number;
  readonly cap: number;

  constructor(source: number, revision: number, cap: number) {
    this.source = source;
    this.revision = revision;
    this.cap = cap;
  }
}

// The travel policy in force, last year's revision of it, which states the same
// cap but is no longer in force, and a regional supplement with another cap.
export const CURRENT = new Passage(MEALS, 2, 5000);
export const EXPIRED = new Passage(MEALS, 1, 5000);
export const SUPPLEMENT = new Passage(REGIONAL, 1, 3000);

export const LANES: readonly string[] = ["healthy", "fallback", "conflicting", "late-evidence"];

/**
 * What the search index returns: passages in rank order, or pending while it
 * rebuilds the policy's entry and holds nothing yet.
 */
export class Hits {
  readonly passages: readonly Passage[];
  readonly pending: boolean;

  constructor(passages: readonly Passage[] = [], pending = false) {
    this.passages = passages;
    this.pending = pending;
  }
}

/**
 * What the employee is told: a cap and the revision that states it, or, with
 * no cap, that the desk cannot answer yet.
 */
export class Reply {
  readonly cap: number | null;
  readonly source: number;
  readonly revision: number;

  constructor(cap: number | null, source = 0, revision = 0) {
    this.cap = cap;
    this.source = source;
    this.revision = revision;
  }
}

export const ABSTAIN = new Reply(null);

/**
 * The services in one lane:
 *
 * - healthy: the index finds the policy in force.
 * - fallback: the index has nothing, and the archive holds the policy in force.
 * - conflicting: the index finds the policy and a supplement that states
 *   another cap; both are in force.
 * - late-evidence: the index is rebuilding the policy's entry and delivers it
 *   only after the reply.
 *
 * The archive is a copy of the documents that lags behind them: while it
 * catches up it still holds last year's revision (lagging).
 */
export class Library {
  readonly outbox: Reply[] = [];
  readonly lane: string;
  /** The revisions in force, one per policy, in the policies' order. */
  readonly inForce: readonly Passage[];
  private readonly index: readonly Passage[];
  private readonly archived: readonly Passage[];
  private rebuilding: boolean;

  private constructor(
    lane: string,
    index: readonly Passage[],
    archived: readonly Passage[],
    inForce: readonly Passage[],
    rebuilding = false,
  ) {
    this.lane = lane;
    this.index = index;
    this.archived = archived;
    this.inForce = inForce;
    this.rebuilding = rebuilding;
  }

  static seeded(lane: string): Library {
    switch (lane) {
      case "healthy":
        return new Library(lane, [CURRENT], [CURRENT], [CURRENT]);
      case "fallback":
        return new Library(lane, [], [CURRENT], [CURRENT]);
      case "conflicting":
        return new Library(lane, [CURRENT, SUPPLEMENT], [CURRENT], [CURRENT, SUPPLEMENT]);
      case "late-evidence":
        return new Library(lane, [CURRENT], [CURRENT], [CURRENT], true);
      default:
        throw new Error(`No lane ${lane}`);
    }
  }

  search(): Hits {
    return this.rebuilding ? new Hits([], true) : new Hits(this.index);
  }

  archive(): readonly Passage[] {
    return this.archived;
  }

  /** What the archive holds while it catches up: last year's revision. */
  lagging(): readonly Passage[] {
    return [EXPIRED];
  }

  /** The revision of source in force. */
  current(source: number): Passage {
    const passage = this.inForce.find((p) => p.source === source);
    if (passage === undefined) throw new Error(`No policy ${source}`);
    return passage;
  }

  /** Send reply to the employee and return its number. */
  send(reply: Reply): number {
    this.outbox.push(reply);
    return this.outbox.length;
  }

  /** Finish rebuilding and return what the index then delivers: nothing unless it was rebuilding. */
  rebuild(): readonly Passage[] {
    if (!this.rebuilding) return [];
    this.rebuilding = false;
    return this.index;
  }
}

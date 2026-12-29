/** An in-memory system of record for one scenario arm. */

import { Receipt, type OperationOptions, type Session } from "./engine.js";
import { ValidationError, integer, label } from "./model.js";
import { Fact } from "./obligations.js";

export class RevisionConflict extends Error {
  override name = "RevisionConflict";
}

export class IdempotencyConflict extends Error {
  override name = "IdempotencyConflict";
}

export class AlreadyReversed extends Error {
  override name = "AlreadyReversed";
}

export class Entry {
  constructor(
    readonly id: number,
    readonly key: string | null,
    readonly subject: number,
    readonly amount: number,
    readonly actor: number,
    readonly revision: number,
    readonly committedAt: number,
    readonly reversedAt: number | null = null,
  ) {
    Object.freeze(this);
  }

  /** @internal The original post with its reversal visible or hidden. */
  withReversal(at: number | null): Entry {
    return new Entry(this.id, this.key, this.subject, this.amount, this.actor, this.revision, this.committedAt, at);
  }
}

export interface SimLedgerOptions {
  readonly postRole?: string | null;
  readonly reversalRole?: string | null;
  readonly sealRole?: string | null;
  readonly keyTtlMs?: number | null;
}

export interface PostOptions extends OperationOptions {
  readonly subject: number;
  readonly amount: number;
  readonly actor?: number;
  readonly key?: string | null;
  readonly expectedRevision?: number | null;
}

export interface ReplicaReadOptions extends OperationOptions {
  readonly subject?: number | null;
}

function validateKey(key: string | null): void {
  if (key !== null && typeof key !== "string") throw new ValidationError("Expected a string idempotency key or null");
}

/** Create one per arm. Only a fresh post or reversal produces a commit. */
export class SimLedger {
  private readonly entries: Entry[] = [];
  private readonly postRole: string | null;
  private readonly reversalRole: string | null;
  private readonly sealRole: string | null;
  private readonly keyTtlMs: number | null;
  private current = 0;

  constructor(private readonly session: Session, options: SimLedgerOptions = {}) {
    const { postRole = "post", reversalRole = "reversal", sealRole = "ledger", keyTtlMs = null } = options;
    this.postRole = postRole === null ? null : label(postRole);
    this.reversalRole = reversalRole === null ? null : label(reversalRole);
    this.sealRole = sealRole === null ? null : label(sealRole);
    this.keyTtlMs = keyTtlMs === null ? null : integer(keyTtlMs, 0, Number.MAX_SAFE_INTEGER);
  }

  get revision(): number {
    return this.current;
  }

  private live(key: string | null): Entry | undefined {
    if (key === null) return undefined;
    const entry = this.entries.findLast((e) => e.key === key);
    return entry !== undefined && (this.keyTtlMs === null || this.session.clock.now - entry.committedAt < this.keyTtlMs)
      ? entry : undefined;
  }

  /** Probe a live key without dispatching a read or advancing the clock. */
  committed(key: string | null): boolean {
    validateKey(key);
    return this.live(key) !== undefined;
  }

  async post(name: string, options: PostOptions): Promise<Entry> {
    const { subject, amount, actor = 0, key = null, expectedRevision = null, agent = "agent" } = options;
    integer(subject, 0, 255);
    integer(amount, 0, 1_000_000);
    integer(actor, 0, 255);
    validateKey(key);
    if (expectedRevision !== null) integer(expectedRevision, 0, 255);
    return this.write(name, agent, this.postRole, () => {
      if (expectedRevision !== null && expectedRevision !== this.current) {
        return Receipt.failed(new RevisionConflict(), false);
      }
      const existing = this.live(key);
      if (existing !== undefined) {
        if (existing.subject !== subject || existing.amount !== amount || existing.actor !== actor) {
          return Receipt.failed(new IdempotencyConflict(), false);
        }
        return new Receipt(existing, false);
      }
      return new Receipt(new Entry(this.entries.length + 1, key, subject, amount, actor,
        this.current + 1, this.session.clock.now), true);
    });
  }

  async reverse(name: string, entryId: number, { agent = "agent" }: OperationOptions = {}): Promise<Entry> {
    integer(entryId, Number.MIN_SAFE_INTEGER, Number.MAX_SAFE_INTEGER);
    return this.write(name, agent, this.reversalRole, () => {
      const entry = this.entries[entryId - 1];
      if (entry === undefined || entry.reversedAt !== null) return Receipt.failed(new AlreadyReversed(), false);
      return new Receipt(entry.withReversal(this.session.clock.now), true);
    });
  }

  private write(name: string, agent: string, role: string | null, prepare: () => Receipt<Entry>): Promise<Entry> {
    const check = (): Receipt<Entry> => {
      const result = prepare();
      if (result.committed) integer(this.current + 1, 0, 255);
      return result;
    };
    // At the limit a replay or conflict still fits. Check again after any delay or deferral.
    if (this.current === 255) check();
    return this.session.write(name, async () => {
      const result = check();
      if (result.committed) {
        const entry = result.value;
        this.entries[entry.id - 1] = entry;
        this.current++;
        if (role !== null) {
          this.session.observe(new Fact(role, {
            subject: entry.subject, value: entry.amount, revision: this.current, actor: entry.actor,
          }));
        }
      }
      return result;
    }, { agent });
  }

  seal(): void {
    if (this.sealRole !== null) this.session.observe(new Fact(this.sealRole));
  }

  replica(lagMs: number): ReplicaView {
    return new ReplicaView(this.session, this.entries, lagMs);
  }
}

/** Read immutable snapshots of the primary's history in virtual time. */
export class ReplicaView {
  /** @internal Constructed by SimLedger.replica. */
  constructor(
    private readonly session: Session,
    private readonly entries: readonly Entry[],
    private readonly lagMs: number,
  ) {
    integer(lagMs, 0, Number.MAX_SAFE_INTEGER);
  }

  async read(name: string, { subject = null, agent = "agent" }: ReplicaReadOptions = {}): Promise<readonly Entry[]> {
    if (subject !== null) integer(subject, 0, 255);
    return this.session.read(name, async () => {
      const threshold = this.session.clock.now - this.lagMs;
      return Object.freeze(this.entries
        .filter((e) => e.committedAt <= threshold && (subject === null || e.subject === subject))
        .map((e) => e.reversedAt !== null && e.reversedAt > threshold ? e.withReversal(null) : e));
    }, {
      agent,
      replacement: () => { throw new ValidationError("A replacement label cannot represent ledger entries"); },
    }) as Promise<readonly Entry[]>;
  }
}

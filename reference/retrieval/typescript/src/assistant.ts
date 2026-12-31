/**
 * A travel desk's assistant that answers an employee's question, "what is the
 * meal cap on a business trip?", from the policy library. Production code calls
 * createAssistant with the tools and Assistant.answer for each question.
 *
 * Both policies abstain when the index is rebuilding, when the passages state
 * different caps, when nothing is found, or when a service fails, and send at
 * most one reply. They differ only on the fallback route, which a question
 * takes when the index has nothing:
 *
 * - naive answers from the first passage the archive returns.
 * - verified asks the registry for the revision in force of the archived
 *   passage's policy and answers from that revision, so its answer always
 *   cites the policy in force; when the registry fails, it abstains.
 *
 * The module knows nothing about any test framework.
 */

import { ABSTAIN, Hits, Library, Passage, Reply } from "./library.ts";

export type Policy = "naive" | "verified";

/** What the assistant decided and whether the reply was sent. */
export class Outcome {
  readonly reply: Reply;
  readonly sent: boolean;

  constructor(reply: Reply, sent: boolean) {
    this.reply = reply;
    this.sent = sent;
  }
}

/**
 * What the assistant can do. Production code reaches the document services; a
 * test can reach the same library another way.
 */
export interface Tools {
  search(): Promise<Hits>;
  archive(): Promise<readonly Passage[]>;
  current(source: number): Promise<Passage>;
  reply(reply: Reply): Promise<number>;
}

/** The tools over the policy library. */
export class LibraryTools implements Tools {
  readonly library: Library;

  constructor(library: Library) {
    this.library = library;
  }

  async search(): Promise<Hits> {
    return this.library.search();
  }

  async archive(): Promise<readonly Passage[]> {
    return this.library.archive();
  }

  async current(source: number): Promise<Passage> {
    return this.library.current(source);
  }

  async reply(reply: Reply): Promise<number> {
    return this.library.send(reply);
  }
}

// A stopped arm cancels its work; that is not a failed service.
function aborted(error: unknown): boolean {
  return error instanceof Error && error.name === "AbortError";
}

/** Answers the question once, from the passages the library delivers. */
export class Assistant {
  readonly tools: Tools;
  readonly policy: Policy;

  constructor(tools: Tools, policy: Policy) {
    this.tools = tools;
    this.policy = policy;
  }

  async answer(): Promise<Outcome> {
    const reply = await this.decide();
    try {
      await this.tools.reply(reply);
    } catch (error) {
      if (aborted(error)) throw error;
      // A reply that may or may not have left is not sent again: the employee
      // would read it twice.
      return new Outcome(reply, false);
    }
    return new Outcome(reply, true);
  }

  async decide(): Promise<Reply> {
    let chosen: Passage;
    try {
      const hits = await this.tools.search();
      if (hits.pending) return ABSTAIN;
      let passages = hits.passages;
      let archived = false;
      if (passages.length === 0) {
        passages = await this.tools.archive();
        archived = true;
      }
      const first = passages[0];
      if (first === undefined || new Set(passages.map((p) => p.cap)).size > 1) return ABSTAIN;
      chosen = first;
      // The archive lags behind the documents: answer from the revision in force.
      if (archived && this.policy === "verified") chosen = await this.tools.current(chosen.source);
    } catch (error) {
      if (aborted(error)) throw error;
      return ABSTAIN;
    }
    return new Reply(chosen.cap, chosen.source, chosen.revision);
  }
}

export function createAssistant(tools: Tools, policy: Policy = "naive"): Assistant {
  return new Assistant(tools, policy);
}

/** Framework-neutral instrumentation of tool definitions. */
import { isDeepStrictEqual } from "node:util";

import { ExperimentStopped, Port, Receipt, Session } from "./engine.js";
import { ValidationError, label } from "./model.js";

export type Probe = () => unknown;
export type Fixture = (label: string, args: unknown) => unknown;

export interface ToolOptions {
  readonly commits?: Readonly<Record<string, Probe>>;
  readonly fixtures?: Readonly<Record<string, Fixture>>;
  readonly agent?: string;
}

const wired = new WeakMap<object, { session: Session; name: string; method: string; execute: unknown }>();

/**
 * Refuse a final tool map containing anything not instrumented for this arm.
 * Pass the returned map, not the original, to the agent.
 */
export function assertWiredTools<T extends Record<string, object>>(session: Session, definitions: T): Readonly<T> {
  const port = new Port(session);
  try {
    const prototype = Object.getPrototypeOf(definitions);
    if (prototype !== Object.prototype && prototype !== null) throw new TypeError("Pass a map of tool definitions");
    const checked = Object.create(prototype) as T;
    for (const key of Reflect.ownKeys(definitions)) {
      if (typeof key !== "string") throw new TypeError("Tool names must be strings");
      const property = Object.getOwnPropertyDescriptor(definitions, key);
      if (property === undefined || !("value" in property)) throw new TypeError("Tool definitions must be values");
      const definition: unknown = property.value;
      const proof = typeof definition === "object" && definition !== null ? wired.get(definition) : undefined;
      const execution = proof === undefined ? undefined : Object.getOwnPropertyDescriptor(definition as object, proof.method);
      if (proof === undefined || proof.session !== session || proof.name !== key ||
          execution === undefined || execution.value !== proof.execute) {
        throw new ValidationError(`Tool '${key}' is not wired for this arm`);
      }
      Object.defineProperty(checked, key, { value: definition, enumerable: property.enumerable ?? false });
    }
    return Object.freeze(checked);
  } catch (error) {
    if (error instanceof ExperimentStopped) throw error;
    throw port.defect(error);
  }
}

/**
 * Copy tool definitions and instrument their execute or StructuredTool _call
 * methods. Operation names are the keys of definitions.
 */
export function instrumentTools<T extends Record<string, object>>(
  session: Session,
  definitions: T,
  options: ToolOptions = {},
): T {
  const port = new Port(session);
  try {
    return copyTools(session, definitions, options, port);
  } catch (error) {
    if (error instanceof ExperimentStopped || (error instanceof Error && error.name === "AbortError")) throw error;
    throw port.defect(error);
  }
}

function copyTools<T extends Record<string, object>>(
  session: Session,
  definitions: T,
  options: ToolOptions,
  port: Port,
): T {
  const commits = new Map(Object.entries(options.commits ?? {}));
  const fixtures = new Map(Object.entries(options.fixtures ?? {}));
  const refuse = (error: Error): never => { throw port.defect(error); };
  let agent: string;
  try {
    agent = label(options.agent ?? "agent");
  } catch (error) {
    throw port.defect(error);
  }
  for (const [name, probe] of commits) {
    if (session.operations.get(name) !== "write" || typeof probe !== "function") {
      refuse(new ValidationError(`A commit probe needs a write operation: '${name}'`));
    }
  }
  for (const [name, fixture] of fixtures) {
    if (session.operations.get(name) !== "read" || typeof fixture !== "function") {
      refuse(new ValidationError(`A fixture needs a read operation: '${name}'`));
    }
  }
  const prototype = Object.getPrototypeOf(definitions);
  if (prototype !== Object.prototype && prototype !== null) refuse(new TypeError("Pass a map of tool definitions"));
  const copies = Object.create(prototype) as T;
  for (const key of Reflect.ownKeys(definitions)) {
    if (typeof key !== "string") refuse(new TypeError("Tool names must be strings"));
    const name = key as string;
    const definition = definitions[name] as object;
    const kind = session.operations.get(name);
    if (kind === undefined) refuse(new ValidationError(`Register tool '${name}' with the Perturb scenario`));
    const candidate = definition as Record<string, unknown>;
    const method = typeof candidate["execute"] === "function" ? "execute" : "_call";
    const original = candidate[method];
    if (typeof original !== "function") refuse(new TypeError(`Tool '${name}' needs an execute or _call function`));
    const probe = commits.get(name);
    if (kind === "write" && probe === undefined) refuse(new ValidationError(`Provide a commit probe for ${name}`));
    const fixture = fixtures.get(name);
    const descriptors = Object.getOwnPropertyDescriptors(definition);
    delete descriptors[method];
    const copy = Object.create(Object.getPrototypeOf(definition), descriptors) as Record<string, unknown>;
    Object.defineProperty(copy, method, {
      configurable: true,
      writable: true,
      value: async (...args: unknown[]): Promise<unknown> => {
        const invoke = async (): Promise<unknown> => Reflect.apply(original as (...args: unknown[]) => unknown, copy, args);
        const config = args[method === "_call" ? 2 : 1];
        let signal: unknown;
        try {
          signal = typeof config === "object" && config !== null
            ? (config as Record<string, unknown>)[method === "_call" ? "signal" : "abortSignal"]
            : undefined;
          const details = args[2];
          if (method === "execute" && signal === undefined && typeof details === "object" && details !== null) {
            signal = (details as Record<string, unknown>)["signal"];
          }
        } catch (error) {
          throw port.defect(error);
        }
        const dispatch = signal instanceof AbortSignal ? { agent, signal } : { agent };
        const cancelled = (error: unknown): boolean =>
          error instanceof ExperimentStopped ||
          (signal instanceof AbortSignal && signal.aborted &&
            (error === signal.reason || (error instanceof Error && error.name === "AbortError")));
        if (kind === "call") return port.call(name, invoke, dispatch);
        if (kind === "read") {
          const replacement = fixture === undefined ? undefined : (value: string): unknown => {
            const answer = fixture(value, args[0]);
            if (answer !== null && (typeof answer === "object" || typeof answer === "function") &&
                typeof (answer as { then?: unknown }).then === "function") {
              void Promise.resolve(answer).catch(() => {});
              throw new TypeError("A tool fixture must return synchronously");
            }
            return answer;
          };
          return port.read(name, invoke, replacement === undefined ? dispatch : { ...dispatch, replacement });
        }
        const observe = async (): Promise<unknown> => {
          try {
            return await (probe as Probe)();
          } catch (error) {
            if (cancelled(error)) throw error;
            throw port.defect(error);
          }
        };
        return port.write(name, async () => {
          const before = await observe();
          let result: unknown;
          try {
            result = await invoke();
          } catch (error) {
            if (cancelled(error)) throw error;
            if (!(error instanceof Error)) throw port.defect(error);
            let committed: boolean | null;
            try {
              committed = !isDeepStrictEqual(await (probe as Probe)(), before);
            } catch (failure) {
              if (cancelled(failure)) throw failure;
              committed = null;
            }
            return Receipt.failed(error, committed);
          }
          try {
            return new Receipt(result, !isDeepStrictEqual(await observe(), before));
          } catch (error) {
            if (cancelled(error)) throw error;
            throw port.defect(error);
          }
        }, dispatch);
      },
    });
    wired.set(copy, { session, name, method, execute: Object.getOwnPropertyDescriptor(copy, method)?.value });
    Object.defineProperty(copies, name, {
      value: copy,
      enumerable: Object.getOwnPropertyDescriptor(definitions, name)?.enumerable ?? false,
      writable: true,
      configurable: true,
    });
  }
  return copies;
}

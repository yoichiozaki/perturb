/** Framework-neutral instrumentation of tool definitions. */
import { isDeepStrictEqual } from "node:util";

import { ExperimentStopped, Injected, Port, Receipt, Session } from "./engine.js";
import type { Answers, Wiring } from "./harness.js";
import { ValidationError, label } from "./model.js";

export type Probe = () => unknown;
export type Fixture = (label: string, args: unknown) => unknown;

export interface ToolOptions {
  readonly commits?: Readonly<Record<string, Probe>>;
  readonly fixtures?: Readonly<Record<string, Fixture>>;
  readonly agent?: string;
}

type AsyncToolMethod<Method> = Method extends (...args: infer Args) => infer Result
  ? (...args: Args) => Promise<Awaited<Result>>
  : Method;

type InstrumentedDefinition<Definition> = Definition extends { execute: infer Method }
  ? Omit<Definition, "execute"> & { execute: AsyncToolMethod<Method> }
  : Definition extends { _call: infer Method }
    ? Omit<Definition, "_call"> & { _call: AsyncToolMethod<Method> }
    : Definition;

export type InstrumentedTools<T extends Record<string, object>> = {
  [Name in keyof T]: InstrumentedDefinition<T[Name]>;
};

const wired = new WeakMap<object, { session: Session; name: string; method: string; execute: unknown }>();
/** The instrumented methods, which a spread of a wired definition takes along. */
const wrappers = new WeakSet<object>();

function optionEntries(value: unknown, name: string): Map<string, unknown> {
  if (value === undefined) return new Map();
  if (typeof value !== "object" || value === null) {
    throw new TypeError(`Tool ${name} must be a plain object`);
  }
  const container = value as object;
  const prototype = Object.getPrototypeOf(container);
  if (prototype !== Object.prototype && prototype !== null) {
    throw new TypeError(`Tool ${name} must be a plain object`);
  }
  const entries = new Map<string, unknown>();
  for (const key of Reflect.ownKeys(container)) {
    if (typeof key !== "string") throw new TypeError(`Tool ${name} keys must be strings`);
    const descriptor = Object.getOwnPropertyDescriptor(container, key) as PropertyDescriptor;
    if (descriptor === undefined || !("value" in descriptor)) {
      throw new TypeError(`Tool ${name} entries must be values`);
    }
    entries.set(key as string, descriptor.value);
  }
  return entries;
}

function functionKind(fn: Function): string | undefined {
  const prototype = Object.getPrototypeOf(fn) as { constructor?: { name?: unknown } } | null;
  const constructor = prototype?.constructor;
  return typeof constructor?.name === "string" ? constructor.name : undefined;
}

function withArmSignal(args: unknown[], method: string, signal: AbortSignal): unknown[] {
  const replace = (value: unknown, key: string): object => {
    const descriptors: PropertyDescriptorMap = typeof value === "object" && value !== null
      ? Object.getOwnPropertyDescriptors(value)
      : {};
    descriptors[key] = { value: signal, writable: true, enumerable: true, configurable: true };
    return Object.create(
      typeof value === "object" && value !== null ? Object.getPrototypeOf(value) : Object.prototype,
      descriptors,
    ) as object;
  };
  const result = [...args];
  if (method === "_call") {
    result[2] = replace(args[2], "signal");
  } else {
    result[1] = replace(args[1], "abortSignal");
    const details = args[2];
    if (typeof details === "object" && details !== null && "signal" in details) {
      result[2] = replace(details, "signal");
    }
  }
  return result;
}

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

/** How wireTools offers the tools of one agent. */
export interface WireToolsOptions {
  /**
   * The agent of a multi-agent system that calls these tools, when it is not
   * the harness's agent; the capabilities show it and each call records it.
   */
  readonly agent?: string;
}

/**
 * Offer tool definitions to a harness arm and return them wired through it with
 * instrumentTools (ADR 0087). Build the framework's tools from the returned
 * map. The keys are the names the model calls, which a definition that has a
 * name must share, and the arm's commit probes and stale fixtures apply. While
 * the harness discovers the agent, the tools are the definitions themselves; a
 * definition that no arm could wire is refused then.
 *
 * When wireModel reads the agent's model, the calls of one answer that start
 * together run as one gather, whose order a search can change (ADR 0067). The
 * AI SDK, the OpenAI Agents SDK and LangChain pass each call's id to its tool.
 * A loop of your own can pass { toolCallId } after the input, as the AI SDK
 * does; without an id, a call is found by its tool and its input, which must
 * then be the model's arguments, parsed or as it wrote them.
 */
export function wireTools<E extends object, T extends Record<string, object>>(
  wiring: Wiring<E>,
  definitions: T,
  options: WireToolsOptions = {},
): InstrumentedTools<T> {
  if (Array.isArray(definitions)) throw new TypeError("Pass a map of tool definitions");
  wiring.offer(
    Reflect.ownKeys(definitions).map((key) => {
      const name = String(key);
      const definition = Reflect.get(definitions, key) as Record<string, unknown>;
      executor(name, definition);
      const own = definition["name"];
      if (typeof own === "string" && own !== name) {
        throw new ValidationError(`Tool '${name}' is '${own}' to its framework; key it by the name the model calls`);
      }
      const description = definition["description"];
      return {
        name,
        ...(typeof description === "string" ? { description } : {}),
        ...(options.agent !== undefined ? { agent: options.agent } : {}),
      };
    }),
  );
  for (const name of Object.getOwnPropertyNames(definitions)) wiring.answers.routed.add(name);
  if (wiring.discovering) return definitions as unknown as InstrumentedTools<T>;
  const wires: ToolOptions = {
    commits: wiring.probes(),
    fixtures: wiring.fixtures(),
    agent: options.agent ?? wiring.agent,
  };
  return instrumented(wiring.session, definitions, wires, wiring.answers);
}

/** The method that runs a definition: its execute, else its _call. */
function executor(name: string, definition: Record<string, unknown>): "execute" | "_call" {
  const method = typeof definition["execute"] === "function" ? "execute" : "_call";
  if (typeof definition[method] !== "function") {
    throw new TypeError(`Tool '${name}' needs an execute or _call function`);
  }
  if (functionKind(definition[method]) === "AsyncGeneratorFunction") {
    throw new TypeError(`Tool '${name}' must not stream`);
  }
  return method;
}

/**
 * Copy tool definitions and instrument their execute or StructuredTool _call
 * methods. Operation names are the keys of definitions.
 */
export function instrumentTools<T extends Record<string, object>>(
  session: Session,
  definitions: T,
  options: ToolOptions = {},
): InstrumentedTools<T> {
  return instrumented(session, definitions, options, null);
}

function instrumented<T extends Record<string, object>>(
  session: Session,
  definitions: T,
  options: ToolOptions,
  answers: Answers | null,
): InstrumentedTools<T> {
  const port = new Port(session);
  try {
    return copyTools(session, definitions, options, port, answers) as InstrumentedTools<T>;
  } catch (error) {
    if (error instanceof ExperimentStopped || (error instanceof Error && error.name === "AbortError")) throw error;
    throw port.defect(error);
  }
}

/** The id of the model's call that an execution answers, where its framework passes one. */
function callId(args: readonly unknown[], method: string): string | null {
  const member = (holder: unknown, key: string): unknown =>
    typeof holder === "object" && holder !== null ? (holder as Record<string, unknown>)[key] : undefined;
  const id =
    method === "_call"
      ? member(member(args[2], "toolCall"), "id")
      : (member(args[1], "toolCallId") ?? member(member(args[2], "toolCall"), "callId"));
  return typeof id === "string" ? id : null;
}

function copyTools<T extends Record<string, object>>(
  session: Session,
  definitions: T,
  options: ToolOptions,
  port: Port,
  answers: Answers | null,
): T {
  const commits = optionEntries(options.commits, "commits");
  const fixtures = optionEntries(options.fixtures, "fixtures");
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
    const method = executor(name, definition as Record<string, unknown>);
    const original = (definition as Record<string, unknown>)[method];
    if (wrappers.has(original as Function)) refuse(new ValidationError(`Tool '${name}' is already instrumented`));
    const probe = commits.get(name);
    if (kind === "write" && probe === undefined) refuse(new ValidationError(`Provide a commit probe for ${name}`));
    const fixture = fixtures.get(name) as Fixture | undefined;
    const descriptors = Object.getOwnPropertyDescriptors(definition) as PropertyDescriptorMap;
    // As visible as the definition's own, so that tool({ name, ...definition }) keeps it.
    const enumerable = descriptors[method]?.enumerable ?? false;
    delete descriptors[method];
    const copy = Object.create(Object.getPrototypeOf(definition), descriptors) as Record<string, unknown>;
    Object.defineProperty(copy, method, {
      configurable: true,
      enumerable,
      writable: true,
      value: async (...args: unknown[]): Promise<unknown> => {
        let held = false;
        const invoke = async (heldWrite = false): Promise<unknown> => {
          const result = await Reflect.apply(
            original as (...args: unknown[]) => unknown,
            definition,
            heldWrite ? withArmSignal(args, method, session.signal) : args,
          );
          if (result !== null && (typeof result === "object" || typeof result === "function") &&
              typeof (result as { [Symbol.asyncIterator]?: unknown })[Symbol.asyncIterator] === "function") {
            throw port.defect(new TypeError(`Tool '${name}' must not return an async iterable`));
          }
          return result;
        };
        const config = args[method === "_call" ? 2 : 1];
        let signal: unknown;
        let id: string | null;
        try {
          id = callId(args, method);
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
          (session.signal.aborted &&
            (error === session.signal.reason || (error instanceof Error && error.name === "AbortError"))) ||
          (signal instanceof AbortSignal && signal.aborted &&
            (error === signal.reason || (error instanceof Error && error.name === "AbortError")));
        const route = (): Promise<unknown> => {
          if (kind === "call") return port.call(name, invoke, dispatch);
          return kind === "read" ? reading() : writing();
        };
        const reading = (): Promise<unknown> => {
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
        };
        const observe = async (): Promise<unknown> => {
          try {
            return await (probe as Probe)();
          } catch (error) {
            if (cancelled(error)) throw error;
            throw port.defect(error);
          }
        };
        const action = async (): Promise<Receipt<unknown>> => {
          const before = await observe();
          session.signal.throwIfAborted();
          if (!held && signal instanceof AbortSignal) signal.throwIfAborted();
          let result: unknown;
          try {
            result = await invoke(held);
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
        };
        const writing = async (): Promise<unknown> => {
          try {
            return await port.write(name, action, dispatch);
          } catch (error) {
            if (error instanceof Injected && error.kind === "timeout") held = true;
            throw error;
          }
        };
        if (answers === null) return route();
        return answers.run(name, id, args[0], route, signal instanceof AbortSignal ? signal : null);
      },
    });
    const execute = Object.getOwnPropertyDescriptor(copy, method)?.value as Function;
    // The OpenAI Agents SDK names a tool without a name after its function.
    Object.defineProperty(execute, "name", { value: (original as Function).name, configurable: true });
    wired.set(copy, { session, name, method, execute });
    wrappers.add(execute);
    Object.defineProperty(copies, name, {
      value: copy,
      enumerable: Object.getOwnPropertyDescriptor(definitions, name)?.enumerable ?? false,
      writable: true,
      configurable: true,
    });
  }
  return copies;
}

/** Framework-neutral instrumentation of tool definitions. */
import { isDeepStrictEqual } from "node:util";

import { ExperimentStopped, Injected, Port, Receipt, Session } from "./engine.js";
import { HarnessError, type Answers, type Wiring } from "./harness.js";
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

const wired = new WeakMap<object, { session: Session; name: string; intact: () => boolean }>();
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

/** An own property's value, without running a getter. */
function own(holder: unknown, key: string): unknown {
  if (typeof holder !== "object" || holder === null) return undefined;
  return Object.getOwnPropertyDescriptor(holder, key)?.value;
}

/** A copy of source with functions or parts in place of its own, each as visible as what it replaces. */
function replaced(source: object, members: Readonly<Record<string, unknown>>): object {
  const descriptors = Object.getOwnPropertyDescriptors(source) as PropertyDescriptorMap;
  for (const [key, value] of Object.entries(members)) {
    // Visible, so that tool({ name, ...definition }) keeps it.
    const enumerable = descriptors[key]?.enumerable ?? false;
    descriptors[key] = { value, enumerable, configurable: true, writable: true };
  }
  return Object.create(Object.getPrototypeOf(source) as object | null, descriptors) as object;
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
      if (proof === undefined || proof.session !== session || proof.name !== key || !proof.intact()) {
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
      const { part } = executor(name, definition);
      const called = calledAs(definition, part);
      if (typeof called === "string" && called !== name) {
        throw new ValidationError(`Tool '${name}' is '${called}' to its framework; key it by the name the model calls`);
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
  const tools = instrumented(wiring.session, definitions, wires, wiring.answers);
  for (const name of Object.getOwnPropertyNames(definitions)) {
    watch(wiring, name, Reflect.get(definitions, name) as Record<string, unknown>);
  }
  return tools;
}

/** What stands in a definition while arms that wired it run: those arms, and how to put back what it replaced. */
interface Guard {
  readonly sessions: Set<Session>;
  readonly restore: () => void;
}
const guards = new WeakMap<object, Guard>();

/**
 * Until the agent's work in the arm ends, refuse a call of the functions that
 * wireTools was given: an agent that keeps them, instead of the tools it
 * returned, would run them where no fault reaches. A definition is an object
 * whose function is looked up when the tool is called, so the refusal stands in
 * its place; a frozen definition cannot be watched. A wired tool may use the
 * function of another within its own call. Arms that run at once can share a
 * definition, and then share its guard.
 */
function watch<E extends object>(wiring: Wiring<E>, name: string, definition: Record<string, unknown>): void {
  const { session } = wiring;
  const { part, methods } = executor(name, definition);
  for (const key of part === null ? methods : [part]) {
    const original = definition[key] as object;
    let guard = guards.get(original);
    if (guard === undefined) {
      const sessions = new Set<Session>();
      const stub = (fn: Function, receiver: object): Function => {
        const refuse = (...args: unknown[]): unknown => {
          if ([...sessions].some((arm) => arm.attempt !== null)) return Reflect.apply(fn, receiver, args);
          const error = new HarnessError(
            `The agent called the function of '${name}' that wireTools was given, which runs outside Perturb; ` +
              "build the agent on the tools that wireTools returned",
          );
          for (const arm of sessions) new Port(arm).defect(error);
          throw error;
        };
        return Object.defineProperty(refuse, "name", { value: fn.name, configurable: true });
      };
      const stubs = (): object =>
        Object.fromEntries(methods.map((method) => [method, stub(Reflect.get(original, method), original)]));
      const stand =
        part === null
          ? stub(original as Function, definition)
          : replaced(original, stubs() as Readonly<Record<string, unknown>>);
      const before = Object.getOwnPropertyDescriptor(definition, key);
      const shape = before ?? { configurable: true, enumerable: false, writable: true };
      if (!("writable" in shape) || !Reflect.defineProperty(definition, key, { ...shape, value: stand })) continue;
      const restore = (): void => {
        if (before === undefined) Reflect.deleteProperty(definition, key);
        else Reflect.defineProperty(definition, key, before);
      };
      guard = { sessions, restore };
      guards.set(stand, guard);
    }
    const { sessions, restore } = guard;
    sessions.add(session);
    wiring.undo.push(() => {
      sessions.delete(session);
      if (sessions.size === 0) restore();
    });
  }
}

/** The name that the model calls a definition by, where it states one. */
function calledAs(definition: Record<string, unknown>, part: Executor["part"]): unknown {
  // A built-in tool goes by its type, which the AI SDK's OpenAI provider writes as openai.<type>.
  const { type, id } = definition;
  if (part !== null) return type;
  const builtIn = type === "provider" && typeof id === "string" ? /^openai\.(?!custom$)(.+)$/.exec(id)?.[1] : undefined;
  return builtIn ?? definition["name"];
}

/** The functions that run a definition: its own, or those of the part that its host gave a built-in tool. */
interface Executor {
  readonly part: "shell" | "editor" | null;
  readonly methods: readonly string[];
}

const PLAIN: readonly Executor[] = [
  { part: null, methods: ["execute"] },
  { part: null, methods: ["_call"] },
];
/**
 * The built-in tools of the OpenAI Agents SDK that the agent's host runs, by
 * their type. The SDK calls these methods and tells the model what they throw.
 */
const BUILT_IN: Readonly<Record<string, Executor>> = {
  shell: { part: "shell", methods: ["run"] },
  apply_patch: { part: "editor", methods: ["createFile", "updateFile", "deleteFile"] },
};
/** Why a tool has no function that can be wired, by its type, and what to do with it. */
const REFUSED: Readonly<Record<string, string>> = {
  function:
    "is already built by the OpenAI Agents SDK, which hides its function and the errors it raises; pass its options " +
    "to wireTools and build it from the result, as tool({ name, ...options }), or state it with wiring.offer",
  computer:
    "runs several actions in one call and shows the model no error, so no fault can act on it; " +
    "state it with wiring.offer",
  shell: "runs at the model's provider, within the model's answer; give it to the agent as it is, not to wireTools",
  hosted_tool:
    "runs at the model's provider, within the model's answer; give it to the agent as it is, not to wireTools",
};

/** Where a definition keeps the functions that run it. */
function executor(name: string, definition: Record<string, unknown>): Executor {
  // The AI SDK marks a tool that the provider runs.
  const hosted = definition["type"] === "provider" && definition["isProviderExecuted"] === true;
  const type = hosted ? "hosted_tool" : typeof definition["type"] === "string" ? definition["type"] : "";
  const holder = (part: Executor["part"]): Record<string, unknown> =>
    (part === null ? definition : (definition[part] ?? {})) as Record<string, unknown>;
  const builtIn = Object.hasOwn(BUILT_IN, type) ? [BUILT_IN[type] as Executor] : [];
  const found = [...PLAIN, ...builtIn].find(({ part, methods }) =>
    methods.every((method) => typeof holder(part)[method] === "function"),
  );
  if (found === undefined) {
    const built = type !== "function" || typeof definition["invoke"] === "function";
    const why = built && Object.hasOwn(REFUSED, type) ? REFUSED[type] : null;
    throw new TypeError(
      `Tool '${name}' ${why ?? "needs an execute or _call function; state a tool that has none with wiring.offer"}`,
    );
  }
  for (const method of found.methods) {
    if (functionKind(holder(found.part)[method] as Function) === "AsyncGeneratorFunction") {
      throw new TypeError(`Tool '${name}' must not stream`);
    }
  }
  return found;
}

/**
 * Copy tool definitions and instrument their execute or StructuredTool _call
 * methods. Operation names are the keys of definitions. Of the built-in tools
 * of the OpenAI Agents SDK, a local shell is instrumented through its shell's
 * run, and an apply_patch tool through its editor's methods.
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
    const { part, methods } = executor(name, definition as Record<string, unknown>);
    const holder = (part === null ? definition : Reflect.get(definition, part)) as Record<string, unknown>;
    if (methods.some((method) => wrappers.has(holder[method] as Function))) {
      refuse(new ValidationError(`Tool '${name}' is already instrumented`));
    }
    const probe = commits.get(name);
    if (kind === "write" && probe === undefined) refuse(new ValidationError(`Provide a commit probe for ${name}`));
    const fixture = fixtures.get(name) as Fixture | undefined;
    const wrap = (method: string): Function => {
      const original = holder[method];
      const execute = async (...args: unknown[]): Promise<unknown> => {
        let held = false;
        const invoke = async (heldWrite = false): Promise<unknown> => {
          const result = await Reflect.apply(
            original as (...args: unknown[]) => unknown,
            holder,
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
      };
      // The OpenAI Agents SDK names a tool without a name after its function.
      Object.defineProperty(execute, "name", { value: (original as Function).name, configurable: true });
      wrappers.add(execute);
      return execute;
    };
    const executes = Object.fromEntries(methods.map((method) => [method, wrap(method)]));
    const held = replaced(holder, executes);
    const copy = part === null ? held : replaced(definition, { [part]: held });
    const intact = (): boolean =>
      (part === null ? copy : own(copy, part)) === held &&
      methods.every((method) => own(held, method) === executes[method]);
    wired.set(copy, { session, name, intact });
    Object.defineProperty(copies, name, {
      value: copy,
      enumerable: Object.getOwnPropertyDescriptor(definitions, name)?.enumerable ?? false,
      writable: true,
      configurable: true,
    });
  }
  return copies;
}

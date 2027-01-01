/**
 * What the wire adapters share: endpoints, JSON-RPC bodies read and written
 * alike in every runtime, and the reading of a response (ADR 0051). The fetch,
 * MCP and A2A adapters import these helpers and nothing from each other. This
 * module imports only Node.js and the core, so it adds no package to any
 * adapter, and it is internal: the package exports none of it.
 */

// The pieces of an endpoint. An MCP session belongs to its endpoint, and an A2A
// request reaches an agent at its endpoint. The three SDKs compute it by the
// same steps, so that they agree on which URLs are one endpoint whatever their
// URL libraries keep or rewrite.
export const UNRESERVED = new Set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~");

export const PATH_CHARACTERS = new Set([...UNRESERVED, ..."!$&'()*+,;=:@/"]);

export const HEX = /^[0-9a-fA-F]{2}$/;

export const IPV4_PART: Readonly<Record<8 | 10 | 16, RegExp>> = { 16: /^[0-9a-f]+$/, 8: /^[0-7]+$/, 10: /^[0-9]+$/ };

/** RFC 3986 section 5.2.4 dot-segment removal. */
export function withoutDots(path: string): string {
  let input = path;
  const out: string[] = [];
  while (input) {
    if (input.startsWith("../")) input = input.slice(3);
    else if (input.startsWith("./")) input = input.slice(2);
    else if (input.startsWith("/./")) input = "/" + input.slice(3);
    else if (input === "/.") input = "/";
    else if (input.startsWith("/../")) {
      input = "/" + input.slice(4);
      out.pop();
    } else if (input === "/..") {
      input = "/";
      out.pop();
    } else if (input === "." || input === "..") input = "";
    else {
      const end = input.startsWith("/") ? input.indexOf("/", 1) : input.indexOf("/");
      if (end === -1) {
        out.push(input);
        input = "";
      } else {
        out.push(input.slice(0, end));
        input = input.slice(end);
      }
    }
  }
  return out.join("");
}

/** A code point as UTF-8, a lone surrogate as the three bytes that encode its value. */
export function utf8(point: number): number[] {
  if (point < 0x80) return [point];
  if (point < 0x800) return [0xc0 | (point >> 6), 0x80 | (point & 0x3f)];
  if (point < 0x10000) return [0xe0 | (point >> 12), 0x80 | ((point >> 6) & 0x3f), 0x80 | (point & 0x3f)];
  return [
    0xf0 | (point >> 18),
    0x80 | ((point >> 12) & 0x3f),
    0x80 | ((point >> 6) & 0x3f),
    0x80 | (point & 0x3f),
  ];
}

/**
 * A path normalized as RFC 3986 section 6.2.2 says: an escape of an
 * unreserved character decoded and every other escape in upper case, every
 * other character outside the path's set escaped as UTF-8, and the dot
 * segments removed; then without a trailing slash.
 */
export function normalized(path: string): string {
  const points = Array.from(path);
  let out = "";
  let i = 0;
  while (i < points.length) {
    const c = points[i] as string;
    const pair = points.slice(i + 1, i + 3).join("");
    if (c === "%" && i + 2 < points.length && HEX.test(pair)) {
      const byte = String.fromCharCode(parseInt(pair, 16));
      out += UNRESERVED.has(byte) ? byte : `%${pair.toUpperCase()}`;
      i += 3;
      continue;
    }
    if (PATH_CHARACTERS.has(c)) out += c;
    else {
      for (const byte of utf8(c.codePointAt(0) as number)) {
        out += `%${byte.toString(16).toUpperCase().padStart(2, "0")}`;
      }
    }
    i += 1;
  }
  return withoutDots(out).replace(/\/+$/, "");
}

/**
 * The dotted address that a host of one to four parts denotes, read as .NET's
 * Uri reads it: each part decimal, octal after a leading zero or hexadecimal
 * after 0x, every part but the last at most 255 and the last filling the bytes
 * that remain; otherwise null, for a name.
 */
export function ipv4(host: string): string | null {
  const pieces = host.split(".");
  if (pieces.length > 4) return null;
  const numbers: number[] = [];
  for (const piece of pieces) {
    let digits: string;
    let base: 8 | 10 | 16;
    if (piece.startsWith("0x")) [digits, base] = [piece.slice(2), 16];
    else if (piece.length > 1 && piece.startsWith("0")) [digits, base] = [piece.slice(1), 8];
    else [digits, base] = [piece, 10];
    // More than 10 decimal digits exceed any address.
    if (!IPV4_PART[base].test(digits) || (base === 10 && digits.length > 10)) return null;
    numbers.push(Number(BigInt(`${base === 16 ? "0x" : base === 8 ? "0o" : ""}${digits}`)));
  }
  const last = numbers.pop() as number;
  if (numbers.some((n) => n > 255) || last >= 256 ** (4 - numbers.length)) return null;
  const value = numbers.reduce((sum, n, i) => sum + n * 256 ** (3 - i), last);
  return [value >>> 24, (value >>> 16) & 255, (value >>> 8) & 255, value & 255].join(".");
}

/** The four bytes of an address that Python's IPv4Address reads: four decimal parts, without leading zeros. */
export function octets(text: string): number[] | null {
  const parts = text.split(".");
  if (parts.length !== 4) return null;
  const bytes = parts.map((part) => (/^(0|[1-9][0-9]{0,2})$/.test(part) ? Number(part) : 256));
  return bytes.every((byte) => byte <= 255) ? bytes : null;
}

/** The eight groups of an IPv6 address without a zone, as Python's IPv6Address reads it; otherwise null. */
export function hextets(text: string): number[] | null {
  const parts = text.split(":");
  if (parts.length < 3) return null;
  if ((parts[parts.length - 1] as string).includes(".")) {
    const tail = octets(parts.pop() as string);
    if (tail === null) return null;
    const [a, b, c, d] = tail as [number, number, number, number];
    parts.push(((a << 8) | b).toString(16), ((c << 8) | d).toString(16));
  }
  if (parts.length > 9) return null;
  // The empty part between the ends marks "::", which stands for the groups that are missing.
  let skip = -1;
  for (let i = 1; i < parts.length - 1; i += 1) {
    if (parts[i] !== "") continue;
    if (skip !== -1) return null;
    skip = i;
  }
  let high = parts.length;
  let low = 0;
  if (skip !== -1) {
    [high, low] = [skip, parts.length - skip - 1];
    if (parts[0] === "" && --high > 0) return null;
    if (parts[parts.length - 1] === "" && --low > 0) return null;
  }
  const missing = 8 - high - low;
  if (skip === -1 ? missing !== 0 : missing < 1) return null;
  const groups = [...parts.slice(0, high), ...Array<string>(missing).fill("0"), ...parts.slice(parts.length - low)];
  return groups.every((group) => /^[0-9a-fA-F]{1,4}$/.test(group)) ? groups.map((group) => parseInt(group, 16)) : null;
}

/**
 * An IPv6 address as Python's ipaddress writes it: an IPv4-mapped address with
 * its dotted tail, any other with the longest run of two or more zero groups,
 * the first of equal runs, written "::".
 */
export function canonical(groups: readonly number[]): string {
  const [g6, g7] = [groups[6] as number, groups[7] as number];
  if (groups.slice(0, 5).every((g) => g === 0) && groups[5] === 0xffff) {
    return `::ffff:${g6 >> 8}.${g6 & 255}.${g7 >> 8}.${g7 & 255}`;
  }
  let [start, length] = [-1, 0];
  for (let i = 0, run = 0; i < 8; i += 1) {
    run = groups[i] === 0 ? run + 1 : 0;
    if (run > length) [start, length] = [i - run + 1, run];
  }
  const words = groups.map((g) => g.toString(16));
  if (length < 2) return words.join(":");
  return `${words.slice(0, start).join(":")}::${words.slice(start + length).join(":")}`;
}

/**
 * Whether urlsplit accepts host in brackets: an IPvFuture literal, or an IPv6
 * address, with a zone or without, that is not an IPv4 address.
 */
export function bracketable(host: string): boolean {
  if (host.startsWith("v")) return /^v[a-fA-F0-9]+\.[^\n]+$/.test(host);
  if (octets(host) !== null) return false;
  const [address, zoned, zone] = partition(host, "%");
  return !(zoned && (zone === "" || zone.includes("%"))) && hextets(address) !== null;
}

/** text before and after the first sep, and whether sep occurs, as Python's str.partition. */
export function partition(text: string, sep: string): [string, boolean, string] {
  const at = text.indexOf(sep);
  return at === -1 ? [text, false, ""] : [text.slice(0, at), true, text.slice(at + sep.length)];
}

export const ASCII = /^[\u0000-\u007f]*$/;

export interface Split {
  readonly scheme: string;
  readonly netloc: string;
  readonly path: string;
}

/** A URL's scheme, authority and path, as Python 3.12's urlsplit reads them; null where it raises. */
export function split(url: string): Split | null {
  let rest = url.replace(/^[\u0000-\u0020]+/, "").replace(/[\t\r\n]/g, "");
  let scheme = "";
  const colon = rest.indexOf(":");
  if (colon > 0 && /^[A-Za-z][A-Za-z0-9+.-]*$/.test(rest.slice(0, colon))) {
    scheme = rest.slice(0, colon).toLowerCase();
    rest = rest.slice(colon + 1);
  }
  let netloc = "";
  if (rest.startsWith("//")) {
    const end = rest.slice(2).search(/[/?#]/);
    [netloc, rest] = end === -1 ? [rest.slice(2), ""] : [rest.slice(2, end + 2), rest.slice(end + 2)];
    if (netloc.includes("[") !== netloc.includes("]")) return null;
    if (!ASCII.test(netloc)) {
      // A character that NFKC turns into a delimiter, as IDNA would.
      const plain = netloc.replace(/[@:#?]/g, "");
      const normal = plain.normalize("NFKC");
      if (normal !== plain && /[/?#@:]/.test(normal)) return null;
    }
  }
  return { scheme, netloc, path: partition(partition(rest, "#")[0], "?")[0] };
}

/** Whether the request's own signal aborted it. */
export function aborted(input: string | URL | Request, init: RequestInit | undefined): boolean {
  const signal = init?.signal ?? (input instanceof Request ? input.signal : null);
  return signal?.aborted === true;
}

/**
 * The error that fetch gives for a connection that closed, before the answer
 * or in the middle of its body: a TypeError in fetch's own words, whose cause
 * is the socket's error. A client may decide by either whether to send the
 * request again: LangChain reads the words, the Vercel AI SDK the code of the
 * cause. The cause's own words say what Perturb did.
 */
export function disconnected(when: "before" | "halfway", did: string): TypeError {
  const socket = { name: "SocketError", code: "UND_ERR_SOCKET" };
  const cause = Object.assign(new Error(`Perturb ${did}: other side closed`), socket);
  return new TypeError(when === "before" ? "fetch failed" : "terminated", { cause });
}

/** The bytes of a request's body, and the init that sends the same body again. */
export async function read(
  input: string | URL | Request,
  init: RequestInit | undefined,
): Promise<[Uint8Array, RequestInit | undefined]> {
  const body = init?.body;
  if (body === undefined || body === null) {
    if (input instanceof Request) return [new Uint8Array(await input.clone().arrayBuffer()), init];
    return [new Uint8Array(), init];
  }
  if (body instanceof ReadableStream) {
    const [mine, theirs] = body.tee();
    const bytes = new Uint8Array(await new Response(mine).arrayBuffer());
    return [bytes, { ...init, body: theirs, duplex: "half" } as RequestInit];
  }
  return [new Uint8Array(await new Response(body).arrayBuffer()), init];
}

// The statuses whose response has no body, of those a Response can have.
export const BODILESS: ReadonlySet<number> = new Set([204, 205, 304]);

export const DROPPED: ReadonlySet<string> = new Set(["content-length", "content-encoding", "transfer-encoding"]);

// The fields that belong to one connection (RFC 9110, section 7.6.1, and the
// hop-by-hop fields of RFC 2616, section 13.5.1), and the length, which a
// copy's body states again.
const HOP: ReadonlySet<string> = new Set([
  "connection",
  "content-length",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "proxy-connection",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
]);

/**
 * The fields of a copy of a request, for the completion of a late write (ADR
 * 0064): the request's fields without those that belong to one connection or
 * that its Connection field names. The client stopped waiting for the request
 * long ago, so the copy goes apart from the exchange that the client ended.
 */
export function detached(headers: Headers): Headers {
  const named = new Set(
    (headers.get("connection") ?? "")
      .split(",")
      .map((token) => token.trim().toLowerCase())
      .filter((token) => token !== ""),
  );
  const copy = new Headers();
  for (const [name, value] of headers) {
    if (!HOP.has(name) && !named.has(name)) copy.append(name, value);
  }
  return copy;
}

/** The response, read whole and readable again by the client. */
export async function whole(response: Response): Promise<Response> {
  const body = new Uint8Array(await response.arrayBuffer());
  // The body is decoded and complete.
  const headers = new Headers();
  for (const [name, value] of response.headers) {
    if (!DROPPED.has(name)) headers.append(name, value);
  }
  return new Response(BODILESS.has(response.status) ? null : body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

/**
 * value as Python's json.dumps(value, separators=(",", ":")) writes it, in
 * ASCII: a number that is a safe integer as an integer and any other as
 * Python writes a float.
 */
export function compact(value: unknown): string {
  if (value === null || value === undefined) return "null";
  if (typeof value === "boolean") return String(value);
  if (typeof value === "number") return Number.isSafeInteger(value) ? String(value) : float(value);
  if (typeof value === "bigint") return value.toString();
  if (typeof value === "string") return quoted(value);
  if (SOURCE.isRawJSON(value)) return (value as { rawJSON: string }).rawJSON;
  if (Array.isArray(value)) return `[${value.map(compact).join(",")}]`;
  return `{${Object.entries(value as object)
    .map(([key, item]) => `${quoted(key)}:${compact(item)}`)
    .join(",")}}`;
}

export function quoted(text: string): string {
  let out = '"';
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i] as string;
    const code = text.charCodeAt(i);
    if (ch === '"') out += '\\"';
    else if (ch === "\\") out += "\\\\";
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (ch === "\b") out += "\\b";
    else if (ch === "\f") out += "\\f";
    else if (code >= 0x20 && code <= 0x7e) out += ch;
    else out += `\\u${code.toString(16).padStart(4, "0")}`;
  }
  return `${out}"`;
}

/** A double as Python's repr writes it, NaN and the infinities as its json writes them. */
export function float(x: number): string {
  if (Number.isNaN(x)) return "NaN";
  if (!Number.isFinite(x)) return x > 0 ? "Infinity" : "-Infinity";
  const [mantissa, power] = x.toExponential().split("e") as [string, string];
  const sign = mantissa.startsWith("-") ? "-" : "";
  const digits = mantissa.replace("-", "").replace(".", "");
  const exponent = Number(power);
  if (exponent < -4 || exponent >= 16) {
    const fraction = digits.length > 1 ? `.${digits.slice(1)}` : "";
    const scale = `${exponent < 0 ? "-" : "+"}${String(Math.abs(exponent)).padStart(2, "0")}`;
    return `${sign}${digits[0]}${fraction}e${scale}`;
  }
  if (exponent < 0) return `${sign}0.${"0".repeat(-exponent - 1)}${digits}`;
  const whole = digits.slice(0, exponent + 1).padEnd(exponent + 1, "0");
  return `${sign}${whole}.${digits.slice(exponent + 1) || "0"}`;
}

export function method(message: unknown): string | null {
  const value = isObject(message) ? message["method"] : undefined;
  return typeof value === "string" ? value : null;
}

// A request or answer nested deeper than this is not read, in any SDK. A failed
// A2A task's history holds the message two levels deeper than the request does,
// so the SDKs parse and write every echo with their defaults.
export const DEPTH = 64;

// CPython writes no integer of more than this many digits by default.
export const DIGITS = 4300;

export type JsonObject = Record<string, unknown>;

export const SOURCE = JSON as unknown as {
  rawJSON(text: string): unknown;
  isRawJSON(value: unknown): boolean;
};

/** A number that Python reads but cannot write back. */
export const UNWRITABLE: unique symbol = Symbol("unwritable");

export function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value) && !SOURCE.isRawJSON(value);
}

/**
 * Bytes as Python's UTF-8 decoder reads them with surrogateescape: each byte
 * that does not begin a valid sequence stands for the lone surrogate U+DC00
 * plus its value.
 */
export function decode(bytes: Uint8Array): string {
  let out = "";
  let i = 0;
  while (i < bytes.length) {
    const b = bytes[i] as number;
    let point = -1;
    let size = 1;
    if (b < 0x80) point = b;
    else if (b >= 0xc2 && b <= 0xdf) {
      const c = bytes[i + 1];
      if (c !== undefined && c >= 0x80 && c <= 0xbf) [point, size] = [((b & 0x1f) << 6) | (c & 0x3f), 2];
    } else if (b >= 0xe0 && b <= 0xef) {
      const c = bytes[i + 1];
      const d = bytes[i + 2];
      const low = b === 0xe0 ? 0xa0 : 0x80;
      const high = b === 0xed ? 0x9f : 0xbf;
      if (c !== undefined && d !== undefined && c >= low && c <= high && d >= 0x80 && d <= 0xbf) {
        [point, size] = [((b & 0x0f) << 12) | ((c & 0x3f) << 6) | (d & 0x3f), 3];
      }
    } else if (b >= 0xf0 && b <= 0xf4) {
      const c = bytes[i + 1];
      const d = bytes[i + 2];
      const e = bytes[i + 3];
      const low = b === 0xf0 ? 0x90 : 0x80;
      const high = b === 0xf4 ? 0x8f : 0xbf;
      if (
        c !== undefined &&
        d !== undefined &&
        e !== undefined &&
        c >= low &&
        c <= high &&
        d >= 0x80 &&
        d <= 0xbf &&
        e >= 0x80 &&
        e <= 0xbf
      ) {
        [point, size] = [((b & 0x07) << 18) | ((c & 0x3f) << 12) | ((d & 0x3f) << 6) | (e & 0x3f), 4];
      }
    }
    out += point === -1 ? String.fromCharCode(0xdc00 + b) : String.fromCodePoint(point);
    i += size;
  }
  return out;
}

/** A body that a reader refuses: not the JSON, or not the result, that it expects. */
export class Unreadable extends Error {}

export const NUMBER = /(-?(?:0|[1-9][0-9]*))(\.[0-9]+)?([eE][-+]?[0-9]+)?/y;

export const ESCAPES: Readonly<Record<string, string>> = {
  '"': '"',
  "\\": "\\",
  "/": "/",
  b: "\b",
  f: "\f",
  n: "\n",
  r: "\r",
  t: "\t",
};

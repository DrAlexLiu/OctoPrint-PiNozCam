// The request target, decided once. The Worker takes the raw path from
// request.url (the URL parser would resolve %2e segments and hide them), looks
// only at its first segment, and hands the rest (for a printer at the root:
// all of it) to the board exactly as received.
import { isPrinterName } from "../../shared/names.ts";

export type Route =
  | { kind: "bad" }
  | { kind: "not_found" }
  // /__board/<printer>/ : a board link; /__board/<printer>/data/ : its data link (datalink.ts).
  | { kind: "board" | "data"; printer: string }
  // /__pz/v2/<endpoint> : a management call from the plugin.
  | { kind: "manage"; endpoint: string }
  // /<printer> (rest null: no trailing slash) or /<printer>/... (rest starts with "/").
  | { kind: "printer"; printer: string; rest: string | null }
  // Any other path, on a gateway with a printer at the root.
  | { kind: "root"; rest: string };

export interface RawTarget {
  path: string;
  // Everything after "?", or null when the URL has no "?".
  query: string | null;
}

const TARGET = /^[A-Za-z][A-Za-z0-9+.-]*:\/\/[^/?#]*([^?#]*)(?:\?([^#]*))?/;

export function rawTarget(url: string): RawTarget {
  const m = TARGET.exec(url);
  const path = m?.[1] ?? "";
  return { path: path.startsWith("/") ? path : "/" + path, query: m?.[2] ?? null };
}

// A dot segment in any spelling (".", "..", "%2e", ".%2E", ...).
function dotSegment(segment: string): boolean {
  const d = segment.replace(/%2e/gi, ".");
  return d === "." || d === "..";
}

// `root`: the gateway has a printer at the root of its address (registry.ts).
export function parsePath(path: string, root = false): Route {
  const slash = path.indexOf("/", 1);
  if (slash > 0 || root) {
    // Only such a path reaches a board, so only there can an ambiguous
    // spelling matter: refuse it rather than guess.
    if (/\\|%5c|%00/i.test(path) || path.split("/").some(dotSegment)) return { kind: "bad" };
  }
  const first = slash > 0 ? path.slice(1, slash) : path.slice(1);
  const rest = slash > 0 ? path.slice(slash) : null;
  if (first === "__board") {
    const m = /^\/([^/]+)\/(data\/)?$/.exec(rest ?? "");
    return m && isPrinterName(m[1] as string) ? { kind: m[2] ? "data" : "board", printer: m[1] as string }
      : { kind: "not_found" };
  }
  if (first === "__pz") {
    const m = /^\/v2\/([a-z]+)$/.exec(rest ?? "");
    return m ? { kind: "manage", endpoint: m[1] as string } : { kind: "not_found" };
  }
  if (root) return { kind: "root", rest: path };
  // A literal printer name only: no escapes, no upper case, nothing reserved.
  if (!isPrinterName(first)) return { kind: "not_found" };
  return { kind: "printer", printer: first, rest };
}

// What the board gets as "path": the remainder plus the original query.
export function boardPath(rest: string, query: string | null): string {
  return query === null ? rest : rest + "?" + query;
}

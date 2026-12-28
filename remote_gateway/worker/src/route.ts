// What the Worker tells a printer's Durable Object about a request it routed
// and authenticated: one internal header, set after every client header with
// the gateway's prefixes was dropped (filter.ts), so a client cannot forge it.
export const ROUTE_HEADER = "x-pinozcam-route";
// Set on the object's answer to a request whose credentials it knows to be
// replaced: the Worker that let it in still runs the version before.
export const OUTDATED_HEADER = "x-pinozcam-outdated";
// Set on the object's answer to the right password from an address that has
// to wait (guard.ts): until when, in unix seconds.
export const WAIT_HEADER = "x-pinozcam-wait";

export type RouteMeta =
  // An authenticated client request; `path` is what the board gets. `view`:
  // it has no login but a signed camera address (view.ts). `note`: something
  // for the board's log. `from`: it got in by the password alone, and from
  // which address (guard.ts).
  | { kind: "client"; printer: string; install: string; credVersion: number; path: string; view?: true; note?: string;
    from?: string }
  // A board link whose key and installation matched the printer's record.
  | { kind: "board"; printer: string; install: string; credVersion: number };

export function readRoute(headers: Headers): RouteMeta | null {
  let m: unknown;
  try { m = JSON.parse(headers.get(ROUTE_HEADER) ?? ""); } catch { return null; }
  if (typeof m !== "object" || m === null) return null;
  const o = m as Record<string, unknown>;
  if (typeof o["printer"] !== "string" || typeof o["install"] !== "string" || typeof o["credVersion"] !== "number") {
    return null;
  }
  if (o["kind"] === "board") return o as RouteMeta;
  if (o["kind"] === "client" && typeof o["path"] === "string") return o as RouteMeta;
  return null;
}

// What of a client's request headers reaches a printer's board: no gateway
// credentials and no forwarding headers a client could forge (the board sets
// its own from "ip" and "host").
import { DROP, DROP_PREFIXES } from "./constants.ts";
import type { HeaderPairs } from "./protocol.ts";

function cookieName(part: string): string {
  const eq = part.indexOf("=");
  return (eq < 0 ? part : part.slice(0, eq)).trim();
}

// The Cookie header for OctoPrint: every gate cookie dropped (__Secure-pzgate-*,
// and an older gateway's __Host-pzgate), everything else kept in order. "" when
// nothing is left.
export function filterCookie(header: string): string {
  const keep: string[] = [];
  for (const raw of header.split(";")) {
    const part = raw.trim();
    if (!part) continue;
    const name = cookieName(part);
    if (name === "__Host-pzgate" || name.startsWith("__Secure-pzgate-")) continue;
    keep.push(part);
  }
  return keep.join("; ");
}

export function dropped(name: string): boolean {
  const k = name.toLowerCase();
  return DROP.has(k) || DROP_PREFIXES.some((p) => k.startsWith(p));
}

// Whether a header of the board's answer reaches the client. The gate cookie
// and the X-PiNozCam-* headers are the gateway's word: a plugin of OctoPrint
// must not end a login with them or make an address wait.
export function answers(name: string, value: string): boolean {
  const k = name.toLowerCase();
  return !DROP_PREFIXES.some((p) => k.startsWith(p)) && !(k === "set-cookie" && /^\s*__Secure-pzgate-/i.test(value));
}

export function boardHeaders(headers: Headers): HeaderPairs {
  const out: HeaderPairs = [];
  for (const [k, v] of headers) {
    if (dropped(k)) continue;
    if (k.toLowerCase() === "cookie") {
      const rest = filterCookie(v);
      if (rest) out.push([k, rest]);
    } else {
      out.push([k, v]);
    }
  }
  return out;
}

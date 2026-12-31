// What of a client's request headers reaches a printer's board: no gateway
// credentials, no forwarding headers a client could forge (the board sets its
// own from "ip" and "host"), and only this printer's OctoPrint session
// cookies.
import { DROP, DROP_PREFIXES } from "./constants.ts";
import type { At } from "./platform.ts";
import type { HeaderPairs } from "./protocol.ts";

const SESSION = /^(session|remember_token|csrf_token)_P\d+(_R.*)?$/;

function cookieName(part: string): string {
  const eq = part.indexOf("=");
  return (eq < 0 ? part : part.slice(0, eq)).trim();
}

// The Cookie header for this printer's OctoPrint: every gate cookie dropped (an
// older gateway's __Host-pzgate and every printer's __Secure-pzgate-*),
// OctoPrint session cookies kept only when their path suffix is this printer's
// (_R|<printer>), everything else kept in order. "" when nothing is left. A
// printer at the root is alone on this address, so all of them are its own;
// they have no path suffix there.
export function filterCookie(header: string, at: At): string {
  const own = at.root ? SESSION : new RegExp("^(session|remember_token|csrf_token)_P\\d+_R\\|" + at.printer + "$");
  const keep: string[] = [];
  for (const raw of header.split(";")) {
    const part = raw.trim();
    if (!part) continue;
    const name = cookieName(part);
    if (name === "__Host-pzgate" || name.startsWith("__Secure-pzgate-")) continue;
    if (SESSION.test(name) && !own.test(name)) continue;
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

export function boardHeaders(headers: Headers, at: At): HeaderPairs {
  const out: HeaderPairs = [];
  for (const [k, v] of headers) {
    if (dropped(k)) continue;
    if (k.toLowerCase() === "cookie") {
      const rest = filterCookie(v, at);
      if (rest) out.push([k, rest]);
    } else {
      out.push([k, v]);
    }
  }
  return out;
}

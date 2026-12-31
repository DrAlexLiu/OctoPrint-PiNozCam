// Client and board authentication against installation records: HTTP Basic
// with a printer's own login and password, the printer's signed gate cookie,
// and the board's key.
import { GATE_TTL } from "./constants.ts";
import { homeOf } from "./platform.ts";
import { gateCookieName, gateCookieSignature, gateCookieValue } from "./records.ts";
import type { ActiveRecord } from "./records.ts";

export { basicMatches } from "./records.ts";

const enc = new TextEncoder();

export function sameSecret(got: string | null, want: string): boolean {
  const a = enc.encode(got || ""), b = enc.encode(want);
  return a.byteLength === b.byteLength && crypto.subtle.timingSafeEqual(a, b);
}

// Every value of cookie `name` in a Cookie header, in order.
export function readCookies(header: string | null, name: string): string[] {
  const out: string[] = [];
  for (const part of (header || "").split(";")) {
    const eq = part.indexOf("=");
    if (eq > 0 && part.slice(0, eq).trim() === name) out.push(part.slice(eq + 1).trim());
  }
  return out;
}

const GATE_VALUE = /^v2\.([0-9a-f]{32})\.([1-9][0-9]{0,9})\.([1-9][0-9]{0,11})\.([A-Za-z0-9_-]{43})$/;

// Expiry (unix seconds) of a valid gate cookie of `record` in `header`, else
// 0. Valid: named for this printer, issued for this installation and
// credential version, not expired and not further ahead than GATE_TTL, and
// signed with this record's cookie key. Another printer's cookie value under
// this printer's name fails the signature (its key and message differ).
export async function gateExpiry(header: string | null, record: ActiveRecord, now: number): Promise<number> {
  for (const value of readCookies(header, gateCookieName(record.printer))) {
    const m = GATE_VALUE.exec(value);
    if (!m || m[1] !== record.install || Number(m[2]) !== record.credVersion) continue;
    const exp = Number(m[3]);
    if (exp <= now || exp > now + GATE_TTL) continue;
    if (sameSecret(m[4] as string, await gateCookieSignature(record, exp))) return exp;
  }
  return 0;
}

// __Secure- rather than __Host-: __Host- requires Path=/, and each printer's
// cookie must stay on its own path. Only that of a printer at the root has "/".
export async function gateCookieHeader(record: ActiveRecord, now: number): Promise<string> {
  const exp = now + GATE_TTL;
  return `${gateCookieName(record.printer)}=${await gateCookieValue(record, exp)}; Path=${homeOf(record)}; `
    + `Secure; HttpOnly; SameSite=Strict; Max-Age=${GATE_TTL}`;
}

// A wrong login as the object remembers it: enough to know it again, and
// useless without the record's key.
export async function loginDigest(record: ActiveRecord, header: string): Promise<string> {
  const key = await crypto.subtle.importKey("raw", enc.encode(record.cookieKey), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sum = new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(header)));
  return [...sum.subarray(0, 8)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export function boardKeyOk(request: Request, record: { boardKey: string }): boolean {
  return sameSecret(request.headers.get("Authorization"), "Bearer " + record.boardKey);
}

// Whether a page of another website made the browser send this request, one
// that changes something. The browser adds the Basic login it remembers by
// itself, so the login proves nothing here. "same-site" is another host, too:
// the next Worker or subdomain. "same-origin" counts more than the Origin,
// which a page can hide ("null"). Safari before 16.4 has only the Origin, and
// most apps and slicers send neither. An API key or a Bearer token is let
// through, whatever the web view of an app says beside it: a website can send
// one only if a preflight passes, and that has no login and gets the 401.
export function fromOtherWebsite(request: Request, origin: string): boolean {
  const h = request.headers;
  if (["GET", "HEAD", "OPTIONS"].includes(request.method)) return false;
  if (h.has("X-Api-Key") || h.has("X-Octoprint-Api-Key") || /^Bearer /i.test(h.get("Authorization") ?? "")) return false;
  const site = h.get("Sec-Fetch-Site"), from = h.get("Origin");
  return site ? site !== "same-origin" && site !== "none" : !!from && from !== origin;
}

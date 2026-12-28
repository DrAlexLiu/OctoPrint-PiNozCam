// Waiting after wrong passwords. The printer's object keeps the count, because
// every server of Cloudflare must count together: 5 wrong ones from one
// address and it waits, 5 more and it waits longer, up to a day. While an
// address waits, the right password is refused as well and looks the same, so
// nobody can tell that it was right. 50 from all addresses together do the same
// to every address that never logged in here, so that changing the address does
// not help either. A browser that is logged in has its cookie and never waits.
import { FORGET_S, KNOWN_MAX, KNOWN_S, TRIES, TRIES_ALL, TRIES_MAX, WAITS } from "./constants.ts";

interface Tries {
  n: number;
  last: number;
  // Unix seconds; no login before.
  until: number;
}

export interface Guard {
  // The credentials the tries were against: new ones start from nothing.
  install: string;
  credVersion: number;
  all: Tries;
  // By address. `seen`: the last wrong ones, as short keyed hashes: an app
  // that repeats an old password for ever counts once, as on a phone.
  by: Record<string, Tries & { seen: string[] }>;
  // Addresses a right password came from, and when.
  known: Record<string, number>;
}

export function newGuard(install: string, credVersion: number): Guard {
  return { install, credVersion, all: { n: 0, last: 0, until: 0 }, by: {}, known: {} };
}

// What counts as one address: an IPv4 address, or an IPv6 network (/64),
// of which every home and phone has a whole one to choose from.
export function addressKey(ip: string | null): string {
  if (!ip || !ip.includes(":")) return ip || "unknown";
  const [head = "", tail] = ip.toLowerCase().split("::");
  const left = head ? head.split(":") : [], right = tail ? tail.split(":") : [];
  while (tail !== undefined && left.length + right.length < 8) left.push("0");
  return [...left, ...right].slice(0, 4).map((g) => g.replace(/^0+(?=.)/, "")).join(":") + "::/64";
}

function known(g: Guard, from: string, now: number): boolean {
  return now - (g.known[from] ?? 0) < KNOWN_S;
}

// Until when `from` waits, 0 when it does not.
export function waiting(g: Guard, from: string, now: number): number {
  const until = Math.max(g.by[from]?.until ?? 0, known(g, from, now) ? 0 : g.all.until);
  return until > now ? until : 0;
}

function add(t: Tries, per: number, now: number): void {
  t.n++;
  t.last = now;
  if (t.n % per === 0) t.until = now + (WAITS[Math.min(t.n / per, WAITS.length) - 1] as number);
}

function prune(g: Guard, now: number): void {
  const old = Object.entries(g.by).sort(([, a], [, b]) => a.last - b.last);
  let over = old.length - TRIES_MAX;
  for (const [from, t] of old) {
    if (now - t.last <= FORGET_S && over <= 0) break;
    if (t.until > now) continue;
    delete g.by[from];
    over--;
  }
}

// A wrong login or password. Whether anything was counted.
export function wrong(g: Guard, from: string, digest: string, now: number): boolean {
  if (waiting(g, from, now)) return false;
  prune(g, now);
  if (now - g.all.last > FORGET_S) g.all = { n: 0, last: 0, until: 0 };
  const t = (g.by[from] ??= { n: 0, last: 0, until: 0, seen: [] });
  if (t.seen.includes(digest)) return false;
  t.seen = [...t.seen, digest].slice(-2 * TRIES);
  add(t, TRIES, now);
  add(g.all, TRIES_ALL, now);
  return true;
}

// A right one, let in. It does not clear the count: somebody else behind the
// same address could go on for ever between the owner's logins. Whether
// there is something new to store.
export function right(g: Guard, from: string, now: number): boolean {
  if (now - (g.known[from] ?? 0) < 86400) return false;
  g.known[from] = now;
  const old = Object.entries(g.known).sort(([, a], [, b]) => b - a).slice(KNOWN_MAX);
  for (const [address] of old) delete g.known[address];
  return true;
}

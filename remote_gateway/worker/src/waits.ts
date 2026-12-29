// The addresses this isolate knows to be waiting after wrong passwords, and
// until when: they are answered in the Worker and cost no request to the
// object, which keeps the count (guard.ts).
import { loginDigest } from "./auth.ts";
import type { Env } from "./env.ts";
import { printerStub } from "./manage.ts";
import type { ActiveRecord } from "./records.ts";

const waits = new Map<string, number>();
const waitKey = (rec: ActiveRecord, from: string): string => [rec.printer, rec.install, rec.credVersion, from].join(" ");

// Unix seconds; 0 when this isolate knows of no wait.
export function waitsUntil(rec: ActiveRecord, from: string): number {
  return waits.get(waitKey(rec, from)) ?? 0;
}

export function remember(rec: ActiveRecord, from: string, until: number): void {
  if (waits.size >= 1000) waits.clear();
  waits.set(waitKey(rec, from), until);
}

// Counts a wrong login. Until when its address waits (not after `now`: it may
// try again at once), or null when the object cannot be reached.
export async function wrongLogin(env: Env, rec: ActiveRecord, from: string, auth: string, now: number): Promise<number | null> {
  let until = waitsUntil(rec, from);
  if (until <= now) {
    try {
      until = await printerStub(env, rec.printer).wrongLogin(rec.install, rec.credVersion, from, await loginDigest(rec, auth));
    } catch {
      return null;
    }
  }
  if (until > now) remember(rec, from, until);
  return until;
}

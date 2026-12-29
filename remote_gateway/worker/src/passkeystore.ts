// The newest login of one installation and its passkeys, in an object of their
// own (env.ts, installationStub). The passkeys belong to that login at one host
// name: a new password or login name or another workers.dev name, and none of
// them counts. The printer's name has no part in it, so a rename does nothing
// here, and nothing can go astray in one.
import { PASSKEYS_MAX } from "./constants.ts";
import { loginIdOf } from "./records.ts";
import type { ActiveRecord } from "./records.ts";
import { signatureOk } from "./signature.ts";
import type { Algorithm, Bytes } from "./signature.ts";

// Why an answer was not taken. The page has words for some (login.ts).
export type Problem =
  | "malformed" | "type" | "origin" | "frame" | "challenge" | "expired" | "gateway" | "presence" | "verification" | "key"
  // From here, as "expired" is too, but for "user" (passkey.ts) and "outdated" (gateway.ts).
  | "user" | "unknown" | "used" | "signature" | "count" | "full" | "outdated";

// A challenge that was right, and until when it would be.
export interface Used {
  nonce: string;
  exp: number;
}
export interface LoginAnswer extends Used {
  id: string;
  // What the device signed: its data and the hash of the client data.
  signed: Bytes;
  signature: Bytes;
  count: number;
}
export interface NewPasskey extends Used {
  id: string;
  // The public key (SubjectPublicKeyInfo) in base64url.
  key: string;
  alg: Algorithm;
  count: number;
}

// A login: `credVersion` says which is the newer one, not which one it is: a
// version can be given twice (by a plugin before build 12, from a backup).
export interface Login {
  credVersion: number;
  loginId: string;
  // The name that the installation had last, where a server knows that it is its own.
  printer?: string;
}
// Whose passkeys: the credentials a Worker acts for, and its host name.
export interface Owner extends Login {
  install: string;
  host: string;
}

export async function ownerOf(rec: ActiveRecord, host: string): Promise<Owner> {
  return { install: rec.install, credVersion: rec.credVersion, loginId: await loginIdOf(rec), host };
}

export interface Passkey {
  id: string;
  key: string;
  alg: Algorithm;
  // The device's count of its signatures; 0 for ever on one that has none.
  count: number;
  name: string;
  // Unix seconds.
  added: number;
}
interface Stored {
  loginId: string;
  host: string;
  passkeys: Passkey[];
  // Challenges that were used, and until when they would be right.
  used: Record<string, number>;
}

const KEY = "passkeys", NEWEST = "newest";
// The part of the object's storage used here.
type Store = { get<T>(key: string): T | undefined; put(key: string, value: Stored | Login): void; delete(key: string): unknown };

// Counts a challenge as used and forgets the ones that are over. So never one
// that is over by the same `now`: whether it was used is not known then.
function use(s: Stored, u: Used, now: number): void {
  for (const [nonce, exp] of Object.entries(s.used)) if (exp <= now) delete s.used[nonce];
  s.used[u.nonce] = u.exp;
}

export class Logins {
  constructor(private readonly kv: Store) {}

  // Every login that a server shows is told here, and the answer names the
  // newest of them: a server that lags behind has an old record and cannot
  // know it. Kept for ever, not for CRED_GRACE_S: it keeps no visitor out.
  // `own`: the name in that record is the installation's now. Then it counts
  // for the same login with a lower version, too: a rename was taken back.
  newest(seen: Login | null, own = false): Login | null {
    const kept = this.kv.get<Login>(NEWEST) ?? null;
    if (!seen) return kept;
    const printer = seen.printer ?? kept?.printer, same = kept?.loginId === seen.loginId;
    const ahead = kept ? kept.credVersion - seen.credVersion : -1, renamed = same && kept?.printer !== printer;
    if (ahead > 0 ? !(own && renamed) : ahead === 0 && same && !renamed) return kept;
    const loginId = seen.loginId, credVersion = same && kept ? Math.max(kept.credVersion, seen.credVersion) : seen.credVersion;
    const login = { credVersion, loginId, ...(printer ? { printer } : {}) };
    this.kv.put(NEWEST, login);
    // A new password removes the passkeys. With an equal version it is not
    // clear which login is the newer one, so they stay, and only do not count.
    if (kept && kept.credVersion < credVersion && this.kv.get<Stored>(KEY)?.loginId !== loginId) this.kv.delete(KEY);
    return login;
  }

  // What there is for this login. null: another one is newer, so the server
  // that asks lags behind, and says nothing about the passkeys there are.
  private load(who: Owner): Stored | null {
    if (this.newest(who)?.loginId !== who.loginId) return null;
    const s = this.kv.get<Stored>(KEY);
    return s && s.loginId === who.loginId && s.host === who.host ? s : { loginId: who.loginId, host: who.host, passkeys: [], used: {} };
  }

  list(who: Owner): Passkey[] {
    return this.load(who)?.passkeys ?? [];
  }

  // The printer is removed from the gateway.
  forget(): void {
    this.kv.delete(KEY);
    this.kv.delete(NEWEST);
  }

  add(who: Owner, given: NewPasskey, name: string, now: number): Problem | null {
    const s = this.load(who);
    if (!s) return "outdated";
    const others = s.passkeys.filter((p) => p.id !== given.id);
    if (given.exp <= now) return "expired";
    if (s.used[given.nonce]) return "used";
    if (others.length >= PASSKEYS_MAX) return "full";
    use(s, given, now);
    s.passkeys = [...others, { id: given.id, key: given.key, alg: given.alg, count: given.count, name, added: now }];
    this.kv.put(KEY, s);
    return null;
  }

  // The passkey that logged in, or why not. `clock`: unix seconds.
  async login(who: Owner, given: LoginAnswer, clock: () => number): Promise<Passkey | Problem> {
    const before = this.load(who), known = before?.passkeys.find((p) => p.id === given.id);
    // Not "unknown" from a server that lags behind: see userHandle().
    if (!before) return "outdated";
    if (!known) return "unknown";
    if (!await signatureOk(known.key, known.alg, given.signed, given.signature)) return "signature";
    // Read again: the same answer may have come twice, and the login may have
    // changed, while the signature was checked. From here on nothing waits.
    const s = this.load(who), p = s?.passkeys.find((x) => x.id === given.id), now = clock();
    if (!s) return "outdated";
    if (!p) return "unknown";
    if (given.exp <= now) return "expired";
    if (s.used[given.nonce]) return "used";
    // A count that does not go up: there are two of this device.
    if ((given.count || p.count) && given.count <= p.count) return "count";
    p.count = given.count;
    use(s, given, now);
    this.kv.put(KEY, s);
    return p;
  }
}

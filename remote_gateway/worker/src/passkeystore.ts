// The passkeys of one printer, in its Durable Object. They belong to one login
// of one installation at one host name: a new password or login name, another
// installation or another workers.dev name, and none of them counts. Unlock
// clears them (gateway.ts, release). A new printer name means another object:
// the claim of that name takes them along (manage.ts).
import { PASSKEYS_MAX } from "./constants.ts";
import { b64urlDecode, hmac } from "./records.ts";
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

// Whose passkeys: the credentials a Worker acts for, and its host name.
export interface Owner {
  install: string;
  // Which login is the newer one. Not which login it is: a board whose
  // settings came back from a backup can give a version a second time.
  credVersion: number;
  loginId: string;
  host: string;
}

// The login's ID comes from the record's cookie key. The plugin makes a new
// random one for each new password and login name, and keeps it for a new
// printer name (control.py, _register_flow).
export async function ownerOf(rec: ActiveRecord, host: string): Promise<Owner> {
  const loginId = await hmac(b64urlDecode(rec.cookieKey), "pzpasskey.login.v1");
  return { install: rec.install, credVersion: rec.credVersion, loginId, host };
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
interface Stored extends Owner {
  passkeys: Passkey[];
  // Challenges that were used, and until when they would be right.
  used: Record<string, number>;
}

const KEY = "passkeys";
// The part of the object's storage used here.
type Store = { get<T>(key: string): T | undefined; put(key: string, value: Stored): void; delete(key: string): unknown };

// Counts a challenge as used and forgets the ones that are over. So never one
// that is over by the same `now`: whether it was used is not known then.
function use(s: Stored, u: Used, now: number): void {
  for (const [nonce, exp] of Object.entries(s.used)) if (exp <= now) delete s.used[nonce];
  s.used[u.nonce] = u.exp;
}

export class Passkeys {
  constructor(private readonly kv: Store) {}

  private load(who: Owner): Stored {
    const s = this.kv.get<Stored>(KEY);
    if (s && s.install === who.install && s.loginId === who.loginId && s.host === who.host) {
      s.credVersion = Math.max(s.credVersion, who.credVersion);
      return s;
    }
    // Never one of a newer login: a Worker with the version before may ask.
    if (s && (s.install !== who.install || s.credVersion < who.credVersion)) this.clear();
    return { ...who, passkeys: [], used: {} };
  }

  list(who: Owner): Passkey[] {
    return this.load(who).passkeys;
  }

  clear(): void {
    this.kv.delete(KEY);
  }

  // Exactly these, whatever was here.
  take(who: Owner, passkeys: Passkey[]): void {
    if (passkeys.length) this.kv.put(KEY, { ...who, passkeys, used: {} });
    else this.clear();
  }

  add(who: Owner, given: NewPasskey, name: string, now: number): Problem | null {
    const s = this.load(who), others = s.passkeys.filter((p) => p.id !== given.id);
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
    const known = this.load(who).passkeys.find((p) => p.id === given.id);
    if (!known) {
      // Not "unknown" from a Worker that lags behind: see userHandle().
      const s = this.kv.get<Stored>(KEY);
      return s && s.install === who.install && s.credVersion > who.credVersion ? "outdated" : "unknown";
    }
    if (!await signatureOk(known.key, known.alg, given.signed, given.signature)) return "signature";
    // Read again: the same answer may have come twice, and the login may have
    // changed, while the signature was checked. From here on nothing waits.
    const s = this.load(who), p = s.passkeys.find((x) => x.id === given.id), now = clock();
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

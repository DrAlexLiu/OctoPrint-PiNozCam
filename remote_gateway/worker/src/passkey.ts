// Passkeys (WebAuthn): a browser opens the gateway with Face ID, Touch ID or
// the lock of its device in place of the printer's password. Here is what is
// checked of a browser's answer before the printer's object sees it
// (https://www.w3.org/TR/webauthn-3/, sections 7.1 and 7.2). The page is
// login.ts, the list of passkeys passkeystore.ts, the signature signature.ts.
//
// The challenge is signed, not stored: a visitor who only opens the page costs
// no request to the object. The object remembers the ones that were used.
// A "create" challenge is given to nobody but somebody who has just typed the
// password (login.ts), and only with one can a passkey be added: the cookie or
// a login the browser remembers is not enough, because every script of an
// OctoPrint plugin runs on the same origin and has those too.
import { sameSecret } from "./auth.ts";
import { CHALLENGE_S } from "./constants.ts";
import type { LoginAnswer, NewPasskey, Problem, Used } from "./passkeystore.ts";
import { b64url, b64urlDecode, hmac } from "./records.ts";
import type { ActiveRecord } from "./records.ts";
import { importKey } from "./signature.ts";
import type { Bytes } from "./signature.ts";

export type Ceremony = "get" | "create";

const enc = new TextEncoder();

async function sha256(data: Bytes): Promise<Bytes> {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", data));
}

// The bytes of a base64url field of at most `max` bytes, or null.
function field(value: unknown, max: number): Bytes | null {
  if (typeof value !== "string" || !/^[A-Za-z0-9_-]+$/.test(value) || value.length > Math.ceil(max * 4 / 3)) return null;
  try { return b64urlDecode(value); } catch { return null; }
}

// ------------------------------------------------------------- challenge

const CHALLENGE = /^(get|create)\.([1-9][0-9]{0,11})\.([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})$/;

function challengeSignature(rec: ActiveRecord, what: string): Promise<string> {
  return hmac(b64urlDecode(rec.cookieKey), `pzpasskey.v1.${rec.printer}.${rec.install}.${rec.credVersion}.${what}`);
}

export async function newChallenge(rec: ActiveRecord, kind: Ceremony, now: number): Promise<string> {
  const what = `${kind}.${now + CHALLENGE_S}.${b64url(crypto.getRandomValues(new Uint8Array(16)))}`;
  return `${what}.${await challengeSignature(rec, what)}`;
}

async function challengeOf(rec: ActiveRecord, kind: Ceremony, given: unknown, now: number): Promise<Used | Problem> {
  const raw = field(given, 200);
  const m = raw && CHALLENGE.exec(new TextDecoder().decode(raw));
  if (!m || m[1] !== kind) return "challenge";
  if (!sameSecret(m[4] as string, await challengeSignature(rec, `${m[1]}.${m[2]}.${m[3]}`))) return "challenge";
  const exp = Number(m[2]);
  return exp <= now ? "expired" : { nonce: m[3] as string, exp };
}

// ------------------------------------------------------------ the answer

// What the browser says it did: this ceremony, on this very page, for a
// challenge of this printer.
async function clientData(rec: ActiveRecord, kind: Ceremony, raw: Bytes, origin: string, now: number): Promise<Used | Problem> {
  let c: Record<string, unknown>;
  try {
    const o: unknown = JSON.parse(new TextDecoder().decode(raw));
    if (typeof o !== "object" || o === null) return "malformed";
    c = o as Record<string, unknown>;
  } catch {
    return "malformed";
  }
  if (c["type"] !== "webauthn." + kind) return "type";
  if (c["origin"] !== origin) return "origin";
  if ((c["crossOrigin"] ?? false) !== false || c["topOrigin"] !== undefined) return "frame";
  return challengeOf(rec, kind, c["challenge"], now);
}

const PRESENT = 0x01, VERIFIED = 0x04, MAY_BE_COPIED = 0x08, COPIED = 0x10, HAS_KEY = 0x40;

// What the device says: made for this gateway's host name, somebody was there
// and unlocked it (face, finger or PIN).
async function deviceData(d: Bytes, host: string): Promise<{ flags: number; count: number } | Problem> {
  if (d.length < 37) return "malformed";
  if (!crypto.subtle.timingSafeEqual(d.subarray(0, 32), await sha256(enc.encode(host)))) return "gateway";
  const flags = d[32] as number;
  if (!(flags & PRESENT)) return "presence";
  if (!(flags & VERIFIED)) return "verification";
  if (flags & COPIED && !(flags & MAY_BE_COPIED)) return "malformed";
  return { flags, count: new DataView(d.buffer, d.byteOffset).getUint32(33) };
}

// The account a passkey is for: this installation, which has one printer; its
// name may change. Another printer of the gateway has the same host name, so a
// device keeps their passkeys apart by this; a second one for the same printer
// replaces the first. An answer for another account is "user", never "unknown":
// the page tells the browser to forget a passkey that is "unknown".
export async function userHandle(rec: ActiveRecord): Promise<string> {
  return b64url(await sha256(enc.encode(`pzuser.v1.${rec.install}`)));
}

export async function readLogin(rec: ActiveRecord, body: Record<string, unknown>, url: URL, now: number): Promise<LoginAnswer | Problem> {
  const client = field(body["clientData"], 2048), device = field(body["authData"], 2048);
  const signature = field(body["signature"], 1024), id = field(body["id"], 1023);
  if (!client || !device || !signature || !id) return "malformed";
  const used = await clientData(rec, "get", client, "https://" + url.host, now);
  if (typeof used === "string") return used;
  const said = await deviceData(device, url.hostname);
  if (typeof said === "string") return said;
  if (body["user"] !== await userHandle(rec)) return "user";
  const signed = new Uint8Array(device.length + 32);
  signed.set(device);
  signed.set(await sha256(client), device.length);
  return { ...used, id: b64url(id), signed, signature, count: said.count };
}

export async function readNewPasskey(rec: ActiveRecord, body: Record<string, unknown>, url: URL, now: number): Promise<NewPasskey | Problem> {
  const client = field(body["clientData"], 2048), device = field(body["authData"], 4096), key = field(body["key"], 1024);
  const alg = body["alg"];
  if (!client || !device || !key) return "malformed";
  if (alg !== -7 && alg !== -257) return "key";
  const used = await clientData(rec, "create", client, "https://" + url.host, now);
  if (typeof used === "string") return used;
  const said = await deviceData(device, url.hostname);
  if (typeof said === "string") return said;
  // After the 37 bytes: the model of the device (16), the length of the
  // passkey's name (2), the name. The key follows in another format (COSE);
  // the browser gives it in the one Web Crypto reads (getPublicKey()).
  const size = said.flags & HAS_KEY && device.length >= 55 ? new DataView(device.buffer, device.byteOffset).getUint16(53) : 0;
  if (size < 1 || size > 1023 || device.length < 55 + size) return "malformed";
  if (!await importKey(b64url(key), alg)) return "key";
  return { ...used, id: b64url(device.subarray(55, 55 + size)), key: b64url(key), alg, count: said.count };
}

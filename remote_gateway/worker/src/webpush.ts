// Web Push (RFC 8030): one message, encrypted for one browser (RFC 8291 and
// RFC 8188, aes128gcm) and signed with the printer's key (VAPID, RFC 8292). The
// push service sees where a message goes and when, and cannot read it.
import { b64url, b64urlDecode } from "./records.ts";
import type { Bytes } from "./signature.ts";

const utf8 = (text: string): Bytes => new Uint8Array(new TextEncoder().encode(text));
const ECDH = { name: "ECDH", namedCurve: "P-256" };
const ECDSA = { name: "ECDSA", namedCurve: "P-256" };
// Push services take 4096 bytes. 103 of them are the head, the end mark and
// the tag of the cipher.
export const TEXT_MAX = 4096 - 103;
// RFC 8292 allows a day.
const TOKEN_S = 12 * 3600;
// Whom a push service may write to about these messages. Not the address of
// the gateway: that is the user's.
const CONTACT = "https://github.com/DrAlexLiu/OctoPrint-PiNozCam";

// The printer's key pair: the public half as the browser takes it
// (applicationServerKey, base64url), the private one as a JWK.
export interface PushKey {
  public: string;
  secret: JsonWebKey;
}
// A browser's own keys, base64url, as its subscription names them.
export interface Keys {
  p256dh: string;
  auth: string;
}

function join(...parts: Uint8Array[]): Bytes {
  const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let at = 0;
  for (const p of parts) { out.set(p, at); at += p.length; }
  return out;
}

async function hkdf(salt: Bytes, secret: Bytes, info: Bytes, size: number): Promise<Bytes> {
  const key = await crypto.subtle.importKey("raw", secret, "HKDF", false, ["deriveBits"]);
  return new Uint8Array(await crypto.subtle.deriveBits({ name: "HKDF", hash: "SHA-256", salt, info }, key, size * 8));
}

// Throws if the browser's keys are not what they must be. `pair` and `salt`
// are new for each message; only the test with the RFC's example gives them.
export async function encrypt(text: Bytes, to: Keys, pair?: CryptoKeyPair, salt: Bytes = crypto.getRandomValues(new Uint8Array(16))): Promise<Bytes> {
  if (text.length > TEXT_MAX) throw new Error("too long");
  const own = pair ?? await crypto.subtle.generateKey(ECDH, true, ["deriveBits"]) as CryptoKeyPair;
  const theirs = b64urlDecode(to.p256dh), auth = b64urlDecode(to.auth);
  const ours = new Uint8Array(await crypto.subtle.exportKey("raw", own.publicKey) as ArrayBuffer);
  const peer = await crypto.subtle.importKey("raw", theirs, ECDH, false, []);
  // The types of the runtime call this field $public.
  const agree = { name: "ECDH", public: peer } as unknown as Parameters<typeof crypto.subtle.deriveBits>[0];
  const shared = new Uint8Array(await crypto.subtle.deriveBits(agree, own.privateKey, 256));
  const secret = await hkdf(auth, shared, join(utf8("WebPush: info\0"), theirs, ours), 32);
  const key = await hkdf(salt, secret, utf8("Content-Encoding: aes128gcm\0"), 16);
  const nonce = await hkdf(salt, secret, utf8("Content-Encoding: nonce\0"), 12);
  const aes = await crypto.subtle.importKey("raw", key, "AES-GCM", false, ["encrypt"]);
  // One record of at most 4096 bytes; the 2 behind the text says that it is the last.
  const body = await crypto.subtle.encrypt({ name: "AES-GCM", iv: nonce }, aes, join(text, new Uint8Array([2])));
  return join(salt, new Uint8Array([0, 0, 16, 0, ours.length]), ours, new Uint8Array(body));
}

export async function newPushKey(): Promise<PushKey> {
  const pair = await crypto.subtle.generateKey(ECDSA, true, ["sign", "verify"]) as CryptoKeyPair;
  return {
    public: b64url(new Uint8Array(await crypto.subtle.exportKey("raw", pair.publicKey) as ArrayBuffer)),
    secret: await crypto.subtle.exportKey("jwk", pair.privateKey) as JsonWebKey,
  };
}

// The Authorization header for one push service: from the printer whose key
// the browser was given, for this service only.
export async function vapid(key: PushKey, service: string, now: number): Promise<string> {
  const part = (o: unknown): string => b64url(utf8(JSON.stringify(o)));
  const text = `${part({ typ: "JWT", alg: "ES256" })}.${part({ aud: service, exp: now + TOKEN_S, sub: CONTACT })}`;
  const secret = await crypto.subtle.importKey("jwk", key.secret, ECDSA, false, ["sign"]);
  const signature = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, secret, utf8(text));
  return `vapid t=${text}.${b64url(new Uint8Array(signature))}, k=${key.public}`;
}

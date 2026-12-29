// The signature of a passkey, checked with Web Crypto.
import { b64urlDecode } from "./records.ts";

export type Bytes = Uint8Array<ArrayBuffer>;

// ES256 and RS256: every phone and computer has one of them.
const ALGORITHMS = {
  "-7": { name: "ECDSA", namedCurve: "P-256", hash: "SHA-256" },
  "-257": { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
} as const;
export type Algorithm = -7 | -257;

export async function importKey(key: string, alg: Algorithm): Promise<CryptoKey | null> {
  try {
    return await crypto.subtle.importKey("spki", b64urlDecode(key), ALGORITHMS[alg], false, ["verify"]);
  } catch {
    return null;
  }
}

// An ES256 signature comes as SEQUENCE { INTEGER r, INTEGER s } (DER); Web
// Crypto takes r and s of 32 bytes each. null: it is not one.
export function rawSignature(der: Bytes): Bytes | null {
  if (der[0] !== 0x30 || der[1] !== der.length - 2 || der.length > 72) return null;
  const out = new Uint8Array(64);
  let at = 2;
  for (const end of [32, 64]) {
    const size = der[at + 1] ?? 0;
    if (der[at] !== 0x02 || size < 1 || at + 2 + size > der.length) return null;
    let n = der.subarray(at + 2, at + 2 + size);
    at += 2 + size;
    if (n.length === 33 && n[0] === 0) n = n.subarray(1);
    if (n.length > 32) return null;
    out.set(n, end - n.length);
  }
  return at === der.length ? out : null;
}

export async function signatureOk(key: string, alg: Algorithm, signed: Bytes, signature: Bytes): Promise<boolean> {
  const k = await importKey(key, alg), s = alg === -7 ? rawSignature(signature) : signature;
  return k !== null && s !== null && crypto.subtle.verify(ALGORITHMS[alg], k, s, signed);
}

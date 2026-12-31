// Installation records: one secret_text binding PZI_<install id> per
// installation, written by the plugin (octoprint_pinozcam/gateway/records.py),
// read here. Change both sides together. The routing map (registry.ts) is
// built from these.
import { printerNameProblem } from "../../shared/names.ts";

export const RECORD_VERSION = 1;
// The program at the root of a printer's own gateway.
const PLATFORM = "octoprint";
export const BINDING_PREFIX = "PZI_";
export const MAX_CRED_VERSION = 2 ** 31 - 1;
export const LOGIN_MAX = 32;

const BINDING = /^PZI_([0-9a-f]{32})$/;
const B64URL_16 = /^[A-Za-z0-9_-]{22}$/;
const B64URL_32 = /^[A-Za-z0-9_-]{43}$/;

interface Common {
  v: 1;
  install: string;
  boardKey: string;
  // The printer is alone on this gateway, at the root of its address
  // (platform.ts). Such a record also has the program there, as `platform`.
  root: boolean;
}
export interface LockedRecord extends Common {
  state: "locked";
  printer: "";
  login: "";
  passSalt: "";
  passHash: "";
  credVersion: 0;
  cookieKey: "";
}
export interface ActiveRecord extends Common {
  state: "active";
  printer: string;
  login: string;
  passSalt: string;
  passHash: string;
  credVersion: number;
  // The credVersion that brought this board key; 0: the key from Lock, or a
  // plugin that never changes it (before gateway build 12).
  keyVersion: number;
  cookieKey: string;
}
export type InstallRecord = LockedRecord | ActiveRecord;

export type RecordProblem =
  | "json" | "binding_name" | "not_object" | "version" | "install_mismatch" | "board_key" | "root" | "cred_version"
  | "field_type" | "locked_not_empty" | "state" | "printer" | "login" | "credential_format" | "key_version";

// 1 to 32 ASCII letters and digits, because apps mangle punctuation in the
// user part of a URL. The plugin and the settings page have the same rule.
export function loginProblem(login: string): "empty" | "too_long" | "bad_char" | null {
  if (login === "") return "empty";
  if (login.length > LOGIN_MAX) return "too_long";
  if (!/^[A-Za-z0-9]+$/.test(login)) return "bad_char";
  return null;
}

// The record under binding `name`, or why it is not one. Unknown extra keys
// are ignored (a newer plugin may add some).
export function parseRecord(name: string, text: string): { record: InstallRecord } | { problem: RecordProblem } {
  const m = BINDING.exec(name);
  if (!m) return { problem: "binding_name" };
  let o: unknown;
  try { o = JSON.parse(text); } catch { return { problem: "json" }; }
  if (typeof o !== "object" || o === null || Array.isArray(o)) return { problem: "not_object" };
  const r = o as Record<string, unknown>;
  if (r["v"] !== RECORD_VERSION) return { problem: "version" };
  if (r["install"] !== m[1]) return { problem: "install_mismatch" };
  if (typeof r["boardKey"] !== "string" || !B64URL_32.test(r["boardKey"])) return { problem: "board_key" };
  if (r["root"] !== undefined && (r["root"] !== true || r["platform"] !== PLATFORM)) return { problem: "root" };
  const common = { v: RECORD_VERSION, install: m[1] as string, boardKey: r["boardKey"], root: r["root"] === true } as const;
  const cred = r["credVersion"];
  if (typeof cred !== "number" || !Number.isInteger(cred)) return { problem: "cred_version" };
  const fields = ["printer", "login", "passSalt", "passHash", "cookieKey"] as const;
  if (fields.some((f) => typeof r[f] !== "string")) return { problem: "field_type" };
  const s = (f: (typeof fields)[number]): string => r[f] as string;
  if (r["state"] === "locked") {
    if (cred !== 0 || fields.some((f) => s(f) !== "")) return { problem: "locked_not_empty" };
    return { record: { ...common, state: "locked", printer: "", login: "", passSalt: "", passHash: "", credVersion: 0,
      cookieKey: "" } };
  }
  if (r["state"] !== "active") return { problem: "state" };
  if (printerNameProblem(s("printer")) !== null) return { problem: "printer" };
  if (loginProblem(s("login")) !== null) return { problem: "login" };
  if (!B64URL_16.test(s("passSalt")) || !B64URL_32.test(s("passHash")) || !B64URL_32.test(s("cookieKey"))) {
    return { problem: "credential_format" };
  }
  if (cred < 1 || cred > MAX_CRED_VERSION) return { problem: "cred_version" };
  const key = r["keyVersion"] === undefined ? 0 : r["keyVersion"];
  if (typeof key !== "number" || !Number.isInteger(key) || key < 0 || key > cred) return { problem: "key_version" };
  return { record: { ...common, state: "active", printer: s("printer"), login: s("login"), passSalt: s("passSalt"),
    passHash: s("passHash"), credVersion: cred, keyVersion: key, cookieKey: s("cookieKey") } };
}

export function b64url(bytes: Uint8Array): string {
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function b64urlDecode(text: string): Uint8Array<ArrayBuffer> {
  const bin = atob(text.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (text.length % 4)) % 4));
  const out = new Uint8Array(new ArrayBuffer(bin.length));
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export async function hmac(key: Uint8Array<ArrayBuffer>, message: string): Promise<string> {
  const k = await crypto.subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return b64url(new Uint8Array(await crypto.subtle.sign("HMAC", k, new TextEncoder().encode(message))));
}

// base64url(HMAC-SHA256(key = the salt's 16 bytes, message = the password in UTF-8)).
export function hashPassword(salt: string, password: string): Promise<string> {
  return hmac(b64urlDecode(salt), password);
}

function equalText(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

// Whether an Authorization header carries this active record's login and
// password: "Basic " + base64(UTF-8 "login:password"), split at the first colon.
export async function basicMatches(record: InstallRecord, header: string | null): Promise<boolean> {
  if (record.state !== "active" || !header || !header.startsWith("Basic ")) return false;
  let text: string;
  try {
    text = new TextDecoder().decode(b64urlDecode(header.slice(6).trim().replace(/\+/g, "-").replace(/\//g, "_")));
  } catch {
    return false;
  }
  const colon = text.indexOf(":");
  if (colon < 0) return false;
  const login = text.slice(0, colon), password = text.slice(colon + 1);
  const hash = await hashPassword(record.passSalt, password);
  return equalText(login, record.login) && equalText(hash, record.passHash);
}

export const gateCookieName = (printer: string): string => "__Secure-pzgate-" + printer;

// base64url(HMAC-SHA256(key = the cookie key's 32 bytes,
// message = "pzgate.v2.<printer>.<install>.<credVersion>.<exp>")).
export function gateCookieSignature(record: ActiveRecord, exp: number): Promise<string> {
  return hmac(b64urlDecode(record.cookieKey),
    `pzgate.v2.${record.printer}.${record.install}.${record.credVersion}.${exp}`);
}

// Which login a record has, without a word about it: the plugin makes a new
// random cookie key for each new password and login name, and keeps it for a
// new printer name (control.py, _register_flow). gateway/records.py has the
// same: base64url(HMAC-SHA256(key = the cookie key's 32 bytes, message =
// "pzpasskey.login.v1")).
export function loginIdOf(record: ActiveRecord): Promise<string> {
  return hmac(b64urlDecode(record.cookieKey), "pzpasskey.login.v1");
}

// The signature of a camera page's address (view.ts). gateway/board.py makes
// it: base64url(HMAC-SHA256(key = the board key's text, message =
// "pzview.v1.page.<printer>.<credVersion>.<camera>.<end>.<user>")).
export function viewSignature(record: ActiveRecord, camera: string, end: string, user: string): Promise<string> {
  return hmac(new TextEncoder().encode(record.boardKey),
    `pzview.v1.page.${record.printer}.${record.credVersion}.${camera}.${end}.${user}`);
}

// The signature of the link to an alert's picture (picture.ts), made by
// gateway/pictures.py: as viewSignature, over
// "pzpicture.v1.<printer>.<credVersion>.<id>.<end>".
export function pictureSignature(record: ActiveRecord, id: string, end: string): Promise<string> {
  return hmac(new TextEncoder().encode(record.boardKey),
    `pzpicture.v1.${record.printer}.${record.credVersion}.${id}.${end}`);
}

export async function gateCookieValue(record: ActiveRecord, exp: number): Promise<string> {
  return `v2.${record.install}.${record.credVersion}.${exp}.${await gateCookieSignature(record, exp)}`;
}

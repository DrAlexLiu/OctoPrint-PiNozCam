// The plugin's Remote Access backend as the settings page sees it. Every
// answer is checked at run time: the page derives what it shows from these
// objects only, never from message text and never from whether the token box
// happens to be non-empty.

export const BASE = "plugin/pinozcam/";
export const URLS = {
  state: BASE + "remote/gateway/state",
  lock: BASE + "remote/gateway/lock",
  upgrade: BASE + "remote/gateway/upgrade",
  subdomain: BASE + "remote/gateway/subdomain",
  credentials: BASE + "remote/gateway/credentials",
  unlock: BASE + "remote/gateway/unlock",
  rename: BASE + "remote/gateway/rename",
  copied: BASE + "remote/gateway/copied",
  test: BASE + "remote/fixed/test",
  info: BASE + "remote/fixed/info",
  usage: BASE + "remote/fixed/usage",
} as const;

// Cloudflare's own page for the account's workers.dev subdomain.
export const SUBDOMAIN_DASHBOARD = "https://dash.cloudflare.com/?to=/:account/workers/subdomain";

// "copied": locked, but the identity was made on another board (a cloned SD
// card, a restored backup); the user says whose it is first.
export type GatewayStateName = "unlocked" | "locked" | "remove_unconfirmed" | "copied";
export type SubdomainState = "unknown" | "present" | "required";
export type OpKind = "lock" | "unlock" | "register" | "rename" | "subdomain" | "upgrade";
export type OpStatus = "running" | "done" | "failed";
export type PrinterState = "none" | "registered";
export type ConnectionState =
  | "online" | "connecting" | "off" | "offline" | "identity_mismatch" | "incompatible_gateway"
  | "conflict" | "auth_failed" | "not_found" | "duplicate" | "not_registered" | "unknown";
export type TestState =
  | "online" | "off" | "offline" | "unreachable" | "conflict" | "auth_failed" | "waiting" | "unavailable"
  | "not_registered" | "not_found" | "network" | "unknown";

export const OP_STEPS = [
  "checking_account", "checking_subdomain", "deploying", "connecting_existing", "upgrading", "verifying",
  "claiming", "writing_credentials", "waiting_for_version", "starting_board", "settling", "freezing",
  "removing_printer", "removing_worker", "done",
] as const;
export type OpStep = (typeof OP_STEPS)[number];

// The error object of a failed operation or request.
export interface GatewayError {
  cls: string;
  message: string;
  codes: number[];
  retryAfter: number | null;
  field: string | null;
  problem: string | null;
  // "other_gateway": the name that is not there yet, and the gateways that are.
  name?: string;
  gateways?: string[];
  // Goes back with the answer "add a second gateway".
  question?: string;
}

export interface Op {
  id: string;
  kind: OpKind;
  step: OpStep | null;
  status: OpStatus;
  error: GatewayError | null;
  started: number;
}

export interface GatewayInfo {
  state: GatewayStateName;
  workerName: string;
  subdomain: string;
  subdomainState: SubdomainState;
  origin: string;
  tokenSaved: boolean;
  // PiNozCam's version on the gateway ("" when the gateway does not tell) and
  // in this plugin.
  deployedVersion: string;
  bundledVersion: string;
  outdated: boolean;
  // This board can show that the identity is its own, or the user said so: a
  // new login may then be saved also while another board has the link.
  own: boolean;
}

export interface PrinterInfo {
  state: PrinterState;
  name: string;
  suggested: string;
  login: string;
  credVersion: number;
  // Saved in OctoPrint, but not (yet) in effect on the gateway.
  pending: boolean;
  address: string;
  appAddress: string;
}

export interface ConnectionInfo {
  state: ConnectionState;
  since: number | null;
}

export interface GatewayState {
  gateway: GatewayInfo;
  printer: PrinterInfo;
  connection: ConnectionInfo;
  op: Op | null;
}

export interface UnlockPlan {
  // Sent back with the answer: it is about the printers of this plan only.
  planId: string;
  // Whether this printer is on the gateway. Only then it can remove the gateway.
  listed: boolean;
  workerName: string;
  // false: the Worker is not in the account any more (deleted at Cloudflare,
  // or by another printer).
  workerPresent: boolean;
  otherInstalls: number;
  canRemoveWorker: boolean;
  registeredPrinter: string;
}

export interface TestCheck {
  id: string;
  ok: boolean;
  detail: string;
}

export interface TestResult {
  ok: boolean;
  state: TestState;
  checks: TestCheck[];
}

type Json = Record<string, unknown>;

function obj(v: unknown): Json | null {
  return v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Json) : null;
}

function str(v: unknown): string {
  return typeof v === "string" ? v : "";
}

function num(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function oneOf<T extends string>(v: unknown, allowed: readonly T[], fallback: T): T {
  return typeof v === "string" && (allowed as readonly string[]).includes(v) ? (v as T) : fallback;
}

// Only https addresses are shown, copied or put into a QR code; anything
// else (a bug, an old backend) shows as "not generated".
function httpsUrl(v: unknown): string {
  const s = str(v);
  return /^https:\/\/[^\s"'<>\\]+$/.test(s) ? s : "";
}

export function parseError(raw: unknown): GatewayError | null {
  const o = obj(raw);
  if (!o) return null;
  const cls = str(o["class"]);
  if (!cls) return null;
  const codes = Array.isArray(o["codes"]) ? o["codes"].filter((c): c is number => typeof c === "number") : [];
  const gateways = Array.isArray(o["gateways"]) ? o["gateways"].filter((g): g is string => typeof g === "string" && g !== "") : [];
  return {
    cls,
    message: str(o["message"]),
    codes,
    retryAfter: num(o["retryAfter"]),
    field: str(o["field"]) || null,
    problem: str(o["problem"]) || null,
    ...(gateways.length ? { name: str(o["name"]), gateways, question: str(o["question"]) } : {}),
  };
}

export function parseOp(raw: unknown): Op | null {
  const o = obj(raw);
  if (!o) return null;
  const id = typeof o["id"] === "number" ? String(o["id"]) : str(o["id"]);
  const kind = oneOf<OpKind | "">(o["kind"], ["lock", "unlock", "register", "rename", "subdomain", "upgrade"], "");
  const status = oneOf<OpStatus | "">(o["status"], ["running", "done", "failed"], "");
  if (!id || !kind || !status) return null;
  const step = oneOf<OpStep | "">(o["step"], OP_STEPS, "");
  return {
    id, kind, status,
    step: step || null,
    error: parseError(o["error"]),
    started: num(o["started"]) ?? 0,
  };
}

const CONNECTION_STATES: readonly ConnectionState[] = [
  "online", "connecting", "off", "offline", "identity_mismatch", "incompatible_gateway",
  "conflict", "auth_failed", "not_found", "duplicate", "not_registered", "unknown",
];

export function parseConnection(raw: unknown): ConnectionInfo {
  const o = obj(raw) ?? {};
  return { state: oneOf(o["state"], CONNECTION_STATES, "unknown"), since: num(o["since"]) };
}

// GET /remote/gateway/state. null when the answer is not a state object.
export function parseState(raw: unknown): GatewayState | null {
  const o = obj(raw);
  if (!o || o["ok"] !== true) return null;
  const g = obj(o["gateway"]);
  const p = obj(o["printer"]) ?? {};
  if (!g) return null;
  const version = obj(g["version"]) ?? {};
  const gateway: GatewayInfo = {
    state: oneOf(g["state"], ["unlocked", "locked", "remove_unconfirmed", "copied"], "unlocked"),
    workerName: str(g["workerName"]),
    subdomain: str(g["subdomain"]),
    subdomainState: oneOf(g["subdomainState"], ["unknown", "present", "required"], "unknown"),
    origin: httpsUrl(g["origin"]),
    tokenSaved: g["tokenSaved"] === true,
    deployedVersion: str(version["deployed"]),
    bundledVersion: str(version["bundled"]),
    outdated: g["outdated"] === true,
    own: g["own"] === true,
  };
  const registered = p["state"] === "registered";
  const printer: PrinterInfo = {
    state: registered ? "registered" : "none",
    name: str(p["name"]),
    suggested: str(p["suggested"]),
    login: str(p["login"]),
    credVersion: num(p["credVersion"]) ?? 0,
    pending: p["pending"] === true,
    // Addresses exist only for a registered printer: before that there is
    // nothing to open, copy or scan.
    address: registered ? httpsUrl(p["address"]) : "",
    appAddress: registered ? httpsUrl(p["appAddress"]) : "",
  };
  return { gateway, printer, connection: parseConnection(o["connection"]), op: parseOp(o["op"]) };
}

export function parsePlan(raw: unknown): UnlockPlan | null {
  const o = obj(raw);
  const p = o && o["ok"] === true ? obj(o["plan"]) : null;
  if (!p) return null;
  const others = num(p["otherInstalls"]);
  if (others === null || others < 0) return null;
  return {
    planId: str(p["planId"]),
    listed: p["listed"] !== false,
    workerName: str(p["workerName"]),
    workerPresent: p["workerPresent"] !== false,
    otherInstalls: others,
    // Both must agree before the page offers deleting the whole Worker.
    canRemoveWorker: p["canRemoveWorker"] === true && others === 0,
    registeredPrinter: str(p["registeredPrinter"]),
  };
}

const TEST_STATES: readonly TestState[] = [
  "online", "off", "offline", "unreachable", "conflict", "auth_failed", "waiting", "unavailable",
  "not_registered", "not_found", "network", "unknown",
];

export function parseTest(raw: unknown): TestResult | null {
  const o = obj(raw);
  if (!o || typeof o["ok"] !== "boolean") return null;
  const checks: TestCheck[] = [];
  if (Array.isArray(o["checks"])) {
    for (const c of o["checks"]) {
      const co = obj(c);
      if (co && str(co["id"])) checks.push({ id: str(co["id"]), ok: co["ok"] === true, detail: str(co["detail"]) });
    }
  }
  return { ok: o["ok"], state: oneOf(o["state"], TEST_STATES, "unknown"), checks };
}

// The error inside a failed answer: {"ok": false, "error": {...}}, either as
// the JSON body of a 2xx or of a 4xx/5xx (xhr.responseJSON).
export function answerError(raw: unknown): GatewayError | null {
  const o = obj(raw);
  return o ? parseError(o["error"]) : null;
}

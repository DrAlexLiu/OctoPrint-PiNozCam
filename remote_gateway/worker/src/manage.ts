// Management endpoints: the plugin's calls to its own gateway, authenticated
// with the installation's board key. Anything unauthenticated or unknown is
// the generic 404, so the endpoints cannot be found from outside.
import { printerNameProblem } from "../../shared/names.ts";
import { boardKeyOk } from "./auth.ts";
import { CONTROL, installationStub } from "./env.ts";
import type { Env } from "./env.ts";
import type { Login } from "./passkeystore.ts";
import { loginIdOf } from "./records.ts";
import type { ActiveRecord, InstallRecord } from "./records.ts";
import { registry } from "./registry.ts";
import { json, notFound } from "./responses.ts";
import { GATEWAY_BUILD, GATEWAY_PROTOCOL, GATEWAY_VERSION } from "./version.ts";

const MAX_BODY = 4096;

export function printerStub(env: Env, printer: string) {
  return env.GATEWAY.get(env.GATEWAY.idFromName(printer));
}

// The JSON object a management call sent, or null.
async function body(request: Request): Promise<Record<string, unknown> | null> {
  try {
    const raw = await request.text();
    if (raw.length > MAX_BODY) return null;
    const o: unknown = JSON.parse(raw);
    return typeof o === "object" && o !== null && !Array.isArray(o) ? (o as Record<string, unknown>) : null;
  } catch {
    return null;
  }
}

// The printer named in a claim or release, or why it is not a name. The
// plugin normalizes; the Worker only checks.
async function printerOf(request: Request): Promise<{ printer: string; forget: boolean } | { problem: string }> {
  const o = await body(request), p = o?.["printer"];
  if (typeof p !== "string") return { problem: "empty" };
  const problem = printerNameProblem(p);
  return problem ? { problem } : { printer: p, forget: o?.["forget"] === true };
}

function control(env: Env) {
  return env.GATEWAY.get(env.GATEWAY.idFromName(CONTROL));
}

const FROZEN = (): Response => json(423, { error: "frozen" });

// The login of this server's record, and the newest one that any server has
// shown for this installation (passkeystore.ts).
async function loginsOf(env: Env, rec: InstallRecord): Promise<{ loginId: string | null; newest: Login | null }> {
  const loginId = rec.state === "active" ? await loginIdOf(rec) : null;
  const seen = loginId === null ? null : { credVersion: rec.credVersion, loginId };
  return { loginId, newest: await installationStub(env, rec.install).newestLogin(seen) };
}

async function probe(env: Env, rec: InstallRecord, holder: string | null): Promise<Response> {
  let claim: { printer: string; owner: boolean } | null = null;
  if (rec.state === "active") {
    const owner = await printerStub(env, rec.printer).claimOwner(rec.install, rec.credVersion, rec.keyVersion);
    claim = { printer: rec.printer, owner: owner === rec.install };
  }
  const { loginId, newest } = await loginsOf(env, rec);
  return json(200, {
    app: "pinozcam-gateway", protocol: GATEWAY_PROTOCOL, build: GATEWAY_BUILD, version: GATEWAY_VERSION,
    install: { id: rec.install, state: rec.state, printer: rec.printer, credVersion: rec.credVersion, loginId },
    newest, claim, frozen: holder === rec.install, invalidRecords: registry(env).invalidRecords,
  });
}

// After a wrong key the login of the record is noted: perhaps the key is of a
// restored backup from before a new login, which brought a new key. The plugin
// then writes over this record, and must know its version. Once for a record,
// so a stranger cannot wake an object with each request; and after the answer,
// so its time does not say that the installation is there.
const noted = new WeakSet<InstallRecord>();
function noteLogin(env: Env, rec: InstallRecord, ctx: ExecutionContext): void {
  if (noted.has(rec)) return;
  noted.add(rec);
  ctx.waitUntil(loginsOf(env, rec).catch(() => undefined));
}
// Whether the key of this record was replaced; null: the printer's object did
// not say it.
async function keyReplaced(env: Env, rec: ActiveRecord): Promise<boolean | null> {
  try {
    return await printerStub(env, rec.printer).keyReplaced(rec.install, rec.printer, rec.credVersion);
  } catch {
    return null;
  }
}

// Whether an installation that comes new finds another one here. A record that
// came later cannot stop a new password, so who has the name goes on, and a
// locked record gets the one it has (after a restored backup: control.py, _new_key).
const taken = (env: Env, rec: InstallRecord): boolean => rec.state === "locked" && registry(env).byInstall.size > 1;

// Compared with when the installation is not there: as much work as for one that is.
const NOBODY = { boardKey: "-".repeat(43) };

export async function manage(request: Request, env: Env, ctx: ExecutionContext, endpoint: string): Promise<Response> {
  const rec = registry(env).byInstall.get(request.headers.get("X-PiNozCam-Install") ?? "");
  if (!boardKeyOk(request, rec ?? NOBODY) || !rec) {
    if (rec) noteLogin(env, rec, ctx);
    return notFound();
  }
  // A Worker that still runs the version before knows a key that was replaced:
  // that one must not release the printer's name, for example. If the object
  // cannot say it now, nothing is done: the board waits and asks again.
  if (rec.state === "active") {
    const replaced = await keyReplaced(env, rec);
    if (replaced === null) return json(503, { error: "try_again" });
    if (replaced) return notFound();
  }
  const call = request.method + " " + endpoint;
  if (call === "GET probe") {
    const holder = await control(env).freezeHolder();
    return holder !== null && holder !== rec.install ? FROZEN() : probe(env, rec, holder);
  }
  if (call === "POST claim") {
    const p = await printerOf(request);
    if ("problem" in p) return json(400, { error: "name_invalid", problem: p.problem });
    const holder = await control(env).freezeHolder();
    if (holder !== null && holder !== rec.install) return FROZEN();
    const printer = printerStub(env, p.printer);
    if (taken(env, rec) && await printer.claimOwner() !== rec.install) return json(409, { error: "name_taken", problem: "used" });
    if (!await printer.claim(p.printer, rec.install)) return json(409, { error: "name_taken" });
    return json(200, { printer: p.printer, owner: true, newest: (await loginsOf(env, rec)).newest });
  }
  if (call === "POST release") {
    const p = await printerOf(request);
    if ("problem" in p) return json(400, { error: "name_invalid", problem: p.problem });
    const released = await printerStub(env, p.printer).release(rec.install);
    if (p.forget) await installationStub(env, rec.install).forget();
    return json(200, { released });
  }
  if (call === "POST freeze") {
    const until = await control(env).freeze(rec.install);
    return until === null ? json(409, { error: "frozen_by_other" }) : json(200, { frozen: true, until });
  }
  if (call === "POST unfreeze") {
    return (await control(env).unfreeze(rec.install)) ? json(200, { frozen: false }) : json(409, { error: "frozen_by_other" });
  }
  return notFound();
}

// Management endpoints: the plugin's calls to its own gateway, authenticated
// with the installation's board key. Anything unauthenticated or unknown is
// the generic 404, so the endpoints cannot be found from outside.
import { printerNameProblem } from "../../shared/names.ts";
import { boardKeyOk } from "./auth.ts";
import { CONTROL, INSTALLATION } from "./env.ts";
import type { Env } from "./env.ts";
import type { Newest } from "./gateway.ts";
import { ownerOf } from "./passkeystore.ts";
import type { Passkey } from "./passkeystore.ts";
import { loginIdOf } from "./records.ts";
import type { InstallRecord } from "./records.ts";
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

// What a rename starts from: the name and the login the plugin has in effect.
interface Source {
  printer: string;
  loginId: string;
}

// The printer named in a claim or release, or why it is not a name. The
// plugin normalizes; the Worker only checks.
async function printerOf(request: Request): Promise<{ printer: string; from: Source | undefined } | { problem: string }> {
  const o = await body(request), p = o?.["printer"], from = o?.["from"];
  if (typeof p !== "string") return { problem: "empty" };
  const problem = printerNameProblem(p);
  if (problem) return { problem };
  if (from === undefined) return { printer: p, from };
  const { printer, loginId } = (from ?? {}) as Record<string, unknown>;
  return typeof printer === "string" && !printerNameProblem(printer) && typeof loginId === "string"
    ? { printer: p, from: { printer, loginId } } : { problem: "from" };
}

function control(env: Env) {
  return env.GATEWAY.get(env.GATEWAY.idFromName(CONTROL));
}

const FROZEN = (): Response => json(423, { error: "frozen" });

// The newest login of this installation that any server has shown, with the one
// of this server's record (gateway.ts, newestLogin).
async function newestOf(env: Env, rec: InstallRecord, loginId: string | null): Promise<Newest | null> {
  const object = env.GATEWAY.get(env.GATEWAY.idFromName(INSTALLATION + rec.install));
  return object.newestLogin(loginId === null ? null : { credVersion: rec.credVersion, loginId });
}

async function probe(env: Env, rec: InstallRecord, holder: string | null): Promise<Response> {
  let claim: { printer: string; owner: boolean } | null = null;
  if (rec.printer) {
    const owner = await printerStub(env, rec.printer).claimOwner(rec.install, rec.credVersion);
    claim = { printer: rec.printer, owner: owner === rec.install };
  }
  const loginId = rec.state === "active" ? await loginIdOf(rec) : null;
  return json(200, {
    app: "pinozcam-gateway", protocol: GATEWAY_PROTOCOL, build: GATEWAY_BUILD, version: GATEWAY_VERSION,
    install: { id: rec.install, state: rec.state, printer: rec.printer, credVersion: rec.credVersion, loginId },
    newest: await newestOf(env, rec, loginId), claim, frozen: holder === rec.install, invalidRecords: registry(env).invalidRecords,
  });
}

export async function manage(request: Request, env: Env, endpoint: string): Promise<Response> {
  const rec = registry(env).byInstall.get(request.headers.get("X-PiNozCam-Install") ?? "");
  if (!rec || !boardKeyOk(request, rec)) return notFound();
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
    const who = rec.state === "active" ? await ownerOf(rec, new URL(request.url).hostname) : null;
    const newest = await newestOf(env, rec, who && who.loginId), stub = printerStub(env, p.printer);
    // A printer that has a name claims another one only to be renamed. Its
    // login stays, so its passkeys go along, before anybody can ask for them
    // there. With another login in the new record none of them counts. If the
    // rename fails, the release of the new name drops them again. The plugin
    // says from which name (its record can have the new one already) and with
    // which login; one of before build 11 does not. A server that lags behind
    // has not the login in effect, or another one is newer already: 503, and
    // the plugin asks again.
    const source = p.from?.printer ?? rec.printer;
    let passkeys: Passkey[] | null = null;
    if (who && source !== p.printer) {
      const replaced = newest !== null && newest.loginId !== who.loginId;
      if (!replaced && (!p.from || p.from.loginId === who.loginId)) passkeys = await printerStub(env, source).passkeysOf(who);
      if (!passkeys) return json(503, { error: "outdated", newest });
    }
    if (!await stub.claim(p.printer, rec.install) || (who && passkeys && !await stub.takePasskeys(who, passkeys))) {
      return json(409, { error: "name_taken" });
    }
    return json(200, { printer: p.printer, owner: true, newest, ...(who && p.from ? { from: p.from } : {}) });
  }
  if (call === "POST release") {
    const p = await printerOf(request);
    if ("problem" in p) return json(400, { error: "name_invalid", problem: p.problem });
    return json(200, { released: await printerStub(env, p.printer).release(rec.install) });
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

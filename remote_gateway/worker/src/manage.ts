// Management endpoints: the plugin's calls to its own gateway, authenticated
// with the installation's board key. Anything unauthenticated or unknown is
// the generic 404, so the endpoints cannot be found from outside.
import { printerNameProblem } from "../../shared/names.ts";
import { boardKeyOk } from "./auth.ts";
import { CONTROL } from "./env.ts";
import type { Env } from "./env.ts";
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

// The printer named in a claim or release, or why it is not a name. The
// plugin normalizes; the Worker only checks.
async function printerOf(request: Request): Promise<{ printer: string } | { problem: string }> {
  const p = (await body(request))?.["printer"];
  if (typeof p !== "string") return { problem: "empty" };
  const problem = printerNameProblem(p);
  return problem ? { problem } : { printer: p };
}

function control(env: Env) {
  return env.GATEWAY.get(env.GATEWAY.idFromName(CONTROL));
}

const FROZEN = (): Response => json(423, { error: "frozen" });

async function probe(env: Env, rec: InstallRecord, holder: string | null): Promise<Response> {
  let claim: { printer: string; owner: boolean } | null = null;
  if (rec.printer) {
    const owner = await printerStub(env, rec.printer).claimOwner(rec.install, rec.credVersion);
    claim = { printer: rec.printer, owner: owner === rec.install };
  }
  return json(200, {
    app: "pinozcam-gateway", protocol: GATEWAY_PROTOCOL, build: GATEWAY_BUILD, version: GATEWAY_VERSION,
    install: { id: rec.install, state: rec.state, printer: rec.printer, credVersion: rec.credVersion },
    claim, frozen: holder === rec.install, invalidRecords: registry(env).invalidRecords,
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
    const stub = printerStub(env, p.printer);
    if (!await stub.claim(p.printer, rec.install)) return json(409, { error: "name_taken" });
    // A printer that has a name claims another one only to be renamed. Its
    // login stays and its record gets the next version, so its passkeys go
    // along, before anybody can ask for them there; if the rename fails, the
    // release of the new name drops them again.
    if (rec.state === "active" && rec.printer !== p.printer) {
      const who = { install: rec.install, credVersion: rec.credVersion, host: new URL(request.url).hostname };
      await stub.takePasskeys({ ...who, credVersion: rec.credVersion + 1 }, await printerStub(env, rec.printer).passkeysOf(who));
    }
    return json(200, { printer: p.printer, owner: true });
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

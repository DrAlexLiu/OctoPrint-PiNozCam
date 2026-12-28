// PiNozCam shared gateway Worker, protocol 2: one Worker and one Gateway
// Durable Object class for every printer of an account. NOT end-to-end
// encrypted: TLS on both legs, plaintext inside the Durable Object.
//
// /                      the generic 404: no list, no default printer
// /<printer>             308 to /<printer>/ (method and query kept)
// /<printer>/...         that printer's OctoPrint: HTTP Basic with its own
//                        login and password, or its signed gate cookie, or
//                        for one camera's page a signed address (view.ts);
//                        relayed by Gateway(<printer>) to its board
// /__board/<printer>/    that printer's board, WebSocket, its own key
// /__pz/v2/<endpoint>    the plugin's management calls (manage.ts)
//
// How it works: remote_gateway/README.md. "npm run build" makes one ES
// module of these files, octoprint_pinozcam/gateway/worker.js. The deployment
// binds the exported class Gateway as GATEWAY.
import { basicMatches, boardKeyOk, gateCookieHeader, gateExpiry, loginDigest } from "./auth.ts";
import { DROP_PREFIXES, GATE_TTL, VIEW_HEADERS } from "./constants.ts";
import type { Env } from "./env.ts";
import { addressKey } from "./guard.ts";
import { manage, printerStub } from "./manage.ts";
import { boardPath, parsePath, rawTarget } from "./path.ts";
import type { ActiveRecord } from "./records.ts";
import { registry } from "./registry.ts";
import { CONFLICT_MSG, authRequired, badPath, noObject, notFound, redirect, text, tooManyWrong, unavailable,
  viewEnded } from "./responses.ts";
import { OUTDATED_HEADER, ROUTE_HEADER, WAIT_HEADER } from "./route.ts";
import type { RouteMeta } from "./route.ts";
import { count, takeCounts, viewRefusal } from "./view.ts";

export { Gateway } from "./gateway.ts";

// Hand a routed request to its printer's object, with what the Worker
// decided in the route header and none of the client's own gateway headers.
function forward(request: Request, env: Env, meta: RouteMeta): Promise<Response> {
  const headers = new Headers();
  for (const [k, v] of request.headers) {
    if (meta.kind === "client" && meta.view && !VIEW_HEADERS.has(k.toLowerCase())) continue;
    if (!DROP_PREFIXES.some((p) => k.toLowerCase().startsWith(p))) headers.append(k, v);
  }
  headers.set(ROUTE_HEADER, JSON.stringify(meta));
  return printerStub(env, meta.printer).fetch(new Request(request, { headers, signal: request.signal }));
}

// The addresses this isolate knows to be waiting after wrong passwords, and
// until when: they are answered here and cost no request to the object, which
// keeps the count (guard.ts).
const waits = new Map<string, number>();
const waitKey = (rec: ActiveRecord, from: string): string => [rec.printer, rec.install, rec.credVersion, from].join(" ");

function wait(rec: ActiveRecord, from: string, until: number, now: number): Response {
  if (waits.size >= 1000) waits.clear();
  waits.set(waitKey(rec, from), until);
  return tooManyWrong(until - now);
}

// Neither the login nor a cookie nor a signed camera address: 401, or 429
// once too many wrong ones came. A request without a login counts nothing.
async function refuse(request: Request, env: Env, rec: ActiveRecord, now: number): Promise<Response> {
  const auth = request.headers.get("Authorization"), from = addressKey(request.headers.get("CF-Connecting-IP"));
  if (!auth || !auth.startsWith("Basic ")) return authRequired(rec.printer);
  let until = waits.get(waitKey(rec, from)) ?? 0;
  if (until <= now) {
    try {
      until = await printerStub(env, rec.printer).wrongLogin(rec.install, rec.credVersion, from, await loginDigest(rec, auth));
    } catch {
      return noObject();
    }
  }
  return until > now ? wait(rec, from, until, now) : authRequired(rec.printer);
}

async function client(request: Request, env: Env, printer: string, rest: string | null,
  query: string | null): Promise<Response> {
  const records = registry(env).byPrinter.get(printer) ?? [];
  if (records.length === 0) return notFound();
  // Two installations claim this name in their records: route to neither.
  if (records.length > 1) return unavailable("conflict", CONFLICT_MSG);
  if (rest === null) return redirect(boardPath(`/${printer}/`, query));
  const rec = records[0]!;
  // Another printer's credentials, even with the same login, never pass.
  const now = Math.floor(Date.now() / 1000);
  const basic = await basicMatches(rec, request.headers.get("Authorization"));
  const gateExp = await gateExpiry(request.headers.get("Cookie"), rec, now);
  if (!basic && !gateExp) return view(request, env, rec, rest, now);
  const from = gateExp ? null : addressKey(request.headers.get("CF-Connecting-IP"));
  const until = from === null ? 0 : waits.get(waitKey(rec, from)) ?? 0;
  if (until > now) return tooManyWrong(until - now);
  const note = takeCounts(printer);
  let res: Response;
  try {
    res = await forward(request, env, {
      kind: "client", printer, install: rec.install, credVersion: rec.credVersion, path: boardPath(rest, query),
      ...(note === null ? {} : { note }), ...(from === null ? {} : { from }),
    });
  } catch {
    return noObject();
  }
  if (res.status === 101) return res;
  if (res.headers.has(OUTDATED_HEADER)) return authRequired(printer);
  if (from !== null && res.headers.has(WAIT_HEADER)) return wait(rec, from, Number(res.headers.get(WAIT_HEADER)), now);
  const out = new Response(res.body, res);
  // Which installation answered: the settings page's Test checks it.
  out.headers.set("X-PiNozCam-Install", rec.install);
  // Hand out (or renew, past half its life) the gate cookie on password-authenticated responses.
  if (basic && gateExp - now <= GATE_TTL / 2) out.headers.append("Set-Cookie", await gateCookieHeader(rec, now));
  return out;
}

// A request without the login: 401, except for what a signed camera address
// opens. It takes no query, no cookie and no other header to the board, and
// brings none of the gateway's own back.
async function view(request: Request, env: Env, rec: ActiveRecord, rest: string, now: number): Promise<Response> {
  const agent = request.headers.get("User-Agent"), why = await viewRefusal(request, rec, rest, now);
  if (why !== null) {
    count(rec.printer, rest, why, agent);
    if (why === "ended") return viewEnded();
    if (why === "often") return text(429, "PiNozCam: too many requests\n");
    return refuse(request, env, rec, now);
  }
  const note = takeCounts(rec.printer);
  let res: Response;
  try {
    res = await forward(request, env, {
      kind: "client", printer: rec.printer, install: rec.install, credVersion: rec.credVersion, path: rest, view: true,
      ...(note === null ? {} : { note }),
    });
  } catch {
    return noObject();
  }
  if (res.status >= 400) count(rec.printer, rest, "answered " + res.status, agent);
  if (res.headers.has(OUTDATED_HEADER)) return authRequired(rec.printer);
  const out = new Response(res.body, res);
  if (!out.headers.has("Cache-Control")) out.headers.set("Cache-Control", "no-store");
  return out;
}

async function boardLink(request: Request, env: Env, printer: string): Promise<Response> {
  const reg = registry(env);
  if (!reg.byPrinter.get(printer)?.length) return notFound();
  if ((request.headers.get("Upgrade") || "").toLowerCase() !== "websocket") return text(426, "expected websocket\n");
  if (request.headers.get("X-PiNozCam-Protocol") !== "2") return text(400, "PiNozCam: board protocol 2 required\n");
  const rec = reg.byInstall.get(request.headers.get("X-PiNozCam-Install") ?? "");
  if (!rec || rec.state !== "active" || rec.printer !== printer || !boardKeyOk(request, rec)) {
    return text(403, "forbidden\n");
  }
  return forward(request, env, { kind: "board", printer, install: rec.install, credVersion: rec.credVersion });
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const target = rawTarget(request.url);
    // Cloudflare answers http:// too. Nothing is served there and no login
    // asked for, so no password crosses the network in clear text. (Browsers
    // never use it: all of .dev is https only for them.) A gateway that runs
    // on this computer for a test has no https, so its own address is served.
    const http = /^http:\/\/(?!127\.0\.0\.1[:/]|localhost[:/])([^/?#]+)/i.exec(request.url);
    if (http) return redirect(`https://${http[1]}${boardPath(target.path, target.query)}`);
    const route = parsePath(target.path);
    switch (route.kind) {
      case "bad": return badPath();
      case "not_found": return notFound();
      case "board": return boardLink(request, env, route.printer);
      case "manage": return manage(request, env, route.endpoint);
      case "printer": return client(request, env, route.printer, route.rest, target.query);
    }
  },
} satisfies ExportedHandler<Env>;

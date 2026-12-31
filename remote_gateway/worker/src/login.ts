// The login page of a browser: a passkey (passkey.ts), or the printer's login
// name and password. Only a browser that opens an address in a tab gets it,
// told by the Sec-Fetch headers no script and no app sets; every other request
// keeps the 401 it always had, because the phone apps need its
// WWW-Authenticate. Whoever forges them gets a page, not a way in.
//
//   any address of the printer, no login    the page; after the login that
//                                           address opens, or the home page
//                                           when it could do something
//   /<printer>/__pinozcam_login             the page, also with a login: to
//                                           add a passkey
//   /<printer>/__pinozcam_login/<action>    what the page asks (POST, JSON)
//
// A printer at the root (platform.ts) has the same without /<printer>.
//
// A right answer brings the gate cookie (auth.ts), as the password does in
// the browser's own dialog. OctoPrint's login comes after it, as always.
import { basicMatches, boardKeyOk, gateCookieHeader } from "./auth.ts";
import type { Env } from "./env.ts";
import { addressKey } from "./guard.ts";
import { printerStub } from "./manage.ts";
import { page } from "./loginpage.ts";
import { newChallenge, readLogin, readNewPasskey, userHandle } from "./passkey.ts";
import { ownerOf } from "./passkeystore.ts";
import type { Owner, Problem } from "./passkeystore.ts";
import { homeOf } from "./platform.ts";
import type { ActiveRecord } from "./records.ts";
import { json, waitText } from "./responses.ts";
import { remember, waitsUntil, wrongLogin } from "./waits.ts";

const LOGIN = "/__pinozcam_login";
const MAX_BODY = 12 * 1024;

// Whether a browser opens this address in a tab. Not a camera's address: the
// app that has it expects the answer it always got (view.ts).
export function opensPage(request: Request, rest: string): boolean {
  return request.method === "GET" && request.headers.get("Sec-Fetch-Mode") === "navigate"
    && request.headers.get("Sec-Fetch-Dest") === "document" && !rest.startsWith("/__pinozcam_webcam/");
}

export async function loginPage(request: Request, rec: ActiveRecord, now: number): Promise<Response> {
  // Opened from a link on another site a browser leaves the cookie at home
  // (SameSite=Strict); the page then asks once more, from here.
  const again = request.headers.get("Sec-Fetch-Site") === "cross-site";
  return page({ printer: rec.printer, base: homeOf(rec), challenge: await newChallenge(rec, "get", now), again });
}

const refused = (status: number, error: string, more: Record<string, unknown> = {}): Response => json(status, { error, ...more });
const gone = (): Response => refused(503, "unavailable");

function mustWait(seconds: number): Response {
  const res = refused(429, "wait", { time: waitText(seconds) });
  res.headers.set("Retry-After", String(seconds));
  return res;
}

async function letIn(rec: ActiveRecord, now: number, more: Record<string, unknown> = {}): Promise<Response> {
  const res = json(200, { ok: true, ...more });
  res.headers.append("Set-Cookie", await gateCookieHeader(rec, now));
  return res;
}

interface Asked {
  env: Env;
  rec: ActiveRecord;
  who: Owner;
  url: URL;
  from: string;
  now: number;
  body: Record<string, unknown>;
  // The printer's own board asks (its key is there).
  board: boolean;
}

// The password goes the way of every other login: one count of wrong ones
// (guard.ts), and while an address waits the right one gets the same answer.
async function password({ env, rec, who, from, now, body, board }: Asked): Promise<Response> {
  const { login, password: word } = body;
  if (typeof login !== "string" || typeof word !== "string" || login.length + word.length > 512) return refused(400, "malformed");
  const auth = "Basic " + btoa(String.fromCharCode(...new TextEncoder().encode(`${login}:${word}`)));
  if (!await basicMatches(rec, auth)) {
    const until = await wrongLogin(env, rec, from, auth, now);
    return until === null ? gone() : until > now ? mustWait(until - now) : refused(403, "wrong");
  }
  const known = waitsUntil(rec, from);
  if (known > now) return mustWait(known - now);
  let answer;
  try { answer = await printerStub(env, rec.printer).passwordLogin(who, from); } catch { return gone(); }
  if ("until" in answer) {
    remember(rec, from, answer.until);
    return mustWait(answer.until - now);
  }
  if ("problem" in answer) return answer.problem === "outdated" ? refused(403, "wrong") : gone();
  // Whoever typed the password may add a passkey, for as long as the challenge holds.
  return letIn(rec, now, {
    challenge: await newChallenge(rec, "create", now), user: await userHandle(rec), passkeys: answer.passkeys,
    // The board of a PiNozCam that did not keep it gets the key of its login
    // back: with it a new printer name keeps the passkeys (control.py).
    ...(board ? { cookieKey: rec.cookieKey } : {}),
  });
}

async function passkey({ env, rec, who, url, from, now, body }: Asked): Promise<Response> {
  const given = await readLogin(rec, body, url, now);
  if (typeof given === "string") return refused(403, given);
  let problem: Problem | "conflict" | null;
  try { problem = await printerStub(env, rec.printer).passkeyLogin(who, from, given); } catch { return gone(); }
  return problem === null ? letIn(rec, now) : problem === "conflict" ? gone() : refused(403, problem);
}

async function add({ env, rec, who, url, from, now, body }: Asked): Promise<Response> {
  const given = await readNewPasskey(rec, body, url, now);
  if (typeof given === "string") return refused(403, given);
  const name = typeof body["name"] === "string" && /^[A-Za-z0-9 ]{1,40}$/.test(body["name"]) ? body["name"] : "Browser";
  let problem: Problem | "conflict" | null;
  try { problem = await printerStub(env, rec.printer).addPasskey(who, from, given, name); } catch { return gone(); }
  return problem === null ? json(200, { ok: true }) : problem === "conflict" ? gone() : refused(403, problem);
}

const ACTIONS: Record<string, (asked: Asked) => Promise<Response>> = {
  password, passkey, add,
  // A new challenge for a page that was open for long.
  challenge: async ({ rec, now }) => json(200, { challenge: await newChallenge(rec, "get", now) }),
};

// The answer to a request below LOGIN, or null: it is not one of the page's.
// `began`: when the request came.
export async function loginStep(request: Request, env: Env, rec: ActiveRecord, rest: string, began: number): Promise<Response | null> {
  if (rest !== LOGIN && !rest.startsWith(LOGIN + "/")) return null;
  if (rest === LOGIN || rest === LOGIN + "/") return opensPage(request, rest) ? loginPage(request, rec, began) : null;
  const action = Object.hasOwn(ACTIONS, rest.slice(LOGIN.length + 1)) ? ACTIONS[rest.slice(LOGIN.length + 1)] : undefined;
  const url = new URL(request.url), h = request.headers;
  // Only from the page itself. JSON from another site would need a preflight,
  // which has no answer here, and its Origin is another one.
  if (!action || request.method !== "POST" || h.get("Origin") !== "https://" + url.host
    || !/^application\/json\b/i.test(h.get("Content-Type") ?? "")) return null;
  const size = h.get("Content-Length") ?? "";
  if (!/^[0-9]{1,6}$/.test(size) || Number(size) > MAX_BODY) return refused(413, "malformed");
  let body: unknown;
  try { body = await request.json(); } catch { return refused(400, "malformed"); }
  if (typeof body !== "object" || body === null) return refused(400, "malformed");
  // The body may have taken minutes to come: every end is looked at from here.
  const now = Math.floor(Date.now() / 1000);
  return action({
    env, rec, url, now, body: body as Record<string, unknown>, from: addressKey(h.get("CF-Connecting-IP")),
    who: await ownerOf(rec, url.hostname), board: boardKeyOk(request, rec),
  });
}

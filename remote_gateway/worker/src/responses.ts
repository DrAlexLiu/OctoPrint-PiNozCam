// The Worker's own answers. Nothing here names a printer except the 401's
// realm, which is the path the client asked for.
export type Unavailable = "off" | "offline" | "unreachable" | "conflict" | "unavailable";

const NO_STORE = "no-store";

// The one generic 404: the same bytes for the root, unknown and reserved
// paths, unregistered printers, refused management calls.
export function notFound(): Response {
  return new Response("Not found\n", {
    status: 404, headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": NO_STORE },
  });
}

export function text(status: number, body: string): Response {
  return new Response(body, {
    status, headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": NO_STORE },
  });
}

export function badPath(): Response {
  return text(400, "PiNozCam: bad path\n");
}

export function json(status: number, body: unknown): Response {
  return Response.json(body, { status, headers: { "Cache-Control": NO_STORE } });
}

export function unavailable(state: Unavailable, error: string): Response {
  return Response.json({ error, state }, {
    status: 503, headers: { "X-PiNozCam-State": state, "Cache-Control": NO_STORE },
  });
}

export const CONFLICT_MSG = "printer name conflict";

// The printer's object cannot be reached, most likely because the free plan's
// requests of the day are used up. It keeps the count of wrong passwords
// (guard.ts), so a wrong and a right one must get this same answer: nobody
// can then tell which one was right.
export function noObject(): Response {
  return unavailable("unavailable", "the gateway cannot work now; Cloudflare's daily limit may be used up");
}

export function authRequired(printer: string): Response {
  return new Response("PiNozCam: authentication required\n", {
    status: 401,
    headers: { "WWW-Authenticate": `Basic realm="PiNozCam ${printer}", charset="UTF-8"`, "Cache-Control": NO_STORE },
  });
}

// How long a wait is, in words: "1 minute", "5 minutes", "4 hours".
export function waitText(seconds: number): string {
  const minutes = Math.max(1, Math.ceil(seconds / 60));
  const [n, unit] = minutes < 120 ? [minutes, "minute"] : [Math.ceil(minutes / 60), "hour"];
  return `${n} ${unit}${n === 1 ? "" : "s"}`;
}

// The same for a wrong password and for the right one.
export function tooManyWrong(seconds: number): Response {
  const res = text(429, `PiNozCam: too many wrong passwords. Try again in ${waitText(seconds)}.\n`);
  res.headers.set("Retry-After", String(seconds));
  return res;
}

// A signed camera address that was real and is over: no login would help.
export function viewEnded(): Response {
  return text(403, "PiNozCam: this camera address has ended. Close the app and open it again.\n");
}

export function redirect(location: string): Response {
  return new Response(null, { status: 308, headers: { Location: location, "Cache-Control": NO_STORE } });
}

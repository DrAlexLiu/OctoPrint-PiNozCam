// The link to the picture of one alert, for a phone notification: nobody can
// log in there, so the address carries the right itself.
//   /__pinozcam_picture/<id>.<end>.<signature>.jpg
// below the printer's name, or at the root (platform.ts).
// The board signs it with its key (gateway/pictures.py), so a wrong one ends
// here and wakes nothing. It opens this one picture until its end: a login or
// a cookie beside it changes nothing, and the board gets no header of the
// request. What comes back is a picture and nothing else, whatever the board
// answered.
import { sameSecret } from "./auth.ts";
import { PICTURE_MAX_S, PICTURE_PER_MINUTE } from "./constants.ts";
import { pictureSignature } from "./records.ts";
import type { ActiveRecord } from "./records.ts";
import { notFound, text } from "./responses.ts";
import { OUTDATED_HEADER } from "./route.ts";
import { often } from "./view.ts";

const PLACE = "/__pinozcam_picture/";
const LINK = /^\/__pinozcam_picture\/([0-9a-f]{32})\.([1-9][0-9]{9,11})\.([A-Za-z0-9_-]{43})\.jpg$/;

export const isPicture = (rest: string): boolean => rest.startsWith(PLACE);

const ended = (): Response => text(410, "PiNozCam: this link has ended.\n");

// Why this request gets no picture; null: ask the board. `rest` is the path
// below the printer's name.
export async function pictureRefusal(request: Request, rec: ActiveRecord, rest: string, query: string | null,
  now: number): Promise<Response | null> {
  const m = LINK.exec(rest);
  if (!m || query !== null) return notFound();
  const [, id, end, signature] = m as unknown as [string, string, string, string];
  if (!sameSecret(signature, await pictureSignature(rec, id, end))) return notFound();
  if (often(signature, now, PICTURE_PER_MINUTE)) return text(429, "PiNozCam: too many requests\n");
  if (request.method !== "GET" || request.headers.has("Upgrade")) return text(405, "PiNozCam: GET only\n");
  return Number(end) <= now || Number(end) > now + PICTURE_MAX_S ? ended() : null;
}

// The board's answer as the client gets it. The headers are the Worker's own:
// a picture that no page can run, frame or keep.
export function pictureAnswer(res: Response): Response {
  if (res.status !== 200) {
    res.body?.cancel().catch(() => {});
    if (res.status === 429) return text(429, "PiNozCam: too many requests\n");
    // Outdated: this Worker still has the login before the present one.
    if (res.status === 404 || res.status === 410 || res.headers.has(OUTDATED_HEADER)) return ended();
    return text(503, "PiNozCam: the picture cannot be loaded now.\n");
  }
  const headers = new Headers({
    "Content-Type": "image/jpeg", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; sandbox",
    "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex",
  });
  return new Response(res.body, { headers });
}

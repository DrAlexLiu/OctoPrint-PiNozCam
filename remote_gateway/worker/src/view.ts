// The camera page OctoApp shows (gateway/board.py app_settings) is opened by
// the app's web view without the printer's login. Its address carries a
// signature instead: below one camera's alias
//   <end>.<user>.<signature>/view | stream | live/sessions[/<id>/<action>]
// The board signs it with its key, which this Worker has in the printer's
// record, so a wrong one ends here and wakes nothing. Such an address opens
// these names and nothing else. Whether its user may still look, the board
// decides; the printer's object lets it through only while the board says
// that the setting is on (gateway.ts, "view on").
import { sameSecret } from "./auth.ts";
import { VIEW_MAX_BODY, VIEW_MAX_S, VIEW_PER_MINUTE } from "./constants.ts";
import { viewSignature } from "./records.ts";
import type { ActiveRecord } from "./records.ts";

const CAMERA = "/__pinozcam_webcam/";
const SIGNED = /^\/__pinozcam_webcam\/([0-9a-f]{32})\/([1-9][0-9]{9,11})\.([0-9a-f]{16})\.([A-Za-z0-9_-]{43})(\/.*)?$/;
const PAGE = /^\/(?:view(?:-(?=[hvr])h?v?r?)?|stream)$/;
const LIVE = /^\/live\/sessions(?:\/[A-Za-z0-9_-]{1,64}\/(?:answer|candidates|renew|close))?$/;

// Why a request without a login was not let in. "login" and "signature" are
// what anybody can cause, the others only somebody with a real address.
// "far": an end beyond a day, as an older board gives it; such an address
// needs the login.
export type Refusal = "login" | "signature" | "path" | "ended" | "far" | "size" | "often";

// Requests of one address in the current minute. In this isolate's memory:
// it keeps a page that runs wild (or somebody with the address) from
// flooding the board. Only real addresses get here, so there are few.
const recent = new Map<string, number>();
let minute = 0;

export function often(signature: string, now: number, most = VIEW_PER_MINUTE): boolean {
  if (Math.floor(now / 60) !== minute) {
    minute = Math.floor(now / 60);
    recent.clear();
  }
  const n = (recent.get(signature) ?? 0) + 1;
  recent.set(signature, n);
  return n > most;
}

// null: let it in. `rest` is the path below the printer's name.
export async function viewRefusal(request: Request, rec: ActiveRecord, rest: string, now: number): Promise<Refusal | null> {
  const m = SIGNED.exec(rest);
  if (!m) return "login";
  const [, token, end, user, signature, name] = m as unknown as [string, string, string, string, string, string | undefined];
  if (!sameSecret(signature, await viewSignature(rec, token, end, user))) return "signature";
  if (often(signature, now)) return "often";
  const get = request.method === "GET" && PAGE.test(name ?? "");
  if (!get && !(request.method === "POST" && LIVE.test(name ?? ""))) return "path";
  if (request.headers.has("Upgrade")) return "path";
  if (Number(end) <= now) return "ended";
  if (Number(end) > now + VIEW_MAX_S) return "far";
  const size = request.headers.get("Content-Length") ?? "";
  if (!get && !(/^[0-9]{1,6}$/.test(size) && Number(size) <= VIEW_MAX_BODY)) return "size";
  return null;
}

// ------------------------------------------------------------- the record
// What was refused below a camera's address, for the board's log: counted
// here, and sent along with the next request that gets in anyway, so that
// nobody without a login or a signature can make the board do anything. The
// counts are this isolate's, so some may never arrive.
const refused = new Map<string, Map<string, number>>();

export function count(printer: string, rest: string, what: string, userAgent: string | null): void {
  if (!rest.startsWith(CAMERA)) return;
  const by = refused.get(printer) ?? new Map<string, number>();
  const line = `${what} (${/^Mozilla\//.test(userAgent ?? "") ? "web page" : "app"})`;
  by.set(line, (by.get(line) ?? 0) + 1);
  refused.set(printer, by);
}

export function takeCounts(printer: string): string | null {
  const by = refused.get(printer);
  if (!by) return null;
  refused.delete(printer);
  return "camera addresses asked for without the login and refused: "
    + [...by].map(([line, n]) => `${line} ${n}`).join(", ");
}

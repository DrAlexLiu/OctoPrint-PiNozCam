// Control messages on the board's WebSocket (text frames, JSON), protocol 2.
// What each one means: remote_gateway/README.md, "Wire protocol". The other
// side is octoprint_pinozcam/gateway/board.py.
//
//   to the board:   hello, req, req_end, ws, ws_close, cancel, pause, resume, note, push, data
//   from the board: res, end, err, credit, ws_close, drop_clients, state, push, data
//
// On the data link (datalink.ts) only req_end, end, err and bodies.
//
// Unknown ops and unknown fields from the board are ignored.

export type HeaderPairs = [string, string][];

// What the Worker tells the board about a client request or WebSocket.
// `prefix` is "/" + the printer the Worker routed on, or "" for one at the
// root (platform.ts), never client input; `path` is the rest of the raw path
// plus the query.
export interface RequestMeta {
  id: number;
  path: string;
  headers: HeaderPairs;
  ip: string;
  host: string;
  prefix: string;
}

export interface Hello {
  op: "hello";
  protocol: number;
  printer: string;
  prefix: string;
  origin: string;
  install: string;
  credVersion: number;
  build: number;
}

// The rest of the body `id` changes to the data link (datalink.ts): `at` bytes
// of it came here. `ok`: the other side's answer.
type Move = { op: "data"; id: number; at: number } | { op: "data"; id: number; ok: boolean };

export type ToBoard =
  | Hello
  // length: of the client's body, only for a board that opens a data link.
  | ({ op: "req"; method: string; body: boolean; length?: number } & RequestMeta)
  | { op: "req_end"; id: number }
  | ({ op: "ws" } & RequestMeta)
  | { op: "ws_close"; id: number }
  | { op: "cancel"; id: number }
  | { op: "pause"; id: number }
  | { op: "resume"; id: number }
  | { op: "note"; msg: string }
  // What came of the board's push with this id: of each browser, or of all of it.
  | { op: "push"; id: number; results?: Record<string, string>; error?: string }
  // What the board has to show when it opens its data link.
  | { op: "data"; ticket: string }
  | Move;

export type FromBoard =
  // length: of the body, if the board passes it on as OctoPrint sends it.
  | { op: "res"; id: number; status: number; headers: HeaderPairs; length?: number }
  | { op: "end"; id: number }
  | { op: "err"; id: number; status?: number; msg?: string; state?: string }
  // Of an upload: the board has the first `got` bytes, and may be sent `n`.
  | { op: "credit"; id: number; got: number; n: number }
  // code: OctoPrint's own; none if its socket broke or never opened.
  | { op: "ws_close"; id: number; code?: number }
  | { op: "drop_clients" }
  | { op: "state"; state: string }
  // A notification for browsers; push.ts reads the rest of it.
  | { op: "push"; id: number; raw: Record<string, unknown> }
  | Move;

export function encode(m: ToBoard): string {
  return JSON.stringify(m);
}

const isId = (v: unknown): v is number => typeof v === "number" && Number.isInteger(v) && v >= 0 && v <= 0xffffffff;
const isSize = (v: unknown): v is number => typeof v === "number" && Number.isSafeInteger(v) && v >= 0;

function isHeaderPairs(v: unknown): v is HeaderPairs {
  return Array.isArray(v) && v.every((p) => Array.isArray(p) && p.length === 2
    && typeof p[0] === "string" && typeof p[1] === "string");
}

// A control message from the board, checked at run time: the board is a
// separate program (board.py), so its JSON is input, not a typed value.
// null for anything that is not one of the messages above.
export function parseFromBoard(text: string): FromBoard | null {
  let m: unknown;
  try { m = JSON.parse(text); } catch { return null; }
  if (typeof m !== "object" || m === null) return null;
  const o = m as Record<string, unknown>;
  switch (o["op"]) {
    case "res":
      return isId(o["id"]) && typeof o["status"] === "number" && (o["headers"] === undefined || isHeaderPairs(o["headers"]))
        ? { op: "res", id: o["id"], status: o["status"], headers: (o["headers"] as HeaderPairs | undefined) ?? [],
          ...(isSize(o["length"]) ? { length: o["length"] } : {}) }
        : null;
    case "end":
      return isId(o["id"]) ? { op: "end", id: o["id"] } : null;
    case "err": {
      if (!isId(o["id"])) return null;
      const out: FromBoard = { op: "err", id: o["id"] };
      if (typeof o["status"] === "number") out.status = o["status"];
      if (typeof o["msg"] === "string") out.msg = o["msg"];
      if (typeof o["state"] === "string") out.state = o["state"];
      return out;
    }
    case "credit":
      return isId(o["id"]) && isSize(o["got"]) && isSize(o["n"])
        ? { op: "credit", id: o["id"], got: o["got"], n: o["n"] } : null;
    case "data":
      if (!isId(o["id"])) return null;
      if (typeof o["ok"] === "boolean") return { op: "data", id: o["id"], ok: o["ok"] };
      return isSize(o["at"]) ? { op: "data", id: o["id"], at: o["at"] } : null;
    case "ws_close":
      return isId(o["id"]) ? { op: "ws_close", id: o["id"], ...(isSize(o["code"]) ? { code: o["code"] } : {}) } : null;
    case "drop_clients":
      return { op: "drop_clients" };
    case "state":
      return typeof o["state"] === "string" ? { op: "state", state: o["state"] } : null;
    case "push":
      return isId(o["id"]) ? { op: "push", id: o["id"], raw: o } : null;
    default:
      return null;
  }
}

// The code an app's socket is closed with when OctoPrint's is: OctoPrint's
// own, if a close frame may carry it, else 1012 (service restart). OctoPrint's
// page connects again after every code but 1000, so it gets that one only
// from OctoPrint itself.
export function closeCode(code: number | undefined): number {
  const sendable = code !== undefined
    && ((code >= 1000 && code <= 1003) || (code >= 1007 && code <= 1014) || (code >= 3000 && code <= 4999));
  return sendable ? code : 1012;
}

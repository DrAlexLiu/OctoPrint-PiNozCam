// Control messages on the board's WebSocket (text frames, JSON), protocol 2.
// What each one means: remote_gateway/README.md, "Wire protocol". The other
// side is octoprint_pinozcam/gateway/board.py.
//
//   to the board:   hello, req, req_end, ws, ws_close, cancel, pause, resume, note
//   from the board: res, end, err, ws_close, drop_clients, state
//
// Unknown ops and unknown fields from the board are ignored.

export type HeaderPairs = [string, string][];

// What the Worker tells the board about a client request or WebSocket.
// `prefix` is "/" + the printer the Worker routed on, never client input;
// `path` is the rest of the raw path plus the query.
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

export type ToBoard =
  | Hello
  | ({ op: "req"; method: string; body: boolean } & RequestMeta)
  | { op: "req_end"; id: number }
  | ({ op: "ws" } & RequestMeta)
  | { op: "ws_close"; id: number }
  | { op: "cancel"; id: number }
  | { op: "pause"; id: number }
  | { op: "resume"; id: number }
  | { op: "note"; msg: string };

export type FromBoard =
  | { op: "res"; id: number; status: number; headers: HeaderPairs }
  | { op: "end"; id: number }
  | { op: "err"; id: number; status?: number; msg?: string; state?: string }
  | { op: "ws_close"; id: number }
  | { op: "drop_clients" }
  | { op: "state"; state: string };

export function encode(m: ToBoard): string {
  return JSON.stringify(m);
}

const isId = (v: unknown): v is number => typeof v === "number" && Number.isInteger(v) && v >= 0 && v <= 0xffffffff;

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
        ? { op: "res", id: o["id"], status: o["status"], headers: (o["headers"] as HeaderPairs | undefined) ?? [] }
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
    case "ws_close":
      return isId(o["id"]) ? { op: "ws_close", id: o["id"] } : null;
    case "drop_clients":
      return { op: "drop_clients" };
    case "state":
      return typeof o["state"] === "string" ? { op: "state", state: o["state"] } : null;
    default:
      return null;
  }
}

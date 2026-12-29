// The board's second connection to its printer's object, the data link: large
// bodies and camera streams go there, so that a command does not stand behind
// what of them is on its way already. The board opens it when it has something
// for it and closes it some seconds after the last. Everything else, and every
// word about a body (credit, pause, resume, cancel), stays on the board link.
//
// A body changes to it at most once, and its order needs no numbers for each
// piece (contract 6.8): its sender says on the board link how much of it went
// there (`at`) and sends nothing more of it until the other side, which then
// has all of that, answers `ok`. From there on the rest and the end of the body
// come on the data link only. A piece or an end on the other link ends the
// request, and so does the end of the data link.
const TAG = "data";

export interface DataAttachment {
  role: "data";
  gen: number; // of the board link it belongs to
  n: number; // the newest one of that link counts
}

// What only the holder of one board link knows: sent on that link, shown when
// the data link is opened. 256 random bits.
export function newTicket(): string {
  return [...crypto.getRandomValues(new Uint8Array(32))].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export class DataLinks {
  // In memory only, as Gateway.gone.
  private readonly gone = new WeakSet<WebSocket>();

  constructor(private readonly ctx: DurableObjectState) {}

  all(): WebSocket[] {
    return this.ctx.getWebSockets(TAG).filter((ws) => !this.gone.has(ws));
  }

  // The data link of the board link `gen`.
  of(gen: number): WebSocket | null {
    let best: WebSocket | null = null, n = -1;
    for (const ws of this.all()) {
      const att = ws.deserializeAttachment() as DataAttachment | null;
      if (att && att.gen === gen && att.n > n) { best = ws; n = att.n; }
    }
    return best;
  }

  accept(gen: number): Response {
    const pair = new WebSocketPair();
    this.ctx.acceptWebSocket(pair[1], [TAG]);
    pair[1].serializeAttachment({ role: "data", gen, n: Date.now() } satisfies DataAttachment);
    return new Response(null, { status: 101, webSocket: pair[0] });
  }

  // Counts no more from here on. False: it did not before.
  end(ws: WebSocket, code: number, reason: string): boolean {
    if (this.gone.has(ws)) return false;
    this.gone.add(ws);
    try { ws.close(code, reason); } catch { /* closing */ }
    return true;
  }
}

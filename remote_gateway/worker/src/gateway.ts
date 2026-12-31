// The Gateway Durable Object (protocol 2). One instance per printer,
// env.GATEWAY.idFromName(<printer name>): that printer's board WebSocket,
// the client HTTP requests and app WebSockets multiplexed onto it, and the
// claim of the printer's name. Nothing in one instance reaches another, so a
// printer going offline, reconnecting or changing its password leaves every
// other printer alone. One more instance, idFromName("__control"), holds the
// removal freeze, and one for each installation its newest login, its passkeys
// (passkeystore.ts) and its push key (push.ts); those never see client traffic.
//
// The Worker authenticates before it wakes an instance; what it routed
// arrives in the internal route header (route.ts).
import { DurableObject } from "cloudflare:workers";
import { fromOtherWebsite, sameSecret } from "./auth.ts";
import { BOARD_STALL_MS, BROWSER_TIMEOUT_MS, CHUNK, CLAIM_GRACE_S, CRED_GRACE_S, FREEZE_S, HEAD_TIMEOUT_MS, HIGH_BYTES,
  LINK_POLL_MS, LOW_BYTES, MOVE_BYTES, NULL_BODY, SILENT_MS, UPLOAD_IDLE_MS } from "./constants.ts";
import { DataLinks, newTicket } from "./datalink.ts";
import type { DataAttachment } from "./datalink.ts";
import { installationStub } from "./env.ts";
import type { Env } from "./env.ts";
import { answers, boardHeaders } from "./filter.ts";
import { newGuard, right, waiting, wrong } from "./guard.ts";
import type { Guard } from "./guard.ts";
import { KIND_BINARY, KIND_BODY, KIND_TEXT, frame, parseFrame } from "./frames.ts";
import { Logins } from "./passkeystore.ts";
import type { Login, LoginAnswer, NewPasskey, Owner, Passkey, Problem } from "./passkeystore.ts";
import { prefixOf } from "./platform.ts";
import { closeCode, encode, parseFromBoard } from "./protocol.ts";
import type { FromBoard, RequestMeta, ToBoard } from "./protocol.ts";
import { PUSH_KEY, PUSH_PATH, Push, pushKey } from "./push.ts";
import { registry, soleRecord } from "./registry.ts";
import { CONFLICT_MSG, authRequired, notFound, text, tooManyWrong, unavailable, viewEnded, waitText } from "./responses.ts";
import type { Unavailable } from "./responses.ts";
import { OUTDATED_HEADER, WAIT_HEADER, readRoute } from "./route.ts";
import type { RouteMeta } from "./route.ts";
import { GATEWAY_BUILD, GATEWAY_PROTOCOL } from "./version.ts";
import type { PushKey } from "./webpush.ts";

const enc = new TextEncoder();
const dec = new TextDecoder();

const nowS = (): number => Math.floor(Date.now() / 1000);

type Attachment =
  // view: what the board said last about signed camera addresses. credit: it
  // gives credit for uploads, and each may start with so many bytes.
  // credVersion: of the record that its key was compared with. pictures: it
  // serves the pictures of alerts. data: it can open a data link, and shows
  // this ticket for it. root: its printer is at the root (platform.ts).
  | { role: "board"; gen: number; printer: string; install: string; credVersion?: number; view?: boolean; credit?: number;
      pictures?: true; data?: string; root?: true }
  | DataAttachment
  // install and credVersion: the credentials the socket was opened under.
  | { role: "app"; id: number; install: string; credVersion: number; printer: string };

// The claim of a printer name, in that printer's instance.
export interface Claim {
  owner: string;
  claimedAt: number;
  printer: string;
}

// The newest credentials version a Worker named for this printer, and when;
// keyVersion: the version that brought the board key it has (records.ts).
interface Seen {
  install: string;
  credVersion: number;
  keyVersion?: number;
  at: number;
}
// The removal freeze, in the __control instance.
export interface Freeze {
  holder: string;
  until: number;
}

// The answer a waiting client gets: the board's head, or an error.
type Head = Extract<FromBoard, { op: "res" }> | { op: "err"; status: number; msg: string; state?: Unavailable };

interface EndReason {
  status: number;
  msg: string;
  state?: Unavailable;
}

interface StreamState {
  id: number;
  // The answer's body, from its head on.
  writer: WritableStreamDefaultWriter<Uint8Array> | null;
  readable: ReadableStream<Uint8Array> | null;
  noBody: boolean; // a HEAD request
  queued: number;
  paused: boolean;
  done: boolean;
  headSeen: boolean;
  // The client's upload while it is being relayed; the timers and the reader
  // are released by endStream(), whichever way the request ends.
  reader: ReadableStreamDefaultReader<Uint8Array> | null;
  uploadTimer: number | null;
  headTimer: number | null;
  uploadStopped: Promise<void>;
  resolveUploadStopped: () => void;
  // The upload's bytes: sent to the board, on the board (got), and allowed
  // (limit; null: this board gives no credit). free: allowed from the start.
  sent: number;
  got: number;
  limit: number | null;
  free: number;
  creditCame: () => void;
  // The data link that the rest of the answer comes on, and the one that the
  // rest of the upload goes to (datalink.ts); null: the board link. received:
  // of the answer. stays: the board said that the upload does not change to it.
  down: WebSocket | null;
  up: WebSocket | null;
  stays: WebSocket | null;
  received: number;
  moveSaid: (ok: boolean) => void;
  resolveHead: (m: Head) => void;
}

const BROKEN: EndReason = { status: 502, msg: "the connection for large transfers broke" };

function attachment(ws: WebSocket): Partial<Attachment> & { role?: string } {
  return (ws.deserializeAttachment() as Attachment | null) || {};
}

function boardGen(ws: WebSocket): number {
  const att = attachment(ws);
  return att.role === "board" ? att.gen || 0 : 0;
}

const CLAIM_KEY = "claim";
const FREEZE_KEY = "freeze";
const SEEN_KEY = "seen";
const GUARD_KEY = "guard";
// Set when the board said {op: "state", state: "off"}; cleared by a new link.
const OFF_KEY = "off";

export class Gateway extends DurableObject<Env> {
  // HTTP requests in flight. Kept in memory only: a pending request keeps
  // the object awake, while app WebSockets survive hibernation via tags.
  streams = new Map<number, StreamState>();
  // Board links whose close this object has handled; the runtime may still
  // list a closing socket for a while. In memory only: after hibernation a
  // closed socket is no longer listed.
  private gone = new WeakSet<WebSocket>();
  // When a board link last brought a message. In memory only: this object
  // sleeps after 10 s of silence, so its last ping is about as new.
  private heard = new WeakMap<WebSocket, number>();
  private readonly data = new DataLinks(this.ctx);
  // The stored Seen; undefined until it was read.
  private seen: Seen | null | undefined;
  // False: `seen` could not be written yet (learn).
  private seenStored = true;
  // The stored Guard (guard.ts); undefined until it was read.
  private guard: Guard | undefined;
  // The one with the wrong tries that could not be written yet (wrongLogin).
  private unsaved: Guard | undefined;

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    // Board keepalive answered at the edge without waking the object.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
  }

  // ------------------------------------------------------------ claims
  // Called by the Worker over RPC. Each runs without an await, so the
  // object's one-request-at-a-time rule serializes concurrent claims.

  claimRecord(): Claim | null {
    return this.ctx.storage.kv.get<Claim>(CLAIM_KEY) ?? null;
  }

  // A probe also says which credentials version its Worker has.
  claimOwner(install?: string, credVersion?: number, keyVersion?: number): string | null {
    const owner = this.claimRecord()?.owner ?? null;
    if (owner !== null && owner === install && credVersion) this.learn(install, credVersion, keyVersion);
    return owner;
  }

  // ------------------------------------------------------------ versions
  // A new version of the Worker (every record written makes one) does not
  // reach everything at once. Cloudflare's servers get it one by one, so a
  // Worker with the old password may ask after one with the new password
  // did; and an object that is busy, with a camera stream for example, keeps
  // the env it started with, so its own env may be older than what the
  // Workers in front of it know. There is one object per printer: what it
  // was told last about the credentials decides.
  private seenCred(): Seen | null {
    if (this.seen === undefined) this.seen = this.ctx.storage.kv.get<Seen>(SEEN_KEY) ?? null;
    return this.seen;
  }

  // The lowest credentials version that still counts for `install`. Only
  // for CRED_GRACE_S after the change: an installation whose settings were
  // restored from a backup may count from a lower version again.
  credFloor(install: string): number {
    const s = this.seenCred();
    return s && s.install === install && nowS() - s.at <= CRED_GRACE_S ? s.credVersion : 0;
  }

  // A new version ends the older ones at once. Its own requests fail until it
  // is written: put() throws, and the Worker answers "unavailable".
  learn(install: string, credVersion: number, keyVersion = 0): void {
    if (credVersion < this.credFloor(install)) return;
    const s = this.seenCred(), mine = s?.install === install ? s : null, had = mine?.keyVersion ?? 0;
    const same = mine?.credVersion === credVersion && this.seenStored;
    // Not every caller names the key: what is known about it stays.
    const key = Math.max(keyVersion, had <= credVersion ? had : 0);
    if (same && key === had) return;
    this.seen = { install, credVersion, keyVersion: key, at: same ? mine.at : nowS() };
    this.seenStored = false;
    this.ctx.storage.kv.put(SEEN_KEY, this.seen);
    this.seenStored = true;
    // A new board key: whoever holds the link with the old one, a copy of the
    // board's SD card for example, loses it now and not at the next request.
    this.pruneBoards();
  }

  // Whether the board key that a Worker compared with a record of this
  // credentials version was replaced since: the newest version that this
  // object knows, from its env or from a Worker, names the one that brought
  // the key which counts.
  keyReplaced(install: string, printer: string, credVersion: number): boolean {
    const rec = soleRecord(registry(this.env), printer), floor = this.credFloor(install);
    const newest = rec && rec.install === install && rec.credVersion >= floor ? rec : floor ? this.seenCred() : null;
    return credVersion < (newest?.keyVersion ?? 0);
  }

  // ------------------------------------------------------------ wrong passwords
  // The count (guard.ts) for these credentials; new ones begin at nothing.
  // Not to be changed: a change is made in a copy, and keep() takes that.
  private guardFor(install: string, credVersion: number): Guard {
    const g = this.unsaved ?? (this.guard ??= this.ctx.storage.kv.get<Guard>(GUARD_KEY));
    return g?.install === install && g.credVersion === credVersion ? g : newGuard(install, credVersion);
  }

  // Written first, and only then what the next login is judged by. When it
  // cannot be written (Cloudflare's daily limit) put() throws, and the Worker
  // answers "unavailable", the next time as well.
  private keep(g: Guard): void {
    this.ctx.storage.kv.put(GUARD_KEY, g);
    this.guard = g;
    this.unsaved = undefined;
  }

  // Remembers the address of somebody who is let in.
  private known(g: Guard, from: string, now: number): void {
    const next = { ...g, known: { ...g.known } };
    if (right(next, from, now)) this.keep(next);
  }

  // Called by the Worker (RPC) for a wrong login: until when the address has
  // to wait, 0 if it may try again at once. A Worker that still has the
  // version before calls the new password wrong: that counts nothing.
  wrongLogin(install: string, credVersion: number, from: string, digest: string): number {
    if (credVersion < this.credFloor(install)) return 0;
    const now = nowS(), g = structuredClone(this.guardFor(install, credVersion));
    // A try that cannot be written counts all the same.
    if (wrong(g, from, digest, now)) this.unsaved = g;
    if (!this.unsaved) return waiting(g, from, now);
    this.keep(this.unsaved);
    const until = waiting(g, from, now);
    if (until) this.toBoard({ op: "note", msg: `too many wrong passwords, the last from ${from}: no login from there for ${waitText(until - now)}` });
    return until;
  }

  // The same for the right login; nothing to wait for remembers the address.
  // While tries are not written, a wait has the same answer as a wrong login:
  // none. An address that is known already needs no write.
  private rightLogin(install: string, credVersion: number, from: string): number {
    if (credVersion < this.credFloor(install)) return 0;
    const now = nowS(), g = this.guardFor(install, credVersion), until = waiting(g, from, now);
    if (!until) this.known(g, from, now);
    else if (this.unsaved) this.keep(this.unsaved);
    return until;
  }

  // ------------------------------------------------------------ login page
  // What login.ts asks (RPC). `who` was read from the record of the Worker
  // that asks; one with an older login, or of an installation that does not
  // own the name, gets nothing.
  private refuses(who: Owner): "conflict" | "outdated" | null {
    if (this.claimOwner(who.install, who.credVersion) !== who.install) return "conflict";
    return who.credVersion < this.credFloor(who.install) ? "outdated" : null;
  }

  // The right password was typed: until when to wait, or the passkeys there are.
  async passwordLogin(who: Owner, from: string): Promise<{ until: number } | { problem: "conflict" | "outdated" }
    | { passkeys: { id: string; name: string }[] }> {
    const until = this.rightLogin(who.install, who.credVersion, from), problem = this.refuses(who);
    if (until) return { until };
    return problem ? { problem } : { passkeys: await installationStub(this.env, who.install).passkeysOf(who) };
  }

  async addPasskey(who: Owner, from: string, given: NewPasskey, name: string): Promise<Problem | "conflict" | null> {
    const problem = this.refuses(who) ?? await installationStub(this.env, who.install).takePasskey(who, given, name);
    if (!problem) this.toBoard({ op: "note", msg: `a passkey was added from ${from}: ${name}` });
    return problem;
  }

  // null: let in. A passkey cannot be guessed, so no wait after wrong
  // passwords (guard.ts) holds it up, and its address is known from then on.
  async passkeyLogin(who: Owner, from: string, given: LoginAnswer): Promise<Problem | "conflict" | null> {
    const p = this.refuses(who) ?? await installationStub(this.env, who.install).checkPasskey(who, given);
    if (typeof p === "string") return p;
    this.known(this.guardFor(who.install, who.credVersion), from, nowS());
    this.toBoard({ op: "note", msg: `login with a passkey from ${from}: ${p.name}` });
    return null;
  }

  // ------------------------------------------------------------ notifications
  private readonly push = new Push((install, make) => installationStub(this.env, install).pushKey(make));

  // The board's {op: "push"}. Its link waits for nothing meanwhile.
  private async sendPush(m: Extract<FromBoard, { op: "push" }>, ws: WebSocket): Promise<void> {
    const att = attachment(ws) as Extract<Attachment, { role: "board" }>;
    const answer = await this.push.send(m.raw, att);
    try { ws.send(encode({ op: "push", id: m.id, ...answer })); } catch { /* the link is gone; the board asks again */ }
  }

  // Stale: the owner has no active record for the name in the env this
  // version sees, and the grace for its record to arrive has passed.
  claimStale(c: Claim, now: number): boolean {
    const records = registry(this.env).byPrinter.get(c.printer) ?? [];
    return !records.some((r) => r.install === c.owner) && now - c.claimedAt > CLAIM_GRACE_S;
  }

  // Whether `install` owns `printer` now (idempotent for the owner, who also
  // restarts the grace). An active record of another installation keeps the
  // name even without a claim: "Remove this printer only" releases the claim
  // before the record is deleted, and if that delete fails a newcomer would
  // make a second active record, i.e. 503 conflict for both.
  claim(printer: string, install: string): boolean {
    const now = nowS();
    const c = this.claimRecord();
    if (c && c.owner !== install && !this.claimStale(c, now)) return false;
    if (c?.owner !== install && (registry(this.env).byPrinter.get(printer) ?? []).some((r) => r.install !== install)) return false;
    this.ctx.storage.kv.put(CLAIM_KEY, { owner: install, claimedAt: now, printer } satisfies Claim);
    return true;
  }

  // Clears the claim only for its owner.
  release(install: string): boolean {
    if (this.claimOwner() !== install) return false;
    this.ctx.storage.kv.delete(CLAIM_KEY);
    this.ctx.storage.kv.delete("passkeys");  // build 10 kept them here
    this.pruneBoards();
    return true;
  }

  // ------------------------------------------------------------ installation
  // Only used on the instance of an installation.
  private readonly logins = new Logins(this.ctx.storage.kv);

  newestLogin(seen: Login | null, own?: boolean): Login | null {
    return this.logins.newest(seen, own);
  }

  passkeysOf(who: Owner): { id: string; name: string }[] {
    return this.logins.list(who).map(({ id, name }) => ({ id, name }));
  }

  takePasskey(who: Owner, given: NewPasskey, name: string): Problem | null {
    return this.logins.add(who, given, name, nowS());
  }

  checkPasskey(who: Owner, given: LoginAnswer): Promise<Passkey | Problem> {
    return this.logins.login(who, given, nowS);
  }

  pushKey(make: boolean): Promise<PushKey | null> {
    return pushKey(this.ctx.storage.kv, make);
  }

  forget(): void {
    this.logins.forget();
    this.ctx.storage.kv.delete(PUSH_KEY);
  }

  // ------------------------------------------------------------ freeze
  // Only used on the __control instance. While one installation holds it,
  // every other installation's claims and probes are refused (423), so a
  // Lock or a registration that starts while the Worker is being removed
  // cannot finish; client traffic and board links are not affected.

  freezeHolder(): string | null {
    const f = this.ctx.storage.kv.get<Freeze>(FREEZE_KEY);
    return f && f.until > nowS() ? f.holder : null;
  }

  // The new deadline, or null while another installation holds the freeze.
  // A re-freeze by the holder extends it.
  freeze(install: string): number | null {
    const holder = this.freezeHolder();
    if (holder !== null && holder !== install) return null;
    const until = nowS() + FREEZE_S;
    this.ctx.storage.kv.put(FREEZE_KEY, { holder: install, until } satisfies Freeze);
    return until;
  }

  // False while another installation holds the freeze.
  unfreeze(install: string): boolean {
    const holder = this.freezeHolder();
    if (holder !== null && holder !== install) return false;
    this.ctx.storage.kv.delete(FREEZE_KEY);
    return true;
  }

  // ------------------------------------------------------------ board link

  // Whether a board link still speaks for its printer: its installation is
  // the printer's one active record in this version's env and owns the claim,
  // and its key was not replaced.
  boardValid(ws: WebSocket): boolean {
    const att = attachment(ws);
    if (att.role !== "board" || !att.printer) return false;
    const rec = soleRecord(registry(this.env), att.printer);
    return rec !== null && rec.install === att.install && this.claimOwner() === att.install
      && !this.keyReplaced(att.install, att.printer, att.credVersion ?? 0);
  }

  // Whether the board's power or network is gone: such a link closes nothing
  // for a long time. Its pings are answered without waking this object, which
  // notes the time of the last one; a board that sends protocol pings (before
  // build 7) leaves no time, and counts as alive.
  silent(ws: WebSocket): boolean {
    const ping = this.ctx.getWebSocketAutoResponseTimestamp(ws);
    return ping !== null && Date.now() - Math.max(ping.getTime(), this.heard.get(ws) ?? 0) > SILENT_MS;
  }

  // The newest valid board connection. Each gets a generation in its
  // attachment (kept across hibernation); a replaced one may still be listed
  // while it closes and must not receive new work.
  board(): WebSocket | null {
    let best: WebSocket | null = null, bestGen = -1;
    for (const b of this.ctx.getWebSockets("board")) {
      const gen = boardGen(b);
      if (gen > bestGen && !this.gone.has(b) && this.boardValid(b)) { best = b; bestGen = gen; }
    }
    return best;
  }

  // Whether a newer board connection than `ws` exists.
  replaced(ws: WebSocket): boolean {
    const gen = boardGen(ws);
    return this.ctx.getWebSockets("board").some((b) => boardGen(b) > gen);
  }

  // Close board links that no longer speak for the printer (its record was
  // replaced or removed, the claim moved) or say nothing any more, ending the
  // work of the newest.
  pruneBoards(): void {
    const all = this.ctx.getWebSockets("board");
    let newest: WebSocket | null = null;
    for (const b of all) if (!newest || boardGen(b) > boardGen(newest)) newest = b;
    for (const b of all) {
      if (this.gone.has(b)) continue;
      const valid = this.boardValid(b);
      if (valid && !this.silent(b)) continue;
      if (valid) this.gone.add(b);
      if (b === newest) {
        const why = valid ? "the board went offline" : "the board is no longer registered";
        this.endAll(503, why, false, 1012, "board offline");
      }
      try { b.close(valid ? 1001 : 1008, valid ? "no sign of life" : "identity changed"); } catch { /* closing */ }
    }
    if (!this.board()) this.endData("board offline");
  }

  // ------------------------------------------------------------ data link

  dataLink(): WebSocket | null {
    const board = this.board();
    return board && this.data.of(boardGen(board));
  }

  // Only for the holder of the printer's present board link: a copy of the
  // board, and an older link of this one, do not know its ticket.
  acceptData(meta: Extract<RouteMeta, { kind: "data" }>): Response {
    const board = this.board();
    const ticket = board && (attachment(board) as { data?: string }).data;
    if (!ticket || !sameSecret(meta.ticket, ticket) || this.claimOwner() !== meta.install) return text(403, "forbidden\n");
    this.endData("replaced"); // the board had lost it
    return this.data.accept(boardGen(board));
  }

  // The data link ends, and what is on it with it: nobody can say how much of
  // a body arrived.
  endData(reason: string, only?: WebSocket): void {
    for (const ws of only ? [only] : this.data.all()) {
      if (!this.data.end(ws, 1001, reason)) continue;
      for (const st of [...this.streams.values()]) if (st.down === ws || st.up === ws) this.endStream(st, BROKEN, true);
    }
  }

  // Before a piece of an upload is sent: the rest of a large one changes to the
  // data link, if there is one. False once the request has ended.
  private async moveUpload(st: StreamState, size: number | undefined): Promise<boolean> {
    if (st.up || (size === undefined ? st.sent : size - st.sent) <= MOVE_BYTES) return true;
    const link = this.dataLink();
    if (!link || link === st.stays) return true;
    let timer: number | null = null;
    const said = new Promise<boolean | null>((resolve) => {
      st.moveSaid = resolve;
      timer = setTimeout(() => resolve(null), BOARD_STALL_MS);
    });
    if (!this.toBoard({ op: "data", id: st.id, at: st.sent })) {
      this.endStream(st, { status: 502, msg: "the board went offline during the upload" }, false);
    }
    const ok = await Promise.race([said, st.uploadStopped]);
    clearTimeout(timer);
    if (st.headSeen) return false;
    // The board means the one it has now: it may have opened a new one since.
    if (ok) st.up = this.dataLink();
    else if (ok === false) st.stays = link;
    if (ok === null || ok && !st.up) this.endStream(st, BROKEN, true);
    return !st.headSeen;
  }

  // The board's word on that; or it says that the rest of an answer comes on
  // the data link. This object has all of it that was sent before.
  private moved(st: StreamState, m: Extract<FromBoard, { op: "data" }>): void {
    if ("ok" in m) return st.moveSaid(m.ok);
    if (st.down || st.received !== m.at) return this.endStream(st, BROKEN, true);
    st.down = st.writer && this.dataLink();
    this.toBoard({ op: "data", id: st.id, ok: st.down !== null });
  }

  private fromData(message: string | ArrayBuffer, ws: WebSocket): void {
    if (typeof message === "string") {
      const m = parseFromBoard(message);
      if ((m?.op === "end" || m?.op === "err") && this.streams.get(m.id)?.down === ws) this.control(m, ws);
      return;
    }
    const f = parseFrame(message);
    if (f?.kind === KIND_BODY) this.body(f.id, f.payload, ws);
  }

  // A piece of an answer's body; `link`: the data link it came on, or null.
  private body(id: number, payload: Uint8Array, link: WebSocket | null): void {
    const st = this.streams.get(id);
    if (!st) this.toBoard({ op: "cancel", id });
    else if (st.down !== link) this.endStream(st, BROKEN, true);
    else this.write(st, payload);
  }

  // Whether an app's socket was opened under credentials that still count:
  // those of the printer's single active record, which owns the claim, and
  // not older than any version this object knows. One opened under older
  // ones is closed the next time anything passes through it.
  currentApp(app: WebSocket): boolean {
    const att = attachment(app);
    if (att.role === "app" && att.printer && att.credVersion) {
      const rec = soleRecord(registry(this.env), att.printer);
      if (rec && rec.install === att.install && this.claimOwner() === rec.install
        && att.credVersion >= Math.max(rec.credVersion, this.credFloor(rec.install))) return true;
    }
    try { app.close(4001, "credentials changed"); } catch { /* closing */ }
    return false;
  }

  toBoard(payload: ToBoard | Uint8Array, b: WebSocket | null = this.board()): boolean {
    if (!b) return false;
    try {
      b.send(payload instanceof Uint8Array ? payload : encode(payload));
      return true;
    } catch {
      return false;
    }
  }

  newId(): number {
    for (;;) {
      const id = crypto.getRandomValues(new Uint32Array(1))[0] as number;
      if (id && !this.streams.has(id) && this.ctx.getWebSockets("a" + id).length === 0) return id;
    }
  }

  override async fetch(request: Request): Promise<Response> {
    const meta = readRoute(request.headers);
    if (!meta) return notFound();
    if (meta.kind === "board") return this.acceptBoard(request, meta);
    if (meta.kind === "data") return this.acceptData(meta);
    // Before anything else: whatever another answer said would tell that the
    // password was right.
    const until = meta.from === undefined ? 0 : this.rightLogin(meta.install, meta.credVersion, meta.from);
    if (until) {
      const refused = tooManyWrong(until - nowS());
      refused.headers.set(WAIT_HEADER, String(until));
      return refused;
    }
    if (this.claimOwner(meta.install, meta.credVersion, meta.keyVersion) !== meta.install) return unavailable("conflict", CONFLICT_MSG);
    if (meta.credVersion < this.credFloor(meta.install)) {
      const refused = authRequired(meta.printer);
      refused.headers.set(OUTDATED_HEADER, "1");
      return refused;
    }
    // Also while the board is away: a browser looks for a new service worker.
    if (meta.path.startsWith(PUSH_PATH)) {
      if (meta.note) this.toBoard({ op: "note", msg: meta.note });
      return this.push.page(request.method, meta.path, meta);
    }
    this.pruneBoards();
    const board = this.board();
    if (!board) return this.down();
    if (meta.note) this.toBoard({ op: "note", msg: meta.note });
    if (meta.view) {
      // Only a board that says so serves these: one with the setting off, or
      // an older one, which would take the address for the camera's alias.
      const on = (attachment(board) as { view?: boolean }).view;
      if (on === false) return viewEnded();
      if (!on) return unavailable("offline", "the board does not serve signed camera addresses");
    }
    // An older board would ask OctoPrint for the address.
    if (meta.picture && !(attachment(board) as { pictures?: true }).pictures) {
      return unavailable("offline", "the board does not serve pictures of alerts");
    }
    const url = new URL(request.url);
    const rm: RequestMeta = {
      id: this.newId(), path: meta.path, headers: boardHeaders(request.headers, meta),
      ip: request.headers.get("CF-Connecting-IP") || "", host: url.host, prefix: prefixOf(meta),
    };
    if ((request.headers.get("Upgrade") || "").toLowerCase() === "websocket") {
      // Browsers attach the Basic Auth credentials they cached for this host
      // even to a WebSocket opened by a page on another site, so a foreign
      // Origin is refused here (the board then vouches for the rest to
      // OctoPrint's own same-origin check). Native apps usually send none.
      const origin = request.headers.get("Origin");
      if (origin && origin !== "https://" + url.host) {
        this.toBoard({ op: "note", msg: "WebSocket refused, foreign Origin " + origin.slice(0, 100) });
        return new Response("PiNozCam: cross-site WebSocket refused\n", { status: 403, headers: { "Cache-Control": "no-store" } });
      }
      return this.openSocket(rm, meta);
    }
    if (fromOtherWebsite(request, "https://" + url.host)) {
      const origin = request.headers.get("Origin") || "no Origin";
      this.toBoard({ op: "note", msg: `${request.method} refused, another website sent it: ${origin.slice(0, 100)}` });
      return text(403, "PiNozCam: the gateway refused this request, because another website sent it.\n");
    }
    const { credit, data } = attachment(board) as { credit?: number; data?: string };
    return this.relayRequest(request, rm, credit, data !== undefined);
  }

  // Why there is no board: it said remote access is off before it closed,
  // or it is simply not connected.
  downState(): "off" | "offline" {
    return this.ctx.storage.kv.get(OFF_KEY) ? "off" : "offline";
  }

  down(): Response {
    return this.downState() === "off"
      ? unavailable("off", "PiNozCam remote access is off on this printer")
      : unavailable("offline", "the printer's board is offline");
  }

  acceptBoard(request: Request, meta: Extract<RouteMeta, { kind: "board" }>): Response {
    // Only the installation that owns the printer's claim may serve it.
    if (this.claimOwner(meta.install, meta.credVersion, meta.keyVersion) !== meta.install) {
      return text(409, "PiNozCam: this printer name belongs to another installation\n");
    }
    // The Worker compared the key. One that still runs the version before did
    // it with the old record, so a key that was replaced comes this far.
    if (this.keyReplaced(meta.install, meta.printer, meta.credVersion)) return text(403, "forbidden\n");
    const pair = new WebSocketPair();
    const client = pair[0], server = pair[1];
    const old = this.ctx.getWebSockets("board");
    // board.py drops every upstream request and socket before it dials
    // again, so whatever is open here belongs to the old connection and has
    // no producer any more: end it now rather than leave clients hanging.
    // Other printers live in other instances and are not touched.
    if (old.length) this.endAll(502, "the board reconnected", false, 1012, "board reconnected");
    let gen = Date.now();
    for (const b of old) {
      gen = Math.max(gen, boardGen(b) + 1);
      try { b.close(4000, "replaced"); } catch { /* already closing */ }
    }
    this.endData("replaced");
    this.ctx.acceptWebSocket(server, ["board"]);
    server.serializeAttachment({
      role: "board", gen, printer: meta.printer, install: meta.install, credVersion: meta.credVersion,
      ...(meta.pictures ? { pictures: true } : {}), ...(meta.root ? { root: true } : {}),
    } satisfies Attachment);
    this.ctx.storage.kv.delete(OFF_KEY);
    const url = new URL(request.url);
    // Before anything else: the board checks this against its own config.
    server.send(encode({
      op: "hello", protocol: GATEWAY_PROTOCOL, printer: meta.printer, prefix: prefixOf(meta),
      origin: url.protocol + "//" + url.host, install: meta.install, credVersion: meta.credVersion,
      build: GATEWAY_BUILD,
    }));
    return new Response(null, { status: 101, webSocket: client });
  }

  openSocket(meta: RequestMeta, route: RouteMeta): Response {
    // The board is told first: if it cannot be, refuse rather than accept a
    // socket nobody serves. Nothing runs in between (no await), so the
    // board's answer cannot arrive before the accept below.
    if (!this.toBoard({ op: "ws", ...meta })) return this.down();
    const pair = new WebSocketPair();
    const client = pair[0], server = pair[1];
    this.ctx.acceptWebSocket(server, ["a" + meta.id]);
    server.serializeAttachment({
      role: "app", id: meta.id, install: route.install, credVersion: route.credVersion, printer: route.printer,
    } satisfies Attachment);
    // Messages the app sends before OctoPrint answers are queued by the board.
    return new Response(null, { status: 101, webSocket: client });
  }

  async relayRequest(request: Request, meta: RequestMeta, credit?: number, opensData = false): Promise<Response> {
    let resolveUploadStopped: () => void = () => {};
    const uploadStopped = new Promise<void>((resolve) => { resolveUploadStopped = resolve; });
    const st: StreamState = {
      id: meta.id, writer: null, readable: null, noBody: request.method === "HEAD", queued: 0, paused: false, done: false,
      headSeen: false, reader: null, uploadTimer: null, headTimer: null, uploadStopped, resolveUploadStopped,
      sent: 0, got: 0, limit: credit ?? null, free: credit ?? 0, creditCame: () => {},
      down: null, up: null, stays: null, received: 0, moveSaid: () => {},
      resolveHead: () => {},
    };
    const head = new Promise<Head>((resolve) => {
      st.resolveHead = (m) => {
        if (st.headSeen) return;
        st.headSeen = true;
        // An answer before the upload ended (413, an error, the board gone)
        // is final: stop reading the client's body now, and never send req_end.
        this.stopUpload(st);
        resolve(m);
      };
    });
    // The client went away before the head: an app gives up after 5 to 10 s,
    // and what still waits on the board for it must not reach OctoPrint.
    request.signal?.addEventListener("abort", () => this.abandon(st));
    this.streams.set(meta.id, st);

    const hasBody = request.body !== null && request.method !== "GET" && request.method !== "HEAD";
    const size = /^\d{1,15}$/.test(request.headers.get("content-length") ?? "") ? Number(request.headers.get("content-length")) : undefined;
    const length = opensData && hasBody && size !== undefined ? { length: size } : {};
    if (!this.toBoard({ op: "req", method: request.method, body: hasBody, ...length, ...meta })) {
      const state = this.downState();
      this.endStream(st, { status: 503, state, msg: state === "off" ? "PiNozCam remote access is off on this printer"
        : "the printer's board is offline" }, false);
    } else if (hasBody && request.body) {
      await this.upload(st, request.body, size);
    }
    if (!st.headSeen) {
      // OctoPrint answers a large upload only after it wrote its own copy to a slow SD card.
      const long = st.sent > HIGH_BYTES || (request.headers.get("user-agent") ?? "").includes("Mozilla");
      st.headTimer = setTimeout(() => this.endStream(st, { status: 504, msg: "the board did not answer" }, true),
        long ? BROWSER_TIMEOUT_MS : HEAD_TIMEOUT_MS);
    }
    const res = await head;
    clearTimeout(st.headTimer);
    if (res.op === "err") {
      this.abandon(st);
      if (res.status === 503 && res.state) return unavailable(res.state, res.msg);
      return Response.json({ error: res.msg || "gateway error" }, { status: res.status || 502 });
    }
    const out = new Headers();
    for (const [k, v] of res.headers || []) if (answers(k, v)) out.append(k, v);
    if (!st.readable) {
      this.abandon(st);
      return new Response(null, { status: res.status, headers: out });
    }
    // What OctoPrint compressed already goes out as it is.
    const encodeBody = out.has("content-encoding") ? "manual" : "automatic";
    return new Response(st.readable, { status: res.status, headers: out, encodeBody });
  }

  // The body of an answer, from its head on; none for HEAD, 204 and 304. With
  // the length the client knows how much comes, and one that ends too early
  // breaks off there instead of looking whole.
  openBody(st: StreamState, status: number, length: number | undefined): void {
    if (st.headSeen || st.noBody || NULL_BODY.has(status)) return;
    const { readable, writable } = length === undefined ? new TransformStream<Uint8Array, Uint8Array>()
      : new FixedLengthStream(length);
    st.readable = readable;
    st.writer = writable.getWriter();
    // The client went away (or the stream failed): stop the board's upstream read.
    st.writer.closed.catch(() => this.abandon(st));
  }

  // How many bytes of an upload the board does not have yet. One that gives no
  // credit (before build 7) says nothing: then what still waits here for its
  // link, or 0 where the runtime cannot tell.
  private behind(st: StreamState): number {
    return st.limit === null ? this.board()?.bufferedAmount ?? 0 : st.sent - st.got;
  }

  // Wait while `held`. Without this wait an upload that comes faster than the
  // board's link takes it would pile up in this object's memory, and all that
  // the board is told meanwhile would wait behind it. False once the request
  // has ended; the board takes nothing for BOARD_STALL_MS: 504.
  private async taken(st: StreamState, held: () => boolean): Promise<boolean> {
    let before = this.behind(st), moved = Date.now();
    while (!st.headSeen && held()) {
      let timer: number | null = null;
      const news = new Promise<void>((resolve) => {
        st.creditCame = resolve;
        timer = setTimeout(resolve, st.limit === null ? LINK_POLL_MS : 1000);
      });
      await Promise.race([news, st.uploadStopped]);
      clearTimeout(timer);
      const now = this.behind(st);
      if (now < before) moved = Date.now();
      else if (Date.now() - moved >= BOARD_STALL_MS) {
        this.endStream(st, { status: 504, msg: "the board takes nothing of the upload" }, true);
        if (st.up) this.endData("no sign of life", st.up);
      }
      before = now;
    }
    return !st.headSeen;
  }

  // Relay the client's body to the board in CHUNK frames, then req_end.
  // Every way it can stop early ends the request through endStream(): an
  // answer or error from the board, board replacement or loss, a password
  // change (all cancel the reader, so a read pending on a silent client
  // returns at once), a send to the board that fails, the client breaking
  // off, UPLOAD_IDLE_MS without a byte from the client, or a board that takes
  // no more. Returns when the board has all of it: the time for its answer
  // starts there.
  async upload(st: StreamState, body: ReadableStream<Uint8Array>, size?: number): Promise<void> {
    const reader = body.getReader();
    st.reader = reader;
    const idle = (): void => {
      clearTimeout(st.uploadTimer);
      st.uploadTimer = setTimeout(() => this.endStream(st, { status: 408, msg: "the upload stalled" }, true),
        UPLOAD_IDLE_MS);
    };
    // Also stops a reader that does not honour cancel() at once.
    const stopped = st.uploadStopped.then((): ReadableStreamReadResult<Uint8Array> => ({ done: true, value: undefined }));
    try {
      for (;;) {
        idle();
        const { value, done } = await Promise.race([reader.read(), stopped]);
        if (done || st.headSeen) break;
        clearTimeout(st.uploadTimer); // now the client waits for the board
        for (let off = 0; off < value.byteLength; off += CHUNK) {
          const part = value.subarray(off, off + CHUNK);
          const held = (): boolean => st.limit === null ? this.behind(st) > HIGH_BYTES : st.sent + part.byteLength > st.limit;
          if (!await this.moveUpload(st, size) || !await this.taken(st, held)) return;
          if (!this.toBoard(frame(KIND_BODY, st.id, part), st.up ?? undefined)) {
            return this.endStream(st, { status: 502, msg: "the board went offline during the upload" }, false);
          }
          st.sent += part.byteLength;
        }
      }
    } catch {
      // The client's upload broke off: the board drops what it got.
      return this.endStream(st, { status: 400, msg: "upload interrupted" }, true);
    } finally {
      clearTimeout(st.uploadTimer);
      st.reader = null;
      // An end before all of it came has cancelled the stream (stopUpload). A
      // read that is pending all the same fails here, into the race above.
      try { reader.releaseLock(); } catch { /* workerd refuses it while a read is pending */ }
    }
    if (st.headSeen) return;
    // It ended without an error, but it is not as long as the client said.
    if (size !== undefined && st.sent !== size) {
      return this.endStream(st, { status: 400, msg: "upload interrupted" }, true);
    }
    if (!this.toBoard({ op: "req_end", id: st.id }, st.up ?? undefined)) {
      return this.endStream(st, { status: 502, msg: "the board went offline during the upload" }, false);
    }
    // The board closes the data link when it has nothing more for it, and says
    // so if this did not arrive.
    st.up = null;
    // For what fits into the free bytes the board does not write a credit.
    await this.taken(st, () => st.limit === null ? this.behind(st) > CHUNK : st.sent > st.free && st.got < st.sent);
  }

  // Stop relaying the client's upload: no more reads, no idle deadline.
  stopUpload(st: StreamState): void {
    clearTimeout(st.uploadTimer);
    st.resolveUploadStopped();
    const reader = st.reader;
    st.reader = null;
    if (reader) reader.cancel("request ended").catch(() => {});
  }

  // The single terminal cleanup of an HTTP request, for every way it ends:
  // the board's end or err, an early answer, board replacement or loss, a
  // password change, the head or upload timeout, a failed send, the client
  // going away. It cancels a pending upload read and clears the timers.
  // `err`: a client still waiting for the head gets it now and an open body
  // is aborted with it; without `err` the body ends normally.
  // `cancel`: also tell the board to drop the request.
  endStream(st: StreamState, err: EndReason | null, cancel: boolean): void {
    if (st.done) return;
    st.done = true;
    this.streams.delete(st.id);
    clearTimeout(st.headTimer);
    this.stopUpload(st);
    // Never leave a client without an answer, even if the board ends a
    // request it never answered.
    const answer: Head = { op: "err", status: (err && err.status) || 502, msg: (err && err.msg) || "the board sent no answer" };
    if (err && err.state) answer.state = err.state;
    st.resolveHead(answer);
    // close() of a body that is shorter than its head said fails, and the
    // client sees it break off.
    if (err) st.writer?.abort(err.msg).catch(() => {});
    else st.writer?.close().catch(() => {});
    if (cancel) this.toBoard({ op: "cancel", id: st.id });
  }

  abandon(st: StreamState): void {
    this.endStream(st, { status: 502, msg: "abandoned" }, true);
  }

  write(st: StreamState, payload: Uint8Array): void {
    const n = payload.byteLength;
    st.received += n;
    if (!st.writer) return; // before the head, or an answer without a body
    st.queued += n;
    st.writer.write(payload).then(() => {
      st.queued -= n;
      if (st.paused && st.queued <= LOW_BYTES && !st.done) {
        st.paused = false;
        this.toBoard({ op: "resume", id: st.id });
      }
    }, () => this.abandon(st));
    if (!st.paused && st.queued >= HIGH_BYTES) {
      st.paused = true;
      this.toBoard({ op: "pause", id: st.id });
    }
  }

  override async webSocketMessage(ws: WebSocket, message: string | ArrayBuffer): Promise<void> {
    const att = attachment(ws);
    if (att.role === "board") {
      // A replaced connection, or one given up as silent, may still deliver
      // queued messages; its work is gone. A link that no longer speaks for
      // the printer is closed.
      if (this.gone.has(ws) || this.replaced(ws)) return;
      this.heard.set(ws, Date.now());
      if (!this.boardValid(ws)) return this.pruneBoards();
      return this.fromBoard(message, ws);
    }
    if (att.role === "data") {
      const link = this.dataLink();
      if (link === ws) this.fromData(message, ws);
      else if (!link) this.pruneBoards(); // its board link does not count any more
      return;
    }
    if (att.role === "app" && att.id !== undefined) {
      if (!this.currentApp(ws)) return;
      this.toBoard(typeof message === "string"
        ? frame(KIND_TEXT, att.id, enc.encode(message))
        : frame(KIND_BINARY, att.id, message));
    }
  }

  async fromBoard(message: string | ArrayBuffer, ws: WebSocket): Promise<void> {
    if (typeof message === "string") {
      const m = parseFromBoard(message);
      if (m?.op === "push") return this.sendPush(m, ws);
      if (m) this.control(m, ws);
      return;
    }
    const f = parseFrame(message);
    if (!f) return;
    if (f.kind === KIND_BODY) return this.body(f.id, f.payload, null);
    for (const app of this.ctx.getWebSockets("a" + f.id)) {
      if (!this.currentApp(app)) continue;
      try { app.send(f.kind === KIND_TEXT ? dec.decode(f.payload) : f.payload); } catch { /* closing */ }
    }
  }

  control(m: Exclude<FromBoard, { op: "push" }>, ws: WebSocket): void {
    if (m.op === "drop_clients") {
      // The app password was changed: nobody keeps a connection made with the old one.
      this.endAll(503, "the app password changed", true, 4001, "credentials changed");
      this.endData("credentials changed");
      return;
    }
    if (m.op === "state") {
      // Sent right before the board closes the link because remote access
      // went off: until a new link arrives, clients are told "off".
      if (m.state === "off") this.ctx.storage.kv.put(OFF_KEY, true);
      // The setting that hands out signed camera addresses; new with every link.
      if (m.state === "view on" || m.state === "view off") {
        ws.serializeAttachment({ ...(ws.deserializeAttachment() as Attachment), view: m.state === "view on" });
      }
      const credit = /^credit (\d{1,9})$/.exec(m.state);
      if (credit) ws.serializeAttachment({ ...(ws.deserializeAttachment() as Attachment), credit: Number(credit[1]) });
      if (m.state === "data") {
        const data = newTicket();
        ws.serializeAttachment({ ...(ws.deserializeAttachment() as Attachment), data });
        this.toBoard({ op: "data", ticket: data }, ws);
      }
      return;
    }
    if (m.op === "ws_close") {
      for (const app of this.ctx.getWebSockets("a" + m.id)) {
        const why = m.code === undefined ? "connection to OctoPrint lost" : "closed by OctoPrint";
        try { app.close(closeCode(m.code), why); } catch { /* closing */ }
      }
      return;
    }
    const st = this.streams.get(m.id);
    // An answer that wants to change its link and has no client any more.
    if (!st && m.op === "data" && "at" in m) this.toBoard({ op: "cancel", id: m.id });
    if (!st) return;
    if (m.op === "data") {
      this.moved(st, m);
    } else if (m.op === "credit") {
      st.got = Math.max(st.got, m.got);
      if (st.limit !== null) st.limit = Math.max(st.limit, m.n);
      st.creditCame();
    } else if (m.op === "res") {
      this.openBody(st, m.status, m.length);
      st.resolveHead(m);
    } else if (m.op === "end") {
      this.endStream(st, st.down && st.down !== ws ? BROKEN : null, false);
    } else if (m.op === "err") {
      // Before the head it is the answer (cancelled back, as for any error
      // answer); after it, the body breaks off. OctoPrint unreachable before
      // the head is 503 "unreachable", never a password error.
      const state = m.status === 503 && m.state === "unreachable" ? "unreachable" : undefined;
      const reason: EndReason = { status: m.status || 502, msg: m.msg || "board error" };
      if (state) reason.state = state;
      this.endStream(st, reason, !st.headSeen);
    }
  }

  override async webSocketClose(ws: WebSocket, code: number, reason: string): Promise<void> {
    this.dropSocket(ws);
    try { ws.close(code, reason); } catch { /* 1005/1006 cannot be echoed */ }
  }

  override async webSocketError(ws: WebSocket): Promise<void> {
    this.dropSocket(ws);
  }

  dropSocket(ws: WebSocket): void {
    const att = attachment(ws);
    if (att.role === "app" && att.id !== undefined) {
      this.toBoard({ op: "ws_close", id: att.id });
    } else if (att.role === "data") {
      this.endData("closed", ws);
    } else if (att.role === "board") {
      this.gone.add(ws);
      if (this.replaced(ws)) return;
      // The current board connection is gone (a replaced one was dealt with in acceptBoard).
      this.endAll(503, "the board went offline", false, 1012, "board offline");
      this.endData("board offline");
    }
  }

  // End every HTTP request in flight and close every app socket of this
  // printer. A request still waiting for its head gets `status` now, not the
  // 30 s timeout; an open body is aborted; an upload still being read is
  // cancelled. `cancel`: also tell the board to stop each one.
  endAll(status: number, msg: string, cancel: boolean, code: number, reason: string): void {
    for (const st of [...this.streams.values()]) this.endStream(st, { status, msg }, cancel);
    for (const app of this.ctx.getWebSockets()) {
      if (attachment(app).role === "app") {
        try { app.close(code, reason); } catch { /* closing */ }
      }
    }
  }
}

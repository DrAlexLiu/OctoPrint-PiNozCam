// Limits of the gateway. Keep each one a plain top-level constant: a test
// replaces some of them in the bundle by name.

// The gate cookie's lifetime: a browser that got in with a printer's password
// also gets that printer's signed cookie, because browsers leave cached Basic
// credentials off WebSocket handshakes (Safari does) but send cookies.
export const GATE_TTL = 7 * 24 * 3600;
// A signed camera address (view.ts): the furthest end that counts, the 24
// hours board.py gives at most (VIEW_SECONDS) and a little for its clock; its
// requests a minute (a page needs about 7 to start and 4 a minute); a body on
// it (live.py MAX_BODY).
export const VIEW_MAX_S = 24 * 3600 + 600;
export const VIEW_PER_MINUTE = 120;
export const VIEW_MAX_BODY = 16 * 1024;
// The link to the picture of an alert (picture.ts): the furthest end that
// counts, the 16 hours of gateway/pictures.py and a little for the board's
// clock; and its requests a minute, enough for every phone of a family.
export const PICTURE_MAX_S = 16 * 3600 + 600;
export const PICTURE_PER_MINUTE = 30;
// Wrong passwords (guard.ts): so many from one address, or from all together,
// and then a wait, longer each time (seconds; the last one repeats). Nothing
// is remembered of an address a week after its last wrong one. An address
// that logged in counts as known for a month. TRIES_MAX, KNOWN_MAX: how many
// addresses are kept.
export const TRIES = 5;
export const TRIES_ALL = 50;
export const WAITS = [60, 300, 900, 3600, 4 * 3600, 24 * 3600];
export const FORGET_S = 7 * 24 * 3600;
export const KNOWN_S = 30 * 24 * 3600;
export const TRIES_MAX = 200;
export const KNOWN_MAX = 32;
// Passkeys (passkey.ts): how long a challenge holds, which is also how long
// after the password a passkey can be added; how many a printer keeps.
export const CHALLENGE_S = 300;
export const PASSKEYS_MAX = 10;
// Notifications for browsers (push.ts): for how many a message can be; how many
// messages a printer sends in a minute; how long a push service keeps one for
// a phone that is off, and how long it may take to answer.
export const PUSH_TO_MAX = 10;
export const PUSH_PER_MINUTE = 20;
export const PUSH_TTL_S = 24 * 3600;
export const PUSH_TIMEOUT_MS = 10000;
export const CHUNK = 64 * 1024;
// Flow control counts the bytes queued for a slow client, not the writes: one
// camera part can be several MiB, so a number of writes would not bound the
// memory. HIGH is 16 chunks of an ordinary body.
export const HIGH_BYTES = 1024 * 1024;
export const LOW_BYTES = 256 * 1024;
// A body of which more than this is still to come changes to the data link
// (datalink.ts) when there is one; board.py's MOVE_BYTES for the other way.
export const MOVE_BYTES = 256 * 1024;
// How long a request may wait for the head of its answer. OctoPrint builds its
// page once after a start: 44 s on an Orange Pi Zero 2 that prints, so a
// browser gets more. No phone app waits that long. An upload over HIGH_BYTES
// gets the browser's time too, whoever sends it: Cloudflare ends a request
// after about 100 s, so more is not possible.
export const HEAD_TIMEOUT_MS = 30000;
export const BROWSER_TIMEOUT_MS = 90000;
// An upload that sends nothing for this long is ended (408) and cancelled on
// the board: the 60 s board.py gives a slow phone that pauses a download
// (BODY_STALL_SECONDS).
export const UPLOAD_IDLE_MS = 60000;
// An upload of which the board takes nothing for this long is ended (504).
export const BOARD_STALL_MS = 60000;
// How often an upload looks whether the board's link has taken what waits,
// when the board itself does not say so (before build 7).
export const LINK_POLL_MS = 20;
// The board pings every 25 s. One that was heard for so long no more, three
// pings and a little, has lost its power or its network.
export const SILENT_MS = 90000;
// A claim whose owner has no active record for the name can be taken over
// after this long: the time a new record needs to reach the Worker after its
// claim.
export const CLAIM_GRACE_S = 600;
// For how long after a new credentials version reached a printer's object a
// request that a Worker still on the version before let in is refused. The
// real network needed up to 36 s to bring a new version everywhere.
export const CRED_GRACE_S = 600;
// How long a removal freeze holds unless its holder renews it: long enough
// for the plugin to wait out operations in flight and re-read the
// installation list before it deletes the Worker.
export const FREEZE_S = 300;
export const NULL_BODY: ReadonlySet<number> = new Set([101, 204, 205, 304]);
// Hop-by-hop, Cloudflare and forwarding headers never reach the board; the
// board sets X-Forwarded-* itself from "ip" and "host". The last line has the
// other proxy headers OctoPrint honours, which the board drops too: a client
// must never choose OctoPrint's prefix or scheme.
export const DROP: ReadonlySet<string> = new Set(["authorization", "host", "connection", "upgrade", "keep-alive",
  "transfer-encoding", "proxy-connection", "te", "trailer", "content-length", "accept-encoding", "cf-connecting-ip",
  "cf-connecting-ipv6", "cf-ipcountry", "cf-ray", "cf-visitor", "cf-worker", "cdn-loop", "x-real-ip",
  "x-forwarded-for", "x-forwarded-proto", "x-forwarded-host", "sec-websocket-key", "sec-websocket-version",
  "sec-websocket-extensions",
  "x-script-name", "x-scheme", "x-forwarded-port", "x-forwarded-server", "x-forwarded-prefix", "forwarded"]);
// All that a request with a signed camera address and no login brings along.
export const VIEW_HEADERS: ReadonlySet<string> = new Set(["cf-connecting-ip", "content-length", "content-type", "origin",
  "user-agent"]);
// Header name prefixes that are the gateway's own: a client's are dropped,
// so the Worker's internal route header cannot be forged.
export const DROP_PREFIXES: readonly string[] = ["x-pinozcam-", "x-pz-"];

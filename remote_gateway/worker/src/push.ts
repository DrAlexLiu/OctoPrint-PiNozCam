// Notifications for the browsers of one printer, sent by its Durable Object.
//
//   /<printer>/__pinozcam_push/key           the printer's public key; the
//                                            first request makes the pair
//   .../sw.js                                the service worker (pushpage.ts)
//   .../manifest.webmanifest                 the web app on an iPhone's Home Screen
//
// A printer at the root (platform.ts) has them without /<printer>.
//
// The board has the list of browsers, because only an administrator of
// OctoPrint may change it. It sends a text and the browsers it is for ({op:
// "push"}); this object encrypts the text for each one (webpush.ts), sends it
// to that browser's push service, and says what came of it. It keeps the key
// pair only, and no text and no browser.
import { PUSH_PER_MINUTE, PUSH_TIMEOUT_MS, PUSH_TO_MAX, PUSH_TTL_S } from "./constants.ts";
import { homeOf } from "./platform.ts";
import type { At } from "./platform.ts";
import { manifest, serviceWorker } from "./pushpage.ts";
import { json, notFound } from "./responses.ts";
import type { Bytes } from "./signature.ts";
import { TEXT_MAX, encrypt, newPushKey, vapid } from "./webpush.ts";
import type { Keys, PushKey } from "./webpush.ts";

export const PUSH_PATH = "/__pinozcam_push/";

// The push services of Google (Chrome), Apple (Safari), Mozilla (Firefox) and
// Microsoft (Edge). Nothing is ever sent to another host, whatever the board
// asks for.
const SERVICES = /^(?:fcm\.googleapis\.com|(?:[a-z0-9-]+\.)+push\.apple\.com|(?:[a-z0-9-]+\.)+push\.services\.mozilla\.com|(?:[a-z0-9-]+\.)+notify\.windows\.com)$/;

// The push service of a subscription, or null: its address is not one of theirs.
export function pushService(endpoint: string): URL | null {
  if (endpoint.length > 1024) return null;
  let url: URL;
  try { url = new URL(endpoint); } catch { return null; }
  const plain = url.protocol === "https:" && url.port === "" && url.username === "" && url.password === "" && url.hash === "";
  return plain && SERVICES.test(url.hostname) ? url : null;
}

interface Browser extends Keys {
  id: string;
  endpoint: string;
  // The public key it was given: it takes messages from no other.
  key: string;
}
export interface Order {
  message: { title: string; body: string; time: number; tag: string; image?: string };
  to: Browser[];
}

const text = (v: unknown, max: number): v is string => typeof v === "string" && v.length <= max;
const object = (v: unknown): Record<string, unknown> => typeof v === "object" && v !== null ? v as Record<string, unknown> : {};

function browser(v: unknown): Browser | null {
  const { id, endpoint, p256dh, auth, key } = object(v);
  return text(id, 32) && /^[a-z0-9]+$/.test(id) && text(endpoint, 1024) && text(p256dh, 87) && /^[A-Za-z0-9_-]{87}$/.test(p256dh)
    && text(auth, 22) && /^[A-Za-z0-9_-]{22}$/.test(auth) && text(key, 87) ? { id, endpoint, p256dh, auth, key } : null;
}

// What the board asks, checked: it is a separate program. null: refuse it.
export function readOrder(raw: Record<string, unknown>): Order | null {
  const { title, body, time, tag, image } = object(raw["message"]), to = raw["to"];
  if (!text(title, 200) || !text(body, 2000) || !text(tag, 64) || typeof time !== "number" || !Number.isFinite(time)) return null;
  if (image !== undefined && !(text(image, 600) && image.startsWith("https://"))) return null;
  if (!Array.isArray(to) || to.length < 1 || to.length > PUSH_TO_MAX) return null;
  const all = to.map(browser);
  if (all.some((b) => b === null) || new Set(all.map((b) => b?.id)).size !== all.length) return null;
  return { message: { title, body, time, tag, ...(image === undefined ? {} : { image }) }, to: all as Browser[] };
}

// ok: the push service took it. gone: this browser takes no more messages, now
// and later. refused: not a push service, or keys that are none. failed: no
// answer. "http 500": the answer.
type Outcome = "ok" | "gone" | "refused" | "failed" | `http ${number}`;

async function send(to: Browser, words: Bytes, key: PushKey, now: number): Promise<Outcome> {
  const service = pushService(to.endpoint);
  if (!service) return "refused";
  if (to.key !== key.public) return "gone";
  let body: Bytes;
  try { body = await encrypt(words, to); } catch { return "refused"; }
  try {
    const res = await fetch(service.href, {
      method: "POST", redirect: "manual", signal: AbortSignal.timeout(PUSH_TIMEOUT_MS), body,
      headers: {
        Authorization: await vapid(key, service.origin, now), "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream", TTL: String(PUSH_TTL_S), Urgency: "high",
      },
    });
    void res.body?.cancel().catch(() => {});
    return res.status === 404 || res.status === 410 ? "gone" : res.ok ? "ok" : `http ${res.status}`;
  } catch {
    return "failed";
  }
}

export const PUSH_KEY = "push";
// The part of the object's storage used here.
type Store = { get<T>(key: string): T | undefined; put(key: string, value: PushKey): void };

// The key pair in the installation's own object (env.ts), so a rename does
// nothing to it. `make`: a browser asks for it; else null if none ever did.
export async function pushKey(kv: Store, make: boolean): Promise<PushKey | null> {
  if (make && !kv.get<PushKey>(PUSH_KEY)) {
    const made = await newPushKey();
    // Two pages may have asked at once: the first pair stays.
    if (!kv.get<PushKey>(PUSH_KEY)) kv.put(PUSH_KEY, made);
  }
  return kv.get<PushKey>(PUSH_KEY) ?? null;
}

// Whose browsers.
type Whose = At & { install: string };

export class Push {
  // When the last messages were sent (ms). In memory only.
  private sent: number[] = [];

  constructor(private readonly key: (install: string, make: boolean) => Promise<PushKey | null>) {}

  // A request below PUSH_PATH from somebody the gateway let in.
  async page(method: string, path: string, who: Whose): Promise<Response> {
    const name = method === "GET" ? path.slice(PUSH_PATH.length).split("?", 1)[0] : "";
    if (name === "sw.js") return serviceWorker();
    if (name === "manifest.webmanifest") return manifest(who);
    if (name !== "key") return notFound();
    return json(200, { key: (await this.key(who.install, true))?.public });
  }

  async send(raw: Record<string, unknown>, who: Whose): Promise<{ results: Record<string, Outcome> } | { error: string }> {
    const order = readOrder(raw), now = Date.now();
    if (!order) return { error: "malformed" };
    this.sent = this.sent.filter((t) => t > now - 60000);
    if (this.sent.length >= PUSH_PER_MINUTE) return { error: "often" };
    this.sent.push(now);
    const words = new TextEncoder().encode(JSON.stringify({ ...order.message, url: homeOf(who) }));
    if (words.length > TEXT_MAX) return { error: "malformed" };
    const key = await this.key(who.install, false);
    const results = await Promise.all(order.to.map(async (b): Promise<[string, Outcome]> =>
      [b.id, key ? await send(b, words, key, Math.floor(now / 1000)) : "gone"]));
    return { results: Object.fromEntries(results) };
  }
}

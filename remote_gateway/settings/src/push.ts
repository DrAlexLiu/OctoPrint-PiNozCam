// "Browser Notifications" of the settings (Monitoring & Alerts): the devices
// that get the alerts, and the button that adds this one. pinozcam.js calls
// attachPush() from its view model; octoprint_pinozcam/browser_push.py answers.
//
// The button works only on the printer's page behind the gateway: browsers
// give notifications to https pages only, and the service worker and the key
// are the gateway's (worker/src/push.ts). The service worker's folder is below
// the printer's path, so no page of OctoPrint is under its control.
import { BASE } from "./api.ts";
import type { Computed, Deferred, JQueryLike, Ko, Observable, XhrLike } from "./host.ts";

export interface PushHost {
  ko: Ko;
  $: JQueryLike;
  // One GET of the plugin's API, by its path (pinozcam.js).
  get(path: string): Deferred;
  window: Window & typeof globalThis;
}

export interface PushDevice {
  id: string;
  name: string;
  // "added 28 Dec 2026 (this device)"
  note: string;
  // Why the last message did not reach it, or "".
  problem: string;
}

export interface PushMembers {
  pushDevices: Observable<PushDevice[]>;
  pushAny: Computed<boolean>;
  // The list was read, and it is empty.
  pushNone: Computed<boolean>;
  // Why this browser cannot be added here, or "".
  pushWhy: Computed<string>;
  // The remote address, for a page that was opened at home; else "".
  pushLink: Computed<string>;
  pushHere: Computed<boolean>;
  pushLabel: Computed<string>;
  pushGone: Computed<string>;
  // The gateway of this printer is older than notifications and picture links.
  pushGatewayOld: Computed<boolean>;
  pushBusy: Observable<boolean>;
  pushResult: Observable<string>;
  pushOk: Observable<boolean>;
  pushBad: Observable<boolean>;
  pushAdd(): Promise<void>;
  pushTest(): Promise<void>;
  pushRemove(device: PushDevice): Promise<void>;
}

export interface PushHooks {
  // The tab with the section is in view.
  shown(): void;
}

interface State {
  problem: string;
  address: string;
  devices: { id: string; name: string; added: number; problem: string }[];
  gone: { name: string; at: number }[];
}

const WHY: Readonly<Record<string, string>> = {
  unregistered: "First set up Remote Control. Notifications go through its gateway.",
  off: "Remote access is off, so no device gets an alert. Under Remote Control, select Enable Remote Access.",
  old: "The gateway is too old for notifications. Under Remote Control, press Update gateway.",
  home: "A browser takes notifications only from an https address. On the device, open OctoPrint through its remote address. Then press Notify this device there.",
  iphone: "On an iPhone or iPad, press Share and then Add to Home Screen. Open the new icon, log in, and press Notify this device there. This needs iOS 16.4 or newer.",
  none: "This browser cannot show notifications here. A private window never can. Use Chrome, Edge, Firefox or Safari.",
  blocked: "This browser blocks the notifications of this page. Allow them in the browser's settings for this address. Then load the page again.",
};

// A browser can show its question only as a small icon, or never answer.
const ANSWER_MS = 60_000;

// What went wrong, for the user.
class Refusal extends Error {}

const text = (v: unknown): string => typeof v === "string" ? v : "";
const list = (v: unknown): Record<string, unknown>[] => Array.isArray(v) ? v as Record<string, unknown>[] : [];

function day(seconds: number): string {
  return new Date(seconds * 1000).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}

export function isApplePhone(nav: Navigator): boolean {
  return /iPhone|iPad|iPod/.test(nav.userAgent) || (/Mac/.test(nav.userAgent) && nav.maxTouchPoints > 1);
}

export function deviceName(nav: Navigator): string {
  const ua = nav.userAgent;
  if (isApplePhone(nav)) return /iPhone/.test(ua) ? "iPhone" : "iPad";
  const kind = /Android/.test(ua) ? "Android" : /Mac/.test(ua) ? "Mac" : /Windows/.test(ua) ? "Windows" : /Linux|CrOS/.test(ua) ? "Linux" : "Device";
  const browser = /Edg/.test(ua) ? "Edge" : /Firefox/.test(ua) ? "Firefox" : /OPR/.test(ua) ? "Opera" : /SamsungBrowser/.test(ua) ? "Samsung Internet"
    : /Chrome/.test(ua) ? "Chrome" : /Safari/.test(ua) ? "Safari" : "browser";
  return `${kind} (${browser})`;
}

function fromApp(w: Window): boolean {
  return (w.navigator as Navigator & { standalone?: boolean }).standalone === true || w.matchMedia("(display-mode: standalone)").matches;
}

// "Add to Home Screen" on an iPhone reads the page's manifest. OctoPrint's is
// asked for without the login, and on a shared gateway it opens "/", where
// nothing is. Safari reads the link only then, so this costs no request. At
// home, and on every other device, OctoPrint's stays.
export function homeScreen(w: Window): void {
  const at = /^https:\/\/[^/]+\.workers\.dev(\/(?:[a-z0-9-]+\/)?)(?:[?#]|$)/.exec(w.location.href);
  if (!at || !isApplePhone(w.navigator)) return;
  let link = w.document.querySelector('link[rel="manifest"]');
  if (!link) {
    link = w.document.createElement("link");
    link.setAttribute("rel", "manifest");
    w.document.head.appendChild(link);
  }
  link.setAttribute("crossorigin", "use-credentials");
  link.setAttribute("href", at[1] + "__pinozcam_push/manifest.webmanifest");
}

function bytes(key: string): Uint8Array<ArrayBuffer> {
  const raw = atob(key.replace(/-/g, "+").replace(/_/g, "/")), out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

const sameBytes = (a: ArrayBuffer | null, b: Uint8Array): boolean =>
  a !== null && a.byteLength === b.length && new Uint8Array(a).every((v, i) => v === b[i]);

export function attachPush(vm: object, { ko, $, get, window: w }: PushHost): PushHooks {
  const self = vm as PushMembers;
  const state = ko.observable<State | null>(null);
  // Which device of the list this browser is.
  const own = ko.observable("");
  self.pushDevices = ko.observable<PushDevice[]>([]);
  self.pushAny = ko.pureComputed(() => self.pushDevices().length > 0);
  self.pushNone = ko.pureComputed(() => state() !== null && !self.pushAny());
  self.pushBusy = ko.observable<boolean>(false);
  self.pushResult = ko.observable<string>("");
  self.pushOk = ko.observable<boolean>(false);
  self.pushBad = ko.observable<boolean>(false);
  try { homeScreen(w); } catch { /* a page without a head */ }

  // The path of the printer, if this page is behind the gateway.
  function home(): string {
    const address = state()?.address ?? "";
    return address && w.location.href.startsWith(address + "/") && w.isSecureContext ? new URL(address + "/").pathname : "";
  }
  const folder = (): string => home() + "__pinozcam_push/";
  const memory = (): string => "pinozcam.push" + home();

  function reason(): string {
    const s = state();
    if (!s) return "";
    if (s.problem) return s.problem;
    if (!home()) return "home";
    if (isApplePhone(w.navigator) && !fromApp(w)) return "iphone";
    if (!("serviceWorker" in w.navigator) || !("PushManager" in w) || !("Notification" in w)) return "none";
    return w.Notification.permission === "denied" ? "blocked" : "";
  }
  self.pushWhy = ko.pureComputed(() => { const r = reason(); return r ? WHY[r] ?? WHY["none"]! : ""; });
  self.pushLink = ko.pureComputed(() => reason() === "home" ? state()!.address + "/" : "");
  self.pushHere = ko.pureComputed(() => state() !== null && !reason());
  self.pushGatewayOld = ko.pureComputed(() => state()?.problem === "old");
  self.pushLabel = ko.pureComputed(() => self.pushDevices().some((d) => d.id === own()) ? "Add this device again" : "Notify this device");
  self.pushGone = ko.pureComputed(() => (state()?.gone ?? []).map((g) =>
    `${g.name} did not take notifications any more, and PiNozCam removed it on ${day(g.at)}. Add it again on that device.`).join(" "));

  function ask(route: string, body?: object): Promise<Record<string, unknown>> {
    return new Promise((resolve, reject) => {
      const answer = (v: unknown): void => resolve(typeof v === "object" && v !== null ? v as Record<string, unknown> : {});
      const failed = (xhr: XhrLike): void => {
        const said = text((xhr.responseJSON as Record<string, unknown> | undefined)?.["message"]);
        reject(new Refusal(said || `The request failed (HTTP ${xhr.status || 0}). Load the page again.`));
      };
      (body ? $.ajax({ url: BASE + "push/" + route, type: "POST", dataType: "json", contentType: "application/json", data: JSON.stringify(body) })
        : get("push/" + route)).done(answer).fail(failed);
    });
  }

  // Rename gives the printer another path, and memory() goes by the path. The
  // ids are random, so one that is on this printer's list is this browser.
  function renamed(storage: Storage): string {
    for (let i = 0; i < storage.length; i++) {
      const key = storage.key(i)!, id = storage.getItem(key)!;
      if (!key.startsWith("pinozcam.push") || !state()!.devices.some((d) => d.id === id)) continue;
      storage.removeItem(key);
      storage.setItem(memory(), id);
      return id;
    }
    return "";
  }

  function inTime<T>(answer: Promise<T>, late: string): Promise<T> {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Refusal(late)), ANSWER_MS);
      answer.then(resolve, reject).then(() => clearTimeout(timer));
    });
  }

  async function load(): Promise<void> {
    const s = await ask("state");
    state({
      problem: text(s["problem"]), address: text(s["address"]),
      devices: list(s["devices"]).map((d) => ({ id: text(d["id"]), name: text(d["name"]), added: Number(d["added"]) || 0, problem: text(d["problem"]) })),
      gone: list(s["gone"]).map((g) => ({ name: text(g["name"]), at: Number(g["at"]) || 0 })),
    });
    let mine = "";
    try { if (home()) mine = w.localStorage.getItem(memory()) ?? renamed(w.localStorage); } catch { /* storage is off */ }
    own(mine);
    self.pushDevices(state()!.devices.map((d) => ({ id: d.id, name: d.name, problem: d.problem,
      note: `added ${day(d.added)}${d.id === own() ? " (this device)" : ""}` })));
  }

  // One thing at a time; its result is a sentence.
  async function run(step: () => Promise<string>, failed: string): Promise<void> {
    if (self.pushBusy()) return;
    self.pushBusy(true);
    self.pushResult("");
    self.pushOk(false);
    self.pushBad(false);
    try {
      self.pushResult(await step());
      self.pushOk(self.pushResult() !== "");
    } catch (e) {
      self.pushResult(e instanceof Refusal ? e.message : failed);
      self.pushBad(true);
    }
    // Also after a failure: a device may be gone.
    await load().catch(() => undefined);
    self.pushBusy(false);
  }

  async function registration(): Promise<ServiceWorkerRegistration> {
    let reg: ServiceWorkerRegistration;
    try {
      reg = await w.navigator.serviceWorker.register(folder() + "sw.js", { scope: folder(), updateViaCache: "none" });
    } catch {
      throw new Refusal("The gateway did not give this page what it needs. Load the page again and log in.");
    }
    const worker = reg.active ?? reg.waiting ?? reg.installing;
    // "ready" never comes: this page is not in the folder of the service worker.
    if (worker && worker.state !== "activated") {
      await new Promise<void>((resolve, reject) => {
        worker.addEventListener("statechange", () => {
          if (worker.state === "activated") resolve();
          if (worker.state === "redundant") reject(new Error("redundant"));
        });
      });
    }
    return reg;
  }

  self.pushAdd = () => run(async () => {
    // First of all: a browser asks the user only right after a press.
    const permission = w.Notification.requestPermission();
    self.pushResult("Allow notifications in the browser's question. It can be a small icon beside the address.");
    if (await inTime(permission, "The browser's question got no answer. Press the button again and allow notifications.") !== "granted") {
      throw new Refusal("The browser did not allow notifications. Press the button again and allow them.");
    }
    self.pushResult("");
    const reg = await registration();
    const res = await w.fetch(folder() + "key", { cache: "no-store" });
    const key = res.ok ? text((await res.json() as Record<string, unknown>)["key"]) : "";
    if (!key) throw new Refusal("The gateway did not give this page what it needs. Load the page again and log in.");
    let sub = await reg.pushManager.getSubscription();
    if (sub && !sameBytes(sub.options.applicationServerKey, bytes(key))) {
      // From before an Unlock: the browser takes no second key beside it.
      await sub.unsubscribe();
      sub = null;
    }
    const known = sub !== null;
    try {
      sub ??= await inTime(reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes(key) }), "");
    } catch {
      throw new Refusal("The browser got no address for notifications from its maker. Try again. In Brave, first switch on "
        + "\"Use Google services for push messaging\".");
    }
    try {
      const answer = await ask("add", { subscription: sub.toJSON(), key, name: deviceName(w.navigator), replaces: own() });
      if (answer["ok"] !== true) throw new Refusal(text(answer["message"]) || "The device was not added.");
      try { w.localStorage.setItem(memory(), text(answer["id"])); } catch { /* storage is off */ }
    } catch (e) {
      if (!known) await sub.unsubscribe().catch(() => false);
      throw e;
    }
    return "This device gets the alerts. The first notification is on its way.";
  }, "This device could not be added. Try again.");

  self.pushTest = () => run(async () => {
    const answer = await ask("test", {});
    if (answer["ok"] !== true) throw new Refusal(text(answer["message"]) || "The test failed.");
    return text(answer["message"]);
  }, "The test failed. Try again.");

  self.pushRemove = (device: PushDevice) => run(async () => {
    const answer = await ask("remove", { id: device.id });
    if (answer["ok"] !== true) throw new Refusal(text(answer["message"]) || "The device was not removed.");
    if (device.id === own()) {
      const reg = await w.navigator.serviceWorker.getRegistration(folder()).catch(() => undefined);
      await reg?.unregister();
      try { w.localStorage.removeItem(memory()); } catch { /* storage is off */ }
    }
    return "";
  }, "The device was not removed. Try again.");

  return { shown() {
    if (self.pushBusy()) return;
    self.pushResult("");
    self.pushOk(false);
    self.pushBad(false);
    load().catch((e: Error) => {
      self.pushResult(e.message);
      self.pushBad(true);
    });
  } };
}

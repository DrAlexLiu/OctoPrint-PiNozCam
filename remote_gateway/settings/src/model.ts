// The Remote Access settings' view model: everything the Remote Access tab
// binds to except the on/off switch (newEnableRemote), which pinozcam.js
// keeps with the Telegram and Discord switches, and the status chip on the
// PiNozCam tab. attachRemoteSettings() adds the members below to
// PiNozCAMViewModel as `self.<name>`, so the template binds them exactly
// like the rest of the page.
//
// The page reads the backend's confirmed state (GET /remote/gateway/state)
// and derives everything from it. Lock and Unlock are immediate cloud
// operations that run in the plugin and report their steps. The dialog's
// Cancel only drops unsaved form drafts.
import {
  SUBDOMAIN_DASHBOARD, URLS, answerError, parseOp, parsePlan, parseState, parseConnection, parseTest,
} from "./api.ts";
import type { GatewayError, GatewayState, Op, OpKind, OpStep, TestCheck, UnlockPlan } from "./api.ts";
import {
  GATEWAY_NAME_PROBLEMS, CHECK_LABELS, CONNECTION_LABELS, OP_TITLES, PRINTER_NAME_PROBLEMS, STEP_LABELS, TEST_LABELS, errorText,
} from "./texts.ts";
import { gatewayNameProblem } from "./gatewayname.ts";
import { normalizePrinterName, printerNameProblem } from "../../shared/names.ts";
import { gatewayOrigin, printerAddress } from "../../shared/address.ts";
import type { Computed, Deferred, Host, Ko, Observable, XhrLike } from "./host.ts";

// How often the page re-reads the state while an operation runs.
export const POLL_MS = 2000;
export const LOGIN_RE = /^[A-Za-z0-9]{1,32}$/;
export const PASSWORD_RE = /^[A-Za-z0-9]{6,64}$/;
export const GENERATED_PASSWORD_LENGTH = 32;
const SWITCH_SETTLED_MS = 3000;
const ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
const MASK = "\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022";

// Each kind's steps in order; an inner array is a branch, only one of which
// happens. Steps the page did not see between two reads but that must have
// passed (they come earlier in a fixed order) are shown as done.
const STEP_ORDER: Readonly<Record<OpKind, readonly (OpStep | readonly OpStep[])[]>> = {
  lock: ["checking_account", "checking_subdomain", ["deploying", "connecting_existing"], "verifying"],
  register: [["upgrading"], ["verifying"], "claiming", "writing_credentials", "waiting_for_version", "starting_board", "settling"],
  rename: [["upgrading"], ["verifying"], "claiming", "writing_credentials", "waiting_for_version", "starting_board", "settling"],
  unlock: [["freezing", "removing_printer"], "removing_worker"],
  subdomain: ["checking_subdomain"],
  upgrade: ["checking_account", "upgrading", "verifying"],
};

export interface StepView {
  label: string;
  state: "done" | "current" | "failed";
}

export interface OpView {
  title: string;
  running: boolean;
  steps: StepView[];
  error: string;
}

export interface UsageMeter {
  name: string;
  value: string;
  width: string;
  level: "normal" | "warning" | "danger";
  title: string;
}

export interface CheckView {
  label: string;
  ok: boolean;
  detail: string;
}

type Stored = Record<string, unknown>;

interface HostViewModel {
  settingsViewModel?: { settings?: { plugins?: { pinozcam?: Stored } }; requestData?: (local?: boolean) => unknown };
  loginState?: { isAdmin?: () => boolean; username?: () => unknown };
  newEnableRemote?: () => unknown;
  currentEnableRemote?: () => unknown;
  // True while pinozcam.js copies the form into OctoPrint's settings for a
  // save: such a value is not the server's.
  _copying?: boolean;
}

type Validated<T> = Observable<T> & { error: Computed<string> };

// Everything attachRemoteSettings adds to the view model.
export interface RemoteMembers {
  // Form fields, as the rest of the page: current* = saved, new* = draft.
  currentCloudflareApiToken: Observable<string>;
  newCloudflareApiToken: Observable<string>;
  currentRemotePrinterName: Observable<string>;
  newRemotePrinterName: Validated<string>;
  currentRemoteAppUser: Observable<string>;
  newRemoteAppUser: Validated<string>;
  currentRemoteAppPassword: Observable<string>;
  newRemoteAppPassword: Validated<string>;
  currentRemoteAutoOffMinutes: Observable<unknown>;
  newRemoteAutoOffMinutes: Observable<unknown>;
  remoteAutoOffAmount: Observable<unknown>;
  remoteAutoOffUnit: Observable<string>;
  remoteAutoOffMax: Computed<number>;
  currentRemoteMaxFps: Observable<unknown>;
  newRemoteMaxFps: Observable<unknown>;
  currentRemoteOctoAppDirect: Observable<boolean>;
  newRemoteOctoAppDirect: Observable<boolean>;

  // Backend state.
  remoteGatewayState: Observable<GatewayState | null>;
  remoteStateLoaded: Computed<boolean>;
  refreshGatewayState: () => void;
  remoteGatewayPushed: (body: unknown) => void;
  remoteLocked: Computed<boolean>;
  remoteRemoveUnconfirmed: Computed<boolean>;
  remotePrinterRegistered: Computed<boolean>;
  remoteOpRunning: Computed<boolean>;

  // Gateway section.
  newRemoteGatewayName: Validated<string>;
  remoteGatewayNameFocused: Observable<boolean>;
  remoteGatewayNameReadonly: Computed<boolean>;
  remoteGatewayNamePreview: Computed<string>;
  remoteOtherGateways: Computed<string[]>;
  remoteOtherGatewayText: Computed<string>;
  remoteOtherGatewayName: Computed<string>;
  remoteOtherGatewayUse: (name: string) => void;
  remoteOtherGatewayAdd: () => void;
  remoteShowToken: Observable<boolean>;
  remoteTokenReadonly: Computed<boolean>;
  remoteTokenPlaceholder: Computed<string>;
  remoteLockLabel: Computed<string>;
  remoteLockIcon: Computed<string>;
  remoteLockDisabled: Computed<boolean>;
  remoteLockClick: () => void;
  remoteGatewayOp: Computed<OpView | null>;
  remoteGatewayError: Observable<string>;
  remoteSubdomainText: Computed<string>;
  remoteSubdomainRequired: Computed<boolean>;
  remoteSubdomainUrl: string;
  remoteSubdomainBusy: Observable<boolean>;
  remoteSubdomainNote: Observable<string>;
  remoteSubdomainChanged: Observable<boolean>;
  remoteUpdateClick: () => boolean;
  remoteRecheckSubdomain: () => void;
  remoteRecheckOffered: Computed<boolean>;
  remoteVersionText: Computed<string>;
  remoteUpgradeOffered: Computed<boolean>;
  remoteUpgradeDisabled: Computed<boolean>;
  remoteUpgradeClick: () => void;
  remoteUnlockPlan: Observable<UnlockPlan | null>;
  remoteUnlockPlanText: Computed<string>;
  remoteUnlockNeedsToken: Observable<boolean>;
  remoteUnlockBusy: Observable<boolean>;
  remoteUnlockPrinter: () => void;
  remoteUnlockWorker: () => void;
  remoteUnlockAllOffered: Computed<boolean>;
  remoteUnlockAllAsked: Observable<boolean>;
  remoteUnlockAll: () => void;
  remoteUnlockAllConfirm: () => void;
  remoteUnlockCancel: () => void;
  remoteCopied: Computed<boolean>;
  remoteCopiedText: Computed<string>;
  remoteCopiedName: Computed<string>;
  remoteCopiedBusy: Observable<boolean>;
  remoteCopiedSame: () => void;
  remoteCopiedNew: () => void;

  // HTTPS Authentication section, and the printer name (Gateway section).
  remoteCredentialsEnabled: Computed<boolean>;
  remotePrinterNameFocused: Observable<boolean>;
  remotePrinterNameReadonly: Computed<boolean>;
  remotePrinterNamePreview: Computed<string>;
  remotePrinterNameHint: Computed<string>;
  remoteRenameOffered: Computed<boolean>;
  remoteRenaming: Observable<boolean>;
  newRemoteRename: Validated<string>;
  remoteRenamePreview: Computed<string>;
  remoteRenameDisabled: Computed<boolean>;
  remoteRenameClick: () => void;
  remoteRenameSave: () => void;
  remoteRenameCancel: () => void;
  remoteRegisterOp: Computed<OpView | null>;
  remoteShowPassword: Observable<boolean>;
  remoteNewPassword: () => void;
  remoteGatewayDirty: Computed<boolean>;
  remotePendingText: Computed<string>;
  remoteTest: () => void;
  remoteTestBusy: Observable<boolean>;
  remoteTestResult: Observable<string>;
  remoteTestOk: Observable<boolean>;
  remoteTestBad: Observable<boolean>;
  remoteTestLabel: Computed<string>;
  remoteTestChecks: Observable<CheckView[]>;
  remoteTestConfirm: Observable<boolean>;
  remoteTestSaveAndRun: () => void;
  remoteTestCancel: () => void;
  remoteEnableChanged: () => void;
  remoteEnableCheck: Observable<boolean>;
  remoteEnableCheckText: Computed<string>;
  remoteConnectionText: Computed<string>;
  remoteAddress: Computed<string>;
  remoteAppUrl: Computed<string>;
  remoteShowAppUrl: Observable<boolean>;
  remoteAppUrlShown: Computed<string>;
  remoteQrWithLogin: Observable<boolean>;
  remoteQrSvg: Computed<string>;
  remoteEnableNeedsPrinter: Computed<boolean>;
  remoteEnableUnsaved: Computed<boolean>;
  remoteSwitchUnsaved: Computed<boolean>;

  // Other Remote Access settings.
  remoteInfo: Observable<Record<string, unknown>>;
  remoteAutologinLocal: Computed<boolean>;
  refreshRemoteInfo: () => void;
  remoteUsageData: Observable<Record<string, unknown> | null>;
  remoteUsageNote: Observable<string>;
  remoteUsageBusy: Observable<boolean>;
  remoteUsageMeters: Computed<UsageMeter[]>;
  remoteUsage: () => void;
  copyText: (text: string) => void;
  _remoteTabInView: () => boolean;
  onRemoteTabShown: () => void;
  onEventSettingsUpdated: () => void;
}

export interface RemoteHooks {
  // From onBeforeBinding: OctoPrint's settings observables for the plugin,
  // which must tell of every write, also of an unchanged value.
  load(settings: Stored): void;
  // The Remote Access part of the settings payload.
  payload(): Record<string, unknown>;
  // The stored values again, in place of what was typed and not saved.
  dropEdits(): void;
  // A plugin message; true if it was for the Remote Access settings.
  onMessage(data: unknown): boolean;
  // OctoPrint's settings dialog opens, before it is visible, and closes.
  dialogOpened(): void;
  dialogClosed(): void;
}

// Turn off after: the page shows a number and a unit, the setting is minutes.
const AUTO_OFF_MAX = 129600; // 90 days, as in settings_schema.py
function autoOffWithUnit(ko: Ko, self: RemoteMembers): void {
  const minutes = self.newRemoteAutoOffMinutes;
  self.remoteAutoOffAmount = ko.observable<unknown>(0);
  self.remoteAutoOffUnit = ko.observable("60");
  self.remoteAutoOffMax = ko.pureComputed(() => AUTO_OFF_MAX / Number(self.remoteAutoOffUnit()));
  let shown = "0"; // the minutes that the two fields stand for
  let filling = false;
  const typed = (): void => {
    if (filling) return;
    const text = trimmed(self.remoteAutoOffAmount.peek());
    const unit = Number(self.remoteAutoOffUnit.peek());
    const wanted = Math.round(Number(text) * unit);
    if (text === "" || Number.isNaN(wanted)) {
      shown = "";
    } else {
      const total = Math.min(Math.max(wanted, 0), AUTO_OFF_MAX);
      shown = String(total);
      if (total !== wanted) self.remoteAutoOffAmount(total / unit);
    }
    if (String(minutes.peek()) !== shown) minutes(shown === "" ? "" : Number(shown));
  };
  self.remoteAutoOffAmount.subscribe(typed);
  self.remoteAutoOffUnit.subscribe(typed);
  // Loaded, saved elsewhere or dropped: the largest unit without a fraction.
  minutes.subscribe((value) => {
    if (String(value) === shown) return;
    const total = parseInt(String(value), 10) || 0;
    const unit = [1440, 60, 1].find((u) => total % u === 0) ?? 1;
    shown = String(value);
    filling = true;
    if (total) self.remoteAutoOffUnit(String(unit));
    self.remoteAutoOffAmount(total ? total / unit : 0);
    filling = false;
  });
}

function trimmed(v: unknown): string {
  return v === undefined || v === null ? "" : String(v).trim();
}

function clockTime(seconds: number): string {
  const d = new Date(seconds * 1000);
  return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2);
}

// The short name of the time zone clockTime() uses, the system's: "EST",
// "GMT+8", "UTC". Empty in a browser that cannot tell.
function zoneName(at: number): string {
  try {
    const parts = new Intl.DateTimeFormat("en-US", { hour: "numeric", timeZoneName: "short" }).formatToParts(new Date(at));
    return parts.find((p) => p.type === "timeZoneName")?.value ?? "";
  } catch {
    return "";
  }
}

// When Cloudflare's daily counts start again (00:00 UTC) and when they were
// read (`now`, milliseconds), both on the system's clock.
export function usageReset(now: number): string {
  const reset = new Date(now).setUTCHours(24, 0, 0, 0);
  const left = Math.ceil((reset - now) / 60000);
  const hours = Math.floor(left / 60);
  const parts = [hours ? `${hours} h` : "", left % 60 ? `${left % 60} min` : ""].filter((p) => p);
  const zone = zoneName(reset);
  return `Resets at ${clockTime(reset / 1000)}${zone ? " " + zone : ""}, in ${parts.join(" ")}. Read at ${clockTime(now / 1000)}.`;
}

// "https://user:password@host/p/" -> "https://user:••••••••@host/p/". The
// user and password are percent-encoded, so neither contains ":" or "@".
export function maskAppAddress(address: string): string {
  const m = /^(https:\/\/[^:@/]*:)[^@/]*(@.*)$/.exec(address);
  return m ? m[1] + MASK + m[2] : "";
}

// 32 letters and digits from crypto.getRandomValues, without modulo bias.
export function generatePassword(random: (n: number) => Uint8Array, length = GENERATED_PASSWORD_LENGTH): string {
  const limit = 256 - (256 % ALPHABET.length);
  let out = "";
  while (out.length < length) {
    for (const b of random(length * 2)) {
      if (b < limit && out.length < length) out += ALPHABET[b % ALPHABET.length];
    }
  }
  return out;
}

// A login name from the OctoPrint user's name: letters and digits only.
export function suggestLogin(username: unknown): string {
  const clean = trimmed(username).replace(/[^A-Za-z0-9]+/g, "").slice(0, 32);
  return clean || "printer";
}

export function opView(op: Op | null, seen: readonly OpStep[]): OpView | null {
  if (!op) return null;
  const order = STEP_ORDER[op.kind], flat = order.map((e) => (typeof e === "string" ? [e] : e));
  const index = (s: OpStep): number => flat.findIndex((e) => e.includes(s));
  const known = seen.concat(op.step && op.step !== "done" ? [op.step] : []).filter((s) => index(s) >= 0);
  // The furthest step reached; a single-step entry before it must have
  // happened, a branch shows only the side that was seen.
  const last = known.reduce((m, s) => Math.max(m, index(s)), -1);
  const steps: StepView[] = [];
  for (let i = 0; i <= last; i++) {
    const entry = flat[i] as readonly OpStep[];
    const step = entry.find((s) => known.includes(s)) ?? (typeof order[i] === "string" ? entry[0] : undefined);
    if (!step) continue;
    let state: StepView["state"] = "done";
    if (i === last && op.status === "running") state = "current";
    if (i === last && op.status === "failed") state = "failed";
    steps.push({ label: STEP_LABELS[step], state });
  }
  return {
    title: OP_TITLES[op.kind],
    running: op.status === "running",
    steps,
    error: op.status === "failed" ? errorText(op.error) : "",
  };
}

export function attachRemoteSettings(vm: object, host: Host): RemoteHooks {
  const self = vm as HostViewModel & RemoteMembers;
  const { ko } = host;
  const $ = host.$;

  function ajax(type: "GET" | "POST", url: string, body?: unknown): Deferred {
    if (type === "GET") return $.ajax({ url, type, dataType: "json" });
    return $.ajax({ url, type, dataType: "json", contentType: "application/json", data: JSON.stringify(body ?? {}) });
  }

  function failText(xhr: XhrLike): string {
    const e = answerError(xhr && xhr.responseJSON);
    return e ? errorText(e) : `Request failed (HTTP ${(xhr && xhr.status) || 0}).`;
  }

  function notify(title: string, text: string, type: "success" | "error" | "info"): void {
    if (host.notify) host.notify(title, text, type);
  }

  // ---- form fields ------------------------------------------------------
  self.currentCloudflareApiToken = ko.observable("");
  self.newCloudflareApiToken = ko.observable("");
  self.currentRemotePrinterName = ko.observable("");
  self.currentRemoteAppUser = ko.observable("");
  self.currentRemoteAppPassword = ko.observable("");
  self.currentRemoteAutoOffMinutes = ko.observable<unknown>(0);
  self.newRemoteAutoOffMinutes = ko.observable<unknown>(0);
  autoOffWithUnit(ko, self);
  self.currentRemoteMaxFps = ko.observable<unknown>(20);
  self.newRemoteMaxFps = ko.observable<unknown>(20);
  self.currentRemoteOctoAppDirect = ko.observable(false);
  self.newRemoteOctoAppDirect = ko.observable(false);
  self.remotePrinterNameFocused = ko.observable(false);

  // ---- backend state ----------------------------------------------------
  self.remoteGatewayState = ko.observable<GatewayState | null>(null);
  self.remoteStateLoaded = ko.pureComputed(() => self.remoteGatewayState() !== null);
  const gw = () => self.remoteGatewayState()?.gateway ?? null;
  const printer = () => self.remoteGatewayState()?.printer ?? null;
  self.remoteLocked = ko.pureComputed(() => gw()?.state === "locked");
  self.remoteRemoveUnconfirmed = ko.pureComputed(() => gw()?.state === "remove_unconfirmed");
  self.remotePrinterRegistered = ko.pureComputed(() => printer()?.state === "registered");
  self.remoteOpRunning = ko.pureComputed(() => self.remoteGatewayState()?.op?.status === "running");
  self.remoteCredentialsEnabled = ko.pureComputed(() => self.remoteLocked() && (!self.remoteCopied() || gw()?.own === true));

  // The login's validation applies only while locked: until then its group
  // is disabled and its drafts are not used. The printer name belongs to
  // the gateway and may be typed before Lock (`early`).
  function validated(read: (value: string) => string, early = false): Validated<string> {
    const obs = ko.observable("") as Validated<string>;
    obs.error = ko.pureComputed(() => (self.remoteLocked() || (early && trimmed(obs())) ? read(obs()) : ""));
    return obs;
  }
  self.newRemotePrinterName = validated((raw) => {
    const name = normalizePrinterName(raw);
    const p = printer();
    if (p && p.state === "registered") return name === p.name || name === "" ? "" : PRINTER_NAME_PROBLEMS.rename_not_supported;
    const problem = printerNameProblem(name);
    // A dash typed at the end is the start of the next word: reported once
    // the field is left.
    if (problem === "edge_hyphen" && self.remotePrinterNameFocused()) return "";
    return problem ? PRINTER_NAME_PROBLEMS[problem] : "";
  }, true);
  self.newRemoteAppUser = validated((raw) => {
    const v = trimmed(raw);
    if (!v) return "Login name is required.";
    return LOGIN_RE.test(v) ? "" : "Login name: letters and digits only, at most 32.";
  });
  self.newRemoteAppPassword = validated((raw) => {
    const v = trimmed(raw);
    if (!v) return "Password is required.";
    return PASSWORD_RE.test(v) ? "" : "Password: 6 to 64 letters and digits.";
  });

  // The gateway's name is sent with Lock, never with Save: the box shows the
  // name in use, or the last one, until the user types another before Lock.
  self.remoteGatewayNameFocused = ko.observable(false);
  self.newRemoteGatewayName = ko.observable("") as Validated<string>;
  self.newRemoteGatewayName.error = ko.pureComputed(() => {
    const name = normalizePrinterName(self.newRemoteGatewayName());
    if (!self.remoteStateLoaded() || self.remoteGatewayNameReadonly()) return "";
    const problem = gatewayNameProblem(name);
    if (problem === "edge_hyphen" && self.remoteGatewayNameFocused()) return "";
    return problem ? GATEWAY_NAME_PROBLEMS[problem] : "";
  });
  let shownGatewayName = "";
  function showGatewayName(s: GatewayState, again = false): void {
    const name = s.gateway.workerName;
    if (again || s.gateway.state !== "unlocked" || self.newRemoteGatewayName.peek() === shownGatewayName) {
      self.newRemoteGatewayName(name);
    }
    shownGatewayName = name;
  }

  // The steps seen for the operation on screen, by op id.
  let seenOp = "";
  const seenSteps = ko.observable<OpStep[]>([]);
  // An operation that ended is news only to the visit that saw it run: the
  // next one, and a page loaded later, does not show its steps again. A
  // failure is shown until the dialog is closed.
  let watchedOp = "";
  const oldOp = ko.observable("");
  function noteOp(op: Op | null): void {
    if (!op) return;
    if (op.status === "running") watchedOp = op.id;
    else if (op.status === "done" && op.id !== watchedOp) oldOp(op.id);
    if (op.id !== seenOp) {
      seenOp = op.id;
      seenSteps([]);
    }
    const steps = seenSteps.peek();
    if (op.step && op.step !== "done" && !steps.includes(op.step)) seenSteps(steps.concat([op.step]));
  }

  let stateSeq = 0;
  let pollTimer: unknown = null;
  function schedulePoll(): void {
    if (pollTimer !== null || !self.remoteOpRunning.peek()) return;
    pollTimer = host.setTimeout(() => {
      pollTimer = null;
      self.refreshGatewayState();
    }, POLL_MS);
  }

  // A Save-and-test or Unlock waiting for its operation to end.
  let waiting: { opId: string; then: (op: Op) => void } | null = null;

  // `merged`: an op this page just started or a push reported, not yet
  // confirmed by a read.
  let lastFinished = "";
  // The Unlock that this page asked about.
  let removal = "";
  function applyState(next: GatewayState, merged = false): void {
    noteOp(next.op);
    self.remoteGatewayState(next);
    showGatewayName(next);
    // Another page unlocked this board or locked it to another gateway: the
    // question about the one before is void.
    const asked = self.remoteUnlockPlan.peek();
    if (asked && (next.gateway.state === "unlocked" || next.gateway.workerName !== asked.workerName)) self.remoteUnlockPlan(null);
    const op = next.op;
    if (waiting && !merged && (!op || op.id !== waiting.opId)) {
      // The operation this page waits for is gone (replaced or the plugin
      // restarted): stop waiting instead of spinning forever.
      const w = waiting;
      waiting = null;
      w.then({ id: w.opId, kind: "register", step: null, status: "failed", started: 0,
               error: { cls: "removal_unconfirmed", message: "The operation ended without a result; check the state and try again.",
                        codes: [], retryAfter: null, field: null, problem: null } });
    }
    if (op && op.status !== "running") {
      if (waiting && waiting.opId === op.id) {
        const w = waiting;
        waiting = null;
        w.then(op);
      }
      if (op.id !== lastFinished) {
        lastFinished = op.id;
        finished(op);
      }
    }
    prefill(next);
    schedulePoll();
  }

  // The plugin stored something itself (a token, a name). OctoPrint's Save
  // sends only what differs from its last reading: without a new one a token
  // emptied after Unlock is not deleted. true: OctoPrint keeps its own edits.
  function rereadSettings(): void {
    self.settingsViewModel?.requestData?.(true);
  }

  // Once per finished operation.
  function finished(op: Op): void {
    if (op.id === watchedOp) rereadSettings();
    if (op.status !== "done") {
      if (op.id === removal && printersChanged(op.error)) unlockPlan();
      const cls = op.error?.cls;
      if (op.id === watchedOp && (op.kind === "upgrade" || op.kind === "rename") && (cls === "invalid_token" || cls === "token_inactive")) {
        // The token is checked only while the operation runs.
        self.remoteUnlockNeedsToken(true);
        self.remoteGatewayError(`Paste a token for the same Cloudflare account, then press ${op.kind === "rename" ? "Rename" : "Update gateway"} again.`);
      }
      return;
    }
    if (op.kind === "unlock") {
      self.remoteUnlockNeedsToken(false);
      self.remoteUnlockPlan(null);
    }
    if (op.kind === "register" || op.kind === "rename" || op.kind === "upgrade") self.remoteUnlockNeedsToken(false);
  }

  // Locked with no printer saved yet: offer a name, a login and a password,
  // as drafts the user can change before Save.
  function prefill(s: GatewayState): void {
    if (s.gateway.state !== "locked") return;
    const p = s.printer;
    if (p.state === "registered") {
      // Read-only once registered: the box shows the name in use.
      if (p.name && self.newRemotePrinterName.peek() !== p.name) self.newRemotePrinterName(p.name);
      // Not while this page's own save runs: it registers what the form shows.
      if (!waiting) withdrawSuggestions();
      return;
    }
    suggest(fields.printer, p.suggested);
    suggest(fields.login, suggestLogin(self.loginState?.username?.()));
    suggest(fields.password, newPassword());
  }

  function suggest(f: Field<string>, value: string): void {
    if (trimmed(f.draft.peek()) || !value) return;
    f.suggested = value;
    f.draft(value);
  }

  // Another page registered this printer, so the gateway has a login. One that
  // is only suggested here must not replace it with the next Save.
  function withdrawSuggestions(): void {
    let withdrawn = false;
    for (const f of [fields.login, fields.password]) {
      if (!isSuggestion(f)) continue;
      f.draft(f.current.peek());
      f.suggested = undefined;
      withdrawn = true;
    }
    if (withdrawn) rereadSettings();
  }

  // Only the newest read is applied; a refused read (no longer an admin)
  // forgets what was shown.
  self.refreshGatewayState = () => {
    const seq = ++stateSeq;
    ajax("GET", URLS.state)
      .done((answer) => {
        if (seq !== stateSeq) return;
        const s = parseState(answer);
        if (s) applyState(s);
      })
      .fail((xhr) => {
        if (seq !== stateSeq) return;
        if (!xhr || (xhr.status !== 401 && xhr.status !== 403)) return schedulePoll();
        self.remoteGatewayState(null);
        if (waiting) {
          // A new password ends the login of a page that came through the gateway.
          waiting = null;
          testOutcome(false, "This page is not logged in any more. If you saved a new password, load the page again and log in with it.");
        }
      });
  };

  // An operation the page started, or one a push reported: shown at once,
  // then confirmed by a fresh read.
  function applyOp(op: Op): void {
    const s = self.remoteGatewayState.peek();
    if (s) applyState({ ...s, op }, true);
    self.refreshGatewayState();
  }

  // {"type": "remoteGateway", "remoteGateway": {"op", "connection"}}: the
  // push carries no addresses or logins; an administrator's page re-reads.
  self.remoteGatewayPushed = (body) => {
    const b = body !== null && typeof body === "object" ? (body as Record<string, unknown>) : {};
    const s = self.remoteGatewayState.peek();
    if (s) {
      const op = "op" in b ? parseOp(b["op"]) : s.op;
      const connection = "connection" in b ? parseConnection(b["connection"]) : s.connection;
      noteOp(op);
      self.remoteGatewayState({ ...s, op, connection });
    }
    if (self.loginState?.isAdmin?.()) self.refreshGatewayState();
  };

  // ---- Gateway: token, Lock / Unlock -----------------------------------
  self.remoteShowToken = ko.observable(false);
  self.remoteUnlockNeedsToken = ko.observable(false);
  self.remoteUnlockPlan = ko.observable<UnlockPlan | null>(null);
  // "Remove the gateway for all printers" was pressed: the page asks once more.
  self.remoteUnlockAllAsked = ko.observable(false);
  self.remoteUnlockPlan.subscribe(() => self.remoteUnlockAllAsked(false));
  self.remoteUnlockBusy = ko.observable(false);
  self.remoteGatewayError = ko.observable("");
  const lockBusy = ko.observable(false);

  self.remoteTokenReadonly = ko.pureComputed(() => {
    if (self.remoteOpRunning() || lockBusy() || self.remoteUnlockBusy()) return true;
    const g = gw();
    // Before the state is known nothing is claimed; the box stays usable.
    return !!g && g.state !== "unlocked" && !self.remoteUnlockNeedsToken();
  });
  self.remoteTokenPlaceholder = ko.pureComputed(() => {
    const g = gw();
    if (self.remoteUnlockNeedsToken()) return "Paste a token for the same Cloudflare account";
    if (g && g.state !== "unlocked") return g.tokenSaved ? "Saved" : "None saved on this board";
    return "Paste the token here";
  });
  // Lock takes the name: from then on it is part of every address.
  self.remoteGatewayNameReadonly = ko.pureComputed(
    () => gw()?.state !== "unlocked" || self.remoteOpRunning() || lockBusy());
  self.remoteGatewayNamePreview = ko.pureComputed(() => {
    const g = gw();
    const name = normalizePrinterName(self.newRemoteGatewayName());
    if (!g || g.state !== "unlocked" || g.subdomainState !== "present" || !g.subdomain || gatewayNameProblem(name)) return "";
    return `The address of every printer will start with ${gatewayOrigin(name, g.subdomain)}`;
  });
  self.remoteLockLabel = ko.pureComputed(() => {
    const g = gw();
    return g && g.state !== "unlocked" ? "Unlock" : "Lock";
  });
  self.remoteLockIcon = ko.pureComputed(() => (self.remoteLockLabel() === "Unlock" ? "fa-lock-open" : "fa-lock"));
  self.remoteLockDisabled = ko.pureComputed(
    () => !self.remoteStateLoaded() || self.remoteOpRunning() || lockBusy() || self.remoteUnlockBusy() || self.remoteCopied(),
  );

  // ---- a copied identity -------------------------------------------------
  // A cloned SD card or a restored backup carries another board's identity
  // (gateway state "copied"), or another board with this one's took the link
  // over ("duplicate"). Unlock here would remove the other board's printer,
  // so nothing but this question is offered until it is answered. A new
  // password is what locks a copy out: the board that can show that it is the
  // original may save one at once, however often the copy takes the link.
  self.remoteCopiedBusy = ko.observable(false);
  self.remoteCopied = ko.pureComputed(() => {
    const s = self.remoteGatewayState();
    return !!s && (s.gateway.state === "copied" || (s.gateway.state === "locked" && s.connection.state === "duplicate"));
  });
  self.remoteCopiedName = ko.pureComputed(() => printer()?.name || "the printer it was set up for");
  self.remoteCopiedText = ko.pureComputed(() => {
    if (!self.remoteCopied()) return "";
    const name = self.remoteCopiedName();
    const why = gw()?.state === "copied"
      ? `Remote access was set up for ${name} on another board; this OctoPrint is a copy of it (a cloned SD card or a restored backup). This board does not connect until you say which it is.`
      : `Another board connected to the gateway as ${name} with the same identity (a cloned SD card or a restored backup), so this board stopped connecting.`;
    return `${why} "This is ${name}": the original, or the same printer on new hardware; it keeps the address and login, and the other board must not use them any more. `
      + `"This is another printer": this board forgets the copied identity, nothing changes in Cloudflare, and Lock then gives it its own.`
      + (gw()?.state === "copied" ? "" : ` To lock the other board out, press "This is ${name}", then New password and Save: its key then stops working.`);
  });
  function resolveCopied(choice: "same" | "new"): void {
    if (self.remoteCopiedBusy.peek() || !self.remoteCopied.peek()) return;
    self.remoteCopiedBusy(true);
    self.remoteGatewayError("");
    ajax("POST", URLS.copied, { choice })
      .done((answer) => {
        self.remoteCopiedBusy(false);
        const s = parseState(answer);
        if (!s) {
          const e = answerError(answer);
          self.remoteGatewayError(e ? errorText(e) : "Unexpected answer from the plugin.");
          return;
        }
        if (choice === "new") {
          // The plugin forgot the other printer's name and password.
          self.newRemotePrinterName("");
          self.newRemoteAppPassword("");
          setField(fields.printer, "");
          setField(fields.password, "");
          rereadSettings();
        }
        stateSeq++;     // a read that started before the answer is older
        applyState(s);
      })
      .fail((xhr) => {
        self.remoteCopiedBusy(false);
        self.remoteGatewayError(failText(xhr));
        self.refreshGatewayState();
      });
  }
  self.remoteCopiedSame = () => resolveCopied("same");
  self.remoteCopiedNew = () => resolveCopied("new");

  function startOp(url: string, body: unknown, busy: Observable<boolean>, onError: (text: string, e: GatewayError | null) => void,
                   onOp?: (op: Op) => void): void {
    busy(true);
    ajax("POST", url, body)
      .done((answer) => {
        busy(false);
        const op = parseOp(answer && typeof answer === "object" ? (answer as Record<string, unknown>)["op"] : null);
        if (op) {
          if (onOp) onOp(op);
          applyOp(op);
          return;
        }
        const e = answerError(answer);
        onError(e ? errorText(e) : "Unexpected answer from the plugin.", e);
      })
      .fail((xhr) => {
        busy(false);
        onError(failText(xhr), answerError(xhr && xhr.responseJSON));
      });
  }

  // Lock found no gateway with this name, but another one of PiNozCam: the
  // user says which one it is. Nothing was added.
  // It is about the account of the token that was sent, so only the page that
  // sent it asks, and only as long as the token stays. In another page Lock
  // asks again.
  const sent = ko.observable<{ op: string; token: string } | null>(null);
  const otherGateway = (): GatewayError | null => {
    const mine = sent();
    if (!mine || mine.op !== self.remoteGatewayState()?.op?.id || mine.token !== trimmed(self.newCloudflareApiToken())) return null;
    const op = self.remoteGatewayState()?.op;
    return gw()?.state === "unlocked" && op?.kind === "lock" && op.status === "failed" && op.id !== oldOp()
      && op.error?.cls === "other_gateway" ? op.error : null;
  };
  self.remoteOtherGateways = ko.pureComputed(() => otherGateway()?.gateways ?? []);
  self.remoteOtherGatewayName = ko.pureComputed(() => otherGateway()?.name ?? "");
  self.remoteOtherGatewayText = ko.pureComputed(() => {
    const found = self.remoteOtherGateways();
    if (!found.length) return "";
    return `Your account has the PiNozCam gateway${found.length > 1 ? "s" : ""} ${found.map((name) => `"${name}"`).join(", ")}, `
      + `but none with the name "${self.remoteOtherGatewayName()}". Printers that share one gateway need the same gateway name. `
      + `A second gateway has its own logins and updates.`;
  });
  self.remoteOtherGatewayUse = (name) => {
    if (self.remoteLockDisabled.peek() || !self.remoteOtherGateways.peek().includes(name)) return;
    const join = otherGateway()?.question ?? "";
    self.newRemoteGatewayName(name);
    lock({ join });
  };
  self.remoteOtherGatewayAdd = () => {
    const name = self.remoteOtherGatewayName.peek();
    if (self.remoteLockDisabled.peek() || !name) return;
    const separate = otherGateway()?.question ?? "";
    self.newRemoteGatewayName(name);
    lock({ separate });
  };

  // `answer` to that question, by its ID: use a gateway that is there, or add
  // a second one.
  function lock(answer: { join: string } | { separate: string } | Record<string, never> = {}): void {
    const token = trimmed(self.newCloudflareApiToken.peek());
    if (!token && !gw()?.tokenSaved) {
      self.remoteGatewayError("Paste the Cloudflare API Token first.");
      return;
    }
    self.remoteGatewayError("");
    self.remoteSubdomainNote("");
    self.remoteSubdomainChanged(false);
    // Typed before Lock: said now, not when the printer is saved.
    const nameError = self.newRemoteGatewayName.error.peek() || self.newRemotePrinterName.error.peek();
    if (nameError) {
      self.remoteGatewayError(nameError);
      return;
    }
    const on = switchDraft();
    const name = normalizePrinterName(self.newRemoteGatewayName.peek());
    const asked = self.remoteGatewayState.peek()?.op;
    startOp(URLS.lock, { token, name, ...answer, ...on }, lockBusy, (text, e) => {
      // Refused: the question was too old.
      if (e?.cls === "other_gateway" && asked) oldOp(asked.id);
      self.remoteGatewayError(text);
    }, (op) => { sent({ op: op.id, token }); switchSaved(on); });
  }

  // "Enable Remote Access" ticked but not saved yet goes with Lock, with the
  // save before a Test and with the Test, together with "Turn off after":
  // the user has made that choice, and a Test of a switch that is still off
  // says nothing. The plugin stores it and pushes the switch; before the
  // printer is saved on the gateway it waits for that.
  interface SwitchDraft { enableRemote?: true; remoteAutoOffMinutes?: number }
  // Not read from the computed in an event: OctoPrint defers its update.
  const switchUnsaved = (): boolean => !!self.newEnableRemote?.() && !self.currentEnableRemote?.();
  self.remoteSwitchUnsaved = ko.pureComputed(switchUnsaved);
  function switchDraft(): SwitchDraft {
    if (!switchUnsaved()) return {};
    const minutes = parseInt(String(self.newRemoteAutoOffMinutes.peek()), 10);
    return { enableRemote: true, ...(Number.isNaN(minutes) ? {} : { remoteAutoOffMinutes: minutes }) };
  }
  function switchSaved(sent: SwitchDraft): void {
    if (sent.remoteAutoOffMinutes !== undefined) setField(fields.autoOff, sent.remoteAutoOffMinutes);
  }

  // The token Unlock may send: only one pasted for re-authorization.
  function unlockToken(): { token?: string } {
    const token = trimmed(self.newCloudflareApiToken.peek());
    return self.remoteUnlockNeedsToken.peek() && token ? { token } : {};
  }

  // The answer was not about the printers that are on the gateway now.
  const printersChanged = (e: GatewayError | null): boolean => e?.cls === "shared" && e.problem === "changed";

  // Unlock first asks what removal would touch. Nothing is removed until the
  // user picks one of the plan's buttons. `why`: what the page says when it
  // asks again by itself.
  function unlockPlan(why = ""): void {
    self.remoteGatewayError(why);
    self.remoteUnlockPlan(null);
    // No token kept and none pasted yet: ask for one before asking Cloudflare.
    if (!gw()?.tokenSaved && !self.remoteUnlockNeedsToken.peek()) {
      self.remoteUnlockNeedsToken(true);
      self.remoteGatewayError("No token is saved on this board. Paste a token for the same Cloudflare account, then press Unlock again.");
      return;
    }
    self.remoteUnlockBusy(true);
    ajax("POST", URLS.unlock, { scope: "plan", ...unlockToken() })
      .done((answer) => {
        self.remoteUnlockBusy(false);
        const plan = parsePlan(answer);
        if (plan) {
          self.remoteUnlockPlan(plan);
          return;
        }
        planFailed(answerError(answer), "Unexpected answer from the plugin.");
      })
      .fail((xhr) => {
        self.remoteUnlockBusy(false);
        planFailed(answerError(xhr && xhr.responseJSON), failText(xhr));
      });
  }

  function planFailed(e: GatewayError | null, fallback: string): void {
    // A missing, expired or revoked token is renewed inside Unlock: the box
    // opens for a token of the same account.
    if (e && (e.cls === "invalid_token" || e.cls === "token_inactive")) {
      self.remoteUnlockNeedsToken(true);
      self.remoteGatewayError(errorText(e) + " Paste a token for the same Cloudflare account, then press Unlock again.");
      return;
    }
    self.remoteGatewayError(e ? errorText(e) : fallback);
  }

  self.remoteLockClick = () => {
    if (self.remoteLockDisabled.peek()) return;
    if (self.remoteLockLabel.peek() === "Unlock") unlockPlan();
    else lock();
  };

  self.remoteUnlockPlanText = ko.pureComputed(() => {
    const plan = self.remoteUnlockPlan();
    if (!plan) return "";
    const g = gw();
    const where = g && g.subdomain ? ` on ${g.subdomain}.workers.dev` : "";
    const worker = plan.workerName || g?.workerName || "";
    if (!plan.workerPresent) {
      return `The gateway ${worker}${where} was already removed from your Cloudflare account. `
        + `"Remove this printer only" clears the old address and login on this board. Then you can press Lock again.`;
    }
    if (plan.canRemoveWorker) {
      return `No other printer is registered on the gateway ${worker}${where}. `
        + `"Remove the gateway" stops this printer's remote access and deletes the Worker ${worker} from your Cloudflare account. `
        + `"Remove this printer only" withdraws this printer and keeps the Worker.`;
    }
    const n = plan.otherInstalls;
    if (!n || !plan.listed) {
      return `The gateway ${worker}${where} does not list this printer, so PiNozCam cannot remove the gateway from this board. `
        + `"Remove this printer only" clears the old address and login on this board.`;
    }
    if (self.remoteUnlockAllAsked()) {
      return `This deletes the Worker ${worker} from your Cloudflare account. Remote access stops for all ${n + 1} printers: `
        + `this one and ${n} other${n === 1 ? "" : "s"}. Their addresses, logins and QR codes stop working. `
        + `To use one of the others remotely again, open its own settings: Unlock \u2192 Remove this printer only, then Lock.`;
    }
    return `${n} other printer${n === 1 ? " is" : "s are"} registered on the gateway ${worker}${where} `
      + `(counted from their registrations, online or not). `
      + `"Remove this printer only" withdraws this printer's address, login and board link; the others keep working. `
      + `"Remove the gateway for all printers" ends remote access for every one of them.`;
  });

  // `plan`: the question the user answered. The plugin removes the gateway
  // only while exactly the printers of that question are on it, and this
  // printer only from the gateway of that question.
  function unlock(scope: "printer" | "worker", plan: string): void {
    const body = { scope, plan, ...unlockToken() };
    self.remoteUnlockPlan(null);
    startOp(URLS.unlock, body, self.remoteUnlockBusy, (text, e) => {
      if (printersChanged(e)) unlockPlan(text);
      else self.remoteGatewayError(text);
    }, (op) => { removal = op.id; });
  }
  self.remoteUnlockPrinter = () => {
    const plan = self.remoteUnlockPlan.peek();
    if (plan) unlock("printer", plan.planId);
  };
  self.remoteUnlockWorker = () => {
    const plan = self.remoteUnlockPlan.peek();
    if (!plan || !plan.canRemoveWorker) return;
    unlock("worker", plan.planId);
  };
  self.remoteUnlockAllOffered = ko.pureComputed(() => {
    const plan = self.remoteUnlockPlan();
    return !!plan && plan.workerPresent && plan.listed && plan.otherInstalls > 0;
  });
  self.remoteUnlockAll = () => {
    if (self.remoteUnlockAllOffered.peek()) self.remoteUnlockAllAsked(true);
  };
  self.remoteUnlockAllConfirm = () => {
    const plan = self.remoteUnlockPlan.peek();
    if (!plan || !self.remoteUnlockAllAsked.peek()) return;
    unlock("worker", plan.planId);
  };
  self.remoteUnlockCancel = () => {
    self.remoteUnlockPlan(null);
    if (self.remoteUnlockNeedsToken.peek()) {
      self.remoteUnlockNeedsToken(false);
      self.remoteGatewayError("");
    }
  };

  function opFor(kinds: readonly OpKind[]): Computed<OpView | null> {
    return ko.pureComputed(() => {
      const op = self.remoteGatewayState()?.op ?? null;
      return op && op.id !== oldOp() && kinds.includes(op.kind) ? opView(op, seenSteps()) : null;
    });
  }
  self.remoteGatewayOp = opFor(["lock", "unlock", "rename", "subdomain", "upgrade"]);
  self.remoteRegisterOp = opFor(["register"]);

  // ---- Gateway: version ------------------------------------------------
  self.remoteVersionText = ko.pureComputed(() => {
    const g = gw();
    if (!g || g.state !== "locked") return "";
    if (g.outdated) return `${g.deployedVersion || "Older"}, this PiNozCam comes with ${g.bundledVersion}`;
    return g.deployedVersion === g.bundledVersion ? g.deployedVersion
      : `${g.deployedVersion}, newer than this PiNozCam (${g.bundledVersion})`;
  });
  self.remoteUpgradeOffered = ko.pureComputed(() => gw()?.state === "locked" && !!gw()?.outdated);
  const upgradeBusy = ko.observable(false);
  self.remoteUpgradeDisabled = ko.pureComputed(() => upgradeBusy() || self.remoteOpRunning());
  self.remoteUpgradeClick = () => {
    if (!self.remoteUpgradeOffered.peek() || self.remoteUpgradeDisabled.peek()) return;
    self.remoteGatewayError("");
    const body = unlockToken();
    if (!body.token && !gw()?.tokenSaved) {
      self.remoteUnlockNeedsToken(true);
      self.remoteGatewayError("No token is saved on this board. Paste a token for the same Cloudflare account, then press Update gateway again.");
      return;
    }
    startOp(URLS.upgrade, body, upgradeBusy, (text, e) => {
      if (e && (e.cls === "invalid_token" || e.cls === "token_inactive")) self.remoteUnlockNeedsToken(true);
      self.remoteGatewayError(text);
    });
  };

  // ---- Gateway: subdomain ----------------------------------------------
  self.remoteSubdomainUrl = SUBDOMAIN_DASHBOARD;
  self.remoteSubdomainBusy = ko.observable(false);
  self.remoteSubdomainNote = ko.observable("");
  self.remoteSubdomainChanged = ko.observable(false);
  self.remoteSubdomainRequired = ko.pureComputed(() => {
    const s = self.remoteGatewayState();
    if (!s) return false;
    return s.gateway.subdomainState === "required"
      || (s.op?.status === "failed" && s.op.error?.cls === "subdomain_required");
  });
  self.remoteSubdomainText = ko.pureComputed(() => {
    const g = gw();
    if (self.remoteSubdomainRequired()) return "Subdomain is required";
    if (g && g.subdomainState === "present" && g.subdomain) return `${g.subdomain}.workers.dev`;
    return "Not checked";
  });

  // The check needs a token. Once locked none may be kept, and Lock is not
  // offered any more: the token box opens for one of the same account, sent
  // with this check only (as for Unlock and a save).
  const TOKEN_FOR_CHECK = "Paste a token for the same Cloudflare account into Cloudflare API Token, then press Refresh.";
  function checkFailed(e: GatewayError | null, fallback: string): void {
    const needsToken = !!e && (e.cls === "invalid_token" || e.cls === "token_inactive") && gw()?.state !== "unlocked";
    if (needsToken) self.remoteUnlockNeedsToken(true);
    const said = e ? errorText(e) : fallback;
    self.remoteSubdomainNote(needsToken ? `${said} ${TOKEN_FOR_CHECK}` : said);
  }
  self.remoteRecheckSubdomain = () => {
    if (self.remoteSubdomainBusy.peek() || self.remoteOpRunning.peek() || self.remoteCopied.peek()) return;
    const g = gw();
    const token = self.remoteTokenReadonly.peek() ? "" : trimmed(self.newCloudflareApiToken.peek());
    const reauthorized = !!token && !!g && g.state !== "unlocked";
    if (!token && !g?.tokenSaved) {
      if (g && g.state !== "unlocked") {
        self.remoteUnlockNeedsToken(true);
        self.remoteSubdomainNote(`No token is saved on this board. ${TOKEN_FOR_CHECK}`);
      } else {
        self.remoteSubdomainNote("Press Lock once the subdomain is set; it checks again.");
      }
      return;
    }
    const before = g?.subdomain ?? "";
    self.remoteSubdomainBusy(true);
    self.remoteSubdomainNote("Checking the subdomain\u2026");
    ajax("POST", URLS.subdomain, token ? { token } : {})
      .done((answer) => {
        self.remoteSubdomainBusy(false);
        const a = answer !== null && typeof answer === "object" ? (answer as Record<string, unknown>) : {};
        if (a["ok"] === true) {
          const sub = typeof a["subdomain"] === "string" ? a["subdomain"] : "";
          self.remoteSubdomainNote("");
          // The pasted token was for this check; an Unlock waiting for the
          // user's choice still needs it.
          if (reauthorized && !self.remoteUnlockPlan.peek()) {
            self.remoteUnlockNeedsToken(false);
            self.newCloudflareApiToken(self.currentCloudflareApiToken.peek());
            self.remoteShowToken(false);
          }
          if (self.remoteLocked.peek() && before && sub && sub !== before) self.remoteSubdomainChanged(true);
          self.refreshGatewayState();
          return;
        }
        checkFailed(answerError(answer), "Unexpected answer from the plugin.");
        self.refreshGatewayState();
      })
      .fail((xhr) => {
        self.remoteSubdomainBusy(false);
        checkFailed(answerError(xhr && xhr.responseJSON), failText(xhr));
      });
  };

  // Update opens Cloudflare's page in a new tab (the link does that); when
  // this window gets the focus back the subdomain is checked again.
  let updateArmed = false;
  const updateOpened = ko.observable(false);
  // "Refresh" stands beside Update once there is something to check
  // again: Lock does it before the gateway is locked, not after.
  self.remoteRecheckOffered = ko.pureComputed(() => {
    const g = gw();
    return !!g && !self.remoteCopied() && (g.state !== "unlocked" || self.remoteSubdomainRequired() || updateOpened());
  });
  if (host.window && host.window.addEventListener) {
    host.window.addEventListener("focus", () => {
      if (!updateArmed) return;
      updateArmed = false;
      self.remoteRecheckSubdomain();
    });
  }
  self.remoteUpdateClick = () => {
    updateArmed = true;
    updateOpened(true);
    return true;  // let the link open
  };

  // ---- HTTPS Authentication, and the printer name -----------------------
  const renameBusy = ko.observable(false);
  self.remotePrinterNameReadonly = ko.pureComputed(() => self.remotePrinterRegistered());
  // Rename has its own box: OctoPrint's Save never sends what is typed there.
  self.remoteRenaming = ko.observable(false);
  self.newRemoteRename = ko.observable("") as Validated<string>;
  self.newRemoteRename.error = ko.pureComputed(() => {
    const name = normalizePrinterName(self.newRemoteRename());
    const problem = name ? printerNameProblem(name) : null;
    return problem ? PRINTER_NAME_PROBLEMS[problem] : "";
  });
  self.remoteRenameOffered = ko.pureComputed(
    () => gw()?.state === "locked" && self.remotePrinterRegistered() && !self.remoteCopied() && !self.remoteRenaming());
  self.remoteRenamePreview = ko.pureComputed(() => {
    const name = normalizePrinterName(self.newRemoteRename());
    const origin = gw()?.origin;
    return origin && name && name !== printer()?.name && !printerNameProblem(name) ? printerAddress(origin, name) : "";
  });
  self.remoteRenameDisabled = ko.pureComputed(() => !self.remoteRenamePreview() || self.remoteOpRunning() || renameBusy());
  self.remoteRenameClick = () => {
    if (!self.remoteRenameOffered.peek()) return;
    self.newRemoteRename(printer()?.name ?? "");
    self.remoteRenaming(true);
  };
  self.remoteRenameCancel = () => self.remoteRenaming(false);
  self.remoteRenameSave = () => {
    if (self.remoteRenameDisabled.peek()) return;
    self.remoteGatewayError("");
    const token = unlockToken();
    if (!token.token && !gw()?.tokenSaved) {
      self.remoteUnlockNeedsToken(true);
      self.remoteGatewayError("No token is saved on this board. Paste a token for the same Cloudflare account, then press Rename again.");
      return;
    }
    const printerName = normalizePrinterName(self.newRemoteRename.peek());
    startOp(URLS.rename, { printerName, ...token }, renameBusy, (text, e) => {
      if (e && (e.cls === "invalid_token" || e.cls === "token_inactive")) self.remoteUnlockNeedsToken(true);
      self.remoteGatewayError(text);
    }, () => self.remoteRenaming(false));
  };
  self.remotePrinterNameHint = ko.pureComputed(() => printer()?.suggested ?? "");
  self.remotePrinterNamePreview = ko.pureComputed(() => {
    const g = gw();
    const raw = self.newRemotePrinterName();
    const name = normalizePrinterName(raw);
    if (self.remotePrinterRegistered() || printerNameProblem(name)) return "";
    const exact = name !== trimmed(raw) ? `Saved as "${name}". ` : "";
    return exact + (g && g.origin ? `The address will be ${printerAddress(g.origin, name)}` : "");
  });

  self.remoteShowPassword = ko.observable(false);
  function newPassword(): string {
    const c = host.window?.crypto;
    if (!c) return "";
    return generatePassword((n) => c.getRandomValues(new Uint8Array(n)));
  }
  self.remoteNewPassword = () => {
    const pw = newPassword();
    if (!pw) {
      notify("No password made", "This browser offers no secure random numbers; type one yourself.", "error");
      return;
    }
    self.newRemoteAppPassword(pw);
    self.remoteShowPassword(true);
  };

  // Unsaved printer fields, a printer that was never saved, or a saved
  // change that is not in effect (the plugin could not register it, e.g. an
  // OctoPrint Save with no token kept): Test offers to save first. The
  // plugin works "pending" out from what is stored, so this also holds after
  // a restart or another operation.
  self.remoteGatewayDirty = ko.pureComputed(() => {
    return normalizePrinterName(self.newRemotePrinterName()) !== normalizePrinterName(self.currentRemotePrinterName())
      || trimmed(self.newRemoteAppUser()) !== trimmed(self.currentRemoteAppUser())
      || trimmed(self.newRemoteAppPassword()) !== trimmed(self.currentRemoteAppPassword())
      || !self.remotePrinterRegistered()
      || printer()?.pending === true;
  });
  self.remotePendingText = ko.pureComputed(() => {
    const p = printer();
    if (!p || !p.pending || !self.remoteLocked() || self.remoteOpRunning()) return "";
    return p.state === "registered"
      ? `Saved here, but not applied yet: the gateway still uses the login ${p.login || "saved before"} and its password. Press Test to apply the change.`
      : "Saved here, but this printer is not on the gateway yet. Press Test to save it there.";
  });

  self.remoteTestBusy = ko.observable(false);
  self.remoteTestResult = ko.observable("");
  self.remoteTestOk = ko.observable(false);
  self.remoteTestBad = ko.observable(false);
  self.remoteTestChecks = ko.observable<CheckView[]>([]);
  self.remoteTestConfirm = ko.observable(false);
  self.remoteTestLabel = ko.pureComputed(() => (self.remoteTestBusy() ? "Testing\u2026" : "Test"));

  function testOutcome(ok: boolean, text: string, checks: CheckView[] = []): void {
    self.remoteTestBusy(false);
    self.remoteTestOk(ok);
    self.remoteTestBad(!ok);
    self.remoteTestResult(text);
    self.remoteTestChecks(checks);
  }

  function runTest(): void {
    self.remoteTestBusy(true);
    const on = switchDraft();
    ajax("POST", URLS.test, on)
      .done((answer) => {
        switchSaved(on);
        const r = parseTest(answer);
        if (!r) {
          const e = answerError(answer);
          testOutcome(false, e ? errorText(e) : "Unexpected answer from the plugin.");
          return;
        }
        const checks = r.checks.map((c: TestCheck) => ({ label: CHECK_LABELS[c.id] ?? c.id, ok: c.ok, detail: c.detail }));
        testOutcome(r.ok, TEST_LABELS[r.state], checks);
      })
      .fail((xhr) => testOutcome(false, failText(xhr)));
  }

  function resetTest(): void {
    self.remoteTestOk(false);
    self.remoteTestBad(false);
    self.remoteTestResult("");
    self.remoteTestChecks([]);
  }

  // Clean: Test only reads. Unsaved printer fields: ask first, and save
  // only those three and a ticked switch.
  self.remoteTest = () => {
    if (self.remoteTestBusy.peek() || !self.remoteLocked.peek() || self.remoteOpRunning.peek()) return;
    resetTest();
    if (self.remoteGatewayDirty.peek()) {
      self.remoteTestConfirm(true);
      return;
    }
    runTest();
  };
  // The user selects Enable Remote Access: nothing is left to fill in, so the
  // Test runs at once. It turns remote access on, as the button does.
  self.remoteEnableCheck = ko.observable(false);
  self.remoteEnableChanged = () => {
    self.remoteEnableCheck(false);
    if (!switchUnsaved() || !self.remotePrinterRegistered.peek() || self.remoteGatewayDirty.peek()) return;
    self.remoteTest();
    self.remoteEnableCheck(self.remoteTestBusy.peek());
  };
  self.remoteEnableCheckText = ko.pureComputed(() =>
    self.remoteTestBusy() ? "PiNozCam turns remote access on and tests the address\u2026" : self.remoteTestResult());
  self.remoteTestCancel = () => {
    self.remoteTestConfirm(false);
  };
  // Writing the printer's record needs the Cloudflare token. When none is
  // saved (an older PiNozCam could forget it after Lock) or it is refused, the
  // token box opens for a token of the same account. That one is sent with
  // this save only and never with OctoPrint's Save.
  const TOKEN_FOR_SAVE = "Paste a token for the same Cloudflare account into Cloudflare API Token, then press Test again.";
  function saveNeedsToken(e: GatewayError | null): boolean {
    if (!e || (e.cls !== "invalid_token" && e.cls !== "token_inactive")) return false;
    self.remoteUnlockNeedsToken(true);
    return true;
  }
  self.remoteTestSaveAndRun = () => {
    self.remoteTestConfirm(false);
    if (self.remoteTestBusy.peek()) return;
    const problems = [self.newRemotePrinterName, self.newRemoteAppUser, self.newRemoteAppPassword]
      .map((f) => f.error.peek()).filter((e) => e);
    if (problems.length) {
      testOutcome(false, problems.join(" "));
      return;
    }
    const pasted = self.remoteUnlockNeedsToken.peek() ? trimmed(self.newCloudflareApiToken.peek()) : "";
    if (!gw()?.tokenSaved && !pasted) {
      self.remoteUnlockNeedsToken(true);
      testOutcome(false, `No token is saved on this board. ${TOKEN_FOR_SAVE}`);
      return;
    }
    const sent = {
      printerName: normalizePrinterName(self.newRemotePrinterName.peek()),
      login: trimmed(self.newRemoteAppUser.peek()),
      password: trimmed(self.newRemoteAppPassword.peek()),
    };
    resetTest();
    const refused = (text: string, e: GatewayError | null): void =>
      testOutcome(false, saveNeedsToken(e) ? `${text} ${TOKEN_FOR_SAVE}` : text);
    const on = switchDraft();
    const body = { ...sent, ...on, ...(pasted ? { token: pasted } : {}) };
    startOp(URLS.credentials, body, self.remoteTestBusy, refused, (op) => {
      switchSaved(on);
      self.remoteTestBusy(true);
      waiting = {
        opId: op.id,
        then: (end) => {
          if (end.status !== "done") {
            refused(errorText(end.error) || "Saving this printer failed.", end.error);
            return;
          }
          // Saved on the server: these three are no longer drafts, and
          // OctoPrint's copy must not send the old values back.
          setField(fields.printer, sent.printerName);
          setField(fields.login, sent.login);
          setField(fields.password, sent.password);
          runTest();
        },
      };
    });
  };
  self.remoteConnectionText = ko.pureComputed(() => {
    const s = self.remoteGatewayState();
    if (!s || s.printer.state !== "registered") return "";
    // A Save changes the board key: the board is refused for some seconds until
    // it has the new one and all servers know that.
    if (s.connection.state === "auth_failed" && self.remoteOpRunning()) return CONNECTION_LABELS.connecting;
    return CONNECTION_LABELS[s.connection.state];
  });

  // Addresses and the QR code come from the backend's state only: what the
  // gateway uses now, never a draft.
  self.remoteAddress = ko.pureComputed(() => printer()?.address ?? "");
  self.remoteAppUrl = ko.pureComputed(() => printer()?.appAddress ?? "");
  self.remoteShowAppUrl = ko.observable(false);
  self.remoteAppUrlShown = ko.pureComputed(() => {
    const url = self.remoteAppUrl();
    if (!url) return "Not generated: lock the gateway and save this printer first.";
    return self.remoteShowAppUrl() ? url : maskAppAddress(url);
  });
  self.remoteQrWithLogin = ko.observable(false);
  self.remoteQrSvg = ko.pureComputed(() => {
    const text = self.remoteQrWithLogin() && self.remoteAppUrl() ? self.remoteAppUrl() : self.remoteAddress();
    if (!text || typeof host.qrcode !== "function") return "";
    const qr = host.qrcode(0, "M");
    qr.addData(text);
    qr.make();
    return qr.createSvgTag({ cellSize: 4, margin: 2 });
  });
  self.remoteEnableNeedsPrinter = ko.pureComputed(
    () => !!(self.newEnableRemote && self.newEnableRemote()) && self.remoteStateLoaded() && !self.remotePrinterRegistered(),
  );
  self.remoteEnableUnsaved = ko.pureComputed(
    () => self.remoteSwitchUnsaved() && self.remotePrinterRegistered() && !self.remoteEnableCheck(),
  );

  // ---- other settings: info, usage, copy -------------------------------
  self.remoteInfo = ko.observable<Record<string, unknown>>({});
  self.remoteAutologinLocal = ko.pureComputed(() => !!self.remoteInfo()["autologinLocal"]);
  let infoSeq = 0;
  self.refreshRemoteInfo = () => {
    const seq = ++infoSeq;
    ajax("GET", URLS.info)
      .done((answer) => {
        if (seq === infoSeq) {
          self.remoteInfo(answer !== null && typeof answer === "object" ? (answer as Record<string, unknown>) : {});
        }
      })
      .fail((xhr) => {
        if (seq === infoSeq && xhr && (xhr.status === 401 || xhr.status === 403)) self.remoteInfo({});
      });
  };

  self.remoteUsageData = ko.observable<Record<string, unknown> | null>(null);
  self.remoteUsageNote = ko.observable("");
  self.remoteUsageBusy = ko.observable(false);
  const USAGE_ROWS: readonly [string, string, number, string][] = [
    ["workerRequests", "Page and app requests", 100000, ""],
    ["doRequests", "Requests and live updates", 100000, ""],
    ["doGbS", "Gateway time", 13000, " GB-s"],
  ];
  self.remoteUsageMeters = ko.pureComputed(() => {
    const u = self.remoteUsageData();
    if (!u) return [];
    const pcts = (u["pct"] !== null && typeof u["pct"] === "object" ? u["pct"] : {}) as Record<string, unknown>;
    return USAGE_ROWS.map(([key, name, free, unit]) => {
      const used = typeof u[key] === "number" ? (u[key] as number) : 0;
      const pct = typeof pcts[key] === "number" ? (pcts[key] as number) : 0;
      return {
        name,
        value: `${used.toLocaleString()}${unit} of ${free.toLocaleString()}${unit} (${pct}%)`,
        width: Math.min(100, Math.max(pct, pct > 0 ? 0.5 : 0)) + "%",
        level: pct >= 100 ? "danger" : pct >= 80 ? "warning" : "normal",
        title: `${name}: ${used.toLocaleString()}${unit} of ${free.toLocaleString()}${unit} used today`,
      };
    });
  });
  self.remoteUsage = () => {
    if (self.remoteUsageBusy.peek()) return;
    self.remoteUsageBusy(true);
    ajax("POST", URLS.usage, {})
      .done((answer) => {
        self.remoteUsageBusy(false);
        const a = answer !== null && typeof answer === "object" ? (answer as Record<string, unknown>) : {};
        if (a["ok"] === true) {
          self.remoteUsageData(a);
          self.remoteUsageNote(usageReset(Date.now()));
        } else {
          self.remoteUsageNote(typeof a["message"] === "string" ? a["message"] : "Usage could not be read.");
        }
      })
      .fail((xhr) => {
        self.remoteUsageBusy(false);
        self.remoteUsageNote(`Request failed (HTTP ${(xhr && xhr.status) || 0}).`);
      });
  };

  self.copyText = (text) => {
    if (!text) return;
    const done = () => notify("Copied", "Copied to the clipboard.", "success");
    const w = host.window;
    // navigator.clipboard exists only on https or localhost; OctoPrint at
    // home is usually plain http, so fall back to a hidden field.
    if (w && w.navigator && w.navigator.clipboard && w.isSecureContext) {
      w.navigator.clipboard.writeText(text).then(done, () => undefined);
      return;
    }
    const d = host.document;
    if (!d || !d.createElement || !d.body) return;
    const area = d.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style["position"] = "fixed";
    area.style["opacity"] = "0";
    d.body.appendChild(area);
    area.select();
    try {
      if (d.execCommand && d.execCommand("copy")) done();
    } catch {
      // the field stays selectable by hand
    }
    d.body.removeChild(area);
  };

  // Usage is read each time the Remote Access tab is shown and on its
  // refresh button, never on a timer: each read is three Cloudflare API
  // calls. The state is read then too, so reopening Settings shows what the
  // plugin has now.
  self._remoteTabInView = () =>
    $("#settings_plugin_pinozcam").hasClass("active")
    && $("#pinozcam_pane_remote").hasClass("active")
    && $("#settings_dialog").is(":visible");
  self.onRemoteTabShown = () => {
    self.refreshRemoteInfo();
    self.refreshGatewayState();
    self.remoteUsage();
  };
  // Any settings save (this form or OctoPrint's own Save) may start a
  // registration: read the state again.
  self.onEventSettingsUpdated = () => {
    if (!self.loginState?.isAdmin?.()) return;
    self.refreshRemoteInfo();
    self.refreshGatewayState();
    // The board follows a changed switch about a second later, and a
    // switch-off ends the plugin's pushes: without a second look the page
    // would go on saying "Online".
    host.setTimeout(self.refreshGatewayState, SWITCH_SETTLED_MS);
  };

  // ---- loading and saving ------------------------------------------------
  interface Field<T> {
    key: string;
    draft: Observable<T>;
    current: Observable<T>;
    read: (v: unknown) => T;
    // The value as it is posted.
    send: (v: T) => unknown;
    // What this page put into the empty draft, until a value is stored.
    suggested?: T | undefined;
  }
  const same = (v: unknown): unknown => v;
  const whole = (v: unknown): number => parseInt(String(v), 10);
  const str = (v: unknown): string => (v === undefined || v === null ? "" : String(v));
  const fields: {
    token: Field<string>; printer: Field<string>; login: Field<string>; password: Field<string>;
    autoOff: Field<unknown>; fps: Field<unknown>; octoAppDirect: Field<boolean>;
  } = {
    token: { key: "cloudflareApiToken", draft: self.newCloudflareApiToken, current: self.currentCloudflareApiToken, read: str, send: str },
    printer: { key: "remotePrinterName", draft: self.newRemotePrinterName, current: self.currentRemotePrinterName, read: str, send: normalizePrinterName },
    login: { key: "remoteAppUser", draft: self.newRemoteAppUser, current: self.currentRemoteAppUser, read: str, send: trimmed },
    password: { key: "remoteAppPassword", draft: self.newRemoteAppPassword, current: self.currentRemoteAppPassword, read: str, send: trimmed },
    autoOff: { key: "remoteAutoOffMinutes", draft: self.newRemoteAutoOffMinutes, current: self.currentRemoteAutoOffMinutes, read: same, send: whole },
    fps: { key: "remoteMaxFps", draft: self.newRemoteMaxFps, current: self.currentRemoteMaxFps, read: same, send: whole },
    octoAppDirect: { key: "remoteOctoAppDirect", draft: self.newRemoteOctoAppDirect, current: self.currentRemoteOctoAppDirect, read: (v: unknown) => !!v, send: (v: unknown) => !!v },
  };
  let stored: Stored = {};
  let subscriptions: { dispose(): void }[] = [];

  function storedObservable(key: string): Observable<unknown> | null {
    const o = stored[key];
    return typeof o === "function" ? (o as Observable<unknown>) : null;
  }

  // Compared as posted: the "0" of an input is the stored 0. As text: NaN,
  // an empty number field, is not equal to itself.
  function edited<T>(f: Field<T>): boolean {
    return String(f.send(f.draft.peek())) !== String(f.send(f.current.peek()));
  }

  function isSuggestion<T>(f: Field<T>): boolean {
    return f.suggested !== undefined && f.draft.peek() === f.suggested;
  }

  // A value the server now holds: the baseline, and the draft if the user had
  // not changed it. A suggestion is no change of the user.
  function follow<T>(f: Field<T>, value: T): void {
    const isStored = trimmed(value) !== "";
    if (!edited(f) || (isStored && isSuggestion(f))) f.draft(value);
    if (isStored) f.suggested = undefined;
    f.current(value);
  }

  // The same, and OctoPrint's copy.
  function setField<T>(f: Field<T>, value: T): void {
    follow(f, value);
    const o = storedObservable(f.key);
    if (o && o.peek() !== value) o(value);
  }

  return {
    load(settings) {
      stored = settings || {};
      for (const sub of subscriptions) sub.dispose();
      subscriptions = [];
      for (const f of Object.values(fields) as Field<unknown>[]) {
        const o = storedObservable(f.key);
        const value = f.read(o ? o() : undefined);
        f.draft(value);
        f.current(value);
        // OctoPrint re-reads the settings after every save: follow the
        // server, keeping a draft the user has changed since.
        if (o) {
          subscriptions.push(o.subscribe((v) => {
            if (!self._copying) follow(f, f.read(v));
          }));
        }
      }
      self.refreshRemoteInfo();
      self.refreshGatewayState();
    },
    payload() {
      const out: Record<string, unknown> = {};
      const g = gw();
      for (const f of Object.values(fields) as Field<unknown>[]) {
        // The token is the form's only while unlocked. After Lock the plugin
        // owns it, and a token pasted to re-authorize an Unlock or a save is
        // sent with that request only.
        if (f.key === fields.token.key && g && g.state !== "unlocked") continue;
        // null: OctoPrint hides the value from this user, and an empty field
        // posted back would delete it.
        if (storedObservable(f.key)?.peek() === null && !edited(f)) continue;
        out[f.key] = f.send(f.draft());
      }
      return out;
    },
    dropEdits() {
      for (const f of Object.values(fields) as Field<unknown>[]) f.draft(f.current.peek());
      // An empty name, login and password are offered again.
      const s = self.remoteGatewayState.peek();
      if (s) {
        prefill(s);
        showGatewayName(s, true);
      }
    },
    onMessage(data) {
      const d = data !== null && typeof data === "object" ? (data as Record<string, unknown>) : null;
      if (!d || d["type"] !== "remoteGateway") return false;
      self.remoteGatewayPushed(d["remoteGateway"]);
      return true;
    },
    // What an earlier visit ended with -- steps, Test result, messages, an
    // unanswered question -- is not shown again. A running operation is.
    dialogOpened() {
      const op = self.remoteGatewayState.peek()?.op;
      if (op && op.status === "done") oldOp(op.id);
      if (!self.remoteTestBusy.peek()) {
        resetTest();
        self.remoteEnableCheck(false);
      }
      self.remoteTestConfirm(false);
      self.remoteUnlockPlan(null);
      self.remoteRenaming(false);
      self.remoteGatewayError("");
      if (!self.remoteSubdomainBusy.peek()) self.remoteSubdomainNote("");
    },
    dialogClosed() {
      for (const shown of [self.remoteShowToken, self.remoteShowPassword, self.remoteShowAppUrl, self.remoteQrWithLogin]) shown(false);
      const op = self.remoteGatewayState.peek()?.op;
      if (op && op.status === "failed") oldOp(op.id);
    },
  };
}

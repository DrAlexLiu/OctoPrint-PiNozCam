// The page of login.ts: one answer with its style and its script, which may
// ask nobody but this gateway. It is never shown in a frame and shares no
// window with another page (an OctoPrint plugin's script is on this origin
// too). Its texts: docs/remote-access.md says the same at more length.
import { b64url } from "./records.ts";

export interface PageData {
  printer: string;
  // The path of the printer (platform.ts).
  base: string;
  challenge: string;
  again: boolean;
}

const STYLE = `
:root{color-scheme:light dark;--page:#f2f4f7;--card:#fff;--text:#1b1f24;--soft:#59636e;--line:#c9d0d8;--main:#0b5fc4;--on:#fff;--bad:#b3261e}
@media(prefers-color-scheme:dark){:root{--page:#111418;--card:#1c2127;--text:#e8ecf1;--soft:#a3adb8;--line:#3b444e;--main:#7db4ff;--on:#0b1a2d;--bad:#ffa59d}}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;min-height:100vh;display:flex;align-items:flex-start;justify-content:center;padding:max(24px,9vh) 16px 24px;background:var(--page);color:var(--text);font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{width:100%;max-width:26rem;padding:24px;border:1px solid var(--line);border-radius:14px;background:var(--card)}
h1{margin:0 0 4px;font-size:1.5rem;line-height:1.25;overflow-wrap:anywhere}
p{margin:0 0 16px}
.soft{color:var(--soft);font-size:.9rem}
button{width:100%;min-height:48px;padding:10px 16px;border:1px solid var(--main);border-radius:10px;background:var(--main);color:var(--on);font:inherit;font-weight:600;cursor:pointer}
button.plain{background:transparent;color:var(--main)}
button:disabled{opacity:.55;cursor:default}
button:focus-visible,input:focus-visible{outline:3px solid var(--main);outline-offset:2px}
button+button{margin-top:10px}
button+p,form+p{margin-top:10px}
main>:last-child,main>div>:last-child{margin-bottom:0}
.or{display:flex;align-items:center;gap:12px;margin:20px 0;color:var(--soft)}
.or:before,.or:after{content:"";flex:1;height:1px;background:var(--line)}
label{display:block;margin-bottom:14px;font-weight:600}
input:not([type=checkbox]){display:block;width:100%;min-height:46px;margin-top:4px;padding:9px 12px;border:1px solid var(--line);border-radius:10px;background:var(--page);color:var(--text);font:inherit;font-weight:400}
label.show{display:flex;align-items:center;gap:8px;font-weight:400}
.show input{width:18px;height:18px;margin:0}
#say{margin:0 0 16px;padding:10px 12px;border:1px solid var(--bad);border-radius:10px;color:var(--bad)}
#say.good{border-color:var(--line);color:var(--text)}
`;

// `target`: the asked address opens after the login, and then counts as the user's own.
// A foreign link can ask for one that does something: plugins of OctoPrint take commands
// as an address. So nothing below api/ or plugin/ opens, but the question of an app for
// its key (plugin/appkeys/) does. Else the home page opens.
const SCRIPT = `(() => {
const $ = (id) => document.getElementById(id);
const base = DATA.base, here = base + "__pinozcam_login", path = location.pathname;
const plain = (s) => { try { return decodeURIComponent(s); } catch { return "api/"; } };
const safe = !/^\\/*(api|plugin\\/(?!appkeys\\/)[^/]*)\\//.test(plain(path.slice(base.length)));
const target = safe && !path.startsWith(here) ? path + location.search + location.hash : base;
// The step over "here" makes it a new request also when only "#..." differs.
const open = () => { history.replaceState(null, "", here); location.replace(location.origin + target); };
// An address with the login in it ("Address for apps"): the browser does not
// send that part to a page like this one, but the page can read it.
const own = new URL(document.URL);
if (DATA.again && !own.username) open();

const text = (buffer) => btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\\+/g, "-").replace(/\\//g, "_").replace(/=+$/, "");
const bytes = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0));
const challengeBytes = (s) => new TextEncoder().encode(s);
const able = !!(window.PublicKeyCredential && navigator.credentials && window.AuthenticatorAttestationResponse
  && AuthenticatorAttestationResponse.prototype.getPublicKey);
let challenge = DATA.challenge, since = Date.now(), added = null;

// Safari and Chrome delete a passkey that the gateway does not know any more.
const forgets = able && !!PublicKeyCredential.signalUnknownCredential;
const WORDS = {
  wrong: "The login name or the password is wrong.",
  unknown: "This passkey does not open " + DATA.printer + " any more. Log in with the password. Then add a new passkey."
    + (forgets ? "" : ' Delete the old passkey "' + DATA.printer + '" for ' + location.hostname + " in the Passwords app or in the password manager of Chrome."),
  user: "This passkey is not for " + DATA.printer + ". Use another passkey, or log in with the password.",
  outdated: "The gateway changes to the new login. Try again in one minute.",
  expired: "That took too long. Try again.",
  full: DATA.printer + " has 10 passkeys, and that is the maximum. To remove all of them, save a new password in Remote Control.",
  unavailable: "The gateway cannot work now. Perhaps the daily limit of Cloudflare is used up. Try again later.",
  network: "No connection to the gateway. Try again.",
};
function say(words, good) {
  $("say").textContent = words || "";
  $("say").hidden = !words;
  $("say").className = good ? "good" : "";
}
async function ask(action, body) {
  let res, answer = {};
  try {
    res = await fetch(location.origin + here + "/" + action, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch { throw { error: "network" }; }
  try { answer = await res.json(); } catch { /* no words of ours */ }
  if (!res.ok) throw answer.error ? answer : { error: "unavailable" };
  return answer;
}
// One thing at a time; what goes wrong is said in words.
async function run(step, failed) {
  const buttons = document.querySelectorAll("button");
  say("");
  buttons.forEach((b) => { b.disabled = true; });
  try { await step(); } catch (e) {
    say(e.error === "wait" ? "Too many wrong passwords. Try again in " + e.time + "." + (able ? " A passkey works at once." : "")
      : WORDS[e.error] || failed(e));
  }
  buttons.forEach((b) => { b.disabled = false; });
}

$("use").onclick = () => run(async () => {
  if (Date.now() - since > 240000) challenge = (await ask("challenge", {})).challenge;
  const c = await navigator.credentials.get({ publicKey: {
    challenge: challengeBytes(challenge), rpId: location.hostname, userVerification: "required", timeout: 120000 } });
  const r = c.response;
  // One answer for each challenge: the next try gets a new one.
  since = 0;
  try {
    await ask("passkey", { id: c.id, clientData: text(r.clientDataJSON), authData: text(r.authenticatorData),
      signature: text(r.signature), user: r.userHandle ? text(r.userHandle) : "" });
  } catch (e) {
    // Only this reason: after any other one the passkey can still be good.
    if (e.error === "unknown" && forgets) {
      await PublicKeyCredential.signalUnknownCredential({ rpId: location.hostname, credentialId: c.id }).catch(() => {});
    }
    throw e;
  }
  open();
}, (e) => e.name === "NotAllowedError"
  ? "No passkey was used. If this device has no passkey for " + DATA.printer + ", log in with the password. Then you can add one."
  : "The passkey did not work. Try again, or log in with the password.");

$("form").onsubmit = (event) => {
  event.preventDefault();
  run(async () => {
    added = await ask("password", { login: $("login").value.trim(), password: $("password").value });
    $("password").value = "";
    if (!able) return open();
    document.querySelector("h1").textContent = "You are logged in to " + DATA.printer;
    $("first").hidden = true;
    $("second").hidden = false;
    const names = added.passkeys.map((p) => p.name);
    $("list").hidden = !names.length;
    $("names").textContent = names.join(", ");
    $("add").focus();
  }, () => "The login did not work. Try again.");
};
$("show").onchange = () => { $("password").type = $("show").checked ? "text" : "password"; };

function deviceName() {
  const ua = navigator.userAgent;
  const kind = /iPhone/.test(ua) ? "iPhone" : /iPad/.test(ua) || /Mac/.test(ua) && navigator.maxTouchPoints > 1 ? "iPad" : /Android/.test(ua) ? "Android"
    : /Mac/.test(ua) ? "Mac" : /Windows/.test(ua) ? "Windows" : /Linux/.test(ua) ? "Linux" : "Browser";
  return kind + " " + new Date().toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}
$("add").onclick = () => run(async () => {
  const c = await navigator.credentials.create({ publicKey: {
    challenge: challengeBytes(added.challenge), rp: { id: location.hostname, name: "PiNozCam" },
    user: { id: bytes(added.user), name: DATA.printer, displayName: DATA.printer },
    pubKeyCredParams: [{ type: "public-key", alg: -7 }, { type: "public-key", alg: -257 }],
    authenticatorSelection: { residentKey: "required", requireResidentKey: true, userVerification: "required" },
    excludeCredentials: added.passkeys.map((p) => ({ type: "public-key", id: bytes(p.id) })),
    attestation: "none", timeout: 120000 } });
  const r = c.response, key = r.getPublicKey();
  if (!key) throw { error: "key" };
  try {
    await ask("add", { name: deviceName(), clientData: text(r.clientDataJSON), authData: text(r.getAuthenticatorData()), key: text(key),
      alg: r.getPublicKeyAlgorithm() });
  } catch (e) {
    throw e.error === "expired" ? { late: true } : e;
  }
  say("The passkey is saved. OctoPrint opens.", true);
  setTimeout(open, 900);
}, (e) => e.late ? "That took too long. Open this page again and log in with the password."
  : e.name === "InvalidStateError" ? "This device has a passkey for " + DATA.printer + " already. Press Continue."
  : "No passkey was added. Try again, or press Continue.");
$("go").onclick = open;

if (!able) $("passkey").hidden = true;
if (own.username) {
  $("login").value = decodeURIComponent(own.username);
  $("password").value = decodeURIComponent(own.password);
  $("form").requestSubmit();
}
})();`;

const body = (printer: string): string => `<main>
<h1>Log in to ${printer}</h1>
<p class="soft">This is the login of the gateway. After it, OctoPrint asks for its own login.</p>
<p id="say" role="alert" hidden></p>
<div id="first">
<div id="passkey">
<button id="use" type="button">Use a passkey</button>
<p class="soft">A passkey is Face ID, Touch ID or the lock of this device. If you have no passkey, log in with the password. Then you can add one.</p>
<div class="or">or</div>
</div>
<form id="form">
<label>Login name<input id="login" name="username" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" maxlength="64" required></label>
<label>Password<input id="password" name="password" type="password" autocomplete="current-password" autocapitalize="none" autocorrect="off" spellcheck="false" maxlength="128" required></label>
<label class="show"><input id="show" type="checkbox">Show the password</label>
<button class="plain">Log in</button>
</form>
<p class="soft">Both are in OctoPrint at home: <strong>Settings → PiNozCam → Remote Control</strong>.</p>
</div>
<div id="second" hidden>
<p>Do you want to add a passkey? The next login on this device then needs no password. Face ID, Touch ID or the lock of the device is enough.</p>
<button id="add" type="button">Add a passkey</button>
<button id="go" type="button" class="plain">Continue</button>
<p id="list" class="soft" hidden>Passkeys of this printer: <span id="names"></span>. To remove all of them, save a new password in <strong>Remote Control</strong>.</p>
</div>
<noscript><p>This page needs JavaScript. Switch it on and open the page again.</p></noscript>
</main>`;

export function page(data: PageData): Response {
  const nonce = b64url(crypto.getRandomValues(new Uint8Array(16)));
  // The printer's name and the challenge are letters, digits, "-", "_" and
  // "." only (names.ts, passkey.ts), so nothing here needs escaping.
  const html = `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Log in to ${data.printer}</title>`
    + `<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex"><link rel="icon" href="data:,">`
    + `<style nonce="${nonce}">${STYLE}</style></head><body>${body(data.printer)}`
    + `<script nonce="${nonce}">const DATA=${JSON.stringify(data)};${SCRIPT}</script></body></html>`;
  return new Response(html, {
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
      "Content-Security-Policy": `default-src 'none'; script-src 'nonce-${nonce}'; style-src 'nonce-${nonce}'; connect-src 'self'; `
        + "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
      "Cross-Origin-Opener-Policy": "same-origin",
      "Referrer-Policy": "same-origin",
      "X-Content-Type-Options": "nosniff",
      "X-Frame-Options": "DENY",
    },
  });
}

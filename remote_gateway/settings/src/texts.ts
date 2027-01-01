// Words the Remote Access settings show for the backend's machine-readable
// states. English, like the rest of the page.
import type { ConnectionState, GatewayError, OpKind, OpStep, TestState } from "./api.ts";
import type { PrinterNameProblem } from "../../shared/names.ts";

// While Cloudflare makes the certificate for a new subdomain.
export const PREPARING = "Cloudflare is preparing your new address. This usually takes 1 to 2 minutes.";
export const LATE = "The new address is not ready yet at Cloudflare. PiNozCam tries it again by itself.";
const NOT_READY = "The new address is not ready yet at Cloudflare. Press Test again in a few minutes.";

export const STEP_LABELS: Readonly<Record<OpStep, string>> = {
  checking_account: "Checking account",
  checking_subdomain: "Checking subdomain",
  clearing: "Removing what an earlier Lock left",
  deploying: "Adding the gateway",
  connecting_existing: "Using the gateway that is there",
  upgrading: "Updating the gateway",
  verifying: "Checking the gateway",
  claiming: "Reserving the printer name",
  writing_credentials: "Saving the login on the gateway",
  waiting_for_version: "Waiting for the gateway to use it",
  starting_board: "Connecting this board",
  settling: "Waiting for all Cloudflare servers (10 to 60 s)",
  freezing: "Preparing the removal",
  removing_printer: "Removing this printer",
  removing_worker: "Removing the gateway",
  done: "Done",
};

export const OP_TITLES: Readonly<Record<OpKind, string>> = {
  lock: "Lock",
  unlock: "Unlock",
  register: "Saving this printer",
  subdomain: "Checking the subdomain",
  upgrade: "Updating the gateway",
};

// An error class in words, for an error without a sentence of the backend.
// Only subdomain_required is added to it: the buttons are this page's.
export const ERROR_HINTS: Readonly<Record<string, string>> = {
  invalid_token: "Cloudflare does not accept the token. Enter it again, or create a new one.",
  token_inactive: "The token is expired or disabled. Create a new one at Cloudflare.",
  no_account: "The token reaches no Cloudflare account.",
  multiple_accounts: "The token reaches more than one account. Limit it to one account.",
  wrong_account: "The gateway belongs to a different Cloudflare account. Use a token of that account.",
  insufficient_permission: "The token needs the permission Developer \u2192 Workers \u2192 Admin on this account.",
  subdomain_required: "Set the subdomain first: press Update \u2197. Then press Lock again, or Refresh if the gateway is locked.",
  network: "The board could not reach Cloudflare. Check its internet connection and try again.",
  address_not_ready: "The new address is not ready yet at Cloudflare. Press the button again in a few minutes.",
  gateway_unreachable: "This board cannot reach its gateway, but its internet connection works. Try again in a few minutes.",
  rate_limited: "Cloudflare gets too many requests at the moment.",
  foreign_worker: "A Worker with this name already exists in the account, and it is not a PiNozCam gateway. PiNozCam changed nothing. Choose another printer name.",
  legacy_worker: "The account has an old PiNozCam gateway for one printer under this name. PiNozCam changed nothing. Choose another printer name.",
  account_full: "Your Cloudflare account has no room for one more gateway. Its free plan allows 100 Workers. PiNozCam added nothing.",
  name_used: "Another printer in this Cloudflare account has this name. PiNozCam changed nothing. Choose another printer name.",
  gateway_newer: "The gateway in the account is newer than this PiNozCam. Update PiNozCam first.",
  name_invalid: "Choose another printer name.",
  name_taken: "Another board has this printer name on the gateway. If you removed this printer a moment ago, wait 10 minutes and try again. If not, choose another printer name.",
  frozen: "Another board removes the gateway at the moment. Try again later.",
  propagation_timeout: "Cloudflare did not show the change in time. Press the button again to continue.",
  not_alone: "Another board uses this gateway, too, so PiNozCam did not remove it.",
  removal_unconfirmed: "Removal not confirmed. This page shows nothing as removed. Press Unlock again.",
  busy: "Another remote access operation still runs. Wait until it ends.",
  cloudflare_error: "Cloudflare refused the request.",
};

export function errorText(e: GatewayError | null): string {
  if (!e) return "";
  const parts: string[] = [];
  if (e.message) parts.push(e.message);
  const hint = ERROR_HINTS[e.cls];
  if (hint && (!e.message || e.cls === "subdomain_required")) parts.push(hint);
  if (e.cls === "rate_limited" && e.retryAfter !== null) {
    parts.push(`Try again in ${Math.max(1, Math.ceil(e.retryAfter))} s.`);
  }
  return parts.join(" ") || `Failed (${e.cls}).`;
}

export const CONNECTION_LABELS: Readonly<Record<ConnectionState, string>> = {
  online: "Online",
  connecting: "Connecting",
  off: "Configured; remote access is off",
  offline: "Offline: this board is not connected to the gateway",
  identity_mismatch: "The gateway does not know this printer. Press Unlock, and then Lock",
  incompatible_gateway: "The gateway's version does not match this PiNozCam",
  conflict: "Another board uses this printer's connection",
  auth_failed: "The gateway refused this board's key. Press New password, and then Save",
  not_found: "The gateway was removed or does not know this printer. Press Unlock \u2192 Remove this printer only, and then Lock",
  duplicate: "Stopped: another board connected with this printer's identity",
  not_registered: "Not saved on the gateway yet",
  unknown: "",
};

export const TEST_LABELS: Readonly<Record<TestState, string>> = {
  online: "Online: the address works.",
  off: "Configured; remote access is off. To turn it on, select Enable Remote Access.",
  offline: "Offline: this board is not connected to the gateway.",
  unreachable: "The gateway reaches this board, but OctoPrint does not answer.",
  conflict: "Another board uses this printer's connection.",
  auth_failed: "The gateway refused the saved login.",
  waiting: "Too many wrong passwords came from this network, so nobody can log in from here for some time. To end the wait, save a new password.",
  unavailable: "The gateway cannot work now. Cloudflare's free limit for today is probably used up. It starts again at midnight UTC.",
  not_registered: "This printer is not saved on the gateway yet.",
  not_found: "The gateway was removed or does not know this printer. If you saved the printer just now, test again in one minute. If not, press Unlock \u2192 Remove this printer only, and then Lock.",
  network: "This board could not reach the gateway. Check its internet connection and try again.",
  preparing: NOT_READY,
  unreached: "This board cannot reach its gateway, but its internet connection works. Try again in a few minutes.",
  unknown: "Unexpected answer.",
};

export const CHECK_LABELS: Readonly<Record<string, string>> = {
  anonymous_refused: "Refuses a visitor without the login",
  credentials_accepted: "Accepts the saved login",
  board_identity: "The address belongs to this board",
  octoprint: "OctoPrint answers",
};

export const PRINTER_NAME_PROBLEMS: Readonly<Record<PrinterNameProblem | "name_locked", string>> = {
  empty: "Enter a printer name.",
  bad_char: "The printer name can have only lowercase letters, digits and dashes.",
  too_long: "The printer name can have at most 63 characters.",
  edge_hyphen: "The printer name cannot start or end with a dash.",
  name_locked: "To change the name of this printer, press Unlock. Then enter the new name and press Lock.",
};

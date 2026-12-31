// Printer names: the first part of the printer's address, which is the name of
// its gateway (https://<printer>.<subdomain>.workers.dev/). On a shared gateway,
// the first path segment (https://<worker>.<subdomain>.workers.dev/<printer>/).
// The same rules count for both, and are in
// octoprint_pinozcam/gateway/names.py: change both together.

export const PRINTER_NAME_MAX = 63;

// Paths a printer may not take: OctoPrint's own top-level paths (a client
// that drops the printer prefix must hit a 404, never a printer), and words
// kept for the gateway itself.
export const RESERVED_PRINTER_NAMES: readonly string[] = Object.freeze([
  "admin", "api", "board", "downloads", "gateway", "login", "logout", "plugin", "plugins",
  "r", "sockjs", "static", "webcam", "www",
]);

// First path segments of OctoPrint's own Flask routes (OctoPrint 2.0.3
// views.py, the /api blueprint, /plugin/<id> blueprints, Flask's /static),
// plus its Tornado-served top-level files. OctoPrint strips X-Script-Name
// from PATH_INFO by a plain string match (ReverseProxiedEnvironment:
// path_info.startswith(prefix)), so a printer "/ap" would turn /api/version
// into "i/version" and 404. A name that is a string prefix of one of these
// words is therefore refused ("route_prefix").
export const OCTOPRINT_ROUTE_WORDS: readonly string[] = Object.freeze([
  "api", "cached.gif", "i18n", "intermediary.gif", "login", "logout", "online.gif", "online.txt",
  "plugin", "plugin_assets", "proxy-check", "proxy-test", "proxy_check", "proxy_test",
  "recovery", "rescue", "reverse-proxy-check", "reverse-proxy-test", "reverse_proxy_check",
  "reverse_proxy_test", "robots.txt", "static",
]);

export type PrinterNameProblem = "empty" | "bad_char" | "too_long" | "edge_hyphen" | "reserved" | "route_prefix";

const ASCII_SPACE = /^[ \t\n\r\f\v]+|[ \t\n\r\f\v]+$/g;

// What the user typed, as it will be used: ASCII whitespace trimmed, ASCII
// letters lowercased. Nothing else is changed; anything else that is not
// allowed is reported by printerNameProblem, not silently rewritten.
export function normalizePrinterName(raw: string): string {
  return raw.replace(ASCII_SPACE, "").replace(/[A-Z]/g, (c) => c.toLowerCase());
}

// Why a normalized name cannot be used, or null if it can. Checked in this
// order: empty, bad_char, too_long, edge_hyphen, reserved, route_prefix.
export function printerNameProblem(name: string): PrinterNameProblem | null {
  if (name === "") return "empty";
  if (!/^[a-z0-9-]+$/.test(name)) return "bad_char";
  if (name.length > PRINTER_NAME_MAX) return "too_long";
  if (name.startsWith("-") || name.endsWith("-")) return "edge_hyphen";
  if (RESERVED_PRINTER_NAMES.includes(name)) return "reserved";
  if (OCTOPRINT_ROUTE_WORDS.some((word) => word.startsWith(name))) return "route_prefix";
  return null;
}

export function isPrinterName(name: string): boolean {
  return printerNameProblem(name) === null;
}

// A readable default from the host name: its first label, lowercased, runs of
// other characters turned into one hyphen; "printer" if nothing usable is left.
export function suggestPrinterName(hostname: string): string {
  const label = normalizePrinterName(hostname).split(".")[0] ?? "";
  let name = label.replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  name = name.slice(0, PRINTER_NAME_MAX).replace(/-+$/, "");
  return isPrinterName(name) ? name : "printer";
}

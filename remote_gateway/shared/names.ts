// Printer names: the first part of the printer's address, which is the name of
// its gateway (https://<printer>.<subdomain>.workers.dev/). The same rules are in
// octoprint_pinozcam/gateway/names.py: change both together.

export const PRINTER_NAME_MAX = 63;

export type PrinterNameProblem = "empty" | "bad_char" | "too_long" | "edge_hyphen";

const ASCII_SPACE = /^[ \t\n\r\f\v]+|[ \t\n\r\f\v]+$/g;

// What the user typed, as it will be used: ASCII whitespace trimmed, ASCII
// letters lowercased. Nothing else is changed; anything else that is not
// allowed is reported by printerNameProblem, not silently rewritten.
export function normalizePrinterName(raw: string): string {
  return raw.replace(ASCII_SPACE, "").replace(/[A-Z]/g, (c) => c.toLowerCase());
}

// Why a normalized name cannot be used, or null if it can. Checked in this
// order: empty, bad_char, too_long, edge_hyphen.
export function printerNameProblem(name: string): PrinterNameProblem | null {
  if (name === "") return "empty";
  if (!/^[a-z0-9-]+$/.test(name)) return "bad_char";
  if (name.length > PRINTER_NAME_MAX) return "too_long";
  if (name.startsWith("-") || name.endsWith("-")) return "edge_hyphen";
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

// The name of a gateway, the first part of the host name. The same rule is in
// octoprint_pinozcam/gateway/names.py: change both together. Here and not in
// shared/: the Worker does not use it.
import { printerNameProblem } from "../../shared/names.ts";
import type { PrinterNameProblem } from "../../shared/names.ts";

export type GatewayNameProblem = Exclude<PrinterNameProblem, "reserved" | "route_prefix">;

// Why a normalized name cannot be used, or null: the rules of a printer's
// name, but nothing of the gateway's or OctoPrint's own is beside it.
export function gatewayNameProblem(name: string): GatewayNameProblem | null {
  const problem = printerNameProblem(name);
  return problem === "reserved" || problem === "route_prefix" ? null : problem;
}

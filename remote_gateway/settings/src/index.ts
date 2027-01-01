// The Remote Access settings' browser code. "npm run build" bundles it into
// octoprint_pinozcam/static/js/pinozcam_remote.js as the global
// PinozcamRemote. pinozcam.js calls attachRemoteSettings() from its view
// model. The printer-name and address rules are exported too, so that they
// can be checked in the shipped bundle.
export {
  PRINTER_NAME_MAX, isPrinterName, normalizePrinterName, printerNameProblem, suggestPrinterName,
} from "../../shared/names.ts";
export type { PrinterNameProblem } from "../../shared/names.ts";
export { WEBCAM_ALIAS_SEGMENT, appAddress, cameraAlias, gatewayOrigin } from "../../shared/address.ts";
export { attachRemoteSettings, generatePassword, maskAppAddress, opView, suggestLogin, POLL_MS } from "./model.ts";
export type { RemoteHooks, RemoteMembers } from "./model.ts";
export { parseOp, parsePlan, parseState, parseTest, SUBDOMAIN_DASHBOARD, URLS } from "./api.ts";
export type { GatewayState, Op, UnlockPlan, TestResult } from "./api.ts";
export type { Host } from "./host.ts";
export { attachPush } from "./push.ts";

// The addresses a printer's gateway hands out. The same rules are in
// octoprint_pinozcam/gateway/names.py: change both together.

export const WEBCAM_ALIAS_SEGMENT = "__pinozcam_webcam";

// https://<worker>.<subdomain>.workers.dev -- the subdomain is the account's
// workers.dev name without ".workers.dev".
export function gatewayOrigin(worker: string, subdomain: string): string {
  return `https://${worker}.${subdomain}.workers.dev`;
}

// The address people see and enter, without a slash at the end: phone apps add
// their own paths ("/api/..."). On a shared gateway a browser is sent on to
// /<printer>/ by the Worker, with a relative redirect that keeps a login in the
// address. `root`: the printer is alone on its gateway, at the root of the address.
export function printerAddress(origin: string, printer: string, root = false): string {
  return root ? origin : `${origin}/${printer}`;
}

// The address for apps that take credentials in the URL: user and password
// percent-encoded separately (encodeURIComponent), so ":" "@" "/" "%" and
// non-ASCII survive.
export function appAddress(origin: string, printer: string, login: string, password: string, root = false): string {
  const scheme = origin.indexOf("://");
  if (scheme < 0) throw new Error("origin without a scheme");
  const userinfo = `${encodeURIComponent(login)}:${encodeURIComponent(password)}@`;
  return printerAddress(origin.slice(0, scheme + 3) + userinfo + origin.slice(scheme + 3), printer, root);
}

// The full same-origin camera alias the board returns for one configured
// camera URL: the printer's prefix once, no credentials.
export function cameraAlias(origin: string, printer: string, token: string, root = false): string {
  return `${printerAddress(origin, printer, root)}/${WEBCAM_ALIAS_SEGMENT}/${token}`;
}

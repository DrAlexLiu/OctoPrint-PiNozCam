// The addresses a printer's gateway hands out. The same rules are in
// octoprint_pinozcam/gateway/names.py: change both together.

export const WEBCAM_ALIAS_SEGMENT = "__pinozcam_webcam";

// https://<worker>.<subdomain>.workers.dev -- the subdomain is the account's
// workers.dev name without ".workers.dev". People see and enter it without a
// slash at the end: phone apps add their own paths ("/api/...").
export function gatewayOrigin(worker: string, subdomain: string): string {
  return `https://${worker}.${subdomain}.workers.dev`;
}

// The address for apps that take credentials in the URL: user and password
// percent-encoded separately (encodeURIComponent), so ":" "@" "/" "%" and
// non-ASCII survive.
export function appAddress(origin: string, login: string, password: string): string {
  const scheme = origin.indexOf("://");
  if (scheme < 0) throw new Error("origin without a scheme");
  const userinfo = `${encodeURIComponent(login)}:${encodeURIComponent(password)}@`;
  return origin.slice(0, scheme + 3) + userinfo + origin.slice(scheme + 3);
}

// The full same-origin camera alias the board returns for one configured
// camera URL, without credentials.
export function cameraAlias(origin: string, token: string): string {
  return `${origin}/${WEBCAM_ALIAS_SEGMENT}/${token}`;
}

// The gateway's protocol and build. The plugin reads both from the bundle's
// text with ^var GATEWAY_PROTOCOL = (\d+);$ and ^var GATEWAY_BUILD = (\d+);$
// to build the PINOZCAM_GATEWAY marker and to decide upgrades, so each stays a
// plain top-level constant. Raise GATEWAY_BUILD whenever the bundle changes
// behaviour.
export const GATEWAY_PROTOCOL = 2;
export const GATEWAY_BUILD = 11;
// PiNozCam's own version, the same as in setup.py: what the settings page
// shows. The plugin offers its bundle when the deployed one has a lower build,
// or the same build and an older version.
export const GATEWAY_VERSION = "1.1.2rc2";

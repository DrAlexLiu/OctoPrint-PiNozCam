"""Printer names and gateway addresses.

The same rules are in remote_gateway/shared/names.ts and address.ts, so change
both sides together. Pure standard library.
"""

import re
import string
import urllib.parse

# The name of a new gateway, until the user chooses another one.
GATEWAY_NAME = "pz"
PRINTER_NAME_MAX = 63
RESERVED_PRINTER_NAMES = frozenset(
    (
        "admin",
        "api",
        "board",
        "downloads",
        "gateway",
        "login",
        "logout",
        "plugin",
        "plugins",
        "r",
        "sockjs",
        "static",
        "webcam",
        "www",
    )
)
# First path segments of OctoPrint's own Flask routes (OctoPrint 2.0.3
# views.py, the /api blueprint, /plugin/<id> blueprints, Flask's /static),
# plus its Tornado-served top-level files. OctoPrint strips X-Script-Name
# from PATH_INFO by a plain string match (ReverseProxiedEnvironment:
# path_info.startswith(prefix)), so a printer "/ap" would turn /api/version
# into "i/version" and 404. A name that is a string prefix of one of these
# words is therefore refused ("route_prefix").
OCTOPRINT_ROUTE_WORDS = (
    "api",
    "cached.gif",
    "i18n",
    "intermediary.gif",
    "login",
    "logout",
    "online.gif",
    "online.txt",
    "plugin",
    "plugin_assets",
    "proxy-check",
    "proxy-test",
    "proxy_check",
    "proxy_test",
    "recovery",
    "rescue",
    "reverse-proxy-check",
    "reverse-proxy-test",
    "reverse_proxy_check",
    "reverse_proxy_test",
    "robots.txt",
    "static",
)
WEBCAM_ALIAS_SEGMENT = "__pinozcam_webcam"

_ASCII_SPACE = " \t\n\r\f\v"
_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_ALLOWED = re.compile(r"[a-z0-9-]+\Z")
# encodeURIComponent leaves exactly these unescaped (besides letters and digits).
_URI_COMPONENT_SAFE = "-_.!~*'()"


def normalize_printer_name(raw):
    """ASCII whitespace trimmed, ASCII letters lowercased, nothing else changed."""
    return raw.strip(_ASCII_SPACE).translate(_LOWER)


def printer_name_problem(name):
    """Why a normalized name cannot be used ("empty", "bad_char", "too_long",
    "edge_hyphen", "reserved", "route_prefix", checked in that order), or
    None."""
    if name == "":
        return "empty"
    if not _ALLOWED.match(name):
        return "bad_char"
    if len(name) > PRINTER_NAME_MAX:
        return "too_long"
    if name.startswith("-") or name.endswith("-"):
        return "edge_hyphen"
    if name in RESERVED_PRINTER_NAMES:
        return "reserved"
    if any(word.startswith(name) for word in OCTOPRINT_ROUTE_WORDS):
        return "route_prefix"
    return None


def gateway_name_problem(name):
    """The same for the name of a gateway, the first part of the host name:
    nothing of the gateway's or OctoPrint's own is beside it."""
    problem = printer_name_problem(name)
    return None if problem in ("reserved", "route_prefix") else problem


def is_printer_name(name):
    return printer_name_problem(name) is None


def suggest_printer_name(hostname):
    """A readable default from the host name's first label; "printer" if
    nothing usable is left."""
    label = normalize_printer_name(hostname).split(".")[0]
    name = re.sub(r"[^a-z0-9]+", "-", label).strip("-")
    name = name[:PRINTER_NAME_MAX].rstrip("-")
    return name if is_printer_name(name) else "printer"


def gateway_origin(worker, subdomain):
    return "https://%s.%s.workers.dev" % (worker, subdomain)


def gateway_name(stored, origin):
    """The name of the gateway in use, or of the last one, or of a new one.
    1.1.2rc1 to rc3 did not store the name "pinozcam", which was the default:
    there, only the address of the gateway in use says it."""
    return stored or (origin or "").partition("://")[2].partition(".")[0] or GATEWAY_NAME


def printer_address(origin, printer):
    """The address people see and enter, without a slash at the end: phone
    apps add their own paths ("/api/..."). A browser is sent on to
    /<printer>/ by the Worker, with a relative redirect. Chrome and Firefox
    keep a login in the address over it; WebKit drops it. The page calls
    this one "Address for apps"."""
    return "%s/%s" % (origin, printer)


def _uri_component(text):
    return urllib.parse.quote(text, safe=_URI_COMPONENT_SAFE)


def app_address(origin, printer, login, password):
    """The address with user and password percent-encoded separately, as
    encodeURIComponent does. The page calls it "Address for browsers"; only
    OctoApp takes it among the apps."""
    scheme = origin.find("://")
    if scheme < 0:
        raise ValueError("origin without a scheme")
    userinfo = "%s:%s@" % (_uri_component(login), _uri_component(password))
    return origin[: scheme + 3] + userinfo + origin[scheme + 3 :] + "/%s" % printer


def camera_alias(origin, printer, token):
    return "%s/%s/%s/%s" % (origin, printer, WEBCAM_ALIAS_SEGMENT, token)

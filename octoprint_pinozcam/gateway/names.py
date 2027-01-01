"""Printer names and gateway addresses.

The same rules are in remote_gateway/shared/names.ts and address.ts, so change
both sides together. Pure standard library.
"""

import re
import string
import urllib.parse

PRINTER_NAME_MAX = 63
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
    "edge_hyphen", checked in that order), or None."""
    if name == "":
        return "empty"
    if not _ALLOWED.match(name):
        return "bad_char"
    if len(name) > PRINTER_NAME_MAX:
        return "too_long"
    if name.startswith("-") or name.endswith("-"):
        return "edge_hyphen"
    return None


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
    """The address people see and enter, without a slash at the end: phone
    apps add their own paths ("/api/..."). The page calls it "Address for
    apps"."""
    return "https://%s.%s.workers.dev" % (worker, subdomain)


def gateway_name(stored, origin):
    """The name of the gateway in use, or "": the stored one, or the first part
    of its address."""
    return stored or (origin or "").partition("://")[2].partition(".")[0]


def _uri_component(text):
    return urllib.parse.quote(text, safe=_URI_COMPONENT_SAFE)


def app_address(origin, login, password):
    """The address with user and password percent-encoded separately, as
    encodeURIComponent does. The page calls it "Address for browsers"; only
    OctoApp takes it among the apps."""
    scheme = origin.find("://")
    if scheme < 0:
        raise ValueError("origin without a scheme")
    userinfo = "%s:%s@" % (_uri_component(login), _uri_component(password))
    return origin[: scheme + 3] + userinfo + origin[scheme + 3 :]


def camera_alias(origin, token):
    return "%s/%s/%s" % (origin, WEBCAM_ALIAS_SEGMENT, token)

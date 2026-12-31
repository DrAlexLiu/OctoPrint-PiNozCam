"""Installation records: what one printer's installation stores in the shared
Worker.

One secret_text binding per installation, named PZI_<install id>, holding a
compact JSON record. The plugin builds and writes records; the Worker
(remote_gateway/worker/src/records.ts) parses them and checks Basic
credentials and gate cookies with them, so change both sides together. Pure
standard library.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets

try:
    from . import names as _names
except ImportError:  # loaded by its path, without the package
    import importlib.util as _ilu
    import os as _os

    _spec = _ilu.spec_from_file_location(
        "pz_gateway_names", _os.path.join(_os.path.dirname(__file__), "names.py")
    )
    _names = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_names)

RECORD_VERSION = 1
PLATFORM = "octoprint"  # the program at the root of a printer's own gateway
BINDING_PREFIX = "PZI_"
MAX_CRED_VERSION = 2**31 - 1
LOGIN_MAX = 32
PASSWORD_MIN, PASSWORD_MAX = 6, 64
_LOGIN = re.compile(r"[A-Za-z0-9]+\Z")
_ALNUM = re.compile(r"[A-Za-z0-9]+\Z")
_BINDING = re.compile(r"PZI_([0-9a-f]{32})\Z")
_B64URL = {16: re.compile(r"[A-Za-z0-9_-]{22}\Z"), 32: re.compile(r"[A-Za-z0-9_-]{43}\Z")}


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_install_id():
    return secrets.token_hex(16)


def binding_name(install_id):
    return BINDING_PREFIX + install_id


def new_board_key():
    """43 URL-safe characters (32 random bytes)."""
    return b64url(secrets.token_bytes(32))


def new_cookie_key():
    """43 URL-safe characters (32 random bytes): one for each login."""
    return b64url(secrets.token_bytes(32))


def hash_password(salt, password):
    """base64url(HMAC-SHA256(key = the salt's 16 bytes, message = the
    password in UTF-8)), no padding."""
    return b64url(hmac.new(b64url_decode(salt), password.encode("utf-8"), hashlib.sha256).digest())


def login_problem(login):
    """Why a login name cannot go into a record ("empty", "too_long",
    "bad_char"), or None: 1 to 32 ASCII letters and digits, because apps
    mangle punctuation in the user part of a URL. The settings page has the
    same rule."""
    if not isinstance(login, str) or login == "":
        return "empty"
    if len(login) > LOGIN_MAX:
        return "too_long"
    if not _LOGIN.match(login):
        return "bad_char"
    return None


def password_problem(password):
    """Why a gateway password cannot be used ("empty", "bad_length",
    "bad_char"), or None: 6 to 64 ASCII letters and digits (the gateway makes
    an address wait after 5 wrong ones, so a short one cannot be tried out).
    Checked by the plugin and the page; the Worker only sees its hash."""
    if not isinstance(password, str) or password == "":
        return "empty"
    if not _ALNUM.match(password):
        return "bad_char"
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        return "bad_length"
    return None


def _at(record, root):
    """The record of a printer that is alone on its gateway, at the root of the
    address (worker/src/platform.ts), says so, and which program is there. Any
    other one has no word about it."""
    return dict(record, root=True, platform=PLATFORM) if root else record


def locked_record(install_id, board_key, root=False):
    """The record Lock writes: counts as an installation, routes nothing."""
    record = {
        "v": RECORD_VERSION,
        "install": install_id,
        "state": "locked",
        "printer": "",
        "boardKey": board_key,
        "login": "",
        "passSalt": "",
        "passHash": "",
        "credVersion": 0,
        "cookieKey": "",
    }
    return _at(record, root)


def active_record(
    install_id,
    board_key,
    printer,
    login,
    password,
    cred_version,
    salt=None,
    cookie_key=None,
    key_version=0,
    root=False,
):
    """The record a saved printer has. A new salt and cookie key each time
    unless given. `key_version`: the credVersion that brought this board key,
    by which the gateway tells a link with an old key; 0 for the key from Lock."""
    salt = salt or b64url(secrets.token_bytes(16))
    record = {
        "v": RECORD_VERSION,
        "install": install_id,
        "state": "active",
        "printer": printer,
        "boardKey": board_key,
        "login": login,
        "passSalt": salt,
        "passHash": hash_password(salt, password),
        "credVersion": cred_version,
        "cookieKey": cookie_key or new_cookie_key(),
    }
    if key_version:
        record["keyVersion"] = key_version
    return _at(record, root)


def serialize(record):
    """The exact secret text: compact JSON, keys sorted."""
    return json.dumps(record, separators=(",", ":"), sort_keys=True, ensure_ascii=True)


def record_problem(name, record):
    """Why `record` (parsed JSON) under binding `name` is not a valid
    record, or None. Unknown extra keys are allowed and ignored."""
    m = _BINDING.match(name or "")
    if not m:
        return "binding_name"
    if not isinstance(record, dict):
        return "not_object"
    if record.get("v") != RECORD_VERSION or type(record.get("v")) is not int:
        return "version"
    if record.get("install") != m.group(1):
        return "install_mismatch"
    key = record.get("boardKey")
    if not isinstance(key, str) or not _B64URL[32].match(key):
        return "board_key"
    if "root" in record and (record["root"] is not True or record.get("platform") != PLATFORM):
        return "root"
    cred = record.get("credVersion")
    if type(cred) is not int:
        return "cred_version"
    fields = ("printer", "login", "passSalt", "passHash", "cookieKey")
    if any(not isinstance(record.get(f), str) for f in fields):
        return "field_type"
    state = record.get("state")
    if state == "locked":
        if cred != 0 or any(record[f] != "" for f in fields):
            return "locked_not_empty"
        return None
    if state != "active":
        return "state"
    if _names.printer_name_problem(record["printer"]) is not None:
        return "printer"
    if login_problem(record["login"]) is not None:
        return "login"
    if (
        not _B64URL[16].match(record["passSalt"])
        or not _B64URL[32].match(record["passHash"])
        or not _B64URL[32].match(record["cookieKey"])
    ):
        return "credential_format"
    if not 1 <= cred <= MAX_CRED_VERSION:
        return "cred_version"
    key_version = record.get("keyVersion", 0)
    if type(key_version) is not int or not 0 <= key_version <= cred:
        return "key_version"
    return None


def parse_record(name, text):
    """(record, None) or (None, problem) for one binding's secret text."""
    try:
        record = json.loads(text)
    except (ValueError, TypeError):
        return None, "json"
    problem = record_problem(name, record)
    return (None, problem) if problem else (record, None)


def login_id(cookie_key):
    """Which login a record has, as the Worker's probe names it (loginIdOf in
    records.ts): base64url(HMAC-SHA256(key = the cookie key's 32 bytes,
    message = "pzpasskey.login.v1"))."""
    return b64url(
        hmac.new(b64url_decode(cookie_key), b"pzpasskey.login.v1", hashlib.sha256).digest()
    )


def gate_cookie_name(printer):
    return "__Secure-pzgate-" + printer


def gate_cookie_signature(cookie_key, printer, install_id, cred_version, exp):
    """base64url(HMAC-SHA256(key = the cookie key's 32 bytes, message =
    "pzgate.v2.<printer>.<install>.<credVersion>.<exp>"))."""
    msg = "pzgate.v2.%s.%s.%d.%d" % (printer, install_id, cred_version, exp)
    return b64url(
        hmac.new(b64url_decode(cookie_key), msg.encode("ascii"), hashlib.sha256).digest()
    )


def gate_cookie_value(record, exp):
    return "v2.%s.%d.%d.%s" % (
        record["install"],
        record["credVersion"],
        exp,
        gate_cookie_signature(
            record["cookieKey"], record["printer"], record["install"], record["credVersion"], exp
        ),
    )

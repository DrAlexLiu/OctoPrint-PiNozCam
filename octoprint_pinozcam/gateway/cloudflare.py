"""The plugin's Cloudflare management client.

The API calls, the classes of their errors, what kind of Worker an account
holds (absent / ours / legacy / foreign / newer) and the metadata of an
upload. The token only ever goes into the Authorization header of
api.cloudflare.com requests: never into a URL, a log line, an error message
or a request to the Worker.

The HTTP layer is a plain callable, `transport(method, url, headers, body,
timeout) -> (status, headers, body)` (headers with lowercase names, body
bytes), which raises TransportError when no HTTP answer arrived. The
default uses urllib. Pure standard library, no OctoPrint imports.
"""

import http.client
import json
import random
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:
    from . import records as _records
except ImportError:  # loaded by its path, without the package
    import importlib.util as _ilu
    import os as _os

    _spec = _ilu.spec_from_file_location(
        "pz_gateway_records", _os.path.join(_os.path.dirname(__file__), "records.py")
    )
    _records = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_records)

API = "https://api.cloudflare.com/client/v4"
TIMEOUT = 30
MARKER_BINDING = "PINOZCAM_GATEWAY"
MARKER_APP = "pinozcam-gateway"
GATEWAY_BINDING = "GATEWAY"
GATEWAY_CLASS = "Gateway"
COMPAT_DATE = "2026-09-01"
# With this flag the gateway hears that a client left before its answer.
COMPAT_FLAGS = ["enable_request_signal"]
MIGRATION_TAG = "v1"
SUPPORTED_PROTOCOL = 2
LEGACY_SECRETS = ("BOARD_KEY", "APP_PASS")
# Codes that mean "this token is not a token" on calls 1, 2 and 8.
INVALID_TOKEN_CODES = frozenset((1000, 6003, 6111, 9106, 9109))
RATE_LIMIT_CODE = 971
NOT_FOUND_CODE = 10007
# The account has as many Workers, or classes of Durable Objects, as its plan allows.
ACCOUNT_FULL_CODES = frozenset((10037, 10067))
# "The Worker was modified concurrently by another request": two printers
# wrote their records at the same moment and one of them must ask again.
CONFLICT_CODE = 11024
CONFLICT_TRIES = 6
_PROTOCOL_LINE = re.compile(r"^var GATEWAY_PROTOCOL = (\d+);$", re.M)
_BUILD_LINE = re.compile(r"^var GATEWAY_BUILD = (\d+);$", re.M)
_VERSION_LINE = re.compile(r'^var GATEWAY_VERSION = "([0-9A-Za-z.]{1,30})";$', re.M)

# What each class says on the settings page.
MESSAGES = {
    "invalid_token": "Cloudflare did not accept this API token. Check that it was copied whole.",
    "token_inactive": "This API token is not active (expired or disabled). Create a new one.",
    "no_account": "This API token reaches no Cloudflare account.",
    "multiple_accounts": "This API token reaches more than one account; "
    "limit it to the one for PiNozCam.",
    "wrong_account": "This API token belongs to another Cloudflare account "
    "than the one this gateway uses.",
    "insufficient_permission": "The API token lacks a permission: "
    "it needs Developer, Workers, Admin on the account.",
    "subdomain_required": "Subdomain is required: "
    "choose a workers.dev subdomain in Cloudflare, then come back.",
    "network": "Cloudflare could not be reached. "
    "Check this printer's internet connection and try again.",
    "rate_limited": "Cloudflare asked to slow down. Wait a little and try again.",
    "foreign_worker": "A Worker with this name already exists in the account "
    "and is not a PiNozCam gateway; it was left untouched. Choose another printer name.",
    "legacy_worker": "A Worker with this name is an older single-printer PiNozCam gateway; "
    "it was left untouched. Choose another printer name.",
    "name_used": "Another printer in this Cloudflare account has this name. PiNozCam changed "
    "nothing. Choose another printer name. If it was this printer, for example before a new SD "
    "card, you can also delete the Worker with this name at Cloudflare, and press Lock again.",
    "account_full": "Your Cloudflare account has no room for one more gateway. Its free plan "
    "allows 100 Workers. PiNozCam added nothing. Delete a Worker that you do not need at "
    "Cloudflare and press Lock again, or use another Cloudflare account.",
    "gateway_newer": "The gateway in this account was set up by a newer PiNozCam. "
    "Update this plugin first.",
    "name_invalid": "This printer name cannot be used.",
    "name_taken": "Another printer on this gateway already uses this name. "
    "Choose another name, or rename the other printer. If it was an earlier installation of "
    "this printer (a new SD card, for example), choose another name.",
    "frozen": "The gateway is being removed by another printer right now. Try again later.",
    "propagation_timeout": "Cloudflare did not show the change in time. "
    "Try again; nothing is repeated twice.",
    "shared": "Other printers use this gateway, so it was not removed. "
    "Remove only this printer instead.",
    "removal_unconfirmed": "Removal not confirmed: Cloudflare did not confirm the result. "
    "Try Unlock again.",
    "busy": "Another gateway operation is running. Wait for it to finish.",
    "copied_installation": "Another board uses this installation's remote access identity "
    "(a cloned SD card or a restored backup). Say first whose it is, in the Gateway section.",
    "cloudflare_error": "Cloudflare answered with an error. Try again later.",
}

# Call 5 gave something else than the whole list, before anything was written.
LIST_INCOMPLETE = (
    "Cloudflare did not give a complete list of the printers on this gateway, "
    "so PiNozCam changed nothing. Try again later."
)
# The same for call 12.
WORKERS_INCOMPLETE = (
    "Cloudflare did not give a complete list of the Workers in this account, "
    "so PiNozCam changed nothing. Try again later."
)


class GatewayError(Exception):
    """A classified failure: `.cls` is one of MESSAGES' keys. as_dict() is
    the error object an endpoint returns (plus any extra fields such as
    `field` and `problem` for name_invalid)."""

    def __init__(self, cls, message=None, codes=(), retry_after=None, **extra):
        self.cls = cls
        self.message = message or MESSAGES.get(cls, MESSAGES["cloudflare_error"])
        self.codes = [c for c in codes if isinstance(c, int)]
        self.retry_after = retry_after
        self.extra = extra
        Exception.__init__(self, "%s: %s" % (cls, self.message))

    def as_dict(self):
        out = {
            "class": self.cls,
            "message": self.message,
            "codes": list(self.codes),
            "retryAfter": self.retry_after,
        }
        out.update(self.extra)
        return out


class TransportError(Exception):
    """No HTTP answer: DNS, refused, reset, TLS or timeout."""


def urllib_transport(method, url, headers, body, timeout):
    """The real HTTP layer. Never follows redirects (a 3xx is an answer)."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read()
        except Exception:  # noqa: BLE001
            data = b""
        return exc.code, {k.lower(): v for k, v in (exc.headers or {}).items()}, data
    except (
        urllib.error.URLError,
        http.client.HTTPException,  # an answer that ends in the middle
        socket.timeout,
        ssl.SSLError,
        ConnectionError,
        OSError,
    ) as exc:
        raise TransportError(type(exc).__name__) from exc


def bundle_versions(text):
    """(protocol, build, version) from the bundle text."""
    p, b, v = _PROTOCOL_LINE.findall(text), _BUILD_LINE.findall(text), _VERSION_LINE.findall(text)
    if len(p) != 1 or len(b) != 1 or len(v) != 1:
        raise ValueError(
            "the gateway bundle does not declare its protocol, build and version exactly once"
        )
    return int(p[0]), int(b[0]), v[0]


def newer(one, other):
    """Whether the gateway `one` is newer than `other`, both (build,
    version). The build decides, then PiNozCam's version: 1.1.2rc1 < 1.1.2
    < 1.1.10. None or "" (a gateway from before it had a version) is oldest."""

    def key(gateway):
        m = re.match(r"(\d+)\.(\d+)\.(\d+)(?:rc(\d+))?", gateway[1] or "")
        return gateway[0] or 0, [int(x) if x else 10**6 for x in m.groups()] if m else []

    return key(one) > key(other)


def marker_text(protocol, build, version, root=False):
    """The PINOZCAM_GATEWAY plain_text value: compact, sorted keys. `root`: the
    gateway is of one printer only (records.py). Its record says that, too, but
    a secret cannot be read back, and older versions look here."""
    marker = {"app": MARKER_APP, "build": build, "protocol": protocol, "version": version}
    if root:
        marker["root"] = True
    return json.dumps(marker, separators=(",", ":"), sort_keys=True)


def first_deploy_metadata(protocol, build, version, own_binding, own_record_text, root=False):
    """The metadata of a first deployment: the class, the marker, this
    installation's record only, and the first migration."""
    return {
        "main_module": "worker.js",
        "compatibility_date": COMPAT_DATE,
        "compatibility_flags": COMPAT_FLAGS,
        "bindings": [
            {
                "type": "durable_object_namespace",
                "name": GATEWAY_BINDING,
                "class_name": GATEWAY_CLASS,
            },
            {
                "type": "plain_text",
                "name": MARKER_BINDING,
                "text": marker_text(protocol, build, version, root),
            },
            {"type": "secret_text", "name": own_binding, "text": own_record_text},
        ],
        "migrations": {"new_tag": MIGRATION_TAG, "new_sqlite_classes": [GATEWAY_CLASS]},
    }


def upgrade_metadata(protocol, build, version, root=False):
    """The metadata of an upgrade of our own Worker: no secrets listed, so
    every installation's record is kept, and no migration replayed."""
    return {
        "main_module": "worker.js",
        "compatibility_date": COMPAT_DATE,
        "compatibility_flags": COMPAT_FLAGS,
        "bindings": [
            {
                "type": "durable_object_namespace",
                "name": GATEWAY_BINDING,
                "class_name": GATEWAY_CLASS,
            },
            {
                "type": "plain_text",
                "name": MARKER_BINDING,
                "text": marker_text(protocol, build, version, root),
            },
        ],
        "keep_bindings": ["secret_text"],
    }


def multipart(metadata, script, boundary=None):
    """(body, content type) for the script upload: parts `metadata` and
    `worker.js`."""
    boundary = boundary or "----pinozcam" + uuid.uuid4().hex
    parts = [
        ("metadata", None, "application/json", json.dumps(metadata).encode("utf-8")),
        ("worker.js", "worker.js", "application/javascript+module", script),
    ]
    out = []
    for name, filename, ctype, data in parts:
        disp = 'form-data; name="%s"' % name + ('; filename="%s"' % filename if filename else "")
        out.append(
            (
                "--%s\r\nContent-Disposition: %s\r\nContent-Type: %s\r\n\r\n"
                % (boundary, disp, ctype)
            ).encode("ascii")
        )
        out += [data, b"\r\n"]
    out.append(("--%s--\r\n" % boundary).encode("ascii"))
    return b"".join(out), "multipart/form-data; boundary=" + boundary


def install_bindings(names):
    """The install IDs among binding names (`PZI_<32 hex>`), sorted."""
    out = []
    for name in names:
        m = re.match(r"PZI_([0-9a-f]{32})\Z", name or "")
        if m:
            out.append(m.group(1))
    return sorted(set(out))


class WorkerInfo(object):
    """What call 4 says about the Worker of that name.

    kind: "absent", "ours", "legacy", "foreign" or "newer"; protocol,
    build and version from our marker (None otherwise; "" for an older
    gateway, whose marker has no version); installs: install IDs among
    its secret bindings, when listed; root: it is the gateway of one printer
    only (marker_text)."""

    def __init__(self, kind, protocol=None, build=None, installs=(), version=None, root=False):
        self.kind = kind
        self.protocol = protocol
        self.build = build
        self.version = version
        self.installs = list(installs)
        self.root = root

    def __repr__(self):
        return "WorkerInfo(%s, protocol=%r, build=%r)" % (self.kind, self.protocol, self.build)


def classify_worker(result):
    """WorkerInfo from call 4's `result` (the script settings)."""
    bindings = (result or {}).get("bindings") or []
    names = [b.get("name") for b in bindings if isinstance(b, dict)]
    installs = install_bindings(
        n for b, n in zip(bindings, names) if b.get("type") == "secret_text"
    )
    for b in bindings:
        if (
            not isinstance(b, dict)
            or b.get("name") != MARKER_BINDING
            or b.get("type") != "plain_text"
        ):
            continue
        try:
            marker = json.loads(b.get("text") or "")
        except (TypeError, ValueError):
            marker = None
        if isinstance(marker, dict) and marker.get("app") == MARKER_APP:
            protocol, build = marker.get("protocol"), marker.get("build")
            version = marker.get("version") if isinstance(marker.get("version"), str) else ""
            root = marker.get("root") is True
            if type(protocol) is not int or type(build) is not int:
                return WorkerInfo("foreign")
            if protocol > SUPPORTED_PROTOCOL:
                return WorkerInfo("newer", protocol, build, installs, version, root)
            if protocol == SUPPORTED_PROTOCOL:
                return WorkerInfo("ours", protocol, build, installs, version, root)
            return WorkerInfo("foreign", protocol, build)
    secret_names = {
        b.get("name") for b in bindings if isinstance(b, dict) and b.get("type") == "secret_text"
    }
    if secret_names & set(LEGACY_SECRETS):
        return WorkerInfo("legacy")
    return WorkerInfo("foreign")


def _codes(envelope):
    out = []
    for e in (envelope or {}).get("errors") or []:
        if isinstance(e, dict) and isinstance(e.get("code"), int):
            out.append(e["code"])
    return out


def _more_to_read(envelope, count):
    """Whether an answer with a list says that it has more entries than the
    `count` it gave (calls 5 and 12 have one page today)."""
    info = envelope.get("result_info")
    if not isinstance(info, dict):
        return False

    def number(key):
        return int(info[key]) if str(info.get(key)).isdigit() else 0

    after = info.get("cursors")
    return bool(
        max(number("page"), number("total_pages")) > 1
        or max(number("count"), number("total_count")) > count
        or info.get("cursor")
        or (isinstance(after, dict) and after.get("after"))
    )


def _retry_after(headers):
    raw = (headers or {}).get("retry-after")
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return None


class Cloudflare(object):
    """The management API for one token. The calls have numbers, which the
    comments of control.py use too. Each raises GatewayError."""

    def __init__(
        self, token, transport=None, user_agent="pinozcam-plugin/dev", api=API, sleep=time.sleep
    ):
        if not token:
            raise GatewayError("invalid_token", "Paste the Cloudflare API token first.")
        self._token = token
        self._transport = transport or urllib_transport
        self._ua = user_agent
        self._api = api
        self._sleep = sleep

    def __repr__(self):  # never show the token
        return "Cloudflare(<token>)"

    # ------------------------------------------------------------ plumbing
    def _call(self, call, method, path, json_body=None, raw=None, content_type=None, ready=None):
        """(status, envelope, headers) for a call that got an HTTP answer;
        classifies what cannot be a success for every call (network,
        rate limit, token, permission). Call-specific outcomes (404s) are
        left to the caller. `ready()` runs directly before the request goes
        out; what it raises stops the request."""
        headers = {"Authorization": "Bearer " + self._token, "User-Agent": self._ua}
        body = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif raw is not None:
            body = raw
            headers["Content-Type"] = content_type
        if ready is not None:
            ready()
        try:
            status, rheaders, data = self._transport(
                method, self._api + path, headers, body, TIMEOUT
            )
        except TransportError as exc:
            raise GatewayError("network") from exc
        try:
            envelope = json.loads(data.decode("utf-8")) if data else {}
        except (ValueError, UnicodeDecodeError):
            envelope = {}
        if not isinstance(envelope, dict):
            envelope = {}
        codes = _codes(envelope)
        if ACCOUNT_FULL_CODES & set(codes):
            raise GatewayError("account_full", codes=codes)
        if status == 429 or RATE_LIMIT_CODE in codes:
            raise GatewayError("rate_limited", codes=codes, retry_after=_retry_after(rheaders))
        # On call 8 a 400 without such a code can be about the record, not the token.
        refused = {1: (400, 401), 2: (400, 401), 8: (401,)}
        if call in refused and (status in refused[call] or INVALID_TOKEN_CODES & set(codes)):
            raise GatewayError("invalid_token", codes=codes)
        if status == 403:
            raise GatewayError("insufficient_permission", codes=codes)
        return status, envelope, rheaders

    def _record_call(self, call, method, path, json_body=None):
        """_call() for this installation's own record (calls 8 and 9) and
        the route every installation wants on (call 7). Cloudflare refuses
        one of two changes that reach a Worker at once; these undo nothing
        of the other one, so they are simply sent again. An upload or the
        removal of the whole Worker never is: there it matters what the
        other change was."""
        for left in range(CONFLICT_TRIES - 1, -1, -1):
            status, env, rheaders = self._call(call, method, path, json_body)
            if CONFLICT_CODE not in _codes(env) or not left:
                return status, env, rheaders
            # Two printers that collided must not collide again in step.
            self._sleep(0.5 + 1.5 * random.random())

    @staticmethod
    def _ok(status, envelope):
        return 200 <= status < 300 and envelope.get("success") is True

    def _fail(self, status, envelope):
        raise GatewayError("cloudflare_error", codes=_codes(envelope))

    # -------------------------------------------------------------- calls
    def account(self):
        """Call 1: the one account this token reaches (its ID)."""
        status, env, _ = self._call(1, "GET", "/accounts?per_page=50")
        if not self._ok(status, env):
            self._fail(status, env)
        found = [a for a in env.get("result") or [] if isinstance(a, dict) and a.get("id")]
        if not found:
            raise GatewayError("no_account")
        if len(found) > 1:
            raise GatewayError("multiple_accounts")
        return found[0]["id"]

    def verify(self, account):
        """Call 2: the token is active (account tokens, cfat_..., verify per
        account; user tokens per user)."""
        path = (
            "/accounts/%s/tokens/verify" % account
            if self._token.startswith("cfat_")
            else "/user/tokens/verify"
        )
        status, env, _ = self._call(2, "GET", path)
        if not self._ok(status, env):
            self._fail(status, env)
        if (env.get("result") or {}).get("status") != "active":
            raise GatewayError("token_inactive")

    def subdomain(self, account):
        """Call 3: the account's workers.dev label; subdomain_required when
        Cloudflare says there is none."""
        status, env, _ = self._call(3, "GET", "/accounts/%s/workers/subdomain" % account)
        if status == 404 or NOT_FOUND_CODE in _codes(env):
            raise GatewayError("subdomain_required", codes=_codes(env))
        if not self._ok(status, env):
            self._fail(status, env)
        label = (env.get("result") or {}).get("subdomain")
        if not isinstance(label, str) or not label.strip():
            raise GatewayError("subdomain_required")
        return label.strip()

    def worker(self, account, name):
        """Call 4: WorkerInfo for the script `name`."""
        status, env, _ = self._call(
            4,
            "GET",
            "/accounts/%s/workers/scripts/%s/settings"
            % (account, urllib.parse.quote(name, safe="")),
        )
        if status == 404:
            return WorkerInfo("absent")
        if not self._ok(status, env):
            self._fail(status, env)
        return classify_worker(env.get("result"))

    def installs(self, account, name):
        """Call 5: the install IDs that have a record (PZI_* secrets), or
        None when Cloudflare finds no script. A list that is not whole is an
        error: read as a short one, it would hide the other printers from
        Unlock."""
        status, env, _ = self._call(
            5,
            "GET",
            "/accounts/%s/workers/scripts/%s/secrets"
            % (account, urllib.parse.quote(name, safe="")),
        )
        if status == 404:
            return None
        if not self._ok(status, env):
            self._fail(status, env)
        # A script without secrets can have null.
        return install_bindings(s["name"] for s in self._whole(env, "name", LIST_INCOMPLETE))

    @staticmethod
    def _whole(envelope, key, problem):
        """The entries of an answer with a list, each with its own text `key`.
        Fails with `problem` if the list is not whole. null is an empty one."""
        found = envelope.get("result", "")
        found = [] if found is None else found
        if isinstance(found, list):
            names = [s.get(key) if isinstance(s, dict) else None for s in found]
            if (
                all(isinstance(name, str) and name.strip() for name in names)
                and len(set(names)) == len(names)
                and not _more_to_read(envelope, len(found))
            ):
                return found
        raise GatewayError("cloudflare_error", problem)

    def scripts(self, account):
        """Call 12: {script name: the Durable Object migration it is at, or
        None}. Only this list reports it, call 4 does not. A list that is not
        whole is an error: Lock could miss a gateway, or another program that
        has the name."""
        status, env, _ = self._call(12, "GET", "/accounts/%s/workers/scripts" % account)
        if not self._ok(status, env):
            self._fail(status, env)
        return {
            s["id"]: s.get("migration_tag") for s in self._whole(env, "id", WORKERS_INCOMPLETE)
        }

    def migration_tag(self, account, name):
        """The migration of the script `name`, or None."""
        return self.scripts(account).get(name)

    def upload(self, account, name, metadata, script):
        """Call 6: upload the script (first deploy or upgrade)."""
        body, ctype = multipart(metadata, script)
        status, env, _ = self._call(
            6,
            "PUT",
            "/accounts/%s/workers/scripts/%s" % (account, urllib.parse.quote(name, safe="")),
            raw=body,
            content_type=ctype,
        )
        if not self._ok(status, env):
            self._fail(status, env)

    def enable_workers_dev(self, account, name):
        """Call 7: the workers.dev route on, previews off."""
        status, env, _ = self._record_call(
            7,
            "POST",
            "/accounts/%s/workers/scripts/%s/subdomain"
            % (account, urllib.parse.quote(name, safe="")),
            json_body={"enabled": True, "previews_enabled": False},
        )
        if not self._ok(status, env):
            self._fail(status, env)

    def put_record(self, account, name, record):
        """Call 8: write this installation's own record (and nothing else)."""
        status, env, _ = self._record_call(
            8,
            "PUT",
            "/accounts/%s/workers/scripts/%s/secrets"
            % (account, urllib.parse.quote(name, safe="")),
            json_body={
                "name": _records.binding_name(record["install"]),
                "text": _records.serialize(record),
                "type": "secret_text",
            },
        )
        if not self._ok(status, env):
            self._fail(status, env)

    def delete_record(self, account, name, install_id):
        """Call 9: remove this installation's record. False when Cloudflare
        says it (or the script) is already gone."""
        status, env, _ = self._record_call(
            9,
            "DELETE",
            "/accounts/%s/workers/scripts/%s/secrets/%s"
            % (account, urllib.parse.quote(name, safe=""), _records.binding_name(install_id)),
        )
        if status == 404:
            return False
        if not self._ok(status, env):
            self._fail(status, env)
        return True

    def delete_worker(self, account, name, ready=None):
        """Call 10: delete the whole script, never with `force`. False when
        it is already gone. `ready`: see _call()."""
        status, env, _ = self._call(
            10,
            "DELETE",
            "/accounts/%s/workers/scripts/%s" % (account, urllib.parse.quote(name, safe="")),
            ready=ready,
        )
        if status == 404:
            return False
        if not self._ok(status, env):
            self._fail(status, env)
        return True

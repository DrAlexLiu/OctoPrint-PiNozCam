"""Control-plane flows of the gateway: Lock, Subdomain / Update, Save
credentials (register), Test, and Unlock with deletion protection, plus the
state object the settings page shows.

Lock gives the printer a gateway: a Worker with the printer's name in the
user's account. The printer is at the root of its address.

Everything outside this module is injected, so the flows run unchanged
against fakes:
  store      get(key) and update({key: value}) -- the plugin's settings;
             update() is one atomic, persisted change
  transport  the HTTP callable of cloudflare.py, used for api.cloudflare.com
             (with the token) and for the Worker's /__pz/v2 endpoints and
             the Test (with the board key or nothing; never the token)
  board      configure(config or None), stop(), resume(), connection()
             (board_process.BoardProcess)
  switch_off callable(why): remote access off, as the plugin's switch does
  notify     callable({"op": ..., "connection": ...}) on every op step
One flow runs at a time (`busy` otherwise). Flows persist what they create
before the next cloud step (install ID and board key before the first
write, remove_unconfirmed before a removal, PENDING_FILE before new
credentials) and are idempotent when run again with the same install ID.
Tokens and passwords are never logged.
Pure standard library, no OctoPrint imports.
"""

import base64
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time

try:
    from . import cloudflare as cf
    from . import machine, names, records
except ImportError:  # loaded by its path, without the package
    import importlib.util as _ilu

    _here = os.path.dirname(os.path.abspath(__file__))

    def _load(name, file):
        spec = _ilu.spec_from_file_location(name, os.path.join(_here, file))
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    cf = _load("pz_gateway_cloudflare", "cloudflare.py")
    machine = _load("pz_gateway_machine", "machine.py")
    records = cf._records
    names = records._names

GatewayError = cf.GatewayError

POLL_S = 3  # probe interval while waiting for Cloudflare
PROPAGATION_S = 90  # how long a record may take to show
# A new workers.dev subdomain (Controller._new_address).
ADDRESS_S = 300  # so long a flow waits for its certificate
ADDRESS_POLL_S = 5
ADDRESS_LATE_S = (30, 600)  # the pauses of the watch after that time, longer each time
ADDRESS_NOTE_S = 86400  # an older note at a start of the program: its time counts from now
LINK_S = 10  # so long a Test waits for the board after the first answer of an address
ADDRESS_YOUNG_S = 900  # so long a connection can still fail after the first answer
FREEZE_WAIT_S = 20  # in-flight Locks finish or hit the freeze
FREEZE_S = 300  # how long a freeze holds (worker/src/constants.ts)
# So much of it must be left when the Worker is deleted: the time of that call, and some more.
FREEZE_RESERVE_S = 2 * cf.TIMEOUT
FREEZE_TRIES = 3
PLAN_S = 600  # the answer to a question of Unlock counts for so long
PLAN_OLD = (
    "This question is too old, so PiNozCam removed nothing. "
    "Answer the new question, or load this page again."
)
LOCK_AGAIN = (
    "This board was locked again since the question, so PiNozCam removed nothing. "
    "Look at the new question, then answer again."
)
# Calls 4 and 12 disagree about the name for so many looks.
AGREE_TRIES = 4
AGREE_WAIT_S = 3
NOT_AGREED = (
    "Cloudflare gave two different answers about the Worker with this name, so PiNozCam "
    "changed nothing. Try again in a minute."
)
NOT_ANSWERED = (
    "The gateway did not recognise this printer, so PiNozCam cannot remove the gateway "
    'safely. PiNozCam deleted nothing. Press Unlock again, then "Remove this printer only".'
)
TOO_SLOW = (
    "The last check of the gateway took too long, so PiNozCam removed "
    "nothing. Try again later."
)
NOT_LISTED = (
    "The gateway does not list this printer, so PiNozCam cannot remove the gateway from this "
    'board. PiNozCam changed nothing. Press Unlock again, then "Remove this printer only".'
)
# Cloudflare brings a change to its servers one by one: for about half a
# minute after the first request that sees it, others are still answered by
# the version before.
SETTLE_POLL_S = 1
SETTLE_S = 10  # no old answer for this long: the change is everywhere
SETTLE_MAX_S = 60  # then the flow ends anyway; the change itself was confirmed
# How long the gateway may still not know an installation it answered before.
KNOWN_S = 30
RELEASE_S = 6
REQUEST_MIN_S = 2  # with less time left no further request is sent
TEST_TRIES = 4
GATEWAY_STATES = ("unlocked", "locked", "remove_unconfirmed")
CONNECTION_STATES = (
    "online",
    "connecting",
    "off",
    "offline",
    "identity_mismatch",
    "incompatible_gateway",
    "conflict",
    "auth_failed",
    "not_found",
    "duplicate",
    "not_registered",
)
REGISTRATION_FILE = "registration.json"
# The credentials last sent to the cloud, until this board has them as its
# registration. Their version is never used again for others (_sent).
PENDING_FILE = "registration.pending.json"
NOT_SAVED = (
    "This board could not write a file, so PiNozCam changed nothing. "
    "Make sure that the disk has free space, then try again."
)
LOGIN_KEPT = (
    "The gateway has a newer login than this board, for example after a restored backup. "
    "PiNozCam did not replace it. Press New password, then press Save."
)
VERSION_UNKNOWN = (
    "The gateway did not say which login it has, so PiNozCam changed nothing. "
    "Try again in a minute."
)
NOT_STORED = (
    "The gateway has the new login, but this board could not save it. "
    "Make sure that the disk has free space. PiNozCam then tries again by itself."
)
# What says that two registrations are the same (_is_registered).
LOGIN_FIELDS = ("printer", "login", "password", "cookieKey", "credVersion", "boardKey")
# So many changes that this board did not see to their end are remembered.
OPEN_MAX = 5
# How long tend() waits after a try, longer each time.
TEND_MIN_S = 5
TEND_MAX_S = 300
# A gateway that the board could not reach for so long: the subdomain of the account
# can be another one. If it is the same, the next looks are after these pauses.
LOST_S = 120
TENDED_S = 60  # tend() was not called for so long: remote access was off
LOOK_AGAIN_S = (600, 1800, 3600)
# The states of a board that lost nothing, or that does not dial.
NOT_LOST = ("online", "off", "offline", "duplicate", "not_registered")
TOKEN_REFUSED = (
    "invalid_token",
    "token_inactive",
    "insufficient_permission",
    "no_account",
    "multiple_accounts",
    "wrong_account",
)
_INSTALL = re.compile(r"[0-9a-f]{32}\Z")
_COOKIE_KEY = re.compile(r"[A-Za-z0-9_-]{43}\Z")
# Problems that make a Save fail before any cloud call.
FIELD_STATUS = {
    "name_invalid": 400,
    "invalid_token": 400,
    "busy": 409,
    "not_locked": 409,
    "question_old": 409,
    "copied_installation": 409,
}
NOT_LOCKED = "Lock the gateway first."
LOCKED = "The gateway is already locked here; Unlock it first."
# The Worker's own 404 (worker/src/responses.ts); one of Cloudflare says something else.
NOT_FOUND = b"Not found\n"
NOT_KNOWN = "The gateway does not know this printer. Press Unlock, and then Lock."


def http_status(exc):
    """The HTTP status a plugin endpoint answers a refused request with;
    200 for a classified cloud failure (the body says ok: false)."""
    if exc.cls == "name_invalid" and exc.extra.get("problem") == "name_locked":
        return 409
    return FIELD_STATUS.get(exc.cls, 200) if exc.extra.get("request") else 200


def public_error(exc):
    """The error object of a failure as an endpoint returns it."""
    out = exc.as_dict()
    out.pop("request", None)
    return out


def _request_error(cls, message=None, **extra):
    """A refusal before anything ran (validation, busy, not locked)."""
    return GatewayError(cls, message, request=True, **extra)


def steady():
    """Seconds of a clock that nobody sets, and that also counts while the
    computer sleeps, where the system has one."""
    try:
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return time.monotonic()


def newer_login(known, named):
    """The newer of two logins {"credVersion", "loginId"} as the gateway names
    them; `named`, the later answer, may be anything."""
    if (
        not isinstance(named, dict)
        or type(named.get("credVersion")) is not int
        or not isinstance(named.get("loginId"), str)
        or (known and known["credVersion"] > named["credVersion"])
    ):
        return known
    return named


class _Unreached(GatewayError):
    """No connection to the gateway itself. What to tell the user about it
    says Controller._why_unreached()."""

    def __init__(self):
        GatewayError.__init__(self, "network")


class WorkerClient(object):
    """The Worker's management endpoints, authenticated with this
    installation's board key. Never sees the Cloudflare token."""

    def __init__(
        self,
        origin,
        install_id,
        board_key,
        transport,
        user_agent,
        clock=steady,
        others=(),
        address=None,
    ):
        self._clock = clock
        # Until when (`clock`) an answer counts; None: cf.TIMEOUT for each.
        self.until = None
        # The Controller, for a connection that fails while the address is new
        # (address_again); None: it ends the call. The seconds of that wait are
        # not of the time that a call has. `_failed`: when the first one failed.
        self._address = address
        self._failed = None
        self.waited = 0
        # The newest login of this installation that an answer named: a server
        # that lags behind shows an old record, and says this beside it.
        self.newest = None
        # Whether the last answer was the Worker's 404 for a key that it does not have.
        self.refused = False
        self._origin = origin
        self._install = install_id
        # `others`: keys of changes that this board did not see to their end;
        # the gateway takes one of these keys.
        self._keys = [board_key] + [key for key in others if key != board_key]
        self.keys = len(self._keys)  # so many requests a call may take
        self.key = None  # the key of the last request: the one that an answer is for
        self._transport = transport
        self._ua = user_agent

    def __repr__(self):
        return "WorkerClient(%s, <key>)" % self._origin

    def _call(self, method, endpoint, body=None):
        while True:
            began = self._clock()
            try:
                answer = self._each_key(method, endpoint, body)
            except _Unreached:
                self._failed = began if self._failed is None else self._failed
                if self._address is None or not self._address.address_again(
                    self._clock() - self._failed
                ):
                    raise
                lost = self._clock() - began
                self.waited += lost
                if self.until is not None:
                    self.until += lost
                continue
            if self._address is not None and self.answered(answer):
                self._address.address_works()
            return answer

    def answered(self, answer):
        """Whether `answer`, the last one, comes from the Worker. An address
        that is not ready can also give an error of Cloudflare."""
        return self.refused or (answer[0] == 200 and bool(answer[1]))

    def _each_key(self, method, endpoint, body):
        for key in self._keys:
            self.key = key
            status, answer = self._ask(key, method, "/__pz/v2/" + endpoint, body)
            if status not in (401, 404):
                break
        return status, answer

    def _ask(self, key, method, path, body):
        headers = {
            "Authorization": "Bearer " + key,
            "X-PiNozCam-Install": self._install,
            "User-Agent": self._ua,
            "Accept": "application/json",
            "Origin": self._origin,
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        self.refused = False
        timeout, failed = cf.TIMEOUT, None
        if self.until is not None:
            timeout = max(REQUEST_MIN_S, min(timeout, self.until - self._clock()))
        try:
            status, _h, raw = self._transport(method, self._origin + path, headers, data, timeout)
        except cf.TransportError as exc:
            failed = exc
        if self.until is not None and self._clock() >= self.until:
            # Nobody answered in time (_not_there), whatever comes later: its
            # parts can come one by one, each of them in time.
            return 504, {}
        if failed:
            raise _Unreached() from failed
        self.refused = status == 404 and raw == NOT_FOUND
        try:
            answer = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            answer = {}
        if status == 423:
            raise GatewayError("frozen")
        if status == 429:
            raise GatewayError("rate_limited")
        answer = answer if isinstance(answer, dict) else {}
        self.newest = newer_login(self.newest, answer.get("newest"))
        return status, answer

    @staticmethod
    def _not_there(status):
        """Whether an answer only says that a server does not have this
        installation yet. A 404: the Worker is not deployed there, or without
        the record. A 5xx: Cloudflare answers 500 for a few seconds while a
        new Worker is brought to its servers. A 401: this gateway never
        answers one here, but an older single-printer gateway that was deleted
        from this name does, on servers that still run it."""
        return status in (401, 404) or status >= 500

    def probe(self):
        """The probe object, or None while the Worker does not know this
        installation (_not_there)."""
        status, answer = self._call("GET", "probe")
        if self._not_there(status):
            return None
        if status != 200 or answer.get("app") != cf.MARKER_APP:
            raise GatewayError(
                "cloudflare_error", "The gateway answered the probe with HTTP %d." % status
            )
        return answer

    def claim(self, printer):
        """True once this installation owns the name; None when the Worker
        does not know this installation."""
        status, answer = self._call("POST", "claim", {"printer": printer})
        if status == 200 and answer.get("owner") is True:
            return True
        if status == 409 and answer.get("problem") == "used":
            raise GatewayError("name_used", field="printerName")
        if status == 409:
            raise GatewayError("name_taken", field="printerName")
        if status == 400:
            raise GatewayError(
                "name_invalid", field="printerName", problem=answer.get("problem") or "invalid"
            )
        if self._not_there(status):
            return None
        raise GatewayError(
            "cloudflare_error", "The gateway answered the claim with HTTP %d." % status
        )

    def release(self, printer, forget=False):
        """Whether this call released the name; None when the Worker does
        not know this installation. `forget`: the printer is removed, and the
        gateway forgets its passkeys, too."""
        status, answer = self._call("POST", "release", {"printer": printer, "forget": forget})
        if self._not_there(status):
            return None
        return status == 200 and answer.get("released") is True

    def freeze(self):
        """The freeze's end (epoch s); None when the Worker does not know
        this installation."""
        status, answer = self._call("POST", "freeze")
        if status == 200 and answer.get("frozen") is True:
            return answer.get("until")
        if status == 409:
            raise GatewayError(
                "frozen",
                "Another board is removing or changing this gateway right now; "
                "nothing was removed.",
            )
        if self._not_there(status):
            return None
        raise GatewayError(
            "cloudflare_error", "The gateway answered the freeze with HTTP %d." % status
        )

    def unfreeze(self):
        status, _answer = self._call("POST", "unfreeze")
        return status == 200


class _FreezeEnds(Exception):
    """Too little is left of the freeze to delete the gateway."""


class Controller(object):
    """See the module docstring."""

    def __init__(
        self,
        store,
        bundle,
        run_dir,
        transport=None,
        board=None,
        switch_off=None,
        notify=None,
        logger=None,
        user_agent="pinozcam-plugin/dev",
        hostname="printer",
        clock=time.time,
        sleep=time.sleep,
        steady=steady,
        spawn=None,
        machine_facts=machine.facts,
        watch=None,
    ):
        self._store = store
        self._bundle = bundle  # callable -> the worker.js bytes
        self._run_dir = run_dir
        self._transport = transport or cf.urllib_transport
        self._board = board
        self._switch_off = switch_off or (lambda why: None)
        self._notify = notify or (lambda message: None)
        self._log = logger or logging.getLogger("pinozcam.gateway")
        self._ua = user_agent
        self._hostname = hostname
        self._clock = clock
        self._sleep = sleep
        self._steady = steady

        def thread(fn):
            threading.Thread(target=fn, name="pinozcam-gateway-op", daemon=True).start()

        self._spawn = spawn or thread
        self._watch = watch or thread  # runs _watch_address(), which can take minutes
        self._lock = threading.Lock()
        self._op = None
        self._seq = 0
        self._subdomain_state = None  # "present" / "required" from the last check
        # The Unlock questions asked: ID -> (when, (kind, account, Worker name,
        # installation)), so an answer is about the registration of then.
        self._plans = {}
        self._machine_facts = machine_facts
        # Read once: a board's hardware ids do not change while it runs.
        self._facts = None
        self._said_same = None  # the installation the user called this board's own
        self._tend_pause, self._tend_next = 0, 0  # _tend_change()
        self._lost, self._tended = False, 0  # _tend_subdomain()
        self._looks, self._look_next = 0, 0
        self._useless_token = None  # the saved one ("" for none), if it finds no subdomain
        self._key_since = 0  # when (`steady`) this board got its key
        self._address_from = None  # since when (`steady`) the address is new
        self._address_young = 0  # until when (`steady`) a new address can fail again
        self._watching = False  # _watch_address() runs

    # -------------------------------------------------------------- state
    def _get(self, key, default=""):
        value = self._store.get(key)
        return default if value is None else value

    def gateway_state(self):
        """GATEWAY_STATES, or "copied": a locked installation whose identity
        was made on another board (copied()). Nothing is registered then,
        no board runs and no cloud operation starts until resolve_copied()."""
        state = self._get("remoteGatewayState") or "unlocked"
        if state not in GATEWAY_STATES or state == "unlocked":
            return "unlocked"
        return "copied" if self.copied() else state

    def _name(self):
        """The name of the printer on its gateway, or the one in the settings."""
        if self.gateway_state() != "unlocked":
            return self._get("remoteRegisteredPrinter") or self.gateway_name()
        return names.normalize_printer_name(self._get("remotePrinterName") or "")

    # ------------------------------------------------------ whose identity
    # A cloned SD card or a restored backup copies the install ID and board
    # key (machine.py). Two boards with one identity share one record in the
    # cloud: they would fight over the link, and Unlock on the copy would
    # remove the original's printer, or the whole Worker as if it were alone.
    def _this_machine(self, install):
        if self._facts is None:
            try:
                self._facts = self._machine_facts()
            except Exception:  # noqa: BLE001
                self._log.exception("Remote gateway: this board's hardware ids could not be read")
                self._facts = {}
        return machine.fingerprint(self._facts, install)

    def copied(self):
        """Whether the stored identity was made on another board."""
        install, stored = self._get("remoteInstallId"), self._get("remoteMachine")
        return bool(install and stored) and machine.differs(
            machine.parse(stored), self._this_machine(install)
        )

    def _remember_machine(self):
        """Bind the identity to this board, or add what it shows now."""
        install, stored = self._get("remoteInstallId"), self._get("remoteMachine")
        if not install:
            return
        text = machine.dump(machine.merged(machine.parse(stored), self._this_machine(install)))
        if text and text != stored:
            self._store.update({"remoteMachine": text})

    def _identity_in_question(self):
        """A copy, or a board whose link another board with the same
        identity took over (board.py's "duplicate")."""
        return self.gateway_state() == "copied" or self.connection()["state"] == "duplicate"

    def _made_here(self):
        """Whether this board can show that the identity is its own: by its
        hardware, or because the user said so."""
        install = self._get("remoteInstallId")
        return bool(install and not self.copied()) and (
            self._said_same == install
            or machine.same(machine.parse(self._get("remoteMachine")), self._this_machine(install))
        )

    def _refuse_in_question(self, save=False):
        """`save`: a new login. Its new board key is what locks a copy out, so
        a copy that takes the link again and again must not prevent it."""
        if self._identity_in_question() and not (save and self._made_here()):
            raise _request_error("copied_installation")

    def resolve_copied(self, choice):
        """POST /remote/gateway/copied: the user's answer to whose identity
        this is; no cloud call either way.
          same  this board is that printer (the card moved to new hardware,
                or it is the original): keep the identity, bind it to this
                board and connect
          new   another printer: forget the copied identity here. The record
                in the cloud stays, it is the other board's; Lock then makes
                a new install ID and key."""
        if choice not in ("same", "new"):
            raise _request_error(
                "name_invalid", "Unknown choice.", field="choice", problem="unknown"
            )
        with self._lock:
            if self._op is not None and self._op["status"] == "running":
                raise _request_error("busy")
        if not self._identity_in_question():
            raise _request_error(
                "not_locked", "No other board uses this remote access identity; nothing to choose."
            )
        if choice == "same":
            install = self._get("remoteInstallId")
            self._said_same = install
            self._store.update({"remoteMachine": machine.dump(self._this_machine(install))})
            self._log.info("Remote gateway: this board keeps the identity %s...", install[:8])
            config = self.board_config()
            if config is not None and self._board is not None:
                self._board.configure(config, restart=True)
        else:
            self._log.info(
                "Remote gateway: the copied identity %s... was forgotten here",
                self._get("remoteInstallId")[:8],
            )
            self._clear(self._get("cloudflareApiToken"), "copied installation")
            # The other printer's name and password are not this one's.
            self._store.update({"remotePrinterName": "", "remoteAppPassword": ""})
        return self.state()

    def registered_printer(self):
        """The printer name in effect, or "" (also "" while not locked)."""
        if self.gateway_state() != "locked":
            return ""
        return self._get("remoteRegisteredPrinter") or ""

    def registration(self):
        """The credentials in effect (written after a confirmed register):
        {"printer", "login", "password", "cookieKey", "credVersion",
        "install"}, or None. An older PiNozCam wrote no cookieKey."""
        printer = self.registered_printer()
        if not printer:
            return None
        try:
            with open(os.path.join(self._run_dir, REGISTRATION_FILE)) as fh:
                reg = json.load(fh)
        except (OSError, ValueError, TypeError):
            return None
        if (
            not isinstance(reg, dict)
            or reg.get("printer") != printer
            or reg.get("install") != self._get("remoteInstallId")
        ):
            return None
        return reg

    def board_config(self):
        """The --gateway-config object for the registered printer, or None."""
        printer = self.registered_printer()
        origin = self._get("remoteWorkerUrl")
        if not printer or not origin:
            return None
        return {
            "v": 1,
            "origin": origin,
            "printer": printer,
            "install": self._get("remoteInstallId"),
            "boardKey": self._get("remoteBoardKey"),
            "credVersion": int(self._get("remoteCredVersion", 0) or 0),
        }

    def start_board(self):
        """Plugin startup: run the board while the printer is registered,
        unless its identity was made on another board."""
        state = self.gateway_state()
        if state == "copied":
            self._log.warning(
                "Remote gateway: this installation's remote access identity was made on another "
                "board (a cloned SD card or a restored backup); not connecting until the "
                "Remote Access settings say whose it is"
            )
            return
        if state != "unlocked":
            self._remember_machine()
        self._watch_address()
        config = self.board_config()
        if config is not None and self._board is not None:
            self._board.configure(config)
        if self._open():
            self._spawn(self._finish_sent)

    def stop_board(self, final=False):
        """Plugin disable (final=False: start_board() runs it again) or
        shutdown (final=True: nothing starts it again)."""
        if self._board is None:
            return
        if final:
            self._board.close()
        else:
            self._board.stop()

    def connection(self):
        if not self.registered_printer():
            return {"state": "not_registered", "since": None}
        conn = self._board.connection() if self._board is not None else None
        if not conn or conn.get("state") not in CONNECTION_STATES:
            return {"state": "offline", "since": (conn or {}).get("since")}
        return {"state": conn["state"], "since": conn.get("since")}

    def op(self):
        with self._lock:
            return dict(self._op) if self._op else None

    def state(self):
        """The state object: what GET /remote/gateway/state answers."""
        gw = self.gateway_state()
        origin = self._get("remoteWorkerUrl") if gw != "unlocked" else ""
        subdomain = self._get("remoteSubdomain")
        sub_state = self._subdomain_state or ("present" if subdomain else "unknown")
        deployed, bundled = self._deployed(), self._bundled()
        printer = self.registered_printer()
        reg = self.registration()
        new = self._new_address()
        info = {
            "state": "registered" if printer else "none",
            "name": printer or self._name(),
            "suggested": names.suggest_printer_name(self._hostname),
            "login": reg["login"] if reg else self._get("remoteAppUser"),
            "credVersion": int(self._get("remoteCredVersion", 0) or 0),
            # The saved name, login or password are not the ones in
            # effect: a Save the plugin could not register. Read from
            # what is stored, so it outlives the failed op and a restart.
            "pending": self.save_needs_register(),
            "address": "",
            "appAddress": "",
        }
        if printer and origin:
            info["address"] = origin
            if reg:
                info["appAddress"] = names.app_address(
                    origin, reg["login"], reg["password"]
                )
        return {
            "ok": True,
            "gateway": {
                "state": gw,
                "workerName": self.gateway_name() if gw != "unlocked" else "",
                "subdomain": subdomain if sub_state == "present" else "",
                "subdomainState": sub_state,
                "origin": origin,
                "tokenSaved": bool(self._get("cloudflareApiToken").strip()),
                "build": {"deployed": deployed[0] or None, "bundled": bundled[0]},
                "version": {"deployed": deployed[1], "bundled": bundled[1]},
                "outdated": gw == "locked" and self._outdated(),
                "own": gw == "locked" and self._made_here(),
                "newAddress": None
                if not new or gw == "copied"
                else {
                    "seconds": self._address_seconds(new),
                    "changed": new["changed"],
                    "works": new["works"],
                },
            },
            "printer": info,
            "connection": self.connection(),
            "op": self.op(),
        }

    def _bundled(self):
        """(build, version) of this plugin's bundle; (None, "") without one."""
        try:
            return cf.bundle_versions(self._bundle().decode("utf-8"))[1:]
        except (OSError, ValueError, UnicodeDecodeError):
            return None, ""

    def gateway_name(self):
        return names.gateway_name(self._get("remoteWorkerName"), self._get("remoteWorkerUrl"))

    def _deployed(self):
        """(build, version) of the gateway, as this board saw it last."""
        return int(self._get("remoteGatewayBuild", 0) or 0), self._get(
            "remoteGatewayVersion"
        ) or ""

    def look(self):
        """The Remote Control settings were opened: asks the gateway in the
        background which version it has, because the settings can be from a
        backup, and which login (_finish_sent). With this board's key, no token;
        a newer version is stored and pushed to the open pages."""
        if self.gateway_state() == "locked":
            self._spawn(self._look)

    def _look(self):
        client = self._worker_client()
        try:
            probe = client.probe() or {}
        except GatewayError:
            return
        seen = probe.get("build"), probe.get("version") or ""
        # Never an older one: a server that has not got the update yet.
        if (
            type(seen[0]) is int
            and self.gateway_state() == "locked"
            and cf.newer(seen, self._deployed())
        ):
            older = self._deployed()[0] < seen[0]
            self._store.update({"remoteGatewayBuild": seen[0], "remoteGatewayVersion": seen[1]})
            if older:
                self.dial_again()
            self._notify({"op": self.op(), "connection": self.connection()})
        self._finish_sent(client, probe)

    def _outdated(self):
        return cf.newer(self._bundled(), self._deployed())

    # ----------------------------------------------------------- op runner
    def _new_op(self, kind):
        """Under self._lock: a running op of `kind`, or busy."""
        if self._op is not None and self._op["status"] == "running":
            raise _request_error("busy")
        self._seq += 1
        self._op = {
            "id": "%d-%d" % (int(self._clock()), self._seq),
            "kind": kind,
            "step": None,
            "status": "running",
            "error": None,
            "started": int(self._clock()),
        }
        return self._op

    def _step(self, op, step):
        with self._lock:
            op["step"] = step
        self._log.info("Remote gateway %s: %s", op["kind"], step)
        self._publish(op)

    def _publish(self, op):
        """To every open page."""
        try:
            self._notify({"op": dict(op) if op else None, "connection": self.connection()})
        except Exception:  # noqa: BLE001
            self._log.exception("Remote gateway: status push failed")

    def _finish(self, op, error):
        with self._lock:
            op["status"] = "failed" if error else "done"
            op["error"] = error.as_dict() if error else None
            if not error:
                op["step"] = "done"
        if error:
            self._log.warning(
                "Remote gateway %s failed at %s: %s", op["kind"], op["step"], error.cls
            )
        else:
            self._log.info("Remote gateway %s: done", op["kind"])
        self._publish(op)

    def _execute(self, op, flow):
        """Run `flow(op)`; returns its result, records the outcome."""
        try:
            return self._run_flow(op, flow)
        finally:
            self._watch_address()

    def _run_flow(self, op, flow):
        try:
            result = flow(op)
        except GatewayError as exc:
            if isinstance(exc, _Unreached):
                exc = self._why_unreached()
            exc.extra.pop("request", None)
            self._finish(op, exc)
            return None
        except Exception:  # noqa: BLE001
            self._log.exception("Remote gateway %s: unexpected error", op["kind"])
            self._finish(
                op,
                GatewayError(
                    "cloudflare_error", "Unexpected error in the plugin; see octoprint.log."
                ),
            )
            return None
        self._finish(op, None)
        return result

    def record_failure(self, kind, exc):
        """A flow refused before it ran (a Save that could not register):
        shown as a failed op unless another op is running."""
        with self._lock:
            if self._op is not None and self._op["status"] == "running":
                return
            op = self._new_op(kind)
        exc.extra.pop("request", None)
        self._finish(op, exc)

    def _start(self, kind, flow):
        with self._lock:
            op = self._new_op(kind)
        return self._run(op, flow)

    def _run(self, op, flow):
        """Run the new operation `op` in the background."""
        snapshot = dict(op)
        self._publish(snapshot)
        self._spawn(lambda: self._execute(op, flow))
        return snapshot

    # ------------------------------------------------------------ helpers
    def _api(self, token):
        return cf.Cloudflare(
            token, transport=self._transport, user_agent=self._ua, sleep=self._sleep
        )

    def _token(self, given, purpose):
        token = (given or "").strip() or (self._get("cloudflareApiToken") or "").strip()
        if not token:
            raise _request_error(
                "invalid_token", "Paste the Cloudflare API token to %s." % purpose
            )
        return token

    def _versions(self):
        try:
            script = self._bundle()
            protocol, build, version = cf.bundle_versions(script.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise GatewayError(
                "cloudflare_error", "This plugin's gateway bundle is missing or unreadable."
            ) from exc
        if protocol != cf.SUPPORTED_PROTOCOL:
            raise GatewayError(
                "cloudflare_error",
                "This plugin's gateway bundle speaks protocol %d, not %d; it cannot be deployed."
                % (protocol, cf.SUPPORTED_PROTOCOL),
            )
        return protocol, build, version, script

    def _identity(self):
        """(install ID, board key), persisted before the first cloud write.
        The ID is kept across retries, but not one that an unfinished Lock left
        on another board's card. The key is a new one with each Lock: the
        gateway may have replaced that of an earlier, unfinished Lock, which a
        restored backup still has."""
        install, key = self._get("remoteInstallId"), records.new_board_key()
        update = {"remoteBoardKey": key}
        if not _INSTALL.match(install or "") or self.copied():
            install = update["remoteInstallId"] = records.new_install_id()
            bound = machine.dump(self._this_machine(install))
            if bound or self._get("remoteMachine"):
                update["remoteMachine"] = bound
        self._store.update(update)
        self._remember_machine()
        return install, key

    def _internet(self):
        """Whether anything at Cloudflare answers this board. Without the token."""
        try:
            self._transport("GET", cf.API + "/ips", {"User-Agent": self._ua}, None, 10)
        except cf.TransportError:
            return False
        return True

    # Cloudflare makes the certificate for a new workers.dev subdomain some
    # minutes after it was made. Until then no connection to the gateway works,
    # or only at some of its servers. So a failed one waits, in every flow and in
    # the Test, while the address is new. The page has a note about it, which
    # stays until the user has read it; remoteNewAddress is that note. A clock
    # that nobody sets measures all waits: `since` in the note is for a restart.
    def _new_address(self):
        """{"since": epoch s, "changed": whether another address stopped then,
        "works": whether it has answered}, or None."""
        try:
            note = json.loads(self._get("remoteNewAddress"))
            return {
                "since": int(note["since"]),
                "changed": note["changed"] is True,
                "works": note["works"] is True,
            }
        except (KeyError, TypeError, ValueError):
            return None

    def _address_age(self):
        """For how long a new address has not answered yet (s), or None."""
        note = self._new_address()
        return None if not note or note["works"] else self._address_seconds(note)

    def _address_seconds(self, note):
        if self._address_from is None:
            # The program started again. The clock can have been set since.
            age = self._clock() - note["since"]
            self._address_from = self._steady() - (age if 0 <= age <= ADDRESS_NOTE_S else 0)
        return int(self._steady() - self._address_from)

    def _note_address(self, changed, works=False, since=None):
        if since is None:
            since, self._address_from = int(self._clock()), self._steady()
        note = {"since": since, "changed": changed, "works": works}
        self._store.update({"remoteNewAddress": json.dumps(note)})
        self._publish(self.op())

    def address_seen(self):
        """POST /remote/gateway/address: the user has read the note. It stays
        while the address of a locked gateway does not answer, or a Lock runs."""
        over = self._address_age() is None or (
            self.gateway_state() == "unlocked" and (self.op() or {}).get("status") != "running"
        )
        if over and self._get("remoteNewAddress"):
            self._store.update({"remoteNewAddress": ""})
            self._publish(self.op())  # the other open pages
        return self.state()

    def address_works(self):
        """The gateway answered; whether that is new. For some minutes a
        connection can still fail: not all servers of Cloudflare have the
        certificate at once. The board can be in a long pause between two tries."""
        note = self._new_address()
        if not note or note["works"]:
            return False
        self._address_young = self._steady() + ADDRESS_YOUNG_S
        if self.connection()["state"] not in NOT_LOST:
            self.dial_again()
        self._note_address(note["changed"], True, note["since"])
        return True

    def _why_unreached(self):
        """The error for a gateway without a connection. Only without any
        answer from Cloudflare it is the board's internet connection. An address
        where no login was saved yet is a new one: Cloudflare does not say how
        old a subdomain is."""
        if not self._internet():
            return GatewayError("network")
        if self._address_age() is None:
            if self.registered_printer() and self._steady() >= self._address_young:
                return GatewayError("gateway_unreachable")
            self._note_address((self._new_address() or {}).get("changed", False))
        return GatewayError("address_not_ready")

    def address_again(self, waited):
        """After a connection to the gateway that failed: True after a pause,
        to try it once more, while its address is new. `waited`: for so long
        this flow tries it already."""
        why = self._why_unreached()
        if why.cls != "address_not_ready":
            return False
        if waited >= ADDRESS_S:
            raise why
        self._sleep(ADDRESS_POLL_S)
        return True

    def _watch_address(self):
        """Tries a new address until it answers, also while nobody does
        anything here: the page then says that it works."""
        with self._lock:
            if self._watching or self._address_age() is None:
                return
            self._watching = True

        def watch():
            try:
                while True:
                    age, name = self._address_age(), self.gateway_name()
                    if age is None or not name:
                        return
                    client = self._worker_client(
                        names.gateway_origin(name, self._get("remoteSubdomain"))
                    )
                    try:
                        there = client.probe() is not None or client.refused
                    except GatewayError as exc:
                        there = exc.cls == "frozen"
                    if there:
                        self.address_works()
                        return
                    soon, most = ADDRESS_LATE_S
                    late = min(most, max(soon, age // 10))
                    self._sleep(late if age >= ADDRESS_S else ADDRESS_POLL_S)
            finally:
                self._watching = False

        self._watch(watch)

    def _worker_client(self, origin=None, key=None, address=None):
        """With this board's key, and the ones the gateway may have instead
        (_open); with `key`, only with that one. `address`: self, to wait for a new one."""
        return WorkerClient(
            origin or self._get("remoteWorkerUrl"),
            self._get("remoteInstallId"),
            key or self._get("remoteBoardKey"),
            self._transport,
            self._ua,
            self._steady,
            () if key else [r["boardKey"] for r in self._open() if r.get("boardKey")],
            address,
        )

    def _until_known(self, client, call, seconds=None, each=0, pause=SETTLE_POLL_S):
        """The first answer of call(), which asks `client`, that is not None;
        None when `seconds` (KNOWN_S, and longer if this board just got a new
        key) pass without one. A server that lags behind, or no answer in time,
        says nothing, so call() is made again. An error ends it. One request
        gets what is left of the time, or `each` if that is more."""
        if seconds is None:
            seconds = max(KNOWN_S, self._key_since + PROPAGATION_S - self._steady())
        end = self._steady() + seconds
        while True:
            client.until, waited = max(end, self._steady() + each), client.waited
            try:
                answer = call()
            finally:
                client.until = None
            end += client.waited - waited
            if answer is not None:
                return answer
            if end - self._steady() < pause + REQUEST_MIN_S:
                return None
            self._sleep(pause)

    def _wait_probe(self, client, done):
        """The first probe with done(probe), within PROPAGATION_S. A
        connection that fails or a 404 (the record not out yet) waits; a
        freeze or any other error ends it."""
        failed = []

        def shown():
            del failed[:]
            try:
                probe = client.probe() or {}
                good = probe.get("protocol") == cf.SUPPORTED_PROTOCOL and done(probe)
            except _Unreached as exc:
                failed.append(exc)
                good = False
            return probe if good else None

        probe = self._until_known(client, shown, PROPAGATION_S, pause=POLL_S)
        if probe is None:
            raise failed[0] if failed else GatewayError("propagation_timeout")
        return probe

    def _settle(self, client, done):
        """After the first probe that shows a new record: until SETTLE_S pass
        without an answer from the version before it. At that first probe a
        third of the requests still get a 404 for the new printer, or a 401
        for the new password. Never fails the flow."""
        clean = []

        def everywhere():
            try:
                good = done(client.probe() or {})
            except GatewayError:
                good = False
            clean[:] = (clean or [self._steady()]) if good else []
            return True if clean and self._steady() - clean[0] >= SETTLE_S else None

        if self._until_known(client, everywhere, SETTLE_MAX_S) is None:
            self._log.info(
                "Remote gateway: some of Cloudflare's servers may still answer "
                "with the version before"
            )

    def _require(self, info):
        """Fail unless call 4 found our own (protocol 2) Worker or none."""
        if info.kind == "legacy":
            raise GatewayError("legacy_worker")
        if info.kind == "foreign":
            raise GatewayError("foreign_worker")
        if info.kind == "newer":
            raise GatewayError("gateway_newer")

    # ---------------------------------------------------------- questions
    def _ask(self, *about):
        """The ID of a new question to the user, which is about exactly this."""
        question = secrets.token_hex(16)
        with self._lock:
            now = self._steady()
            for key in [k for k, v in self._plans.items() if not 0 <= now - v[0] <= PLAN_S]:
                del self._plans[key]
            self._plans[question] = now, about
        return question

    def _start_answer(self, kind, question, flow, old):
        """Runs flow(op, what the question was about). One answer to one
        question: it is taken with the start. None: the user answered none.
        `old`: the refusal of an unknown one."""
        about = None
        with self._lock:
            if question is not None:
                when, about = (isinstance(question, str) and self._plans.get(question)) or (0, ())
                if about[:1] != (kind,) or not 0 <= self._steady() - when <= PLAN_S:
                    raise old
            op = self._new_op(kind)
            self._plans.pop(question, None)
        return self._run(op, lambda op: flow(op, about))

    # --------------------------------------------------------------- Lock
    def start_lock(self, token=None, name=""):
        """POST /remote/gateway/lock. The token stays saved from then on: a
        changed login, an upgrade of the gateway, the usage and Unlock need
        it. `name`: of the printer, and so of its gateway. "": the last one, or
        the one that state() suggests."""
        self._refuse_in_question()
        name = names.normalize_printer_name(name or "") or self._name()
        name = name or names.suggest_printer_name(self._hostname)
        problem = names.printer_name_problem(name)
        if problem:
            raise _request_error("name_invalid", field="printerName", problem=problem)
        token = self._token(token, "lock the gateway")
        if self.gateway_state() != "unlocked":
            raise _request_error("busy", LOCKED)
        return self._start("lock", lambda op: self._lock_flow(op, token, name))

    def _target(self, api, account, name):
        """(WorkerInfo, its installations from call 5 or, if there is no such
        Worker, the list of all from call 12). A first upload replaces what has
        the name. So the name is only free when calls 4 and 12 both say so;
        right after an Unlock one of them can lag, and call 4 behind call 5."""
        for left in reversed(range(AGREE_TRIES)):
            info = api.worker(account, name)
            self._require(info)
            if info.kind == "ours":
                installs = api.installs(account, name)
                if installs is not None and set(info.installs) <= set(installs):
                    return info, installs
            else:
                scripts = api.scripts(account)
                if name not in scripts:
                    return info, scripts
            if left:
                self._sleep(AGREE_WAIT_S)
        raise GatewayError("cloudflare_error", NOT_AGREED)

    def _lock_flow(self, op, token, name):
        if self.gateway_state() != "unlocked":  # another Lock was a moment earlier
            raise GatewayError("busy", LOCKED)
        protocol, build, version, script = self._versions()
        api = self._api(token)
        if self._new_address():  # of a Lock before: this one has a time of its own
            self._store.update({"remoteNewAddress": ""})
        self._step(op, "checking_account")
        account = api.account()
        api.verify(account)
        self._step(op, "checking_subdomain")
        subdomain = self._check_subdomain(api, account)

        def free():
            info, listed = self._target(api, account, name)
            if info.kind == "ours":
                self._not_used(listed, "" if self.copied() else self._get("remoteInstallId"))
            return info

        info = free()
        if self._drop_left(op, api, account, name, subdomain):
            info = free()  # that can have taken a minute
        install, key = self._identity()
        # A Lock that breaks off goes on with this name in this account, also
        # after a restart.
        self._store.update(
            {
                "remoteWorkerName": name,
                "remotePrinterName": name,
                "remoteSubdomain": subdomain,
                "cloudflareApiToken": token,
            }
        )
        locked = records.locked_record(install, key)
        if info.kind == "absent":
            self._step(op, "deploying")
            api.upload(
                account,
                name,
                cf.first_deploy_metadata(
                    protocol,
                    build,
                    version,
                    records.binding_name(install),
                    records.serialize(locked),
                ),
                script,
            )
            api.enable_workers_dev(account, name)
            deployed = build, version
        else:
            self._step(op, "connecting_existing")
            deployed = self._upgrade(api, account, name, info)
            # Idempotent: an earlier Lock may have uploaded and then lost
            # the connection before the route was enabled.
            api.enable_workers_dev(account, name)
            api.put_record(account, name, locked)
        origin = names.gateway_origin(name, subdomain)
        self._step(op, "verifying")
        self._address_young = self._steady() + ADDRESS_YOUNG_S
        self._wait_probe(
            self._worker_client(origin, address=self),
            lambda probe: (probe.get("install") or {}).get("id") == install,
        )
        self._store.update(
            {
                "cloudflareAccountId": account,
                "remoteSubdomain": subdomain,
                "remoteWorkerUrl": origin,
                "remoteGatewayBuild": deployed[0],
                "remoteGatewayVersion": deployed[1],
                "remoteGatewayState": "locked",
                "remoteRegisteredPrinter": "",
                "remoteCredVersion": 0,
                "cloudflareApiToken": token,  # a Save meanwhile can have stored another one
            }
        )

    def _drop_left(self, op, api, account, name, subdomain):
        """A Lock that broke off can have left a Worker with this board's
        record, and the user has another name now. No page shows that Worker,
        and after the next Unlock its name is one of "another printer". So this
        installation leaves it, and takes it along if it is alone there. The
        name of it is stored until then. Whether there was something."""
        left, install = self.gateway_name(), self._get("remoteInstallId")
        if not left or left == name or not install or self.copied():
            return False
        if api.worker(account, left).kind != "ours":
            return False
        info, installs = self._target(api, account, left)
        if info.kind != "ours" or install not in installs:
            return False
        self._step(op, "clearing")
        if set(installs) != {install} or not self._remove_left(api, account, left, subdomain):
            api.delete_record(account, left, install)
        return True

    def _remove_left(self, api, account, left, subdomain):
        """Whether the Worker `left` is gone. The checks are those of Unlock
        (_unlock_worker): nobody can join it while it is frozen, and then the
        list is read again. An empty one that stays does no harm: a Lock with
        its name uses it."""
        client = self._worker_client(names.gateway_origin(left, subdomain))
        try:
            api.enable_workers_dev(account, left)  # that Lock can have ended before this call
            until = self._freeze(client)
            self._sleep(FREEZE_WAIT_S)
            info, installs = self._target(api, account, left)
            if info.kind == "ours" and set(installs) == {self._get("remoteInstallId")}:
                api.delete_worker(account, left, lambda: self._still_frozen(until))
                if api.worker(account, left).kind == "absent":
                    return True
        except (GatewayError, _FreezeEnds) as exc:
            self._log.info(
                "Remote gateway: %s of an earlier Lock stays, empty (%s)",
                left,
                getattr(exc, "cls", "the freeze ends"),
            )
        self._or_log("the freeze lapses by itself", client.unfreeze)
        return False

    @staticmethod
    def _not_used(listed, own):
        """Fails if the gateway has the record of another board (`listed`, from
        call 5), as with two boards of the same printer name: that one is not
        taken over and not updated."""
        if set(listed or ()) - {own}:
            raise GatewayError("name_used", field="printerName")

    def _upgrade(self, api, account, name, info):
        """This plugin's bundle over our own Worker if that one is older; the
        record stays. The (build, version) deployed then."""
        protocol, build, version, script = self._versions()
        if not cf.newer((build, version), (info.build, info.version)):
            return info.build, info.version
        if api.migration_tag(account, name) != cf.MIGRATION_TAG:
            raise GatewayError(
                "cloudflare_error",
                "The gateway's Durable Object migration is not the "
                "expected one; it was not upgraded.",
            )
        api.upload(account, name, cf.upgrade_metadata(protocol, build, version), script)
        return build, version

    # ------------------------------------------------------------ Update
    def start_upgrade(self, token=None):
        """POST /remote/gateway/upgrade: the gateway gets the version this
        plugin comes with. The printer and its login stay as they are."""
        self._refuse_in_question()
        if self.gateway_state() != "locked":
            raise _request_error("not_locked", NOT_LOCKED)
        token = self._token(token, "update the gateway")
        return self._start("upgrade", lambda op: self._upgrade_flow(op, token))

    def _upgrade_flow(self, op, token):
        api = self._api(token)
        self._step(op, "checking_account")
        self._update_gateway(op, api, self._own_account(api))
        self._store.update({"cloudflareApiToken": token})

    def _own_account(self, api):
        """The account of the token, which must be the gateway's. Asked before
        anything else: the other calls report a token that was deleted as one
        without the permission, and the page asks for a new one only here."""
        account = api.account()
        api.verify(account)
        bound = self._get("cloudflareAccountId")
        if bound and account != bound:
            raise GatewayError("wrong_account")
        return account

    def _update_gateway(self, op, api, account):
        name = self.gateway_name()
        self._step(op, "upgrading")
        info = api.worker(account, name)
        if info.kind == "absent":
            raise GatewayError(
                "cloudflare_error", "The gateway Worker is no longer in this account."
            )
        self._require(info)
        if set(api.installs(account, name) or ()) - {self._get("remoteInstallId")}:
            raise GatewayError("cloudflare_error", NOT_KNOWN)  # it is another board's
        deployed = self._upgrade(api, account, name, info)
        self._step(op, "verifying")
        self._wait_probe(
            self._worker_client(address=self),
            lambda p: not cf.newer(deployed, (p.get("build"), p.get("version"))),
        )
        older = self._deployed()[0] < deployed[0]
        self._store.update(
            {"remoteGatewayBuild": deployed[0], "remoteGatewayVersion": deployed[1]}
        )
        if older:
            self.dial_again()

    def dial_again(self):
        """The gateway got a newer build. It and the board tell each other
        what they can do only when the board dials, and an update closes no
        link."""
        config = self.board_config()
        if config is not None and self._board is not None:
            self._board.configure(config, restart=True)

    def _check_subdomain(self, api, account):
        try:
            subdomain = api.subdomain(account)
        except GatewayError as exc:
            if exc.cls == "subdomain_required":
                self._subdomain_state = "required"
            raise
        self._subdomain_state, self._useless_token = "present", None
        return subdomain

    # ---------------------------------------------------------- Subdomain
    def check_subdomain(self, token=None):
        """POST /remote/gateway/subdomain, synchronous: the account's label
        again; when locked and it changed, the origin, the board's config and
        the board follow (after the Worker's identity is checked again)."""
        self._refuse_in_question()
        token = self._token(token, "check the subdomain")
        with self._lock:
            op = self._new_op("subdomain")
        result = self._execute(op, lambda op: self._subdomain_flow(op, token))
        return result if result is not None else {"ok": False, "error": self.op()["error"]}

    def _subdomain_flow(self, op, token):
        api = self._api(token)
        self._step(op, "checking_account")
        account = api.account()
        api.verify(account)
        gw = self.gateway_state()
        bound = self._get("cloudflareAccountId")
        if gw != "unlocked" and bound and account != bound:
            raise GatewayError("wrong_account")
        self._step(op, "checking_subdomain")
        try:
            subdomain = self._check_subdomain(api, account)
        except GatewayError as exc:
            if exc.cls == "subdomain_required" and gw == "unlocked":
                self._store.update({"remoteSubdomain": ""})
            raise
        changed = gw == "locked" and subdomain != self._get("remoteSubdomain")
        if changed:
            name = self.gateway_name()
            info = api.worker(account, name)
            if info.kind == "absent":
                raise GatewayError(
                    "cloudflare_error", "The gateway Worker is no longer in this account."
                )
            self._require(info)
            self._store.update(
                {
                    "remoteSubdomain": subdomain,
                    "remoteWorkerUrl": names.gateway_origin(name, subdomain),
                }
            )
            config = self.board_config()
            if config is not None:
                self._log.warning(
                    "Remote gateway: the subdomain changed at Cloudflare, so this printer has "
                    "a new address: %s",
                    self._get("remoteWorkerUrl"),
                )
                self._note_address(changed=True)
            if config is not None and self._board is not None:
                self._step(op, "starting_board")
                self._board.configure(config, restart=True)
        elif gw == "unlocked":
            another = subdomain != self._get("remoteSubdomain")
            self._store.update({"remoteSubdomain": subdomain})
            if another and self._address_age() is not None:
                self._note_address(changed=False)  # the one of a Lock that broke off
        return {
            "ok": True,
            "subdomain": subdomain,
            "subdomainState": "present",
            "changed": changed,
        }

    # ----------------------------------------------------------- register
    def start_register(self, printer, login, password, token=None, again=None):
        """POST /remote/gateway/credentials and a Save that changed them.
        Everything is validated before any cloud call. `again`: the user typed
        nothing, these are credentials of before (start_saved)."""
        self._refuse_in_question(save=True)
        printer = names.normalize_printer_name(printer or "")
        problem = names.printer_name_problem(printer)
        if problem:
            raise _request_error("name_invalid", field="printerName", problem=problem)
        login = (login or "").strip()
        problem = records.login_problem(login)
        if problem:
            raise _request_error(
                "name_invalid", "This login name cannot be used.", field="login", problem=problem
            )
        password = (password or "").strip()
        problem = records.password_problem(password)
        if problem:
            raise _request_error(
                "name_invalid", "This password cannot be used.", field="password", problem=problem
            )
        if self.gateway_state() != "locked":
            raise _request_error("not_locked", NOT_LOCKED)
        if printer != self._name():
            raise _request_error(
                "name_invalid",
                "To change the name of this printer, press Unlock. Then enter the new name "
                "and press Lock.",
                field="printerName",
                problem="name_locked",
            )
        token = self._token(token, "save this printer")
        return self._start(
            "register",
            lambda op: self._register_flow(op, printer, login, password, token, again=again),
        )

    def start_saved(self, typed=True):
        """A settings Save: what the settings have now is registered. If the
        user typed no login since a change that is open, it is about that one:
        the page's Test sends a login before the settings have it. It must not
        replace a newer login, which a restored backup does not know. `typed`:
        this Save changed the login or the password. If not, a login
        that never came to the gateway waits for Test: the settings can be a
        backup, and the printer can have another login since."""
        form, reg = self._form(), self.registration()
        again = next((r for r in self._open() if r.get("form") == form), None)
        if not again and reg and form == [reg["login"], reg["password"]]:
            again = reg
        if again:
            form = [again["login"], again["password"]]
        elif not typed:
            return None
        return self.start_register(self._name(), *form, again=again)

    def _form(self):
        return [self._get("remoteAppUser") or "", self._get("remoteAppPassword") or ""]

    def _require_listed(self, api):
        """For a gateway that does not know this printer: whether that can
        change by itself. It cannot when its record is gone, for example with a
        backup of before "Remove this printer only"."""
        name = self.gateway_name()
        installs = api.installs(self._get("cloudflareAccountId"), name)
        if self._get("remoteInstallId") not in (installs or []):
            raise GatewayError("cloudflare_error", NOT_KNOWN)

    def _there(self, client, probe, base):
        """The login of `base` with the version that the gateway has it with,
        when `probe`, the last answer to `client`, shows it: a restored backup
        has another version. None: it does not, or it answered to another key
        than that of `base`. LOGIN_KEPT: the gateway has another login, which is
        not older."""
        mine = probe.get("install") or {}
        its_key = client.key == (base.get("boardKey") or self._get("remoteBoardKey"))
        there = dict(base, credVersion=mine.get("credVersion"))
        newest = newer_login(client.newest, probe.get("newest"))
        if mine.get("state") != "active" or newest is None:
            return None
        if its_key and self._arrived(probe, there):
            older = there["credVersion"] < int(self._get("remoteCredVersion", 0) or 0)
            return None if older else there  # a server that lags behind
        if self._replaced(newest, base):
            raise GatewayError("cloudflare_error", LOGIN_KEPT)
        return None

    def _is_registered(self, there):
        """Whether `there` (_there) is what this board has in effect."""
        cred = int(self._get("remoteCredVersion", 0) or 0)
        reg = dict(self.registration() or {}, credVersion=cred)
        return all(reg.get(k) == there.get(k) for k in LOGIN_FIELDS)

    @staticmethod
    def _login_id(reg):
        """Which login these credentials are (records.login_id), or None:
        without a cookie key."""
        key = reg.get("cookieKey")
        return records.login_id(key) if isinstance(key, str) and _COOKIE_KEY.match(key) else None

    @classmethod
    def _replaced(cls, newest, reg):
        """Whether the gateway's `newest` login (newer_login) is another one
        than that of `reg`, and not an older one."""
        return (
            newest is not None
            and newest["loginId"] != cls._login_id(reg)
            and newest["credVersion"] >= reg["credVersion"]
        )

    def _register_flow(self, op, printer, login, password, token, again=None):
        """New credentials, or once more those of `again` (start_saved). A new
        login also has a new board key, in the same record: a copy of this
        board's SD card or of a backup has the old one. Only the first login of
        an installation has the key from Lock. Whether it is the first one says
        the gateway, not this board: the settings can be from before the first
        Save."""
        account, name = self._get("cloudflareAccountId"), self.gateway_name()
        install, before = self._get("remoteInstallId"), self.registration()
        first = not self.registered_printer()
        client = self._worker_client(address=self)
        api = self._api(token)
        self._step(op, "claiming")
        # Whoever lost a backup deletes its token at Cloudflare first: found
        # before anything changes, and the page asks for the new one.
        reached = api.account()
        api.verify(reached)
        if account and reached != account:
            raise GatewayError("wrong_account")
        if self._key_refused(client, api):
            if again:
                raise GatewayError("cloudflare_error", LOGIN_KEPT)
            self._new_key(api, account, name)
            client = self._worker_client(address=self)
        if self._outdated():
            # A short password needs the gateway that makes guessers wait.
            self._update_gateway(op, api, account)
            self._step(op, "claiming")
        mine, reg, earlier = client, None, self._open()
        fresh = False
        try:
            try:
                self._claim(client, api, printer)
            except GatewayError as exc:
                if exc.cls == "name_used" and not first:
                    raise GatewayError("cloudflare_error", NOT_KNOWN) from exc
                raise
            self._step(op, "writing_credentials")
            cred, there = self._next_version(client)
            newest = client.newest or {}
            fresh = first and not earlier and not newest and there.get("state") == "locked"
            # The cookie key says which login it is: the passkeys belong to it
            # (worker/src/passkeystore.ts). It stays while the login does. The
            # board key stays only if it is sure that it is the one of now.
            same = (
                before is not None
                and (login, password) == (before["login"], before["password"])
                and newest.get("loginId", "") == self._login_id(before)
            )
            kept = same and self._key_of_now(client, there)
            if again and self._replaced(client.newest, again):
                raise GatewayError("cloudflare_error", LOGIN_KEPT)
            sent = {
                "printer": printer,
                "login": login,
                "password": password,
                "cookieKey": before["cookieKey"] if same else records.new_cookie_key(),
                "credVersion": cred,
                "keyVersion": before.get("keyVersion", 0) if kept else 0,
                "install": install,
            }
            if not fresh and not kept:
                sent.update(boardKey=records.new_board_key(), keyVersion=cred)
                mine = self._worker_client(key=sent["boardKey"], address=self)
            self._note_sent(sent, earlier, self._form())
            reg = sent
            try:
                api.put_record(account, name, self._record(reg))
            except GatewayError as exc:
                if exc.cls in ("invalid_token", "insufficient_permission", "rate_limited"):
                    self._not_sent(reg, earlier)  # refused: nothing was written
                    reg = None
                raise
            self._step(op, "waiting_for_version")

            def shows(p):
                return self._shows(p, reg)

            probe = self._wait_probe(mine, shows)
            if probe["claim"].get("owner") is not True:
                self._new_key(api, account, name)
                self._not_sent(reg)
                raise GatewayError("name_taken", field="printerName")
        except GatewayError:
            # If the gateway may have a login, the name can be that one's.
            if fresh and reg is None:
                self._release_quietly(client, printer)
            raise
        self._in_effect(
            reg,
            {
                "cloudflareApiToken": token,
                "remoteAppUser": login,
                "remoteAppPassword": password,
            },
        )
        # What was confirmed is saved and the board dials before the rest of
        # Cloudflare has the record, so a restart in between loses nothing.
        self._step(op, "starting_board")
        if self._board is not None:
            self._board.configure(self.board_config())
        self._close_note()
        self._step(op, "settling")
        self._settle(mine, shows)
        if self._board is not None and self.connection()["state"] in ("not_found", "auth_failed"):
            # It asked a server that lagged behind, and waits up to 30 s now.
            self._board.stop()
            self._resume_board()

    def _key_refused(self, client, api):
        """Whether the gateway has this printer, but with another board key:
        the settings are from a backup that is older than the last new
        password. One answer says it, but not while a server that lags behind
        may refuse a new key of this board, or that of a Lock."""
        lately = self._open() or self._steady() < self._key_since + PROPAGATION_S
        seconds = None if lately or not self.registered_printer() else 0
        try:
            known = self._until_known(client, client.probe, seconds, client.keys * cf.TIMEOUT)
        except GatewayError:
            return False  # the next call says what is wrong
        if known is not None or not client.refused:
            return False
        self._require_listed(api)
        return True

    def _key_of_now(self, client, shown):
        """Whether the key in the settings is sure to be the one of the newest
        login: the gateway answered to it, and `shown`, the record that it
        named, is of that login. A key that was replaced must never come back,
        so not if the gateway or an open change (_open) has a version that may
        have brought another key."""
        newest, noted = client.newest, (self._sent() or {}).get("credVersion", 0)
        known = max(int(self._get("remoteCredVersion", 0) or 0), noted, shown["credVersion"])
        return (
            client.key == self._get("remoteBoardKey")
            and shown.get("loginId") == newest["loginId"]
            and newest["credVersion"] <= known
            and not any(r.get("boardKey") for r in self._open())
        )

    def _new_key(self, api, account, name):
        """A key that the gateway takes, after _key_refused() or in place of a
        login that must not stay there: who has the token may write any record
        of the account. The record is a locked one, without name and login,
        until a Save goes on as always."""
        install, key = self._get("remoteInstallId"), records.new_board_key()
        api.put_record(account, name, records.locked_record(install, key))
        self._store.update({"remoteBoardKey": key})
        self._key_since = self._steady()

    def _record(self, reg):
        """The gateway's record of these credentials."""
        return records.active_record(
            reg["install"],
            reg.get("boardKey") or self._get("remoteBoardKey"),
            reg["printer"],
            reg["login"],
            reg["password"],
            reg["credVersion"],
            cookie_key=reg["cookieKey"],
            key_version=reg.get("keyVersion", 0),
        )

    def _claim(self, client, api, printer):
        """The name is this installation's then."""

        def claim():
            return client.claim(printer)

        if self._until_known(client, claim) is None:
            self._require_listed(api)
            # The record is there: some of Cloudflare's servers still lag.
            if self._until_known(client, claim, PROPAGATION_S - KNOWN_S) is None:
                raise GatewayError("propagation_timeout")

    @classmethod
    def _shows(cls, probe, reg):
        """Whether the gateway answers with the record of these credentials,
        and they are its newest login."""
        mine, claim = probe.get("install") or {}, probe.get("claim")
        newest = newer_login(None, probe.get("newest"))
        return (
            mine.get("state") == "active"
            and mine.get("printer") == reg["printer"]
            and mine.get("credVersion") == reg["credVersion"]
            and isinstance(claim, dict)
            and claim.get("printer") == reg["printer"]
            and newest is not None
            and mine.get("loginId") == newest["loginId"] == cls._login_id(reg)
        )

    @classmethod
    def _arrived(cls, probe, reg):
        """Whether these credentials are in effect on the gateway: _shows(),
        and the name is this printer's."""
        return cls._shows(probe, reg) and probe["claim"].get("owner") is True

    def _in_effect(self, reg, update):
        """Credentials that the gateway confirmed become the registration,
        and their board key this board's. The note stays until the board has
        them, too (_close_note)."""
        if reg.get("boardKey"):
            update = dict(update, remoteBoardKey=reg["boardKey"])
            self._key_since = self._steady()
        try:
            self._write_registration(
                {k: v for k, v in reg.items() if k not in ("form", "boardKey", "same")}
            )
            self._store.update(
                dict(
                    update,
                    remoteRegisteredPrinter=reg["printer"],
                    remoteCredVersion=reg["credVersion"],
                    remotePrinterName=reg["printer"],
                )
            )
        except Exception as exc:
            self._log.error("Remote gateway: the new login could not be saved (%r)", exc)
            raise GatewayError("cloudflare_error", NOT_STORED) from exc

    def _close_note(self):
        note, now = self._sent(), int(self._get("remoteCredVersion", 0) or 0)
        if note is None:
            self._forget_sent()
        else:
            # A later version was used as well. If the gateway may have it,
            # it stays open: a server that lags behind answered for this one.
            # `same`: it is the login of now, and nothing that the user has to
            # save again.
            login = self._login_id(self.registration() or {})
            later = [r for r in self._open() if r["credVersion"] > now]
            for r in later:
                r["same"] = self._login_id(r) == login and not r.get("boardKey")
            self._not_sent(note, later)

    # The cloud and this board cannot change together: after a full disk or a
    # power cut the gateway may have credentials that this board does not know
    # of. They are noted before they are sent, so that their version is never
    # given to others (old cookies and links would count again), and so that
    # the next start can finish the change.
    def _next_version(self, client):
        """One more than every version sent for this installation: the one in
        effect, the noted one, and the gateway's newest, for settings that are
        older than the gateway (a restored backup). And the record that the
        gateway shows. Without it no login is sent: it could get the version of
        another one."""

        def seen():
            try:
                probe = client.probe() or {}
            except GatewayError as exc:
                if exc.cls in ("frozen", "address_not_ready"):
                    raise
                return None
            mine = probe.get("install") or {}
            whole = (
                mine.get("id") == self._get("remoteInstallId")
                and type(mine.get("credVersion")) is int
            )
            return mine if whole else None

        mine = self._until_known(client, seen)
        if mine is None:
            raise GatewayError("propagation_timeout", VERSION_UNKNOWN)
        newest = (client.newest or {}).get("credVersion", 0)
        noted = (self._sent() or {}).get("credVersion", 0)
        known = int(self._get("remoteCredVersion", 0) or 0)
        return max(known, noted, mine["credVersion"], newest) + 1, mine

    # The note: {"install", "credVersion": the highest version used, "open":
    # the credentials that the gateway may have, if this is not known, "older":
    # those of tries before it, which it may have as well}. Each with its board
    # key, if that is not the one in the settings: a gateway that took the
    # record refuses the old key, so no try may be forgotten too early.
    def _note_sent(self, reg, earlier=(), form=None):
        """Before the cloud write. `form`, for a new login: the login and the
        password in the settings then. While they are the same, nobody typed
        others since, and the settings follow the new login (_finish_flow)."""
        try:
            self._write_note(reg, [dict(reg, form=form) if form else reg] + list(earlier))
        except OSError as exc:
            self._log.error("Remote gateway: %s could not be written (%s)", PENDING_FILE, exc)
            raise GatewayError("cloudflare_error", NOT_SAVED) from exc

    def _not_sent(self, reg, still_open=()):
        """The gateway does not have `reg` (any more): its version stays
        used, and what was open before stays open."""
        try:
            self._write_note(reg, still_open)
        except OSError as exc:
            self._log.warning("Remote gateway: %s was not updated (%s)", PENDING_FILE, exc)

    def _write_note(self, reg, still_open):
        note = {"install": reg["install"], "credVersion": reg["credVersion"]}
        if still_open:
            note["open"], older = still_open[0], still_open[1:OPEN_MAX]
            if older:
                note["older"] = older
        self._write_private(PENDING_FILE, note)

    def _sent(self):
        """The note, or None when this board's settings have its version or
        a newer one."""
        try:
            with open(os.path.join(self._run_dir, PENDING_FILE)) as fh:
                note = json.load(fh)
        except (OSError, ValueError, TypeError):
            return None
        if (
            not isinstance(note, dict)
            or note.get("install") != self._get("remoteInstallId")
            or type(note.get("credVersion")) is not int
            or note["credVersion"] <= int(self._get("remoteCredVersion", 0) or 0)
        ):
            return None
        return note

    def _open(self):
        """The credentials that the gateway may have and this board has not
        in effect, the newest first."""
        note = self._sent() or {}
        return [note["open"]] + (note.get("older") or []) if note.get("open") else []

    def _forget_sent(self):
        try:
            os.unlink(os.path.join(self._run_dir, PENDING_FILE))
        except OSError:
            pass  # not there, or worthless by its version (_sent)

    def _finish_sent(self, client=None, probe=None):
        """A register that this board did not see to its end: when the gateway
        has those credentials, they are the ones in effect. The same for those
        that this board has, with the version that the gateway has them with (a
        restored backup). Without `probe`, an answer to `client`, the gateway is
        asked until it shows them (at the start)."""
        tries, reg = self._open(), self.registration()
        logins = tries or ([reg] if reg and probe else [])
        if not logins or self.gateway_state() != "locked":
            return
        if self._identity_in_question() and not self._made_here():
            return
        client, found = client or self._worker_client(), []

        def shown(answer):
            seen = (self._there(client, answer, login) for login in logins)
            found.append(next(filter(None, seen), None))
            return found[-1] is not None

        try:
            if not (self._wait_probe(client, shown) if probe is None else shown(probe)):
                return
            with self._lock:
                if self._op is not None and self._op["status"] == "running":
                    return  # it settles this, and it writes the same files
                if self._is_registered(found[-1]):
                    return
                op = self._new_op("register")
        except (GatewayError, OSError) as exc:
            # No answer, or a newer login.
            self._log.info("Remote gateway: an unfinished change stays open (%s)", exc)
            return

        def finish(op):
            if (self._open(), self.registration()) == (tries, reg):
                self._finish_flow(op, found[-1])  # else another operation was faster

        self._execute(op, finish)

    def _finish_flow(self, op, there):
        update = {}
        if there.get("form") == self._form():
            update.update(remoteAppUser=there["login"], remoteAppPassword=there["password"])
        if not self._open():
            self._note_sent(there)  # a power cut before the settings are saved
        self._in_effect(there, update)
        self._step(op, "starting_board")
        if self._board is not None:
            self._board.configure(self.board_config())
        self._close_note()

    def tend(self):
        """Every few seconds while remote access is on: what a board can repair
        without the user. While it is connected, nothing is asked."""
        self._tend_change()
        self._tend_subdomain()

    def _tend_subdomain(self):
        """A change of the subdomain at Cloudflare gives every printer of the
        account a new address, but only the page of one printer hears of it. The
        others lose their gateway, and look here with the saved token."""
        state, now = self.connection()["state"], self._steady()
        paused, self._tended = now - self._tended > TENDED_S, now
        if state in NOT_LOST:
            self._lost = self._lost and state == "offline"  # the board program starts again
            return
        if paused or not self._lost:
            self._lost, self._looks, self._look_next = True, 0, now + LOST_S
        token = self._get("cloudflareApiToken").strip()
        if (
            now < self._look_next
            or token == self._useless_token
            or self.gateway_state() != "locked"
            or (self.op() or {}).get("status") == "running"
        ):
            return
        self._look_next = now + LOST_S
        self._spawn(lambda: self._find_subdomain(token))

    def _find_subdomain(self, token):
        """Without an operation, so that the page shows nothing if it is the same."""
        try:
            api = self._api(token)
            account = self._get("cloudflareAccountId") or api.account()
            api.verify(account)
            problem = None
            if self._check_subdomain(api, account) != self._get("remoteSubdomain"):
                done = self.check_subdomain()
                if done["ok"]:
                    self._looks = 0
                    return
                problem = done["error"]["class"]
        except GatewayError as exc:
            problem = exc.cls
        if problem in ("network", "busy"):
            return  # again after LOST_S
        if problem in TOKEN_REFUSED:
            self._useless_token = token
            self._log.warning(
                "Remote gateway: this board cannot reach its gateway. It cannot see if the "
                "subdomain changed, because %s. It looks again when another token is saved.",
                "Cloudflare refused the saved API token (%s)" % problem
                if token
                else "no Cloudflare API token is saved",
            )
            return
        pause = LOOK_AGAIN_S[min(self._looks, len(LOOK_AGAIN_S) - 1)]
        self._looks, self._look_next = self._looks + 1, self._steady() + pause
        self._log.info(
            "Remote gateway: this board cannot reach its gateway, and %s. It looks again in "
            "%d minutes.",
            "the subdomain did not change" if problem is None else "the look for a new "
            "subdomain failed (%s)" % problem,
            pause // 60,
        )

    def _tend_change(self):
        """A gateway that refuses this board's key, or does not know its name,
        while there is a note has the noted change: it is finished here, because
        nobody may be at home to open the settings. For all others nothing is
        read or asked."""
        noted = os.path.exists(os.path.join(self._run_dir, PENDING_FILE))
        if not noted or self.connection()["state"] not in ("auth_failed", "not_found"):
            self._tend_pause = self._tend_next = 0
            return
        now = self._steady()
        if now < self._tend_next or (self.op() or {}).get("status") == "running":
            return
        self._tend_pause = min(TEND_MAX_S, max(TEND_MIN_S, 2 * self._tend_pause))
        self._tend_next = now + self._tend_pause
        self._spawn(self._tend)

    def _tend(self):
        try:
            if self._open():
                client = self._worker_client()
                self._finish_sent(client, client.probe() or {})
            elif self._sent() is None:
                with self._lock:
                    op = self._new_op("register")
                self._execute(op, self._store_again)
        except GatewayError as exc:
            self._log.info("Remote gateway: an unfinished change stays open (%s)", exc.cls)

    def _store_again(self, op):
        """The settings have the change in memory, but a full disk kept them
        or the board's gateway.json from being written."""
        self._step(op, "starting_board")
        try:
            self._store.update({"remoteBoardKey": self._get("remoteBoardKey")})
            if self._board is not None:
                self._board.configure(self.board_config())
        except Exception as exc:
            self._log.error("Remote gateway: the new login could not be saved (%r)", exc)
            raise GatewayError("cloudflare_error", NOT_STORED) from exc
        self._close_note()

    def _release_quietly(self, client, printer, forget=False):
        def release():
            return client.release(printer, forget)

        try:
            # One answer is enough, and a slow line may take its time for it.
            self._until_known(client, release, RELEASE_S, cf.TIMEOUT)
        except GatewayError as exc:
            self._log.info(
                "Remote gateway: releasing the name failed (%s); it lapses by itself", exc.cls
            )

    def _write_registration(self, reg):
        self._write_private(REGISTRATION_FILE, reg)

    def _write_private(self, name, data):
        os.makedirs(self._run_dir, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._run_dir, prefix=".registration-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh)
                fh.flush()
                os.fsync(fh.fileno())  # a power cut after the cloud write must not lose it
            os.chmod(tmp, 0o600)
            os.replace(tmp, os.path.join(self._run_dir, name))
        except OSError:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def save_needs_register(self):
        """After a settings Save: whether the saved printer name, login or
        password differ from the credentials in effect while locked, or what
        is in effect is not known (_open)."""
        if self.gateway_state() != "locked":
            return False
        printer = self._name()
        login = (self._get("remoteAppUser") or "").strip()
        password = (self._get("remoteAppPassword") or "").strip()
        if not printer and not login and not password:
            return False
        reg = self.registration()
        if reg is None:
            # The name can be typed and saved before Lock; the login and the
            # password come after it.
            return bool(printer and login and password)
        saved = (printer, login, password)
        if saved != (reg["printer"], reg["login"], reg["password"]):
            return True
        return any(not r.get("same") for r in self._open())

    # --------------------------------------------------------------- Test
    @staticmethod
    def _limit_reached(checks, check):
        """The Test's result when Cloudflare answers and not the printer's
        object; `check` is the one that could not be made."""
        return {
            "ok": False,
            "state": "unavailable",
            "checks": checks + [{"id": check, "ok": False, "detail": "not checked"}],
            "message": "The gateway cannot work now. Cloudflare's free limit for today is "
            "probably used up. It starts again at midnight UTC.",
        }

    def test(self, remote_enabled):
        """POST /remote/fixed/test; read-only."""
        printer = self.registered_printer()
        reg = self.registration()
        origin = self._get("remoteWorkerUrl")
        if not printer or not reg or not origin:
            return {
                "ok": False,
                "state": "not_registered",
                "checks": [],
                "message": "Save this printer first.",
            }
        url = origin + "/"
        realm = 'realm="PiNozCam %s"' % printer
        checks = []
        not_found = {
            "ok": False,
            "state": "not_found",
            "message": NOT_KNOWN,
            "checks": [{"id": "anonymous_refused", "ok": False, "detail": "no such address"}],
        }

        def no_answer(check):
            """The gateway gave none: it is only the board's internet
            connection if nothing else at Cloudflare answers, too."""
            why = self._why_unreached()
            states = {"address_not_ready": "preparing", "gateway_unreachable": "unreached"}
            self._watch_address()
            return {
                "ok": False,
                "state": states.get(why.cls, "network"),
                "message": why.message,
                "checks": checks + [{"id": check, "ok": False, "detail": "no answer"}],
            }

        def get(auth):
            """One GET, asked again while the answer is one a server with an
            older version gives (no such printer, another login) or
            Cloudflare's own error: only what stays is the result."""
            headers = {"User-Agent": self._ua}
            if auth:
                headers["Authorization"] = "Basic " + base64.b64encode(
                    ("%s:%s" % (reg["login"], reg["password"])).encode("utf-8")
                ).decode("ascii")
            for left in range(TEST_TRIES - 1, -1, -1):
                status, got, body = self._transport("GET", url, headers, None, 20)
                old = (
                    status == 404
                    or (
                        status == 401
                        and (auth or realm not in (got.get("www-authenticate") or ""))
                    )
                    or (status >= 500 and not got.get("x-pinozcam-state"))
                ) and not got.get("x-pinozcam-install")
                if not old or not left:
                    return status, got, body
                self._sleep(SETTLE_POLL_S)

        try:
            status, headers, body = get(False)
        except cf.TransportError:
            return no_answer("anonymous_refused")
        asks = headers.get("www-authenticate") or ""
        if (
            'realm="PiNozCam ' in asks
            or headers.get("x-pinozcam-state")
            or (status == 404 and body == NOT_FOUND)
        ):
            if self.address_works() and remote_enabled:
                self._await_link()
        elif status != 429 and self._address_age() is not None:
            return no_answer("anonymous_refused")  # Cloudflare's own answer
        if status == 404 and not headers.get("x-pinozcam-install"):
            if self._board is not None and self.connection()["state"] == "online":
                # An open link outlives a deleted Worker: a new one learns it.
                self._board.stop()
                self._resume_board()
            return not_found
        if 'realm="PiNozCam ' in asks and realm not in asks:
            return not_found  # it is another board's
        if status == 429:
            # The Worker answers a request without a login with 401. Only
            # Cloudflare itself gives this: the free limit of the day.
            return self._limit_reached([], "anonymous_refused")
        anon = status == 401 and realm in asks
        checks.append(
            {
                "id": "anonymous_refused",
                "ok": anon,
                "detail": "401" if anon else "answered %d without a password" % status,
            }
        )
        try:
            status, headers, _ = get(True)
        except cf.TransportError:
            return no_answer("credentials_accepted")
        if status == 429 and not headers.get("x-pinozcam-install"):
            # Wrong passwords from this home's address (worker/src/guard.ts).
            left = headers.get("retry-after") or ""
            checks.append(
                {
                    "id": "credentials_accepted",
                    "ok": False,
                    "detail": "not checked, try again in %d min" % -(-int(left) // 60)
                    if left.isdigit()
                    else "not checked, try again later",
                }
            )
            return {
                "ok": False,
                "state": "waiting",
                "checks": checks,
                "message": "Too many wrong passwords came from this network.",
            }
        if status == 503 and headers.get("x-pinozcam-state") == "unavailable":
            # The printer's object did not answer (worker/src/responses.ts). It says the same
            # for a wrong login.
            return self._limit_reached(checks, "credentials_accepted")
        accepted = status != 401
        checks.append(
            {
                "id": "credentials_accepted",
                "ok": accepted,
                "detail": "accepted" if accepted else "the saved login was refused",
            }
        )
        if not accepted:
            return {
                "ok": False,
                "state": "auth_failed",
                "checks": checks,
                "message": "The gateway refused this printer's saved login.",
            }
        identity = headers.get("x-pinozcam-install") == reg["install"]
        if headers.get("x-pinozcam-install") and not identity:
            return not_found
        if identity and self.connection()["state"] == "duplicate":
            # The same install ID answers, but from the board that took this
            # one's link over (a cloned SD card, a restored backup).
            checks.append(
                {
                    "id": "board_identity",
                    "ok": False,
                    "detail": "another board with the same identity",
                }
            )
            return {
                "ok": False,
                "state": "conflict",
                "checks": checks,
                "message": "Another board with this printer's identity is connected "
                "instead of this one.",
            }
        checks.append(
            {
                "id": "board_identity",
                "ok": identity,
                "detail": "this installation" if identity else "another installation answered",
            }
        )
        gw_state = headers.get("x-pinozcam-state")
        if status == 503 and gw_state in ("off", "offline", "unreachable", "conflict"):
            if not remote_enabled:
                gw_state = "off"
            checks.append(
                {
                    "id": "octoprint",
                    "ok": False,
                    "detail": "not checked, remote access is off"
                    if gw_state == "off"
                    else gw_state,
                }
            )
            message = {
                "off": "Configured; remote access is off.",
                "offline": "Configured, but this board is not connected to the gateway.",
                "unreachable": "The board is connected, but OctoPrint did not answer it.",
                "conflict": "Another installation holds this printer name.",
            }[gw_state]
            return {"ok": False, "state": gw_state, "checks": checks, "message": message}
        octo = status in (200, 302)
        checks.append({"id": "octoprint", "ok": octo, "detail": "HTTP %d" % status})
        good = anon and identity and octo
        return {
            "ok": good,
            "state": "online" if good else "offline",
            "checks": checks,
            "message": "Works: the password is required, and the saved one reaches OctoPrint."
            if good
            else "The gateway answered, but not as expected.",
        }

    def _await_link(self):
        end = self._steady() + LINK_S
        while self.connection()["state"] != "online" and self._steady() < end:
            self._sleep(1)

    # ------------------------------------------------------------- Unlock
    def unlock_plan(self, token=None):
        """POST /remote/gateway/unlock with the scope "plan": what Unlock
        would remove. Its planId comes back with the answer (start_unlock)."""
        self._refuse_in_question()
        token = self._token(token, "unlock")
        if self.gateway_state() == "unlocked":
            raise _request_error("not_locked", NOT_LOCKED)
        with self._lock:
            if self._op is not None and self._op["status"] == "running":
                raise _request_error("busy")
        # Read before the calls: if another page locks this board anew while
        # they run, the answer is about the registration of before.
        own = self._get("remoteInstallId")
        plan, account = self._plan(self._api(token), own)
        plan["planId"] = self._ask("unlock", account, plan["workerName"], own)
        return plan

    def _same_board(self, asked, account, name):
        """Fails if the question was about another gateway or registration:
        another page can have locked this board anew meanwhile."""
        now = "unlock", account, name, self._get("remoteInstallId")
        if asked is not None and asked != now:
            raise GatewayError("question_old", LOCK_AGAIN)

    def _gateway(self, api):
        """(account, Worker name, WorkerInfo) for a flow that removes
        something. The Worker is only gone when calls 4 and 5 both say so."""
        account = api.account()
        api.verify(account)
        bound = self._get("cloudflareAccountId")
        if bound and account != bound:
            raise GatewayError("wrong_account")
        name = self.gateway_name()
        info = api.worker(account, name)
        self._require(info)
        if info.kind == "absent" and api.installs(account, name) is not None:
            raise GatewayError("cloudflare_error", cf.LIST_INCOMPLETE)
        return account, name, info

    @staticmethod
    def _whole(installs, info):
        """The installations on our Worker, from calls 5 and 4. No list, or
        one without an installation that the Worker's settings name, does not
        say whether another board would lose the gateway."""
        if installs is None or set(info.installs) - set(installs):
            raise GatewayError("cloudflare_error", cf.LIST_INCOMPLETE)
        return frozenset(installs)

    def _plan(self, api, own):
        account, name, info = self._gateway(api)
        present = info.kind == "ours"
        installs = self._whole(api.installs(account, name), info) if present else ()
        return (
            {
                "workerName": name,
                "workerPresent": present,
                "listed": own in installs,
                "canRemoveWorker": set(installs) == {own},
            },
            account,
        )

    def start_unlock(self, scope, token=None, plan=None):
        """POST /remote/gateway/unlock: remove the gateway ("worker"), or only
        this printer's record in it ("printer"), for a gateway that cannot be
        removed. `plan`: the planId of the question the user answered. It counts
        only for the gateway and the registration that it was about."""
        if scope not in ("printer", "worker"):
            raise _request_error(
                "name_invalid", "Unknown Unlock scope.", field="scope", problem="unknown"
            )
        self._refuse_in_question()
        token = self._token(token, "unlock")
        if self.gateway_state() == "unlocked":
            raise _request_error("not_locked", NOT_LOCKED)
        flow = self._unlock_printer if scope == "printer" else self._unlock_worker
        return self._start_answer(
            "unlock",
            plan,
            lambda op, asked: flow(op, token, asked),
            _request_error("question_old", PLAN_OLD),
        )

    def _only_this_board(self, installs):
        """Fails if the gateway has the record of another board: that one would
        lose it."""
        if set(installs) - {self._get("remoteInstallId")}:
            raise GatewayError("not_alone")

    def _resume_board(self):
        if self._board is not None and self.registered_printer():
            self._board.resume()

    def _unconfirmed(self, token):
        """Persisted before a removal step: if it does not finish, the
        state says so and the install ID, key and token stay for a retry."""
        self._store.update(
            {"remoteGatewayState": "remove_unconfirmed", "cloudflareApiToken": token}
        )

    def _unlock_printer(self, op, token, asked):
        api = self._api(token)
        self._step(op, "checking_account")
        account, name, info = self._gateway(api)
        self._same_board(asked, account, name)
        install, before = self._get("remoteInstallId"), self._get("remoteGatewayState")
        self._step(op, "removing_printer")
        try:
            if info.kind == "ours":
                self._unconfirmed(token)
            if self._board is not None:
                self._board.stop()
        except Exception as exc:
            self._undo_unlock(before)
            if isinstance(exc, OSError):
                raise GatewayError("cloudflare_error", NOT_SAVED) from exc
            raise
        if info.kind == "ours":
            client = self._worker_client()
            if before == "remove_unconfirmed":
                # The gateway can still be frozen for a removal that broke off,
                # and then nobody can lock to the empty one.
                self._or_log("the freeze lapses by itself", client.unfreeze)
            printer = self._get("remoteRegisteredPrinter") or self._name()
            if names.is_printer_name(printer):
                self._release_quietly(client, printer, forget=True)
            try:
                api.delete_record(account, name, install)
                left = api.installs(account, name)
                # No list confirms the removal only with the Worker gone, too.
                unread = left is None and api.worker(account, name).kind != "absent"
            except GatewayError as exc:
                raise GatewayError("removal_unconfirmed", codes=exc.codes, cause=exc.cls) from exc
            if unread or (left is not None and install in left):
                raise GatewayError(
                    "removal_unconfirmed", cause="no_list" if unread else "still_listed"
                )
        self._clear(token)

    def _freeze(self, client):
        """Freeze the gateway; until when (self._steady) that holds at least.
        It counts from before the question: the answer can take long."""
        asked = []

        def freeze():
            asked.append(self._steady())
            return client.freeze()

        # A late answer counts here: the time that is left of the freeze says enough.
        if self._until_known(client, freeze, each=FREEZE_S) is None:
            raise GatewayError("cloudflare_error", NOT_ANSWERED)
        return asked[-1] + FREEZE_S

    def _still_frozen(self, until):
        """The freeze can end before the Worker is gone, and a printer that
        joins then would lose it. So the time is asked after every wait of
        this board."""
        if until - self._steady() < FREEZE_RESERVE_S:
            raise _FreezeEnds()

    def _undo_unlock(self, before, client=None):
        """Nothing was deleted: this printer goes on, and with `client` the
        freeze ends. An error in one step does not stop the next one: after
        an error of the disk the settings have the state at least in memory."""

        def state():
            if self._get("remoteGatewayState") != before:
                self._store.update({"remoteGatewayState": before})

        steps = [("the state was not saved", state), ("no connection", self._resume_board)]
        if client is not None:
            steps.insert(1, ("the freeze lapses by itself", client.unfreeze))
        for problem, step in steps:
            self._or_log("Unlock broke off, " + problem, step)

    def _or_log(self, problem, step):
        try:
            step()
        except Exception as exc:  # noqa: BLE001
            self._log.warning(
                "Remote gateway: %s (%s)", problem, getattr(exc, "cls", None) or type(exc).__name__
            )

    def _unlock_worker(self, op, token, asked):
        api = self._api(token)
        self._step(op, "checking_account")
        plan, account = self._plan(api, self._get("remoteInstallId"))
        name = plan["workerName"]
        self._same_board(asked, account, name)
        if not plan["workerPresent"]:
            self._clear(token)  # already gone (a retry after an unconfirmed removal)
            return
        if not plan["listed"]:
            raise GatewayError("cloudflare_error", NOT_LISTED)
        if not plan["canRemoveWorker"]:
            raise GatewayError("not_alone")
        client, before = self._worker_client(), self._get("remoteGatewayState")
        until, sent = None, []

        def ready():
            self._still_frozen(until)
            sent.append(True)

        try:
            for tries_left in reversed(range(FREEZE_TRIES)):
                self._step(op, "freezing")
                until = self._freeze(client)
                if self._board is not None:
                    self._board.stop()
                self._sleep(FREEZE_WAIT_S)
                # The authoritative list and the deployed version, read again
                # after the freeze: a newcomer, or a newer plugin that took the
                # Worker over meanwhile, keeps it.
                installs = api.installs(account, name)
                again = api.worker(account, name)
                if again.kind != "ours":
                    self._require(again)
                    raise GatewayError("removal_unconfirmed", cause="worker_changed")
                self._same_board(asked, account, name)
                self._only_this_board(self._whole(installs, again))
                self._step(op, "removing_worker")
                self._unconfirmed(token)
                try:
                    api.delete_worker(account, name, ready)
                    break
                except _FreezeEnds as exc:
                    if not tries_left:
                        raise GatewayError("cloudflare_error", TOO_SLOW) from exc
                self._store.update({"remoteGatewayState": before})
                self._log.info("Remote gateway: the last check took long; freezing again")
            info = api.worker(account, name)
        except Exception as exc:
            if not sent:
                self._undo_unlock(before, client)
                if isinstance(exc, OSError):
                    raise GatewayError("cloudflare_error", NOT_SAVED) from exc
            if not sent or not isinstance(exc, GatewayError):
                raise
            raise GatewayError("removal_unconfirmed", codes=exc.codes, cause=exc.cls) from exc
        if info.kind != "absent":
            raise GatewayError("removal_unconfirmed", cause="still_present")
        self._clear(token)

    def _clear(self, token, why="gateway unlocked"):
        """The local binding goes; account ID, subdomain and the printer's name
        stay."""
        if self._board is not None:
            self._board.configure(None)
        try:
            os.unlink(os.path.join(self._run_dir, REGISTRATION_FILE))
        except OSError:
            pass
        self._forget_sent()
        self._switch_off(why)
        self._store.update(
            {
                "remoteInstallId": "",
                "remoteBoardKey": "",
                "remoteMachine": "",
                "remoteRegisteredPrinter": "",
                "remoteCredVersion": 0,
                "remoteWorkerName": "",
                "remoteWorkerUrl": "",
                "remoteGatewayBuild": 0,
                "remoteGatewayVersion": "",
                "remoteNewAddress": "",
                "remoteGatewayState": "unlocked",
                "cloudflareApiToken": token,
            }
        )

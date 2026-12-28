"""Control-plane flows of the shared gateway: Lock, Subdomain / Update, Save
credentials (register), Test, and Unlock with deletion protection, plus the
state object the settings page shows.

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
write, remove_unconfirmed before a removal) and are idempotent when run
again with the same install ID. Tokens and passwords are never logged.
Pure standard library, no OctoPrint imports.
"""

import base64
import json
import logging
import os
import re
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
FREEZE_WAIT_S = 20  # in-flight Locks finish or hit the freeze
JOINED = "Another printer has joined this gateway in the meantime. Press Unlock again."
# Cloudflare brings a change to its servers one by one: for about half a
# minute after the first request that sees it, others are still answered by
# the version before.
SETTLE_POLL_S = 1
SETTLE_S = 10  # no old answer for this long: the change is everywhere
SETTLE_MAX_S = 60  # then the flow ends anyway; the change itself was confirmed
# How long the gateway may still not know an installation it answered before.
KNOWN_S = 30
RELEASE_S = 6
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
_INSTALL = re.compile(r"[0-9a-f]{32}\Z")
_BOARD_KEY = re.compile(r"[A-Za-z0-9_-]{43}\Z")
# Problems that make a Save fail before any cloud call.
FIELD_STATUS = {
    "name_invalid": 400,
    "invalid_token": 400,
    "busy": 409,
    "not_locked": 409,
    "copied_installation": 409,
}
NOT_LOCKED = "Lock the gateway first."


def http_status(exc):
    """The HTTP status a plugin endpoint answers a refused request with;
    200 for a classified cloud failure (the body says ok: false)."""
    if exc.cls == "name_invalid" and exc.extra.get("problem") == "rename_not_supported":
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


class WorkerClient(object):
    """The Worker's management endpoints, authenticated with this
    installation's board key. Never sees the Cloudflare token."""

    def __init__(self, origin, install_id, board_key, transport, user_agent):
        self._origin = origin
        self._install = install_id
        self._key = board_key
        self._transport = transport
        self._ua = user_agent

    def __repr__(self):
        return "WorkerClient(%s, <key>)" % self._origin

    def _call(self, method, endpoint, body=None):
        headers = {
            "Authorization": "Bearer " + self._key,
            "X-PiNozCam-Install": self._install,
            "User-Agent": self._ua,
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            status, _h, raw = self._transport(
                method, "%s/__pz/v2/%s" % (self._origin, endpoint), headers, data, cf.TIMEOUT
            )
        except cf.TransportError as exc:
            raise GatewayError("network") from exc
        try:
            answer = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            answer = {}
        if status == 423:
            raise GatewayError("frozen")
        if status == 429:
            raise GatewayError("rate_limited")
        return status, answer if isinstance(answer, dict) else {}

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

    def release(self, printer):
        """Whether this call released the name; None when the Worker does
        not know this installation."""
        status, answer = self._call("POST", "release", {"printer": printer})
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
                "shared",
                "Another printer is removing or changing this gateway right now; "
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
        spawn=None,
        machine_facts=machine.facts,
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
        self._spawn = spawn or (
            lambda fn: threading.Thread(target=fn, name="pinozcam-gateway-op", daemon=True).start()
        )
        self._lock = threading.Lock()
        self._op = None
        self._seq = 0
        self._subdomain_state = None  # "present" / "required" from the last check
        self._machine_facts = machine_facts
        # Read once: a board's hardware ids do not change while it runs.
        self._facts = None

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

    def _refuse_in_question(self):
        if self._identity_in_question():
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
        {"printer", "login", "password", "credVersion", "install"}, or None."""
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
        config = self.board_config()
        if config is not None and self._board is not None:
            self._board.configure(config)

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
        info = {
            "state": "registered" if printer else "none",
            "name": printer or self._get("remotePrinterName"),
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
            info["address"] = names.printer_address(origin, printer)
            if reg:
                info["appAddress"] = names.app_address(
                    origin, printer, reg["login"], reg["password"]
                )
        return {
            "ok": True,
            "gateway": {
                "state": gw,
                "workerName": self._get("remoteWorkerName") or "pinozcam",
                "subdomain": subdomain if sub_state == "present" else "",
                "subdomainState": sub_state,
                "origin": origin,
                "tokenSaved": bool(self._get("cloudflareApiToken").strip()),
                "build": {"deployed": deployed[0] or None, "bundled": bundled[0]},
                "version": {"deployed": deployed[1], "bundled": bundled[1]},
                "outdated": gw == "locked" and self._outdated(),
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

    def _deployed(self):
        """(build, version) of the gateway, as this board saw it last."""
        return int(self._get("remoteGatewayBuild", 0) or 0), self._get(
            "remoteGatewayVersion"
        ) or ""

    def look(self):
        """The Remote Control settings were opened: asks the gateway in the
        background which version it has, because another board may have
        updated it. One request with this board's key, no token; a newer one
        is stored and pushed to the open pages."""
        if self.gateway_state() == "locked":
            self._spawn(self._look)

    def _look(self):
        try:
            probe = self._worker_client().probe() or {}
        except GatewayError:
            return
        seen = probe.get("build"), probe.get("version") or ""
        # Never an older one: a server that has not got the update yet.
        if (
            type(seen[0]) is int
            and self.gateway_state() == "locked"
            and cf.newer(seen, self._deployed())
        ):
            self._store.update({"remoteGatewayBuild": seen[0], "remoteGatewayVersion": seen[1]})
            self._notify({"op": self.op(), "connection": self.connection()})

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
        try:
            self._notify({"op": dict(op), "connection": self.connection()})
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
            result = flow(op)
        except GatewayError as exc:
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
        """(install ID, board key), generated and persisted before the first
        cloud write and kept across retries. A new installation always gets
        a new key: a key is never reused, nor is one that an unfinished
        Lock left on another board's card."""
        install, key = self._get("remoteInstallId"), self._get("remoteBoardKey")
        if not _INSTALL.match(install or "") or not _BOARD_KEY.match(key or "") or self.copied():
            install, key = records.new_install_id(), records.new_board_key()
            update = {"remoteInstallId": install, "remoteBoardKey": key}
            bound = machine.dump(self._this_machine(install))
            if bound or self._get("remoteMachine"):
                update["remoteMachine"] = bound
            self._store.update(update)
        else:
            self._remember_machine()
        return install, key

    def _worker_client(self, origin=None):
        return WorkerClient(
            origin or self._get("remoteWorkerUrl"),
            self._get("remoteInstallId"),
            self._get("remoteBoardKey"),
            self._transport,
            self._ua,
        )

    def _wait_probe(self, client, done):
        """Probe every POLL_S until done(probe) or PROPAGATION_S passed.
        A network error (a new workers.dev name resolving) or a 404 (the
        record not out yet) waits; a freeze or any other error ends it."""
        deadline = self._clock() + PROPAGATION_S
        while True:
            try:
                probe = client.probe()
                if (
                    probe is not None
                    and probe.get("protocol") == cf.SUPPORTED_PROTOCOL
                    and done(probe)
                ):
                    return probe
            except GatewayError as exc:
                if exc.cls != "network":
                    raise
            if self._clock() >= deadline:
                raise GatewayError("propagation_timeout")
            self._sleep(POLL_S)

    def _until_known(self, call, seconds=KNOWN_S):
        """The answer of a WorkerClient call; None, the gateway does not know
        this installation, only counts when it stays None: right after a
        Lock or Save a server may still run the version before it."""
        deadline = self._clock() + seconds
        while True:
            answer = call()
            if answer is not None or self._clock() >= deadline:
                return answer
            self._sleep(SETTLE_POLL_S)

    def _settle(self, client, done):
        """After the first probe that shows a new record: until SETTLE_S pass
        without an answer from the version before it. At that first probe a
        third of the requests still get a 404 for the new printer, or a 401
        for the new password. Never fails the flow."""
        end, clean = self._clock() + SETTLE_MAX_S, None
        while self._clock() < end:
            self._sleep(SETTLE_POLL_S)
            try:
                probe = client.probe()
                good = probe is not None and done(probe)
            except GatewayError:
                good = False
            if not good:
                clean = None
            elif clean is None:
                clean = self._clock()
            elif self._clock() - clean >= SETTLE_S:
                return
        self._log.info(
            "Remote gateway: some of Cloudflare's servers may still answer with the version before"
        )

    def _require(self, info):
        """Fail unless call 4 found our own (protocol 2) Worker or none."""
        if info.kind == "legacy":
            raise GatewayError("legacy_worker")
        if info.kind == "foreign":
            raise GatewayError("foreign_worker")
        if info.kind == "newer":
            raise GatewayError("gateway_newer")

    # --------------------------------------------------------------- Lock
    def start_lock(self, token=None):
        """POST /remote/gateway/lock. The token stays saved from then on: a
        changed login, an upgrade of the gateway, the usage and Unlock need
        it."""
        self._refuse_in_question()
        token = self._token(token, "lock the gateway")
        if self.gateway_state() != "unlocked":
            raise _request_error("busy", "The gateway is already locked here; Unlock it first.")
        return self._start("lock", lambda op: self._lock_flow(op, token))

    def _lock_flow(self, op, token):
        protocol, build, version, script = self._versions()
        install, key = self._identity()
        api = self._api(token)
        self._step(op, "checking_account")
        account = api.account()
        api.verify(account)
        self._step(op, "checking_subdomain")
        subdomain = self._check_subdomain(api, account)
        name = self._get("remoteWorkerName") or "pinozcam"
        info = api.worker(account, name)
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
        elif info.kind == "ours":
            self._step(op, "connecting_existing")
            installs = api.installs(account, name) or []
            if install not in installs and len(installs) >= cf.MAX_INSTALLS:
                raise GatewayError("gateway_full")
            deployed = self._upgrade(api, account, name, info)
            # Idempotent: an earlier Lock may have uploaded and then lost
            # the connection before the route was enabled.
            api.enable_workers_dev(account, name)
            api.put_record(account, name, locked)
        else:
            self._require(info)
        origin = names.gateway_origin(name, subdomain)
        self._step(op, "verifying")
        self._wait_probe(
            self._worker_client(origin), lambda p: (p.get("install") or {}).get("id") == install
        )
        self._store.update(
            {
                "cloudflareAccountId": account,
                "remoteSubdomain": subdomain,
                "remoteWorkerUrl": origin,
                "remoteWorkerName": name,
                "remoteGatewayBuild": deployed[0],
                "remoteGatewayVersion": deployed[1],
                "remoteGatewayState": "locked",
                "remoteRegisteredPrinter": "",
                "remoteCredVersion": 0,
                "cloudflareApiToken": token,
            }
        )

    def _upgrade(self, api, account, name, info):
        """This plugin's bundle over our own Worker if that one is older;
        every record stays. The (build, version) deployed then."""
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
        plugin comes with. Every printer on it stays as it is."""
        self._refuse_in_question()
        if self.gateway_state() != "locked":
            raise _request_error("not_locked", NOT_LOCKED)
        token = self._token(token, "update the gateway")
        return self._start("upgrade", lambda op: self._upgrade_flow(op, token))

    def _upgrade_flow(self, op, token):
        api = self._api(token)
        self._step(op, "checking_account")
        account = api.account()
        api.verify(account)
        bound = self._get("cloudflareAccountId")
        if bound and account != bound:
            raise GatewayError("wrong_account")
        self._update_gateway(op, api, account)
        self._store.update({"cloudflareApiToken": token})

    def _update_gateway(self, op, api, account):
        name = self._get("remoteWorkerName") or "pinozcam"
        self._step(op, "upgrading")
        info = api.worker(account, name)
        if info.kind == "absent":
            raise GatewayError(
                "cloudflare_error", "The gateway Worker is no longer in this account."
            )
        self._require(info)
        deployed = self._upgrade(api, account, name, info)
        self._step(op, "verifying")
        self._wait_probe(
            self._worker_client(),
            lambda p: not cf.newer(deployed, (p.get("build"), p.get("version"))),
        )
        self._store.update(
            {"remoteGatewayBuild": deployed[0], "remoteGatewayVersion": deployed[1]}
        )

    def _check_subdomain(self, api, account):
        try:
            subdomain = api.subdomain(account)
        except GatewayError as exc:
            if exc.cls == "subdomain_required":
                self._subdomain_state = "required"
            raise
        self._subdomain_state = "present"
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
            name = self._get("remoteWorkerName") or "pinozcam"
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
            if config is not None and self._board is not None:
                self._step(op, "starting_board")
                self._board.configure(config, restart=True)
        elif gw == "unlocked":
            self._store.update({"remoteSubdomain": subdomain})
        return {
            "ok": True,
            "subdomain": subdomain,
            "subdomainState": "present",
            "changed": changed,
        }

    # ----------------------------------------------------------- register
    def start_register(self, printer, login, password, token=None):
        """POST /remote/gateway/credentials and a Save that changed them.
        Everything is validated before any cloud call."""
        self._refuse_in_question()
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
        current = self.registered_printer()
        if current and printer != current:
            raise _request_error(
                "name_invalid",
                "The name of a saved printer is changed with its Rename button.",
                field="printerName",
                problem="rename_not_supported",
            )
        token = self._token(token, "save this printer")
        return self._start(
            "register", lambda op: self._register_flow(op, printer, login, password, token)
        )

    def start_rename(self, printer, token=None):
        """POST /remote/gateway/rename: the saved printer gets another name,
        and so another address. Its login and password stay."""
        self._refuse_in_question()
        printer = names.normalize_printer_name(printer or "")
        problem = names.printer_name_problem(printer)
        if problem:
            raise _request_error("name_invalid", field="printerName", problem=problem)
        reg = self.registration()
        if not self.registered_printer() or reg is None:
            raise _request_error("not_locked", "Save this printer first.")
        if printer == reg["printer"]:
            raise _request_error(
                "name_invalid",
                "This printer already has that name.",
                field="printerName",
                problem="unchanged",
            )
        token = self._token(token, "rename this printer")
        return self._start(
            "rename",
            lambda op: self._register_flow(op, printer, reg["login"], reg["password"], token),
        )

    def _register_flow(self, op, printer, login, password, token):
        account, name = (
            self._get("cloudflareAccountId"),
            self._get("remoteWorkerName") or "pinozcam",
        )
        install, key = self._get("remoteInstallId"), self._get("remoteBoardKey")
        first = not self.registered_printer()
        old = None if first else self.registration()
        renamed = old is not None and old["printer"] != printer
        client = self._worker_client()
        api = self._api(token)
        if self._outdated():
            # A short password needs the gateway that makes guessers wait.
            self._update_gateway(op, api, account)
        self._step(op, "claiming")
        if self._until_known(lambda: client.claim(printer)) is None:
            if install not in (api.installs(account, name) or []):
                raise GatewayError(
                    "cloudflare_error",
                    "The gateway does not know this printer any more. Unlock it, then Lock again.",
                )
            # The record is there: some of Cloudflare's servers still lag.
            left = PROPAGATION_S - KNOWN_S
            if self._until_known(lambda: client.claim(printer), left) is None:
                raise GatewayError("propagation_timeout")
        try:
            self._step(op, "writing_credentials")
            cred = int(self._get("remoteCredVersion", 0) or 0) + 1
            record = records.active_record(install, key, printer, login, password, cred)
            api.put_record(account, name, record)
            self._step(op, "waiting_for_version")

            def shows(p):
                return (
                    (p.get("install") or {}).get("state") == "active"
                    and (p.get("install") or {}).get("printer") == printer
                    and (p.get("install") or {}).get("credVersion") == cred
                    and isinstance(p.get("claim"), dict)
                    and p["claim"].get("printer") == printer
                )

            probe = self._wait_probe(client, shows)
            if probe["claim"].get("owner") is not True:
                if not renamed:
                    api.put_record(account, name, records.locked_record(install, key))
                raise GatewayError("name_taken", field="printerName")
        except GatewayError:
            if renamed:
                self._keep_old_name(api, account, name, old)
            if first or renamed:
                self._release_quietly(client, printer)
            raise
        self._write_registration(
            {
                "printer": printer,
                "login": login,
                "password": password,
                "credVersion": cred,
                "install": install,
            }
        )
        update = {
            "remoteRegisteredPrinter": printer,
            "remoteCredVersion": cred,
            "remotePrinterName": printer,
            "cloudflareApiToken": token,
        }
        if not renamed:
            update.update(remoteAppUser=login, remoteAppPassword=password)
        self._store.update(update)
        # What was confirmed is saved and the board dials before the rest of
        # Cloudflare has the record, so a restart in between loses nothing.
        self._step(op, "starting_board")
        if self._board is not None:
            self._board.configure(self.board_config(), restart=renamed)
        if renamed:
            self._release_quietly(client, old["printer"])
        self._step(op, "settling")
        self._settle(client, shows)
        if self._board is not None and self.connection()["state"] == "not_found":
            # It asked a server that lagged behind, and waits up to 30 s now.
            self._board.stop()
            self._resume_board()

    def _keep_old_name(self, api, account, name, old):
        """After a rename that failed: the record this printer had before."""
        install, key = self._get("remoteInstallId"), self._get("remoteBoardKey")
        record = records.active_record(
            install, key, old["printer"], old["login"], old["password"], old["credVersion"]
        )
        try:
            api.put_record(account, name, record)
        except GatewayError as exc:
            self._log.warning(
                "Remote gateway: the old name could not be put back (%s); rename again", exc.cls
            )

    def _release_quietly(self, client, printer):
        try:
            self._until_known(lambda: client.release(printer), RELEASE_S)
        except GatewayError as exc:
            self._log.info(
                "Remote gateway: releasing the name failed (%s); it lapses by itself", exc.cls
            )

    def _write_registration(self, reg):
        os.makedirs(self._run_dir, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._run_dir, prefix=".registration-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(reg, fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, os.path.join(self._run_dir, REGISTRATION_FILE))
        except OSError:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def save_needs_register(self):
        """After a settings Save: whether the saved printer name, login or
        password differ from the credentials in effect while locked."""
        if self.gateway_state() != "locked":
            return False
        printer = names.normalize_printer_name(self._get("remotePrinterName") or "")
        login = (self._get("remoteAppUser") or "").strip()
        password = (self._get("remoteAppPassword") or "").strip()
        if not printer and not login and not password:
            return False
        reg = self.registration()
        if reg is None:
            # The name can be typed and saved before Lock; the login and the
            # password come after it.
            return bool(printer and login and password)
        return (printer, login, password) != (reg["printer"], reg["login"], reg["password"])

    # --------------------------------------------------------------- Test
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
        # The page itself: without the slash the Worker only redirects.
        url = names.printer_address(origin, printer) + "/"
        realm = 'realm="PiNozCam %s"' % printer
        checks = []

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
            status, headers, _ = get(False)
        except cf.TransportError:
            return {
                "ok": False,
                "state": "network",
                "message": "The gateway could not be reached.",
                "checks": [{"id": "anonymous_refused", "ok": False, "detail": "no answer"}],
            }
        if status == 404 and not headers.get("x-pinozcam-install"):
            if self._board is not None and self.connection()["state"] == "online":
                # An open link outlives a deleted Worker: a new one learns it.
                self._board.stop()
                self._resume_board()
            return {
                "ok": False,
                "state": "not_found",
                "message": "The gateway was removed or does not know this printer.",
                "checks": [{"id": "anonymous_refused", "ok": False, "detail": "no such address"}],
            }
        anon = status == 401 and realm in (headers.get("www-authenticate") or "")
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
            checks.append({"id": "credentials_accepted", "ok": False, "detail": "no answer"})
            return {
                "ok": False,
                "state": "network",
                "message": "The gateway could not be reached.",
                "checks": checks,
            }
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
            checks.append({"id": "credentials_accepted", "ok": False, "detail": "not checked"})
            return {
                "ok": False,
                "state": "unavailable",
                "checks": checks,
                "message": "The gateway cannot work now. Cloudflare's free limit for today is "
                "probably used up. It starts again at midnight UTC.",
            }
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

    # ------------------------------------------------------------- Unlock
    def unlock_plan(self, token=None):
        """POST /remote/gateway/unlock with the scope "plan": what Unlock
        would affect. Installation counts come from the Worker's records
        (call 5), never from who is online."""
        self._refuse_in_question()
        token = self._token(token, "unlock")
        if self.gateway_state() == "unlocked":
            raise _request_error("not_locked", NOT_LOCKED)
        with self._lock:
            if self._op is not None and self._op["status"] == "running":
                raise _request_error("busy")
        plan, _account, _others = self._plan(self._api(token))
        return plan

    def _plan(self, api):
        account = api.account()
        api.verify(account)
        bound = self._get("cloudflareAccountId")
        if bound and account != bound:
            raise GatewayError("wrong_account")
        name = self._get("remoteWorkerName") or "pinozcam"
        info = api.worker(account, name)
        self._require(info)
        installs = (api.installs(account, name) or []) if info.kind == "ours" else []
        others = [i for i in installs if i != self._get("remoteInstallId")]
        return (
            {
                "workerName": name,
                "workerPresent": info.kind == "ours",
                "otherInstalls": len(others),
                "canRemoveWorker": info.kind == "ours" and not others,
                "registeredPrinter": self._get("remoteRegisteredPrinter") or "",
            },
            account,
            others,
        )

    def start_unlock(self, scope, token=None, others=0):
        """POST /remote/gateway/unlock: remove this printer ("printer") or the
        whole gateway ("worker"). `others`: how many other printers the user
        agreed to disconnect; while more are registered, nothing is removed."""
        if scope not in ("printer", "worker"):
            raise _request_error(
                "name_invalid", "Unknown Unlock scope.", field="scope", problem="unknown"
            )
        self._refuse_in_question()
        token = self._token(token, "unlock")
        if self.gateway_state() == "unlocked":
            raise _request_error("not_locked", NOT_LOCKED)
        if scope == "printer":
            return self._start("unlock", lambda op: self._unlock_printer(op, token))
        others = others if type(others) is int else 0
        return self._start("unlock", lambda op: self._unlock_worker(op, token, others))

    def _resume_board(self):
        if self._board is not None and self.registered_printer():
            self._board.resume()

    def _unconfirmed(self, token):
        """Persisted before a removal step: if it does not finish, the
        state says so and the install ID, key and token stay for a retry."""
        self._store.update(
            {"remoteGatewayState": "remove_unconfirmed", "cloudflareApiToken": token}
        )

    def _unlock_printer(self, op, token):
        api = self._api(token)
        self._step(op, "checking_account")
        plan, account, _others = self._plan(api)
        name, install = plan["workerName"], self._get("remoteInstallId")
        self._step(op, "removing_printer")
        if self._board is not None:
            self._board.stop()
        if plan["workerPresent"]:
            printer = self._get("remoteRegisteredPrinter") or names.normalize_printer_name(
                self._get("remotePrinterName") or ""
            )
            if names.is_printer_name(printer):
                self._release_quietly(self._worker_client(), printer)
            self._unconfirmed(token)
            try:
                api.delete_record(account, name, install)
                left = api.installs(account, name)
            except GatewayError as exc:
                raise GatewayError("removal_unconfirmed", codes=exc.codes, cause=exc.cls) from exc
            if left is not None and install in left:
                raise GatewayError("removal_unconfirmed", cause="still_listed")
        self._clear(token)

    def _unlock_worker(self, op, token, others):
        api = self._api(token)
        self._step(op, "checking_account")
        plan, account, registered = self._plan(api)
        name = plan["workerName"]
        if not plan["workerPresent"]:
            self._clear(token)  # already gone (a retry after an unconfirmed removal)
            return
        if len(registered) > others:
            raise GatewayError("shared", JOINED if others else None)
        client = self._worker_client()
        self._step(op, "freezing")
        if self._until_known(client.freeze) is None:
            raise GatewayError(
                "cloudflare_error",
                "The gateway did not recognise this printer, so it cannot be "
                "removed safely; nothing was deleted.",
            )
        try:
            if self._board is not None:
                self._board.stop()
            self._sleep(FREEZE_WAIT_S)
            # The authoritative list and the deployed version, read again
            # after the freeze: a newcomer, or a newer plugin that took the
            # Worker over meanwhile, keeps it.
            installs = api.installs(account, name) or []
            if set(installs) - set(registered) - {self._get("remoteInstallId")}:
                raise GatewayError("shared", JOINED if others else None)
            again = api.worker(account, name)
            if again.kind != "ours":
                self._require(again)
                raise GatewayError("removal_unconfirmed", cause="worker_changed")
        except GatewayError:
            try:
                client.unfreeze()
            except GatewayError as exc:
                self._log.info(
                    "Remote gateway: unfreeze failed (%s); the freeze lapses by itself", exc.cls
                )
            self._resume_board()
            raise
        self._step(op, "removing_worker")
        self._unconfirmed(token)
        try:
            api.delete_worker(account, name)
            info = api.worker(account, name)
        except GatewayError as exc:
            raise GatewayError("removal_unconfirmed", codes=exc.codes, cause=exc.cls) from exc
        if info.kind != "absent":
            raise GatewayError("removal_unconfirmed", cause="still_present")
        self._clear(token)

    def _clear(self, token, why="gateway unlocked"):
        """The local binding goes; account ID, subdomain and Worker name stay
        (they describe the account, not this installation)."""
        if self._board is not None:
            self._board.configure(None)
        try:
            os.unlink(os.path.join(self._run_dir, REGISTRATION_FILE))
        except OSError:
            pass
        self._switch_off(why)
        self._store.update(
            {
                "remoteInstallId": "",
                "remoteBoardKey": "",
                "remoteMachine": "",
                "remoteRegisteredPrinter": "",
                "remoteCredVersion": 0,
                "remoteWorkerUrl": "",
                "remoteGatewayBuild": 0,
                "remoteGatewayVersion": "",
                "remoteGatewayState": "unlocked",
                "cloudflareApiToken": token,
            }
        )

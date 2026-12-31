"""Fixed-URL remote access through the shared gateway: the backend of the
Remote Control settings and the status chip.

One Worker in the user's Cloudflare account serves every printer, each on
its own path (/<printer>/) with its own login, password and board key
(remote_gateway/README.md). The flows (Lock, Subdomain, Save
credentials, Test, Unlock) are in gateway/control.py, the Cloudflare calls in
gateway/cloudflare.py, and the board relay process in
gateway/board_process.py; this mixin wires them to OctoPrint and serves the
admin endpoints:
  GET  /remote/gateway/state        the state object the page derives everything from
  POST /remote/gateway/lock         Lock: deploy or join the gateway (async op)
  POST /remote/gateway/upgrade      this plugin's newer gateway over the deployed one (async op)
  POST /remote/gateway/subdomain    look the workers.dev subdomain up again
  POST /remote/gateway/credentials  register this printer / new login or password (async op)
  POST /remote/gateway/unlock       plan, or remove this printer / the whole gateway (async op)
  GET  /remote/fixed/info           address, connected clients
  POST /remote/fixed/test           the address refuses a visitor without the
                                    password, lets the saved one through, and
                                    reaches this board's OctoPrint
  POST /remote/fixed/usage          today's Cloudflare usage (the account's, all printers)
While this printer is registered the plugin runs the board relay from its
run directory, <plugin data folder>/gateway/: it writes gateway.json (who
the board is) and control.json (the switch), and the board writes
clients.json (who is connected) and pings notify.sock.

enableRemote is the on/off switch (the settings checkbox, the status chip,
or remoteAutoOffMinutes running out). Saved as on before the printer is
registered, it takes effect with the registration. Off closes the board's link
to the gateway, so the address answers that the printer is off. Off never
removes anything from Cloudflare; only Unlock does.
The chip is pushed, not polled: the board rewrites its file as soon as a
client arrives or a connection opens or closes, and sends a datagram to
notify.sock beside it. A leave has no event of its own -- a client that
closed its last connection, or a polling app that stopped asking, is gone
once a grace period runs out -- so the push loop also wakes when the next
grace period ends.
"""

import datetime
import json
import os
import secrets
import socket
import tempfile
import threading
import time

import flask
import octoprint.plugin
from flask import Response

from .gateway import board_process
from .gateway import control as gateway_control
from .gateway.cloudflare import GatewayError, urllib_transport
from .remote_pictures import RemotePicturesMixin

API = "https://api.cloudflare.com/client/v4"
# Cloudflare refuses urllib's default User-Agent (error 1010).
UA = {"User-Agent": "pinozcam-plugin/remote-preview"}
# A client with nothing open has left once it has been quiet this long. One
# that held a WebSocket left when its last connection closed (a short grace
# rides out a page reload or an app switching screens); a client that only
# polls is given the gap between polls -- Polymer asks about every 2 s.
# board.py uses the same two values (CLIENT_GRACE, CLIENT_IDLE).
GRACE_SECONDS = 4
ACTIVE_SECONDS = 15
# The board rewrites its file at least every 2 s. An older file means it is not running.
STALE_SECONDS = 15
# Guards which of the background loops are running (_remote_loops).
_LOOPS_LOCK = threading.Lock()
_GATEWAY_LOCK = threading.Lock()  # builds the one gateway controller (_remote_gateway)
CLIENTS_NAME = "clients.json"  # in the board's run dir: who is connected
NOTIFY_NAME = "notify.sock"  # in the board's run dir; the board's "something changed" datagrams
PUSH_IDLE_SECONDS = 2.0  # the push loop looks again at least this often
# In the board's run dir. _remote_write_control says what is in it.
CONTROL_NAME = "control.json"
RUN_DIR_NAME = "gateway"  # <plugin data folder>/gateway/
AUTO_OFF_CHECK_SECONDS = 5
AUTO_OFF_MAX_MINUTES = 129600  # 90 days, as remoteAutoOffMinutes in settings_schema.py
LINK_WAIT_SECONDS = 10  # a Test gives a board that was just switched on this long to connect
# The board's lease on "on" (control.json "leaseUntil"). The plugin renews it
# while it runs; once it stops (OctoPrint crashed or was killed, the plugin
# disabled) the board turns remote access off by itself within LEASE_SECONDS:
# left open without the plugin it is a security hole. 120 s rides out a normal
# OctoPrint restart; a clean stop turns it off at once (stop_remote_fixed).
LEASE_SECONDS = 120
LEASE_RENEW_SECONDS = 30
LEASE_CHECK_SECONDS = 5  # how often the renewal loop looks
# A switch-on while on keeps the session (open app connections stay) only
# while the board surely still has it on: the last control file published
# "on" with this lease, and neither the lease nor the auto-off ends within
# this margin (the board looks once a second). Otherwise the board may have
# turned it off without anybody seeing, so the switch-on is a new session.
SESSION_GOES_ON_MARGIN = 5
GB_PER_OBJECT = 0.128  # Durable Object duration is billed on a 128 MB allocation
FREE = {"worker_requests": 100000, "do_requests": 100000, "do_gb_s": 13000}


class ClientPicker:
    """Which connected client the status chip names.

    The newest arrival is shown. When the shown one leaves, the chip moves
    to whoever of the rest was active most recently -- not to the next
    newest arrival. Clients come from the board's file: key, name, device,
    start (session start), last (last traffic), open (live connections),
    persist (it has held a WebSocket).
    """

    def __init__(self):
        self.shown = None
        self.newest_seen = 0.0  # latest session start already accounted for
        self.lock = threading.Lock()

    @staticmethod
    def active(clients, now):
        return [
            c
            for c in clients
            if c.get("open", 0) > 0
            or now - c.get("last", 0) <= (GRACE_SECONDS if c.get("persist") else ACTIVE_SECONDS)
        ]

    @staticmethod
    def next_leave(clients, now):
        """Seconds until the next client with nothing open runs out of
        grace, or None."""
        ends = [
            c.get("last", 0) + (GRACE_SECONDS if c.get("persist") else ACTIVE_SECONDS) - now
            for c in clients
            if c.get("open", 0) <= 0
        ]
        ends = [e for e in ends if e >= 0]
        return min(ends) if ends else None

    def pick(self, clients, now):
        with self.lock:
            active = {c["key"]: c for c in self.active(clients, now)}
            if not active:
                self.shown = None
                return None
            newest = max(active.values(), key=lambda c: c["start"])
            current = active.get(self.shown)
            if newest["start"] > self.newest_seen:
                current = newest  # someone just arrived
            elif current is None:
                current = max(active.values(), key=lambda c: c["last"])
            self.newest_seen = max(self.newest_seen, newest["start"])
            self.shown = current["key"]
            return current


class FixedRemoteMixin(RemotePicturesMixin):
    """Mixed into PinozcamPlugin; see the module docstring."""

    _remote_picker = None
    _remote_control_problem = None  # why the last control-file write failed, or None
    _remote_control_version = None  # "updated" of the last control file written
    _remote_control_written = None  # time.monotonic() of that write (lease renewal)
    _remote_published = False  # "enabled" in the last control file written
    # Stopped until start_remote_fixed (see "on and off"): every write says
    # "off" and only an owed write keeps a loop running.
    _remote_stopped = True
    _remote_shut_down = False  # stop_remote_fixed(shutdown=True): no start after it
    _remote_loops = None  # names of the running loops ("auto-off", "renew", "push")
    _remote_gw = None  # the gateway controller, built by _remote_gateway()

    # ------------------------------------------------------------ gateway
    def _remote_registered(self):
        """This printer is registered on a locked gateway (it has an
        address and a board to run), under an identity of this board's own
        and not one copied with an SD card or a backup."""
        return bool(
            (self._settings.get(["remoteGatewayState"]) or "") == "locked"
            and (self._settings.get(["remoteRegisteredPrinter"]) or "").strip()
            and not self._remote_gateway().copied()
        )

    def _remote_gateway_dir(self):
        return os.path.join(self.get_plugin_data_folder(), RUN_DIR_NAME)

    def _remote_run_dir(self):
        """The board's run dir while this printer is registered, else None
        (no board: nothing to read, nothing to tell)."""
        return self._remote_gateway_dir() if self._remote_registered() else None

    def _remote_gateway(self):
        """The gateway controller (gateway/control.py), built once."""
        gw = getattr(self, "_remote_gw", None)
        if gw is not None:
            return gw
        with _GATEWAY_LOCK:
            gw = getattr(self, "_remote_gw", None)
            if gw is None:
                here = os.path.dirname(os.path.abspath(__file__))
                run_dir = self._remote_gateway_dir()
                board = board_process.BoardProcess(
                    run_dir,
                    lambda: board_process.board_script_path(here),
                    self._remote_board_args,
                    logger=self._logger,
                )
                gw = gateway_control.Controller(
                    _SettingsStore(self),
                    lambda: _read_bundle(here),
                    run_dir,
                    board=board,
                    switch_off=lambda why: self.set_remote_enabled(False, why),
                    notify=self._remote_gateway_push,
                    logger=self._logger,
                    user_agent="pinozcam-plugin/%s"
                    % (getattr(self, "_plugin_version", None) or "dev"),
                    hostname=socket.gethostname(),
                )
                self._remote_gw = gw
        return gw

    def _remote_board_args(self):
        """board.py's optional arguments: OctoPrint's port and config file."""
        args = ["--port", str(int(getattr(self, "remote_port", 5000) or 5000))]
        config = getattr(getattr(self._settings, "settings", None), "_configfile", None)
        if isinstance(config, str) and os.path.isfile(config):
            args += ["--config", config]
        return args

    def _remote_gateway_push(self, message):
        """Op steps and connection changes to every open page: no address,
        login or password (non-admin pages get plugin messages too); an
        admin page re-reads /remote/gateway/state.

        A registration that just stored its printer also makes a switch take
        effect that was saved as on before (remote_settings_saved)."""
        if (
            (message.get("op") or {}).get("kind") == "register"
            and self._settings.get_boolean(["enableRemote"])
            and not self._settings.get(["remoteSession"])
            and self._remote_registered()
        ):
            self.set_remote_enabled(True, "this printer was saved on the gateway")
        self._plugin_manager.send_plugin_message(
            self._identifier, {"type": "remoteGateway", "remoteGateway": message}
        )

    def _remote_push_connection(self, last):
        """Push the board's connection state when it changed; returns it."""
        if not self._remote_registered():
            return last
        conn = self._remote_gateway().connection()
        if conn != last:
            self._remote_gateway_push({"op": self._remote_gateway().op(), "connection": conn})
        return conn

    def _remote_take_switch(self, body, why):
        """Take the switch as the page shows it. "Enable Remote Access" ticked
        but not saved yet comes with Lock, with the save before a Test and with
        the Test itself, together with "Turn off after". Without this a Test
        right after the first setup would test a switch that is still off."""
        if body.get("enableRemote") is not True:
            return
        minutes = body.get("remoteAutoOffMinutes")
        if type(minutes) is int and 0 <= minutes <= AUTO_OFF_MAX_MINUTES:
            _SettingsStore(self).update({"remoteAutoOffMinutes": minutes})
        self.set_remote_enabled(True, why)

    def _remote_await_link(self):
        """After a switch-on the board needs a moment to connect; a Test
        before that would report a fault."""
        waiting = ("off", "offline", "connecting", "not_found", "auth_failed")
        end = time.monotonic() + LINK_WAIT_SECONDS
        while self._remote_gateway().connection()["state"] in waiting and time.monotonic() < end:
            time.sleep(0.25)

    # ----------------------------------------------------------- the file
    def _remote_board_state(self):
        run_dir = self._remote_run_dir()
        if not run_dir:
            return None
        path = os.path.join(run_dir, CLIENTS_NAME)
        try:
            with open(path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def _remote_host(self, state=None):
        state = state or self._remote_board_state() or {}
        host = (state.get("gateway") or {}).get("host") or ""
        if not host and self._remote_registered():
            url = self._settings.get(["remoteWorkerUrl"]) or ""
            host = url.split("://", 1)[-1].strip("/")
        return host

    def remote_fixed_state(self):
        """What the status chip shows; part of every /check reply and of
        every push, so any error just reads as "unknown".

        enabled is the switch, setup whether there is an address at all.
        gateway: connected, connecting (switched on, board running, link not
        up yet), offline (board not running) or unknown (no board file).
        at orders replies: a page keeps the newest of a poll and a push.
        """
        return self._remote_snapshot()[0]

    def _remote_snapshot(self):
        """(state, seconds until it can change without a new event)."""
        with self._remote_pick_lock:
            return self._remote_snapshot_locked()

    def _remote_snapshot_locked(self):
        stamp, now = self.page_stamp(), time.time()
        try:
            enabled = bool(self._settings.get_boolean(["enableRemote"]))
            state = self._remote_board_state()
            setup = bool(self._remote_host(state))
            problem = self._remote_control_problem
            if state is None:
                # No registered printer means no board to relay; a board
                # file that cannot be read confirms nothing.
                no_board = self._remote_run_dir() is None
                return {
                    "gateway": "unknown",
                    "enabled": enabled,
                    "setup": setup,
                    "offConfirmed": not enabled and problem is None and no_board,
                    "controlProblem": problem,
                    "client": None,
                    "count": 0,
                    "clients": [],
                    **stamp,
                }, PUSH_IDLE_SECONDS
            fresh = now - state.get("updated", 0) <= STALE_SECONDS
            connected = bool(fresh and (state.get("gateway") or {}).get("connected"))
            clients = (state.get("clients") or []) if fresh else []
            if self._remote_picker is None:
                self._remote_picker = ClientPicker()
            chosen = self._remote_picker.pick(clients, now)
            active = sorted(ClientPicker.active(clients, now), key=lambda c: -c["start"])

            def label(c):
                return {
                    "name": c.get("name", ""),
                    "device": c.get("device", ""),
                    "since": int(c.get("start", 0)),
                }

            board_enabled = (
                bool((state.get("gateway") or {}).get("enabled", True)) if fresh else None
            )
            wake = [PUSH_IDLE_SECONDS, ClientPicker.next_leave(clients, now)]
            if fresh:
                wake.append(state.get("updated", 0) + STALE_SECONDS - now)
            # A board that gave its link up to another one with the same
            # identity is not on its way to connect.
            gave_up = (state.get("gateway") or {}).get("state") == "duplicate"
            return (
                {
                    "gateway": (
                        "connected"
                        if connected
                        else "connecting"
                        if fresh and enabled and not gave_up
                        else "offline"
                    ),
                    "enabled": enabled,
                    "setup": setup,
                    # The board's own view of the switch, from its file.
                    "boardEnabled": board_enabled,
                    # Off is only shown as off once the board said so in a
                    # fresh report that answers THIS switch-off: it names the
                    # control file it applied, which must be the one written
                    # last. A failed write, a stale report or an earlier
                    # switch-off's report is not a confirmation.
                    "offConfirmed": (
                        not enabled
                        and problem is None
                        and fresh
                        and not connected
                        and board_enabled is False
                        and self._remote_control_version is not None
                        and (state.get("gateway") or {}).get("control")
                        == self._remote_control_version
                    ),
                    "controlProblem": problem,
                    "client": label(chosen) if chosen else None,
                    "count": len(active),
                    "clients": [label(c) for c in active],
                    **stamp,
                },
                min(w for w in wake if w is not None),
            )
        except Exception:  # noqa: BLE001
            return {
                "gateway": "unknown",
                "enabled": False,
                "setup": False,
                "client": None,
                "count": 0,
                "clients": [],
                **stamp,
            }, PUSH_IDLE_SECONDS

    # ------------------------------------------------------------ push
    def _remote_notify_path(self):
        run_dir = self._remote_run_dir()
        return os.path.join(run_dir, NOTIFY_NAME) if run_dir else None

    def remote_push_tick(self, last):
        """Send the chip to every open page if it changed since `last`.
        Returns (what was last sent, seconds until the next look)."""
        state, wait = self._remote_snapshot()
        key = json.dumps(
            [
                state.get(k)
                for k in (
                    "gateway",
                    "enabled",
                    "setup",
                    "client",
                    "count",
                    "offConfirmed",
                    "controlProblem",
                )
            ]
        )
        if key != last:
            self._plugin_manager.send_plugin_message(
                self._identifier, {"type": "remote", "remote": state}
            )
            last = key
        return last, wait

    def _remote_push_loop(self):
        sock = None
        path = self._remote_notify_path()
        if path:
            try:
                if os.path.exists(path):
                    os.unlink(path)
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
                sock.bind(path)
                os.chmod(path, 0o600)
            except OSError as exc:
                self._logger.warning(
                    "Remote access: no change notices from the board (%s); "
                    "the chip is looked at every %g s instead",
                    exc,
                    PUSH_IDLE_SECONDS,
                )
                sock = None
        last = None
        connection = None
        try:
            while True:
                try:
                    last, wait = self.remote_push_tick(last)
                    connection = self._remote_push_connection(connection)
                except Exception:  # noqa: BLE001
                    self._logger.exception("Remote access: status push failed")
                    wait = PUSH_IDLE_SECONDS
                if self._remote_loop_done("push"):
                    # The switch-off may have come after the tick above:
                    # one more look, so it is pushed before the loop ends.
                    try:
                        self.remote_push_tick(last)
                    except Exception:  # noqa: BLE001
                        self._logger.exception("Remote access: status push failed")
                    return
                wait = min(PUSH_IDLE_SECONDS, max(0.05, wait))
                if sock is None:
                    self._remote_halt.wait(wait)
                    continue
                sock.settimeout(wait)
                try:
                    sock.recv(64)
                    sock.setblocking(False)
                    while True:  # one look for a burst
                        sock.recv(64)
                except (socket.timeout, BlockingIOError):
                    pass
                except OSError:
                    self._remote_halt.wait(wait)
        finally:
            if sock is not None:
                sock.close()

    def _remote_wake(self):
        """Push at once after a change made here (switch, settings)."""
        path = self._remote_notify_path()
        if not path:
            return
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.sendto(b"plugin", path)
        except OSError:
            pass

    # ------------------------------------------------------- on and off
    # Lifecycle. The gateway is "stopped" until start_remote_fixed() runs
    # from on_after_startup, i.e. only after OctoPrint injected _settings and
    # _logger. stop_remote_fixed() stops it again: for a disabled plugin (a
    # later start resumes) or for OctoPrint stopping (shutdown=True: no start
    # afterwards in this process). While stopped every control file says
    # "off", the saved switch, its clock and its session are left alone, and
    # the background loops end as soon as the board has that "off" (until
    # then they retry it).
    #
    # The shutdown stop is final: _remote_final() is checked under
    # _remote_control_lock wherever "on" could be published -- in every
    # control-file write and where a start clears _remote_stopped -- so a
    # start, renewal, retry, save or auto-off that passed an earlier, unlocked
    # check cannot publish "on" or a lease after it.
    def _remote_final(self):
        """Whether the gateway is stopped for good in this process: the
        shutdown stop ran, or the core is shutting down (that also covers
        a stop_remote_fixed(shutdown=True) that raised). Decide under
        _remote_control_lock; it never turns false again."""
        return self._remote_shut_down or self.shutting_down.is_set()

    def _remote_control_path(self):
        run_dir = self._remote_run_dir()
        return os.path.join(run_dir, CONTROL_NAME) if run_dir else None

    def _remote_write_control(self, stopping=False):
        """Hand the switch and the remote camera's frame cap ("Video speed
        (fps)") to the board (control.json in its run dir), and whether
        Debug Logging is on: the board has its own log. Every settings save
        calls this, so a change reaches open streams too.

        Reads the settings and writes the file under _remote_control_lock,
        so the file written last carries the settings as they were then: a
        switch change stores the setting first and writes after, and a
        lease renewal (which takes only this lock, never _switch_lock)
        cannot publish a reading older than that change's own write.
        Returns None, or why the board could not be told.
        `stopping` publishes "off" without touching the setting.
        """
        path = self._remote_control_path()
        with self._remote_control_lock:
            if self._remote_final():
                # After the shutdown stop the plugin is stopped whatever
                # cleared the flag since; checked here, under the lock,
                # so no caller's earlier check can be stale.
                self._remote_stopped = True
            if not path:
                self._remote_settle_halt()
                return None
            # After a stop (disabled plugin, OctoPrint going away) no later
            # write -- a lease renewal, a retry, a settings save -- may turn
            # it back on.
            stopping = stopping or self._remote_stopped
            enabled = (not stopping) and bool(self._settings.get_boolean(["enableRemote"]))
            body = {
                "enabled": enabled,
                "maxFps": max(0, self._settings.get_int(["remoteMaxFps"]) or 0),
                "octoAppDirect": bool(self._settings.get_boolean(["remoteOctoAppDirect"])),
                "debug": bool(self._settings.get_boolean(["debugLogging"])),
                "updated": time.time(),
            }
            if enabled:
                # One remote session, from a switch-on to its switch-off,
                # kept across lease renewals, saves and restarts: the board
                # keys its auto-off clock by it, so a renewal never moves
                # the deadline. Opaque; a new switch-on makes a new one.
                body["session"] = self._settings.get(["remoteSession"]) or ""
                minutes = self._settings.get_int(["remoteAutoOffMinutes"]) or 0
                since = self._settings.get_float(["remoteOnSince"]) or 0.0
                if minutes > 0 and since > 0:
                    # The auto-off deadline: the board enforces it by
                    # itself, so the session ends on time even if
                    # OctoPrint stops meanwhile.
                    body["offAt"] = since + minutes * 60
                body["leaseUntil"] = body["updated"] + LEASE_SECONDS
            tmp = None
            try:
                os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                fd, tmp = tempfile.mkstemp(
                    dir=os.path.dirname(path), prefix=".control-", suffix=".tmp"
                )
                with os.fdopen(fd, "w") as fh:
                    json.dump(body, fh)
                os.replace(tmp, path)
                self._remote_control_problem = None
                self._remote_control_version = body["updated"]
                self._remote_control_written = time.monotonic()
                self._remote_published = enabled
            except OSError as exc:
                if tmp and os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                self._remote_control_problem = "could not write %s: %s" % (path, exc)
            self._remote_settle_halt()
            return self._remote_control_problem

    def _remote_settle_halt(self):
        """Under _remote_control_lock, after each write: the loops' halt
        event is set once stopped with nothing owed, so they end now; clear
        while an "off" is owed, so their retry waits do not return at once."""
        if self._remote_stopped and self._remote_control_problem is None:
            self._remote_halt.set()
        else:
            self._remote_halt.clear()

    def _remote_new_session(self, now):
        """Start the auto-off clock and a new session at `now` (a switch-on),
        or clear both (None, a switch-off). Under settings_write_lock; the
        caller saves. Both change under _remote_control_lock, so no renewal
        publishes a new clock with the old session or the other way round."""
        with self._remote_control_lock:
            self._settings.set(["remoteOnSince"], now if now else 0.0)
            self._settings.set(["remoteSession"], secrets.token_hex(8) if now else "")
            # After the session is gone: picture_link looks at it once more.
            self.remote_forget_pictures()

    def _remote_session_goes_on(self, now):
        """Under _remote_control_lock: whether the session on now can simply
        go on (a switch-on while on, the clock starting while on) instead
        of a new one. Only while this process keeps the board on with it:
        the setting is on with a session, the plugin runs, the last control
        file was written and said "on" (so no "off" has been published
        since), its lease does not end within SESSION_GOES_ON_MARGIN, and
        neither does the auto-off (`now`, unix time).

        The board treats a new session as a switch-off of the old one, so a
        real off and on -- even both between two looks of the board -- must
        give a new session; this is never true after an off.
        Keeping the session keeps the board's generation, so open app
        connections stay."""
        if self._remote_stopped or self._remote_final():
            return False
        if not (
            self._settings.get_boolean(["enableRemote"])
            and (self._settings.get(["remoteSession"]) or "")
        ):
            return False
        written = self._remote_control_written
        if (
            not self._remote_published
            or self._remote_control_problem is not None
            or written is None
            or time.monotonic() - written >= LEASE_SECONDS - SESSION_GOES_ON_MARGIN
        ):
            return False
        minutes = self._settings.get_int(["remoteAutoOffMinutes"]) or 0
        since = self._settings.get_float(["remoteOnSince"]) or 0.0
        if minutes > 0 and since > 0 and now >= since + minutes * 60 - SESSION_GOES_ON_MARGIN:
            return False
        return True

    def _remote_switch_on(self, now):
        """Under _remote_control_lock and settings_write_lock, before
        enableRemote is set: a switch-on at `now`. The auto-off clock starts
        again at `now` (offAt moves on); the session stays if it goes on
        (_remote_session_goes_on), else a new one starts. The caller saves."""
        if self._remote_session_goes_on(now):
            self._settings.set(["remoteOnSince"], now)
        else:
            self._remote_new_session(now)

    def set_remote_enabled(self, on, why):
        """Switch remote access on or off now, outside a settings save.
        Returns None, or why the board was not told -- then the switch is
        stored but NOT in effect, and the caller must say so.

        On before this printer is registered is only stored, without a
        session or a running clock: there is no address to switch on yet.
        It takes effect with the registration (_remote_gateway_push)."""
        on = bool(on)
        with self._switch_lock:
            live = on and self._remote_registered()
            with self.settings_write_lock, self.settings_exclusive():
                self._settle_owed()
                # Switch, clock and session change together for a renewal
                # (it takes only _remote_control_lock); saved after it. A
                # switch-on while on keeps its session (open app connections
                # stay) and only restarts the clock; after an off it is new.
                with self._remote_control_lock:
                    if live:
                        self._remote_switch_on(time.time())
                    else:
                        self._remote_new_session(None)
                    self._settings.set(["enableRemote"], on)
                self._settings.save()
            problem = self._remote_write_control()
            published = self._remote_published
            self._push_switches()
        self._remote_ensure_loops()
        self._remote_wake()
        if problem:
            self._logger.error(
                "Remote access stored as %s (%s), but the board was not told: %s",
                "on" if on else "off",
                why,
                problem,
            )
        elif on and not live:
            self._logger.info(
                "Remote access goes on once this printer is saved on the gateway (%s).", why
            )
        elif on and not published:
            self._logger.info(
                "Remote access stored as on (%s); the plugin is stopped, so the board stays off.",
                why,
            )
        else:
            self._logger.info("Remote access turned %s (%s).", "on" if on else "off", why)
        return problem

    def remote_clock_restarted(self, data, now):
        """`data` of a settings save. A new "Turn off after" counts from the
        save, not from the switch-on: remote access that has been on for five
        days would end at once with three days. The session goes on."""
        new = data.get("remoteAutoOffMinutes")
        if (
            new is None
            or new == (self._settings.get_int(["remoteAutoOffMinutes"]) or 0)
            or not self._settings.get_float(["remoteOnSince"])
        ):
            return data
        return dict(data, remoteOnSince=now)

    def remote_form(self):
        """The printer's name and login in the settings, for remote_settings_saved."""
        keys = "remotePrinterName", "remoteAppUser", "remoteAppPassword"
        return [self._settings.get([key]) or "" for key in keys]

    def remote_settings_saved(self, was_on, form=None):
        """After a settings save (inside its _switch_lock): a change of
        enableRemote starts or stops the auto-off clock and the session,
        and the board is told either way. On before this printer is
        registered waits for the registration, which this same save may
        start; see set_remote_enabled. `form`: remote_form() before the save."""
        with self._switch_lock:
            on = bool(self._settings.get_boolean(["enableRemote"]))
            if on != bool(was_on):
                live = on and self._remote_registered()
                with self.settings_write_lock, self.settings_exclusive():
                    self._settle_owed()
                    self._remote_new_session(time.time() if live else None)
                    self._settings.save()
                if on and not live:
                    self._logger.info(
                        "Remote access goes on once this printer is saved on the gateway "
                        "(settings)."
                    )
                else:
                    self._logger.info("Remote access turned %s (settings).", "on" if on else "off")
            problem = self._remote_write_control()
        if problem:
            self._logger.error(
                "Remote access saved as %s, but the board was not told: %s",
                "on" if on else "off",
                problem,
            )
        self._remote_ensure_loops()
        self._remote_wake()
        self._remote_register_saved(form is None or form != self.remote_form())

    def _remote_register_saved(self, typed):
        """A Save that changed the printer name, login or password while
        locked registers them; the addresses switch only once the gateway
        confirmed them."""
        if (self._settings.get(["remoteGatewayState"]) or "unlocked") != "locked":
            return  # nothing to register on; no controller needed
        gw = self._remote_gateway()
        self._remote_register_changed(gw, typed)

    def _remote_register_changed(self, gw, typed):
        if not gw.save_needs_register():
            return
        try:
            gw.start_saved(typed)
        except GatewayError as exc:
            self._logger.warning(
                "Remote gateway: the saved credentials were not applied (%s)", exc.cls
            )
            gw.record_failure("register", exc)

    def stop_remote_fixed(self, shutdown=False):
        """The plugin is disabled (shutdown=False) or OctoPrint is stopping
        (shutdown=True): the board turns remote access off now instead of
        when the lease lapses. The setting, its clock and its session stay:
        the next process resumes the same session and clock, and a start
        again in this process the same clock in a new session (it published
        "off"; see start_remote_fixed).

        Takes only _remote_control_lock, never _switch_lock, so a long
        settings save cannot hold it up. The loops end once the board has
        "off"; while that write fails they retry it."""
        with self._remote_control_lock:
            self._remote_stopped = True
            if shutdown:
                self._remote_shut_down = True
            problem = self._remote_write_control(stopping=True)
        if problem:
            self._logger.error(
                "Remote access: could not tell the board to stop (%s); "
                "it stops by itself within %d s",
                problem,
                LEASE_SECONDS,
            )
        gw = getattr(self, "_remote_gw", None)
        if gw is not None:
            # After "off" is published: the board process goes too (for
            # good at shutdown; a later start resumes it after a disable).
            gw.stop_board(final=shutdown)
        self._remote_ensure_loops()  # only an owed "off" keeps them
        self._remote_wake()  # the push loop shows the stop and ends

    def remote_renew_lease(self, now=None):
        """Renew the board's lease while remote access is on and the plugin
        runs. `now` is time.monotonic(), so a wall-clock change neither
        delays nor hurries a renewal. A lease the board does not accept is
        replaced at the next look. True when the control file was written.

        Takes only _remote_control_lock: _switch_lock is held through whole
        settings saves (config.yaml, the camera refresh), and a renewal
        queued behind one could let the lease lapse."""
        now = time.monotonic() if now is None else now
        with self._remote_control_lock:
            last = self._remote_control_written
            if (
                self._remote_stopped
                or self._remote_final()
                or not self._settings.get_boolean(["enableRemote"])
                or (
                    last is not None
                    and now - last < LEASE_RENEW_SECONDS
                    and not self._remote_lease_refused()
                )
            ):
                return False
            self._remote_write_control()
        return True

    def _remote_lease_refused(self):
        """The board read the control file written last, which says on, and
        stays off. It started after that write (start_remote_fixed: first the
        switch, then the board) and cannot tell how old a lease from before
        its start is; it takes the next one."""
        report = (self._remote_board_state() or {}).get("gateway") or {}
        return bool(
            self._remote_published
            and report.get("enabled") is False
            and report.get("control") == self._remote_control_version
        )

    def start_remote_fixed(self):
        """on_after_startup (OctoPrint has injected the plugin by then), or a
        start after a disable: the board gets the switch and the loops run.
        Calling it again while running changes nothing but the lease: the
        same session, no second loop. Refused after a shutdown stop.

        The saved session: the first start of a process resumes it (with
        its clock), so the board keeps its auto-off anchor, keyed by the
        session. That is safe: the previous process's shutdown stop
        published "off", and an OctoPrint restart takes far longer than the
        board's one-second look, so the board saw the off and retired that
        session's work; without that "off" (a crash) the board simply stayed
        on in the same session -- nobody switched it off. A start after a
        stop in this same process (a disable, then an enable) can come
        within one look, after this process published "off": it gets a new
        session (same clock), like any off and on."""
        if getattr(self, "_settings", None) is None or getattr(self, "_logger", None) is None:
            return  # not injected yet; on_after_startup comes later
        refused = "Remote access: not started, the plugin is shutting down."
        if self._remote_final():  # a shortcut only; _remote_resume decides
            self._logger.warning(refused)
            return
        with self._switch_lock:
            if not self._remote_resume():
                self._logger.warning(refused)
                return
            # A shutdown stop from here on sets _remote_stopped again, and
            # every write below (the session, the auto-off, the switch)
            # then publishes "off".
            if self._settings.get_boolean(["enableRemote"]):
                with self.settings_write_lock, self.settings_exclusive():
                    with self._remote_control_lock:
                        # On from config.yaml or an earlier version: no
                        # session yet. Or this process published the session
                        # and then "off" (a stop): a new one.
                        renew = not (self._settings.get(["remoteSession"]) or "") or (
                            self._remote_control_written is not None
                            and not self._remote_session_goes_on(time.time())
                        )
                        if renew:
                            self._settle_owed()
                            self._settings.set(["remoteSession"], secrets.token_hex(8))
                    if renew:
                        self._settings.save()
            # A timed session that ran out while stopped (or while OctoPrint
            # was down) ends here, before the board is told "on" again.
            if self._remote_auto_off_locked(time.time()):
                problem = self._remote_control_problem
            else:
                problem = self._remote_write_control()
        if problem:
            self._logger.error(
                "Remote access: the board was not told the switch at startup: %s", problem
            )
        self._remote_ensure_loops()
        if not self._settings.get_boolean(["webhookPictureLink"]):
            # Cleared by a save that a power cut ended before it came to the pictures.
            self.remote_forget_pictures()
        if (self._settings.get(["remoteGatewayState"]) or "unlocked") != "unlocked":
            # After control.json has the switch: the board starts with it
            # (if the printer is registered and the identity is this board's).
            self._remote_gateway().start_board()

    def _remote_resume(self):
        """Clear _remote_stopped for a start, unless the shutdown stop has
        run; True when resumed. A start that passed an earlier check while
        on_shutdown ran must not undo that stop, so the check and the change
        happen together under _remote_control_lock (the lock
        stop_remote_fixed sets the flags under)."""
        with self._remote_control_lock:
            if self._remote_final():
                return False
            if self._remote_halt.is_set():
                # A fresh event for this run; the stop's stays set.
                self._remote_halt = threading.Event()
            self._remote_stopped = False
            return True

    # ------------------------------------------------- background loops
    # The auto-off clock, the lease renewal and the chip push run only
    # while remote access is on and the gateway started, or while a switch
    # write to the board is still owed (so a switch-off, or the "off" of a
    # stop, is retried until the board has it). Otherwise nothing of this
    # mixin runs in the background; the chip still reaches open pages
    # through /check once a second.
    def _remote_loops_wanted(self):
        if self._remote_control_problem is not None:
            return True
        if self._remote_stopped or self._remote_final():
            return False
        return bool(self._settings.get_boolean(["enableRemote"])) and self._remote_registered()

    def _remote_ensure_loops(self):
        """Start whichever loop is needed and not running. Idempotent."""
        with _LOOPS_LOCK:
            if self._remote_loops is None:
                self._remote_loops = set()
            if not self._remote_loops_wanted():
                return
            for name, target in (
                ("auto-off", self._remote_auto_off_loop),
                ("renew", self._remote_renew_loop),
                ("push", self._remote_push_loop),
            ):
                if name in self._remote_loops:
                    continue
                self._remote_loops.add(name)
                threading.Thread(
                    target=target, name="pinozcam-remote-" + name, daemon=True
                ).start()

    def _remote_loop_done(self, name):
        """Whether loop `name` should end now; if so it is marked stopped.
        Decided under the same lock as _remote_ensure_loops, so a switch-on
        racing a loop's exit either keeps the loop or starts a new one."""
        with _LOOPS_LOCK:
            if not self._remote_loops_wanted():
                if self._remote_loops is not None:
                    self._remote_loops.discard(name)
                return True
            return False

    def _remote_auto_off_loop(self):
        while True:
            # Read each time: a start after a stop brings a fresh event.
            self._remote_halt.wait(AUTO_OFF_CHECK_SECONDS)
            if self._remote_loop_done("auto-off"):
                return
            try:
                self.remote_retry_control()
                self.remote_auto_off_tick(time.time())
                self._remote_gateway().tend()
            except Exception:  # noqa: BLE001
                self._logger.exception("Remote access auto-off check failed")

    def _remote_renew_loop(self):
        """Its own thread: the auto-off tick waits for _switch_lock, and a
        renewal behind it could miss the lease."""
        while True:
            self._remote_halt.wait(LEASE_CHECK_SECONDS)
            if self._remote_loop_done("renew"):
                return
            try:
                self.remote_renew_lease()
            except Exception:  # noqa: BLE001
                self._logger.exception("Remote access lease renewal failed")

    def remote_retry_control(self):
        """Write the board's switch again while the last write failed, so
        a switch-off (or a stop's "off") takes effect once the directory is
        writable again. Logs what the board was actually given."""
        if self._remote_control_problem is None:
            return
        with self._remote_control_lock:
            if self._remote_control_problem is None:
                return
            if self._remote_write_control() is None:
                self._logger.info(
                    "Remote access: the board has the switch now (%s).",
                    "on" if self._remote_published else "off",
                )
        self._remote_wake()

    def remote_auto_off_tick(self, now):
        """Switch off once remoteAutoOffMinutes have passed since remote
        access was turned on; 0 keeps it on. True when it switched off.

        Reads and acts under _switch_lock: a reading taken before somebody
        turned it off and on again must not end the new session."""
        with self._switch_lock:
            return self._remote_auto_off_locked(now)

    def _remote_auto_off_locked(self, now):
        # Stopped (disabled, shutting down): the saved switch is not ours to
        # change; the board ends the session by its offAt anyway. Not
        # registered yet: nothing is on, so no clock runs.
        if (
            self._remote_stopped
            or not self._settings.get_boolean(["enableRemote"])
            or not self._remote_registered()
        ):
            return False
        minutes = self._settings.get_int(["remoteAutoOffMinutes"]) or 0
        if minutes <= 0:
            return False
        since = self._settings.get_float(["remoteOnSince"]) or 0.0
        if since <= 0:
            # On with no start time (turned on in config.yaml or by an older
            # version): the minutes count from now, in the session on now if
            # it goes on (open app connections stay), else a new one.
            with self.settings_write_lock, self.settings_exclusive():
                self._settle_owed()
                with self._remote_control_lock:
                    # Checked again under the lock: a stop since the check
                    # above leaves the saved clock alone.
                    if self._remote_stopped:
                        return False
                    self._remote_switch_on(now)
                self._settings.save()
            self._remote_write_control()  # the board gets the deadline too
            return False
        if now - since < minutes * 60:
            return False
        self.set_remote_enabled(False, "auto-off after %d min" % minutes)
        return True

    # ---------------------------------------------------------- endpoints
    @staticmethod
    def _remote_refused(exc):
        """A gateway flow's refusal as the endpoint's answer."""
        return Response(
            json.dumps({"ok": False, "error": gateway_control.public_error(exc)}),
            status=gateway_control.http_status(exc),
            mimetype="application/json",
        )

    @staticmethod
    def _remote_body():
        body = flask.request.get_json(silent=True)
        return body if isinstance(body, dict) else {}

    @octoprint.plugin.BlueprintPlugin.route("/remote/gateway/state", methods=["GET"])
    def remote_gateway_state(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        return flask.jsonify(self._remote_gateway().state())

    @octoprint.plugin.BlueprintPlugin.route("/remote/gateway/lock", methods=["POST"])
    def remote_gateway_lock(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        body = self._remote_body()
        # The answer to the question about another gateway, with its ID.
        answers = [key for key in ("separate", "join") if key in body]
        question = body[answers[0]] if answers else None
        if answers and (len(answers) > 1 or not isinstance(question, str)):
            question = ""  # none that counts
        try:
            op = self._remote_gateway().start_lock(
                str(body.get("token") or ""),
                str(body.get("name") or ""),
                question,
                "join" in answers,
            )
        except GatewayError as exc:
            return self._remote_refused(exc)
        self._remote_take_switch(body, "Lock")
        return flask.jsonify(ok=True, op=op), 202

    @octoprint.plugin.BlueprintPlugin.route("/remote/gateway/upgrade", methods=["POST"])
    def remote_gateway_upgrade(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        try:
            op = self._remote_gateway().start_upgrade(str(self._remote_body().get("token") or ""))
        except GatewayError as exc:
            return self._remote_refused(exc)
        return flask.jsonify(ok=True, op=op), 202

    @octoprint.plugin.BlueprintPlugin.route("/remote/gateway/subdomain", methods=["POST"])
    def remote_gateway_subdomain(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        try:
            result = self._remote_gateway().check_subdomain(
                str(self._remote_body().get("token") or "")
            )
        except GatewayError as exc:
            return self._remote_refused(exc)
        return flask.jsonify(result)

    @octoprint.plugin.BlueprintPlugin.route("/remote/gateway/credentials", methods=["POST"])
    def remote_gateway_credentials(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        body = self._remote_body()
        try:
            op = self._remote_gateway().start_register(
                str(body.get("printerName") or ""),
                str(body.get("login") or ""),
                str(body.get("password") or ""),
                str(body.get("token") or ""),
            )
        except GatewayError as exc:
            return self._remote_refused(exc)
        self._remote_take_switch(body, "Save this printer")
        return flask.jsonify(ok=True, op=op), 202

    @octoprint.plugin.BlueprintPlugin.route("/remote/gateway/rename", methods=["POST"])
    def remote_gateway_rename(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        body = self._remote_body()
        try:
            op = self._remote_gateway().start_rename(
                str(body.get("printerName") or ""), str(body.get("token") or "")
            )
        except GatewayError as exc:
            return self._remote_refused(exc)
        return flask.jsonify(ok=True, op=op), 202

    @octoprint.plugin.BlueprintPlugin.route("/remote/gateway/unlock", methods=["POST"])
    def remote_gateway_unlock(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        body = self._remote_body()
        scope, token = body.get("scope"), str(body.get("token") or "")
        gw = self._remote_gateway()
        try:
            if scope == "plan":
                return flask.jsonify(ok=True, plan=gw.unlock_plan(token))
            plan = body.get("plan")
            if plan is None:
                plan = ""  # an older page: it does not say which question this answers
            op = gw.start_unlock(scope, token, plan)
        except GatewayError as exc:
            if scope == "plan" and not exc.extra.get("request"):
                return flask.jsonify(ok=False, error=gateway_control.public_error(exc))
            return self._remote_refused(exc)
        return flask.jsonify(ok=True, op=op), 202

    @octoprint.plugin.BlueprintPlugin.route("/remote/gateway/copied", methods=["POST"])
    def remote_gateway_copied(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        try:
            state = self._remote_gateway().resolve_copied(self._remote_body().get("choice"))
        except GatewayError as exc:
            return self._remote_refused(exc)
        # The board starts (or is gone): give it the switch as it is now.
        self._remote_write_control()
        self._remote_ensure_loops()
        self._remote_wake()
        return flask.jsonify(state)

    @octoprint.plugin.BlueprintPlugin.route("/remote/fixed/info", methods=["GET"])
    def remote_fixed_info(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        state = self._remote_board_state()
        host = self._remote_host(state)
        now = time.time()
        clients = []
        if state and now - state.get("updated", 0) <= STALE_SECONDS:
            for c in sorted(
                ClientPicker.active(state.get("clients") or [], now), key=lambda c: -c["start"]
            ):
                clients.append(
                    {
                        "name": c.get("name", ""),
                        "device": c.get("device", ""),
                        "since": int(c.get("start", 0)),
                        "last": int(c.get("last", 0)),
                        "open": c.get("open", 0),
                    }
                )
        printer = self._remote_gateway().state()["printer"]
        return flask.jsonify(
            ok=True,
            host=host,
            workerName=self._remote_gateway().gateway_name(),
            subdomain=self._settings.get(["remoteSubdomain"]) or "",
            printer=printer["name"] if printer["state"] == "registered" else "",
            address=printer["address"],
            boardFile=bool(state),
            gateway=self.remote_fixed_state()["gateway"],
            clients=clients,
            # As registered: the app address and its QR code carry what the
            # gateway accepts, not an unsaved or not yet applied value.
            **self._remote_saved_login(),
            autologinLocal=self.remote_autologin_local(),
        )

    def _remote_saved_login(self):
        """Username and password in effect, as ONE pair: from the confirmed
        registration (written as a whole), else the saved form values,
        read under _switch_lock (a save writes both under it)."""
        reg = self._remote_gateway().registration() if self._remote_registered() else None
        if reg:
            return {"appUser": reg["login"], "appPassword": reg["password"]}
        with self._switch_lock:
            return {
                "appUser": (self._settings.get(["remoteAppUser"]) or "").strip(),
                "appPassword": (self._settings.get(["remoteAppPassword"]) or "").strip(),
            }

    @octoprint.plugin.BlueprintPlugin.route("/remote/fixed/test", methods=["POST"])
    def remote_fixed_test(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        self._remote_take_switch(self._remote_body(), "Test")
        on = bool(self._settings.get_boolean(["enableRemote"]))
        if on:
            self._remote_await_link()
        return flask.jsonify(self._remote_gateway().test(on))

    @octoprint.plugin.BlueprintPlugin.route("/remote/fixed/usage", methods=["POST"])
    def remote_fixed_usage(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        # The page asks for this when the tab is opened: the moment to see
        # whether another board has updated the gateway.
        self._remote_gateway().look()
        token = (self._settings.get(["cloudflareApiToken"]) or "").strip()
        if not token:
            return flask.jsonify(
                ok=False, message="Usage needs the Cloudflare API token; it is not saved."
            )
        if (self._settings.get(["remoteGatewayState"]) or "unlocked") == "unlocked":
            return flask.jsonify(ok=False, message="No gateway yet: Lock it first.")
        try:
            # One Worker serves every printer. The limits are the account's:
            # a second gateway in it uses them, too, and is not in here.
            return flask.jsonify(
                ok=True,
                scope="account",
                **_cloudflare_usage(token, self._remote_gateway().gateway_name()),
            )
        except _CloudflareError as exc:
            return flask.jsonify(ok=False, message=str(exc))
        except Exception as exc:  # noqa: BLE001
            self._logger.exception("Remote access usage query failed")
            return flask.jsonify(ok=False, message="Usage query failed: %s" % type(exc).__name__)


class _SettingsStore(object):
    """The plugin's settings as gateway/control.py's store: each update()
    is one saved change (pinozcam/settings_store.py)."""

    _BOOLEAN = ("enableRemote",)
    _INT = ("remoteCredVersion", "remoteGatewayBuild")

    def __init__(self, plugin):
        self._plugin = plugin

    def get(self, key):
        settings = self._plugin._settings
        if key in self._BOOLEAN:
            return settings.get_boolean([key])
        if key in self._INT:
            return settings.get_int([key])
        return settings.get([key])

    def update(self, values):
        plugin = self._plugin
        with plugin.settings_write_lock, plugin.settings_exclusive():
            plugin._settle_owed()
            for key, value in values.items():
                plugin._settings.set([key], value)
            plugin._settings.save()


def _read_bundle(package_dir):
    """The committed Worker bundle the plugin deploys (gateway/worker.js)."""
    with open(os.path.join(package_dir, "gateway", "worker.js"), "rb") as fh:
        return fh.read()


class _CloudflareError(Exception):
    pass


def _cloudflare(token, method, path, body=None):
    headers = {"Authorization": "Bearer " + token, **UA}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    # Follows no redirect: the token goes to Cloudflare's API only.
    status, _headers, answer = urllib_transport(method, API + path, headers, data, 30)
    try:
        return json.loads(answer)
    except ValueError:
        raise _CloudflareError("Cloudflare answered HTTP %s" % status) from None


def _cloudflare_usage(token, script):
    """Today's (UTC) usage of the gateway Worker and its Durable Object."""
    accounts = _cloudflare(token, "GET", "/accounts")
    if not accounts.get("success"):
        raise _CloudflareError("The token was refused: %s" % _errors(accounts))
    if len(accounts.get("result") or []) != 1:
        raise _CloudflareError(
            "The token sees %d accounts; limit it to one." % len(accounts.get("result") or [])
        )
    acct = accounts["result"][0]["id"]
    namespaces = _cloudflare(
        token, "GET", "/accounts/%s/workers/durable_objects/namespaces" % acct
    )
    ns = next((n["id"] for n in namespaces.get("result") or [] if n.get("script") == script), None)
    if ns is None:
        raise _CloudflareError("No Worker named %s in this account." % script)
    now = datetime.datetime.now(datetime.timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    variables = {
        "acct": acct,
        "script": script,
        "ns": ns,
        "date": start.strftime("%Y-%m-%d"),
        "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    query = """
    query($acct: String!, $script: String!, $ns: String!, $start: Time!, $end: Time!, $date: Date!) {
      viewer { accounts(filter: {accountTag: $acct}) {
        worker: workersInvocationsAdaptive(limit: 10, filter: {scriptName: $script, datetime_geq: $start, datetime_leq: $end}) {
          sum { requests errors }
        }
        doInvocations: durableObjectsInvocationsAdaptiveGroups(limit: 10, filter: {namespaceId: $ns, datetime_geq: $start, datetime_leq: $end}) {
          sum { requests }
        }
        doPeriodic: durableObjectsPeriodicGroups(limit: 10, filter: {namespaceId: $ns, date: $date}) {
          sum { activeTime }
        }
      } }
    }"""  # noqa: E501
    data = _cloudflare(token, "POST", "/graphql", {"query": query, "variables": variables})
    if data.get("errors"):
        raise _CloudflareError("Usage query refused: %s" % _errors(data))
    view = data["data"]["viewer"]["accounts"][0]
    requests = sum(g["sum"]["requests"] for g in view["worker"] or [])
    invocations = sum(g["sum"]["requests"] for g in view["doInvocations"] or [])
    active_s = sum((g["sum"]["activeTime"] or 0) for g in view["doPeriodic"] or []) / 1e6
    # Every inbound WebSocket message is one invocation but bills 20:1;
    # the Worker's requests approximate the HTTP part.
    do_requests = requests + max(invocations - requests, 0) / 20.0
    gb_s = active_s * GB_PER_OBJECT
    return {
        "since": variables["start"],
        "workerRequests": requests,
        "doRequests": int(round(do_requests)),
        "doGbS": round(gb_s, 1),
        "pct": {
            "workerRequests": round(100.0 * requests / FREE["worker_requests"], 2),
            "doRequests": round(100.0 * do_requests / FREE["do_requests"], 2),
            "doGbS": round(100.0 * gb_s / FREE["do_gb_s"], 2),
        },
    }


def _errors(data):
    return (
        "; ".join(
            "%s %s" % (e.get("code", ""), e.get("message", "")) for e in data.get("errors") or []
        )[:200]
        or "unknown"
    )

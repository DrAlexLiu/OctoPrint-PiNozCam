"""How the plugin runs the board relay.

    python board.py --gateway-config <run dir>/gateway.json --run-dir <run dir>
                    --parent-pid <this OctoPrint> --log-file <run dir>/board.log
                    [--port 5000] [--config ~/.octoprint/config.yaml]

The run dir is `<plugin data folder>/gateway/` (mode 0700). The plugin
writes gateway.json there (atomically, mode 0600) and control.json (the
switch); the board keeps clients.json, notify.sock and its other state
files there. BoardProcess starts the board while the printer is
registered, restarts it with backoff when it exits (exit code 2, a
configuration error, waits longest), and stops it on Unlock, plugin
disable and shutdown. An OctoPrint that is killed stops nothing; the board
sees by --parent-pid that it is gone and ends itself. The board's state
comes from clients.json's `gateway.state`, never from its log. The board
limits board.log itself; board-crash.log takes what is written past its log,
such as the traceback of a crash. Pure standard library.
"""

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time

GATEWAY_CONFIG = "gateway.json"
CLIENTS = "clients.json"
LOG = "board.log"
CRASH_LOG = "board-crash.log"
CRASH_LOG_MAX = 64 * 1024  # looked at when a board starts
STALE_S = 15  # the board rewrites clients.json at least every 2 s
BACKOFF_S = (1, 2, 5, 10, 30, 60)
CONFIG_ERROR_EXIT = 2
CONFIG_ERROR_BACKOFF_S = 60
STEADY_S = 60  # a run this long resets the backoff
STOP_WAIT_S = 5


def board_script_path(package_dir):
    """The path of board.py: in the package, else in remote_gateway/ beside
    it, or None."""
    for path in (
        os.path.join(package_dir, "gateway", "board.py"),
        os.path.join(os.path.dirname(os.path.abspath(package_dir)), "remote_gateway", "board.py"),
    ):
        if os.path.isfile(path):
            return path
    return None


def ensure_run_dir(run_dir):
    os.makedirs(run_dir, mode=0o700, exist_ok=True)
    os.chmod(run_dir, 0o700)


def write_config(run_dir, config):
    """gateway.json, atomically, mode 0600. False when unchanged."""
    ensure_run_dir(run_dir)
    path = os.path.join(run_dir, GATEWAY_CONFIG)
    text = json.dumps(config, sort_keys=True)
    try:
        with open(path) as fh:
            if fh.read() == text:
                return False
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=run_dir, prefix=".gateway-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return True


def read_connection(run_dir, now=None):
    """{"state", "since"} from a fresh clients.json, or None."""
    now = time.time() if now is None else now
    try:
        with open(os.path.join(run_dir, CLIENTS)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or now - (data.get("updated") or 0) > STALE_S:
        return None
    gateway = data.get("gateway") or {}
    state = gateway.get("state")
    if not isinstance(state, str):
        state = "online" if gateway.get("connected") else "connecting"
    return {"state": state, "since": gateway.get("since")}


class BoardProcess(object):
    """One board process per plugin; see the module docstring.
    `script` returns the board script path (or None); `extra_args` returns
    the optional arguments (port, OctoPrint config)."""

    def __init__(
        self,
        run_dir,
        script,
        extra_args=lambda: [],
        python=sys.executable,
        logger=None,
        popen=subprocess.Popen,
    ):
        self.run_dir = run_dir
        self._script = script
        self._extra = extra_args
        self._python = python
        self._log = logger or logging.getLogger("pinozcam.gateway.board")
        self._popen = popen
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._proc = None
        self._thread = None
        self._want = False
        self._closed = False
        self.restarts = 0

    # ------------------------------------------------------------- control
    def configure(self, config, restart=False):
        """Run the board with `config` (gateway.json); None stops it and
        removes the config. `restart` restarts a running board at once."""
        if config is None:
            self.stop()
            try:
                os.unlink(os.path.join(self.run_dir, GATEWAY_CONFIG))
            except OSError:
                pass
            return
        write_config(self.run_dir, config)
        with self._lock:
            if self._closed:
                return
            self._want = True
            proc = self._proc if restart else None
        if proc is not None:
            self._terminate(proc)
        self._ensure_thread()

    def resume(self):
        """Start again after stop(), if a config is in place."""
        if not os.path.isfile(os.path.join(self.run_dir, GATEWAY_CONFIG)):
            return
        with self._lock:
            if self._closed:
                return
            self._want = True
        self._ensure_thread()

    def stop(self):
        """Stop the board now; the config stays (resume() starts it again)."""
        with self._lock:
            self._want = False
            proc = self._proc
            thread = self._thread
        self._wake.set()
        if proc is not None:
            self._terminate(proc)
        if thread is not None and thread is not threading.current_thread():
            thread.join(STOP_WAIT_S + 2)

    def close(self):
        """Plugin shutdown: stop for good."""
        with self._lock:
            self._closed = True
        self.stop()

    def running(self):
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def connection(self):
        """The board's state while it runs, else None (offline)."""
        if not self.running():
            return None
        return read_connection(self.run_dir)

    # ----------------------------------------------------------- internals
    def _ensure_thread(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._wake.set()  # cut a backoff wait short
                return
            self._wake.clear()
            self._thread = threading.Thread(
                target=self._supervise, name="pinozcam-gateway-board", daemon=True
            )
            self._thread.start()

    def _terminate(self, proc):
        try:
            proc.terminate()
            proc.wait(STOP_WAIT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(STOP_WAIT_S)
        except OSError:
            pass

    def _open_crash_log(self):
        path = os.path.join(self.run_dir, CRASH_LOG)
        try:
            if os.path.getsize(path) > CRASH_LOG_MAX:
                os.replace(path, path + ".1")
        except OSError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(fd, "ab")

    def _supervise(self):
        failures = 0
        while True:
            with self._lock:
                if not self._want or self._closed:
                    self._thread = None
                    return
            script = self._script()
            delay = None
            if not script:
                self._log.error(
                    "Remote gateway: the board script is missing; retrying in %d s",
                    CONFIG_ERROR_BACKOFF_S,
                )
                delay = CONFIG_ERROR_BACKOFF_S
            else:
                cmd = [
                    self._python,
                    script,
                    "--gateway-config",
                    os.path.join(self.run_dir, GATEWAY_CONFIG),
                    "--run-dir",
                    self.run_dir,
                    "--parent-pid",
                    str(os.getpid()),
                    "--log-file",
                    os.path.join(self.run_dir, LOG),
                ] + list(self._extra())
                started = time.monotonic()
                try:
                    with self._open_crash_log() as out:
                        proc = self._popen(
                            cmd,
                            stdin=subprocess.DEVNULL,
                            stdout=out,
                            stderr=subprocess.STDOUT,
                            close_fds=True,
                            start_new_session=True,
                        )
                except OSError as exc:
                    self._log.error("Remote gateway: could not start the board (%s)", exc)
                    proc = None
                if proc is not None:
                    with self._lock:
                        self._proc = proc
                        keep = self._want and not self._closed
                    if not keep:
                        self._terminate(proc)
                    code = proc.wait()
                    with self._lock:
                        self._proc = None
                        if not self._want or self._closed:
                            self._thread = None
                            return
                    self.restarts += 1
                    failures = 0 if time.monotonic() - started >= STEADY_S else failures + 1
                    if code == CONFIG_ERROR_EXIT:
                        delay = CONFIG_ERROR_BACKOFF_S
                        self._log.error(
                            "Remote gateway: the board refused its configuration (exit 2); see %s",
                            os.path.join(self.run_dir, LOG),
                        )
                    else:
                        delay = (
                            0
                            if code is not None and code < 0 and failures <= 1
                            else BACKOFF_S[min(max(failures - 1, 0), len(BACKOFF_S) - 1)]
                        )
                        see = ""
                        if code and code > 0:
                            see = "; see " + os.path.join(self.run_dir, CRASH_LOG)
                        self._log.warning(
                            "Remote gateway: the board exited (%s); restarting in %d s%s",
                            code,
                            delay,
                            see,
                        )
                else:
                    delay = CONFIG_ERROR_BACKOFF_S
            self._wake.wait(delay)
            self._wake.clear()

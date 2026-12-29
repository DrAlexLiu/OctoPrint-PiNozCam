"""Notifications for browsers: the way from the plugin to the gateway.

The plugin has the text and the list of browsers, board.py has the link. They
are two processes, so the plugin asks over a Unix socket in the run directory,
which nobody but this user can open: ask() on the plugin's side, Door on the
board's. One JSON line there, one back:

    {"message": {"title", "body", "time", "tag", "image"?}, "to": [browser, ...]}
    {"results": {"<id>": "ok" | "gone" | "refused" | "failed" | "http 500"}}
    {"error": "off" | "offline" | "old" | "often" | "malformed" | "timeout" | "no board"}

A browser is {"id", "endpoint", "p256dh", "auth", "key"}, as the gateway takes it
(remote_gateway/worker/src/push.ts). Its endpoint is a secret: no log line has
it. board.py loads this file by path, so it needs the standard library only.
"""

import json
import logging
import os
import re
import secrets
import socket
import threading
import time

NAME = "push.sock"  # in the board's run dir
BUILD = 12  # the first gateway that knows {"op": "push"}
MAX_BROWSERS = 10  # of one printer; the gateway's PUSH_TO_MAX
LINE_MAX = 64 * 1024
ANSWER_SECONDS = 20  # the gateway gives a push service 10 s
AT_ONCE = 4
# In bytes. The gateway takes 200 and 2000 characters, and a push service 4 KB
# in all, with a line break as two.
TITLE_MAX, BODY_MAX = 180, 1200
IMAGE_MAX = 600  # of the picture's address

log = logging.getLogger("board")


def fit(text, size):
    """`text` without control characters but line breaks, in `size` bytes."""
    text = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]", " ", str(text))
    data = text.encode("utf-8", "replace")
    if len(data) > size:
        data = data[: size - 3].decode("utf-8", "ignore").encode("utf-8") + "…".encode("utf-8")
    return data.decode("utf-8")


def _line(value):
    return json.dumps(value, separators=(",", ":")).encode("ascii") + b"\n"


def _read_line(sock, seconds):
    """The one line that comes, as a dict. OSError or ValueError without one."""
    end, data = time.monotonic() + seconds, b""
    while not data.endswith(b"\n"):
        left = end - time.monotonic()
        if left <= 0:
            raise socket.timeout("no answer")
        sock.settimeout(left)
        part = sock.recv(16 * 1024)
        if not part or len(data) + len(part) > LINE_MAX:
            raise ValueError("no line")
        data += part
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def ask(run_dir, message, browsers, seconds=ANSWER_SECONDS + 5):
    """What came of `message` for these browsers. Never raises."""
    message = dict(
        message, title=fit(message["title"], TITLE_MAX), body=fit(message["body"], BODY_MAX)
    )
    # The gateway refuses the whole message for a picture it does not take.
    image = str(message.pop("image", None) or "")
    if image.startswith("https://") and len(image) <= IMAGE_MAX:
        message["image"] = image
    keys = ("id", "endpoint", "p256dh", "auth", "key")
    order = {"message": message, "to": [{k: b[k] for k in keys} for b in browsers]}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(os.path.join(run_dir, NAME))
            sock.sendall(_line(order))
            answer = _read_line(sock, seconds)
    except (OSError, ValueError, AttributeError):  # AttributeError: no such sockets here
        return {"error": "no board"}
    results = answer.get("results")
    if isinstance(results, dict):
        return {"results": {str(k): str(v) for k, v in results.items()}}
    return {"error": str(answer.get("error") or "malformed")}


class Door:
    """The board's side. `problem()` says why nothing can be sent now, or
    None; `send(message)` puts a message on the gateway's link."""

    def __init__(self, run_dir, problem, send):
        self.path = os.path.join(run_dir, NAME)
        self.problem, self.send = problem, send
        self.lock = threading.Lock()
        self.waiting = {}  # id -> [event, answer]
        self.at_once = threading.BoundedSemaphore(AT_ONCE)
        self.sock = None

    def open(self):
        sock = None
        try:
            if os.path.exists(self.path):
                os.unlink(self.path)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(self.path)
            os.chmod(self.path, 0o600)
            sock.listen(AT_ONCE)
            self.sock = sock
        except (OSError, AttributeError) as exc:
            log.warning("no notifications for browsers: %s", exc)
            if sock is not None:
                sock.close()

    def wait(self, seconds):
        """In place of a sleep of the thread that looks after the board: ends
        early when the plugin asks. So this costs no thread of its own."""
        if self.sock is None:
            return time.sleep(seconds)
        try:
            self.sock.settimeout(seconds)
            conn, _ = self.sock.accept()
        except socket.timeout:
            return None
        except OSError:
            return time.sleep(seconds)
        if self.at_once.acquire(blocking=False):
            try:
                return threading.Thread(target=self._serve, args=(conn,), daemon=True).start()
            except RuntimeError:  # no memory for one more thread
                self.at_once.release()
        conn.close()
        return None

    def _serve(self, conn):
        try:
            with conn:
                try:
                    order = _read_line(conn, 5)
                    answer = self._order(order["message"], order["to"])
                except (ValueError, KeyError):
                    answer = {"error": "malformed"}
                conn.settimeout(5)
                conn.sendall(_line(answer))
        except OSError:
            pass  # the plugin does not wait any more
        finally:
            self.at_once.release()

    def _order(self, message, to):
        problem = self.problem()
        if problem:
            return {"error": problem}
        sid, entry = secrets.randbits(32), [threading.Event(), None]
        with self.lock:
            self.waiting[sid] = entry
        try:
            self.send({"op": "push", "id": sid, "message": message, "to": to})
            if not entry[0].wait(ANSWER_SECONDS):
                return {"error": "timeout"}
            came = sorted(map(str, entry[1].get("results", {}).values()))
            log.info("a notification for browsers: %s", came or entry[1])
            return entry[1]
        except Exception:  # noqa: BLE001 -- the link broke as it was written
            return {"error": "offline"}
        finally:
            with self.lock:
                self.waiting.pop(sid, None)

    def answered(self, m):
        """The gateway's {"op": "push"}."""
        with self.lock:
            entry = self.waiting.get(m.get("id"))
        if entry is not None:
            results = m.get("results")
            entry[1] = (
                {"results": results}
                if isinstance(results, dict)
                else {"error": m.get("error") or "malformed"}
            )
            entry[0].set()

    def dropped(self):
        """The link is gone, and every answer with it."""
        with self.lock:
            entries = list(self.waiting.values())
        for entry in entries:
            if not entry[0].is_set():
                entry[1] = {"error": "offline"}
                entry[0].set()

"""The board's second connection to its gateway: the data link.

Large bodies and camera streams go there, so a command does not stand behind
what of them is on its way already. The board opens it (only the board can)
when it has something for it, and closes it IDLE_SECONDS after the last. The
gateway of build BUILD and later gives a ticket for it on each board link, so
only the holder of the present one gets in.

Everything else stays on the board link, also every word about a body: credit,
pause, resume, cancel. Without a data link all goes on there, as before.

A body changes its link at most once: its sender says on the board link how
much of it went there and stops, and goes on only when the other side, which
then has all of that, answers "ok". So the pieces of one body never race each
other. What was on a data link that breaks ends with an error: nobody knows how
much of it arrived. The other end is remote_gateway/worker/src/datalink.ts.

Loaded by path next to board.py, never imports the plugin.
"""

import json
import threading
import time

import websocket

BUILD = 12
# Opened for a body of which more than this is to come, and for a camera that fills the line.
OPEN_BYTES = 1024 * 1024
# While it is there, a body of which more than this is to come takes it.
MOVE_BYTES = 256 * 1024
# An answer that began less than this ago neither opens nor takes it: on a fast line the files of a
# page are through by then, and a change costs them a round trip and a new connection's slow start.
YOUNG_SECONDS = 1.0
# A camera stays on the board link until to send a picture there took longer than this. On a line
# that has room for the video nothing stands behind it, and a second connection brings nothing.
SLOW_SECONDS = 0.1
# While something waits for the board link, a piece on the data link waits, too, or a picture is
# left out; but not longer than this. TCP would give both links half of the line, and the page
# around a video would need twice as long as with one link for all.
WAY_SECONDS = 2.0
# So little of it waits unsent in the kernel (LINK_UNSENT_BYTES of board.py): that cannot give way.
UNSENT_BYTES = 32 * 1024
IDLE_SECONDS = 10  # and then it is closed
ANSWER_SECONDS = 20  # for the gateway's "ok"
STALL_SECONDS = 30  # a send that makes no progress for so long ends the data link
# After it could not be opened, or broke, all stays on the board link for so long, each time
# twice as long, at most AGAIN_MOST.
AGAIN_SECONDS, AGAIN_MOST = 60, 3600
ENDLESS = float("inf")


def to_come(size, done):
    """How much of a body is still to come. One without a known size (None)
    counts as large once MOVE_BYTES of it have passed."""
    if size is None:
        return ENDLESS if done > MOVE_BYTES else 0
    return size - done


class DataLink:
    """`board`: its streams have `down` and `up`, the data link that the rest
    of the answer or of the upload takes, or None."""

    def __init__(self, board, log):
        self.board, self.log = board, log
        self.lock = threading.Lock()  # what follows, and which body is on self.ws
        self.send_lock = threading.Lock()
        self.ticket = self.ws = None
        self.opening = False
        self.epoch = 0  # one more with each close(): a dial that ends later is too late
        self.used = 0.0  # when a body was on it last
        self.again_at, self.pause = 0.0, AGAIN_SECONDS

    # -- open and close ----------------------------------------------------

    def close(self, for_good=True):
        """At once, for example with the board link (`for_good`: its ticket
        ends with it). The caller ends the requests."""
        with self.lock:
            self.epoch += 1
            ws, self.ws, self.opening = self.ws, None, False
            if for_good:
                self.ticket = None
        if ws is not None:
            self._abort(ws)

    def need(self):
        """Open it, unless it is there or was refused a short time ago."""
        with self.lock:
            if (
                self.ws is not None
                or self.opening
                or self.ticket is None
                or time.monotonic() < self.again_at
            ):
                return
            self.opening = True
            args = self.ticket, self.epoch, self.board.generation
        try:
            threading.Thread(target=self._run, args=args, daemon=True).start()
        except RuntimeError:  # no memory for one more thread
            with self.lock:
                self.opening = False
                self._later()

    def sweep(self):
        """Every second: close it when nothing used it for a while."""
        with self.lock:
            ws, now = self.ws, time.monotonic()
            if ws is None:
                return
            if any(s.down is ws or s.up is ws for s in list(self.board.streams.values())):
                self.used = now
            if now - self.used < IDLE_SECONDS:
                return
            self.ws, self.pause = None, AGAIN_SECONDS
        try:
            with self.send_lock:
                ws.send_close()  # its thread sees the answer and ends
        except Exception:  # noqa: BLE001
            self._abort(ws)

    def _later(self):
        """Under self.lock."""
        self.again_at = time.monotonic() + self.pause
        self.pause = min(2 * self.pause, AGAIN_MOST)

    @staticmethod
    def _abort(ws):
        try:
            ws.abort()  # wakes who reads or sends
        except Exception:  # noqa: BLE001
            pass

    def _run(self, ticket, epoch, generation):
        ws = None
        try:
            ws = self.board.dial(self.board.identity, ticket)
            ws.settimeout(STALL_SECONDS)
        except Exception as exc:  # noqa: BLE001
            self.log.info(
                "no second connection for large transfers (%s); they use the first one",
                getattr(exc, "state", None) or type(exc).__name__,
            )
        with self.lock:
            current = epoch == self.epoch
            if current:
                self.opening = False
                self.ws, self.used = ws, time.monotonic()
                if ws is None:
                    self._later()
        try:
            if current:
                if ws is not None:
                    self.log.info("second connection open, for large transfers")
                self.board.credit()  # an upload that waited for it
                if ws is not None:
                    self._read(ws, generation)
        finally:
            if ws is not None:
                self._ended(ws)

    def _read(self, ws, generation):
        abnf = websocket.ABNF
        while True:
            try:
                op, data = ws.recv_data(control_frame=True)
            except websocket.WebSocketTimeoutException:
                if self.ws is not ws:
                    return
                continue  # nothing to read: a download, or a pause
            except (OSError, websocket.WebSocketException):
                return
            if op == abnf.OPCODE_CLOSE or not self.board.permitted(generation):
                return
            if op in (abnf.OPCODE_TEXT, abnf.OPCODE_BINARY):
                self.board.stats["msgs_recv"] += 1
            if op == abnf.OPCODE_BINARY:
                self.board.on_frame(data, ws)
            elif op == abnf.OPCODE_TEXT:
                self._word(ws, data)

    def _word(self, ws, data):
        """Only one is said here: the end of an upload."""
        try:
            m = json.loads(data.decode())
            s = self.board.streams.get(m["id"]) if m["op"] == "req_end" else None
        except (ValueError, KeyError, TypeError):
            return
        if s is not None and s.up is ws:
            s.up = None
            self.board.on_control(m)

    def _drop(self, ws):
        """No body takes it from here on. Its thread sees the end only later."""
        with self.lock:
            if self.ws is ws:  # not closed from here
                self.ws = None
                self._later()

    def _ended(self, ws):
        self._drop(ws)
        for s in list(self.board.streams.values()):
            if s.down is ws or s.up is ws:
                self.board.broke(s)
        self._abort(ws)
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
        self.log.info("second connection closed")

    # -- which link --------------------------------------------------------

    def heard(self, m):
        """A "data" message on the board link."""
        if isinstance(m.get("ticket"), str):
            with self.lock:
                self.ticket = m["ticket"]
                self.again_at, self.pause = 0.0, AGAIN_SECONDS
            return
        s = self.board.streams.get(m.get("id"))
        if s is None:
            return
        if "ok" in m:
            s.moved = m["ok"] is True
            s.answered.set()
            return
        # The rest of an upload comes on the data link. All before it is here.
        if s.up is not None or s.ended or len(s.body) != m.get("at"):
            self.board.broke(s)
            return
        with self.lock:
            s.up = self.ws
        # By a thread of its own: this one reads the board link and never waits to send.
        threading.Thread(target=self._agree, args=(s, s.up is not None), daemon=True).start()

    def _agree(self, s, ok):
        try:
            self.board.send_json({"op": "data", "id": s.id, "ok": ok})
        except Exception:  # noqa: BLE001 -- the board link is gone, and the upload with it
            return
        self.board.credit()

    def takes(self, s):
        """Whether the rest of the upload `s` will come on the data link. Opens
        it for one that is large enough."""
        if s.up is not None:
            return False
        left = to_come(s.meta.get("length"), s.body.stored)
        if left > OPEN_BYTES and self.ws is None:
            self.need()
        return left > MOVE_BYTES and (self.ws is not None or self.opening)

    def choose(self, s):
        """Before a piece of the answer to `s` is sent, by the one thread that
        sends it: s.down says where it goes. Waits for the gateway when the
        rest changes its link; the caller then looks at s.cancelled."""
        left = to_come(s.size, s.sent) if s.down is None else 0
        if left <= MOVE_BYTES:
            return
        if s.size == ENDLESS:  # a camera
            if s.took <= SLOW_SECONDS:
                return
        else:
            s.began = s.began or time.monotonic()
            if time.monotonic() - s.began < YOUNG_SECONDS:
                return
        ws = self.ws
        if ws is None:
            if left > OPEN_BYTES:
                self.need()
            return
        with self.lock:
            if self.ws is not ws:
                return
            s.down = ws  # sweep() leaves it open now
        self.board.send_json({"op": "data", "id": s.id, "at": s.sent})
        end = time.monotonic() + ANSWER_SECONDS
        while not s.answered.wait(0.5):
            if s.cancelled.is_set():
                return
            if time.monotonic() > end:
                self._drop(ws)
                self._abort(ws)
                raise ConnectionError("no answer from the gateway")
        if not s.moved:
            # The gateway has lost it. The answer goes on where it is.
            s.answered.clear()
            s.down = None
            self._drop(ws)
            self._abort(ws)

    def leave_out(self, s, now):
        """Whether the camera stream `s` leaves out its picture of now."""
        if s.down is not None and self.board.send_lock.locked() and now - s.shown < WAY_SECONDS:
            return True
        s.shown = now
        return False

    def give_way(self, s):
        """The same for a file, which leaves nothing out."""
        end = time.monotonic() + WAY_SECONDS
        while (
            s.size != ENDLESS
            and self.board.send_lock.locked()
            and not s.cancelled.is_set()
            and time.monotonic() < end
        ):
            time.sleep(0.01)

    def send(self, ws, data, opcode):
        with self.send_lock:
            ws.send(data, opcode)
        self.board.stats["msgs_sent"] += 1

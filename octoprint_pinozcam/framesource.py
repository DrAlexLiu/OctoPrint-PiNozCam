"""Encoded frame sources for MJPEG, HTTP snapshots, and static files.

Each source exposes the same bounded, interruptible latest-frame interface.
Multipart parsing is isolated in :mod:`mjpegstream`; decoding remains deferred
until a retained frame is consumed. Camera URLs and network exception text may
contain credentials and must never be logged.
"""

import logging
import math
import os
import socket
import stat
import threading
import time
from collections import namedtuple
from io import BytesIO

import requests
from PIL import Image

from pinozcam import lowmem

from . import mjpegstream

# ``identity`` is safe to log; ``url`` may contain credentials and is not.
# The geometry provider is read once at acquisition publication; the encoded
# frame carries that immutable orientation through any later reader delay.
SourceSpec = namedtuple(
    "SourceSpec", "kind identity url geometry_provider")


# Frames remain encoded until selected. ``captured_at`` uses monotonic time;
# ``sequence`` is meaningful only within one source instance. Both times are
# those of the core's Picture (pinozcam/host.py).
EncodedFrame = namedtuple(
    "EncodedFrame", "jpeg_bytes captured_at sequence info began_at",
    defaults=(None, -math.inf))


class FrameSource:
    """Bounded, interruptible source of monotonically sequenced frames."""

    # True while the pictures come on a second way, because the camera
    # refuses the first one or has none. A new source tries the first again.
    # The camera loop builds one when the second way gives nothing.
    fallback = False

    def start(self):
        """Begin acquiring frames without waiting for the first frame."""
        raise NotImplementedError

    def wait_next(self, last_sequence, stop, timeout):
        """Return a newer frame, or None on timeout, stop, or closure."""
        raise NotImplementedError

    def close(self):
        """Release resources and promptly wake blocked waiters."""
        raise NotImplementedError

    def stats(self):
        """Return received, yielded, dropped, errors, and reconnects."""
        raise NotImplementedError

    def overdue(self):
        """True while a request on the second way is over its time limit.

        A webcam plugin can block for good. A new source would leave one
        more thread and connection behind then.
        """
        return False


# ---- shared snapshot fetch/decode ------------------------------------------

# Shared one-shot HTTP timeouts.
SNAPSHOT_CONNECT_TIMEOUT = 5.0
SNAPSHOT_READ_TIMEOUT = 15.0


def _read_bounded(chunks, max_bytes, deadline, deadline_seconds):
    """Join chunks while enforcing byte and absolute monotonic limits."""
    parts = []
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > max_bytes:
            raise OSError(
                f"snapshot passed {max_bytes // (1024 * 1024)} MB and is "
                "still going -- this looks like a stream, not a snapshot")
        if deadline is not None and time.monotonic() > deadline:
            raise OSError(
                f"snapshot still arriving after {deadline_seconds:.0f} s -- this looks "
                "like a stream, not a snapshot")
        parts.append(chunk)
    return b"".join(parts)


def _fetch_snapshot_bytes(url, max_bytes, deadline_seconds):
    """Fetch one encoded snapshot with declared and actual size bounds."""
    deadline = time.monotonic() + deadline_seconds
    response = requests.get(
        url, timeout=(SNAPSHOT_CONNECT_TIMEOUT, SNAPSHOT_READ_TIMEOUT),
        stream=True)
    try:
        response.raise_for_status()
        declared = response.headers.get("Content-Length")
        if declared is not None:
            try:
                if int(declared) > max_bytes:
                    raise OSError(
                        f"camera announced {declared} bytes, over the "
                        f"{max_bytes // (1024 * 1024)} MB limit")
            except ValueError:
                pass                # a junk header is not a reason to fail
        return _read_bounded(
            response.iter_content(chunk_size=64 * 1024),
            max_bytes, deadline, deadline_seconds)
    finally:
        response.close()


def _read_picture_file(url, max_bytes=mjpegstream.MAX_PART_BYTES):
    """The bytes of the picture behind a file:// address.

    Only a file, and not more than max_bytes: a device can have no end, and
    a pipe can have nobody who writes to it.
    """
    path = url.partition("file://")[2]
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise OSError("the camera address is not a file")
    # It can change into a pipe before this open, which must not wait then.
    with open(path, "rb", opener=lambda name, flags: os.open(
            name, flags | getattr(os, "O_NONBLOCK", 0))) as handle:
        raw = handle.read(max_bytes + 1) or b""
    if len(raw) > max_bytes:
        raise OSError("the picture file is larger than "
                      f"{max_bytes // (1024 * 1024)} MB")
    return raw


def _refusal(exc):
    """Why the camera refuses an address, for the log; None for an outage.

    A login (401, 403) or a certificate that is not accepted: the address
    alone is not enough then, now and later. OctoPrint's webcam plugin has
    the login and the certificate setting. A TLS connection that only ends,
    as when a camera restarts, is an outage.
    """
    if isinstance(exc, requests.exceptions.SSLError):
        return None if "EOF occurred" in str(exc) else "SSL error"
    response = getattr(exc, "response", None)
    if response is not None and response.status_code in (401, 403):
        return f"HTTP {response.status_code}"
    return None


def _decode_source_image(raw_bytes):
    """Fully decode bytes now, rather than returning Pillow's lazy image."""
    image = Image.open(BytesIO(raw_bytes))
    lowmem.load(image)
    return image


def _next_backoff(current, cap):
    """Double a retry delay without exceeding its cap."""
    return min(current * 2, cap)


# ---- MjpegFrameSource -----------------------------------------------------

# A way to the pictures is left only when it gave none for this long. A
# camera that restarts or has too many viewers can refuse for a moment, and
# its snapshots can have another shape, which suspends the Undetect Zone.
KEEP_WAY_SECONDS = 30.0
# A stream that has given no picture at all: its address can be wrong or old.
FIRST_PICTURE_SECONDS = 5.0
# The stream waits this long for the answer of the snapshots. A later answer
# counts too.
SNAPSHOT_ANSWER_SECONDS = 1.0

MJPEG_CONNECT_TIMEOUT = 5.0
# The per-read timeout is also the bound on a stalled close operation.
MJPEG_STALL_TIMEOUT = 15.0
MJPEG_INITIAL_BACKOFF = 0.1
MJPEG_MAX_BACKOFF = 5.0
# The most that one read of the stream takes; it returns what has arrived.
MJPEG_CHUNK_SIZE = 64 * 1024
# Reconnect rather than accept indefinitely misaligned MIME parts.
MJPEG_MAX_CONSECUTIVE_INVALID = 5
# Condition.wait cannot also watch the caller's Event, so poll it promptly.
_STOP_POLL_INTERVAL = 0.1

_JPEG_SOI = b"\xff\xd8"


# The camera fills the buffers when nobody has read for this long, and they
# are empty when a read took this long.
READ_LATE_SECONDS = 0.01


def _arrived(response, max_bytes, since):
    """The body of an endless response, each piece as soon as it arrives,
    and a time before which nothing of that piece was here. `since` is that
    of the request.

    Not iter_content(): it waits until a piece is full, so the end of each
    picture came with the next one, 200 ms late at 5 pictures/s. It also
    took 19 % of a core of a Jetson Orin for 30 pictures/s in 1 KB pieces;
    this takes 3 %.
    """
    # http.client's response: only new versions of urllib3 have a read1().
    read1 = getattr(getattr(response.raw, "_fp", None), "read1", None)
    if read1 is None or response.headers.get("Content-Encoding"):
        # It keeps what it has read or unpacked, and does not tell when.
        for piece in response.iter_content(chunk_size=min(max_bytes, 1024)):
            yield piece, since
        return
    late, left_at = False, time.monotonic()
    while True:
        asked_at = time.monotonic()
        if not late and asked_at - left_at > READ_LATE_SECONDS:
            late, since = True, left_at
        piece = read1(max_bytes)
        if not piece:
            return
        left_at = time.monotonic()
        if left_at - asked_at > READ_LATE_SECONDS:
            late = False
        if not late:
            since = asked_at
        yield piece, since


def _looks_like_jpeg(data):
    """Check the JPEG SOI marker without decoding the frame."""
    return len(data) >= 4 and data[:2] == _JPEG_SOI


class MjpegFrameSource(FrameSource):
    """Read MJPEG on one background thread into a capacity-one slot.

    Errors clear the slot and reconnect to the same URL with bounded
    exponential backoff. Source selection is handled elsewhere.

    `snapshots`, an unstarted source of the same camera, takes over when the
    camera refuses the stream (_refusal): at once when the stream has given
    no picture yet, else when the refusals last KEEP_WAY_SECONDS. After an
    outage it takes over only when it gives a picture and the stream still
    does not (_outlasted).
    """

    def __init__(self, spec, logger=None,
                 connect_timeout=MJPEG_CONNECT_TIMEOUT,
                 stall_timeout=MJPEG_STALL_TIMEOUT,
                 chunk_size=MJPEG_CHUNK_SIZE,
                 max_part_bytes=mjpegstream.MAX_PART_BYTES,
                 max_consecutive_invalid=MJPEG_MAX_CONSECUTIVE_INVALID,
                 initial_backoff=MJPEG_INITIAL_BACKOFF,
                 max_backoff=MJPEG_MAX_BACKOFF, snapshots=None):
        """Build the source without connecting; start() launches it."""
        self._spec = spec
        self._logger = logger or logging.getLogger(__name__)
        self._connect_timeout = connect_timeout
        self._stall_timeout = stall_timeout
        self._chunk_size = chunk_size
        self._snapshots = snapshots
        self._max_part_bytes = max_part_bytes
        self._max_consecutive_invalid = max_consecutive_invalid
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff
        self._backoff = initial_backoff

        # Shared by the reader and all waiters.
        self._cv = threading.Condition()
        self._latest = None
        self._last_yielded_sequence = 0
        self._sequence = 0
        self._closed = False
        self._down = False
        self._counts = dict(received=0, yielded=0, dropped=0, errors=0,
                            reconnects=0)
        # For _outlasted(): when the last picture came, the thread that asks
        # the snapshots, when it may ask, and when they gave a picture.
        self._picture_at = self._ask_at = time.monotonic()
        self._asking = None
        self._snapshots_worked_at = -math.inf

        self._stop = threading.Event()
        self._thread = None
        # Network I/O must not block the frame condition variable.
        self._resp_lock = threading.Lock()
        self._response = None

    def start(self):
        """Atomically create and launch at most one reader thread."""
        with self._cv:
            if self._closed:
                raise ValueError(
                    "cannot start() a closed MjpegFrameSource")
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._run, name="pinozcam-mjpeg-reader",
                daemon=True)
            self._thread.start()

    def wait_next(self, last_sequence, stop, timeout):
        """Wait for a newer frame while polling the caller's stop Event."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while not self.fallback:
                if (self._latest is not None
                        and self._latest.sequence > last_sequence):
                    frame = self._latest
                    self._last_yielded_sequence = frame.sequence
                    self._counts["yielded"] += 1
                    return frame
                if self._closed:
                    return None
                if stop is not None and stop.is_set():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cv.wait(min(remaining, _STOP_POLL_INTERVAL))
        # The numbers go on from the last frame of the stream.
        frame = self._snapshots.wait_next(
            max(0, last_sequence - self._sequence), stop,
            max(0.0, deadline - time.monotonic()))
        if frame is None:
            return None
        return frame._replace(sequence=frame.sequence + self._sequence)

    def close(self):
        """Stop, interrupt the active socket, and wake all waiters."""
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._cv.notify_all()
        self._stop.set()
        with self._resp_lock:
            response = self._response
        if response is not None:
            self._interrupt_response(response)
        if self._thread is not None:
            self._thread.join(
                timeout=self._connect_timeout + self._stall_timeout)
        if self._snapshots is not None:
            self._snapshots.close()

    @staticmethod
    def _interrupt_response(response):
        """Interrupt a blocked recv without racing response.close().

        Failure is bounded by the read timeout; only the reader thread owns
        response close.
        """
        try:
            response.raw._fp.fp.raw._sock.shutdown(socket.SHUT_RDWR)
        except Exception:                   # noqa: BLE001
            pass

    def stats(self):
        """See FrameSource.stats -- exactly the five required keys."""
        with self._cv:
            counts = dict(self._counts)
        if self.fallback:
            for key, value in self._snapshots.stats().items():
                counts[key] += value
        return counts

    def overdue(self):
        """See FrameSource.overdue."""
        return self.fallback and self._snapshots.overdue()

    # ---- reader thread -----------------------------------------------

    def _run(self):
        """Reconnect after every stream end until stopped."""
        attempt = 0
        # The first of the refusals that came one after the other, or None.
        refused_since = None
        self._picture_at = time.monotonic()
        while not self._stop.is_set():
            if attempt > 0:
                with self._cv:
                    self._counts["reconnects"] += 1
            attempt += 1
            pictures, tried_at = self._sequence, time.monotonic()
            ended = "it ends"
            try:
                self._stream_once()
                refused_since = None
            except Exception as exc:          # noqa: BLE001
                ended = type(exc).__name__
                with self._cv:
                    self._counts["errors"] += 1
                    self._clear_latest_locked()
                self._down = True
                refusal = _refusal(exc)
                now = time.monotonic()
                if refusal is None:
                    refused_since = None
                elif refused_since is None or self._sequence != pictures:
                    refused_since = now
                if (refusal is not None
                        and (not self._sequence
                             or now - refused_since >= KEEP_WAY_SECONDS)
                        and self._use_snapshots(
                            "The camera refuses its stream address", refusal)):
                    return
                # URL and exception text may both contain camera credentials.
                self._logger.warning(
                    "MJPEG stream error (%s), reconnecting: %s",
                    self._spec.identity, type(exc).__name__)
            if self._stop.is_set():
                return
            if self._outlasted(tried_at) and self._use_snapshots(
                    "The stream address of the camera gives no picture", ended):
                return
            if self._stop.wait(self._backoff):
                return
            self._backoff = _next_backoff(self._backoff, self._max_backoff)

    def _outlasted(self, tried_at):
        """True when the stream is away for long and the snapshots are not.

        `tried_at` is when the last try of the stream began. The snapshots
        must give a picture first, and the stream then has one more try: a
        camera that only restarted has both again and keeps its stream. A
        camera that is off gives neither and is asked again after
        KEEP_WAY_SECONDS. A thread asks, because a webcam plugin can block
        and the stream must go on; there is never a second one beside it.
        """
        now = time.monotonic()
        if (self._snapshots is None or now - self._picture_at < (
                KEEP_WAY_SECONDS if self._sequence else FIRST_PICTURE_SECONDS)):
            return False
        if self._picture_at <= self._snapshots_worked_at <= tried_at:
            return True
        if now >= self._ask_at and (
                self._asking is None or not self._asking.is_alive()):
            self._ask_at = now + KEEP_WAY_SECONDS
            self._asking = threading.Thread(
                target=self._ask_snapshots, name="pinozcam-snapshot-question",
                daemon=True)
            self._asking.start()
            self._asking.join(SNAPSHOT_ANSWER_SECONDS)
        if self._snapshots_worked_at >= self._picture_at:
            self._backoff = self._initial_backoff
        return False

    def _ask_snapshots(self):
        """Note when the snapshots give a picture (_outlasted)."""
        if self._snapshots.works():
            self._snapshots_worked_at = time.monotonic()

    def _use_snapshots(self, what, why):
        """Let the snapshot source take over; False when it must not."""
        if self._snapshots is None:
            return False
        with self._cv:
            if self._closed:
                return True
            self._snapshots.start()
            self.fallback = True
            self._cv.notify_all()
        self._logger.warning(
            "%s (%s). Detection uses the snapshots of this camera instead: %s",
            what, why, self._spec.identity)
        return True

    def _clear_latest_locked(self):
        """Clear an unconsumed pre-error frame while preserving sequence.

        Caller holds _cv. Clean EOF deliberately retains a published frame,
        because short finite streams may publish and end before a waiter runs.
        """
        self._latest = None

    def _stream_once(self):
        """One connection attempt: connect, parse, publish, until the
        stream ends for any reason or stop() fires."""
        # When the part that comes now began at the earliest: with the
        # request, or with the piece that has the end of the one before.
        began_at = time.monotonic()
        stall = self._stall_timeout
        if not self._sequence and self._snapshots_worked_at >= self._picture_at:
            # The last try of a stream without any picture (_outlasted).
            stall = min(stall, FIRST_PICTURE_SECONDS)
        response = requests.get(
            self._spec.url, stream=True, timeout=(self._connect_timeout, stall))
        with self._resp_lock:
            self._response = response
        try:
            response.raise_for_status()
            boundary = mjpegstream.parse_boundary(
                response.headers.get("Content-Type", ""))
            parser = mjpegstream.MultipartParser(
                boundary, max_part_bytes=self._max_part_bytes)
            consecutive_invalid = 0
            for chunk, since in _arrived(response, self._chunk_size,
                                         began_at):
                if self._stop.is_set():
                    return
                if not chunk:
                    continue
                for part in parser.feed(chunk):
                    with self._cv:
                        self._counts["received"] += 1
                    if _looks_like_jpeg(part.body):
                        consecutive_invalid = 0
                        self._backoff = self._initial_backoff
                        self._publish(part.body, began_at)
                    else:
                        consecutive_invalid += 1
                        with self._cv:
                            self._counts["errors"] += 1
                        if (consecutive_invalid
                                >= self._max_consecutive_invalid):
                            self._logger.warning(
                                "MJPEG stream (%s) gave up after %d "
                                "consecutive invalid parts",
                                self._spec.identity, consecutive_invalid)
                            return
                    began_at = since
        finally:
            response.close()
            with self._resp_lock:
                self._response = None

    def _publish(self, jpeg_bytes, began_at=-math.inf):
        """Publish into the capacity-one slot and count unread overwrites."""
        captured_at = time.monotonic()
        # Before the lock: it can read settings, and the detector waits for
        # the lock.
        provider = self._spec.geometry_provider
        info = provider() if callable(provider) else None
        with self._cv:
            if self._closed:
                return
            if (self._latest is not None
                    and self._latest.sequence
                    > self._last_yielded_sequence):
                self._counts["dropped"] += 1
            self._sequence += 1
            self._latest = EncodedFrame(
                jpeg_bytes, captured_at, self._sequence, info, began_at)
            self._cv.notify_all()
        self._picture_at = captured_at
        if self._down:
            self._down = False
            self._logger.info(
                "MJPEG stream recovered: %s", self._spec.identity)


# ---- HttpSnapshotFrameSource -----------------------------------------------

# Minimum start-to-start interval; slow requests are never followed by bursts.
HTTP_SNAPSHOT_MIN_INTERVAL = 0.1
# Per-read timeouts do not bound a response that continually dribbles bytes.
HTTP_SNAPSHOT_DEADLINE = 20.0
HTTP_SNAPSHOT_INITIAL_BACKOFF = 0.1
HTTP_SNAPSHOT_MAX_BACKOFF = 5.0


class HttpSnapshotFrameSource(FrameSource):
    """Poll snapshots into a capacity-one slot without overlapping GETs.

    Failed ticks clear stale data and use bounded exponential backoff. Slow
    requests reduce the effective rate rather than creating catch-up bursts.

    `provider`, a function that returns the byte chunks of one picture, is
    the webcam plugin's own way. It is used when the camera refuses the
    address (_refusal) or when there is no address (spec.url is empty).
    """

    def __init__(self, spec, logger=None,
                 min_interval=HTTP_SNAPSHOT_MIN_INTERVAL,
                 deadline_seconds=HTTP_SNAPSHOT_DEADLINE,
                 max_bytes=mjpegstream.MAX_PART_BYTES,
                 initial_backoff=HTTP_SNAPSHOT_INITIAL_BACKOFF,
                 max_backoff=HTTP_SNAPSHOT_MAX_BACKOFF, provider=None):
        """Build the source without connecting; start() launches it."""
        self._spec = spec
        self._logger = logger or logging.getLogger(__name__)
        self._provider = provider
        self.fallback = provider is not None and not spec.url
        self._min_interval = min_interval
        self._deadline_seconds = deadline_seconds
        self._max_bytes = max_bytes
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff
        self._backoff = initial_backoff

        # Shared by the poller and all waiters.
        self._cv = threading.Condition()
        self._latest = None
        self._last_yielded_sequence = 0
        self._sequence = 0
        self._closed = False
        self._down = False
        self._counts = dict(received=0, yielded=0, dropped=0, errors=0,
                            reconnects=0)

        self._stop = threading.Event()
        self._thread = None
        self._tick_start = None

    def start(self):
        """Atomically create and launch at most one poller thread."""
        with self._cv:
            if self._closed:
                raise ValueError(
                    "cannot start() a closed HttpSnapshotFrameSource")
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._run, name="pinozcam-snapshot-poller",
                daemon=True)
            self._thread.start()

    def wait_next(self, last_sequence, stop, timeout):
        """Wait for a newer frame while polling the caller's stop Event."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                if (self._latest is not None
                        and self._latest.sequence > last_sequence):
                    frame = self._latest
                    self._last_yielded_sequence = frame.sequence
                    self._counts["yielded"] += 1
                    return frame
                if self._closed:
                    return None
                if stop is not None and stop.is_set():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cv.wait(min(remaining, _STOP_POLL_INTERVAL))

    def close(self):
        """Stop the poller and wake waiters within one bounded fetch."""
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._cv.notify_all()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(
                timeout=SNAPSHOT_CONNECT_TIMEOUT + self._deadline_seconds
                + SNAPSHOT_READ_TIMEOUT)

    def stats(self):
        """Return source counters; reconnects is always zero."""
        with self._cv:
            return dict(self._counts)

    def overdue(self):
        """See FrameSource.overdue."""
        started = self._tick_start
        return (started is not None
                and time.monotonic() - started > self._deadline_seconds)

    # ---- poller thread -------------------------------------------------

    def _run(self):
        """Run non-overlapping fetches, backing off after failures."""
        while not self._stop.is_set():
            tick_start = self._tick_start = time.monotonic()
            if self._try_fetch_one():
                self._backoff = self._initial_backoff
                elapsed = time.monotonic() - tick_start
                remaining = self._min_interval - elapsed
                if remaining > 0 and self._stop.wait(remaining):
                    return
            else:
                if self._stop.wait(self._backoff):
                    return
                self._backoff = _next_backoff(
                    self._backoff, self._max_backoff)

    def _fetch(self):
        """The bytes of one picture, from the address or the webcam plugin."""
        if not self.fallback:
            try:
                return _fetch_snapshot_bytes(
                    self._spec.url, self._max_bytes, self._deadline_seconds)
            except requests.RequestException as exc:
                refusal = _refusal(exc)
                if refusal is None or self._provider is None:
                    raise
            self.fallback = True
            self._logger.warning(
                "The camera refuses its snapshot address (%s). Detection "
                "gets the pictures through OctoPrint's webcam plugin "
                "instead: %s", refusal, self._spec.identity)
        deadline = time.monotonic() + self._deadline_seconds
        return _read_bounded(self._provider(), self._max_bytes, deadline,
                             self._deadline_seconds)

    def works(self):
        """True when the camera gives a snapshot now; it is not published.

        For the owner of a source that has not started.
        """
        try:
            return _looks_like_jpeg(self._fetch())
        except Exception as exc:                          # noqa: BLE001
            # URL and exception text may both contain camera credentials.
            self._logger.debug(
                "No snapshot either (%s): %s", self._spec.identity,
                type(exc).__name__)
            return False

    def _try_fetch_one(self):
        """Fetch, cheaply validate, and publish one encoded frame.

        Full decoding is deferred to the consumer. SOI-valid corrupt data may
        therefore retry at the normal poll rate rather than error backoff.
        """
        began_at = time.monotonic()
        try:
            raw = self._fetch()
        except Exception as exc:                          # noqa: BLE001
            with self._cv:
                self._counts["errors"] += 1
                self._clear_latest_locked()
            self._down = True
            # URL and exception text may both contain camera credentials.
            self._logger.warning(
                "HTTP snapshot fetch failed (%s), retrying: %s",
                self._spec.identity, type(exc).__name__)
            return False
        with self._cv:
            self._counts["received"] += 1
        if not _looks_like_jpeg(raw):
            with self._cv:
                self._counts["errors"] += 1
                self._clear_latest_locked()
            self._down = True
            self._logger.warning(
                "HTTP snapshot did not look like a JPEG (%s), "
                "retrying", self._spec.identity)
            return False
        self._publish(raw, began_at)
        return True

    def _clear_latest_locked(self):
        """Atomically clear a pre-failure frame without resetting sequence."""
        self._latest = None

    def _publish(self, jpeg_bytes, began_at=-math.inf):
        """Publish into the capacity-one slot and count unread overwrites."""
        captured_at = time.monotonic()
        # Before the lock: it can read settings, and the detector waits for
        # the lock.
        provider = self._spec.geometry_provider
        info = provider() if callable(provider) else None
        with self._cv:
            if self._closed:
                return
            if (self._latest is not None
                    and self._latest.sequence
                    > self._last_yielded_sequence):
                self._counts["dropped"] += 1
            self._sequence += 1
            self._latest = EncodedFrame(
                jpeg_bytes, captured_at, self._sequence, info, began_at)
            self._cv.notify_all()
        if self._down:
            self._down = False
            self._logger.info(
                "HTTP snapshot recovered: %s", self._spec.identity)


# ---- StaticFileFrameSource --------------------------------------------

# A static file has no native cadence; synthesize the same 10 fps ceiling.
STATIC_FILE_TICK_SECONDS = 0.1


class StaticFileFrameSource(FrameSource):
    """Cache one validated file and synthesize a logical 10 fps stream.

    Sequence and capture time derive from monotonic elapsed time, so no
    producer thread is needed. The file is read once per source instance.
    """

    def __init__(self, spec, logger=None,
                 tick_seconds=STATIC_FILE_TICK_SECONDS):
        """Build the source without reading; start() performs disk I/O."""
        self._spec = spec
        self._logger = logger or logging.getLogger(__name__)
        self._tick_seconds = tick_seconds

        # Serializes start/close and protects cached state and counters.
        # _closed is also the wake-up primitive for waiters.
        self._lock = threading.Lock()
        self._jpeg_bytes = None
        self._start_monotonic = self._read_at = None
        self._counts = dict(received=0, yielded=0, dropped=0, errors=0,
                            reconnects=0)
        self._closed = threading.Event()

    def start(self):
        """Read, fully validate, and cache the file once."""
        with self._lock:
            if self._closed.is_set():
                raise ValueError(
                    "cannot start() a closed StaticFileFrameSource")
            if self._jpeg_bytes is not None:
                return
            self._read_at = time.monotonic()
            jpeg_bytes = self._read_and_validate()
            self._jpeg_bytes = jpeg_bytes
            self._start_monotonic = time.monotonic()
            self._counts["received"] = 1

    def _read_and_validate(self):
        """Read raw file bytes and verify a complete Pillow decode."""
        raw = _read_picture_file(self._spec.url)
        _decode_source_image(raw)
        return raw

    def wait_next(self, last_sequence, stop, timeout):
        """Wait for a synthesized tick, caller stop, timeout, or close.

        The closed check and cached-state read must share _lock with close();
        monotonic time would otherwise keep synthesizing frames after closure.
        The _closed Event wakes waiters immediately; caller stop is polled.
        """
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._closed.is_set():
                    return None
                jpeg_bytes = self._jpeg_bytes
                start_monotonic = self._start_monotonic
            if jpeg_bytes is not None:
                sequence = self._sequence_at(
                    time.monotonic(), start_monotonic)
                if sequence > last_sequence:
                    with self._lock:
                        self._counts["yielded"] += 1
                    provider = self._spec.geometry_provider
                    return EncodedFrame(
                        jpeg_bytes,
                        self._captured_at(sequence, start_monotonic), sequence,
                        provider() if callable(provider) else None,
                        self._read_at)
            if stop is not None and stop.is_set():
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sleep_for = min(remaining, _STOP_POLL_INTERVAL)
            if jpeg_bytes is not None:
                sleep_for = min(sleep_for, self._time_until_next_tick(
                    start_monotonic))
            if self._closed.wait(max(sleep_for, 0.0)):
                return None

    def close(self):
        """Serialize with start() and wake all waiters."""
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()

    def stats(self):
        """Return counters; only received and yielded can be nonzero."""
        with self._lock:
            return dict(self._counts)

    # ---- sequence/timing arithmetic ------------------------------------

    def _sequence_at(self, now, start_monotonic):
        """Return the due sequence, with sequence 1 immediately available."""
        elapsed = now - start_monotonic
        if elapsed < 0:
            # Defensive: monotonic clocks should not move backward.
            elapsed = 0.0
        return int(elapsed // self._tick_seconds) + 1

    def _captured_at(self, sequence, start_monotonic):
        """Return the nominal tick time, independent of scheduling jitter."""
        return start_monotonic + (sequence - 1) * self._tick_seconds

    def _time_until_next_tick(self, start_monotonic):
        """Return seconds until the next synthesized sequence is due."""
        now = time.monotonic()
        current = self._sequence_at(now, start_monotonic)
        next_due = self._captured_at(current + 1, start_monotonic)
        return max(0.0, next_due - now)

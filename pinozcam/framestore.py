"""Thread-safe storage for analysis and live-view frames."""

import re
import secrets
import threading
import time
from collections import deque

# Keep enough superseded frames to complete in-flight browser fetches.
# Low-memory boards keep none (lowmem.py, set_history).
HISTORY = 2
JPEG_CACHE = 3
# A camera frame older than this is not worth serving as "live".
CAMERA_FRESH = 2.0
# The live-view camera JPEG is re-encoded at most this often.
CAMERA_JPEG_MAX_AGE = 1.0
# Random bytes in the boot token (96 bits): two lifetimes of one board
# never share a token in practice.
BOOT_TOKEN_BYTES = 12


class FrameStore:
    """Store UI frames while serialising state and JPEG-cache updates."""

    def __init__(self, history=HISTORY, boot=None):
        """Create empty frame slots, history and encode caches.

        `boot` replaces the random boot token; tests pass a fixed one.
        """
        self._lock = threading.Lock()
        # Shared with camera.py; always acquire before a state lock.
        self.encode_lock = threading.Lock()
        self._analysis = None
        self._history = deque(maxlen=max(0, int(history)))
        self._jpeg = {}
        self._camera = None
        self._seq = 0
        # The live-view camera JPEG ({'time', 'etag', 'jpeg'}) or None, and
        # the version its ETag carries: +1 for every JPEG stored, so two
        # different pictures never share an ETag, even inside one second.
        self._camera_jpeg = None
        self._camera_version = 0
        # The cache generation. invalidate() bumps it; an encode that read
        # an older one finished after the invalidation and is not stored.
        self._generation = 0
        # Names this store's lifetime in every frame ETag. The sequence
        # restarts at zero in each process. Without the token, a browser that
        # asks with the "a17" of before a restart would get a 304 for the new
        # "a17" and keep the picture of the last print under the new boxes.
        self.boot = (secrets.token_hex(BOOT_TOKEN_BYTES) if boot is None
                     else str(boot))
        self._camera_fid = re.compile(
            r"c%s-v?[0-9]+\Z" % re.escape(self.boot))

    def set_history(self, history):
        """Change how many superseded analysis frames are kept."""
        with self._lock:
            self._history = deque(self._history, maxlen=max(0, int(history)))

    # ---- ids -----------------------------------------------------------

    def analysis_etag(self, frame_id):
        """The /frame.jpg fid and ETag of analysis frame `frame_id`."""
        return f"a{self.boot}-{frame_id}"

    def camera_fid(self, when):
        """The /check fid of the live camera picture at monotonic `when`.

        It moves once a second, which is what makes an open tab fetch
        /frame.jpg again; the picture it gets back carries its own ETag
        (store_camera_jpeg). monotonic() restarts when the board reboots,
        so the boot token keeps a pre-reboot fid from matching too.
        """
        return f"c{self.boot}-{int(when)}"

    def is_camera_fid(self, fid):
        """True for a camera fid or ETag of THIS store's lifetime."""
        return (isinstance(fid, str)
                and self._camera_fid.match(fid) is not None)

    # ---- publishing ----------------------------------------------------

    def publish_analysis(self, frame, when, boxes, severity=0.0,
                         alarming=False):
        """Record the frame the detector just judged. Returns its id.

        `frame` is the picture the boxes belong to: an image.AnalysisFrame,
        which decodes itself only when it is shown, or a PIL image. It is
        stored with them and handed out by id only, so no reader can put
        them on another picture. The frame it replaces stays servable: /check has advertised that
        id to every open tab and the fetch for it may still be in flight.
        """
        with self._lock:
            self._seq += 1
            if self._analysis is not None:
                self._history.append((self._analysis['frame_id'],
                                      self._analysis['frame']))
            self._analysis = {
                'frame': frame,
                'frame_id': self._seq,
                'time': when,
                'boxes': boxes,
                'severity': severity,
                # The alert flash follows the criterion, not box colour.
                'alarming': alarming,
            }
            return self._seq

    def publish_camera(self, image, when, input=None, replace_jpeg=False):
        """Commit a live frame only while its bound core input is current.

        Check at the write, under the same lock as invalidate(): a delayed
        caller cannot restore a frame after a geometry transaction cleared
        it. Input checks read core flags and the buffer epoch, never mask or
        settings IO. Invalidation releases the buffer lock before taking
        this state lock; callers must preserve that lock order.

        `replace_jpeg` also drops the live-view JPEG in the same step, so
        the next request encodes this frame instead of serving the
        placeholder it replaces.

        `image` is a turned RGB PIL image or, when the daemon scored it,
        the camera's Picture (JPEG bytes); readers decode the latter on
        demand (ImageMixin.decoded_view / live_view_jpeg).
        """
        with self._lock:
            if input is not None and not input.current:
                return False
            self._camera = (image, when)
            if replace_jpeg:
                self._drop_camera_jpeg_locked()
            return True

    # ---- reading -------------------------------------------------------

    def analysis(self, hold, with_generation=False):
        """Return the current analysis if it is younger than hold.

        `with_generation`: return (analysis, generation) instead, the
        cache generation read in the same locked section as the frame --
        what jpeg() needs to refuse caching a frame invalidated since.
        """
        with self._lock:
            latest = self._analysis
            generation = self._generation
        if latest is not None and not _fresh(latest['time'], hold):
            latest = None
        return (latest, generation) if with_generation else latest

    def frame_for(self, etag, with_generation=False):
        """Return the exact frame for an analysis ETag, or None.

        `with_generation`: return (frame, generation), as analysis() does.
        """
        found = None
        with self._lock:
            generation = self._generation
            latest = self._analysis
            if (latest is not None
                    and etag == self.analysis_etag(latest['frame_id'])):
                found = latest['frame']
            else:
                for fid, held in self._history:
                    if etag == self.analysis_etag(fid):
                        found = held
                        break
        return (found, generation) if with_generation else found

    def camera(self, max_age=CAMERA_FRESH):
        """The sampler's frame if it is fresh enough, else None.

        A PIL image or a Picture, as publish_camera() stored it.
        """
        with self._lock:
            held = self._camera
        if held is None:
            return None
        return held[0] if _fresh(held[1], max_age) else None

    def camera_raw(self, with_generation=False):
        """The sampler's frame and its timestamp, unjudged, or None.

        `with_generation`: return (that, generation), read in one locked
        section, for store_camera_jpeg().
        """
        with self._lock:
            if with_generation:
                return self._camera, self._generation
            return self._camera

    # ---- the JPEG cache -------------------------------------------------

    def generation(self):
        """The cache generation; pass it back to store_camera_jpeg()."""
        with self._lock:
            return self._generation

    def camera_jpeg(self, max_age=CAMERA_JPEG_MAX_AGE):
        """(etag, jpeg) of the live-view JPEG while it is fresh, else None."""
        with self._lock:
            held = self._camera_jpeg
        if held is None or time.monotonic() - held['time'] >= max_age:
            return None
        return held['etag'], held['jpeg']

    def store_camera_jpeg(self, jpeg, when, generation):
        """Store a live-view JPEG encoded at `when`. Returns its ETag.

        Returns None, storing nothing, when the cache was invalidated since
        `generation` was read: the JPEG may show a frame or a mask that is
        gone, and must not come back after the invalidation.
        """
        with self._lock:
            if generation != self._generation:
                return None
            self._camera_version += 1
            etag = f"c{self.boot}-v{self._camera_version}"
            self._camera_jpeg = {'time': when, 'etag': etag, 'jpeg': jpeg}
            return etag

    def _drop_camera_jpeg_locked(self):
        """Forget the live-view JPEG and retire encodes in flight."""
        self._generation += 1
        self._camera_jpeg = None

    def cached_jpeg(self, etag):
        """The JPEG already encoded for exactly `etag`, or None.

        Lets a superseded frame that was already shown be shown again (the
        browser reverting after a miss) without keeping its pixels; with
        history 0 that is the only way back to it.
        """
        with self._lock:
            return self._jpeg.get(etag)

    def jpeg(self, etag, frame, encode, generation=None):
        """The encoded frame for `etag`, encoding it once if need be.

        `encode(frame)` may decode the frame first, and returns None when it
        cannot be read; then this does too, and nothing is cached.

        `generation` is the cache generation read together with `frame`
        (analysis() / frame_for() with_generation=True). If the store was
        invalidated since, the frame is encoded for this request but not
        cached: waiting for encode_lock is time enough for an
        invalidation, and a generation read only after the wait would let a
        frame of before it come back. None reads it now, for a caller
        whose frame cannot have been invalidated.
        """
        if generation is None:
            generation = self.generation()
        with self._lock:
            cached = self._jpeg.get(etag)
        if cached is not None:
            return cached
        # Encode outside the state lock and re-check after serialisation.
        with self.encode_lock:
            with self._lock:
                cached = self._jpeg.get(etag)
            if cached is not None:
                return cached
            data = encode(frame)
            if data is None:
                return None
            with self._lock:
                # Invalidated meanwhile: this request still gets the
                # pixels it asked for, but they are not cached again.
                if generation == self._generation:
                    self._jpeg[etag] = data
                    while len(self._jpeg) > JPEG_CACHE:
                        self._jpeg.pop(next(iter(self._jpeg)))
        return data

    # ---- invalidation ---------------------------------------------------

    def invalidate(self):
        """Atomically discard all frames and encodings, preserving the ID.

        The one invalidation of every picture cache: analysis frames and
        their JPEGs, the camera frame and the live-view JPEG. It bumps the
        generation, so an encode already running cannot store its result.
        """
        with self._lock:
            self._analysis = None
            self._history.clear()
            self._jpeg = {}
            self._camera = None
            self._drop_camera_jpeg_locked()


def _fresh(when, limit):
    """True while `when` is within `limit` seconds of now."""
    return time.monotonic() - when <= limit

"""A bounded buffer for candidate frames between capture and AI.

The sampler writes candidates here, and the detector takes from it. This
keeps capture and inference loosely coupled and avoids dropping every frame
while inference is running.
"""

import math
import threading
import time
from collections import namedtuple

# Unmeasured frames carry no useful sharpness signal yet still preserve
# continuity while the buffer is shallow.
UNMEASURED = float("-inf")

# Score a new frame once this many candidates are waiting: with two to
# compare, the sharper one can win. Below it a score would compare against
# nothing, so the first frames are inserted unscored. Two, not three, keeps
# selection working at the smallest capacity (2, used on low-memory boards).
MEASURE_FROM_DEPTH = 2
# How many candidates are retained for selection and resilience through
# transient blur episodes.
DEFAULT_CAPACITY = 5
# Keep age and latency bounded. Also controls the maximum backward jump
# in scene timing from score-only selection.
DEFAULT_MAX_AGE = 4.0

# `image` is the picture as the sampler kept it: the camera's Picture (JPEG
# bytes and the turn still to apply) when the daemon scored it, or a
# decoded, turned RGB PIL image from the Pillow path. Whoever needs its
# pixels decodes the former (image.py AnalysisFrame and decoded_view).
# `context_id` is the native protocol's id of the conditions it was taken
# under (native_sampler.py), 0 without a daemon that knows them.
# `began_at` is that of the camera's Picture.
Candidate = namedtuple(
    "Candidate", "image score captured_at context_id began_at",
    defaults=(0, -math.inf))


def is_decoded(candidate):
    """True for a candidate holding decoded pixels rather than a JPEG.

    By the Picture contract (host.py) rather than its class: this module
    imports nothing of the package, so its source also runs on its own.
    """
    return not isinstance(getattr(candidate.image, "data", None), bytes)


class FrameBuffer:
    """Thread-safe candidate cache with bounded depth and age.

    Rules that protect correctness:
    - Expire stale candidates before scoring/selection decisions.
    - Evict the lowest score candidate when over capacity.
    - Select by highest score and return/remove the chosen candidate.
    - Gate live-view publishing on put() acceptance so stale epochs are
      never shown.

    One producer, any number of consumers.
    """

    def __init__(self, capacity=DEFAULT_CAPACITY, max_age=DEFAULT_MAX_AGE,
                 measure_from_depth=MEASURE_FROM_DEPTH,
                 decoded_capacity=None):
        """Build an empty buffer.

        capacity is how many candidates are held, max_age how long one stays
        eligible, and measure_from_depth the queue depth below which sharpness
        is not scored at all -- see the class docstring for why each exists.
        decoded_capacity bounds how many of them may be decoded images (a
        1080p frame is 8 MB in Pillow, its JPEG 0.1-0.3 MB); None: capacity.
        """
        self._cv = threading.Condition()
        self._items = []
        self._capacity = max(1, int(capacity))
        self._decoded_capacity = (
            self._capacity if decoded_capacity is None
            else max(1, min(self._capacity, int(decoded_capacity))))
        self._max_age = float(max_age)
        self._measure_from_depth = int(measure_from_depth)
        self._closed = False
        # Bump when a pending grab can no longer be shown or used:
        # camera settings, masking or print state changed while it was
        # in flight.
        self._epoch = 0
        self._counts = dict(produced=0, measured=0, taken=0, expired=0,
                            evicted=0, starved=0, stale_epoch=0)

    @property
    def capacity(self):
        """How many candidates are kept. Constant for the object's life."""
        return self._capacity

    @property
    def decoded_capacity(self):
        """How many of the candidates may hold decoded pixels."""
        return self._decoded_capacity

    @property
    def measure_from_depth(self):
        """Depth at which scoring starts paying for itself."""
        return self._measure_from_depth

    @property
    def epoch(self):
        """Read before a grab; hand back to put() when it lands."""
        with self._cv:
            return self._epoch

    def bump_epoch(self):
        """Discard everything held, and everything already in flight.

        Returns the new epoch. Call this instead of clear() whenever the
        meaning of a frame changes rather than merely its age -- a
        settings save, an Undetect Zone realignment, a new print.
        """
        with self._cv:
            self._epoch += 1
            self._items = []
            return self._epoch

    def put(self, image, score, captured_at, epoch=None, began_at=None):
        """Add a candidate. Never blocks; drops the worst when full.

        Returns True if the frame was ACCEPTED, False if it was refused
        (closed, or captured under an epoch that has since moved).
        `captured_at` and `began_at` are those of the Picture, not the time
        of this call: to decode and measure it takes 40-170 ms depending on
        the board, and the age that matters is the age of the picture.
        Without `began_at` it is as `captured_at`.

        `epoch` is what the caller read before starting that grab. If it
        has moved since, the frame belongs to a configuration that no
        longer applies and is dropped. Passing None skips the check,
        which is for tests and for callers that are the only writer.
        """
        with self._cv:
            if self._closed:
                return False
            if epoch is not None and epoch != self._epoch:
                self._counts["stale_epoch"] += 1
                return False
            # Expire stale candidates before eviction and insertion decisions.
            self._expire(time.monotonic())
            self._items.append(Candidate(
                image, score, captured_at,
                began_at=captured_at if began_at is None else began_at))
            self._counts["produced"] += 1
            if score != UNMEASURED:
                self._counts["measured"] += 1
            while len(self._items) > self._capacity:
                # Keep only the best scored candidates; this drops stale
                # high-score candidates if they expired earlier.
                worst = min(self._items,
                            key=lambda c: (c.score, c.captured_at))
                self._drop(worst)
                self._counts["evicted"] += 1
            while True:
                # The memory bound of the Pillow path: the worst decoded
                # candidate goes, even if a JPEG one scores lower.
                decoded = [c for c in self._items if is_decoded(c)]
                if len(decoded) <= self._decoded_capacity:
                    break
                self._drop(min(decoded,
                               key=lambda c: (c.score, c.captured_at)))
                self._counts["evicted"] += 1
            self._cv.notify()
            return True

    def take(self, timeout=0.0):
        """Best-scoring candidate, or None. Removes what it returns.

        Selection is score-based; captured_at can go backwards across takes.
        Expiry and max_age bound that reordering.

        `timeout` waits for a candidate; the detection loop passes
        CONSUMER_WAIT. An empty buffer means "the next frame is on its way",
        never "fetch one yourself" -- the sampler is the only camera reader.
        put() notifies, so the wait normally ends within one sampling
        interval. A closed buffer returns None at once, which is how a
        consumer learns the sampler is gone.
        """
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                now = time.monotonic()
                self._expire(now)
                if self._items:
                    # Ties break to the newest, which is what decides
                    # between two unmeasured frames: both score -inf, so
                    # recency is the only thing left to separate them.
                    best = max(self._items,
                               key=lambda c: (c.score, c.captured_at))
                    self._drop(best)
                    self._counts["taken"] += 1
                    return best
                if self._closed:
                    return None
                remaining = deadline - now
                if remaining <= 0:
                    self._counts["starved"] += 1
                    return None
                self._cv.wait(remaining)

    def _drop(self, candidate):
        """Remove exactly this one. Call with the lock held.

        Not list.remove(): that compares it with the ones before it, and two
        decoded pictures are compared by copying both out (Pillow).
        """
        self._items = [c for c in self._items if c is not candidate]

    def _expire(self, now):
        """Drop candidates too old to analyse. Call with the lock held."""
        if not self._items:
            return
        cutoff = now - self._max_age
        fresh = [c for c in self._items if c.captured_at >= cutoff]
        self._counts["expired"] += len(self._items) - len(fresh)
        self._items = fresh

    def should_measure(self):
        """Whether scoring the next frame can change which one is taken.

        False while fewer than measure_from_depth candidates are waiting:
        with nothing to compare against, the score costs real time and
        changes nothing. This is what makes the sampler nearly free on
        fast hardware.
        """
        with self._cv:
            self._expire(time.monotonic())
            return len(self._items) >= self._measure_from_depth

    def depth(self):
        """How many candidates could still be handed out.

        Expires first, for the same reason should_measure() does: a
        depth that counts frames take() would discard is not a depth.
        """
        with self._cv:
            self._expire(time.monotonic())
            return len(self._items)

    def clear(self):
        """Drop every candidate and release the images."""
        with self._cv:
            self._items = []

    def close(self):
        """Refuse further puts and wake every waiting consumer."""
        with self._cv:
            self._closed = True
            self._items = []
            self._cv.notify_all()

    def reopen(self):
        """Accept puts again and reset the counters, for the next print."""
        with self._cv:
            self._closed = False
            self._items = []
            self._counts = dict.fromkeys(self._counts, 0)

    def stats(self):
        """Counters since the last reopen(), for measuring whether this
        buffer is earning its keep. `taken` against `produced` says how
        much of the sampling was wasted; `starved` counts the cycles that
        fell back to grabbing a frame directly."""
        with self._cv:
            snapshot = dict(self._counts)
            snapshot["depth"] = len(self._items)
            return snapshot

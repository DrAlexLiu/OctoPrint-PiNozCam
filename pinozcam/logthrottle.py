"""Rate limit for a log line that repeats while one condition lasts.

A printer that keeps refusing Pause makes every alarming frame log the
same warnings again, about one a second for as long as the print runs.
The first one says everything; the rest only say how many there were.
"""

import threading
import time

# At most one line per key in this many seconds.
REPEAT_INTERVAL = 60.0


class RepeatLimiter:
    """Let the first occurrence of each key through, then one per interval.

    Thread-safe. admit() says whether to log now and how many occurrences
    since the last logged one were dropped; reset() ends a condition, so
    its next occurrence is logged in full again.
    """

    def __init__(self, interval=REPEAT_INTERVAL, clock=time.monotonic):
        """`clock` is injectable for tests."""
        self.interval = float(interval)
        self._clock = clock
        self._lock = threading.Lock()
        # key -> [monotonic time of the last logged line, dropped since]
        self._keys = {}

    def admit(self, key):
        """None to stay quiet, else the number of occurrences not logged
        since the last line for `key` (0 for the first)."""
        now = self._clock()
        with self._lock:
            held = self._keys.get(key)
            if held is not None and now - held[0] < self.interval:
                held[1] += 1
                return None
            dropped = 0 if held is None else held[1]
            self._keys[key] = [now, 0]
            return dropped

    def reset(self, keys=None):
        """Forget `keys` (default: all). Returns {key: dropped} for those
        that still had occurrences nobody logged.

        A key that is a tuple belongs to the family named by its first
        element: reset(["action-refused"]) also forgets
        ("action-refused", 1) and ("action-refused", 2)."""
        with self._lock:
            if keys is None:
                names = list(self._keys)
            else:
                wanted = set(keys)
                names = [key for key in self._keys
                         if key in wanted
                         or (isinstance(key, tuple) and key
                             and key[0] in wanted)]
            pending = {}
            for key in names:
                held = self._keys.pop(key, None)
                if held is not None and held[1]:
                    pending[key] = held[1]
            return pending

"""The judged pictures of the Black Box, oldest first."""
from collections import deque

# So many of the newest ones are kept with all that is known of them.
KEPT = 20000


class Votes(deque):
    """The newest KEPT pictures as a deque, and the times of those before.

    A fast board with a long Black Box judges more than KEPT: 8 pictures a
    second make 28,800 in an hour. All of them count in the ratio until their
    time is over, each to its own moment. If the oldest ones were left out,
    1,000 alarms of 28,800 pictures (3.5 %) would be 1,000 of 20,000 (5 %),
    and stop the print."""

    def __init__(self, votes=(), maxlen=KEPT):
        super().__init__(votes, maxlen)
        self._times = deque()           # of those before
        self._alarm_times = deque()     # of those of them with an alarm

    def append(self, vote):
        if len(self) == self.maxlen:
            oldest = self[0]
            self._times.append(oldest['time'])
            if oldest['alarming']:
                self._alarm_times.append(oldest['time'])
        super().append(vote)

    def clear(self):
        super().clear()
        self._times.clear()
        self._alarm_times.clear()

    def expire(self, cutoff):
        """Drop what is from before `cutoff`."""
        for times in (self._times, self._alarm_times):
            while times and times[0] < cutoff:
                times.popleft()
        while self and self[0]['time'] < cutoff:
            self.popleft()

    @property
    def seen(self):
        """The number of all pictures. Read without the lock, too."""
        return len(self._times) + len(self)

    def alarms(self):
        """The number of those with an alarm."""
        return (len(self._alarm_times)
                + sum(1 for vote in self if vote['alarming']))

    def alarm_since(self, at):
        """Whether one from `at` or later has an alarm."""
        return (bool(self._alarm_times) and self._alarm_times[-1] >= at
                or any(vote['alarming'] for vote in self
                       if vote['time'] >= at))

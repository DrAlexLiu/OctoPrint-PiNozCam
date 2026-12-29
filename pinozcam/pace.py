"""How many pictures a full Black Box holds on this board now.

One alarm alone is a false one as a rule. It may act only if it is enough in a
full window, so the detection must know that number also when a pause, a
camera outage or a late picture has just made the window thin (detect.py).
"""
import math
from collections import deque

from .votes import KEPT

# Fewer steps from picture to picture tell nothing: a print that pauses after
# each picture has none.
STEPS = 10


class Pace:
    """The pictures of the last window length, on a clock without the gaps.

    That clock is never faster than the real one, so `full` is not less than
    what the window would hold without the gaps. When the camera or the board
    is slower for good, it is right again after one window and STEPS
    pictures. After a save that can make the checks faster it is unknown for
    STEPS pictures: the first one after a pause has no step to show it."""

    def __init__(self):
        self.clock = 0.0
        # With more pictures than KEPT in the window `full` stays infinite. One
        # alarm alone is never enough then: the lowest threshold is 1 %.
        self.times = deque([0.0], maxlen=KEPT)
        self.steps = deque(maxlen=KEPT)
        self.settings = None
        # The pictures of a full window; infinite until one is known.
        self.full = math.inf
        # The same, if it had only steps as short as the last ones.
        self.at_speed = 0
        # The mean seconds from picture to picture in it, with the outages
        # and without the pauses; 0.0 until it is known.
        self.mean = 0.0

    def picture(self, step, window, settings=None):
        """A picture was judged `step` seconds after the last one, or after a
        pause (None). `window`: the length of the Black Box. `settings`: what
        the user can change to have more or fewer checks."""
        if settings != self.settings:
            self.settings = settings
            self.steps.clear()
        if step is not None:
            self.steps.append(step)
            if len(self.steps) >= STEPS:
                # A late picture counts as one in time, an outage as nothing.
                shortest = min(self.steps[-i] for i in range(1, STEPS + 1))
                self.at_speed = (1 + int(window / shortest) if shortest > 0
                                 else math.inf)
                if step < 2 * shortest:
                    self.clock += shortest
        self.times.append(self.clock)
        while len(self.times) > 1 and self.clock - self.times[1] >= window:
            self.times.popleft()
        if (len(self.steps) >= STEPS
                and self.clock - self.times[0] >= window):
            # Slower pictures from before a change of speed count as quick.
            self.full = max(len(self.times), self.at_speed)
        else:
            self.full = math.inf
        while len(self.steps) > max(STEPS, len(self.times)):
            self.steps.popleft()
        if len(self.steps) >= STEPS:
            self.mean = sum(self.steps) / len(self.steps)

"""Frame-retention limits for boards with little RAM.

The rule is the one the CPU model choice uses (nozcam_backend): a board whose
MemTotal is below LOWMEM_THRESHOLD_MIB, or whose memory size cannot be read
(neither /proc/meminfo nor sysconf), is a low-memory board. Each decoded camera
frame costs 4 bytes per pixel in Pillow (3.6 MB at 720p, 8.1 MB at 1080p), so
such a board keeps at most LOWMEM_FRAME_CAPACITY decoded candidates and no
superseded live-view frames.
A candidate the daemon scored (native_sampler.py) is the camera's JPEG
(0.1-0.3 MB), so the full Picture Buffer Size applies to those.
"""
from . import nozcam_backend
from .framestore import HISTORY
from .nozcam_backend import LOWMEM_THRESHOLD_MIB, _is_low_memory

LOWMEM_FRAME_CAPACITY = 2
LOWMEM_FRAME_HISTORY = 0


def read_mem_total_mib():
    """MemTotal in MiB (/proc/meminfo, else sysconf), or None if unknown."""
    return nozcam_backend._mem_total_mib()


def is_low_memory(mem_total_mib):
    """True below the threshold, and when MemTotal is unknown."""
    return _is_low_memory(mem_total_mib)


def describe(mem_total_mib):
    """'MemTotal 457 MiB < 768 MiB' or 'MemTotal unknown', for the log."""
    if mem_total_mib is None:
        return "MemTotal unknown"
    relation = "<" if mem_total_mib < LOWMEM_THRESHOLD_MIB else ">="
    return "MemTotal %d MiB %s %d MiB" % (
        int(mem_total_mib), relation, LOWMEM_THRESHOLD_MIB)


def frame_capacity(setting, low_memory):
    """How many DECODED candidates a capacity setting allows."""
    if low_memory:
        return min(int(setting), LOWMEM_FRAME_CAPACITY)
    return int(setting)


def frame_history(low_memory):
    """How many superseded analysis frames FrameStore keeps."""
    return LOWMEM_FRAME_HISTORY if low_memory else HISTORY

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
# What the decode of one picture may take, in MiB: a quarter of the RAM
# between these two, as in the daemon (OptionsForMemory in
# src/common/nozcam_vision_protocol.cpp).
MIN_DECODE_MIB = 96
MAX_DECODE_MIB = 544


class PictureTooLarge(OSError):
    """This board has no memory for the pixels of this picture."""

    def __init__(self, size):
        super().__init__("the picture has %d x %d pixels, too large for the "
                         "memory of this board" % size)
        self.size = size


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


def decode_budget(mem_total_mib):
    """Bytes that the decode of one picture may take."""
    share = 0 if mem_total_mib is None else mem_total_mib / 4
    return int(min(MAX_DECODE_MIB, max(MIN_DECODE_MIB, share)) * (1 << 20))


def _keeps_coefficients(image):
    """True when libjpeg needs all coefficients of this JPEG at a time: for
    a progressive one, and when the first scan does not have all colours."""
    if image.format not in ("JPEG", "MPO") or not image.tile:
        return False                    # not a JPEG, or decoded already
    if image.info.get("progressive"):
        return True
    # Pillow has read the file up to the end of the first scan's header.
    colours = len(image.getbands())
    length = 8 + 2 * colours
    if image.fp.tell() < length:
        return True
    image.fp.seek(-length, 1)
    return not image.fp.read(length).startswith(
        bytes((0xFF, 0xDA, 0, length - 2, colours)))


def load(image, copies=0):
    """image.load(), or PictureTooLarge before it takes any memory.

    copies: how many more pictures of this size there are at a time, when it
    is turned or made RGB after this.
    """
    width, height = image.size
    per_pixel = 4 * (1 + copies)
    if _keeps_coefficients(image):
        # Beside the picture: 2 bytes for each colour of a pixel at most.
        per_pixel = max(per_pixel, 4 + 2 * len(image.getbands()))
    if width * height * per_pixel > decode_budget(read_mem_total_mib()):
        raise PictureTooLarge((width, height))
    image.load()

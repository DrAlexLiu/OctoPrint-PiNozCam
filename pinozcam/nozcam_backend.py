"""Client for resident CPU, NPU and GPU inference daemons.

All backends use the same little-endian pipe protocol:
    request   [4B cmd][4B len][payload]
    response  [4B status][4B len][payload]
    cmd 2 INFER, payload = [4B request_id][4x int32 content rect]
                 + HWC uint8 RGB, 4 + 16 + W*H*3 bytes
                 (640x384: 737,300 B)
    cmd 5 INFER_JPEG, the camera's JPEG, decoded and fitted by the daemon;
                 sent only to a daemon that announced it in the INFO of its
                 current process (native_wire.py, src/PROTOCOL.md "Native
                 vision"). infer_jpeg() falls back to cmd 2.

Every daemon takes the canvas W x H from its model and reports it in INFO.

The request ID remains in the payload so the fixed eight-byte header stays
compatible with older daemons. Pillow performs the model resize to preserve
the preprocessing used for calibration.
"""

import codecs
import collections
import contextlib
import functools
import hashlib
import importlib
import importlib.util
import json
import math
import os
import re
import select
import struct
import subprocess
import sys
import threading
import time

from PIL import Image

try:
    from . import cpu_class
except ImportError:
    # Loaded by file path (tests, tools), outside the pinozcam package.
    _CPU_CLASS_SPEC = importlib.util.spec_from_file_location(
        "pinozcam_cpu_class", os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "cpu_class.py"))
    cpu_class = importlib.util.module_from_spec(_CPU_CLASS_SPEC)
    _CPU_CLASS_SPEC.loader.exec_module(cpu_class)
try:
    from . import cropdec, native_wire, rknn_library
except ImportError:
    def _load_by_path(name):
        """A sibling module, for a backend loaded by file path."""
        spec = importlib.util.spec_from_file_location(
            "pinozcam_" + name, os.path.join(
                os.path.dirname(os.path.abspath(__file__)), name + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    cropdec = _load_by_path("cropdec")
    native_wire = _load_by_path("native_wire")
    rknn_library = _load_by_path("rknn_library")

# The canvas until a daemon reports its model's in INFO.
PROC_WIDTH = 640
PROC_HEIGHT = 384

# Accepted canvas side lengths: the smallest that still has a 128-stride
# level, and the daemon's own upper bound.
_MIN_PROC_SIDE = 128
_MAX_PROC_SIDE = 4096

# Finite pipe deadlines keep a wedged daemon from blocking detection.
# START_TIMEOUT bounds the model load (until PING is answered) and, again,
# the warm-up self-check. It must cover a first start with an empty GPU
# shader cache: the Vulkan int8 cooperative-matrix pipelines took 14.5 s to
# compile on a Jetson Orin Nano (0.6 s once the driver has cached them).
START_TIMEOUT = 120.0
INFER_TIMEOUT = 60.0

# Legitimate JSON replies are small; a larger reply means desynchronisation.
MAX_RESPONSE = 1 << 20

# Fixed model/postprocess contract.
EXPECTED_OUTPUTS = 10
# Labels a valid INFER result may carry: the shared postprocess
# (src/common/nozcam_postprocess.cpp) reports class index + 1, and the
# detector has one class.
RESULT_LABELS = frozenset((1,))
# Boxes are clamped to the head grid, whose coarsest stride is 128, so on a
# side that is not a multiple of 128 (736) a box can reach the next
# multiple (768) minus one.
_HEAD_GRID = 128
# Boxes keep an inclusive right/bottom edge (x2 = x1 + width - 1), so a box
# narrower than one pixel can end up to one pixel before it starts.
_BOX_EDGE_SLACK = 1.0
# The shared postprocess keeps at most nms_ndetections (6) detections. A
# reply with more than this cannot come from it, and the bound keeps the
# area cross-check in _validate_result cheap.
_MAX_RESULT_BOXES = 100
# The daemon compares float32 scores with a float32 copy of the score
# threshold. A score this close to it may or may not have been counted in
# total_area, so the area cross-check accepts either.
_SCORE_MARGIN = 1e-6
# The daemon computes severity from percentage_area in double precision, as
# Python does; this only absorbs the last bit of a different libm.
_SEVERITY_TOLERANCE = 1e-9

# Bound retries without permanently disabling the monitor.
BACKOFF_SECONDS = (0.0, 1.0, 5.0, 30.0)
# Pictures in a row that an auto-selected accelerator may fail, although each
# of its starts passes, before the CPU takes over. Two of them may be a JPEG
# input that fails: after the second the pictures come decoded.
FAILED_PICTURES_BEFORE_CPU = 3

# Daemon stderr is always read to the end, so its pipe never fills, but
# what reaches the log is bounded: Debug Logging only, each line cut to
# DAEMON_LINE_CHARS, at most DAEMON_LINES_PER_MINUTE lines a minute. A
# read takes at most DAEMON_READ_BYTES. Of every line only its first and
# its last DAEMON_LINE_CHARS characters are kept (_StderrLine): the head
# for the log, head and tail for the reason a failed start reports (the
# cause of an error is often at the end of a long line).
DAEMON_LINE_CHARS = 500
DAEMON_LINES_PER_MINUTE = 60
DAEMON_READ_BYTES = 4096
# Seconds to wait for a daemon whose pipe closed to finish exiting, so its
# last stderr line, not the closed pipe, is the reason a start failed. A
# daemon still exiting after it is reported with that line all the same
# (_exit_reason): waiting longer would only delay the CPU fallback.
EXIT_REASON_GRACE = 2.0
# A second daemon that goes away on a camera picture within this many seconds
# ends the native way for the backend (_note_native_exit).
NATIVE_EXIT_SPAN = 600.0
# Seconds the owner's stop() waits for borrowers (see NozcamBackend.borrow)
# before it stops the daemon under them. A Speed Test on a Raspberry Pi 3
# takes about 8 s; the detector's next start waits up to 60 s for the old
# detection thread, which is the one that calls stop().
RETIRE_WAIT = 20.0

_CMD_PING = 1
_CMD_INFER = 2
_CMD_INFO = 3
_CMD_SHUTDOWN = 4
_CMD_INFER_JPEG = native_wire.CMD_INFER_JPEG

# The native way, the normal one on every target and without a switch: the
# daemon scores the camera's JPEGs (the sampling channel) and decodes the
# chosen one (the JPEG input, command 5). Pillow in this process does both
# only for a picture the daemon cannot read and where NozcamBackend's
# native_problem names a reason: a runtime from before it, or a daemon that
# failed on it.
# Set only for the daemon that gets a scoring thread (src/PROTOCOL.md,
# "Process start"); a value OctoPrint itself inherited never reaches one.
_SCORE_ENV = ("PZ_SCORE_CPUS", "PZ_SCORE_FD")
# Largest difference between a source box of the daemon and the host's own
# mapping of the same canvas box, in display pixels.
_SOURCE_BOX_TOLERANCE = 0.0001

# CPU model calibrated for the fixed fit preprocessing path, the one CPU
# model of every runtime. Which network it holds depends on the runtime
# (src/runtime/models.json): on the CPU-only ARM boards the model of the
# board class (640x384 standard or Winograd, 640x352 Winograd), a 640x384
# one as the ARM accelerator runtimes' CPU fallback, the 1280x736 model on
# x86 and macOS. The daemon reads the canvas from the
# model, so the plugin does not need to know which.
DEFAULT_MODEL = "nozcam-cpu.pte"

# The CPU-only ARM boards (armhf, aarch64) come in board classes
# (pinozcam/cpu_class.py): standard, a72, a53 and lowmem. Each class has its
# own runtime Wheel holding exactly one CPU model, always named
# DEFAULT_MODEL, so the plugin never chooses between CPU models and never
# tries a second one: setup.py installs the Wheel of this board's class, and
# a board whose class differs from the installed Wheel's (an SD card moved
# to another board) cannot start AI until the plugin is reinstalled
# (RuntimeBoardMismatch). The a72 / a53 / lowmem models are Winograd models
# (PiNozCam's int8 Winograd operator, pinozcam::wino_conv3x3_int8_nhwc.out);
# the daemon reads their canvas from the model.
# A fifth class, sdot (aarch64, every core one of cpu_class.SDOT_PARTS), runs
# the wino8 model (pinozcam::wino8_conv3x3_nhwc.out), which is also the CPU
# fallback of the GPU and NPU runtimes for such cores; an sdot board also runs
# the standard runtime of an older version (cpu_class.runtime_classes), chosen
# before the start.
LOWMEM_THRESHOLD_MIB = cpu_class.LOWMEM_THRESHOLD_MIB

# The board probes and the pure decision functions live in cpu_class, which
# setup.py shares; the names below are this module's view of them. Detection
# here calls them through these module globals.
_read_board_model = cpu_class.read_board_model
_read_cpuinfo = cpu_class.read_cpuinfo
_read_meminfo = cpu_class.read_meminfo
_parse_mem_total_mib = cpu_class.parse_mem_total_mib
_sysconf_mem_total_mib = cpu_class.sysconf_mem_total_mib
_is_low_memory = cpu_class.is_low_memory
_winograd_board = cpu_class.winograd_board
_winograd_a53_only = cpu_class.winograd_a53_only

# CPU Cores Used default where every core is a Cortex-A53 (Raspberry Pi 3,
# Zero 2 W, ...): 75%, which is 3 of 4 cores. Every other board keeps the
# declared 50% (settings_schema), Cortex-A72 (Pi 4, CM4) included. Only the
# default: a value the user saved wins (see
# settings_schema.Setting.board_default).
A53_CPU_SPEED_CONTROL = 0.75

# PCI vendor IDs for AMD, NVIDIA and Intel display devices. The Vulkan daemon
# performs the authoritative feature/model warm-up before monitoring starts.
_X86_VULKAN_GPU_VENDORS = frozenset(("0x1002", "0x10de", "0x8086"))

# Native payloads live in external platform Wheels. Generic CPU and GPU Wheels
# share one module name per distribution; TARGET still identifies the platform.
_RUNTIME_MODULES = {
    "armhf": ("pinozcam_runner", "pinozcam_runtime_armhf"),
    "aarch64": ("pinozcam_runner", "pinozcam_runtime_aarch64"),
    "x86_64": ("pinozcam_runner", "pinozcam_runtime_x86_64"),
    "macos_arm64": ("pinozcam_runner", "pinozcam_runtime_macos_arm64"),
    # The class runtimes of the CPU-only ARM boards (cpu_class.py); the
    # standard class is the plain "armhf" / "aarch64" entry above.
    **{cpu_class.runtime_target(tag, cls): (cpu_class.RUNTIME_MODULES[cls],)
       for tag, cls in cpu_class.class_targets()
       if cls != cpu_class.STANDARD},
    "rknn3566": "pinozcam_runtime_rknn3566",
    "rknn3576": "pinozcam_runtime_rknn3576",
    "rknn3588": "pinozcam_runtime_rknn3588",
    "awnn": "pinozcam_runtime_a733",
    "bpu_x5": "pinozcam_runtime_rdkx5",
    "acl": "pinozcam_runtime_ascend310b",
    "awnnt527": "pinozcam_runtime_t527",
    "vulkan": (
        "pinozcam_runner_gpu",
        "pinozcam_runtime_gpu_aarch64",
        "pinozcam_runtime_jetson_orin",
    ),
    "vulkan_x86_64": (
        "pinozcam_runner_gpu",
        "pinozcam_runtime_gpu_x86_64",
    ),
}


# Human names of the accelerators, for logs and user-visible fallback notes.
BACKEND_LABELS = {
    "rknn": "Rockchip NPU",
    "awnn": "Allwinner NPU",
    "acl": "Ascend NPU",
    "bpu": "D-Robotics BPU",
    "vulkan": "Vulkan GPU",
    "coreml": "Apple Neural Engine",
}

# The name the CPU backend goes by in the same notes.
CPU_LABEL = "CPU"

# Every start, on every backend (accelerator, CPU fallback, the board's own
# CPU), ends with the self-check: the warm-up inference must complete with a
# valid result (_handshake_locked). An accelerator that fails it falls back to
# the CPU in auto mode; when the CPU fails as well there is nothing left to
# switch to and the start raises AiCannotStart.

# The one user-facing name for "no backend passed its start".
AI_CANNOT_START = "AI cannot start"


def backend_label(kind):
    """Human name of a backend kind, for logs and user-visible notes."""
    if kind == "cpu":
        return CPU_LABEL
    return BACKEND_LABELS.get(kind, kind)

# CSI/OSC escape sequences. Vendor runtimes (D-Robotics libdnn) colour their
# stderr; the codes would otherwise reach the settings page verbatim.
_ANSI_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")


def _strip_ansi(text):
    """Return ``text`` without terminal escape sequences."""
    return _ANSI_ESCAPE.sub("", text)


# An escape sequence cut off at the end of a read, held back until the
# next read of the line completes it; one longer than _ANSI_CARRY_CHARS is
# not held (it is not an escape the runtimes write).
_ANSI_PARTIAL = re.compile(r"\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*\x1b?)?\Z")
_ANSI_CARRY_CHARS = 256


# Lines that a daemon or its vendor runtime writes during a normal start:
# never the reason a start failed (_drain_stderr keeps the last line that is
# not one of them). The daemon's own: the scheduling, model, thread pool,
# JPEG and channel lines (src/common/nozcam_vendor_daemon.cpp,
# src/executorch/nozcam_daemon.cpp). libdnn on the RDK X5 prints version
# banners and [I]/[A] lines: a BPU daemon killed during its start would
# otherwise report "[DNN] Runtime version = ..." as the reason. librknnrt
# marks its informational lines "I RKNN:".
_NOT_A_REASON = re.compile(
    r"(?:scheduling|threadpool|model load|jpeg input|daemon ready"
    r"|(?:no )?sampling channel(?: ended)?)[: ]"
    r"|model canvas \d"
    r"|wino8"
    r"|cpuinfo_utils"
    r"|\[(?:DNN|HBRT|BPU_PLAT)\]"
    r"|\[[DIA]\]\["
    r"|[DI] RKNN: ")


def _is_reason(line):
    """True when a daemon's stderr line can say why it failed."""
    return bool(line) and not _NOT_A_REASON.match(line)


class _StderrLine:
    """One daemon stderr line, fed read by read (feed), then result().

    The bytes are decoded incrementally, so a character split between two
    reads stays whole, and escape sequences are removed from the joined
    text, so one split between two reads leaves nothing behind. Leading
    blanks are skipped. Of the text, the first DAEMON_LINE_CHARS characters
    (the head) and the last DAEMON_LINE_CHARS after them (the tail, each run
    of whitespace as one space, so padding cannot push the text out of it)
    are kept, however many reads the line took; what lies between is
    dropped.
    """

    def __init__(self):
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._carry = ""
        self._head = ""
        self._tail = ""
        self._cut = False

    def feed(self, raw, final=False):
        """Add one read; ``final`` when it is the last of the line."""
        text = self._carry + self._decoder.decode(raw, final)
        self._carry = ""
        if not final:
            partial = _ANSI_PARTIAL.search(text)
            if partial and len(text) - partial.start() <= _ANSI_CARRY_CHARS:
                self._carry = text[partial.start():]
                text = text[:partial.start()]
        text = _strip_ansi(text)
        if not self._head:
            text = text.lstrip()
        room = DAEMON_LINE_CHARS - len(self._head)
        self._head += text[:room]
        rest = re.sub(r"\s+", " ", text[room:])
        if self._tail.endswith(" ") and rest.startswith(" "):
            rest = rest[1:]
        if rest:
            self._tail += rest
            if len(self._tail) > DAEMON_LINE_CHARS:
                self._tail = self._tail[-DAEMON_LINE_CHARS:]
                self._cut = True

    def result(self):
        """(line to log, line to keep as the failure reason); ("", "") when
        the line is blank.

        The logged line is the head. The reason is the whole line when
        nothing was dropped, else head and tail joined by " ... ": the
        cause of an error is often the last thing on a long line.
        """
        line = self._head.strip()
        if not self._cut:
            return line, (self._head + self._tail).strip()
        return line, self._head.rstrip() + " ... " + self._tail.strip()


class BackendUnavailable(Exception):
    """No daemon binary ships for this platform, or the model is absent."""

    # Seconds until the failure backoff allows the next start, when the
    # refusal is that backoff; None otherwise.
    retry_in = None


class AiCannotStart(BackendUnavailable):
    """No backend passed its start, so detection cannot run at all.

    Raised when an auto-selected accelerator failed and its CPU fallback
    failed too, or when the CPU is the board's own (or forced) backend and
    it failed -- its runtime missing included. ``reasons`` lists every backend tried, in order, as
    {"backend", "label", "reason"}. ``retry_in`` is the number of seconds
    until ensure_started tries again (the normal failure backoff).
    """

    def __init__(self, reasons, retry_in=None):
        self.reasons = [dict(reason) for reason in reasons]
        self.retry_in = retry_in
        super().__init__(f"{AI_CANNOT_START}. {self.detail}")

    @property
    def detail(self):
        """The reason chain: "Rockchip NPU: self-check failed: ...; CPU: ..."."""
        return describe_reasons(self.reasons)

    def record(self, redact=None):
        """This state for the status page: {"message", "detail", "reasons"},
        each reason passed through ``redact`` first."""
        reasons = [dict(item, reason=(redact or str)(
                       str(item.get("reason") or "")))
                   for item in self.reasons]
        return {"message": AI_CANNOT_START,
                "detail": describe_reasons(reasons),
                "reasons": reasons}


def _is_number(value):
    """True for a finite JSON number (int or float, not a bool)."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _float32(value):
    """``value`` rounded to the nearest float32, as the daemon's atof+cast.

    Beyond the float32 range (no real threshold) it stays as it is.
    """
    try:
        return struct.unpack("<f", struct.pack("<f", value))[0]
    except (OverflowError, struct.error):
        return value


def _severity_of(area, sensitivity):
    """Severity the shared postprocess reports for an area fraction.

    max(0, min(area / sensitivity, 1)) in IEEE doubles: a zero sensitivity
    gives 1 for any area and 0 (NaN clamped) for none.
    """
    if sensitivity == 0:
        return 1.0 if area > 0 else 0.0
    return max(0.0, min(area / sensitivity, 1.0))


def _union_pixels(boxes, rect, grow):
    """Pixels of the postprocess's severity bitmap for ``boxes``.

    The bitmap rule of src/common/nozcam_postprocess.cpp: each corner is
    truncated to an integer and clamped to [content start, content end - 1],
    and the box covers the half-open [x1, x2) x [y1, y2). ``grow`` pixels are
    added on every side first (negative shrinks), so a caller can bound the
    count from both sides without depending on the last bit of a coordinate.
    """
    cx0, cy0, cw, ch = rect
    cx1, cy1 = cx0 + cw, cy0 + ch
    spans = []
    for x1, y1, x2, y2 in boxes:
        ix1 = max(cx0, min(int(x1) - grow, cx1 - 1))
        iy1 = max(cy0, min(int(y1) - grow, cy1 - 1))
        ix2 = max(cx0, min(int(x2) + grow, cx1 - 1))
        iy2 = max(cy0, min(int(y2) + grow, cy1 - 1))
        if ix2 > ix1 and iy2 > iy1:
            spans.append((ix1, iy1, ix2, iy2))
    edges = sorted({x for span in spans for x in (span[0], span[2])})
    total = 0
    for left, right in zip(edges, edges[1:]):
        rows = sorted((span[1], span[3]) for span in spans
                      if span[0] <= left and span[2] >= right)
        covered, end = 0, None
        for top, bottom in rows:
            if end is None or top > end:
                covered += bottom - top
                end = bottom
            elif bottom > end:
                covered += bottom - end
                end = bottom
        total += covered * (right - left)
    return total


def describe_reasons(reasons):
    """Join {"label", "reason"} records into one line, one clause each.

    A reason that already starts with its label ("CPU self-check failed")
    loses that copy, so the clause does not say the name twice.
    """
    parts = []
    for item in reasons:
        label = str(item.get("label") or item.get("backend") or "")
        reason = " ".join(str(item.get("reason") or "").split())
        if label and reason.startswith(label + " "):
            reason = reason[len(label) + 1:]
        parts.append(f"{label}: {reason}" if label else reason)
    return "; ".join(parts)


class BackendMismatch(BackendUnavailable):
    """The daemon, model, protocol, or expected result shape disagrees."""


class RuntimeBoardMismatch(BackendUnavailable):
    """The installed CPU runtime is another board class's.

    setup.py installs the runtime Wheel of the board class it detects
    (cpu_class.py). On a board of another class -- typically an SD card
    moved from a Pi 4 to a Pi 3 -- that Wheel's model is the wrong one, and
    running it anyway is what the one-model-per-board rule forbids, so the
    CPU backend refuses and the user is told to reinstall the plugin.
    """

    def __init__(self, installed, wanted):
        self.installed = installed
        self.wanted = wanted
        # The instruction first: the chat notice shortens long reasons.
        super().__init__(
            f"Reinstall PiNozCam on this board: it was installed on "
            f"{cpu_class.LABELS[installed]}, but this is "
            f"{cpu_class.LABELS[wanted]}.")


class BackendTimeout(IOError):
    """A pipe operation exceeded its deadline and requires daemon restart."""


class DaemonGone(IOError):
    """The daemon's pipe closed or broke: it crashed or is exiting."""


class DaemonError(IOError):
    """A reply with a non-zero status: the daemon is alive and says why.

    ``status`` is the protocol status, ``body`` the raw reply body and
    ``reason`` the error class of a well-formed command 5 error, else None.
    """

    reason = None

    def __init__(self, status, body):
        super().__init__(
            f"daemon error {status}: "
            f"{_strip_ansi(body.decode('utf-8', 'replace'))}")
        self.status = status
        self.body = body


class FrameNotJudged(Exception):
    """infer_jpeg() has no result for this frame, and the backend is fine.

    Not a frame without detections, and not a backend failure: nothing is
    restarted and no backoff starts. ``reason`` is the protocol class
    ("corrupt", "geometry", "limit", "stale_context") or "undecodable" when
    the Pillow path could not read the picture either. The frame is never
    submitted again.
    """

    def __init__(self, reason, detail=""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class FrameRefused(FrameNotJudged):
    """The picture itself cannot be used: count it as no picture."""


class StaleContext(FrameNotJudged):
    """The frame's context was retired before the daemon got to it."""


class BackendRetired(BackendUnavailable):
    """The backend's owner stopped it for good (NozcamBackend.stop()).

    A retired backend never starts another daemon. A borrower such as the
    Speed Test uses a temporary backend of its own instead.
    """


class _IdCounter:
    """1, 2, 3, ... for the life of this process, from any thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._last = 0

    def __call__(self):
        with self._lock:
            self._last += 1
            return self._last


# The protocol's u64 ids. They outlive backends and daemons: a context id is
# never used twice and always grows, and a picture keeps its frame id on
# every command that names it.
next_context_id = _IdCounter()
next_frame_id = _IdCounter()


class JpegContext(collections.namedtuple(
        "JpegContext", "context_id frame_id mask legacy")):
    """One picture's part of an infer_jpeg() call, fixed when it was taken.

    context_id: next_context_id() of the conditions it is judged under
        (print, detection run, measurement, settings, camera). A daemon that
        has seen a newer one answers this frame with StaleContext, so one
        backend serves one sequence of contexts: a borrower with its own
        pictures (the Speed Test) uses measure_jpeg(), which retires none.
    frame_id: next_frame_id() of the picture.
    mask: the Undetect Zone for this frame, 2048 bytes
        (native_wire.pack_mask of MaskMixin._mask_matrix()), or None when
        mask_paints() is False.
    legacy: callable returning the frame as infer() takes it -- decoded,
        turned and masked with the same snapshot -- or None when Pillow
        cannot read it. Called only when Python has to decode: a daemon
        without JPEG input, a picture the daemon leaves to Pillow, or the
        warm-up of a daemon start, which holds the request lock, so it must
        not call back into the backend.
    """

    __slots__ = ()

    def __new__(cls, context_id, frame_id, mask, legacy):
        for name, value in (("context_id", context_id),
                            ("frame_id", frame_id)):
            if not (type(value) is int and 0 < value <= native_wire.U64_MAX):
                raise ValueError(f"{name} {value!r} is not a u64 id")
        mask = bytes(mask or b"")
        if len(mask) not in (0, native_wire.MASK_BYTES):
            raise ValueError(f"mask is {len(mask)} bytes, not "
                             f"{native_wire.MASK_BYTES}")
        return super().__new__(cls, context_id, frame_id, mask, legacy)


def _machine_tag():
    """Return the native binary suffix for this Python process.

    Process word size precedes kernel architecture because a 32-bit userland
    may run under a 64-bit kernel.
    """
    bits = struct.calcsize("P") * 8
    if bits == 32:
        return "armhf"
    machine = os.uname().machine.lower()
    # The OS has to be checked before the CPU: macOS on Apple Silicon
    # reports machine "arm64" too, and the Linux daemon cannot run there.
    if os.uname().sysname == "Darwin":
        if machine in ("aarch64", "arm64"):
            return "macos_arm64"
        raise BackendUnavailable(
            f"no nozcam_daemon binary for macOS on {machine}")
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    if machine in ("aarch64", "arm64"):
        return "aarch64"
    raise BackendUnavailable(
        f"no nozcam_daemon binary for {bits}-bit {machine}"
    )


def _detect_rockchip_chip():
    """Return the plain Rockchip SoC compatible name, or None.

    Hyphenated board-level compatible entries are intentionally ignored so
    Python and the RKNN daemon identify the same chip entry.
    """
    try:
        with open("/proc/device-tree/compatible", "rb") as handle:
            compatible = handle.read()
    except OSError:
        return None
    for entry in compatible.split(b"\x00"):
        if not entry.startswith(b"rockchip,"):
            continue
        candidate = entry[len(b"rockchip,"):]
        if b"-" not in candidate:
            return candidate.decode("ascii", "replace")
    return None


# Where librknnrt.so is found: the vendor images and Rockchip's guide put it
# into /usr/lib, a user who installs it by hand often into /usr/local/lib.
# setup.py has its own copy of this list; the two must stay in step.
_RKNN_LIB_DIRS = (
    "/usr/lib",
    "/usr/lib/aarch64-linux-gnu",
    "/usr/local/lib",
)


# The librknnrt.so that the plugin downloads from Rockchip when the board has
# none or an old one (rknn_library.RknnLibrary); set by the core at its start.
downloaded_rknn = None

# Checks the files of the runtime before they run, and repairs them
# (runtime_repair.RuntimeRepair); set by the core at its start.
runtime_check = None


def _rknn_lib_dir():
    """Return the directory of the librknnrt.so to use, or None.

    The board's own library, or Rockchip's that the plugin downloaded. That
    one also goes before a board library that is older than our models.
    """
    board = next((directory for directory in _RKNN_LIB_DIRS if os.path.exists(
        os.path.join(directory, rknn_library.LIBRARY))), None)
    if ((board is None or _too_old_rknn(board))
            and downloaded_rknn is not None and downloaded_rknn.present()):
        return downloaded_rknn.folder
    return board


def _too_old_rknn(directory):
    """Whether the librknnrt.so there is older than our models' version."""
    return rknn_library.needed(
        os.path.join(directory, rknn_library.LIBRARY))


def _rknn_runtime_present():
    """Return whether the Rockchip userspace runtime is installed and the NPU
    is not switched off."""
    return (_rknn_lib_dir() is not None
            and not cpu_class.rknpu_switched_off())


def _rknn_loader_dir():
    """Return the directory the RKNN daemon must be told about, or None.

    The loader searches the /usr/lib directories by itself, but
    /usr/local/lib only after ldconfig has run, and never the plugin's own
    folder.
    """
    directory = _rknn_lib_dir()
    return None if directory in _RKNN_LIB_DIRS[:2] else directory


def rknn_library_text():
    """The librknnrt.so in use, for the log."""
    directory = _rknn_lib_dir()
    if directory is None:
        return None
    version = rknn_library.version_text(rknn_library.version_of(
        os.path.join(directory, rknn_library.LIBRARY)))
    return "%s %s, %s" % (
        rknn_library.LIBRARY, version, "this board's own"
        if directory in _RKNN_LIB_DIRS else "downloaded from Rockchip")


_SUPPORTED_RKNN_CHIPS = cpu_class.RKNN_CHIPS


def _rknn_library_wanted():
    """Return whether the right librknnrt.so is all that this board's NPU
    lacks: the chip, its driver and the NPU runtime Wheel are there. One that
    is older than our models counts as none: Rockchip's runtime refuses a
    model that is newer than itself."""
    chip = _detect_rockchip_chip()
    if (chip not in _SUPPORTED_RKNN_CHIPS or _machine_tag() != "aarch64"
            or not cpu_class.rknpu_bound()
            or not _target_installed(_runtime_target("rknn", chip))):
        return False
    directory = _rknn_lib_dir()
    return directory is None or (directory in _RKNN_LIB_DIRS
                                 and _too_old_rknn(directory))


def _rknn_library_missing():
    """Return whether the board has no librknnrt.so at all, and needs one."""
    return _rknn_lib_dir() is None and _rknn_library_wanted()


def _awnn_runtime_present():
    """Return whether the a733 VIPLite device and v2 runtime are present."""
    if not os.path.exists("/dev/vipcore"):
        return False
    return any(os.path.exists(path) for path in (
        "/usr/local/lib/libNBGlinker.so",
        "/usr/lib/libNBGlinker.so",
    ))


# VIPLite v1.13 keeps the vendor runtime outside the loader's default search
# path on the boards seen so far, so the directory is resolved rather than
# assumed and handed to the daemon as LD_LIBRARY_PATH.
_AWNN_V113_LIB_DIRS = (
    "/usr/local/lib",
    "/usr/lib",
    "/usr/lib/walnutpi/walnutpi.npu/walnutpi_npu/_awnn_lib/t527/lib",
)


def _awnn_v113_lib_dir():
    """Return the directory holding the VIPLite v1.13 runtime, or None."""
    for directory in _AWNN_V113_LIB_DIRS:
        if os.path.exists(os.path.join(directory, "libVIPlite.so")):
            return directory
    return None


def _detect_allwinner_vip_chip():
    """Return the Allwinner SoC name from the device tree, or None.

    Both A733 and T527 expose /dev/vipcore, and their NBG files carry a
    hardware target ID that the other chip's driver rejects, so the model
    cannot be chosen from the device node alone.
    """
    try:
        with open("/proc/device-tree/compatible", "rb") as handle:
            entries = handle.read().split(b"\x00")
    except OSError:
        return None
    for entry in entries:
        if entry.startswith(b"allwinner,"):
            return entry[len(b"allwinner,"):].decode("ascii", "replace")
    return None


def _awnn_t527_runtime_present():
    """Return whether this is a T527 with the VIPLite v1.13 runtime.

    Checked before the A733 path because it is the more specific claim: it
    requires the SoC name as well as the device node, where the A733 check
    keys off its own v2.0 library names.
    """
    if not os.path.exists("/dev/vipcore"):
        return False
    if _detect_allwinner_vip_chip() != "t527":
        return False
    return _awnn_v113_lib_dir() is not None


# The RDK X5 exposes no dedicated device node the way /dev/rknpu or
# /dev/vipcore do -- the BPU is reached through libdnn over /dev/ion -- so
# the SoC is identified from the device tree and the runtime from the
# library, and both are required.
_BPU_LIB_PATHS = (
    "/usr/lib/libdnn.so",
    "/usr/lib/aarch64-linux-gnu/libdnn.so",
    "/usr/local/lib/libdnn.so",
)

_SUPPORTED_BPU_CHIPS = cpu_class.BPU_CHIPS


def _detect_drobotics_chip():
    """Return the D-Robotics SoC name from the device tree, or None.

    The compatible string is "D-Robotics,x5" rather than the lowercase
    vendor prefix Rockchip and Allwinner use, so the vendor half is matched
    case-insensitively and the SoC half taken verbatim.
    """
    try:
        with open("/proc/device-tree/compatible", "rb") as handle:
            entries = handle.read().split(b"\x00")
    except OSError:
        return None
    for entry in entries:
        text = entry.decode("ascii", "replace").strip()
        if "," not in text:
            continue
        vendor, _, chip = text.partition(",")
        if vendor.strip().lower() == "d-robotics":
            return chip.strip().lower()
    return None


def _bpu_runtime_present():
    """Return whether the D-Robotics BPU runtime and device are installed."""
    if not os.path.exists("/dev/ion"):
        return False
    return any(os.path.exists(path) for path in _BPU_LIB_PATHS)


@functools.lru_cache(maxsize=1)
def _board_note():
    """What keeps this board's NPU or BPU from being used and only the user
    can change, in one line, or None. Neither changes while OctoPrint runs,
    so it is read once.

    libdnn.so is not downloaded: every RDK image has the package.
    """
    if _machine_tag() != "aarch64":
        return None
    chip = _detect_rockchip_chip()
    if chip in _SUPPORTED_RKNN_CHIPS and cpu_class.rknpu_switched_off():
        return ("The operating system has this board's Rockchip NPU switched "
                "off, so the NPU is not used. The page Rockchip NPU on "
                "pinozcam.readthedocs.io says how to switch it on.")
    if chip is None and cpu_class.rknpu_bound():
        # Docker hides the device tree and shows the driver. The NPU daemon
        # reads the chip from the device tree too, so it cannot start.
        return ("The Rockchip NPU driver runs, but PiNozCam cannot read the "
                "name of the chip, so the NPU is not used. A container can "
                "hide this name (/proc/device-tree).")
    if (chip in _SUPPORTED_RKNN_CHIPS and cpu_class.rknpu_bound()
            and not _target_installed(_runtime_target("rknn", chip))):
        return ("PiNozCam was installed without its NPU part. Reinstall "
                "PiNozCam to use this board's Rockchip NPU.")
    if (_detect_drobotics_chip() in _SUPPORTED_BPU_CHIPS
            and not any(os.path.exists(path) for path in _BPU_LIB_PATHS)):
        return ("This RDK X5 has no libdnn.so, so its BPU is not used. "
                "Install the hobot-dnn package of the RDK image, then "
                "reinstall PiNozCam.")
    return None


def accelerator_note():
    """One line for the user about an NPU that is there and not used, or
    None: its library is on its way or not to be had, or _board_note()."""
    return ((downloaded_rknn.problem if downloaded_rknn is not None else None)
            or _board_note())


def _coreml_runtime_present():
    """Return whether this host can run the CoreML model.

    Apple silicon only. CoreML.framework exists on Intel Macs too, but
    those have no Neural Engine, and the Wheel that carries this model is
    tagged macosx_14_0_arm64 and does not install there at all -- so the
    framework is not worth probing separately.

    Deliberately a capability check, not a hardware one: the Neural Engine
    cannot be enumerated without private API, and asking would not settle
    the question anyway. CoreML treats a compute unit as a preference and
    may place work on the CPU, so the only authoritative answer comes from
    the daemon actually loading the model -- which is what the CPU
    fallback below exists to catch.
    """
    if os.uname().sysname != "Darwin":
        return False
    if os.uname().machine.lower() not in ("arm64", "aarch64"):
        return False
    return os.path.exists(
        "/System/Library/Frameworks/CoreML.framework")


def _acl_runtime_present():
    """Return whether the Ascend device and CANN userspace are present.

    libascendcl.so is a thin front end over ~24 more CANN libraries, so its
    presence stands for the whole stack; the device node is what proves
    there is silicon behind it. Boards that ship an Ascend NPU carry CANN
    in their image, which is why nothing here is bundled.
    """
    if not os.path.exists("/dev/davinci0"):
        return False
    for root in ("/usr/local/Ascend/ascend-toolkit/latest",
                 os.path.expanduser("~/Ascend/ascend-toolkit/latest")):
        for sub in ("lib64", "aarch64-linux/lib64"):
            if os.path.exists(os.path.join(root, sub, "libascendcl.so")):
                return True
    return False


# VIPLite v1.13 keeps the vendor runtime outside the loader's default search
# path on the boards seen so far, so the directory is resolved rather than
# assumed and handed to the daemon as LD_LIBRARY_PATH.
_AWNN_V113_LIB_DIRS = (
    "/usr/local/lib",
    "/usr/lib",
    "/usr/lib/walnutpi/walnutpi.npu/walnutpi_npu/_awnn_lib/t527/lib",
)


def _mem_total_mib():
    """MemTotal in MiB: /proc/meminfo, else sysconf, else None (unknown)."""
    mib = _parse_mem_total_mib(_read_meminfo())
    return mib if mib is not None else _sysconf_mem_total_mib()


# How a low-memory board's CPU daemon loads its model (NOZCAM_MODEL_LOAD).
# Mapped, the Winograd operator's int8 weights become clean file pages that
# the kernel can drop instead of swapping: on a Zero 2 W with the lowmem
# model, 10 MB less anonymous memory and a faster cold start, with the same
# detections and steady speed. Other boards keep the daemon's default
# ("file"); there the saving does not matter.
LOWMEM_MODEL_LOAD = "mmap-prefetch"
MODEL_LOAD_ENV = "NOZCAM_MODEL_LOAD"


def _choose_model_load(tag, mem_total_mib):
    """Return (NOZCAM_MODEL_LOAD value or None, reason) for the CPU daemon.

    None leaves the variable unset, which the daemon reads as "file". Only
    the Linux daemons were measured with a mapped model, so macOS keeps the
    default even though it has no /proc/meminfo.
    """
    if tag == "macos_arm64":
        return None, "macOS"
    if mem_total_mib is None:
        memory = "MemTotal unknown"
    else:
        relation = "<" if mem_total_mib < LOWMEM_THRESHOLD_MIB else ">="
        memory = (f"MemTotal {mem_total_mib:.0f} MiB {relation} "
                  f"{LOWMEM_THRESHOLD_MIB} MiB")
    if _is_low_memory(mem_total_mib):
        return LOWMEM_MODEL_LOAD, memory
    return None, memory


def _cpu_speed_control_default(board_model, cpuinfo_text, machine_tag):
    """Return (this board's CPU Cores Used default or None, reason).

    Pure function of its inputs. Boards whose cores are all Cortex-A53, by
    core type and not by board name, get A53_CPU_SPEED_CONTROL. None means
    the schema's declared default.
    """
    eligible, reason = _winograd_board(board_model, cpuinfo_text, machine_tag)
    return (A53_CPU_SPEED_CONTROL
            if eligible and _winograd_a53_only(cpuinfo_text) else None), reason


def board_cpu_speed_control():
    """This board's CPU Cores Used default, or None for the declared one.

    Reads the device tree and /proc/cpuinfo; any doubt answers None.
    """
    try:
        return _cpu_speed_control_default(
            _read_board_model(), _read_cpuinfo(), _machine_tag())[0]
    except Exception:  # BackendUnavailable for an unknown CPU, or I/O
        return None


def _detect_nvidia_tegra():
    """Return whether the device tree identifies NVIDIA Tegra hardware."""
    try:
        with open("/proc/device-tree/compatible", "rb") as handle:
            entries = handle.read().split(b"\x00")
    except OSError:
        return False
    return any(entry.startswith(b"nvidia,tegra") for entry in entries)


def board_sharpness_size():
    """Edge of this board's sharpness square, in pixels (cropdec.py).

    The small square where every core is a Cortex-A53 (Raspberry Pi 3,
    Zero 2 W, ...), by the same rule as the CPU Cores Used default; the
    larger one everywhere else.
    """
    return (cropdec.SHARPNESS_SIZE if board_cpu_speed_control() is not None
            else cropdec.SHARPNESS_SIZE_FAST)


def _vulkan_runtime_present():
    """Return whether this 64-bit ARM or x86 process sees a Vulkan loader,
    on a glibc that the GPU Wheel runs on.

    The daemon load and warm-up handshake performs the authoritative GPU
    capability check.
    """
    if (struct.calcsize("P") * 8 != 64
            or not cpu_class.glibc_fits_gpu_wheel()):
        return False
    machine = os.uname().machine.lower()
    multiarch = {
        "aarch64": "aarch64-linux-gnu",
        "arm64": "aarch64-linux-gnu",
        "x86_64": "x86_64-linux-gnu",
        "amd64": "x86_64-linux-gnu",
    }.get(machine)
    if multiarch is None:
        return False
    return any(os.path.exists(path) for path in (
        f"/lib/{multiarch}/libvulkan.so.1",
        f"/usr/lib/{multiarch}/libvulkan.so.1",
        "/usr/local/lib/libvulkan.so.1",
    ))


def _detect_x86_vulkan_gpu():
    """Return whether x86 PCI data shows a supported display GPU vendor."""
    try:
        if _machine_tag() != "x86_64":
            return False
    except BackendUnavailable:
        return False
    pci_root = "/sys/bus/pci/devices"
    try:
        devices = os.listdir(pci_root)
    except OSError:
        return False
    for name in devices:
        device = os.path.join(pci_root, name)
        try:
            with open(os.path.join(device, "class")) as handle:
                pci_class = handle.read().strip().lower()
            with open(os.path.join(device, "vendor")) as handle:
                vendor = handle.read().strip().lower()
        except OSError:
            continue
        if (pci_class.startswith("0x03")
                and vendor in _X86_VULKAN_GPU_VENDORS):
            return True
    return False


def _x86_vulkan_runtime_installed():
    """Return whether the x86 GPU runtime package is installed.

    The same check the loader makes (_target_installed), not a bare
    find_spec: a directory left behind by an uninstalled GPU runtime has a
    module spec too, and taking it for the GPU runtime would hide the valid
    CPU runtime.
    """
    return _target_installed("vulkan_x86_64")


def _resolve_backend(requested):
    """Return ``(kind, chip)`` for an automatic or forced backend.

    Forced unavailable backends raise instead of silently falling back.
    """
    requested = requested or "auto"
    if requested == "cpu":
        return "cpu", None
    if requested == "rknn":
        chip = _detect_rockchip_chip()
        if chip not in _SUPPORTED_RKNN_CHIPS or not _rknn_runtime_present():
            raise BackendUnavailable(
                "aiBackend is forced to rknn, but no Rockchip NPU runtime "
                "and supported RK3566/RK3576/RK3588 SoC were detected on "
                "this machine"
            )
        return "rknn", chip
    if requested == "awnn":
        if _awnn_t527_runtime_present():
            return "awnn", "t527"
        if not _awnn_runtime_present():
            raise BackendUnavailable(
                "aiBackend is forced to awnn, but no A733 or T527 VIPLite "
                "runtime was detected on this machine"
            )
        return "awnn", None
    if requested == "acl":
        if not _acl_runtime_present():
            raise BackendUnavailable(
                "aiBackend is forced to acl, but no Ascend device and CANN "
                "runtime were detected on this machine"
            )
        return "acl", None
    if requested == "bpu":
        chip = _detect_drobotics_chip()
        if chip not in _SUPPORTED_BPU_CHIPS or not _bpu_runtime_present():
            raise BackendUnavailable(
                "aiBackend is forced to bpu, but no D-Robotics BPU runtime "
                "and supported SoC were detected on this machine"
            )
        return "bpu", chip
    if requested == "vulkan":
        if not _vulkan_runtime_present():
            raise BackendUnavailable(
                "aiBackend is forced to vulkan, but no supported 64-bit "
                "ARM or x86 Vulkan loader was detected on this machine"
            )
        return "vulkan", None
    if requested == "coreml":
        if not _coreml_runtime_present():
            raise BackendUnavailable(
                "aiBackend is forced to coreml, but this is not an Apple "
                "silicon Mac with CoreML"
            )
        return "coreml", None
    # Treat unrecognised persisted/API values as auto so detection stays up.
    chip = _detect_rockchip_chip()
    if chip in _SUPPORTED_RKNN_CHIPS and _rknn_runtime_present():
        return "rknn", chip
    if _awnn_t527_runtime_present():
        return "awnn", "t527"
    if _awnn_runtime_present():
        return "awnn", None
    if _acl_runtime_present():
        return "acl", None
    bpu_chip = _detect_drobotics_chip()
    if bpu_chip in _SUPPORTED_BPU_CHIPS and _bpu_runtime_present():
        return "bpu", bpu_chip
    if (
        (
            _detect_nvidia_tegra()
            or (
                _detect_x86_vulkan_gpu()
                and _x86_vulkan_runtime_installed()
            )
        )
        and _vulkan_runtime_present()
    ):
        return "vulkan", None
    if _coreml_runtime_present():
        return "coreml", None
    return "cpu", None


def _accelerator_daemon_name(kind, chip=None):
    """Return the packaged daemon file name of an accelerator backend."""
    if kind == "rknn":
        return "nozcam_daemon.rknn.aarch64"
    if kind == "awnn":
        # The two VIPLite stacks need different binaries: v1.13 links
        # libVIPlite/libVIPuser, v2.0 links libNBGlinker/libVIPhal. The
        # awnn_* API above them is identical, so both are built from the
        # same source, but neither binary loads the other's libraries.
        return ("nozcam_daemon.awnn113.aarch64" if chip == "t527"
                else "nozcam_daemon.awnn.aarch64")
    if kind == "acl":
        return "nozcam_daemon.acl.aarch64"
    if kind == "bpu":
        return "nozcam_daemon.drobotics.aarch64"
    if kind == "vulkan":
        return f"nozcam_daemon.vulkan.{_machine_tag()}"
    if kind == "coreml":
        # The macOS daemon carries both the CoreML and XNNPACK delegates.
        return "nozcam_daemon.macos.arm64"
    raise BackendUnavailable(f"no accelerator daemon for {kind!r}")


def _backend_installed(kind, chip, plugin_dir=None):
    """Return whether the runtime package and daemon for ``kind`` exist.

    A library on the system is not enough: the RDK X5 ships libvulkan.so.1,
    but forcing "vulkan" there fails because no GPU runtime package is
    installed. Only a backend whose own daemon is present can run.
    """
    try:
        bin_dir, _model_dir, _target = _runtime_directories(
            plugin_dir, kind, chip)
        name = _accelerator_daemon_name(kind, chip)
    except Exception:
        # Not installed, or an installed runtime that does not import:
        # either way this board cannot run it.
        return False
    return os.path.isfile(os.path.join(bin_dir, name))


# The accelerators the settings menu may offer, in its order; each appears
# only on a machine where _resolve_backend accepts it and its runtime
# package and daemon are installed (_backend_installed). "acl" (Ascend) is
# deliberately absent: it is not released, so it is never offered, though
# Auto and a hand-set value still reach it.
MENU_BACKENDS = ("rknn", "awnn", "bpu", "vulkan", "coreml")
_AVAILABLE_BACKENDS = None


def available_backends(refresh=False, plugin_dir=None):
    """The aiBackend values to offer here: "auto", "cpu", and each
    MENU_BACKENDS entry that _resolve_backend accepts and whose runtime is
    installed, so the settings menu offers only those (a Jetson gets GPU and
    CPU, not an NPU it lacks; an RDK X5 with a Vulkan loader but no GPU
    runtime gets no GPU).

    ``plugin_dir`` lets a source checkout's in-tree runtime count. The
    probes read sysfs and look for runtime packages; neither changes while
    OctoPrint runs, so the answer is computed once (the exception is a
    librknnrt.so that is still to be downloaded).
    """
    global _AVAILABLE_BACKENDS
    if _AVAILABLE_BACKENDS is None or refresh:
        found = ["auto", "cpu"]
        for kind in MENU_BACKENDS:
            try:
                kind_resolved, chip = _resolve_backend(kind)
            except BackendUnavailable:
                continue
            if not _backend_installed(kind_resolved, chip, plugin_dir):
                continue
            found.append(kind)
        if _rknn_library_missing():
            # Its download may end while OctoPrint runs: ask again then.
            return found
        _AVAILABLE_BACKENDS = found
    return list(_AVAILABLE_BACKENDS)


def board_runs_large_model():
    """True where the AI runs the 1280x736 model, False where it runs the
    640x384 or 640x352 one: the default Sensitivity level depends on it
    (settings_schema.STRICT_LEVEL).

    x86 and the Mac run the large model on every backend. An ARM board runs
    it on its GPU or NPU only (src/runtime/models.json), so there the answer
    is whether Auto takes an accelerator whose runtime Wheel is
    installed.

    The answer is about the hardware, not about the daemon that runs now. It
    stays the same when the accelerator fails and the CPU takes over, and
    when the user selects another Compute Backend: a default must not move
    the user's slider while OctoPrint runs.
    """
    if _machine_tag() not in cpu_class.ARM_TAGS:
        return True
    kind, chip = _resolve_backend("auto")
    if kind == "cpu" and _rknn_library_missing():
        # The NPU follows as soon as its library is downloaded.
        kind, chip = "rknn", _detect_rockchip_chip()
    return kind != "cpu" and _backend_installed(kind, chip)


def _runtime_target(kind, chip):
    """Return the runtime package owning this runner and model.

    Accelerator packages also own their board's aarch64 CPU fallback, even if
    the accelerator runtime is temporarily unavailable. For the CPU it is
    the first installed of _cpu_runtime_candidates, else the target setup.py
    installs.
    """
    if kind == "rknn":
        return "rknn%s" % (chip[2:] if chip.startswith("rk") else chip)
    if kind == "awnn":
        return "awnnt527" if chip == "t527" else kind
    if kind == "acl":
        return kind
    if kind == "bpu":
        return f"bpu_{chip}"
    if kind == "vulkan":
        return ("vulkan_x86_64"
                if _machine_tag() == "x86_64" else "vulkan")

    candidates = _cpu_runtime_candidates()
    for target in candidates:
        if _target_installed(target):
            return target
    # None installed: name the target setup.py installs, so the error says
    # which Wheel to install.
    return candidates[0]


def _install_target():
    """Return the runtime target setup.py installs on this machine.

    The rule is cpu_class.install_target, which setup.py calls with its own
    copies of these probes, so install time and start time agree.
    """
    tag = _machine_tag()
    board_class = (_board_cpu_class(tag)[0] if tag in cpu_class.ARM_TAGS
                   else cpu_class.STANDARD)
    return cpu_class.install_target(
        tag, board_class,
        rockchip_chip=_detect_rockchip_chip(),
        rknn_runtime=_rknn_runtime_present() or cpu_class.rknpu_bound(),
        t527_runtime=_awnn_t527_runtime_present(),
        bpu_chip=_detect_drobotics_chip(),
        bpu_runtime=_bpu_runtime_present(),
        awnn_runtime=_awnn_runtime_present(),
        acl_runtime=_acl_runtime_present(),
        tegra=_detect_nvidia_tegra(),
        vulkan_loader=_vulkan_runtime_present(),
        x86_gpu=_detect_x86_vulkan_gpu(),
    )


def _cpu_runtime_candidates():
    """Return the runtime targets whose CPU payload this machine may run.

    In order:
      1. the target setup.py installs now (_install_target);
      2. the accelerator runtime this chip would get with its vendor library
         (an RK3566's rknn3566), whose Wheel also carries the board's CPU
         model: it stays usable when the library disappears after install,
         or when the accelerator fails to start. Where the device tree does
         not name the chip because a container hides it, each Rockchip and
         RDK X5 runtime counts: only an installed one is taken;
      3. the plain CPU runtime of this machine (its board class on ARM).

    Each is a whole runtime Wheel with its one CPU model, so this is not a
    CPU-to-CPU model fallback: the first one installed is the one the board
    has. Another board class's runtime is never a candidate
    (_installed_other_class reports it instead).
    """
    tag = _machine_tag()
    found = [_install_target()]
    if tag == "aarch64":
        chip = _detect_rockchip_chip()
        if chip in _SUPPORTED_RKNN_CHIPS:
            found.append("rknn" + chip[2:])
        if os.path.exists("/dev/vipcore"):
            found.append("awnnt527" if _detect_allwinner_vip_chip() == "t527"
                         else "awnn")
        bpu_chip = _detect_drobotics_chip()
        if bpu_chip in _SUPPORTED_BPU_CHIPS:
            found.append(f"bpu_{bpu_chip}")
        if _detect_nvidia_tegra():
            found.append("vulkan")
        if not os.path.exists("/proc/device-tree/compatible"):
            found.extend("rknn" + name[2:] for name in _SUPPORTED_RKNN_CHIPS)
            found.extend(f"bpu_{name}" for name in _SUPPORTED_BPU_CHIPS)
    elif tag == "x86_64":
        found.append("vulkan_x86_64")
    if tag in cpu_class.ARM_TAGS:
        # The class's own runtime, then the older ones it also runs (sdot:
        # standard), cpu_class.runtime_classes.
        found.extend(cpu_class.runtime_target(tag, cls) for cls in
                     cpu_class.runtime_classes(_board_cpu_class(tag)[0]))
    else:
        found.append(tag)
    ordered = []
    for target in found:
        if target not in ordered:
            ordered.append(target)
    return ordered


def _board_cpu_class(tag):
    """Return (class, reason) of this board (cpu_class.classify).

    Reads the probes through this module's globals. Any surprise answers
    standard, as setup.py's cpu_class.detect does, so both sides agree.
    """
    try:
        return cpu_class.classify(_read_board_model(), _read_cpuinfo(), tag,
                                  _mem_total_mib())
    except Exception as exc:  # noqa: BLE001
        return cpu_class.STANDARD, f"board check failed: {exc!r}"


def _class_of_target(target):
    """Return (machine tag, class) of an ARM CPU runtime target, else None."""
    for tag in cpu_class.ARM_TAGS:
        for cls in cpu_class.CLASSES:
            if cpu_class.runtime_target(tag, cls) == target:
                return tag, cls
    return None


def _import_runtime(module_name):
    """Import an installed runtime package, or return None when absent.

    A directory left behind by an uninstall (no __init__.py, e.g. holding
    only stray backup files) imports as a namespace package; it is not an
    installed runtime. Errors raised inside a real package propagate.
    """
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        if getattr(exc, "name", None) not in (None, module_name):
            raise
        return None
    spec = getattr(module, "__spec__", None)
    if (spec is not None and spec.origin in (None, "namespace")
            and spec.submodule_search_locations is not None):
        # Forget the namespace module, so a runtime installed over the
        # leftover directory later imports as the real package.
        if sys.modules.get(module_name) is module:
            del sys.modules[module_name]
        return None
    return module


def _target_installed(target):
    """Return whether a runtime package of ``target`` is installed.

    A package counts when it imports as a real package (_import_runtime)
    and identifies itself as ``target``: pinozcam_runner, for one, is the
    module name of several targets' Wheels. A package that raises on import
    counts as installed, so _runtime_directories reports its error instead
    of quietly choosing another runtime.
    """
    module_names = _RUNTIME_MODULES.get(target, ())
    if isinstance(module_names, str):
        module_names = (module_names,)
    for module_name in module_names:
        try:
            module = _import_runtime(module_name)
        except Exception:  # noqa: BLE001 -- reported by the loader
            return True
        if module is not None and getattr(module, "TARGET", None) == target:
            return True
    return False


def _installed_other_class(target):
    """Return the class of another installed runtime of target's machine.

    None unless target is an ARM CPU runtime target and the runtime of a
    different board class is installed instead.
    """
    owner = _class_of_target(target)
    if owner is None:
        return None
    tag, wanted = owner
    for cls in cpu_class.CLASSES:
        if cls == wanted:
            continue
        if _target_installed(cpu_class.runtime_target(tag, cls)):
            return cls
    return None


def _runtime_directories(plugin_dir, kind, chip):
    """Return native payload directories and target package name.

    Only absence of the target module permits the source-checkout fallback.
    An installed runtime that fails on import is a BackendUnavailable like
    every other unusable one, so the plugin starts and says so.
    """
    target = _runtime_target(kind, chip)
    module_names = _RUNTIME_MODULES.get(target)
    if module_names is None:
        raise BackendUnavailable(
            f"no PiNozCam runtime package is defined for target {target}")
    if isinstance(module_names, str):
        module_names = (module_names,)
    for module_name in module_names:
        try:
            module = _import_runtime(module_name)
        except Exception as exc:  # noqa: BLE001 -- whatever the file holds
            raise BackendUnavailable(
                f"runtime package {module_name} is damaged "
                f"({type(exc).__name__}: {exc}); reinstall PiNozCam") from exc
        if module is None:
            continue
        bin_dir = getattr(module, "BIN_DIR", None)
        model_dir = getattr(module, "MODEL_DIR", None)
        packaged_target = getattr(module, "TARGET", None)
        if packaged_target != target:
            raise BackendUnavailable(
                f"runtime package {module_name} identifies itself as "
                f"{packaged_target!r}, expected {target!r}")
        if not bin_dir or not model_dir:
            raise BackendUnavailable(
                f"runtime package {module_name} has no BIN_DIR/MODEL_DIR metadata")
        return bin_dir, model_dir, target

    # Only another board class's runtime: refuse rather than run its model.
    installed = _installed_other_class(target)
    if installed is not None:
        raise RuntimeBoardMismatch(installed, _class_of_target(target)[1])

    # Source-checkout fallback accepts either package or repository root.
    legacy_roots = (
        plugin_dir,
        os.path.join(plugin_dir, "octoprint_pinozcam"),
    ) if plugin_dir else ()
    for legacy_root in legacy_roots:
        bin_dir = os.path.join(legacy_root, "static", "bin")
        model_dir = os.path.join(legacy_root, "static", "models")
        if os.path.isdir(bin_dir) and os.path.isdir(model_dir):
            return bin_dir, model_dir, "legacy-in-tree"
    if target == "acl":
        # No package is released, so none must be asked for.
        raise BackendUnavailable("PiNozCam has no package for this NPU yet")
    raise BackendUnavailable(
        "native runtime is not installed: expected Python package "
        "{}".format(" or ".join(module_names)))


def model_identity(path):
    """Return an opaque, low-cost model identifier for diagnostics.

    It hashes the size and edge blocks rather than the entire large model;
    structural compatibility is checked separately by the handshake.
    """
    try:
        size = os.path.getsize(path)
        digest = hashlib.sha256()
        digest.update(str(size).encode())
        with open(path, "rb") as handle:
            digest.update(handle.read(65536))
            if size > 131072:
                handle.seek(-65536, os.SEEK_END)
                digest.update(handle.read(65536))
        return (f"{os.path.basename(path)} size={size} "
                f"id={digest.hexdigest()[:16]}")
    except OSError as exc:
        return f"{os.path.basename(path)} (unreadable: {exc})"


class NozcamBackend:
    """Resident nozcam_daemon, restarted on demand.

    Thread safety: one lock serialises the whole request/response
    exchange. The protocol is strictly synchronous -- a second writer
    would interleave frames into the same pipe and desynchronise every
    later reply.
    """

    # Model canvas. Class-level defaults; the daemon's INFO replaces them per
    # instance at handshake.
    _proc_w = PROC_WIDTH
    _proc_h = PROC_HEIGHT
    # Ownership defaults; __init__ sets them per instance (see borrow()).
    _retired = False
    _borrowers = 0
    # What the running daemon announced it can do beyond the four legacy
    # commands (native_wire.NativeVision), None for nothing. Read from the
    # INFO of every start; a daemon that stopped announces nothing.
    _native = None
    # Why the running daemon has no native way (native_problem), or None.
    _native_missing = None
    # Why this backend gave the native way up: a failure that another daemon
    # would repeat. It offers no channel and sends no JPEG from then on.
    _native_refused = None
    # (time, pid) of the daemons that went away on a camera picture.
    _native_exits = ()
    _native_clock = staticmethod(time.monotonic)
    # Set by each start: the daemon runs on other CPUs than it was given
    # ("runs on CPUs 0,1,2,3 instead of 0,1"), or frames cannot be scored on
    # score_cpus; None when all is as planned. scoring_off_plan: the second.
    affinity_problem = None
    scoring_off_plan = False
    # The scoring CPUs that belong to the AI CPUs a start is given
    # (cpu_affinity.CpuPlan.score); set by the owner. Empty: the scoring
    # thread is not pinned.
    score_cpus = ()
    # Asked before every start: the owner's plan for the CPUs there are now.
    # Returns the AI CPUs and sets score_cpus. None: a start uses the CPUs it
    # is given.
    replan = None
    # The running daemon's native_sampler.SamplingChannel, or None. Every
    # start has its own; NativeFrameBuffer follows it.
    sampling_channel = None
    # A start's native_sampler.ChannelOffer until its INFO is read.
    _channel_offer = None
    # What _leave_accelerator gave up, by attribute name, until the CPU has
    # started; else None.
    _left = None

    def __init__(self, plugin_dir, logger, model_name=None, backend=None,
                 verbose=None):
        """Configure a lazily started client for the selected backend.

        `verbose()` says whether Debug Logging is on now; only then is the
        daemon's stderr forwarded to the log (None: never).
        """
        self._logger = logger
        self._verbose = verbose if verbose is not None else (lambda: False)
        self._lock = threading.Lock()
        # Ownership: whoever constructs a backend owns it and ends it with
        # stop(). Anyone else (the Speed Test with the detector's backend)
        # uses it only inside borrow(): stop() waits for borrowers, and a
        # retired backend never starts another daemon.
        self._borrow_cond = threading.Condition()
        self._borrowers = 0
        self._retired = False
        self._proc = None
        self._stderr_thread = None
        self._daemon_last_line = None
        # Daemon argv parameters require a restart when they change.
        self._live_score_threshold = None
        self._live_sensitivity = None
        self._live_cpus = None
        # Failures slow retries but never permanently disable monitoring.
        # Two counts: failed starts, which a start passing its warm-up
        # self-check clears, and failed detection calls, which only a frame
        # that goes through clears. A daemon that passes every warm-up and
        # then fails every frame still backs off 1, 5, 30 s.
        self._fail_count = 0
        self._op_fail_count = 0
        # Why the last detection call failed (cpu_next).
        self._op_error = None
        self._retry_after = 0.0
        self._call_started = 0.0
        # Request IDs survive daemon restarts, wrap at uint32, and skip zero.
        # This prevents a late reply or legacy zero echo from matching.
        # One counter for every inference command.
        self._req_id = 0
        self._last_req_id = None
        # Outcomes of the JPEG input, by kind (native_status()).
        self._native_counts = collections.Counter()
        # The newest context id sent to the running daemon in a command 5
        # (measure_jpeg); 0 for none. Every start begins again at 0.
        self._sent_context = 0
        self._native_told = set()
        # Instance timeouts allow platform-specific adjustment.
        self.start_timeout = START_TIMEOUT
        self.infer_timeout = INFER_TIMEOUT
        # Positive niceness yields CPU time independently of affinity.
        self.nice = 10

        self._requested_backend = backend or "auto"
        # Set when an auto-selected accelerator was replaced by the CPU
        # fallback: {"from", "label", "reason"}; see the fallback property.
        self._fallback = None
        # The reasons of the last AiCannotStart, until a start succeeds; a
        # start refused by the backoff repeats them instead of a bare count.
        self._unavailable = None
        if (downloaded_rknn is not None
                and self._requested_backend in ("auto", "rknn")
                and _rknn_library_wanted()):
            downloaded_rknn.fetch(_rknn_library_wanted)
        self._kind, chip = _resolve_backend(self._requested_backend)
        try:
            self._bin_dir, self._model_dir, self._runtime_target = (
                _runtime_directories(plugin_dir, self._kind, chip))
        except RuntimeBoardMismatch as exc:
            # The CPU is this board's only backend and its runtime belongs
            # to another board class: AI cannot start until a reinstall.
            raise self._cannot_start(exc) from exc
        except BackendUnavailable as exc:
            if self._kind == "cpu":
                # The CPU runtime is the last one there is, and it is missing
                # (or unusable): AI cannot start, like a missing CPU model.
                raise self._cannot_start(exc) from exc
            if self._requested_backend != "auto":
                raise
            # The accelerator came after the installation (an NPU switched
            # on, a library added), so the installed runtime is a CPU one.
            failed = self._failure_of_current(exc)
            try:
                self._bin_dir, self._model_dir, self._runtime_target = (
                    _runtime_directories(plugin_dir, "cpu", None))
            except BackendUnavailable:
                raise exc from None
            self._kind, chip, self._fallback = "cpu", None, failed
            self._logger.warning(
                "%s: %s. Using the CPU%s.", failed["label"], failed["reason"],
                "" if failed["from"] == "acl"
                else "; reinstall PiNozCam to use the accelerator")
        try:
            self._select_payload(self._kind, chip, model_name)
        except BackendUnavailable as exc:
            if self._kind != "cpu":
                raise
            # The CPU is the last backend there is (a CPU-only board or a
            # forced CPU): a CPU selection that fails means AI cannot start.
            raise self._cannot_start(exc) from exc
        if runtime_check is not None and self._runtime_target != "legacy-in-tree":
            runtime_check.look(os.path.dirname(self._bin_dir),
                               (self._daemon_path, self._model_path))

    def _select_payload(self, kind, chip=None, model_name=None):
        """Select one runner/model pair from the owning runtime package.

        The whole selection (kind, daemon, model, model load mode) is built
        first and published only when every part of it is known. A part
        that fails raises BackendUnavailable and leaves the previous
        selection unchanged, so kind, daemon and model always belong
        together.
        """
        payload = self._payload_for(kind, chip, model_name)
        for name, value in payload.items():
            setattr(self, name, value)

    def _payload_for(self, kind, chip=None, model_name=None):
        """Return the attributes _select_payload publishes for ``kind``."""
        # _model_load: NOZCAM_MODEL_LOAD for the daemon; only the CPU daemon
        # reads it.
        payload = {"_kind": kind, "_model_load": None}
        if kind in BACKEND_LABELS:
            payload["_daemon_path"] = os.path.join(
                self._bin_dir, _accelerator_daemon_name(kind, chip))
        if kind == "rknn":
            # Each RKNN runtime owns exactly one chip-specific model.
            payload["_model_path"] = self._pick_model(
                model_name, os.path.join(
                    self._model_dir, f"nozcam-{chip}.rknn"))
        elif kind == "awnn":
            if chip == "t527":
                payload["_lib_dir"] = _awnn_v113_lib_dir()
                payload["_model_path"] = self._pick_model(
                    model_name,
                    os.path.join(self._model_dir, "nozcam-t527.nb"))
            else:
                payload["_model_path"] = self._pick_model(
                    model_name,
                    os.path.join(self._model_dir, "nozcam-a733.nb"))
        elif kind == "acl":
            payload["_model_path"] = self._pick_model(
                model_name,
                os.path.join(self._model_dir, "nozcam-ascend310b.om"))
        elif kind == "bpu":
            payload["_model_path"] = self._pick_model(
                model_name,
                os.path.join(self._model_dir, f"nozcam-{chip}.bin"))
        elif kind == "vulkan":
            payload["_tag"] = _machine_tag()
            payload["_model_path"] = self._pick_model(
                model_name, os.path.join(self._model_dir, "nozcam-gpu.pte"))
        elif kind == "coreml":
            # The only accelerator that shares its binary with the CPU
            # backend: the macOS daemon is built with both the CoreML and
            # the XNNPACK delegate, so falling back is a change of model,
            # not of process image.
            payload["_tag"] = _machine_tag()
            payload["_model_path"] = self._pick_model(
                model_name,
                os.path.join(self._model_dir, "nozcam-coreml.pte"))
        else:
            tag = payload["_tag"] = _machine_tag()
            # ".static" is a claim, not decoration: the Linux daemons are
            # fully static so they run on any glibc. macOS has no static
            # libSystem, so its daemon links libSystem and libc++ and is
            # named without that suffix rather than lying about it.
            name = ("nozcam_daemon.macos.arm64"
                    if tag == "macos_arm64"
                    else f"nozcam_daemon.{tag}.static")
            payload["_daemon_path"] = os.path.join(self._bin_dir, name)
            payload["_model_path"] = (
                self._pick_model(model_name, None) if model_name
                else self._cpu_model_path(tag))
            payload["_model_load"] = self._cpu_model_load(tag)
        return payload

    def _cpu_model_load(self, tag):
        """Return how the CPU daemon loads its model, by board memory."""
        try:
            model_load, reason = _choose_model_load(tag, _mem_total_mib())
        except Exception as exc:
            # The load mode changes memory use, never results: keep default.
            model_load, reason = None, f"memory check failed: {exc!r}"
        self._logger.info("CPU model load: %s (%s)",
                          model_load or "file", reason)
        return model_load

    def _cpu_model_path(self, tag):
        """Return the CPU model: the runtime's one DEFAULT_MODEL.

        Every CPU runtime ships exactly one CPU model (a CPU-only ARM board
        gets the runtime of its board class, cpu_class.py), so there is
        nothing to choose and nothing to fall back to; this only logs
        which runtime and why.
        """
        path = os.path.join(self._model_dir, DEFAULT_MODEL)
        if tag in cpu_class.ARM_TAGS:
            cls, reason = _board_cpu_class(tag)
            self._logger.info("CPU model: %s of runtime %s (board class %s: "
                              "%s)", DEFAULT_MODEL, self._runtime_target,
                              cls, reason)
        else:
            self._logger.info("CPU model: %s of runtime %s", DEFAULT_MODEL,
                              self._runtime_target)
        return path

    def _may_fallback_to_cpu(self):
        """Return whether an auto-selected accelerator may use CPU."""
        return (self._requested_backend == "auto"
                and self._kind in ("rknn", "awnn", "acl", "bpu", "vulkan",
                                   "coreml"))

    @property
    def cpu_next(self):
        """True when the next start uses the CPU: the accelerator of auto
        mode passes its starts and fails on every picture."""
        return (self._op_fail_count >= FAILED_PICTURES_BEFORE_CPU
                and self._may_fallback_to_cpu())

    def _leave_accelerator(self):
        """Switch to the CPU because of cpu_next. Under _lock.

        Raises AiCannotStart when there is no CPU payload to select. The
        accelerator then gets as many pictures again, and also when the CPU
        does not start (_back_to_accelerator).
        """
        exc = BackendUnavailable("%d pictures in a row failed: %s" % (
            self._op_fail_count, self._op_error))
        accelerator = self._failure_of_current(exc)
        left = {name: getattr(self, name, None) for name in (
            "_kind", "_daemon_path", "_model_path", "_model_load", "_lib_dir",
            "_tag", "_native_refused", "_native_exits")}
        try:
            self._fall_back_to_cpu(exc, "failed on the pictures")
        except BackendUnavailable as cpu_exc:
            self._op_fail_count = 0
            raise self._cannot_start(cpu_exc, retry_in=self._note_failure(),
                                     failed=accelerator) from cpu_exc
        self._left = left

    def _back_to_accelerator(self):
        """The CPU that replaced the accelerator did not start: select the
        accelerator again. Under _lock.

        Its problem may have been a short one. Without this, only the CPU
        would be tried until the print ends, and nothing would watch it.
        """
        if self._left is None:
            return
        self.__dict__.update(self._left)
        self._left = self._fallback = None
        self._op_fail_count = 0
        self._logger.warning(
            "The CPU did not start either; the next start uses %s again.",
            backend_label(self._kind))

    def _cannot_start(self, cpu_reason, retry_in=None, failed=None):
        """Return the AiCannotStart for a CPU that failed, and remember it.

        The chain starts with the accelerator this session fell back from,
        if any, so a later retry of the CPU alone still names it; else
        with ``failed`` ({"from", "label", "reason"}), the accelerator whose
        CPU fallback could not even be selected.
        """
        reasons = []
        first = self._fallback or failed
        if first:
            reasons.append({"backend": first["from"],
                            "label": first["label"],
                            "reason": first["reason"]})
        reasons.append({"backend": "cpu", "label": CPU_LABEL,
                        "reason": _strip_ansi(str(cpu_reason))})
        self._unavailable = reasons
        return AiCannotStart(reasons, retry_in=retry_in)

    def _failure_of_current(self, exc):
        """{"from", "label", "reason"} for the selected payload's failure."""
        return {"from": self._kind, "label": backend_label(self._kind),
                "reason": _strip_ansi(str(exc))}

    def _fall_back_to_cpu(self, exc, what="failed to start"):
        """Switch an auto-selected accelerator to the bundled CPU payload.

        Records why, so the status and the Speed Test can say that the
        accelerator is not the one running. Returns (kind, label) of the
        accelerator that failed.

        The CPU selection is complete before anything changes: when it
        fails (BackendUnavailable), the accelerator stays selected and no
        fallback is recorded, and the caller reports both reasons with
        _cannot_start(failed=...).

        A native way given up so far was given up for the accelerator's
        daemon. The CPU daemon is another program, unless both are the same
        file (macOS), and is asked again.
        """
        failed = self._failure_of_current(exc)
        accelerator_daemon = self._daemon_path
        self._select_payload("cpu")
        self._fallback = failed
        if self._daemon_path != accelerator_daemon:
            self._native_refused, self._native_exits = None, ()
        self._logger.warning(
            "Auto-selected %s backend %s; using the bundled CPU fallback "
            "for this detector session: %s", failed["label"], what,
            failed["reason"])
        return failed["from"], failed["label"]

    @property
    def fallback(self):
        """{"from", "label", "reason"} after an automatic switch from an
        accelerator to the CPU, else None."""
        return dict(self._fallback) if self._fallback else None

    def _pick_model(self, model_name, default):
        """Return the caller's model override or this backend's default."""
        if model_name:
            return os.path.join(self._model_dir, model_name)
        return default

    def preflight(self, wait=True):
        """Raise BackendUnavailable unless the binary and model exist and are
        as they were installed. The first look at a file reads all of it;
        ``wait`` False leaves that out.

        An auto-selected accelerator whose files are missing switches to the
        bundled CPU fallback here, as a failed start does in ensure_started,
        so the startup probe, the Speed Test and detection all agree.
        """
        try:
            self._preflight_files(wait)
        except BackendUnavailable as exc:
            if self._may_fallback_to_cpu():
                accelerator = self._failure_of_current(exc)
                try:
                    # A CPU selection that fails and CPU files that are
                    # missing are the same answer: both reasons.
                    self._fall_back_to_cpu(exc)
                    self._preflight_files(wait)
                except BackendUnavailable as cpu_exc:
                    raise self._cannot_start(
                        cpu_exc, failed=accelerator) from cpu_exc
            elif self._kind == "cpu":
                # The CPU is the last backend there is.
                raise self._cannot_start(exc) from exc
            else:
                raise

    def _preflight_files(self, wait=True):
        """Raise BackendUnavailable unless this payload's files are good.

        Also restores the executable bit: setuptools' package_data does
        not preserve mode bits, so a pip-installed daemon arrives 0644
        and exec() fails with EACCES.
        """
        if runtime_check is not None:
            for what, path in (("AI program", self._daemon_path),
                               ("AI model", self._model_path)):
                reason = runtime_check.reason(path, wait)
                if reason:
                    raise BackendUnavailable(f"the {what} {reason}")
        if not os.path.exists(self._daemon_path):
            raise BackendUnavailable(
                f"daemon binary missing: {self._daemon_path}"
            )
        if not os.path.exists(self._model_path):
            raise BackendUnavailable(
                f"model missing: {self._model_path}"
            )
        if not os.access(self._daemon_path, os.X_OK):
            try:
                os.chmod(self._daemon_path, 0o755)
                self._logger.info(
                    "Restored +x on %s", self._daemon_path
                )
            except OSError as exc:
                raise BackendUnavailable(
                    f"cannot make {self._daemon_path} executable: {exc}"
                ) from exc

    def describe(self):
        """One line naming the binary and model in use, for the log."""
        model = os.path.basename(self._model_path)
        if os.path.isdir(self._model_path):
            model = f"{model}/ (auto-select for this chip)"
        if self._kind == "rknn":
            model = f"{model} + {rknn_library_text()}"
        return f"{os.path.basename(self._daemon_path)} + {model}"

    @property
    def requested(self):
        """The Compute Backend this client was made for, "auto" included."""
        return self._requested_backend

    @property
    def kind(self):
        """Return the backend this live client is currently using.

        Automatic accelerator startup can fall back to the bundled CPU runtime,
        so status must read the live client instead of guessing from the
        saved setting.
        """
        return self._kind

    def is_alive(self):
        """True while the daemon process exists and has not exited."""
        return self._proc is not None and self._proc.poll() is None

    @contextlib.contextmanager
    def borrow(self):
        """Use a backend that another component owns (the detector's).

        Raises BackendRetired when the owner has already stopped it. While
        it is borrowed, the owner's stop() waits for the borrower (up to
        RETIRE_WAIT) before it stops the daemon; meanwhile the running
        daemon still serves the borrower, but nothing starts a new one. A
        borrower whose daemon is stopped anyway gets BackendRetired from
        infer(), never a new daemon.
        """
        with self._borrow_cond:
            self._raise_if_retired()
            self._borrowers += 1
        try:
            yield self
        finally:
            with self._borrow_cond:
                self._borrowers -= 1
                self._borrow_cond.notify_all()

    def _raise_if_retired(self, exc=None):
        """Raise BackendRetired once the owner has stopped this backend."""
        if self._retired:
            raise BackendRetired(
                "the inference backend was stopped by its owner (detection "
                "ended); it starts no new daemon") from exc

    # Demote verbose runtime probes and startup details already in handshake.
    _NOISE = ("cpuinfo_utils", "daemon ready:")

    def _drain_stderr(self, proc, clock=time.monotonic):
        """Continuously drain daemon stderr so its pipe cannot block.

        Forwarded only while Debug Logging is on (the plugin switch, not
        just the logger level: OctoPrint's Logging page must not turn a
        chatty daemon on by itself), and bounded in line length and rate.
        """
        window_start = clock()
        forwarded = dropped = 0
        # The line being read, None between lines.
        current = None
        try:
            for raw in iter(lambda: proc.stderr.readline(DAEMON_READ_BYTES),
                            b""):
                if current is None:
                    current = _StderrLine()
                ended = raw.endswith(b"\n")
                current.feed(raw, final=ended)
                if not ended:
                    continue
                line, reason = current.result()
                current = None
                if not line:
                    # Blank, however long: the last real line stays the
                    # reason.
                    continue
                if _is_reason(reason):
                    # Kept so a daemon that exits before answering can say
                    # why; a banner or a start line never replaces it.
                    self._daemon_last_line = reason
                if not self._verbose():
                    continue
                now = clock()
                if now - window_start >= 60.0:
                    if dropped:
                        self._logger.info(
                            "nozcam_daemon: %d more lines in the last "
                            "minute were not logged.", dropped)
                    window_start, forwarded, dropped = now, 0, 0
                if forwarded >= DAEMON_LINES_PER_MINUTE:
                    dropped += 1
                    continue
                forwarded += 1
                if any(token in line for token in self._NOISE):
                    self._logger.debug("nozcam_daemon: %s", line)
                else:
                    self._logger.info("nozcam_daemon: %s", line)
            if current is not None:
                # A last line without its newline: still the reason.
                current.feed(b"", final=True)
                line, reason = current.result()
                if line and _is_reason(reason):
                    self._daemon_last_line = reason
        except Exception:
            pass

    def _note_failure(self, operational=False):
        """Record a failed start (or, ``operational``, a failed detection
        call) and schedule the next allowed attempt. The delay follows the
        longer of the two runs of failures."""
        if operational:
            self._op_fail_count += 1
        else:
            self._fail_count += 1
        index = min(max(self._fail_count, self._op_fail_count),
                    len(BACKOFF_SECONDS) - 1)
        delay = BACKOFF_SECONDS[index]
        self._retry_after = time.monotonic() + delay
        return delay

    def _note_success(self):
        """Clear both failure counts after a frame goes through."""
        self._fail_count = 0
        self._op_fail_count = 0
        self._retry_after = 0.0

    @property
    def retry_in(self):
        """Seconds until the failure backoff allows the next start; 0 when
        none is pending."""
        return max(0.0, self._retry_after - time.monotonic())

    def ensure_started(self, score_threshold, sensitivity, cpus=None,
                       warm_image=None):
        """Start the daemon, or restart it if its parameters changed.

        ``warm_image`` (a Pillow image, normally the current camera frame)
        is what a start's warm-up self-check runs on; None uses the
        synthetic test image. It is not used when the daemon is already
        running with these parameters.
        """
        with self._lock:
            changed = (
                score_threshold != self._live_score_threshold
                or sensitivity != self._live_sensitivity
                or cpus != self._live_cpus
                or self._scores_elsewhere()
            )
            if self.is_alive() and not changed:
                # Also while stop() waits for borrowers: the daemon is
                # still theirs to use until it is stopped.
                return
            # A retired backend never starts a daemon (see borrow()).
            self._raise_if_retired()
            remaining = self._retry_after - time.monotonic()
            if remaining > 0:
                if self._unavailable:
                    # Same state as the failed start, not a bare count.
                    raise AiCannotStart(self._unavailable, retry_in=remaining)
                refused = BackendUnavailable(
                    f"backend failed "
                    f"{max(self._fail_count, self._op_fail_count)} times; "
                    f"next attempt in {remaining:.0f}s"
                )
                refused.retry_in = remaining
                raise refused
            if self.is_alive():
                self._logger.info(
                    "Backend parameters changed, restarting daemon."
                )
            self._stop_locked()
            if self.cpu_next:
                self._leave_accelerator()
            try:
                self._start_on_plan_locked(score_threshold, sensitivity, cpus,
                                           warm_image)
            except Exception as exc:
                # Public stop() would reacquire this non-reentrant lock.
                self._stop_locked(graceful=False)
                # Retired during the start: no fallback, no failure count.
                self._raise_if_retired(exc)
                if self._may_fallback_to_cpu():
                    accelerator = self._failure_of_current(exc)
                    try:
                        # One handler for every CPU failure: a selection it
                        # cannot make (then the accelerator stays selected)
                        # and a daemon that does not start or pass its
                        # self-check.
                        self._fall_back_to_cpu(exc)
                        self._start_on_plan_locked(
                            score_threshold, sensitivity, cpus, warm_image)
                    except Exception as cpu_exc:
                        self._stop_locked(graceful=False)
                        self._raise_if_retired(cpu_exc)
                        delay = self._note_failure()
                        self._logger.error(
                            "%s failed and its CPU fallback also failed "
                            "(%d in a row), AI cannot start; retrying in "
                            "%.0fs: %s", accelerator["label"],
                            self._fail_count, delay, cpu_exc
                        )
                        raise self._cannot_start(
                            cpu_exc, retry_in=delay,
                            failed=accelerator) from cpu_exc
                    self._started_ok()
                    return
                delay = self._note_failure()
                if self._kind == "cpu":
                    # A CPU-only board, a forced CPU, or the retry of a CPU
                    # fallback: nothing is left to switch to.
                    self._logger.error(
                        "CPU backend start failed (%d in a row), AI cannot "
                        "start; retrying in %.0fs: %s",
                        self._fail_count, delay, exc)
                    cannot = self._cannot_start(exc, retry_in=delay)
                    self._back_to_accelerator()
                    raise cannot from exc
                self._logger.error(
                    "Backend start failed (%d in a row), retrying in "
                    "%.0fs: %s", self._fail_count, delay, exc
                )
                raise
            self._started_ok()

    def _scores_elsewhere(self):
        """True when the running daemon scores on other CPUs than the plan
        now has for it. The CPUs changed; the AI set may still be the same."""
        channel = self.sampling_channel
        return (channel is not None and channel.alive
                and set(channel.score_cpus) != set(self.score_cpus))

    def _planned_cpus(self, cpus):
        """The AI CPUs for a start now: the owner's new plan, or `cpus`."""
        if self.replan is None:
            return cpus
        try:
            return self.replan()
        except Exception as exc:                          # noqa: BLE001
            self._logger.warning(
                "Could not read the CPUs again (%s); starting on the last "
                "plan.", exc)
            return cpus

    def _start_on_plan_locked(self, score_threshold, sensitivity, cpus,
                              warm_image):
        """_start_locked() on the CPUs there are now, not when `cpus` was
        planned (at start-up or a settings save).

        A daemon that reports other CPUs than it was given lost one of them
        in between: planned once more, and started once more if that gives
        other CPUs. If it does not, affinity_problem says what is wrong.
        """
        cpus = self._planned_cpus(cpus)
        self._start_locked(score_threshold, sensitivity, cpus, warm_image)
        if self.affinity_problem is None:
            return
        again = self._planned_cpus(cpus)
        if again != cpus:
            self._logger.warning(
                "The CPUs changed while the daemon started; starting it "
                "again.")
            self._stop_locked()
            self._start_locked(score_threshold, sensitivity, again,
                               warm_image)

    def _started_ok(self):
        """A daemon is up and passed its warm-up self-check: clear the start
        failures. Failed detection calls stay counted until a frame goes
        through (_note_success), so the warm-up cannot reset their backoff."""
        self._unavailable = self._left = None
        self._fail_count = 0
        self._retry_after = 0.0

    def _daemon_env(self):
        """Return the daemon's environment, or None to inherit OctoPrint's.

        Adds NOZCAM_MODEL_LOAD for a low-memory CPU board. A value already
        in OctoPrint's environment wins, so it can be overridden by hand.
        PZ_SCORE_CPUS and PZ_SCORE_FD describe one daemon's scoring thread;
        values OctoPrint inherited are removed.
        """
        env = self._library_env()
        if self._model_load and MODEL_LOAD_ENV not in os.environ:
            env = dict(os.environ) if env is None else env
            env[MODEL_LOAD_ENV] = self._model_load
        inherited = os.environ if env is None else env
        if any(name in inherited for name in _SCORE_ENV):
            env = {name: value for name, value in inherited.items()
                   if name not in _SCORE_ENV}
        return env

    def _library_env(self):
        """Return the library paths this backend's daemon needs, or None.

        The Ascend daemon needs the most: it links libascendcl.so,
        which lives under the CANN install rather than on the default
        loader path, so without these directories it dies immediately with
        "libascendcl.so => not found". CANN's own set_env.sh exports them,
        but a daemon spawned by OctoPrint inherits whatever environment
        OctoPrint was started in -- under systemd, that is not a login
        shell and set_env.sh never ran. Injecting the paths here keeps the
        backend working however OctoPrint itself was launched, instead of
        making the service unit responsible for it.

        The failure this prevents is quiet: the daemon crashes, the
        auto-selected backend falls back to CPU, and inference keeps
        working at ~20x the latency with only a WARNING in the log.
        """
        # The T527 daemon has the same problem from a different vendor: it
        # records an RPATH of /usr/local/lib, as the A733 one does, but
        # WalnutPi installs the VIPLite v1.13 runtime under its own vendor
        # directory. The resolved directory is prepended rather than baking
        # one distribution's layout into the binary. The RKNN daemon gets
        # its directory the same way, asked at every start: a library may
        # have been downloaded since the last one.
        lib_dir = (_rknn_loader_dir() if self._kind == "rknn"
                   else getattr(self, "_lib_dir", None))
        if self._kind in ("awnn", "rknn") and lib_dir:
            env = dict(os.environ)
            inherited = env.get("LD_LIBRARY_PATH")
            env["LD_LIBRARY_PATH"] = (
                f"{lib_dir}:{inherited}" if inherited else lib_dir)
            return env
        if self._kind != "acl":
            return None
        candidates = []
        for root in ("/usr/local/Ascend/ascend-toolkit/latest",
                     os.path.expanduser("~/Ascend/ascend-toolkit/latest")):
            candidates.extend((
                os.path.join(root, "lib64"),
                os.path.join(root, "lib64", "plugin", "opskernel"),
                os.path.join(root, "lib64", "plugin", "nnengine"),
                os.path.join(root, "tools", "aml", "lib64"),
                os.path.join(root, "tools", "aml", "lib64", "plugin"),
            ))
        candidates.extend((
            "/usr/local/Ascend/driver/lib64",
            "/usr/local/Ascend/driver/lib64/common",
            "/usr/local/Ascend/driver/lib64/driver",
        ))
        existing = [path for path in candidates if os.path.isdir(path)]
        if not existing:
            return None
        env = dict(os.environ)
        inherited = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = ":".join(
            existing + ([inherited] if inherited else []))
        return env

    def _exit_reason(self, exc):
        """`exc`, or the daemon's own last words if it has exited."""
        proc, thread = self._proc, self._stderr_thread
        if proc is None:
            return str(exc)
        if proc.poll() is None:
            if isinstance(exc, BackendTimeout):
                # Alive and silent: a hang, not an exit.
                return str(exc)
            # The pipe closed, so the daemon is exiting, but it may not be
            # reapable yet, for example the BPU daemon on the RDK X5. Without
            # a wait the reason would be "daemon closed the pipe" and not its
            # last line.
            try:
                proc.wait(timeout=EXIT_REASON_GRACE)
            except subprocess.TimeoutExpired:
                # Still exiting: the Ascend daemon closes its pipe at 0.33 s
                # and exits at 3.54 s. It wrote why before the pipe closed,
                # so that line is the reason, only without the exit status.
                line = self._daemon_last_line
                return f"daemon is exiting: {line}" if line else str(exc)
        if thread is not None:
            thread.join(timeout=1.0)
        line = self._daemon_last_line
        return (f"daemon exited ({proc.returncode}): {line}" if line
                else f"daemon exited ({proc.returncode}): {exc}")

    def _start_locked(self, score_threshold, sensitivity, cpus,
                      warm_image=None):
        """Spawn and validate the daemon while the caller holds _lock."""
        # Not preflight(): a missing file here must reach ensure_started's
        # handler, which falls back and keeps the failed accelerator's name
        # in the error if the CPU fallback fails too.
        self._preflight_files()
        self._daemon_last_line = None
        self._sent_context = 0
        # The daemon applies scheduling before runtime/thread-pool startup.
        # An empty CPU list leaves affinity unchanged.
        # "0 0": the daemon takes the canvas from its model. An NPU daemon
        # built when the canvas was fixed refuses it and exits.
        argv = [
            self._daemon_path,
            self._model_path,
            "0",
            "0",
            str(score_threshold),
            str(sensitivity),
            ",".join(str(cpu) for cpu in sorted(cpus)) if cpus else "",
            str(self.nice or 0),
        ]
        started = time.monotonic()
        env, offer = self._daemon_env(), self._offer_channel()
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                # Do not inherit OctoPrint camera or notification sockets.
                # This is descriptor hygiene, not a network sandbox.
                close_fds=True,
                bufsize=0,
                env=env if offer is None else offer.environ(env),
                pass_fds=() if offer is None else offer.pass_fds,
            )
        except OSError as exc:
            raise BackendUnavailable(
                f"cannot start {self._daemon_path}: {exc}") from exc
        finally:
            if offer is not None:
                offer.sent()
        # stop() may have retired this backend during the start, and its
        # lock-free kill() may have looked for the process before it
        # existed: the caller's handler stops this one.
        self._raise_if_retired()
        # Non-blocking protocol fds make select-based deadlines effective;
        # stderr remains blocking for its dedicated readline drain.
        os.set_blocking(self._proc.stdin.fileno(), False)
        os.set_blocking(self._proc.stdout.fileno(), False)

        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, args=(self._proc,)
        )
        self._stderr_thread.daemon = True
        self._stderr_thread.start()

        self._live_score_threshold = score_threshold
        self._live_sensitivity = sensitivity
        self._live_cpus = cpus

        # PING follows model load; the handshake also executes a warm-up.
        # A daemon that refuses its model exits before answering; its stderr
        # line ("model ... takes WxH, ...", "set_input failed") is the reason,
        # not "daemon closed the pipe".
        try:
            pong = self._call_locked(_CMD_PING, timeout=self.start_timeout)
        except OSError as exc:
            raise BackendUnavailable(self._exit_reason(exc)) from exc
        if pong != b"pong":
            raise BackendUnavailable("daemon did not answer ping")
        info, warm_ms, warm_boxes, warm_source = self._handshake_locked(
            warm_image)
        if offer is not None:
            self._channel_offer = None
            self.sampling_channel = offer.accept(self._native, self._logger)
        self._check_native()
        # INFO reports effective scheduling, not merely requested values.
        self._logger.info(
            "nozcam_daemon ready in %.0f ms (%s, cpus=%s, nice=%s, "
            "model load=%s)",
            (time.monotonic() - started) * 1000.0,
            self.describe(),
            info.get("cpus") or "all", info.get("nice"),
            info.get("model_load") or "not reported",
        )
        self._check_scheduling(info, cpus)
        self._check_model_load(info)
        # Prefer the model path the daemon says it opened.
        self._logger.info(
            "backend handshake ok: %s; %s self-check passed: warm-up on the "
            "%s, %.0f ms (%d detections)",
            model_identity(info.get("model") or self._model_path),
            backend_label(self._kind), warm_source, warm_ms, warm_boxes,
        )

    def _check_model_load(self, info):
        """Warn when the CPU daemon did not load the model as asked."""
        if not self._model_load or MODEL_LOAD_ENV in os.environ:
            return
        got = info.get("model_load")
        if got is None:
            self._logger.info(
                "Daemon does not report how it loaded the model; an older "
                "daemon ignores %s and reads the whole file into memory.",
                MODEL_LOAD_ENV)
        elif got != self._model_load:
            self._logger.warning(
                "Asked the daemon to load the model with %s, it reports %s.",
                self._model_load, got)

    def _check_scheduling(self, info, cpus):
        """Warn when reported scheduling differs from requested policy."""
        if "cpus" not in info:
            self._logger.warning(
                "Daemon does not report its CPU mask; affinity and niceness "
                "may not have been applied."
            )
            return
        if cpus:
            want = sorted(str(cpu) for cpu in cpus)
            got = sorted(part for part in (info.get("cpus") or "").split(",")
                         if part)
            if want != got:
                # The daemon keeps the CPUs that are left of its list (one
                # went offline, a cpuset changed), or its old set when none
                # is: correct, but not what the CPU setting promises, so the
                # status says so.
                self.affinity_problem = "runs on CPUs %s instead of %s" % (
                    info.get("cpus") or "(unknown)",
                    ",".join(str(cpu) for cpu in sorted(cpus)))
                self._logger.warning(
                    "Asked the daemon for CPUs %s, it reports %s.",
                    ",".join(want), info.get("cpus") or "(none)"
                )
        scoring = self._scoring_problem()
        if scoring:
            self.scoring_off_plan = True
            self.affinity_problem = "; ".join(filter(None, (
                self.affinity_problem, scoring)))
            self._logger.warning("Sharpness filter: %s", scoring)
        if info.get("nice") != (self.nice or 0):
            self._logger.warning(
                "Asked the daemon for niceness %d, it reports %r.",
                self.nice or 0, info.get("nice")
            )

    def _scoring_problem(self):
        """Why frames are not scored on score_cpus, or None: by the daemon,
        when it has a channel, and by the frame sampler otherwise."""
        planned = tuple(sorted(self.score_cpus))
        if not planned or not hasattr(os, "sched_getaffinity"):
            return None
        planned_text = ",".join(str(cpu) for cpu in planned)
        if self.sampling_channel is not None:
            if self._native.score_cpus == planned:
                return None
            return "sharpness filter runs on CPUs %s instead of %s" % (
                ",".join(str(cpu) for cpu in self._native.score_cpus)
                or "(unknown)", planned_text)
        if set(planned) <= set(os.sched_getaffinity(os.getpid())):
            return None
        return ("sharpness filter cannot use CPU %s: it is not available"
                % planned_text)

    def _offer_channel(self):
        """A sampling channel for the daemon about to start; None after the
        native way was given up, or out of descriptors."""
        if self._native_refused is not None:
            return None
        try:
            from . import native_sampler
        except ImportError:
            return None  # loaded by file path, outside the package
        self._channel_offer = native_sampler.ChannelOffer.make(self.score_cpus)
        return self._channel_offer

    def _close_channel(self, graceful, proc=None, exited=False):
        """End the sampling channel of the daemon `proc`. Whoever uses it
        goes on in Python; bounded when graceful, else without waiting.
        `exited`: the process ended by itself."""
        offer, self._channel_offer = self._channel_offer, None
        if offer is not None:
            offer.drop()
        channel, self.sampling_channel = self.sampling_channel, None
        if channel is None:
            return
        if channel.broken:
            # NativeFrameBuffer has told it.
            self._native_refused = channel.failure[1]
        elif (proc is not None and channel.cut_off
              and (exited or channel.failure is not None)):
            self._note_native_exit(proc)
        if graceful:
            channel.finish()
        else:
            channel.close("the daemon was stopped")

    def _note_native_exit(self, proc):
        """The daemon `proc` went away on a camera picture, in either request.

        Once can be anything, a kill for one, and the next daemon is asked
        again. The second time within NATIVE_EXIT_SPAN the pictures are taken
        for the reason: each restart costs a model load, and the print is not
        watched meanwhile.
        """
        now = self._native_clock()
        if any(pid == proc.pid for _at, pid in self._native_exits):
            return              # it was decoding one picture, scoring another
        self._native_exits = tuple(
            (at, pid) for at, pid in self._native_exits
            if now - at < NATIVE_EXIT_SPAN) + ((now, proc.pid),)
        if len(self._native_exits) > 1:
            self._give_up_native("the daemon exited twice on camera pictures")

    def _give_up_native(self, reason):
        """No JPEG and no channel for this backend's daemons from now on."""
        if self._native_refused is not None or self._retired:
            return
        self._native_refused = reason
        self._logger.warning(
            "Camera pictures are decoded and filtered by sharpness in Python "
            "from now on: %s.", reason)

    def _stop_locked(self, graceful=True):
        """Tear down the daemon while the caller holds _lock.

        Ungraceful shutdown skips protocol I/O that a wedged daemon may never
        consume.
        """
        proc, self._proc = self._proc, None
        exited = proc is not None and proc.poll() is not None
        self._close_channel(graceful and proc is not None and not exited,
                            proc, exited)
        self._native = self._native_missing = None
        self.affinity_problem = None
        self.scoring_off_plan = False
        self._live_score_threshold = None
        self._live_sensitivity = None
        self._live_cpus = None
        if proc is None:
            return
        if graceful and proc.poll() is None:
            try:
                self._write_fd(
                    proc.stdin.fileno(),
                    struct.pack("<II", _CMD_SHUTDOWN, 0),
                    time.monotonic() + 1.0,
                )
            except (OSError, ValueError):
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
        # Teardown is best-effort after clearing the only process reference.
        try:
            if proc.poll() is None:
                if graceful:
                    try:
                        proc.wait(timeout=5)
                        return
                    except subprocess.TimeoutExpired:
                        pass
                proc.kill()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._logger.error("nozcam_daemon would not die after SIGKILL")
        except Exception as exc:
            self._logger.error("Error while stopping nozcam_daemon: %s", exc)

    def stop(self, graceful=True, timeout=None):
        """Retire the backend: its owner's final teardown.

        Marks it retired first, so nothing can start another daemon from
        it (ensure_started() and infer() raise BackendRetired), then waits
        up to ``timeout`` seconds (default RETIRE_WAIT) for borrowers (see
        borrow()) and stops the daemon. A borrower still busy after that
        loses its daemon through kill(), which does not wait for the
        request lock, and gets BackendRetired.
        """
        wait = RETIRE_WAIT if timeout is None else timeout
        deadline = time.monotonic() + wait
        with self._borrow_cond:
            self._retired = True
            while self._borrowers:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._borrow_cond.wait(remaining)
            busy = self._borrowers
        if busy:
            self._logger.warning(
                "Stopping the inference daemon after %.1f s although %d "
                "borrower(s) still use it.", wait, busy)
            self.kill()
            return
        with self._lock:
            self._stop_locked(graceful)

    def _halt(self, graceful=True):
        """Stop the daemon after a failure; the next call may restart it."""
        with self._lock:
            self._stop_locked(graceful)

    def kill(self):
        """Retire and kill without the request lock (plugin shutdown).

        Bounded: closing the pipes wakes a concurrent inference, whose
        error path treats the process as dead and, the backend being
        retired, starts no other.
        """
        with self._borrow_cond:
            self._retired = True
        proc = self._proc
        self._proc = None
        self._close_channel(False)
        if proc is None:
            return
        try:
            proc.kill()
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        try:
            # Reap the already-signalled process.
            proc.wait(timeout=2)
        except Exception:
            pass

    def _wait_fd(self, fd, deadline, for_write):
        """Wait for fd readiness against one absolute deadline."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BackendTimeout("deadline already passed")
        if hasattr(select, "poll"):
            # poll, not select: OctoPrint may have more than 1024 descriptors.
            poller = select.poll()
            poller.register(fd, select.POLLOUT if for_write else select.POLLIN)
            ready = poller.poll(math.ceil(remaining * 1000))
        elif for_write:
            _, ready, _ = select.select([], [fd], [], remaining)
        else:
            ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise BackendTimeout(
                "daemon did not respond within %.0fs" % (
                    deadline - self._call_started)
            )

    def _write_fd(self, fd, data, deadline):
        """Write all bytes to an explicit fd against an absolute deadline."""
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            self._wait_fd(fd, deadline, for_write=True)
            try:
                sent += os.write(fd, view[sent:])
            except BlockingIOError:
                continue
            except OSError as exc:
                raise DaemonGone(f"write to daemon failed: {exc}") from exc

    def _running_proc(self):
        """The daemon process, or DaemonGone once kill() has taken it."""
        proc = self._proc
        if proc is None:
            raise DaemonGone("daemon is not running")
        return proc

    def _write_exact(self, data, deadline):
        """Write every byte, honoring short writes and the deadline."""
        self._write_fd(self._running_proc().stdin.fileno(), data, deadline)

    def _read_exact(self, count, deadline):
        """Read exactly count bytes, or raise before the deadline."""
        fd = self._running_proc().stdout.fileno()
        chunks = []
        remaining = count
        while remaining > 0:
            self._wait_fd(fd, deadline, for_write=False)
            try:
                chunk = os.read(fd, remaining)
            except BlockingIOError:
                continue
            except OSError as exc:
                raise DaemonGone(f"read from daemon failed: {exc}") from exc
            if not chunk:
                raise DaemonGone("daemon closed the pipe (crashed?)")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _next_req_id(self):
        """The id of the next inference request, whatever its command."""
        self._req_id = self._req_id % native_wire.U32_MAX + 1
        self._last_req_id = self._req_id
        return self._req_id

    def _call_locked(self, cmd, payload=b"", timeout=None, rect=None):
        """Exchange one framed message while the caller holds _lock.

        Header, payload, and response share one absolute deadline. Every
        inference request gets its ID here: INFER's canvas is prefixed with
        it and the per-frame content rect, and INFER_JPEG takes a
        native_wire.InferJpegRequest whose req_id is filled in.
        """
        if cmd == _CMD_INFER_JPEG:
            payload = native_wire.pack_infer_jpeg(
                *payload._replace(req_id=self._next_req_id()))
        elif cmd == _CMD_INFER:
            # Exclude letterbox bars from severity's area denominator. The
            # per-frame rect also makes payload length a protocol version gate.
            if rect is None:
                rect = (0, 0, self._proc_w, self._proc_h)
            payload = (struct.pack("<I4i", self._next_req_id(), *rect)
                       + payload)
        self._call_started = time.monotonic()
        deadline = self._call_started + (
            self.infer_timeout if timeout is None else timeout)
        self._write_exact(struct.pack("<II", cmd, len(payload)), deadline)
        if payload:
            self._write_exact(payload, deadline)
        status, length = struct.unpack("<II", self._read_exact(8, deadline))
        if length > MAX_RESPONSE:
            # A desynchronised length has no safe drain/resync point.
            raise OSError(
                f"daemon announced a {length} byte response "
                f"(max {MAX_RESPONSE}); stream is desynchronised"
            )
        body = self._read_exact(length, deadline) if length else b""
        if status != 0:
            raise DaemonError(status, body)
        return body

    def _infer_locked(self, payload, timeout=None, rect=None):
        """Infer and validate while the caller holds the request lock."""
        body = self._call_locked(_CMD_INFER, payload, timeout=timeout,
                                 rect=rect)
        expect_id = self._last_req_id
        try:
            result = json.loads(body)
        except ValueError as exc:
            raise BackendMismatch(
                f"daemon's reply is not JSON ({exc}): {body[:120]!r}") from exc
        self._validate_result(result, expect_id, rect)
        return result

    def _validate_result(self, result, expect_id=None, rect=None):
        """Validate an INFER reply against the whole result contract.

        Runs on the warm-up self-check and on every detection reply (see
        src/PROTOCOL.md): the request ID; scores, boxes and labels as lists
        of one length; finite scores in [0, 1]; labels in RESULT_LABELS;
        boxes of four finite numbers, ordered, inside the current canvas
        (_box_limits); severity and percentage_area finite in [0, 1]; and
        total_area an integer pixel count of the canvas that is zero
        exactly when percentage_area is. Anything else is BackendMismatch.

        The three area fields must also agree with each other and with the
        boxes (_check_area), because detection decides on percentage_area
        alone: a reply with no boxes and an area of 0.8 would otherwise be
        an alarming frame. ``rect`` is the content rectangle the request
        carried (None: the whole canvas, as _call_locked sends).
        """
        if not isinstance(result, dict):
            raise BackendMismatch(
                f"result is not a JSON object: {type(result).__name__}")
        req_id = result.get("req_id")
        # type() and not isinstance(): JSON true and 1.0 are not request 1.
        if expect_id is not None and not (type(req_id) is int
                                          and req_id == expect_id):
            # The protocol has no resynchronisation point; restart is required.
            raise BackendMismatch(
                f"reply carries req_id {result.get('req_id')!r}, sent "
                f"{expect_id}; the byte stream is desynchronised or the "
                "daemon predates the request id"
            )
        for key in ("scores", "boxes", "labels", "severity",
                    "percentage_area", "total_area"):
            if key not in result:
                raise BackendMismatch(f"result is missing '{key}'")
        scores, boxes, labels = (result["scores"], result["boxes"],
                                 result["labels"])
        if not (isinstance(scores, list) and isinstance(boxes, list)
                and isinstance(labels, list)):
            raise BackendMismatch("scores/boxes/labels are not all lists")
        if not len(scores) == len(boxes) == len(labels):
            raise BackendMismatch(
                f"scores/boxes/labels lengths disagree: "
                f"{len(scores)}/{len(boxes)}/{len(labels)}"
            )
        if len(scores) > _MAX_RESULT_BOXES:
            raise BackendMismatch(
                f"{len(scores)} detections; the postprocess keeps at most "
                f"{_MAX_RESULT_BOXES}")
        for value in scores:
            if not _is_number(value) or not 0.0 <= value <= 1.0:
                raise BackendMismatch(f"a score is {value!r}, not in [0, 1]")
        for value in labels:
            if not (isinstance(value, int) and not isinstance(value, bool)
                    and value in RESULT_LABELS):
                raise BackendMismatch(
                    f"a label is {value!r}, expected one of "
                    f"{sorted(RESULT_LABELS)}")
        max_x, max_y = self._box_limits()
        for box in boxes:
            if (not isinstance(box, list) or len(box) != 4
                    or not all(_is_number(value) for value in box)):
                raise BackendMismatch(f"a box is not four numbers: {box!r}")
            x1, y1, x2, y2 = box
            if not (0.0 <= x1 <= max_x and 0.0 <= x2 <= max_x
                    and 0.0 <= y1 <= max_y and 0.0 <= y2 <= max_y):
                raise BackendMismatch(
                    f"a box {box!r} is outside the {self._proc_w}x"
                    f"{self._proc_h} canvas")
            if x2 < x1 - _BOX_EDGE_SLACK or y2 < y1 - _BOX_EDGE_SLACK:
                raise BackendMismatch(f"a box {box!r} ends before it starts")
        severity = result["severity"]
        if not _is_number(severity) or not 0.0 <= severity <= 1.0:
            raise BackendMismatch(f"severity out of range: {severity!r}")
        area = result["percentage_area"]
        if not _is_number(area) or not 0.0 <= area <= 1.0:
            raise BackendMismatch(
                f"percentage_area is {area!r}, not a fraction in [0, 1]")
        total = result["total_area"]
        if not (isinstance(total, int) and not isinstance(total, bool)
                and 0 <= total <= self._proc_w * self._proc_h):
            raise BackendMismatch(
                f"total_area is {total!r}, not a pixel count of the "
                f"{self._proc_w}x{self._proc_h} canvas")
        if (total == 0) != (area == 0.0):
            raise BackendMismatch(
                f"total_area {total} and percentage_area {area!r} disagree")
        self._check_area(scores, boxes, severity, area, total, rect)
        return len(scores)

    def _check_area(self, scores, boxes, severity, area, total, rect):
        """Check that the area fields follow from the boxes, as computed.

        The postprocess (src/common/nozcam_postprocess.cpp) counts the
        severity-bitmap pixels of the boxes scoring above the score
        threshold, clamped to the content rectangle (total_area), divides by
        the rectangle's size (percentage_area), and scales by the
        sensitivity (severity). So:

        * percentage_area is total_area / content pixels, to half a pixel;
        * total_area lies between the bitmap of the boxes certainly above
          the threshold, shrunk by a pixel, and that of the boxes possibly
          above it, grown by a pixel. No boxes means no area. The threshold
          is the one the daemon was started with; before a start (None)
          every box may count and none must;
        * severity is _severity_of(percentage_area, sensitivity), when the
          daemon's sensitivity is known.

        Real replies hold to all three exactly; the margins only keep the
        check independent of a coordinate's or a score's last bit.
        """
        if rect is None:
            rect = (0, 0, self._proc_w, self._proc_h)
        pixels = rect[2] * rect[3]
        if abs(area * pixels - total) > 0.5:
            raise BackendMismatch(
                f"percentage_area {area!r} is not total_area {total} of the "
                f"{rect[2]}x{rect[3]} content rectangle "
                f"({total / pixels!r})")
        threshold = self._live_score_threshold
        if threshold is None:
            maybe, surely = list(boxes), []
        else:
            cut = _float32(threshold)
            maybe = [box for score, box in zip(scores, boxes)
                     if score > cut - _SCORE_MARGIN]
            surely = [box for score, box in zip(scores, boxes)
                      if score > cut + _SCORE_MARGIN]
        most = _union_pixels(maybe, rect, 1)
        least = _union_pixels(surely, rect, -1)
        if not least <= total <= most:
            raise BackendMismatch(
                f"total_area {total} does not match the "
                f"{len(maybe)} box(es) above the score threshold "
                f"{threshold!r}: they cover {least} to {most} pixels of "
                f"the content rectangle {list(rect)}")
        sensitivity = self._live_sensitivity
        if sensitivity is not None:
            expected = _severity_of(area, sensitivity)
            if abs(severity - expected) > _SEVERITY_TOLERANCE:
                raise BackendMismatch(
                    f"severity {severity!r} does not follow from "
                    f"percentage_area {area!r} at sensitivity "
                    f"{sensitivity!r} (expected {expected!r})")

    def _box_limits(self):
        """Largest x and y a box may hold on the current canvas.

        The postprocess clamps x to proc_w - 1 and y to the head grid's
        height minus one, which exceeds proc_h when proc_h is not a
        multiple of the coarsest stride (_HEAD_GRID).
        """
        grid_h = -(-self._proc_h // _HEAD_GRID) * _HEAD_GRID
        return float(self._proc_w), float(max(grid_h, self._proc_h))

    def _handshake_locked(self, warm_image=None):
        """Validate INFO and run the warm-up self-check under _lock.

        INFO verifies the fixed tensor contract. The warm-up proves execution
        and pays first-run allocation; it runs on ``warm_image`` (the current
        camera frame, letterboxed like every frame) or, without one, on a
        synthetic test image. Returns (info, warm-up ms, detections, what
        the warm-up ran on).
        """
        raw = self._call_locked(_CMD_INFO,
                                timeout=min(10.0, self.start_timeout))
        try:
            info = json.loads(raw)
        except ValueError as exc:
            raise BackendMismatch(
                f"daemon's INFO reply is not JSON ({exc}): {raw[:120]!r}") from exc
        proc_w, proc_h = info.get("proc_w"), info.get("proc_h")
        problems = []
        # The daemon read the canvas from the model; adopt it if sane.
        if not all(isinstance(v, int) and not isinstance(v, bool)
                   and _MIN_PROC_SIDE <= v <= _MAX_PROC_SIDE
                   for v in (proc_w, proc_h)):
            problems.append(
                f"daemon reports a {proc_w!r}x{proc_h!r} canvas")
            proc_w, proc_h = PROC_WIDTH, PROC_HEIGHT
        # in_bytes describes image bytes, excluding request ID and rect.
        expect_bytes = proc_w * proc_h * 3
        if info.get("in_bytes") != expect_bytes:
            problems.append(
                f"daemon expects {info.get('in_bytes')} input bytes, "
                f"this code sends {expect_bytes}"
            )
        if info.get("n_outputs") != EXPECTED_OUTPUTS:
            problems.append(
                "output count {} does not match what the postprocess "
                "needs".format(info.get("n_outputs"))
            )
        if problems:
            raise BackendMismatch("; ".join(problems))
        if (proc_w, proc_h) != (self._proc_w, self._proc_h):
            self._logger.info("model canvas %dx%d", proc_w, proc_h)
        self._proc_w, self._proc_h = proc_w, proc_h
        self._native, self._native_missing = self._negotiate_native(raw, info)

        probe, rect, source = self._warm_up_input(warm_image, proc_w, proc_h)
        started = time.monotonic()
        try:
            result = self._infer_locked(probe, timeout=self.start_timeout,
                                        rect=rect)
        except (OSError, ValueError, struct.error, BackendMismatch) as exc:
            # The self-check: the warm-up must complete with a valid result.
            # A daemon error, crash, timeout or malformed reply fails this
            # backend's start (auto mode then falls back to the CPU; a CPU
            # that fails has nothing left: AiCannotStart).
            # Only a daemon that went away has last words worth waiting
            # for; an error reply or a bad result comes from a live one.
            reason = (self._exit_reason(exc) if isinstance(exc, DaemonGone)
                      else str(exc))
            raise BackendUnavailable(
                f"{backend_label(self._kind)} self-check failed (warm-up on "
                f"the {source}): {reason}") from exc
        warm_ms = (time.monotonic() - started) * 1000.0
        return info, warm_ms, len(result["scores"]), source

    @staticmethod
    def _negotiate_native(raw, info):
        """What this INFO reply announces: (NativeVision, None), or (None,
        why it has no native way).

        Asked at every start and valid for that process only. Whatever is
        wrong with the object, the daemon still serves the legacy commands:
        it never fails the start.
        """
        if "native_vision" not in info:
            return None, "the installed AI runtime is older than the plugin"
        try:
            native, problem = native_wire.parse_native_vision(
                native_wire.loads_strict(raw))
        except (ValueError, RecursionError) as exc:
            native, problem = None, str(exc)
        if native is None:
            problem = ("the installed AI runtime does not match the plugin "
                       "(%s)" % problem)
        return native, problem

    def _check_native(self):
        """After a start: log, once per reason, that this daemon leaves the
        camera's pictures to Python."""
        if self._native is not None and (
                self.sampling_channel is None or not self._native.jpeg_infer):
            self._native_missing = "the daemon opened no sampling channel"
        if (self._native_missing is None or self._native_refused is not None
                or self._native_missing in self._native_told):
            return
        self._native_told.add(self._native_missing)
        self._logger.warning(
            "Camera pictures are decoded and filtered by sharpness in Python: "
            "%s.", self._native_missing)

    def _warm_up_input(self, warm_image, proc_w, proc_h):
        """Return (canvas bytes, content rect or None, name) for the warm-up.

        The camera frame goes through the same letterbox as detection
        (_fit_canvas). Without one, or if it cannot be fitted, a
        deterministic ramp, which exercises output decoding better than
        zeros. A callable (JpegContext.legacy) is asked for the frame only
        here, so a picture is not decoded for a daemon that already runs.
        """
        if warm_image is not None:
            try:
                if callable(warm_image):
                    warm_image = warm_image()
                    if warm_image is None:
                        raise ValueError("it cannot be decoded")
                canvas, rect, _turned = self._fit_canvas(
                    warm_image, proc_w, proc_h)
                return canvas.tobytes(), rect, "camera frame"
            except Exception as exc:  # the frame's fault, not the backend's
                self._logger.warning(
                    "Cannot use the camera frame for the warm-up (%s); "
                    "using the test image.", exc)
        size = proc_w * proc_h * 3
        probe = (bytes(range(256)) * (size // 256 + 1))[:size]
        return probe, None, "test image"

    def info(self):
        """Return daemon diagnostics, representing failures as data."""
        with self._lock:
            if not self.is_alive():
                return {}
            try:
                return json.loads(self._call_locked(
                    _CMD_INFO, timeout=min(10.0, self.start_timeout)))
            except (OSError, ValueError, struct.error) as exc:
                return {"error": str(exc)}

    @property
    def canvas(self):
        """(width, height) of the canvas the last daemon start reported.

        640x384 until a daemon has answered INFO; it follows every restart,
        including a fallback to another model.
        """
        return (self._proc_w, self._proc_h)

    @staticmethod
    def _fit(image):
        """Letterbox to the default 640x384 canvas; see _fit_canvas."""
        return NozcamBackend._fit_canvas(image, PROC_WIDTH, PROC_HEIGHT)

    @staticmethod
    def _fit_canvas(image, proc_w, proc_h):
        """Return a letterboxed model canvas, content rect, and turn flag.

        ``proc_w`` x ``proc_h`` is the model canvas (the daemon's INFO).

        Portrait input is turned clockwise after OctoPrint's transforms. The
        content rect excludes padding from the daemon's severity denominator.
        The input is only read: transpose, resize and paste all produce new
        images, so an RGB input needs no defensive full-frame copy.
        """
        if image.mode != "RGB":
            image = image.convert("RGB")
        turned = image.height > image.width
        if turned:
            # Pillow names clockwise 90 degrees as counter-clockwise 270.
            image = image.transpose(Image.ROTATE_270)
        scale = min(proc_w / float(image.width),
                    proc_h / float(image.height))
        fit_w = max(1, int(round(image.width * scale)))
        fit_h = max(1, int(round(image.height * scale)))
        pad_x = (proc_w - fit_w) // 2
        pad_y = (proc_h - fit_h) // 2
        # Match the black used for masked regions.
        canvas = Image.new("RGB", (proc_w, proc_h), (0, 0, 0))
        canvas.paste(image.resize((fit_w, fit_h)), (pad_x, pad_y))
        return canvas, (pad_x, pad_y, fit_w, fit_h), turned

    @staticmethod
    def _unfit(box, rect, turned, width, height):
        """Map one canvas box back to the post-OctoPrint input image.

        Only this backend's portrait turn is undone; upstream transforms stay.
        """
        pad_x, pad_y, fit_w, fit_h = rect
        # The turn swapped the axes, so the frame _fit scaled is h x w.
        src_w, src_h = (height, width) if turned else (width, height)
        # Integer-rounded fit dimensions require independent axis scales.
        x1 = (box[0] - pad_x) * src_w / float(fit_w)
        y1 = (box[1] - pad_y) * src_h / float(fit_h)
        x2 = (box[2] - pad_x) * src_w / float(fit_w)
        y2 = (box[3] - pad_y) * src_h / float(fit_h)
        # Boxes may overlap padding, so clamp them to the source image.
        x1 = min(max(x1, 0.0), src_w)
        x2 = min(max(x2, 0.0), src_w)
        y1 = min(max(y1, 0.0), src_h)
        y2 = min(max(y2, 0.0), src_h)
        if turned:
            # Invert the clockwise mapping: (x, y) -> (src_w - y, x).
            x1, y1, x2, y2 = y1, src_w - x2, y2, src_w - x1
        # Rotation can swap endpoint order; consumers require ordered boxes.
        return [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]

    def _call_failed(self, exc):
        """A detection call failed: count it and stop the daemon, which the
        next call may restart after the backoff. Not under _lock."""
        # The owner stopped the daemon under this borrower: not a backend
        # failure, and nothing may restart it.
        self._raise_if_retired(exc)
        if isinstance(exc, DaemonGone):
            # The user reads this one. "daemon closed the pipe" hides the
            # daemon's last words, which say why.
            exc.args = (self._exit_reason(exc),)
        self._op_error = exc
        # _halt() must run outside _lock because it acquires that lock.
        delay = self._note_failure(operational=True)
        if self.cpu_next:
            # Nothing to wait for: the next start is another backend's.
            delay = self._retry_after = 0.0
        self._logger.error(
            "Backend call failed (%d in a row), next attempt in "
            "%.0fs: %s", self._op_fail_count, delay, exc
        )
        self._halt(graceful=False)

    def infer(self, image, score_threshold, sensitivity, cpus=None):
        """Run one frame and map detections back to input-image coordinates."""
        # A start (first frame, new parameters, after a failure) runs its
        # warm-up self-check on this very frame.
        self.ensure_started(score_threshold, sensitivity, cpus,
                            warm_image=image)
        image_width, image_height = image.size

        # RGB Pillow bytes are contiguous HWC uint8; C++ transposes them.
        # The fit runs outside _lock so the resize does not hold up other
        # callers; the canvas it used is checked again under the lock.
        canvas = (self._proc_w, self._proc_h)
        resized, rect, turned = self._fit_canvas(image, *canvas)

        started = time.monotonic()
        try:
            # Invalid replies require the same restart path as pipe failures.
            with self._lock:
                if (self._proc_w, self._proc_h) != canvas:
                    # Another caller restarted the daemon at a different
                    # canvas after the fit (for example the Vulkan daemon
                    # fell back to the 640x384 CPU model). Fit again: the
                    # payload, the content rect and the unfit below must
                    # all use the canvas of the daemon that runs it.
                    canvas = (self._proc_w, self._proc_h)
                    resized, rect, turned = self._fit_canvas(image, *canvas)
                result = self._infer_locked(resized.tobytes(), rect=rect)
        except (OSError, ValueError, struct.error, BackendMismatch) as exc:
            self._call_failed(exc)
            raise
        self._note_success()
        elapsed_time = time.monotonic() - started

        scaled_boxes = [
            self._unfit(box, rect, turned, image_width, image_height)
            for box in result["boxes"]
        ]
        return (
            result["scores"],
            scaled_boxes,
            result["labels"],
            result["severity"],
            result["percentage_area"],
            elapsed_time,
        )

    @property
    def jpeg_input(self):
        """True while infer_jpeg() hands pictures to the running daemon
        undecoded; False when it decodes them in Python."""
        native = self._native
        return (native is not None and native.jpeg_infer
                and self._native_refused is None)

    @property
    def native_problem(self):
        """Why camera pictures are decoded and filtered by sharpness in
        Python, for the status; None while the daemon does it, and while none
        runs."""
        failure = getattr(self.sampling_channel, "failure", None)
        return (self._native_refused or self._native_missing
                or (failure and failure[1]))    # its daemon goes on without it

    def count_decoded_in_python(self):
        """Count a frame that Pillow decoded before infer(): detection's
        frames once the JPEG input is off (native_status)."""
        self._native_counts["decoded_in_python"] += 1

    def native_status(self):
        """The JPEG input as a diagnostic: {"jpeg", "problem", "counts"}.
        counts has one entry per outcome seen: "judged",
        "decoded_in_python", the FrameNotJudged reasons, and the failures
        "protocol", "backend", "memory", "timeout" and "exit"."""
        return {"jpeg": self.jpeg_input, "problem": self.native_problem,
                "counts": dict(self._native_counts)}

    def _jpeg_request(self, picture, context):
        """The InferJpegRequest of a picture (req_id still 0), or None when
        it is one for the Pillow path: a decoded picture, or a JPEG of a
        kind or size the wire does not carry."""
        data = picture.data
        if not isinstance(data, bytes):
            return None
        size = cropdec.jpeg_size(data)
        if (size is None or max(size) > native_wire.MAX_SOURCE_SIDE
                or len(data) > native_wire.MAX_JPEG_BYTES):
            return None
        info = picture.info
        flags = ((native_wire.FLAG_FLIP_H if info.flip_h else 0)
                 | (native_wire.FLAG_FLIP_V if info.flip_v else 0)
                 | (native_wire.FLAG_ROTATE90 if info.rotate90 else 0)
                 | (native_wire.FLAG_MASK if context.mask else 0))
        return native_wire.InferJpegRequest(
            0, context.context_id, context.frame_id, size[0], size[1],
            flags, context.mask, data)

    def _infer_jpeg_locked(self, request):
        """(result, boxes in display pixels) of command 5, under _lock.

        Raises FrameNotJudged for a picture or context the daemon refused,
        and what _infer_locked raises for everything that ends the session.
        """
        canvas = (self._proc_w, self._proc_h)
        self._sent_context = max(self._sent_context, request.context_id)
        try:
            body = self._call_locked(_CMD_INFER_JPEG, request)
        except DaemonError as exc:
            request = request._replace(req_id=self._last_req_id)
            try:
                reason, detail = native_wire.parse_infer_error(
                    exc.status, exc.body, request)
            except ValueError as bad:
                raise BackendMismatch(
                    f"daemon's error reply to a JPEG breaks the protocol "
                    f"({bad}): {exc}") from exc
            exc.reason = reason
            if exc.status == native_wire.STATUS_STALE:
                raise StaleContext(reason, detail) from exc
            if exc.status == native_wire.STATUS_INPUT:
                raise FrameRefused(reason, detail) from exc
            raise
        request = request._replace(req_id=self._last_req_id)
        try:
            result = native_wire.loads_strict(body)
            reply = native_wire.check_infer_reply(
                result, request, *canvas, self._native.source_boxes)
        except ValueError as exc:
            raise BackendMismatch(
                f"daemon's reply to a JPEG breaks the protocol ({exc}): "
                f"{body[:120]!r}") from exc
        self._validate_result(result, request.req_id, reply.rect)
        boxes = [self._unfit(box, reply.rect, reply.turned, reply.display_w,
                             reply.display_h) for box in result["boxes"]]
        for mine, theirs in zip(boxes, reply.source_boxes or ()):
            if any(abs(a - b) > _SOURCE_BOX_TOLERANCE
                   for a, b in zip(mine, theirs)):
                raise BackendMismatch(
                    f"source box {theirs!r} is not the canvas box mapped "
                    f"back to the picture ({mine!r})")
        if reply.source_boxes is not None:
            boxes = [[float(v) for v in box] for box in reply.source_boxes]
        return result, boxes

    def _jpeg_failed(self, exc, proc):
        """Account for a command 5 that ended the session of `proc`.

        A backend error says nothing about the JPEG input: the model failed,
        as it would have on the same canvas from Python. A daemon that exited
        gets one more chance (_note_native_exit). After anything else this
        backend decodes in Python for the rest of its life, so a daemon whose
        JPEG input is broken costs one frame, not every frame.
        """
        if isinstance(exc, DaemonError):
            kind = (exc.reason if exc.status == native_wire.STATUS_FAILED
                    else "protocol")
        elif isinstance(exc, BackendTimeout):
            kind = "timeout"
        elif isinstance(exc, DaemonGone):
            kind = "exit"
        else:
            kind = "protocol"
        self._native_counts[kind] += 1
        if kind == "exit":
            self._note_native_exit(proc)
        elif kind != "backend":
            self._give_up_native(
                f"the daemon failed on one ({kind}: {_strip_ansi(str(exc))})")

    def infer_jpeg(self, picture, context, score_threshold, sensitivity,
                   cpus=None):
        """Run one camera picture; the daemon decodes and fits its JPEG.

        ``picture`` is the host.Picture as the camera produced it,
        ``context`` its JpegContext. Returns what infer() returns for the
        decoded, turned and masked frame, boxes in its pixels; the elapsed
        time covers the daemon's decode as well.

        The picture goes through infer() instead (context.legacy) when the
        daemon does not take JPEGs or leaves this one to Pillow (progressive,
        CMYK, ...). It raises FrameRefused for a damaged picture or one over
        the daemon's limits, StaleContext when a newer context has reached
        the daemon -- no result, no failure, and the frame is not sent again
        -- and otherwise what infer() raises. After a failed call the daemon
        restarts as for infer(), and may be sent no more pictures
        (_jpeg_failed).
        """
        self.ensure_started(score_threshold, sensitivity, cpus,
                            warm_image=context.legacy)
        request = (self._jpeg_request(picture, context)
                   if self.jpeg_input else None)
        started = time.monotonic()
        answer = proc = None
        if request is not None:
            try:
                with self._lock:
                    proc = self._proc
                    # Another caller may have restarted the daemon since:
                    # only what the process that gets the frame announced
                    # counts.
                    if (self.jpeg_input and len(request.jpeg)
                            <= self._native.max_jpeg_bytes):
                        answer = self._infer_jpeg_locked(request)
            except FrameNotJudged as exc:
                self._native_counts[exc.reason] += 1
                if exc.reason != native_wire.RETRY_LEGACY:
                    raise
            except (OSError, ValueError, struct.error,
                    BackendMismatch) as exc:
                self._raise_if_retired(exc)
                self._jpeg_failed(exc, proc)
                self._call_failed(exc)
                raise
        if answer is None:
            # Outside _lock: the decode is slow, and infer() takes the lock.
            image = context.legacy()
            if image is None:
                self._native_counts["undecodable"] += 1
                raise FrameRefused("undecodable",
                                   "Pillow cannot read the picture")
            self._native_counts["decoded_in_python"] += 1
            return self.infer(image, score_threshold, sensitivity, cpus)
        self._note_success()
        self._native_counts["judged"] += 1
        result, boxes = answer
        return (
            result["scores"],
            boxes,
            result["labels"],
            result["severity"],
            result["percentage_area"],
            time.monotonic() - started,
        )

    def measure_jpeg(self, picture, mask, legacy, score_threshold,
                     sensitivity, cpus=None):
        """infer_jpeg() for a picture of a measurement (the Speed Test), on
        a backend of its own or on the detector's.

        ``mask`` and ``legacy`` are those of a JpegContext. The picture is
        judged under the newest context this backend has sent to the
        running daemon, or the newest one of its sampling channel, so it
        retires none: a newer context would make every frame detection
        chose before it stale until its next one. A daemon that has been
        sent none gets a new context. When detection sends a newer one in
        between, the picture is stale; it is sent once more.
        """
        for attempt in (1, 2):
            channel = self.sampling_channel
            newest = max(self._sent_context,
                         getattr(channel, "sent_context", 0) or 0)
            context = JpegContext(newest or next_context_id(),
                                  next_frame_id(), mask, legacy)
            try:
                return self.infer_jpeg(picture, context, score_threshold,
                                       sensitivity, cpus)
            except StaleContext:
                if attempt == 2:
                    raise

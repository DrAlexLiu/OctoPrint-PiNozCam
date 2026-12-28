"""Native vision v1 wire format (src/PROTOCOL.md, "Native vision").

The one Python implementation of the frozen byte and JSON layouts shared with
the native daemon: command 5 (INFER_JPEG), the INFO native_vision object and
scheduling fields, and the sampling channel. The C++ twin is
src/common/nozcam_native_wire.h; the two must stay the same.

Pure: no IO, no threads, no clocks, stdlib only. Parsers check every length,
range and echo and raise WireError; they never guess.
"""
import json
import math
import re
import struct
from collections import namedtuple

VERSION = 1

# Main channel.
CMD_INFER_JPEG = 5

# Status values (main channel 0-3 unchanged; 4 only for command 5; 5 for it and
# the sampling channel).
STATUS_OK = 0
STATUS_UNKNOWN_COMMAND = 1
STATUS_MALFORMED = 2
STATUS_FAILED = 3
STATUS_INPUT = 4
STATUS_STALE = 5

# Command 5 flags, applied in this order.
FLAG_FLIP_H = 1
FLAG_FLIP_V = 2
FLAG_ROTATE90 = 4
FLAG_MASK = 8
INFER_FLAGS = FLAG_FLIP_H | FLAG_FLIP_V | FLAG_ROTATE90 | FLAG_MASK

MASK_GRID = 128
MASK_BYTES = MASK_GRID * MASK_GRID // 8
MAX_JPEG_BYTES = 16 * 1024 * 1024
MAX_SOURCE_SIDE = 8192
MAX_CPU_ID = 1023
MAX_ERROR_DETAIL = 512

U32_MAX = 0xFFFFFFFF
U64_MAX = 0xFFFFFFFFFFFFFFFF

HEADER = struct.Struct("<II")
INFER_JPEG_HEADER = struct.Struct("<IQQIIII")

# Error classes of a non-zero command 5 status.
INFER_ERROR_CLASSES = {
    STATUS_MALFORMED: ("length", "header"),
    STATUS_FAILED: ("backend", "memory"),
    STATUS_INPUT: ("unsupported", "corrupt", "geometry", "limit"),
    STATUS_STALE: ("stale_context",),
}
# The only class that allows a retry of the same frame on the legacy path.
RETRY_LEGACY = "unsupported"

AFFINITY_MODES = ("separate", "shared-single-core", "unavailable")

# Sampling channel.
SCMD_CONFIG = 1
SCMD_SCORE = 2
SCMD_RESET = 3
SCMD_STATS = 4
SCMD_CLOSE = 5
SAMPLER_COMMANDS = (SCMD_CONFIG, SCMD_SCORE, SCMD_RESET, SCMD_STATS,
                    SCMD_CLOSE)
SAMPLER_ERROR_STATUSES = (STATUS_UNKNOWN_COMMAND, STATUS_MALFORMED,
                          STATUS_FAILED, STATUS_STALE)
MAX_CPUS = MAX_CPU_ID + 1
MAX_SAMPLER_DETAIL = 1024
MAX_SAMPLER_REPLY = 65536
SCORE_FIXED = 44
MAX_SAMPLER_REQUEST = SCORE_FIXED + MAX_JPEG_BYTES
SAMPLER_TIMEOUT_S = 5.0

SCORE_VFIRST = 1

SCORE_OK = 0
SCORE_UNSUPPORTED = 1
SCORE_INVALID = 2

STATS_COUNTERS = ("scored", "score_unsupported", "score_invalid",
                  "stale_context", "score_ns_total")

_PREFIX = struct.Struct("<IQ")
_U32 = struct.Struct("<I")
_U64 = struct.Struct("<Q")
_SCORE_REQ = struct.Struct("<IIIIIIII")
_SCORE_REP = struct.Struct("<Id")

_CPU_LIST = re.compile(r"\A(?:0|[1-9][0-9]*)(?:,(?:0|[1-9][0-9]*))*\Z")


class WireError(ValueError):
    """A message breaks the contract.

    status is what a daemon answers (2 malformed, 1 unknown command) and
    error_class the command 5 class ("length", "header"); for a reply the
    host received, any WireError is a protocol failure.
    """

    def __init__(self, status, error_class, detail):
        super().__init__("%s: %s" % (error_class, detail))
        self.status = status
        self.error_class = error_class
        self.detail = detail


InferJpegRequest = namedtuple(
    "InferJpegRequest",
    "req_id context_id frame_id width height flags mask jpeg")
NativeVision = namedtuple(
    "NativeVision",
    "version jpeg_infer source_boxes selection_channel max_jpeg_bytes "
    "ai_cpus score_cpus affinity_mode")
Scheduling = namedtuple(
    "Scheduling",
    "cpus score_cpus affinity_mode ai_cpus_requested ai_cpus_effective "
    "score_cpus_requested score_cpus_effective")
InferJpegReply = namedtuple(
    "InferJpegReply", "rect turned display_w display_h source_boxes")

ConfigRequest = namedtuple("ConfigRequest", "seq context_id cpus")
ScoreRequest = namedtuple(
    "ScoreRequest", "seq context_id width height x y w h flags jpeg")
# RESET, STATS and CLOSE carry only the prefix.
PlainRequest = namedtuple("PlainRequest", "seq context_id")

ConfigReply = namedtuple(
    "ConfigReply", "seq context_id previous_context affinity_errno cpus")
ScoreReply = namedtuple("ScoreReply", "seq context_id result score")
ResetReply = namedtuple("ResetReply", "seq context_id previous_context")
StatsReply = namedtuple("StatsReply", "seq context_id counters cpus")
CloseReply = namedtuple("CloseReply", "seq context_id")
ErrorReply = namedtuple("ErrorReply", "seq context_id detail")


def _fail(status, error_class, detail):
    raise WireError(status, error_class, detail)


def _malformed(detail, error_class="header"):
    _fail(STATUS_MALFORMED, error_class, detail)


def _is_int(value):
    """A JSON integer: int but not bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _plus_zero(value):
    return value == 0.0 and math.copysign(1.0, value) > 0


def _check_id(value, what, limit=U64_MAX):
    if not (_is_int(value) and 0 < value <= limit):
        _malformed("%s %r is not in 1..%d" % (what, value, limit))


# --- framing ---------------------------------------------------------------

def pack_frame(code, payload):
    """The 8-byte header (command or status, length) and the payload."""
    return HEADER.pack(code, len(payload)) + payload


def split_frame(data):
    """(code, payload) of exactly one frame; anything else is malformed."""
    if len(data) < HEADER.size:
        _malformed("frame shorter than its header", "length")
    code, length = HEADER.unpack_from(data)
    if len(data) != HEADER.size + length:
        _malformed("frame holds %d payload bytes, header says %d"
                   % (len(data) - HEADER.size, length), "length")
    return code, data[HEADER.size:]


# --- CPU lists and plans ---------------------------------------------------

def parse_cpu_list(text):
    """Strict "0,1,2": ascending, distinct, ids <= MAX_CPU_ID. "" -> ()."""
    if not isinstance(text, str):
        _malformed("CPU list %r is not a string" % (text,))
    if text == "":
        return ()
    if not _CPU_LIST.match(text):
        _malformed("CPU list %r is not a comma list of ids" % text)
    ids = tuple(int(part) for part in text.split(","))
    _check_cpu_ids(ids, "CPU list")
    return ids


def _check_cpu_ids(ids, what):
    for index, cpu in enumerate(ids):
        if not (_is_int(cpu) and 0 <= cpu <= MAX_CPU_ID):
            _malformed("%s: CPU %r out of range" % (what, cpu))
        if index and cpu <= ids[index - 1]:
            _malformed("%s: %r is not strictly ascending" % (what, ids))


def format_cpu_list(ids):
    """The argv[6] / PZ_SCORE_CPUS / INFO form of a CPU set."""
    ids = tuple(sorted(ids))
    _check_cpu_ids(ids, "CPU list")
    return ",".join(str(cpu) for cpu in ids)


def affinity_mode_of(ai_requested, ai_effective, score_requested,
                     score_effective):
    """The INFO affinity_mode the daemon reports for these CPU sets."""
    ai_requested, ai_effective = set(ai_requested), set(ai_effective)
    score_requested, score_effective = (set(score_requested),
                                        set(score_effective))
    if not ai_requested or not score_requested:
        return "unavailable"
    if ai_effective != ai_requested or score_effective != score_requested:
        return "unavailable"
    if ai_effective.isdisjoint(score_effective):
        return "separate"
    if len(ai_effective) == 1 and ai_effective == score_effective:
        return "shared-single-core"
    return "unavailable"


# --- command 5 -------------------------------------------------------------

def pack_mask(matrix):
    """128 x 128 booleans (rows of the displayed frame) -> 2048 bytes."""
    if len(matrix) != MASK_GRID or any(len(row) != MASK_GRID
                                       for row in matrix):
        raise ValueError("mask must be %d x %d" % (MASK_GRID, MASK_GRID))
    out = bytearray(MASK_BYTES)
    for row in range(MASK_GRID):
        for col in range(MASK_GRID):
            if matrix[row][col]:
                cell = row * MASK_GRID + col
                out[cell >> 3] |= 1 << (cell & 7)
    return bytes(out)


def mask_cell(mask, row, col):
    """True when cell (row, col) of a packed mask is masked."""
    cell = row * MASK_GRID + col
    return bool(mask[cell >> 3] >> (cell & 7) & 1)


def unpack_mask(mask):
    """2048 bytes -> 128 rows of 128 booleans."""
    if len(mask) != MASK_BYTES:
        raise ValueError("mask must be %d bytes" % MASK_BYTES)
    return [[mask_cell(mask, row, col) for col in range(MASK_GRID)]
            for row in range(MASK_GRID)]


def _check_infer_header(req_id, context_id, frame_id, width, height, flags,
                        jpeg_bytes, max_jpeg_bytes):
    _check_id(req_id, "req_id", U32_MAX)
    _check_id(context_id, "context_id")
    _check_id(frame_id, "frame_id")
    for name, side in (("source_width", width), ("source_height", height)):
        if not 1 <= side <= MAX_SOURCE_SIDE:
            _malformed("%s %d is not in 1..%d" % (name, side,
                                                  MAX_SOURCE_SIDE))
    if flags & ~INFER_FLAGS:
        _malformed("unknown flag bits 0x%x" % (flags & ~INFER_FLAGS))
    limit = min(MAX_JPEG_BYTES, max_jpeg_bytes)
    if not 1 <= jpeg_bytes <= limit:
        _malformed("jpeg_bytes %d is not in 1..%d" % (jpeg_bytes, limit))


def pack_infer_jpeg(req_id, context_id, frame_id, width, height, flags, mask,
                    jpeg, max_jpeg_bytes=MAX_JPEG_BYTES):
    """Command 5 payload. `mask` is 2048 bytes with FLAG_MASK, else b""."""
    want = MASK_BYTES if flags & FLAG_MASK else 0
    if len(mask) != want:
        _malformed("mask is %d bytes, flags need %d" % (len(mask), want))
    _check_infer_header(req_id, context_id, frame_id, width, height, flags,
                        len(jpeg), max_jpeg_bytes)
    return (INFER_JPEG_HEADER.pack(req_id, context_id, frame_id, width,
                                   height, flags, len(jpeg))
            + bytes(mask) + bytes(jpeg))


def parse_infer_jpeg(payload, max_jpeg_bytes=MAX_JPEG_BYTES):
    """Command 5 payload -> InferJpegRequest, or WireError(2, class)."""
    if len(payload) < INFER_JPEG_HEADER.size:
        _malformed("payload %d bytes, header needs %d"
                   % (len(payload), INFER_JPEG_HEADER.size), "length")
    (req_id, context_id, frame_id, width, height, flags,
     jpeg_bytes) = INFER_JPEG_HEADER.unpack_from(payload)
    mask_bytes = MASK_BYTES if flags & FLAG_MASK else 0
    want = INFER_JPEG_HEADER.size + mask_bytes + jpeg_bytes
    if len(payload) != want:
        _malformed("payload %d bytes, header declares %d"
                   % (len(payload), want), "length")
    _check_infer_header(req_id, context_id, frame_id, width, height, flags,
                        jpeg_bytes, max_jpeg_bytes)
    start = INFER_JPEG_HEADER.size
    return InferJpegRequest(
        req_id, context_id, frame_id, width, height, flags,
        bytes(payload[start:start + mask_bytes]),
        bytes(payload[start + mask_bytes:]))


def format_infer_error(error_class, detail, req_id, context_id, frame_id):
    """The JSON body of a non-zero command 5 status, byte for byte."""
    if len(detail.encode("utf-8")) > MAX_ERROR_DETAIL:
        raise ValueError("detail over %d bytes" % MAX_ERROR_DETAIL)
    return json.dumps(
        {"error": error_class, "detail": detail, "req_id": req_id,
         "context_id": context_id, "frame_id": frame_id},
        separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _reject_constant(name):
    raise ValueError("JSON constant %s" % name)


def _unique_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key %r" % key)
        out[key] = value
    return out


def loads_strict(body):
    """JSON with duplicate keys and NaN / Infinity rejected (ValueError)."""
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode("utf-8")
    return json.loads(body, object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)


def parse_infer_error(status, body, request):
    """(error_class, detail) of a non-zero command 5 reply to `request`."""
    try:
        doc = loads_strict(body)
    except ValueError as exc:
        _malformed("error body is not strict JSON: %s" % exc)
    keys = ("error", "detail", "req_id", "context_id", "frame_id")
    if not isinstance(doc, dict) or sorted(doc) != sorted(keys):
        _malformed("error body keys %r" % (sorted(doc) if isinstance(
            doc, dict) else type(doc).__name__,))
    if doc["error"] not in INFER_ERROR_CLASSES.get(status, ()):
        _malformed("class %r does not belong to status %d"
                   % (doc["error"], status))
    detail = doc["detail"]
    if (not isinstance(detail, str)
            or len(detail.encode("utf-8")) > MAX_ERROR_DETAIL):
        _malformed("detail is not a string of at most %d bytes"
                   % MAX_ERROR_DETAIL)
    for name in keys[2:]:
        value = doc[name]
        if not (_is_int(value) and 0 <= value <= U64_MAX):
            _malformed("%s %r is not an integer id" % (name, value))
        if value and value != getattr(request, name):
            _malformed("%s %d does not echo the request's %d"
                       % (name, value, getattr(request, name)))
    return doc["error"], detail


def fit_rect(width, height, proc_w, proc_h):
    """((x, y, w, h), turned) of NozcamBackend._fit_canvas for this frame."""
    turned = height > width
    if turned:
        width, height = height, width
    scale = min(proc_w / float(width), proc_h / float(height))
    fit_w = max(1, int(round(width * scale)))
    fit_h = max(1, int(round(height * scale)))
    return ((proc_w - fit_w) // 2, (proc_h - fit_h) // 2, fit_w, fit_h), turned


def display_size(request):
    """(width, height) of the frame after the request's transforms."""
    if request.flags & FLAG_ROTATE90:
        return request.height, request.width
    return request.width, request.height


def check_infer_reply(result, request, proc_w, proc_h, source_boxes):
    """Check the fields command 5 adds to a result; InferJpegReply.

    The existing fields are NozcamBackend._validate_result's, run by the
    caller with the returned rect. source_boxes: whether INFO announced
    them. The boxes are only checked for shape and range here; the caller
    compares them with _unfit of the canvas boxes.
    """
    if not isinstance(result, dict):
        _malformed("result is not an object")
    for name in ("req_id", "context_id", "frame_id"):
        value = result.get(name)
        if not _is_int(value) or value != getattr(request, name):
            _malformed("%s %r does not echo %d"
                       % (name, value, getattr(request, name)))
    display_w, display_h = display_size(request)
    for name, want in (("display_w", display_w), ("display_h", display_h)):
        value = result.get(name)
        if not _is_int(value) or value != want:
            _malformed("%s %r, the request makes it %d" % (name, value, want))
    rect, turned = fit_rect(display_w, display_h, proc_w, proc_h)
    got = result.get("rect")
    if (not isinstance(got, list) or len(got) != 4
            or not all(_is_int(v) for v in got) or tuple(got) != rect):
        _malformed("rect %r, the geometry makes it %r" % (got, list(rect)))
    if result.get("turned") is not turned:
        _malformed("turned %r, the geometry makes it %r"
                   % (result.get("turned"), turned))
    boxes = None
    if source_boxes:
        boxes = result.get("source_boxes")
        canvas = result.get("boxes")
        if (not isinstance(boxes, list) or not isinstance(canvas, list)
                or len(boxes) != len(canvas)):
            _malformed("source_boxes do not match boxes one to one")
        for box in boxes:
            if (not isinstance(box, list) or len(box) != 4
                    or not all(_is_int(v) or isinstance(v, float)
                               for v in box)
                    or not all(math.isfinite(v) for v in box)):
                _malformed("source box %r is not four finite numbers"
                           % (box,))
            x1, y1, x2, y2 = box
            if not (0 <= x1 <= x2 <= display_w and 0 <= y1 <= y2
                    <= display_h):
                _malformed("source box %r is outside %dx%d"
                           % (box, display_w, display_h))
    elif "source_boxes" in result:
        _malformed("source_boxes in a reply that did not announce them")
    return InferJpegReply(rect, turned, display_w, display_h, boxes)


# --- INFO ------------------------------------------------------------------

_NATIVE_KEYS = ("version", "jpeg_infer", "source_boxes", "selection_channel",
                "max_jpeg_bytes", "ai_cpus", "score_cpus", "affinity_mode")
_SCHED_COUNTS = ("ai_cpus_requested", "ai_cpus_effective",
                 "score_cpus_requested", "score_cpus_effective")


def parse_scheduling(info):
    """(Scheduling or None, problem or None) from an INFO object.

    (None, None): an older daemon without the fields. (None, reason): the
    fields are there but break the contract.
    """
    names = ("score_cpus", "affinity_mode") + _SCHED_COUNTS
    present = [name for name in names if name in info]
    if not present:
        return None, None
    try:
        if len(present) != len(names):
            _malformed("scheduling fields missing: %s" % ", ".join(
                name for name in names if name not in info))
        cpus = parse_cpu_list(info.get("cpus"))
        score = parse_cpu_list(info["score_cpus"])
        mode = info["affinity_mode"]
        if mode not in AFFINITY_MODES:
            _malformed("affinity_mode %r" % (mode,))
        counts = [info[name] for name in _SCHED_COUNTS]
        if not all(_is_int(v) and 0 <= v <= MAX_CPUS for v in counts):
            _malformed("CPU counts %r" % (counts,))
        if counts[1] != len(cpus) or counts[3] != len(score):
            _malformed("effective counts %r do not match %r / %r"
                       % (counts, cpus, score))
    except WireError as exc:
        return None, exc.detail
    return Scheduling(cpus, score, mode, *counts), None


def parse_native_vision(info):
    """(NativeVision or None, problem or None) from an INFO object.

    Absent: (None, None). Broken in any way: (None, reason), and the caller
    treats every capability as off.
    """
    if "native_vision" not in info:
        return None, None
    nv = info["native_vision"]
    try:
        if not isinstance(nv, dict):
            _malformed("native_vision is not an object")
        if sorted(nv) != sorted(_NATIVE_KEYS):
            _malformed("native_vision keys %r" % sorted(nv))
        if not _is_int(nv["version"]) or nv["version"] != VERSION:
            _malformed("version %r" % (nv["version"],))
        for name in ("jpeg_infer", "source_boxes", "selection_channel"):
            if not isinstance(nv[name], bool):
                _malformed("%s %r is not a boolean" % (name, nv[name]))
        if nv["source_boxes"] and not nv["jpeg_infer"]:
            _malformed("source_boxes without jpeg_infer")
        limit = nv["max_jpeg_bytes"]
        if not (_is_int(limit) and 1 <= limit <= MAX_JPEG_BYTES):
            _malformed("max_jpeg_bytes %r" % (limit,))
        for name in ("ai_cpus", "score_cpus"):
            if not isinstance(nv[name], list):
                _malformed("%s is not a list" % name)
            _check_cpu_ids(tuple(nv[name]), name)
        sched, problem = parse_scheduling(info)
        if sched is None:
            _malformed(problem or "native_vision without scheduling fields")
        if (tuple(nv["ai_cpus"]) != sched.cpus
                or tuple(nv["score_cpus"]) != sched.score_cpus
                or nv["affinity_mode"] != sched.affinity_mode):
            _malformed("native_vision CPU sets disagree with INFO")
    except WireError as exc:
        return None, exc.detail
    return NativeVision(nv["version"], nv["jpeg_infer"], nv["source_boxes"],
                        nv["selection_channel"], nv["max_jpeg_bytes"],
                        tuple(nv["ai_cpus"]), tuple(nv["score_cpus"]),
                        nv["affinity_mode"]), None


def format_info_fields(sched, nv):
    """The INFO fields of native vision, in the daemon's exact order.

    No surrounding braces: the daemon appends this after its existing
    fields, separated by a comma (src/common/nozcam_native_wire.h).
    """
    def flag(value):
        return "true" if value else "false"

    def ids(values):
        return "[" + ",".join(str(cpu) for cpu in values) + "]"

    return (
        '"score_cpus":"%s","affinity_mode":"%s",'
        '"ai_cpus_requested":%d,"ai_cpus_effective":%d,'
        '"score_cpus_requested":%d,"score_cpus_effective":%d,'
        '"native_vision":{"version":%d,"jpeg_infer":%s,"source_boxes":%s,'
        '"selection_channel":%s,"max_jpeg_bytes":%d,"ai_cpus":%s,'
        '"score_cpus":%s,"affinity_mode":"%s"}'
        % (format_cpu_list(sched.score_cpus), sched.affinity_mode,
           sched.ai_cpus_requested, sched.ai_cpus_effective,
           sched.score_cpus_requested, sched.score_cpus_effective,
           nv.version, flag(nv.jpeg_infer), flag(nv.source_boxes),
           flag(nv.selection_channel), nv.max_jpeg_bytes, ids(nv.ai_cpus),
           ids(nv.score_cpus), nv.affinity_mode))


# --- sampling channel ------------------------------------------------------

def _check_prefix(seq, context_id):
    _check_id(seq, "seq", U32_MAX)
    _check_id(context_id, "context_id")


def _u64s(values):
    return b"".join(_U64.pack(v) for v in values)


def _counted_cpus(cpus):
    return b"".join(_U32.pack(v) for v in (len(cpus),) + tuple(cpus))


class _Cursor(object):
    """Bounds-checked little-endian reader over one payload."""

    def __init__(self, data):
        self._data = data
        self._at = 0

    def take(self, fmt):
        if len(self._data) - self._at < fmt.size:
            _malformed("payload ends inside a field", "length")
        values = fmt.unpack_from(self._data, self._at)
        self._at += fmt.size
        return values

    def array(self, fmt, count):
        if count > (len(self._data) - self._at) // fmt.size:
            _malformed("array of %d runs past the payload" % count, "length")
        return tuple(self.take(fmt)[0] for _ in range(count))

    def cpus(self):
        """A counted CPU list; the ids are checked by the caller."""
        (count,) = self.take(_U32)
        if count > MAX_CPUS:
            _malformed("%d CPUs" % count)
        return self.array(_U32, count)

    def rest(self):
        data = self._data[self._at:]
        self._at = len(self._data)
        return bytes(data)

    def end(self):
        if self._at != len(self._data):
            _malformed("%d bytes after the last field"
                       % (len(self._data) - self._at), "length")


def _check_cpus(cpus):
    if len(cpus) > MAX_CPUS:
        _malformed("%d CPUs" % len(cpus))
    _check_cpu_ids(tuple(cpus), "cpus")


def _check_score_request(r):
    for name, side in (("width", r.width), ("height", r.height)):
        if not 1 <= side <= MAX_SOURCE_SIDE:
            _malformed("%s %d" % (name, side))
    if (r.w < 1 or r.h < 1 or r.x + r.w > r.width
            or r.y + r.h > r.height):
        _malformed("crop %r is not inside %dx%d"
                   % ((r.x, r.y, r.w, r.h), r.width, r.height))
    if r.flags & ~SCORE_VFIRST:
        _malformed("unknown SCORE flag bits 0x%x" % (r.flags & ~SCORE_VFIRST))
    if not 1 <= len(r.jpeg) <= MAX_JPEG_BYTES:
        _malformed("jpeg_bytes %d" % len(r.jpeg))


def pack_sampler_request(cmd, request):
    """The frame of sampling command `cmd` (validated as the daemon would), as
    buffers to send one after another: a camera's JPEG is not copied for it.
    """
    if cmd not in SAMPLER_COMMANDS:
        _fail(STATUS_UNKNOWN_COMMAND, "header", "command %r" % (cmd,))
    _check_prefix(request.seq, request.context_id)
    fields, jpeg = _PREFIX.pack(request.seq, request.context_id), ()
    if cmd == SCMD_CONFIG:
        _check_cpus(request.cpus)
        fields += _counted_cpus(request.cpus)
    elif cmd == SCMD_SCORE:
        _check_score_request(request)
        fields += _SCORE_REQ.pack(request.width, request.height, request.x,
                                  request.y, request.w, request.h,
                                  request.flags, len(request.jpeg))
        jpeg = (request.jpeg,)
    return (HEADER.pack(cmd, len(fields) + sum(map(len, jpeg))) + fields,
            ) + jpeg


def parse_sampler_request(cmd, payload):
    """The daemon's side: payload of command `cmd` -> request namedtuple."""
    if cmd not in SAMPLER_COMMANDS:
        _fail(STATUS_UNKNOWN_COMMAND, "header", "command %r" % (cmd,))
    if len(payload) > MAX_SAMPLER_REQUEST:
        _malformed("payload %d bytes over %d" % (len(payload),
                                                 MAX_SAMPLER_REQUEST),
                   "length")
    cur = _Cursor(payload)
    seq, context_id = cur.take(_PREFIX)
    _check_prefix(seq, context_id)
    if cmd == SCMD_CONFIG:
        cpus = cur.cpus()
        cur.end()
        _check_cpus(cpus)
        return ConfigRequest(seq, context_id, cpus)
    if cmd == SCMD_SCORE:
        fields = cur.take(_SCORE_REQ)
        jpeg = cur.rest()
        if len(jpeg) != fields[-1]:
            _malformed("jpeg is %d bytes, header declares %d"
                       % (len(jpeg), fields[-1]), "length")
        request = ScoreRequest(seq, context_id, *(fields[:-1] + (jpeg,)))
        _check_score_request(request)
        return request
    cur.end()
    return PlainRequest(seq, context_id)


def _check_reply(cmd, r):
    if cmd in (SCMD_CONFIG, SCMD_RESET):
        if r.previous_context >= r.context_id:
            _malformed("previous_context %d is not below %d"
                       % (r.previous_context, r.context_id))
    if cmd in (SCMD_CONFIG, SCMD_STATS):
        _check_cpus(r.cpus)
    if cmd == SCMD_SCORE:
        if r.result not in (SCORE_OK, SCORE_UNSUPPORTED, SCORE_INVALID):
            _malformed("SCORE result %d" % r.result)
        if (not _plus_zero(r.score) if r.result != SCORE_OK
                else not (math.isfinite(r.score) and r.score >= 0.0)):
            _malformed("score %r of result %d" % (r.score, r.result))
    elif cmd == SCMD_STATS:
        if len(r.counters) < len(STATS_COUNTERS):
            _malformed("%d counters, at least %d"
                       % (len(r.counters), len(STATS_COUNTERS)))


def pack_sampler_reply(cmd, status, reply):
    """Payload of the daemon's reply (validated as the host would)."""
    if cmd not in SAMPLER_COMMANDS:
        raise ValueError("command %r" % (cmd,))
    out = _PREFIX.pack(reply.seq, reply.context_id)
    if status != STATUS_OK:
        if status not in SAMPLER_ERROR_STATUSES:
            _malformed("status %d on the sampling channel" % status)
        detail = reply.detail.encode("utf-8")
        if len(detail) > MAX_SAMPLER_DETAIL:
            _malformed("detail over %d bytes" % MAX_SAMPLER_DETAIL)
        return out + detail
    _check_prefix(reply.seq, reply.context_id)
    _check_reply(cmd, reply)
    if cmd == SCMD_CONFIG:
        out += (_U64.pack(reply.previous_context)
                + _U32.pack(reply.affinity_errno) + _counted_cpus(reply.cpus))
    elif cmd == SCMD_SCORE:
        out += _SCORE_REP.pack(reply.result, reply.score)
    elif cmd == SCMD_RESET:
        out += _U64.pack(reply.previous_context)
    elif cmd == SCMD_STATS:
        out += (_U32.pack(len(reply.counters)) + _u64s(reply.counters)
                + _counted_cpus(reply.cpus))
    return out


def parse_sampler_reply(cmd, status, payload):
    """The host's side: a reply to command `cmd` -> reply namedtuple.

    Any WireError is a protocol failure (close the channel). The caller
    still checks the echo against its request (check_sampler_echo).
    """
    if cmd not in SAMPLER_COMMANDS:
        raise ValueError("command %r" % (cmd,))
    if len(payload) > MAX_SAMPLER_REPLY:
        _malformed("reply %d bytes over %d" % (len(payload),
                                               MAX_SAMPLER_REPLY), "length")
    cur = _Cursor(payload)
    seq, context_id = cur.take(_PREFIX)
    if status != STATUS_OK:
        if status not in SAMPLER_ERROR_STATUSES:
            _malformed("status %d on the sampling channel" % status)
        detail = cur.rest()
        if len(detail) > MAX_SAMPLER_DETAIL:
            _malformed("detail over %d bytes" % MAX_SAMPLER_DETAIL)
        try:
            text = detail.decode("utf-8")
        except UnicodeDecodeError:
            _malformed("detail is not UTF-8")
        return ErrorReply(seq, context_id, text)
    _check_prefix(seq, context_id)
    if cmd == SCMD_CONFIG:
        (previous,), (errno,) = cur.take(_U64), cur.take(_U32)
        reply = ConfigReply(seq, context_id, previous, errno, cur.cpus())
    elif cmd == SCMD_SCORE:
        reply = ScoreReply(seq, context_id, *cur.take(_SCORE_REP))
    elif cmd == SCMD_RESET:
        reply = ResetReply(seq, context_id, *cur.take(_U64))
    elif cmd == SCMD_STATS:
        (count,) = cur.take(_U32)
        reply = StatsReply(seq, context_id, cur.array(_U64, count), cur.cpus())
    else:
        reply = CloseReply(seq, context_id)
    cur.end()
    _check_reply(cmd, reply)
    return reply


def check_sampler_echo(request, reply):
    """The reply answers this request: seq and context_id."""
    if (reply.seq, reply.context_id) != (request.seq, request.context_id):
        _malformed("reply (%d, %d) does not echo request (%d, %d)"
                   % (reply.seq, reply.context_id, request.seq,
                      request.context_id))

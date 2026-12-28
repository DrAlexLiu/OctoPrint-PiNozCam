# PiNozCam daemon protocol

Every native backend implements this little-endian stdin/stdout protocol.
Standard output contains protocol bytes only; diagnostics go to standard
error.

## Framing

```text
request:  uint32 command, uint32 payload_length, payload
response: uint32 status,  uint32 payload_length, payload
```

The eight-byte header is fixed. Reads and writes must handle partial I/O and
`EINTR`.

## Commands

| Command | Name | Request payload | Successful response |
|---:|---|---|---|
| 1 | `PING` | empty | UTF-8 `pong` |
| 2 | `INFER` | request id, content rectangle, RGB frame | UTF-8 JSON result |
| 3 | `INFO` | empty | UTF-8 JSON metadata |
| 4 | `SHUTDOWN` | empty | UTF-8 `bye`, then exit |
| 5 | `INFER_JPEG` | the camera's JPEG, see "Native vision"; only when `INFO` announces it | UTF-8 JSON result |

The `INFER` payload is:

```text
uint32 request_id
int32  content_x, content_y, content_width, content_height
uint8  rgb[H][W][3]
```

`W` x `H` is the model canvas reported by `INFO` (`proc_w`, `proc_h`), so the
size is 20 + W*H*3 bytes: 737,300 for the 640x384 models, 2,826,260 for a
1280x736 one. The content rectangle identifies the non-padding portion of the
letterbox canvas and must be fully inside that canvas with non-zero width and
height.

An `INFER` response with status zero contains:

```json
{
  "scores": [],
  "boxes": [],
  "labels": [],
  "severity": 0.0,
  "percentage_area": 0.0,
  "total_area": 0,
  "req_id": 1
}
```

`req_id` must echo the request exactly, as a JSON integer (`true` or `1.0`
is not request 1). Boxes are in model-canvas
coordinates. The Python client removes letterbox padding and maps them back
to the original camera frame.

The client checks every reply, the warm-up one and each detection, against
this contract (`NozcamBackend._validate_result`), and treats any reply that
breaks it like a daemon error:

- `scores`, `boxes` and `labels` are lists of the same length, one entry per
  detection, at most 100 (the shared postprocess keeps 6).
- Each score is a finite number in [0, 1].
- Each label is the integer `1`: the shared postprocess
  (`src/common/nozcam_postprocess.cpp`) reports class index + 1, and the
  detector has one class.
- Each box is `[x1, y1, x2, y2]`, four finite numbers, with
  0 <= x <= `proc_w` and 0 <= y <= `proc_h` rounded up to a multiple of 128
  (the postprocess clamps y to the head grid of the stride-128 level, which
  is 768 rows for a 736-row canvas). Boxes keep an inclusive right and bottom
  edge (x2 = x1 + width - 1), so x2 >= x1 - 1 and y2 >= y1 - 1.
- `severity` and `percentage_area` are finite numbers in [0, 1].
  `percentage_area` is a fraction of the content rectangle, not a
  percentage.
- `total_area` is an integer pixel count, 0 to `proc_w` * `proc_h`, and is 0
  exactly when `percentage_area` is 0.
- The three area fields follow from the boxes as the shared postprocess
  computes them (detection decides on `percentage_area` alone, so a reply
  with no boxes and an area of 0.8 would otherwise be an alarming frame):
  - `total_area` is the severity bitmap of the boxes whose score is above
    the score threshold (a float32, as the daemon holds it): each corner
    truncated to an integer and clamped to [content start, content end - 1],
    each box the half-open [x1, x2) x [y1, y2), overlaps counted once. The
    client accepts any count between the bitmap of the boxes certainly above
    the threshold shrunk by one pixel and that of the boxes possibly above it
    (within 1e-6) grown by one pixel. No boxes means `total_area` 0.
  - `percentage_area` is `total_area` / (`content_width` *
    `content_height`) of the request's content rectangle, to half a pixel.
  - `severity` is max(0, min(`percentage_area` / sensitivity, 1)), and with
    sensitivity 0, 1 for any area and 0 for none.

  Recorded replies of every daemon hold to all three exactly; the margins
  only keep the check independent of the last bit of a coordinate or score.

`INFO` must at least provide `proc_w`, `proc_h`, `in_bytes` and `n_outputs`.
The client requires `in_bytes` = `proc_w` * `proc_h` * 3 and 10 outputs, then
performs one warm-up inference (the current camera frame, letterboxed, or a
synthetic test image when there is none) before declaring the backend ready.
This is the backend's whole self-check: a daemon error, exit, timeout or a
reply that breaks the result contract above fails the start. The client does
not compare the result with anything else.

The canvas depends on the backend:

- The ExecuTorch daemons (CPU, Vulkan, CoreML; `src/executorch/nozcam_daemon.cpp`)
  read the canvas and the five head shapes from the model at startup. The
  client passes `0 0` as `proc_w proc_h` and adopts the `INFO` values (128 to
  4096 per side). A non-zero argv canvas must equal the model's, or the daemon
  exits with status 3 before answering. The model must have one
  (1, 3, H, W) float input and ten float outputs in contiguous (N)CHW order:
  score heads (9, h_i, w_i) then box heads (36, h_i, w_i) for strides
  s_i = 8, 16, 32, 64, 128, with w_i * s_i = W and h_i = ceil(H / s_i).
  `INFO` also reports `levels`, the five (h_i, w_i) pairs.
- The Rockchip RKNN daemon follows the same rule: `0 0` takes the canvas
  and the five head shapes from the `.rknn` input and output attributes
  (input NHWC or NCHW, outputs as above); any other pair must match the
  model. `INFO` reports `levels`.
- The D-Robotics BPU daemon (RDK X5) follows the same rule: `0 0` takes the
  canvas and the five head shapes from the `.bin` tensor properties (one
  dense float32 featuremap input, NCHW or NHWC; ten dense float32 NCHW
  outputs as above); any other pair must match the model, or it exits with
  status 3. `INFO` reports `levels`. A BPU daemon built before this rule
  accepts only `640 384` and exits on `0 0`.
- The Ascend daemon (Ascend 310B, not released) follows the same
  rule: `0 0` takes the canvas and the five head shapes from the `.om`
  input and output dims (one float32 NCHW [1, 3, H, W] input; ten dense
  float32 outputs [1, C, h_i, w_i] as above); any other pair must match the
  model, or it exits with status 3. `INFO` reports `levels`. An Ascend
  daemon built before this rule accepts only `640 384` and exits on `0 0`.
- The Allwinner daemon (A733, T527) follows the same rule: `0 0` takes the
  canvas and the five head shapes from the `.nb` tensors (one FP16
  [W, H, 3, 1] input; ten outputs [w_i, h_i, C, 1] as above); any other pair
  must match the model, or it exits with status 3. `INFO` reports `levels`.
  An Allwinner daemon built before this rule accepts only `640 384` and exits
  on `0 0`.
- The four vendor NPU daemons share their start-up and their request loop
  (`src/common/nozcam_vendor_daemon.h`); each adds only its vendor runtime.
- `src/executorch/smoke_test.py` passes `640 384` by default (any daemon
  with a 640x384 model). For a model with
  another canvas, pass `--canvas model` (argv `0 0`, the frame sized from
  `INFO`, as the plugin does) or `--canvas WxH`.
- The client can change canvas at run time: every daemon start re-reads it,
  so an automatic fallback from the Vulkan or NPU daemon to the bundled
  640x384 CPU model, and a later detector session back on the accelerator,
  each letterbox to their own canvas. Boxes are mapped back to camera
  pixels inside the same `infer()` call, so nothing downstream (frames,
  `/check` boxes, mask, evidence, notifications) depends on the canvas.

## Status values

| Status | Meaning |
|---:|---|
| 0 | success |
| 1 | unknown command |
| 2 | invalid protocol payload or content rectangle |
| 3 | backend execution failure |

After a malformed but bounded request, the daemon drains its declared payload
before accepting another header so the stream cannot become misaligned.

## Process contract

- The daemon is resident and handles one request at a time.
- It opens the model during startup and performs no network access.
- `stdout` is reserved for framed responses.
- `stderr` may contain diagnostics and is continuously drained by Python.
- CPU affinity and niceness are applied before runtime initialization.
- Any backend may use different internal tensor types, but it must expose the
  same validated JSON result.


## Native vision, version 1

This section is the contract between the plugin and a daemon that reads the
camera's JPEG itself. Version 1 does not change any more: another layout gets
another version.

This is the normal way on every target, and nothing turns it off: no setting,
no environment variable, no build option and no entry in a Wheel. The
capabilities in `INFO` say what a program can do, because an older one can be
installed ("When the host decodes in Python").

Everything above stays valid: commands 1-4, status values 0-3, `argv`, the
`INFER` layout and the result contract do not change. A daemon that does not
implement this section keeps working with every plugin, and a plugin never
sends anything defined here to a daemon that did not announce it in `INFO`
of the current process.

The byte layouts are pinned by shared test data in the development
repository. The Python codec (`pinozcam/native_wire.py`) and the C++ codec
(`src/common/nozcam_native_wire.h`) must both parse and reproduce it byte for
byte. A change to anything below changes this data and both codecs in the same
commit.

General rules:

- Every multi-byte integer and every float is little-endian. Floats are
  IEEE 754 binary64 (`f64`). No native struct is ever written to a pipe as
  is: every field is encoded one by one.
- Lengths are checked before anything is allocated or read past: a frame's
  declared length must equal the sum of the fixed fields and the counts and
  byte lengths it declares, exactly. Extra or missing bytes are malformed.
- IDs are unsigned integers. `req_id` and `seq` are u32 in 1..2^32-1,
  `context_id` and `frame_id` are u64 in 1..2^64-1; zero is never valid.
  JSON carries them as integers (never `true`, `1.0` or a string), and
  both sides parse them exactly (no float round trip).

### Process start: argv and environment

`argv[1]`..`argv[7]` are unchanged: model, `proc_w`, `proc_h`, score
threshold, sensitivity, the AI CPU list, niceness. `argv[6]` is still the
AI CPU set as a comma list (`"0,1,2"`, empty = leave affinity alone), and
the daemon still applies it to its main thread before runtime
initialisation; `argv[7]` is still the niceness. No argument is added.
When only some of these CPUs are left (one went offline, a cpuset shrank),
the daemon binds to those, as the kernel does, and `INFO` shows the
difference; when none is left it keeps its original set. The host reads the
topology again before every start, so it only sees either when the CPUs
change in that moment, and then plans and starts once more.

Two optional environment variables, set by the host only in the
environment of the daemon it starts (it removes both from the inherited
environment otherwise, so a stale value never reaches a child):

| Variable | Value | Meaning |
|---|---|---|
| `PZ_SCORE_CPUS` | comma list, grammar `^(0\|[1-9][0-9]*)(,(0\|[1-9][0-9]*))*$`, strictly ascending, each id < 1024 | CPU set of the sharpness scoring thread. The thread binds only itself (`sched_setaffinity(0, ...)` from its own entry point) before it creates its scorer. |
| `PZ_SCORE_FD` | decimal fd number >= 3 | The daemon's end of the sampling channel: an inherited `AF_UNIX`, `SOCK_STREAM` socket from `socketpair()`. |

- The host creates the pair, passes the child's end with
  `subprocess.Popen(..., close_fds=True, pass_fds=(fd,))` and closes its
  copy of that end right after the start. When `INFO` of that process does
  not announce `selection_channel: true`, the host closes its own end too.
- The daemon checks `PZ_SCORE_FD` with `fstat` (a socket) and
  `getsockopt(SO_TYPE)` (`SOCK_STREAM`), sets `FD_CLOEXEC` on it, and on any
  failure closes it if it is a descriptor it owns, writes the reason to
  stderr and reports `selection_channel: false`. An invalid `PZ_SCORE_CPUS`
  (grammar, order, range, or a failed bind) never widens affinity: the
  daemon reports the failure in `INFO` (below) and does not run the scorer
  on a CPU it was not given. Without `PZ_SCORE_CPUS` the scoring thread
  keeps the process's original allowed set, captured before `argv[6]` was
  applied (the only case on macOS, which has no hard affinity).
- An old daemon ignores both variables; the inherited fd is closed with the
  process. A new daemon never requires them.

The CPU sets come from one Python function, called at start-up, after a
settings save, before every daemon start and when the allowed CPUs change
during a print (`pinozcam/cpu_affinity.py`):

```python
CpuPlan = namedtuple("CpuPlan", ["ai", "score", "mode"])

def plan_cpu_sets(topology, share):
    """Pure: (CpuTopology, 0.25 | 0.5 | 0.75) -> CpuPlan. No IO."""
```

- `topology` is the existing `CpuTopology(allowed, performance_pool,
  is_heterogeneous, method)`; `performance_pool` is the priority-ordered
  pool of physical-core representatives (never a LITTLE core).
- `share` must be exactly one of `0.25`, `0.5`, `0.75` (anything else is a
  `ValueError`; the settings layer normalises old values first).
- `ai` is a tuple of CPU ids in pool order, `score` a tuple of zero or one
  CPU id, `mode` one of:

| `mode` | Pool size n | `ai` | `score` |
|---|---|---|---|
| `"unavailable"` | 0 | `()` | `()` |
| `"shared-single-core"` | 1 | `(pool[0],)` | `(pool[0],)` |
| `"separate"` | n >= 2 | `pool[:k]`, `k = min(n - 1, max(1, round(n * share)))` with Python's round-half-to-even | `(pool[-1],)` |

  The host sends `ai` as `argv[6]` and `score` as `PZ_SCORE_CPUS`, both as
  ascending comma lists. C++ validates and applies these sets; it never
  recomputes a split (no `std::round`).

### INFO additions

A daemon that implements this section adds these top-level fields to
`INFO` (all existing fields stay, with the same meaning; `cpus` is still the
AI main thread's mask read back from the kernel):

| Field | Type | Meaning |
|---|---|---|
| `score_cpus` | string, same format as `cpus` | the scoring thread's mask read back from the kernel; `""` when there is no scoring thread |
| `affinity_mode` | `"separate"`, `"shared-single-core"` or `"unavailable"` | the effective mode, from the read-back masks |
| `ai_cpus_requested` | integer | number of CPUs in `argv[6]` (0 when empty) |
| `ai_cpus_effective` | integer | number of CPUs in `cpus` |
| `score_cpus_requested` | integer | number of CPUs in `PZ_SCORE_CPUS` (0 when absent) |
| `score_cpus_effective` | integer | number of CPUs in `score_cpus` |

`affinity_mode` is `"separate"` when both requested counts are non-zero,
both read-back masks equal what was requested, and they are disjoint;
`"shared-single-core"` when both masks were requested and read back as the
same single CPU; `"unavailable"` otherwise (nothing requested, a bind
failed, a read-back differs, or the platform has no hard affinity). The
host compares the requested counts with what it sent and the effective
masks with its `CpuPlan`, and shows a mismatch; it never treats
`"unavailable"` as `"separate"`.

The capabilities are one object:

```json
{
  "native_vision": {
    "version": 1,
    "jpeg_infer": true,
    "source_boxes": true,
    "selection_channel": true,
    "max_jpeg_bytes": 16777216,
    "ai_cpus": [0, 1, 2],
    "score_cpus": [3],
    "affinity_mode": "separate"
  }
}
```

| Key | Type and range |
|---|---|
| `version` | integer, exactly 1 for this section; any other value: the object is ignored |
| `jpeg_infer` | boolean: command 5 is available |
| `source_boxes` | boolean: command 5 replies carry `source_boxes`; requires `jpeg_infer` |
| `selection_channel` | boolean: the sampling channel passed its start checks and is being served |
| `max_jpeg_bytes` | integer 1..16777216 |
| `ai_cpus` | list of distinct integers 0..1023, strictly ascending, equal to the list in `cpus` |
| `score_cpus` | same rules, equal to the list in the top-level `score_cpus` |
| `affinity_mode` | equal to the top-level `affinity_mode` |

Exactly these eight keys. The host parses `INFO` with duplicate keys
rejected; a `native_vision` object that breaks any rule above (missing,
extra or duplicate key, wrong type, `true` for an integer, out of range,
`source_boxes` without `jpeg_infer`, lists that disagree with the
top-level fields) is treated as absent: every capability off, logged once,
and the legacy commands keep working. It never fails a start by itself.
Each capability is used independently, and only for the process that
announced it; every start renegotiates. The ExecuTorch daemon builds this
`INFO` without a fixed 1024-byte buffer: a truncated `INFO` is a start
failure, never a shorter success.

### Command 5, `INFER_JPEG`

Sent only when `native_vision.version == 1` and `jpeg_infer` is true.

```text
u32 req_id
u64 context_id
u64 frame_id
u32 source_width
u32 source_height
u32 flags
u32 jpeg_bytes
u8  mask[2048]          only when flags bit 3 is set
u8  jpeg[jpeg_bytes]    the camera's original JPEG
```

- The fixed header is 36 bytes, Python `struct.Struct("<IQQIIII")`.
- The payload length must equal `36 + (2048 if bit 3 else 0) +
  jpeg_bytes` exactly.
- `flags`: bit 0 flip left-right, bit 1 flip top-bottom, bit 2 rotate 90
  degrees counter-clockwise with expand, bit 3 a mask follows. They are
  applied in that order (`ImageMixin.transform_image`). Bits 4-31 must be
  zero.
- `source_width`, `source_height`: 1..8192 each, the size in the JPEG's SOF
  header (before any transform). `jpeg_bytes`: 1..`min(16777216,
  max_jpeg_bytes)`.
- The mask is the Undetect Zone the host computed for this very frame:
  128 x 128 cells in the displayed orientation (after the transforms of
  bits 0-2), row-major, cell `i = row * 128 + col` in byte `i / 8`, bit
  `i % 8` (least significant bit first); 1 = masked (painted black). The
  host builds it once from `MaskMixin._mask_matrix()` and sends it only
  when `mask_paints()` is true (a suspended mask is never sent). Cell
  `(row, col)` covers display pixels `[floor(col * W / 128), floor((col +
  1) * W / 128))` x `[floor(row * H / 128), floor((row + 1) * H / 128))`,
  half-open; empty intervals paint nothing. A mask with no cell set is
  valid and paints nothing (the host does not send one). The daemon
  validates the length and applies the cells; it never redraws or rescales
  the grid.

`req_id` is allocated by the host for commands 2 and 5 alike from one
counter (1..2^32-1, wrapping to 1). `context_id` is allocated by the host,
strictly increasing over the host process's life and never reused across
daemon restarts; `frame_id` is unique per picture over the same lifetime.

Context check. The daemon keeps one process-wide `newest_context`, starting
at 0, raised by every accepted command 5 and by every accepted sampling
`CONFIG` or `RESET`. A command 5 whose `context_id` is below
`newest_context` is answered with status 5 without decoding or inference.

A successful reply (status 0) is the UTF-8 JSON result of the section
above, with every existing field (`boxes` stay in model-canvas
coordinates), plus:

| Field | Type |
|---|---|
| `req_id`, `context_id`, `frame_id` | integers, exact echoes |
| `rect` | `[x, y, w, h]`, integers: the content rectangle on the canvas |
| `turned` | boolean: the model fit's extra clockwise turn of a portrait frame |
| `display_w`, `display_h` | integers: the frame size after the transforms of bits 0-2 (`source` size, swapped when bit 2 is set) |
| `source_boxes` | only when `source_boxes` is announced: one `[x1, y1, x2, y2]` per entry of `boxes`, same order, finite numbers, in display pixels |

The host computes `rect` and `turned` itself from `display_w`, `display_h`
and the canvas (`_fit_canvas` geometry; `fit_rect()` in
`pinozcam/native_wire.py`) and requires an exact match, then runs
`_validate_result` with that `rect`, then checks every source box against
`_unfit` of the matching canvas box to 0.0001 px. Any mismatch is a
protocol failure.

Status values of command 5 (0-3 keep their meaning; 4 and 5 exist only for
this command and for the sampling channel):

| Status | Class (`error`) | Meaning | Host action |
|---:|---|---|---|
| 2 | `length` | payload shorter than 36 bytes or not the exact declared total | protocol failure: stop the session; never resubmit that frame's action |
| 2 | `header` | zero id, unknown flag bit, size out of range, `jpeg_bytes` over the limit | same |
| 3 | `backend` | the backend failed to execute | as status 3 of `INFER` |
| 3 | `memory` | an allocation or memory budget failed in the daemon | as status 3 of `INFER` |
| 4 | `unsupported` | a JPEG the native decoder leaves to the legacy path: a valid kind it does not take (progressive, arithmetic, lossless, 12-bit, CMYK/YCCK, ...), or a damaged or oddly structured one that is Pillow's decision (a scan without an end marker, a marker inside it, an application segment too short for the fields Pillow reads); nothing was inferred | retry the same frame once on the legacy path (decode in Python, command 2) |
| 4 | `corrupt` | the JPEG is damaged, or truncated before its scan, and Pillow refuses it as well; nothing was inferred | drop the frame, count it; no second decoder |
| 4 | `geometry` | the SOF size differs from `source_width` x `source_height` | drop the frame, count it; no second decoder |
| 4 | `limit` | the decode would exceed the daemon's pixel or memory budget | drop the frame, count it; never bypass the limit with another decoder |
| 5 | `stale_context` | `context_id` is below `newest_context` | discard: no detection, no action |

A non-zero status of command 5 carries a UTF-8 JSON object with exactly
the keys `error` (a class above), `detail` (string, at most 512 bytes of
UTF-8), `req_id`, `context_id` and `frame_id` (the request's values, or 0
when the header could not be read):

```json
{"error":"unsupported","detail":"progressive JPEG","req_id":7,"context_id":3,"frame_id":41}
```

A non-zero reply whose class does not belong to its status, or whose ids
are non-zero and differ from the request, is a protocol failure. None of
these outcomes is ever reported as a normal frame without detections. The
main channel's reply limit stays 1 MiB; no image or Base64 goes through
JSON. After a malformed but bounded request the daemon drains the declared
payload as for every command.

Commands 2 and 5 run one model function in the daemon, with the same
thresholds, and write the members they share with the same bytes
(`src/common/nozcam_result_json.h`). The decode's working memory is bounded
per frame (class `limit`): a quarter of the RAM, at least 96 MiB, which a
3840x2160 frame turned by 90 degrees fits, and at most 544 MiB, which the
largest frame of this command fits. The host tells the user when a camera's
pictures are too large.

After a command 5 that ends the session the host restarts the daemon with its
usual backoff; whether it is sent another picture is said in "When the host
decodes in Python".

### Sampling channel

A second, private channel between the host's one sampling scheduler and the
daemon's scoring thread, on the `PZ_SCORE_FD` socket. The daemon scores camera
pictures on it while its other threads run the model. It scores, and nothing
else: the candidates, their ages and the choice of the detector's next frame
stay in the host (`pinozcam/framebuffer.py`), which therefore never waits for
the score in progress to take one. Neither side takes the main channel's
request lock for this channel. Framing is the main channel's:

```text
request:  u32 command, u32 payload_length, payload
response: u32 status,  u32 payload_length, payload
```

- The host has at most one request outstanding; the daemon answers each
  request exactly once, in order. A request payload is at most
  `44 + 16777216` bytes (a maximal `SCORE`); a longer declared length
  makes the daemon close the channel without reading it. A reply payload
  is at most 65536 bytes; the host closes the channel on a longer one.
- Every request starts with `u32 seq, u64 context_id` (12 bytes). `seq` is
  1..2^32-1, starts at 1 for each channel, and increases by one per request
  (wrapping to 1). Every reply starts with the request's `seq` and
  `context_id`, echoed. The host requires both to match exactly; a mismatch
  is a protocol failure.
- The host bounds every request with an absolute deadline of at most 5 s.
  A timeout, a short read or write, `EOF`, a malformed reply, or status 1,
  2 or 3 is a protocol failure: the host closes its end and scores in Python
  from then on, with the candidates it has. It never reuses the fd.

Context rules. The channel has a `current` context, 0 until the first
`CONFIG`. `CONFIG` and `RESET` must carry a `context_id` greater than
`current` and not below the process-wide `newest_context` (see command 5);
they make it `current` and raise `newest_context` to it, so that command 5
refuses a frame of any older context. `SCORE` must carry `current`. A
`context_id` below what is required is answered with status 5; one above
`current` on `SCORE` (a context the host never announced), or a `SCORE` or
`RESET` before the first `CONFIG`, is malformed (status 2). `STATS` and
`CLOSE` accept any non-zero `context_id`.

Reply status values on this channel:

| Status | Meaning | Body |
|---:|---|---|
| 0 | done | the command's reply below |
| 1 | unknown command | `u32 seq, u64 context_id` (0, 0 if unreadable), UTF-8 detail of at most 1024 bytes |
| 2 | malformed request | same |
| 3 | internal failure (allocation, scorer creation) | same |
| 5 | stale context | same; no state changed |

Status 4 is not used on this channel: an image the scorer does not take is
a normal `SCORE` result.

Requests (after the 12-byte prefix):

| Cmd | Name | Fields | Size |
|---:|---|---|---:|
| 1 | `CONFIG` | `u32 n_cpus` (0..1024), `u32 cpus[n_cpus]` (strictly ascending, < 1024; 0 entries = keep the scoring thread's mask) | 16 + 4n |
| 2 | `SCORE` | `u32 source_width`, `u32 source_height` (1..8192), `u32 x, y, w, h` (the crop in source pixels, `cropdec.source_rect`; w, h >= 1, x + w <= width, y + h <= height), `u32 flags` (bit 0 `vfirst`; others zero), `u32 jpeg_bytes` (1..16777216), `u8 jpeg[jpeg_bytes]` | 44 + jpeg |
| 3 | `RESET` | none (the prefix carries the new context) | 12 |
| 4 | `STATS` | none | 12 |
| 5 | `CLOSE` | none | 12 |

Replies with status 0 (after the 12-byte echo):

| Cmd | Fields | Size |
|---:|---|---:|
| 1 | `u64 previous_context`, `u32 affinity_errno` (0 = the scoring thread's mask is what was asked), `u32 n_cpus`, `u32 cpus[n_cpus]` (the scoring thread's mask read back) | 28 + 4c |
| 2 | `u32 result` (0 scored, 1 unsupported, 2 invalid image), `f64 score` (finite >= 0 when scored, +0.0 otherwise) | 24 |
| 3 | `u64 previous_context` | 20 |
| 4 | `u32 n_counters` (>= 5), `u64 counters[n]`, `u32 n_cpus`, `u32 cpus[n_cpus]` (scoring thread mask read back) | 20 + 8n + 4c |
| 5 | none | 12 |

`STATS` counters, in this order (a reader ignores counters past the ones it
knows): 0 scored, 1 score_unsupported, 2 score_invalid, 3 stale_context
(status 5 replies), 4 score_ns_total (time the scorer spent, from the daemon's
own clock; used for statistics only). They run for the life of the channel.

A `CONFIG` whose CPUs are refused is still answered with status 0, with the
reason in `affinity_errno` and the mask in force. The host ends the channel
then: a frame is never scored on a CPU that was not meant for it.

The host (`pinozcam/native_sampler.py`) opens a new context for every span in
which its candidates belong together: a camera input, and within it a buffer
epoch (print start, a save that changes a detection input, a realigned
Undetect Zone, another camera). It drops the candidates of the old one first,
without waiting for the daemon, and sends the next `RESET` as soon as its
sampler thread is free. A frame is judged by command 5 under the context it was
taken in. The channel itself lives as long as the daemon process and serves one
camera input after another. Before a channel's first frame the host compares 16
small `SCORE`s with its own Pillow; one that is more than 5 % off ends the
channel (another JPEG library under Pillow stays below 1 %). It starts
every run without the channel and moves to it between two frames of the
detector, so nothing waits for a daemon that is waiting for a first frame. The
candidates stay the same when a channel begins, ends or fails.

The daemon frees its copy of a `SCORE` JPEG when it has answered; the host
keeps the pictures. `CLOSE` stops the channel: the daemon answers it, processes
no further request and closes its end. When the daemon exits, the host closes
its end.

### When the host decodes in Python

Pillow in the host decodes, scores and fits a picture, and command 2 carries it,
only in these cases (`NozcamBackend.native_problem`, `ImageMixin.unread_picture`).
The print stays monitored, and the status line and the log name the reason of
all but the first.

| Case | Lasts |
|---|---|
| no daemon runs yet: the first pictures of a detection run, the picture a start is checked with, and a restart | until it runs; nothing is reported |
| the daemon does not announce `jpeg_infer` and `selection_channel`: an older runtime, a `native_vision` object this host does not accept, or a channel that could not be opened | as long as that daemon runs |
| a picture that is not a JPEG, or a kind or size the daemon does not read (result 1 or 2 of `SCORE`, class `unsupported`) | that picture |
| the daemon exited during a `SCORE` or a command 5 for the second time within ten minutes; one exit can be a kill, and the next daemon is asked again | the rest of the backend's life (a detection run) |
| any other failure of the channel, or of command 5 except class `backend`: a protocol failure, a timeout, class `memory`, the scoring thread on other CPUs, scores that are not Pillow's | the same; a channel that fails does not end its daemon |

A CPU fallback that is another program than the failed accelerator's starts
without a record. Without the rule for exits a decoder that dies on one camera's
pictures would restart the daemon, with its model load, for every frame of the
print.

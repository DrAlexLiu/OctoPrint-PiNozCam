# Allwinner NPU daemon

`nozcam_allwinner_daemon.cpp` supports the A733 and T527 NPUs through the
board's AWNN/VIPLite SDK and implements the common
[`../PROTOCOL.md`](../PROTOCOL.md) contract.

## Two VIPLite generations, one source file

Both chips are VeriSilicon VIP parts and expose the identical `awnn_*` API,
so this file compiles for either without modification. Nothing compiled is
shared:

| | A733 | T527 |
|---|---|---|
| VIPLite | v2.0 | **v1.13** |
| runtime libraries | `libNBGlinker.so`, `libVIPhal.so` | **`libVIPlite.so`, `libVIPuser.so`** |
| daemon binary | `nozcam_daemon.awnn.aarch64` | **`nozcam_daemon.awnn113.aarch64`** |
| model | `nozcam-a733.nb` | **`nozcam-t527.nb`** |

`build.sh` takes `VIP_LIBS` to choose the pair; it defaults to the v2.0
names. Point `VIP_INCLUDE_DIR` and `VIP_LIB_DIR` at the matching
`viplite-tina/lib/aarch64-none-linux-gnu/<version>` directory of the vendor
SDK, which carries both.

⚠️ Getting this wrong is quiet: the daemon still compiles and links against
the other generation's libraries, and only fails on the board. The CI job
asserts the resulting binary links the generation it asked for.

⚠️ The `.nb` files are not interchangeable either, for two independent
reasons: each carries a hardware target ID the other chip's driver rejects
while reading the NBG header, and the two generations use different NBG
format versions.

## Model

The daemon takes the canvas and the head sizes from the `.nb`: one FP16 input
[W, H, 3, 1] in RGB 0-255, five score heads [w, h, 9, 1], then five box heads
[w, h, 36, 1], strides 8 to 128, w = W / stride, h = ceil(H / stride). Any
other model ends the start with exit status 3 and the reason in the last line.

**The A733 file runs on a Radxa Cubie A7S** (VIPLite v2.0, kernel
5.15.147-21-a733, 1.1.2rc5). 34 reference photos, three rounds with the same
result each time: 26 alarm at score 0.87 and area 4 %, and 24 at 0.90 and 5 %
(the CPU file of this size: 27 and 24). Median 469 ms from the JPEG to the boxes,
31 MB of memory for the daemon.

**The T527 file has not run on a board yet.** Known without a board:

- The vendor's `nbinfo` lists exactly these tensors, in this order, for both
  files. The outputs are int8; `awnn_lib.c` turns them into float.
- In the vendor's simulator 27 of the 34 reference pictures alarm at score
  0.87 and area 4 %, and 24 at 0.90 and 5 %, the same counts as the CPU file.
- The daemon ran with the vendor's `awnn_lib.c` on a stand-in for the driver
  library, at 640x384 and 1280x736, under the address and undefined-behaviour
  sanitizers.
- Both daemons, built as in CI with the vendor's libraries, stop with a clear
  reason where there is no NPU; the plugin then uses the CPU.

Not known for the T527: whether the driver loads the file, the time per picture
and the memory in use. `nbinfo` says 76 MB (A733) and 79 MB (T527) of video memory; an
int16 model that needs 126 MB has run on the T527. The check for a board is in
[`docs/native-npu.md`](../../docs/native-npu.md).

## Requirements

- An A733 or T527 Linux board with `/dev/vipcore` and the matching kernel
  driver. The kernel module and the userspace library must be the same
  generation; a mismatch fails at `VIPDRV_INIT` and reports both versions.
- The board SDK's runtime libraries for that generation: `libNBGlinker.so`
  and `libVIPhal.so` (v2.0), or `libVIPlite.so` and `libVIPuser.so` (v1.13).
- The vendor `libawnn_viplite` example source directory, containing
  `awnn_lib.c`, `awnn_lib.h`, `awnn_internal.h`, `awnn_quantize.c` and
  `awnn_quantize.h`.
- The matching VIPLite headers.

These vendor files are not redistributed here because their headers mark
them as proprietary. Obtain them from the SDK supplied for the board.

## Build

Build natively on the A733 board:

```bash
AWNN_SDK_DIR=/path/to/board_sdk/ai-sdk/examples/libawnn_viplite \
VIP_INCLUDE_DIR=/usr/local/include/viplite \
VIP_LIB_DIR=/usr/local/lib \
bash src/allwinner/build.sh
```

The build uses PiNozCam's logging shim so vendor example logging cannot write
into the stdout protocol stream. The output defaults to
`src/allwinner/nozcam_allwinner_daemon`; override it with `OUT=...`.

The AWNN API used here returns no execution status. Before every run the
daemon fills all expected output buffers with NaN sentinels and accepts the
result only when the vendor call overwrites every value with finite output.
An incomplete run therefore returns protocol status 3 instead of reusing the
previous frame.

## Run

```bash
./src/allwinner/nozcam_allwinner_daemon /path/to/model.nb
```

The plugin supplies dimensions, thresholds, CPU affinity and niceness. The
model is distributed separately in the A733 and T527 runtime Wheels and is not
stored in this repository.

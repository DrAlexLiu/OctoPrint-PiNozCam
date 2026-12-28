# Rockchip NPU daemon

`nozcam_rockchip_daemon.cpp` supports RK3566, RK3576 and RK3588. It uses the
Rockchip RKNN Runtime internally and implements the common
[`../PROTOCOL.md`](../PROTOCOL.md) contract.

The three SoCs use the same C++ source and executable. At startup the daemon
reads `/proc/device-tree/compatible`, selects the matching model from the
supplied directory, and applies a core mask only on chips that support one.
Each chip still requires its own `.rknn` model file.

The daemon hands the RGB canvas to the runtime as it is, uint8 in NHWC. The
runtime applies the mean, std, scale and zero point the `.rknn` was converted
with. Convert models for RGB input 0-255; do not widen the picture to float32
in the daemon (measured in
[`docs/native-npu.md`](../../docs/native-npu.md)).

A model may end before the sigmoid of its five score heads; the models in the
Wheels do. The daemon sees it from the output attributes (int8, and the lowest
number is well below 0), takes these heads as int8 and makes the scores from a
table.
The NPU computes a sigmoid in float16 or int8, where scores near 1 become
equal; only six boxes are kept, and small ones then push out the large box
that is the alarm. The start-up line on stderr ends with `scores=table` or
`scores=model`. Models with the sigmoid work as before.

## Requirements

- AArch64 Linux with a supported Rockchip NPU driver.
- A C++17 compiler.
- Rockchip's official `rknn_api.h`.
- A compatible `librknnrt.so`.

The header and library are vendor SDK components and are not redistributed in
this repository. Install the board's RKNN Runtime package or point the build
at an official SDK checkout.

## Build

On a board with the standard system paths:

```bash
bash src/rockchip/build.sh
```

With an unpacked SDK:

```bash
RKNN_INCLUDE_DIR=/path/to/rknn/include \
RKNN_LIB_DIR=/path/to/rknn/lib \
bash src/rockchip/build.sh
```

The output defaults to `src/rockchip/nozcam_rockchip_daemon`. Override it
with `OUT=/path/to/output`.

## Run

Pass either one exact model path or a directory containing one model per
supported chip:

```bash
./src/rockchip/nozcam_rockchip_daemon /path/to/nozcam-rk3588.rknn
./src/rockchip/nozcam_rockchip_daemon /path/to/model-directory
```

The plugin supplies the remaining dimensions, thresholds, CPU affinity and
niceness arguments. Do not write diagnostics to stdout; it is the binary
protocol channel. The daemon saves a dedicated protocol descriptor and
redirects ordinary stdout to stderr before RKNN initializes, so vendor log
lines cannot corrupt framed responses.

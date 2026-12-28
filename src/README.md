# Native inference daemons

PiNozCam launches one resident C++ daemon and communicates with it through
stdin/stdout. All backends implement the same protocol in
[`PROTOCOL.md`](PROTOCOL.md), so the Python plugin does not contain
backend-specific inference code.

Compiled runners and model files are release assets in platform-specific
runtime Wheels. They are intentionally not stored in this repository.

## Source layout

```text
src/
├── common/       shared decode, NMS and severity; the NPU daemons' request loop
├── executorch/   ARM/x86 CPU and AArch64 Vulkan GPU
├── pzcrop/       frame sharpness from a crop decode, linked into the daemons
├── rockchip/     RK3566, RK3576 and RK3588 NPU
├── allwinner/    A733 and T527 NPU
└── drobotics/    RDK X5 BPU
```

The Ascend 310B daemon is not released. Its source is only in the development
repository.

| Target | Source | Runtime dependency |
|---|---|---|
| Linux ARMHF/AArch64/x86_64 CPU | `executorch/nozcam_daemon.cpp` | ExecuTorch + XNNPACK |
| AArch64 Vulkan GPU | `executorch/nozcam_daemon.cpp` | ExecuTorch + Vulkan |
| Rockchip RK3566/RK3576/RK3588 NPU | `rockchip/nozcam_rockchip_daemon.cpp` | Rockchip RKNN Runtime |
| Allwinner A733 and T527 NPU | `allwinner/nozcam_allwinner_daemon.cpp` | Allwinner AWNN/VIPLite SDK |
| D-Robotics RDK X5 BPU | `drobotics/nozcam_drobotics_daemon.cpp` | libdnn |
| Ascend 310B NPU | not released, development repository only | CANN |

`common/nozcam_postprocess.cpp` and `.h` are compiled into every runner. The
NPU daemons also share `common/nozcam_vendor_daemon.cpp`, the start-up and
request loop, and their build scripts `common/build_vendor_common.sh`.

`pzcrop/` is not a daemon: it is the sharpness score of a camera frame from a
256x256 crop decode, bit-identical to Pillow, and the build of the static
libjpeg-turbo. The daemons link both; see [`pzcrop/README.md`](pzcrop/README.md).

## ExecuTorch CPU and Vulkan

The build helper relinks against an existing ExecuTorch build tree. Use
ExecuTorch v1.6.0 and apply
`patches/upsample_nearest2d_2x_fastpath.patch` before building ExecuTorch.
ARM CPU builds also apply the XNNPACK patches (`apply_xnnpack_patches.sh`).
A Vulkan build also needs `patches/q8ta_conv2d_pw_store_nvidia615.patch`
(an NVIDIA 615.71.09 shader miscompile makes int8 output constant without
it) and then the patches listed in `patches/vulkan/SERIES` (int8
cooperative-matrix convolutions and fusions, used automatically where the
GPU supports them, otherwise the stock path); `executorch/bootstrap_vulkan_*.sh`
apply them in that order. The full order is in
[`executorch/README.md`](executorch/README.md#patches). The codegen needs
Python 3.11 or newer (torch 2.15.0).

```bash
git clone --recursive --branch v1.6.0 \
  https://github.com/pytorch/executorch.git ~/executorch
cd ~/executorch
git apply /path/to/PiNozCam/src/executorch/patches/upsample_nearest2d_2x_fastpath.patch
# ARMHF / AArch64 CPU only:
/path/to/PiNozCam/src/executorch/apply_xnnpack_patches.sh ~/executorch
# Vulkan only:
git apply /path/to/PiNozCam/src/executorch/patches/q8ta_conv2d_pw_store_nvidia615.patch
grep -v -e '^#' -e '^$' /path/to/PiNozCam/src/executorch/patches/vulkan/SERIES |
  while read -r p; do
    git apply "/path/to/PiNozCam/src/executorch/patches/vulkan/$p"
  done
```

Configure and build ExecuTorch's `executor_runner` for the required target,
then point `ET_BUILD_DIR` at that populated CMake directory:

```bash
# ARMHF cross-build
ET_ROOT=~/executorch \
ET_BUILD_DIR=~/executorch/cmake-out-armhf \
bash src/executorch/build.sh armhf

# Native build on an AArch64 or x86_64 machine
ET_ROOT=~/executorch \
ET_BUILD_DIR=~/executorch/cmake-out-native \
bash src/executorch/build.sh native

# AArch64 Vulkan cross-build
ET_ROOT=~/executorch \
ET_BUILD_DIR=~/executorch/cmake-out-vulkan-aarch64 \
bash src/executorch/build.sh aarch64-vulkan
```

The result is `<ET_BUILD_DIR>/nozcam_daemon`. Rename it for the runtime
Wheel target during packaging; do not commit it here.

ARMHF, AArch64 and x86_64 are separate ELF executables built from the same
source. The CPU targets consume the same ExecuTorch CPU model file. Vulkan
uses its own ExecuTorch Vulkan model file.

## Rockchip and Allwinner

Each vendor backend has a self-contained build guide:

- [Rockchip NPU](rockchip/README.md)
- [Allwinner A733 and T527 NPU](allwinner/README.md)

Those builds require the vendor SDK and runtime already installed or supplied
through environment variables. The vendor headers and libraries are not
redistributed here.

## Runtime models (per-platform map)

Which model each runtime Wheel ships is pinned in
[`runtime/models.json`](runtime/models.json), the one source of truth for
local and CI builds. All files are one network ("mix") in three sizes: ARM CPUs
run it at 640x384, or at 640x352 where every core is a Cortex-A53; x86, macOS,
GPU and NPU targets run it at 1280x736. The daemons read the canvas from the
model, so no daemon or plugin setting changes with it.

| Runtime target (packager) | File in the Wheel | Model | Canvas | SHA-256 |
| --- | --- | --- | --- | --- |
| `armhf`, `aarch64` (ARM CPU, standard class: `pinozcam-runtime`) | `nozcam-cpu.pte` | mix 640x384, wpad stem (every board not below, Pi 5 in 32-bit mode) | 640x384 | `b9d10aaf…` |
| `aarch64_sdot` (`pinozcam-runtime-sdot`) | `nozcam-cpu.pte` | mix 640x384 with wino8, 16 layers, wpad stem (all Cortex-A55 / A76 / A78 / A78AE: Pi 5, Orin CPU, RK3588, RK3566) | 640x384 | `eb6a1b7a…` |
| `armhf_a72`, `aarch64_a72` (`pinozcam-runtime-a72`) | `nozcam-cpu.pte` | mix 640x384, full Winograd + res2 (43 layers), wpad stem (Cortex-A72: Pi 4, CM4) | 640x384 | `04d6d0b3…` |
| `armhf_a53`, `aarch64_a53` (`pinozcam-runtime-a53`) | `nozcam-cpu.pte` | mix 640x352, full Winograd + res2 (43 layers), wpad stem (all Cortex-A53: Pi 3, Orange Pi Zero 2) | 640x352 | `58c2b8d8…` |
| `armhf_lowmem`, `aarch64_lowmem` (`pinozcam-runtime-lowmem`) | `nozcam-cpu.pte` | mix 640x352, r5f5 + res2 Winograd (39 layers), wpad stem (MemTotal < 768 MiB: Zero 2 W) | 640x352 | `e7bd381f…` |
| `x86_64`, `macos_arm64` (CPU) | `nozcam-cpu.pte` | mix 1280x736 int8 (XNNPACK), s2dp stem | 1280x736 | `ebb70b0e…` |
| `macos_arm64` | `nozcam-coreml.pte` | mix 1280x736 CoreML W8A8 | 1280x736 | `c6765be0…` |
| `vulkan` (aarch64, Jetson), `vulkan_x86_64` | `nozcam-gpu.pte` | mix 1280x736 Vulkan int8 | 1280x736 | `279a33a3…` |
| `rknn3566` | `nozcam-rk3566.rknn` | mix 1280x736 RKNN int8, ends before the sigmoid | 1280x736 | `ab8d2ed8…` |
| `rknn3588` | `nozcam-rk3588.rknn` | mix 1280x736 RKNN int8, ends before the sigmoid | 1280x736 | `a43a5ccc…` |
| `rknn3576` | `nozcam-rk3576.rknn` | mix 1280x736 RKNN int8, ends before the sigmoid (simulated, no board yet) | 1280x736 | `58676710…` |
| `bpu_x5` | `nozcam-x5.bin` | mix 1280x736 BPU int8 | 1280x736 | `d4db46e4…` |
| `acl` (Ascend 310B4) | `nozcam-ascend310b.om` | mix 1280x736 Ascend int8 | 1280x736 | `7bbe7981…` |
| `awnn` (A733) | `nozcam-a733.nb` | mix 1280x736 NBG int8 (simulated, no board yet) | 1280x736 | `7edab445…` |
| `awnnt527` (T527) | `nozcam-t527.nb` | mix 1280x736 NBG int8 (simulated, no board yet) | 1280x736 | `211bfe09…` |
| `vulkan`, `rknn3566`, `rknn3588`, `awnn`, `awnnt527`, `bpu_x5`, `acl` | `nozcam-cpu.pte` (CPU fallback) | mix 640x384 with wino8: the `aarch64_sdot` model (their boards have SDOT cores) | 640x384 | `eb6a1b7a…` |
| `rknn3576` | `nozcam-cpu.pte` (CPU fallback) | mix 640x384, full Winograd + res2: the `aarch64_a72` model (Cortex-A72 + A53) | 640x384 | `04d6d0b3…` |
| `vulkan_x86_64` | `nozcam-cpu.pte` (CPU fallback) | mix 1280x736 int8 (XNNPACK), s2dp stem | 1280x736 | `ebb70b0e…` |

How the files are made: `tools/model_export` (CPU, Vulkan, Core ML) and
`tools/model_export/mix_npu` (NPU), in the development repository only. The
detector was trained on BGR pictures and the daemons feed RGB; every mix file
has that channel flip folded into its first layer. The `.rknn` files end before
the sigmoid and need a daemon that knows it
([`rockchip/README.md`](rockchip/README.md)).

Every Wheel ships exactly one CPU model, `nozcam-cpu.pte`. The CPU-only ARM
boards come in board classes (`pinozcam/cpu_class.py`): on boards whose
cores are all Cortex-A53 / A72 without SDOT, memory first (lowmem below
768 MiB or unknown), then core type (a53 when every core is an A53, a72
otherwise); then, on aarch64 only, sdot when every core is a Cortex-A55, A76,
A78 or A78AE reporting SDOT (the wino8 operator), of one type or mixed as on
an RK3588; every other board, and any doubt, is standard. `setup.py`
decides the class when the plugin is installed and depends on that class's
Wheel only; the plugin decides again at start with the same functions and,
if only another class's runtime is installed (an SD card moved to another
board), says "AI cannot start" and asks for a reinstall. One exception:
an sdot board whose sdot Wheel is not installed yet runs the standard
Wheel it had before (`cpu_class.runtime_classes`), chosen before the
start. There is no CPU model setting and no CPU-to-CPU fallback.

### The camera's JPEG

Every daemon of every target takes the camera's JPEG (`INFER_JPEG`) and scores
the frames (the sampling channel); there is no switch, in the build, in the
Wheel or in the plugin. `INFO` announces both, because an older runtime Wheel
has neither and still has to work: the plugin then decodes and scores with
Pillow and says so in its status, as it does after a failure
([PROTOCOL.md](PROTOCOL.md), "When the host decodes in Python").

### Local builds

`src/runtime/models.py` fetches and verifies a target's models; both
packagers verify every model against `models.json` too. With
`PINOZCAM_LOCAL_MODELS` (or `--local-models`) set to a directory holding the
manifest's model keys as file names (`python3 src/runtime/models.py sums`
prints the expected `SHA256SUMS`), the packagers take the models from there
instead of `ARTIFACT_ROOT/models`:

```bash
export PINOZCAM_LOCAL_MODELS=/path/to/localbuild-models
python3 src/runtime/models.py list --target aarch64_a53
for target in aarch64 aarch64_a72 aarch64_a53 aarch64_lowmem aarch64_sdot; do
  python3 src/runtime/package_cpu_runtime.py --target "$target" \
    --artifact-root runtime-artifacts --output dist \
    --version 1.1.2rc1+local1 --revision "$(git rev-parse HEAD)"
done
python3 src/runtime/package_accelerator_runtime.py --target bpu_x5 \
  --artifact-root runtime-artifacts --output dist \
  --version 1.1.2rc1+local1 --revision "$(git rev-parse HEAD)"
```

`ARTIFACT_ROOT/bin` still has to hold the daemons. Give local Wheels a PEP 440
local version label (`1.1.2rc1+local1`): the plugin's
`pinozcam-runtime==1.1.2rc1` requirement accepts it, and it can never be
mistaken for a CI-built release. Local Wheels are for board tests only;
released Wheels come from CI with models pinned on Hugging Face.

`PINOZCAM_LOCAL_FRAMES` does the same for the 34-frame check's canvas
archives (`src/runtime/frames34.py fetch --local`, see
[`docs/maintainers/runtime-ci.md`](../docs/maintainers/runtime-ci.md)). Both variables are refused
in CI (`GITHUB_ACTIONS=true`).

## Running a daemon

All runners accept the same common arguments:

```text
runner MODEL [width height score_threshold area_threshold] [cpus nice]
```

The plugin normally supplies these arguments and owns the pipes. `MODEL` is
backend-specific (`.pte`, `.rknn` or `.nb`), but the bytes exchanged with the
plugin are defined only by `PROTOCOL.md`.

## Verification

The tests are in the development repository. They compare the shared
postprocessor with an independent C++ implementation, and the protocol with
fake daemons in Python.

Release builds should also complete a real `PING`, `INFO` and one inference on
every target board before packaging. `executorch/smoke_test.py` does this with
any daemon.

## Licensing

PiNozCam's native source is AGPL-3.0-only. Dependency notices are in
`../THIRD_PARTY_LICENSES/`. ExecuTorch, XNNPACK, libjpeg-turbo and the other
linked components retain their own licenses; the scoring and resizing code is
ported from Pillow, and the box decoding from NVIDIA's retinanet-examples. This software is based in part on the work of the
Independent JPEG Group. Rockchip and Allwinner SDK files must be obtained under
their vendor terms and are not part of this source tree.

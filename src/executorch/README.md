# ExecuTorch CPU and Vulkan daemon

`nozcam_daemon.cpp` is shared by the following runtime targets:

- Linux ARMHF CPU with XNNPACK.
- Linux AArch64 CPU with XNNPACK.
- Linux x86_64 CPU with XNNPACK.
- Linux AArch64 GPU with the Vulkan delegate.

These targets use the same source and PiNozCam wire protocol, but each CPU
ABI needs its own executable. Vulkan also needs a separately exported
Vulkan `.pte` model; it is not interchangeable with the CPU `.pte`.

## Requirements

- ExecuTorch v1.6.0 (commit `4776f71b6f0daa5dfc7d758d5836fc1cc0d40154`,
  XNNPACK submodule `92a7ad501b9516f9fecae119e0146dd1f58e54c1`) configured
  for the target architecture and backend, with PiNozCam's patches applied
  (see [Patches](#patches)). The `bootstrap_*.sh` scripts clone, check,
  patch and build exactly this release.
- Python 3.11 or newer for the ExecuTorch codegen venv (torch 2.15.0). On a
  host whose `python3` is older (Ubuntu 22.04 has 3.10), set
  `CODEGEN_PYTHON=/path/to/python3.12`; the CI jobs on ubuntu-22.04 pass the
  interpreter that `actions/setup-python` installs.
- A C++17 compiler or cross-compiler for that target.

## Patches

The bootstraps apply these with `git apply`, in this order, before building
ExecuTorch. A patch that is already applied is skipped, so re-running a
bootstrap is safe; a patch that neither applies nor is already applied stops
the build.

| Order | Patch | Targets | Purpose |
|---|---|---|---|
| 1 | `patches/upsample_nearest2d_2x_fastpath.patch` | all | Exact-2x fast path in the portable `upsample_nearest2d` kernel (the FPN upsamples). Not upstream in 1.6.0. |
| 2 | `patches/xnnpack/*`, in `patches/xnnpack/SERIES` order (`apply_xnnpack_patches.sh`) | ARMHF and AArch64 CPU | Work tiling and equivalent kernels only; outputs are unchanged (see [below](#xnnpack-patches)). |
| 2 | `patches/q8ta_conv2d_pw_store_nvidia615.patch` (V6) | Vulkan | NVIDIA driver 615.71.09 miscompiles the store loop of the int8 1x1 convolution shader, and every int8 model then gives one constant result. |
| 3 | `patches/vulkan/*`, in `patches/vulkan/SERIES` order | Vulkan | INT8 cooperative-matrix convolutions and load-time fusions (0001-0004, see [below](#vulkan-int8-cooperative-matrix-patches)). Devices without what they need run the stock ExecuTorch Vulkan path plus V6. |

### XNNPACK patches

| Patch | Active on | What it does |
|---|---|---|
| `0001-pinozcam-a3-shared-l2-nc-cap.patch` (A3) | boards whose last-level cache is a shared L2 (Cortex-A53/A72) | Caps the GEMM nc tile so the weight slices the threads use at once fit in half of the L2. |
| `0002-pinozcam-a2-fc-c4s2-cortex-a72.patch` (A2) | Cortex-A72, 32-bit | FC-only qs8-qc8w config with the 2x8c4s2 NEONv8 MLAL kernels. |
| `0003-pinozcam-a2b-a72-igemm-c4s2.patch` (A2b) | Cortex-A72, 32-bit | The base qs8-qc8w config (GEMM and IGEMM, so the convolutions too) uses the 1x8c4s2 / 2x8c4s2 kernels instead of c2s4. |
| `0004-pinozcam-a4-smallk-conv-a72.patch` (A4) | Cortex-A72, 32-bit | A convolution whose input channels per group are at most half of the kernel's k block (the 3-channel 7x7 stem) uses the kr=1 aarch32 assembly kernels instead of padding 3 channels to 8. CM4 stem 119.5 -> 53.8 ms. |
| `0005-pinozcam-a5-conv-column-view.patch` (A5) | every ARM CPU, only for convolutions with at most 4 input channels and no left/right padding | "Column view": such a convolution runs as an IGEMM with kernel width 1 over kernel_width * Cin channels, the input pixel stride staying Cin, because in NHWC one kernel row's inputs and OHWI weights are contiguous. A 7x7 stem then needs 7 indirection pointers per output pixel instead of 49, and the K loop sees 21 values instead of 3 padded to the k block. Only models that pad the stem input themselves ("wpad" exports) qualify; every other model keeps its padded stem and is unaffected. |

Each patch is made with `git format-patch` on top of all earlier ones, so
they share context lines; the helper therefore works out how many leading
patches a tree already has (on a scratch copy of the touched files) and
applies the rest. Every patch keeps the same products, sums and
requantization, so the outputs stay byte-identical; a kernel that is not
compiled in or not selected on a CPU leaves that CPU unchanged. A test in the
development repository checks the patch format, runs the helper on the pinned
commit and compares the touched files with recorded digests.

The ARMHF bootstrap also builds ExecuTorch, XNNPACK and the daemon with
`-mtune=cortex-a72`. It changes only instruction scheduling, so the binary
still runs on every ARMv7 NEON core. With A2b and A4 a CM4 (Cortex-A72,
32-bit) frame of the a72 model went from about 1190 ms to about 1100 ms
(-7.5%), byte-identical over 34 frames; Cortex-A53 boards (Zero 2 W) are
unchanged.

### Vulkan INT8 cooperative-matrix patches

`patches/vulkan/0001` to `0004` replace the stock int8 convolution shaders
with cooperative-matrix (tensor core) routes and fuse neighbouring int8 ops
when the graph is built. With a 1280x736 detector they cut a Jetson Orin Nano
frame from about 850 ms to about 92 ms and an RTX 5090 frame from 12.0 ms to
4.3 ms; the outputs are byte-identical to the stock path.

| Patch | What it does |
|---|---|
| `0001-vulkan-int8-coopmat-device-capabilities.patch` | vk_api: enables `VK_KHR_vulkan_memory_model` when the device has it, keeps the full cooperative-matrix property list, adds `max_compute_shared_memory_size()`, an `int8_cooperative_matrix` capability override for tests, and full-subgroup pipelines for shaders with a required subgroup size. |
| `0002-vulkan-q8ta-conv2d-coopmat-routes.patch` | New routes in front of the stock q8ta convolutions (implicit GEMM for the im2col convolutions, 1x1, the 3-channel 7x7 stem, 1x1 + q8ta_add epilogue), the device gate, per-device tile rules and a one-off probe of the driver's q8ta_add evaluation order. |
| `0003-vulkan-q8ta-load-time-fusions.patch` | VulkanBackend fusion pass: int8 max pool, 1x1 + residual add, FPN lateral 1x1 + 2x upsample add, clone + 1x1, input subtract + quantize. |
| `0004-vulkan-q8ta-coopmat-tests.patch` | `backends/vulkan/test/custom_ops/q8ta_conv2d_coopmat_test.cpp` and its BUCK target: every route and fusion against the stock path, bit for bit, plus the fallbacks. Not part of the daemon build. |

- **Gate.** A route runs only when the device has `VK_KHR_cooperative_matrix`
  with a 16x16x32 SINT8 x SINT8 -> SINT32 subgroup configuration, a required
  subgroup size of 32 with full subgroups, the Vulkan memory model and enough
  shared memory. Every condition is checked before the graph is touched;
  otherwise the stock code runs unchanged (lavapipe, older GPUs).
- **No switch.** There is no environment variable or setting: the routes and
  fusions are used wherever the device and the operands meet their
  conditions, and the stock ExecuTorch path runs everywhere else. The
  `int8_cooperative_matrix` capability override is a C++ test hook only
  (the 0004 test builds its stock reference with it); the daemon never sets
  it.
- **Shader compiler.** The shaders need a glslc with `GL_KHR_cooperative_matrix`
  and the Vulkan memory model. Both Vulkan bootstraps build shaderc v2025.3,
  which has them; Ubuntu's shaderc 2023.8 does not.
- **First start.** The cooperative-matrix pipelines take longer to compile
  than the stock ones. With an empty driver shader cache the first model load
  on an Orin Nano takes about 14.5 s (stock: 2.5 s); after that the driver's
  cache in the user's home directory brings it back to about 0.6 s. The
  plugin's start deadline (`START_TIMEOUT`, 120 s) covers it.
- **Licence.** All code in these patches was written for PiNozCam; nothing is
  derived from ncnn or any other third-party kernel. New files carry the
  BSD-style header that refers to the ExecuTorch LICENSE, the licence of the
  files they extend (`THIRD_PARTY_LICENSES/ExecuTorch.LICENSE`).

### Adding a Vulkan patch

Put the patch file in `patches/vulkan/` and add its name to
`patches/vulkan/SERIES`; both `bootstrap_vulkan_*.sh` read that list and
apply it after upsample and V6. Generate each patch with `git diff` at the
ExecuTorch root of a v1.6.0 checkout that already has upsample, V6 and every
earlier `SERIES` entry applied (paths `a/backends/vulkan/...`), so that it
applies on top of them. A patch that changes which kernels run must keep the
stock path as the fallback on devices that lack what it needs.
A test in the development repository checks that every file in
`patches/vulkan/` is listed exactly once and that both bootstraps read the list
after the two fixed patches.

### Moving to another ExecuTorch release

Change `ET_TAG`, `ET_COMMIT` and `TORCH_VERSION` in all six bootstraps,
`XNNPACK_COMMIT` in `apply_xnnpack_patches.sh` and the `SERIES` headers, and
the expected values in the tests of the development repository. Regenerate
each patch against the new tree under the same file name. From 1.3.1 to
1.6.0 only the line offsets changed, and the V6 shader moved to
`glsl/convolution/conv2d/q8ta/`; the patch bodies did not change.

The build helper relinks PiNozCam against an existing ExecuTorch CMake build
tree. It does not configure ExecuTorch or delete an existing build tree.

## Build

From the repository root:

```bash
# ARMHF cross-build
ET_ROOT=~/executorch \
ET_BUILD_DIR=~/executorch/cmake-out-armhf \
bash src/executorch/build.sh armhf

# Native AArch64 or x86_64 CPU build (run on the target architecture)
ET_ROOT=~/executorch \
ET_BUILD_DIR=~/executorch/cmake-out-native \
bash src/executorch/build.sh native

# AArch64 Vulkan cross-build
ET_ROOT=~/executorch \
ET_BUILD_DIR=~/executorch/cmake-out-vulkan-aarch64 \
bash src/executorch/build.sh aarch64-vulkan
```

The output is `<ET_BUILD_DIR>/nozcam_daemon`. Packaging assigns the final
runtime filename; the compiled file is not committed to this repository.
`NOZCAM_DAEMON_OUT` and `NOZCAM_OBJ_DIR` redirect the executable and its
objects elsewhere; the ExecuTorch build directory itself is then only read.

`NOZCAM_WINOGRAD=1` also compiles the int8 Winograd operator in
[`winograd/`](winograd/README.md) into the daemon (ARM CPU targets only).
Such a daemon runs the plain 640x384 model and every Winograd board-class model
(the `nozcam-cpu.pte` of the `_a72`, `_a53` and `_lowmem` runtime Wheels); a
plain daemon cannot load the Winograd models. `bootstrap_armhf_cpu.sh` and
`bootstrap_aarch64_cpu.sh` build with it unless `NOZCAM_WINOGRAD=0`. The
script links exactly the objects it compiled in that run and checks that the
operator's registration is present if and only if it was requested.

Every daemon decodes the camera's JPEG and fits it to the model canvas itself,
byte for byte as Pillow does (command 5, `INFER_JPEG`, `src/PROTOCOL.md`).
`NOZCAM_JPEG_KIT=<dir>` is required for it: the static link kit
`src/pzcrop/build.sh` writes for the same target
(`<artifacts>/link/pzcrop-<target>`: libjpeg-turbo and `pzcrop.o`). The six
bootstraps build it themselves; the x86-64 ones need `nasm`. A tool in the
development repository compares a daemon with Pillow on real pictures.

It also serves the sampling channel (`src/PROTOCOL.md`): its `pz-score` thread
scores camera frames while the model runs.

### GPU daemons

For `bootstrap_vulkan_aarch64.sh`, `bootstrap_vulkan_x86_64.sh` and
`bootstrap_macos_arm64.sh` (Core ML and CPU in one daemon), what a GPU changes:

- Only the model runs on the GPU. The JPEG is decoded and fitted by the
  daemon's main thread, which is bound to the AI CPUs before the driver is
  loaded, so the driver's own threads stay on them as well. macOS cannot pin
  threads: `affinity_mode` is `unavailable`, and the system places them.
- The Vulkan delegate throws when a driver call fails. The daemon answers it
  as a failure of the model (status 3, `backend`), or gives it as the reason
  for not starting; the host then restarts the daemon, or falls back to the
  CPU daemon, which has its own canvas and announces its own capabilities.
- Vulkan daemons are linked dynamically. libjpeg-turbo adds no library; on
  x86-64 it names the program interpreter in `NEEDED` (`__tls_get_addr`), and
  the scoring thread avoids `std::condition_variable::wait()`, which GCC 12's
  libstdc++ would turn into a requirement of `GLIBCXX_3.4.30`.

For AArch64 CPU releases, prefer a native build on an AArch64 board. The
known x86 cross-build sysroot contains an absolute-path `libm.a` linker
script and is not a reproducible release path.

## Run

```bash
./nozcam_daemon /path/to/model.pte
```

The plugin normally supplies the dimensions, thresholds, CPU affinity and
niceness arguments. See [`../PROTOCOL.md`](../PROTOCOL.md) for stdin/stdout
framing and response fields.

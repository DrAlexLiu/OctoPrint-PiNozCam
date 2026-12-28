# macOS runtime CI

`build-macos-runtime.yml` builds the Apple silicon Wheel on GitHub's Apple
silicon machines. The Linux machines cannot build it: macOS has another program
format (Mach-O), no static system library, and other linker options. So this
target has its own
[`bootstrap_macos_arm64.sh`](../../src/executorch/bootstrap_macos_arm64.sh) and
[`build_macos.sh`](../../src/executorch/build_macos.sh).

## One program, two models

- `nozcam-coreml.pte` runs on the Apple Neural Engine through CoreML.
- `nozcam-cpu.pte` is the fallback. It is the same file as the CPU model of the
  x86-64 Wheel.

Both models come from the same weights. The program contains CoreML **and**
XNNPACK, so the fallback changes only the model. Every other accelerator Wheel
has a second program for the CPU. The model digests are in
`src/runtime/models.json`.

## The oldest macOS

The tag of the Wheel is `macosx_14_0_arm64`, so it installs on macOS 14 and later.
The build must make the program for the same version. The workflow runs on
`macos-15`, and without a setting the program takes the version of the build
machine. So `bootstrap_macos_arm64.sh` sets `MACOSX_DEPLOYMENT_TARGET` for
everything that it compiles. The workflow stops when the program in the Wheel (`otool -l`, `minos`)
needs a newer macOS than the tag says.

The workflow also checks what `auditwheel` checks on Linux: the program links only
parts of macOS. It must also contain CoreML.

## What is different from Linux

- **No CPU pinning.** macOS has no `sched_setaffinity`. The program reports that
  it cannot pin its threads. The plugin does not treat this as an error.
- **Other link options.** There is no `-static`, no `-z noexecstack` and no
  `--whole-archive` (Apple has `-force_load` for each archive).
- **`torchgen` must be installed before CMake configures.** CMake stores its path at
  that moment. If `torchgen` comes later, the build fails much later with a
  missing `/packaged/ATen/native/native_functions.yaml`.
- **Packaging needs a virtual environment.** The Python of these machines refuses
  `pip install` into itself (PEP 668).

## Why the Apple GPU is not used

One machine, one model (that of 1.1.0), each CoreML setting:

| CoreML may use | Median time |
| --- | ---: |
| CPU only | 57.31 ms |
| CPU and GPU | 59.32 ms |
| CPU and Neural Engine | 9.22 ms |
| everything | 9.06 ms |

The GPU does not help. The Neural Engine does, and only CoreML can use it.

# How a runtime is chosen

The source archive of the plugin holds no native program and no model. `setup.py`
looks at the board and adds one runtime package as a dependency. pip then
installs both. This page describes how `setup.py` selects the package. The guide
for users is [Install, update, remove](../octoprint/install.md).

## Names

- **Runtime distribution**: a versioned package such as
  `pinozcam-runtime-rknn3588`.
- **Runner** or **daemon**: the native program in it. It speaks a binary
  protocol over stdin and stdout ([`src/PROTOCOL.md`](../../src/PROTOCOL.md)).
- **Model**: the model file for that program, in the same package.

## The runtimes

| Machine | Runtime distribution | Contents |
| --- | --- | --- |
| x86-64, and every ARM CPU without a class below | `pinozcam-runtime` | CPU program and model |
| Apple silicon Mac | `pinozcam-runtime` | one program for CoreML and CPU, a model for each |
| ARM, every core a Cortex-A72 or A53, at least one A72 (Raspberry Pi 4) | `pinozcam-runtime-a72` | CPU program and Winograd model |
| ARM, every core a Cortex-A53 (Raspberry Pi 3) | `pinozcam-runtime-a53` | CPU program and Winograd model |
| The same two with less than 768 MiB (Zero 2 W) | `pinozcam-runtime-lowmem` | CPU program and Winograd model with less memory |
| 64-bit ARM, every core a Cortex-A55, A76, A78 or A78AE (Raspberry Pi 5) | `pinozcam-runtime-sdot` | CPU program and `wino8` model |
| Vulkan on a Jetson or on an x86-64 PC with a GPU | `pinozcam-runtime-gpu` | Vulkan program and model, CPU fallback |
| RK3566, RK3576, RK3588 | `pinozcam-runtime-rknn3566`, `-rknn3576`, `-rknn3588` | RKNN program and model, CPU fallback |
| Allwinner A733, T527 | `pinozcam-runtime-a733`, `-t527` | AWNN program and model, CPU fallback |
| RDK X5 | `pinozcam-runtime-rdkx5` | BPU program and model, CPU fallback |

The board classes and their measurements are in
[`pinozcam/cpu_class.py`](../../pinozcam/cpu_class.py).

## The rule

`install_target` in `pinozcam/cpu_class.py` is one function without side effects.
`setup.py` calls it with its own hardware probes to select the dependency. The
plugin calls it with the same probes at start. So both name the same runtime.

1. The Python interpreter decides between 32 and 64 bit. A 32-bit system gets an
   ARMHF runtime even on a 64-bit kernel.
2. An accelerator runtime needs the chip **and** the library of the vendor on the
   board. Without the library the board gets the CPU runtime of its class. For
   example, an RDK X5 without `libdnn.so` is a CPU board. The tab then says that
   the `hobot-dnn` package is missing.
3. Rockchip is the exception. When its NPU driver runs, the board gets the NPU
   runtime, and the plugin downloads a missing `librknnrt.so` from Rockchip when
   OctoPrint starts ([details](../rockchip-npu.md#the-library-librknnrtso)). `setup.py`
   downloads nothing, and no Wheel contains that library. If the
   device tree switches the NPU off, the board gets the CPU runtime.
4. The GPU runtime also needs glibc 2.35, because the tag of its Wheels is
   `manylinux_2_35`. On an older system (JetPack 5, Ubuntu 20.04, Debian 11) pip
   refuses these Wheels. So `setup.py` selects the CPU runtime there.
5. Huawei's Ascend NPU has no released runtime. `setup.py` prints one line about
   it and takes the CPU runtime of the board's class.
6. On an unknown machine `setup.py` stops with an error and installs nothing.

A CPU board has exactly one CPU model, without a fallback to another CPU model.

## At start

The CPU backend uses the first installed runtime of this list:

1. the target that `setup.py` would install now;
2. the accelerator runtime of this chip, because it also holds the CPU model of
   the board. The plugin needs it when somebody removed the vendor library, or when
   the accelerator does not start or fails on every picture. A container can hide
   the device tree. The plugin then takes the RKNN or RDK X5 runtime that is
   installed;
3. the CPU runtime of this board's class.

The plugin does not use the runtime of another class, for example after an SD card
moved to another board. The AI then does not start, and the message asks for a
reinstall. One exception: a board of the `sdot` class also runs the standard
runtime of an older installation. If nothing is installed, the error names the
package of step 1.

A runtime counts as installed when it imports with an `__init__.py` and its
`TARGET` is the expected one. A folder that pip left behind does not count.

## Where pip gets it

The version is always exactly the version of the plugin. `pinozcam-runtime` and
`pinozcam-runtime-gpu` come from PyPI. All others come from the GitHub Release of
that version ([list](releasing.md#what-a-release-contains)). PyPI must have the
version before you publish the release
([order](releasing.md#5-the-stable-version)).

# NPU boards: what runs and what was tested

[← Back to README](../README.md)

This page shows how well each NPU was tested in version 1.1.2. It also helps
people who build the programs themselves.

To set up an NPU, read one of these pages first:

- [Rockchip NPU setup](rockchip-npu.md) for RK3566, RK3576 and RK3588
- [Allwinner NPU setup](allwinner-npu.md) for A733 and T527

**D-Robotics RDK X5:** you do nothing. The NPU of this board has the name BPU. It
needs the library `libdnn.so`, which is a part of the RDK system. If the tab says
that this library is missing, install the package `hobot-dnn` of the RDK system.
Then install PiNozCam again.

## Targets

A "target" is the PiNozCam package for one chip. Every NPU uses the larger AI
model with a picture of 1280x736. The time is for one check with the models of
version 1.1.2: from the JPEG picture of the camera to the boxes.

| target | vendor runtime | canvas | tested on |
|---|---|---|---|
| `rknn3566` | RKNN | 1280x736 | Orange Pi 3B, NPU at 600 MHz: 0.7 to 0.8 s. Radxa Zero 3, NPU at 900 MHz: 0.57 s |
| `rknn3576` | RKNN | 1280x736 | **not tested on real hardware** |
| `rknn3588` | RKNN | 1280x736 | LubanCat-4: 0.13 s |
| `awnn` | AWNN, VIPLite v2.0 | 1280x736 | **not tested on real hardware** (A733) |
| `awnnt527` | AWNN, VIPLite v1.13 | 1280x736 | **not tested on real hardware** (T527) |
| `bpu_x5` | libdnn | 1280x736 | RDK X5: 0.25 s |
| `acl` | CANN | 1280x736 | not released: there is no package for the Ascend 310B |

For the three targets without a hardware test, the model ran only in the simulator
of the chip maker.

## How the programs work

- **One program for each chip maker,** and two for Allwinner. A program loads the
  model, gets pictures on its standard input and answers with boxes on its standard
  output. The rules are in
  [`src/PROTOCOL.md`](https://github.com/DrAlexLiu/OctoPrint-PiNozCam/blob/master/src/PROTOCOL.md).
- **The JPEG of the camera goes in without a change.** The program unpacks it, fits
  it to the model, and measures its sharpness, so that the AI gets a sharp picture.
  Python does this only if the program cannot read the pictures of the camera.
- **CPU cores.** The program uses the cores that **CPU Cores Used** allows. One more
  core measures the sharpness. This setting does not limit the NPU.
- **If the NPU fails** and **Compute Backend** is **Auto**, PiNozCam starts the CPU
  program of the same package, with a smaller model.
- **The picture size** comes from the model file.

### The picture goes in as bytes (RKNN)

The Rockchip program gives the picture to the library as bytes (uint8, NHWC). The
library does the rest with the mean, scale and zero point from the `.rknn` file. A
model must accept RGB values from 0 to 255.

On an RK3566, a check with bytes is about 14% faster than with float32 and gives
the same results. No other chip was measured.

## Checking a target on its board

You can test a board that the table shows as not tested:

1. Set up the driver and the library with the guide of the chip maker above.
2. Install PiNozCam and restart OctoPrint.
3. Find the line `Inference backend ready` in `octoprint.log`. It must name the
   program of your chip, for example `nozcam_daemon.rknn.aarch64`.
4. Open **Settings → PiNozCam → AI Detection** and press **Test** beside
   **Speed Test**. Write down the time. The answer must not say **Ran on the CPU**.
5. Start a print with **Alert only**. The PiNozCam tab must show **AI watching**, and
   an NPU in the line with the time.
6. Hold a picture of a failed print in front of the camera. The tab must show boxes.
7. Tell us the result on
   [GitHub](https://github.com/DrAlexLiu/OctoPrint-PiNozCam/issues): the board, its
   system, the version of PiNozCam and the time.

If you build a program yourself, start with the page for your chip under
[`src/`](https://github.com/DrAlexLiu/OctoPrint-PiNozCam/tree/master/src). You must
build it with the JPEG kit (`NOZCAM_JPEG_KIT`), or the build stops.

# PiNozCam for OctoPrint: install, update, remove

[← Back to README](../../README.md)

## Before you start

- You need one of the [supported platforms](../../README.md#-supported-platforms),
  with Python 3.7 or newer.
- You need OctoPrint 1.8 or newer. This version was tested with 1.8.7, 1.11.8
  and 2.0.3.
- The GPU of a Jetson or of a PC needs glibc 2.35 or newer: JetPack 6, Ubuntu
  22.04 or Debian 12. On an older system PiNozCam uses the CPU.
- A camera must work in OctoPrint.
- The board needs the internet. The installer downloads a package of some tens
  of MB.
- If your board has an NPU, read its page first: [Rockchip](../rockchip-npu.md),
  [Allwinner](../allwinner-npu.md) or [the other NPU boards](../native-npu.md).

## Install

1. In OctoPrint, open **Settings → Plugin Manager → Get More**. Look for
   **PiNozCam** and press **Install**. Or enter the address from the
   [README](../../README.md#-install) under "from URL".
2. Wait. The installer downloads the one package that fits your board. It
   contains the AI program and its AI model.
3. Restart OctoPrint when it asks for it.
4. Follow the wizard. Select the sensitivity and what happens at a failure.
   Start with **Alert only**.

Then:

- Open the **PiNozCam** tab. It shows the camera and the state of the AI. The AI
  runs only during a print.
- Open **Settings → PiNozCam → AI Detection → Performance** and press **Test**
  beside **Speed Test**. PiNozCam does one check and shows the time.
- Connect your phone, your browser or Home Assistant:
  [Telegram, Discord, browser and webhook](../notifications.md).
- Look at all [settings](settings.md).

## Update

OctoPrint offers a new version in its **Software Update**. The update also
replaces the package for your board. Your settings stay.

- If you have a release candidate, OctoPrint also offers newer release
  candidates.
- If you use Remote Control, open **Settings → PiNozCam → Remote Control** after
  an update. Press **Update gateway** if the page shows this button.
- If you move the SD card to another type of board, install PiNozCam again there.
  The package of the old board does not fit, and the tab says so.
- An update from version 1.1.1 or older can leave an old package of about 42 MB.
  This occurs on ARM boards without an NPU, such as a Raspberry Pi. On OctoPi,
  this command shows your packages:
  `~/oprint/bin/python -m pip list | grep pinozcam-runtime`. If it shows
  `pinozcam-runtime` and one more package, you can remove the old package:
  `~/oprint/bin/python -m pip uninstall -y pinozcam-runtime`.

## When the AI model is damaged

An SD card can damage a file after months or years. A damaged AI model can miss
failures without an error. So PiNozCam checks the AI program and the AI models each
time OctoPrint starts. A damaged file does not run.

PiNozCam repairs this itself:

- It downloads the package for your board again, from the place of the installation:
  PyPI or the GitHub release. This is 30 to 80 MB. The **PiNozCam** tab shows it.
- Until then the CPU does the checks if only the NPU or GPU file is damaged and
  **Compute Backend** is **Auto**. The NPU or GPU works again the next time detection
  starts.
- If the CPU file is damaged on a board without an NPU or GPU, or the file for the
  **Compute Backend** that you chose, the AI cannot start.
  Nobody watches the print. The AI starts by itself after the repair.

If the repair does not work, the tab shows the reason:

- **No server:** make sure that the board has internet. PiNozCam tries again after 1
  minute, 10 minutes, 1 hour and 6 hours, and at the next start of OctoPrint.
- **The disk is full:** delete files that you do not need, then restart the board.
- **The new files are damaged too:** the SD card can be worn out. Use a new one.
- **Another reason:** install the package by hand. These commands are for OctoPi:

  1. Show the name of your package:
     `~/oprint/bin/python -m pip list | grep pinozcam-runtime`
  2. Remove it. Use the name from step 1:
     `~/oprint/bin/python -m pip uninstall -y pinozcam-runtime-a72`
  3. [Install PiNozCam](#install) again. Your settings stay.

**Reinstall** in the Plugin Manager alone does not replace a damaged file.

## Remove

1. If you use Remote Control, first press **Unlock** in
    **Settings → PiNozCam → Remote Control** and select what to remove
    ([details](../remote-access.md#remove-it-unlock)). PiNozCam cannot remove
    anything from your Cloudflare account after you uninstall it.
2. In the Plugin Manager, uninstall PiNozCam. **Uninstall** keeps your settings
    for a later installation. **Uninstall & clean up data** deletes them.
3. The package for your board stays, because pip does not remove it. To free the
    space, run this command with the Python of OctoPrint (on OctoPi
    `~/oprint/bin/python`):

    ```bash
    ~/oprint/bin/python -m pip uninstall -y \
      pinozcam-runtime pinozcam-runtime-a72 pinozcam-runtime-a53 \
      pinozcam-runtime-lowmem pinozcam-runtime-sdot pinozcam-runtime-gpu \
      pinozcam-runtime-rknn3566 pinozcam-runtime-rknn3576 \
      pinozcam-runtime-rknn3588 pinozcam-runtime-a733 \
      pinozcam-runtime-t527 pinozcam-runtime-rdkx5
    ```

    pip skips the packages that you do not have.

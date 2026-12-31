# Allwinner NPU setup

[← Back to README](../README.md)

An NPU is a part of the chip that is made for AI. PiNozCam has an NPU package
for the Allwinner A733 and T527.

**A733: tested** on a Radxa Cubie A7S with version 1.1.2. The NPU needs 0.47 s for one
check.

**T527: tested** on a WalnutPi 2B with version 1.1.2. The NPU needs 0.50 s for one
check. The desktop system of WalnutPi already has the libraries for the NPU, and
PiNozCam finds them.

If the NPU does not start, PiNozCam uses the CPU and tells you.

## What the board must have

The model and the program come with PiNozCam. PiNozCam does not download the other
parts. The board must have:

- **A 64-bit system.**
- **The driver.** You see it as the device `/dev/vipcore`.
- **The library VIPLite** of the board maker. Each chip needs a different one:

| Chip | VIPLite | Files | Where PiNozCam looks |
|---|---|---|---|
| A733 | v2.0 | `libNBGlinker.so`, `libVIPhal.so` | `/usr/local/lib`, `/usr/lib` |
| T527 | v1.13 | `libVIPlite.so`, `libVIPuser.so` | `/usr/local/lib`, `/usr/lib`, and the folder of the WalnutPi system |

Use the files that come with the system of your board, because the library and the
driver must match. If they do not, the NPU does not start, and the kernel log
(`dmesg`) shows two versions:

```
npu lib version mismatch, vipuser.so=0x00020003, vipcore.ko=0x00010d00
```

**If you added the library or the driver after you installed PiNozCam,** install
PiNozCam again. It gets its NPU part only when both are there.

## Check the chip and device

```bash
tr '\0' '\n' < /proc/device-tree/compatible | grep '^allwinner,'
ls -l /dev/vipcore
```

The first line must be `allwinner,a733` or `allwinner,t527`. The second line shows
the device.

Then look for the library. For the A733:

```bash
ls -l /usr/local/lib/libNBGlinker.so /usr/lib/libNBGlinker.so 2>/dev/null
```

For the T527:

```bash
find /usr/lib /usr/local/lib -name libVIPlite.so
```

## Check device access

The user that runs OctoPrint must have permission to read and write `/dev/vipcore`.
Find the user:

```bash
ps -eo user,args | grep '[o]ctoprint.*serve'
```

Then test the access. Replace `pi` with your user:

```bash
octoprint_user=pi
sudo -u "$octoprint_user" test -r /dev/vipcore \
    && sudo -u "$octoprint_user" test -w /dev/vipcore \
    && echo "NPU device access OK"
```

If this prints nothing, look at the group that `ls -l /dev/vipcore` shows:

- **The group is `root`:** do not add the user to it.
- **A different group:** add the user to it with `sudo usermod -aG <group> <user>`.
  Then restart OctoPrint.

## Is the NPU in use?

Open **Settings → PiNozCam → AI Detection** and press **Test** beside
**Speed Test**. If the CPU did the work, the answer shows this and the reason.
During a print, the line with the time on the PiNozCam tab shows **NPU · VIPLite**
when the NPU works.

The log `octoprint.log` has a line such as this one:

```
Inference backend ready: nozcam_daemon.awnn113.aarch64 + nozcam-t527.nb
```

`awnn113` is the program for the T527. `awnn` without a number is the one for the
A733. If the line names a program without `awnn`, the CPU does the work. The line
shows only which program PiNozCam selected. If a later line says **failed to start**,
the CPU does the work. **Speed Test** shows it for certain.

If **Compute Backend** is **Auto**, the CPU takes over when the NPU fails. To see
only the error of the NPU, select **a733 NPU**, also for the T527. Go back to
**Auto** afterwards.

If you have one of these boards, please write to us on
[GitHub](https://github.com/DrAlexLiu/OctoPrint-PiNozCam/issues). Tell us if the NPU
works and what the **Speed Test** shows.

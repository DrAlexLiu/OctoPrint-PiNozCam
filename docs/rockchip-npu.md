# Rockchip NPU setup

[← Back to README](../README.md)

An NPU is a part of the chip that is made for AI. PiNozCam can use the NPU of
the RK3566, RK3576 and RK3588. It has no model for the NPU of the RK3568, so that
board uses its CPU.

On most boards you do nothing, because PiNozCam finds the NPU itself. Read this
page if the PiNozCam tab says that the NPU is not used.

| Chip | Tested with version 1.1.2 on | Time for one check |
|---|---|---:|
| RK3566 | Orange Pi 3B, NPU at 600 MHz | 0.7 to 0.8 s |
| RK3566 | Radxa Zero 3, NPU at 900 MHz | 0.57 s |
| RK3588 | LubanCat-4 | 0.13 s |
| RK3576 | **not tested on real hardware** | not known |

Other boards with these chips can also work, but we did not test them with this
version.

The model and the program come with PiNozCam. The board must have:

- **A 64-bit system.**
- **The NPU driver (RKNPU).** It is a part of the system of the board. The NPU
  must be on. See [The NPU is switched off](#the-npu-is-switched-off).
- **The library `librknnrt.so`** from Rockchip. If the board has none, PiNozCam
  downloads it. See [The library](#the-library-librknnrtso).

## Is the NPU in use?

Look at the PiNozCam tab during a print. The line with the time shows **NPU ·
RKNN** when the NPU works. If it shows **CPU**, a note on the tab gives the reason.

If there is no note, find the line `Inference backend` in `octoprint.log`. It also
names the library, for example `librknnrt.so 2.3.2, downloaded from Rockchip`.

## The NPU is switched off

Some systems have the driver, but the NPU is off, for example a new Armbian for the
**Radxa Zero 3**. PiNozCam then uses the CPU. Its tab and the log say this.

To see the state of the NPU, run this on the board:

```bash
tr -d '\0' < /proc/device-tree/npu@*/status; echo
```

`disabled` means off. `okay` means on.

If the maker of your board describes how to switch the NPU on, follow that
description. The steps below are only for the Radxa Zero 3 with Armbian (tested with
the vendor kernel 6.1.172). They are different for another board or system.

1. Make the small file that switches the NPU on:

    ```bash
    cat > npu-on.dts <<'DTS'
    /dts-v1/;
    /plugin/;
    / {
        compatible = "radxa,zero3", "rockchip,rk3566";
        fragment@0 { target = <&rknpu>; __overlay__ { status = "okay"; }; };
        fragment@1 { target = <&rknpu_mmu>; __overlay__ { status = "okay"; }; };
    };
    DTS
    dtc -@ -I dts -O dtb -o npu-on.dtbo npu-on.dts
    ```

    If `dtc` is not found: `sudo apt install device-tree-compiler`.

2. Copy the file to its folder, and make a copy of the start settings:

    ```bash
    sudo mkdir -p /boot/overlay-user
    sudo cp npu-on.dtbo /boot/overlay-user/
    sudo cp /boot/armbianEnv.txt /boot/armbianEnv.txt.before-npu
    grep user_overlays /boot/armbianEnv.txt
    ```

3. If the last command printed nothing, add the line:

    ```bash
    echo 'user_overlays=npu-on' | sudo tee -a /boot/armbianEnv.txt
    ```

    If it printed a line, open the file with `sudo nano /boot/armbianEnv.txt`.
    Write ` npu-on` at the end of that line.

4. Restart the board (`sudo reboot`). Look at the state again. It must be `okay`.
5. Install PiNozCam again from the same address as before. It then gets its NPU
    part. Your settings stay.

**To go back,** copy the old start settings back and restart the board:

```bash
sudo cp /boot/armbianEnv.txt.before-npu /boot/armbianEnv.txt
sudo reboot
```

If the board does not start, put its SD card into another computer and copy the
file back there. If you install a new system image, the NPU is off again.

## Check the driver and device

Run these commands on the board:

```bash
grep -ao 'rockchip,rk35[0-9]*' /proc/device-tree/compatible | head -1
test -d /sys/module/rknpu && echo "RKNPU driver present"

for node in /dev/rknpu /dev/dri/card* /dev/dri/renderD*; do
    [ -e "$node" ] || continue
    device_path=$(udevadm info --query=path --name="$node" 2>/dev/null || true)
    case "$node:$device_path" in
        /dev/rknpu:*|*:*npu*) ls -l "$node" ;;
    esac
done
```

- The first line must name `rk3566`, `rk3576` or `rk3588`. In a container, for
  example Docker, this line can be missing, because the container hides
  `/proc/device-tree`. PiNozCam then uses the CPU, and its tab says this.
- The second line must be `RKNPU driver present`.
- Then one or more NPU devices must follow. Some systems have `/dev/rknpu`. Others
  have `/dev/dri/cardN` and sometimes `/dev/dri/renderDN`. The number can change.

The user that runs OctoPrint must have permission to use this device. Find the user:

```bash
ps -eo user,args | grep '[o]ctoprint.*serve'
```

Then test the access. Replace `pi` and `/dev/dri/card1` with your user and device:

```bash
octoprint_user=pi
npu_device=/dev/dri/card1
sudo -u "$octoprint_user" test -r "$npu_device" \
    && sudo -u "$octoprint_user" test -w "$npu_device" \
    && echo "NPU device access OK"
```

If this prints nothing, look at the group that `ls -l` shows for your device. Do
not give all users access to the device.

- **The group is `root`:** do not add the user to it. If the device belongs to
  `root:root`, install the NPU package of the board maker again.
- **A normal group, for example `video` or `render`:** add the user to it with the
  commands below. Then restart OctoPrint.

```bash
npu_group=$(stat -c %G "$npu_device")
getent group "$npu_group"
sudo usermod -aG "$npu_group" "$octoprint_user"
```

## The library, librknnrt.so

PiNozCam uses the library of the board, if it is version 2.3.2 or newer. Many
system images have it.

If the NPU driver runs and the library is missing or older, PiNozCam downloads
version 2.3.2 (about 8 MB) from the repository of Rockchip,
[airockchip/rknn-toolkit2](https://github.com/airockchip/rknn-toolkit2). It makes
sure that this is exactly the file that Rockchip published. PiNozCam checks this file
again after each start of OctoPrint. If the file is damaged, PiNozCam does not use it
and downloads it again.

PiNozCam downloads the library **when OctoPrint starts for the first time after the
installation**, in the background. It does this if **Compute Backend** is **Auto** or the
Rockchip NPU. If you select the CPU, it downloads nothing. The installation itself
downloads no library. The
file goes into the data folder of PiNozCam, usually
`~/.octoprint/data/pinozcam/rknn/`. It stays there after an update.

With **Auto**, the CPU does the work until the file is there, and the tab gives the
reason. After the download, PiNozCam uses the NPU **the next time detection starts**. If
you select the Rockchip NPU yourself, there is no change to the CPU: detection does not
start until the file is there.

**If the download fails,** PiNozCam tries again after 1 minute, 10 minutes and 1 hour,
and then once a day.

**Without internet:** download the file on another computer and copy it to
`/usr/local/lib/librknnrt.so`. Then restart OctoPrint. This does not help if there
is an older library in `/usr/lib`, because PiNozCam finds that one first.

**Licence:** `librknnrt.so` belongs to Rockchip and is not open source. The licence
is in the file `LICENSE` of that repository. It says "All rights reserved" and gives
the file "on an 'as-is' basis only without any and all warranties". If you use the
library, you accept this licence. PiNozCam does not contain the library and does not
pass it on: your board gets it from Rockchip.

### Check it by hand

PiNozCam looks for the library of the board in this order:

```bash
ls -l /usr/lib/librknnrt.so \
      /usr/lib/aarch64-linux-gnu/librknnrt.so \
      /usr/local/lib/librknnrt.so 2>/dev/null
strings /usr/lib/librknnrt.so 2>/dev/null \
    | grep -m1 'librknnrt version'
```

Use `strings` with the first file that exists. To test all parts together, use
**Speed Test** in the settings of PiNozCam.

Some systems have no `/sys/kernel/debug/rknpu/load`. That file only shows the load
of the NPU. The NPU works without it.

## When the NPU does not start

If **Compute Backend** is **Auto**, the CPU takes over when the NPU does not start or
fails on three pictures in a row. If you selected **Rockchip NPU** yourself, the CPU
does not take over. In both cases, the tab and the **Speed Test** show the reason.
[More about this test](performance.md#start-up-self-check)

PiNozCam does not switch the NPU on, install a driver, change a library of the
system, or add users to groups. Only you or the administrator of the board can do
this.

**If the Wi-Fi is slow while the AI works,** use a better power supply. A weak one was
the cause on an Orange Pi 3B. If the Wi-Fi is still slow, set
**Min. Check Interval (s)** to 2.

# Performance guide

[← Back to README](../README.md)

This page shows the speed and the memory use of PiNozCam on different boards, and
what you can change.

All values come from real boards. If the text names no version, it is version
1.1.2 with its AI models.

## Time for one check

One check starts with a camera picture and ends with the result. It does not
include the time that the camera needs to send the picture. The boards used their
default CPU setting. The Threadripper PC used only 6 of its 24 cores.

| Board | What does the work | Time for one check | Checks per minute, at most |
|---|---|---:|---:|
| Raspberry Pi 5, 64-bit | CPU, 2 cores | 0.31 s | 190 |
| CM4 (as Raspberry Pi 4), 32-bit | CPU, 2 cores | 1.4 s | 42 |
| Raspberry Pi 3 B+, 64-bit | CPU, 3 cores | 1.7 s | 34 |
| Raspberry Pi Zero 2 W | CPU, 3 cores | 2.4 s | 25 |
| Orange Pi Zero 2 | CPU, 3 cores | 1.8 s | 34 |
| Orange Pi 3B (RK3566), NPU at 600 MHz | NPU | 0.7 to 0.8 s | 75 to 90 |
| Radxa Zero 3 (RK3566), NPU at 900 MHz | NPU | 0.57 s | 105 |
| LubanCat-4 (RK3588) | NPU | 0.13 s | 460 |
| Radxa ROCK 4D (RK3576) | NPU | 0.18 s | 330 |
| D-Robotics RDK X5 | NPU (BPU) | 0.25 s | 240 |
| Radxa Cubie A7S (Allwinner A733) | NPU | 0.47 s | 130 |
| WalnutPi 2B (Allwinner T527) | NPU | 0.50 s | 120 |
| Jetson Orin Nano Super | GPU | 0.09 s | 650 |
| PC, AMD Threadripper 7960X, 6 cores | CPU | 0.09 s | 700 |
| PC, NVIDIA RTX 5090 | GPU | 0.009 s | as fast as the camera |
| Mac mini M4 | Neural Engine | 0.015 s | as fast as the camera |
| Mac mini M4 | CPU | 0.08 s | 730 |

**Not measured with these models:** Raspberry Pi 4 with a 64-bit system, Raspberry
Pi 5 with a 32-bit system, and AMD and Intel graphics cards.

A few checks each minute are enough to find a print failure. Your number can be
lower for these reasons:

- The camera sends fewer pictures.
- **Min. Check Interval (s)** is more than 0.
- The [power supply is weak](#if-it-is-much-slower-than-the-table).

### Test your own board

Open **Settings → PiNozCam → AI Detection** and press **Test** beside
**Speed Test**. PiNozCam runs one check and shows the time and the chip that did
the work. During a print, the PiNozCam tab also shows the time for one check.

The test uses the **Compute Backend** on the page, also before you save it:

- **Auto**: the NPU or GPU of your board. If it does not work, the CPU does the
  check, and you see the reason.
- **CPU**: the CPU, also on a board with an NPU or GPU.
- An NPU or GPU: only this one. If it does not work, you see the reason.

While the AI watches a print, you can test only the values in use.

### If it is much slower than the table

Look at the power supply first. The AI needs much more current than other
programs. With a weak supply, a Raspberry Pi makes its processor slower and
shows no error.

1. Wait until no print runs.
2. Select **75% of performance cores** in **CPU Cores Used**. You do not have to
   save it.
3. Press **Test** beside **Speed Test**.
4. If the answer says that the board was **under-voltage**, use a better power
   supply and a better cable.

Only Raspberry Pi boards can report this. On other boards, PiNozCam shows no
message about the supply.

## Which AI model your board gets

PiNozCam has one AI model in three picture sizes. The installer selects the
package for your board. You cannot select a different model in the settings.

| Board | Picture size | Package |
|---|---|---|
| Raspberry Pi Zero 2 W, CM0, 3 A+ (all cores Cortex-A53, less than 768 MB) | 640x352 | `pinozcam-runtime-lowmem` |
| Raspberry Pi 3, CM3, Orange Pi Zero 2 (all cores Cortex-A53) | 640x352 | `pinozcam-runtime-a53` |
| Raspberry Pi 4, 400, CM4 (Cortex-A72, also together with Cortex-A53) | 640x384 | `pinozcam-runtime-a72` |
| Raspberry Pi 5 and other boards with Cortex-A55, A76 or A78, 64-bit system | 640x384 | `pinozcam-runtime-sdot` |
| Every other ARM board, and a Raspberry Pi 5 with a 32-bit system | 640x384 | `pinozcam-runtime` |
| PC without a supported graphics card, and Mac | 1280x736 | `pinozcam-runtime` |
| Jetson Orin, and PC with a supported graphics card | 1280x736 | `pinozcam-runtime-gpu` |
| RK3566, RK3576, RK3588 | 1280x736 | `pinozcam-runtime-rknn3566`, `-rknn3576`, `-rknn3588` |
| RDK X5 | 1280x736 | `pinozcam-runtime-rdkx5` |
| Allwinner A733, T527 | 1280x736 | `pinozcam-runtime-a733`, `-t527` |

- The larger picture shows small failures better, but only faster chips use it.
- The packages for a GPU, an NPU or a Mac also contain a model for the CPU.
  [Start-up self-check](#start-up-self-check) says when PiNozCam uses it.
- All other packages contain only one model.

**If you move the SD card to another type of board,** the tab can show
**AI cannot start** and ask you to install PiNozCam again. Do this. The board
then gets its own package.

To see the CPU package and the reason for it, turn on **Debug Logging** and save.
Press **Test** beside **Speed Test**. Then find the line `CPU model:` in
`octoprint.log`.

## Start-up self-check

Each time the AI starts, it tests itself with the newest camera picture. If there
is none, it uses a built-in test picture. The start is good only if the result is
valid.

- If an NPU or GPU fails this test and **Compute Backend** is **Auto**, the CPU
  takes over. This also happens if the NPU or GPU fails later on three pictures in
  a row. The tab and the **Speed Test** show what failed and why.
- If you selected an NPU or GPU yourself and it fails, the CPU does not take over.
- If the CPU fails too, or does not take over, the tab shows **AI cannot start** and
  the reasons. PiNozCam then finds no failures. It tries again after 1 second, after
  5 seconds, and then every 30 seconds. If Telegram, Discord, the webhook or browser
  notifications are on, you get one message about it in each print, and one more
  when the AI starts.

The small label on the tab shows the state:

| Label | Meaning |
|---|---|
| **AI not started** | No print runs. |
| **AI starting** | The program and the model load, or **Detection Start Delay (s)** is not over. |
| **AI warming up** | PiNozCam fills the Black Box: at the start of a print, after a long pause and after a change of the detection settings. The bar counts the seconds down. |
| **AI watching** | The AI works. |
| **AI cannot start** | Read the reason below the label. |
| **AI disabled** | **Enable AI Failure Analysis** is off. |

## Memory footprint

This is the highest memory use of the AI program:

| Board | Memory |
|---|---:|
| Raspberry Pi Zero 2 W | 120 MB |
| CM4, Orange Pi Zero 2 | 190 MB |
| Raspberry Pi 5 | 100 MB |
| Orange Pi 3B, LubanCat-4 | 105 to 150 MB |
| Jetson Orin, GPU | 400 MB |

On the Zero 2 W, at least 124 MB stayed free while OctoPrint ran without a print.

PiNozCam also keeps some camera pictures to select the sharpest one. A JPEG
picture needs 0.1 to 0.3 MB. If the AI program cannot read the JPEG, PiNozCam
unpacks it. Then one picture needs 3.7 MB at 720p and 8.3 MB at 1080p. Boards with
less than 768 MB keep at most 2 unpacked pictures.

### Raspberry Pi Zero 2 W / Pi CM0: enable zram

These boards have only 512 MB. When the memory is full, the system moves data to
the SD card, and this is very slow. **zram** packs the data in memory instead.
PiNozCam cannot switch it on. First look if your board already uses it:

```bash
cat /proc/swaps
```

If a line starts with `/dev/zram0`, zram is on and you can stop here. If not, on
Raspberry Pi OS Bookworm:

```bash
sudo apt-get install zram-tools
sudoedit /etc/default/zramswap
```

Write these values into the file:

```ini
ALGO=lz4
PERCENT=50
PRIORITY=100
```

Then switch zram on, also for each later start of the board:

```bash
sudo systemctl enable --now zramswap.service
cat /proc/swaps
```

`/dev/zram0` must have the priority `100`. Do not switch off the other swap file.
The system uses it only when zram is full.

### Video memory of a 512 MB Raspberry Pi

PiNozCam runs on a Raspberry Pi with 512 MB as it is. With a smaller video memory, more
is left for your other plugins.

The video chip takes a fixed part of the memory. Sometimes the system sets this part
to 128 MB, because an old camera program needs it for a ribbon camera. PiNozCam works
with it, but little memory is left. If you then use other large plugins or programs,
the AI becomes slower. PiNozCam shows a hint beside the time of a check and below the
**Speed Test**.

**We recommend 32 MB.** On a Zero 2 W, Linux then had 97 MB more. If 32 MB does not work
for you, 64 MB is good too.

Time for one check on a Zero 2 W with zram and a USB camera at 1280x720:

| `gpu_mem` | Only OctoPrint and PiNozCam | With two more programs |
|---:|---:|---:|
| 128 | about 3 s | 5 to 13 s |
| 64 | not measured | 2.5 to 2.8 s |
| 32 | not measured | 2.5 s |

**Two cases need another value than 32 MB:**

- You have a ribbon camera with the old camera program. It needs `start_x=1` and
  `gpu_mem=128`.
- You want WebRTC video from camera-streamer with a USB camera. Set `gpu_mem=64` and
  let the camera send YUYV (`--camera-format=YUYV`). On a Zero 2 W this worked at
  1280x720. One check took 2.5 s, and 3.3 s while somebody watched the video. 32 MB
  is too little for this. With 32 MB, use the normal MJPEG video: it is 1280x720 too.

If you have a USB camera, switch zram on as in the section above. Then change the
video memory:

1. Make sure that the printer does not print.
2. Open the start settings:

   ```bash
   sudoedit /boot/firmware/config.txt
   ```

3. Find `start_x` and `gpu_mem`. Set these values (`gpu_mem=64` for WebRTC video):

   ```ini
   start_x=0
   gpu_mem=32
   ```

4. Start the board again with `sudo reboot`.
5. Make sure that the answer to this command is `gpu=32M`, or `gpu=64M` for 64:

   ```bash
   vcgencmd get_mem gpu
   ```

6. Look at the camera picture in OctoPrint. If you see no picture, set the old values
   again.

## CPU cores and print quality

**CPU Cores Used** sets how many of the fast processor cores the AI can use: 25%,
50% or 75%.

- One fast core stays free for the system and to find the sharpest picture.
- On a processor with fast and slow cores, the AI uses only the fast ones.
- On four cores, the values mean 1, 2 and 3 cores. On two cores, each value means
  one core. If the board has only one core, the AI shares it with the system.
- On a Mac this setting has no effect.
- With an NPU or GPU, the setting changes only the small part of the work that
  the CPU still does.

**Defaults:** 75% on boards where all cores are Cortex-A53, for example the
Raspberry Pi 3 and Zero 2 W. 50% on all other boards. PiNozCam always uses the
value that you save.

The AI runs with a low priority, so OctoPrint comes first. But a busy processor
can answer a little later. The table shows the delay of a program that must run
every 10 ms, while the AI works all the time (version 1.1.0). "99%" means that 99 of
100 delays were not longer than this value.

| Board | Cores for the AI | 99% | Worst |
|---|---|---:|---:|
| CM4 | none | 0.15 ms | 6.0 ms |
| CM4 | 1 (25%) | 0.20 ms | 2.7 ms |
| CM4 | all 4 (you cannot select this) | 2.87 ms | 12.3 ms |
| Raspberry Pi 3B+ | none | 0.16 ms | 1.2 ms |
| Raspberry Pi 3B+ | 1 (25%) | 0.22 ms | 3.4 ms |
| Raspberry Pi 3B+ | 2 (50%) | 0.34 ms | 4.2 ms |
| Raspberry Pi 3B+ | 3 (75%) | 0.49 ms | 6.6 ms |
| Raspberry Pi 3B+ | all 4 (you cannot select this) | 1.32 ms | 4.8 ms |
| Raspberry Pi Zero 2 W | none | 0.19 ms | 9.0 ms |
| Raspberry Pi Zero 2 W | 1 (25%) | 0.50 ms | 19.4 ms |
| Raspberry Pi Zero 2 W | all 4 (you cannot select this) | 5.40 ms | 23.5 ms |

These delays do not mean that the print head stops. The printer has the next moves
in its own memory.

If OctoPrint is slow, or if you see blobs on the print, do one of these:

- Select a lower value in **CPU Cores Used**.
- Set **Min. Check Interval (s)** to 2 or more.

## 32-bit vs 64-bit userspace

If your board can run both, use a **64-bit** system. With version 1.1.0, a
Raspberry Pi 5 needed 37% more time for a check on a 32-bit system. The faster
model for the Raspberry Pi 5 in version 1.1.2 is for 64-bit only.

Some Raspberry Pi systems have a 64-bit kernel and 32-bit programs. The installer
finds this and installs the 32-bit package.

## GPU and add-on cards

PiNozCam uses GPUs through **Vulkan**. The system must have the Vulkan driver of
the GPU maker and glibc 2.35 or newer (JetPack 6, Ubuntu 22.04 or Debian 12). On an
older system, the board gets the CPU package.

- **Jetson Orin** and **NVIDIA RTX 5090**: tested with version 1.1.2.
- **AMD Radeon AI PRO R9700** and **NVIDIA RTX 4090**: tested with version
  1.1.0.
- **Intel**: not tested on real hardware.

PiNozCam does not use CUDA or TensorRT. It does not use add-on AI cards, for
example the Raspberry Pi AI Kit or AI HAT+ (Hailo). The CPU does the work without
them.

## Failure-ratio resolution on a slow board

PiNozCam acts when this is true:

```text
alarming pictures / all pictures in the Black Box  >=  Failure Ratio Threshold
```

A slow board has few pictures in the Black Box, so the ratio changes in big
steps.

| Time for one check | Pictures in 120 s | One alarming picture is | Alarming pictures needed at 1% | at 5% | at 8% |
|---:|---:|---:|---:|---:|---:|
| 0.31 s | 387 | 0.3% | 4 | 20 | 31 |
| 0.8 s | 150 | 0.7% | 2 | 8 | 12 |
| 1.4 s | 85 | 1.2% | 1 | 5 | 7 |
| 2.4 s | 50 | 2.0% | 1 | 3 | 4 |

PiNozCam never acts at a ratio of zero. To prevent an action on one picture, use a
higher **Failure Ratio Threshold** or a longer **Black Box Duration (s)**.

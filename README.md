# OctoPrint-PiNozCam

<p align="center"><strong>🔎 Detect failures. 📱 Check your printer. ⏸️ Pause or stop from your phone.</strong></p>
<p align="center">AI failure detection and phone control for OctoPrint.<br>
The AI runs on your own board. There is no subscription.</p>

<div align="center">
  <img src="assets/images/failure_detection1.jpg" alt="PiNozCam detecting a print failure" width="40%">
  <img src="assets/images/failure_detection_side.jpeg" alt="PiNozCam overview-camera detection" width="48%">
</div>

<p align="center">
  <a href="https://github.com/DrAlexLiu/OctoPrint-PiNozCam/releases"><img src="https://img.shields.io/badge/version-1.1.2-orange.svg" alt="Version 1.1.2"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue.svg" alt="License AGPL-3.0"></a>
  <a href="#-supported-platforms"><img src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg" alt="Linux and macOS"></a>
  <a href="https://discord.gg/gv4tKJ2ZKr"><img src="https://img.shields.io/discord/1158238902197424251.svg?label=Discord&amp;logo=discord&amp;logoColor=ffffff&amp;color=7389D8&amp;labelColor=555555" alt="Join Discord"></a>
</p>

PiNozCam watches your print through the camera of OctoPrint. When the AI sees a
failure, PiNozCam shows it and can send you an alert. It can also pause or stop
the print. PiNozCam uploads no picture for the AI. Optional parts can send
pictures: see [Private by default](#-private-by-default).

| 🔎 **AI failure detection** | 📱 **Control from your phone** |
|---|---|
| The AI checks the camera pictures during a print | Press **Check** in Telegram or Discord |
| It shows each failure with a box | See the camera picture and the printer status |
| You select the sensitivity | Mute alerts, pause or resume the print |
| You select alert, pause or stop | Stop the print after one confirmation |

## 📱 Your printer, in your pocket

Connect Telegram or Discord. You then get failure alerts on your phone and can
control the print from the chat.

| Telegram | Discord |
|---|---|
| <img src="assets/images/telegram_remote_control.jpg" alt="Telegram remote printer monitor and control" width="360"> | <img src="assets/images/discord_notification.jpg" alt="Discord remote printer monitor and control" width="360"> |

- 🔍 **Check** shows the current camera picture and the printer status.
- 🔇 **Mute / Unmute** stops the alerts for this print and starts them again.
- ⏸️ **Pause / Resume** and 🛑 **Stop** ask for a confirmation first.
- 🚨 **Failure alert** shows the picture that the AI checked, with its boxes.
- 🖨️ **Several printers** can use one chat.
- 🔗 A [**Custom Webhook**](docs/notifications.md#custom-webhook) sends the alerts
  to Home Assistant, Node-RED, n8n or your own server.

Setup guide: [docs/notifications.md](docs/notifications.md)

**Your whole OctoPrint from anywhere** (optional). PiNozCam can give your
printer a fixed web address. You open it in a browser or in the phone apps
OctoApp, OctoPod, Polymer and Printoid. It uses your own free Cloudflare
account. You change nothing in your router.

Setup guide: [docs/remote-access.md](docs/remote-access.md)

## ✨ Why PiNozCam

- **The AI needs no account and costs nothing.** PiNozCam collects no
  statistics.
- **A small board is enough.** PiNozCam runs on a Raspberry Pi 5 with 1 GB and
  on a Raspberry Pi Zero 2 W with 512 MB.
- **It uses the NPU, the GPU or the CPU** of your board. It selects the right
  one itself.
- **It works with the camera of OctoPrint.**
- **Undetect Zones** hide things that confuse the AI, such as bed clips,
  cables and logos.
- **It leaves CPU time for the print.** You can limit how many CPU cores the AI
  uses and how often it checks.

> **Important:** PiNozCam helps you, but it is not a safety system. It can miss
> a failure, and it can send a false alert. Start with **Alert only** and watch
> some prints. Then decide if PiNozCam can pause or stop a print. Do not leave a
> printer alone only because PiNozCam is on.

## 🧩 Supported platforms

PiNozCam needs Python 3.7 or newer and one of these systems:

- Linux on ARM (64-bit or 32-bit)
- Linux on x86-64
- macOS 14 or newer on Apple Silicon

It does not run on Windows, Intel Macs, FreeBSD or Android (Octo4a).

| Board | What does the work | State in this version |
|---|---|---|
| Raspberry Pi 5, Raspberry Pi 4, CM4 | CPU | tested on a Pi 5 and a CM4 |
| Raspberry Pi Zero 2 W, CM0 | CPU | tested on a Zero 2 W |
| Raspberry Pi 3, CM3 | CPU | supported; the AI model was tested on another board with the same CPU cores |
| Orange Pi 3B, Radxa Zero 3, BIQU Pi 2 and CB2 (RK3566) | NPU | tested on an Orange Pi 3B and a Radxa Zero 3 |
| LubanCat-4 and other RK3588 boards | NPU | tested on a LubanCat-4 |
| D-Robotics RDK X5 | NPU (BPU) | tested |
| Jetson Orin | GPU | tested on an Orin Nano Super |
| PC with an NVIDIA or AMD graphics card | GPU | tested on an NVIDIA card; AMD was tested with version 1.1.0 |
| PC with an Intel graphics chip | GPU | not tested on real hardware |
| Other PC | CPU | tested |
| Mac with Apple Silicon | Neural Engine | tested on a Mac mini M4 |
| RK3576, Allwinner A733 and T527 boards | NPU | **not tested on real hardware** |

Every other ARM board with Linux uses its CPU. If the NPU or GPU cannot start, or
if it fails on three pictures in a row, the CPU takes over. The PiNozCam tab then
says so. If you selected the NPU or GPU by hand, the CPU does not take over.

The GPU needs glibc 2.35 or newer: JetPack 6, Ubuntu 22.04 or Debian 12. On an
older system PiNozCam uses the CPU, and the tab gives no reason.

If your board has an NPU, read its page first:

- Rockchip boards: [Rockchip NPU setup](docs/rockchip-npu.md)
- Allwinner boards: [Allwinner NPU setup](docs/allwinner-npu.md)
- RDK X5, and the state of every NPU: [NPU boards](docs/native-npu.md)

If your board can run a 64-bit system, use it. It is usually faster than a
32-bit system.

### ⚡ How fast is it?

| Board | Time for one check |
|---|---:|
| Raspberry Pi 5 | 0.31 s |
| Raspberry Pi 4 class (CM4) | 1.4 s |
| Raspberry Pi Zero 2 W | 2.4 s |
| Orange Pi 3B (RK3566 NPU) | 0.7 to 0.8 s |
| LubanCat-4 (RK3588 NPU) | 0.13 s |
| RDK X5 (NPU) | 0.25 s |
| Jetson Orin Nano Super (GPU) | 0.09 s |

These times are for version 1.1.2 with the default CPU setting. One check starts
with a camera picture and ends with the result. This does not include the time
that the camera needs to send the picture. More boards and details:
[docs/performance.md](docs/performance.md).

A few checks each minute are enough to find a failure.

**If your board is much slower than the table, look at the power supply
first.** The AI needs much more current than other programs. With a weak supply,
a Raspberry Pi makes its CPU slower and shows no error. **Speed Test** can find
this: [what to do](docs/performance.md#if-it-is-much-slower-than-the-table).

**Memory:** the AI program uses about 120 MB on a Raspberry Pi Zero 2 W. At least
124 MB stayed free there with OctoPrint and without a print. The program uses
about 190 MB on boards of the Raspberry Pi 4 class and 100 MB on a Raspberry
Pi 5.

## 📦 Install

In OctoPrint open **Settings → Plugin Manager → Get More** and look for
**PiNozCam**. You can also install it from this address:

```text
https://github.com/DrAlexLiu/OctoPrint-PiNozCam/archive/refs/tags/1.1.2.zip
```

The installer finds the type of your board. It downloads the package for this
board from PyPI or from the GitHub release. Some Rockchip boards also get a
library from Rockchip ([details](docs/rockchip-npu.md#the-library-librknnrtso)).

Restart OctoPrint. The first-run wizard opens.

More: [install, update, remove](docs/octoprint/install.md)

## 🚀 First run

The wizard has five steps:

1. **The camera.** PiNozCam uses the camera of OctoPrint.
2. **The sensitivity.** The default fits the AI model of your board.
3. **What happens at a failure.** Start with **Alert only**.
4. **Your phone.** Telegram, Discord and the webhook are off. You can connect
   them in the settings ([docs/notifications.md](docs/notifications.md)).
5. **Remote Control.** It opens your OctoPrint from anywhere. It is off until
   you set it up ([docs/remote-access.md](docs/remote-access.md)).

How to find a good sensitivity:
[docs/detection-and-tuning.md](docs/detection-and-tuning.md)

## 📷 Camera tips

- Fix the camera so that it cannot shake.
- Use even light.
- Keep the lens clean.
- Put a nozzle camera 5 to 10 cm from the nozzle. Or use a camera that sees the
  whole part.

PiNozCam can use MJPEG streams, HTTP snapshot URLs and local picture files. More:
[docs/camera.md](docs/camera.md)

## 🔒 Private by default

The AI runs on your board and sends no picture anywhere. Pictures and printer
data leave your network only when **you** turn on one of these:

- **Telegram or Discord.** Alerts, **Check**, the connection test and the first
  message after a save send a camera picture and text to that service.
  [What each message contains](docs/notifications.md#privacy-notes)
- **Custom Webhook.** Alerts go to the address that you enter. They have a picture
  only if you select **Send Picture**.
- **Remote Access.** Your OctoPrint pages, your commands and the camera
  pictures go through your own Cloudflare account. They are encrypted on the way
  to Cloudflare and from there to your board. At Cloudflare the data is
  readable, so this is **not** end-to-end encryption.
  [Details](docs/remote-access.md#privacy)

Keep the bot tokens, the webhook URL, the Cloudflare token and the remote
password secret.

## 🖥️ OctoPrint interface

PiNozCam adds its own tab to OctoPrint. The settings are under
**Settings → PiNozCam**. They have four parts: **AI Detection**,
**Monitoring & Alerts**, **Remote Control** and **Debug**
([all settings](docs/octoprint/settings.md)).

<p align="center">
  <img src="assets/images/tab.jpg" alt="PiNozCam tab in OctoPrint" width="629">
</p>

<p align="center">
  <img src="assets/images/screenshot.jpg" alt="PiNozCam status panel in OctoPrint" width="520">
</p>

## 📖 License

The program is open source under [AGPL-3.0](LICENSE). The AI models are made from
weights of the Detectron2 Model Zoo and are under CC BY-SA 3.0
([notice](THIRD_PARTY_LICENSES/Detectron2-weights.NOTICE)). Third-party notices:
[THIRD_PARTY_LICENSES/](THIRD_PARTY_LICENSES/). The runtime's frame-sharpness
library and detection programs are based in part on the work of the
Independent JPEG Group.

## 🤝 Support

- 💬 Questions: [PiNozCam Discord](https://discord.gg/gv4tKJ2ZKr)
- 🐛 Bugs: [GitHub Issues](https://github.com/DrAlexLiu/OctoPrint-PiNozCam/issues)

Send a log with a bug report:

1. Select **Debug Logging** in the **Debug** part of the settings and press
   **Save**.
2. Make the error happen again.
3. Send the [log files](docs/octoprint/settings.md). They cover the detection,
   the messages and the remote access.
4. Clear **Debug Logging** and press **Save**.

## 💡 How to Contribute

[Create an issue](https://github.com/DrAlexLiu/OctoPrint-PiNozCam/issues) to
discuss ideas or report bugs. We love
[Pull Requests](https://github.com/DrAlexLiu/OctoPrint-PiNozCam/pulls) and
encourage the community to contribute improvements and bug fixes directly by
creating pull requests.

## 🛠️ Troubleshooting with an LLM

Give the LLM the address of this repository. It can then read the source and
the guides:

```text
https://github.com/DrAlexLiu/OctoPrint-PiNozCam
```

Also give it:

- the exact version of PiNozCam
- your board and its system
- the **Compute Backend** in use
- the error lines of the log

First remove API keys, bot tokens, passwords and camera addresses with a password
in them.

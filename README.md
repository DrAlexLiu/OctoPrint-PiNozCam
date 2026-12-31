# OctoPrint-PiNozCam

<p align="center"><strong>🔎 AI sees the failure. 🔔 Your phone tells you. 🌍 Your printer is with you, anywhere.</strong></p>
<p align="center">Three features in one OctoPrint plugin.<br>
<strong>Free. Open source. Privacy first.</strong> No subscription and no PiNozCam account.<br>
The AI runs on your own board, even on a <strong>Raspberry Pi Zero 2 W (512 MB)</strong>.</p>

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

| 🔎 [**AI failure detection**](#-1-ai-failure-detection) | 🔔 [**Alerts and control**](#-2-alerts-and-control-on-your-phone) | 🌍 [**Remote access**](#-3-remote-access-your-octoprint-from-anywhere) |
|---|---|---|
| The AI watches each print through your camera | Telegram, Discord, your browser and Home Assistant | Your whole OctoPrint from anywhere |
| It runs on your own board, not in a cloud | Each alert can show the picture of the failure | In a browser, and in iPhone and Android apps |
| It can alert you, pause or stop the print | Check, pause or stop the print from the chat | HD live video at 20 fps, all day |

**Why it is free:** the AI runs on your board, and remote access runs in your own
free Cloudflare account. There is no PiNozCam server that somebody must pay for.
You get every feature.

**Privacy first:** PiNozCam collects no statistics. The AI sends no picture
anywhere. Alerts and remote access are off until **you** turn them on
([details](#-private-by-default)).

## 🔎 1. AI failure detection

PiNozCam checks the pictures of your OctoPrint camera during a print. When the AI
sees spaghetti, it shows the failure with a box. **You** decide what happens then:
only an alert, a pause or a stop.

- **A small board is enough.** It runs on the Raspberry Pi 5, 4 and 3, and also
  on the Raspberry Pi Zero 2 W with only **512 MB** of memory.
- **It uses the NPU, the GPU or the CPU** of your board. It selects the right
  one itself.
- **Five sensitivity levels**, from strictest to loosest.
- **Undetect Zones** hide things that confuse the AI, such as bed clips,
  cables and logos.
- **It leaves CPU time for the print.** You can limit how many CPU cores the AI
  uses and how often it checks.

How to find a good sensitivity:
[docs/detection-and-tuning.md](docs/detection-and-tuning.md)

> **Important:** PiNozCam helps you, but it is not a safety system. It can miss
> a failure, and it can send a false alert. Start with **Alert only** and watch
> some prints. Then decide if PiNozCam can pause or stop a print. If you
> cannot watch and control your printer from away, do not leave it alone.

## 🔔 2. Alerts and control on your phone

| <img src="assets/images/logo-telegram.svg" alt="" width="22">&nbsp;Telegram | <img src="assets/images/logo-discord.svg" alt="" width="22">&nbsp;Discord |
|:---:|:---:|
| <img src="assets/images/telegram_remote_control.jpg" alt="Telegram remote printer monitor and control" width="360"> | <img src="assets/images/discord_notification.jpg" alt="Discord remote printer monitor and control" width="360"> |

**In Telegram and Discord:**

- 🚨 **Failure alert** shows the picture that the AI checked, with its boxes.
- 🔍 **Check** shows the current camera picture and the printer status.
- 🔇 **Mute / Unmute** stops the alerts for this print and starts them again.
- ⏸️ **Pause / Resume** and 🛑 **Stop** ask for a confirmation first.
- 🖨️ **Several printers** can use one chat.

**In your browser:** your phone or computer shows each alert as a
[**notification**](docs/notifications.md#browser-notifications), without any chat
service. You need remote access for it.

**In <img src="assets/images/logo-home-assistant.svg" alt="" width="20">&nbsp;Home Assistant:**
the [**Custom Webhook**](docs/notifications.md#custom-webhook) sends each alert,
with its picture if you want, to your automations. It also works with Node-RED,
n8n and your own server.

Setup guide: [docs/notifications.md](docs/notifications.md)

## 🌍 3. Remote access: your OctoPrint from anywhere

Your printer gets its own fixed `https` address. Open it at work, on the train or
on holiday. You see your **whole OctoPrint**: camera, temperatures, files,
G-code viewer and all your plugins. You can also upload G-code files of up to
100 MB and start a print. Several printers can share one gateway, and each has
its own address and login.

**You need no VPN, no domain, no open port in your router and no bank card.**

### 🔗 An address that you can remember

```text
https://pz.your-name.workers.dev/my-printer
```

| Part | What it is |
|---|---|
| `pz` | the name of your gateway. You choose it in the settings. The default is `pz` |
| `your-name` | the name of your Cloudflare account. You choose it once |
| `my-printer` | the name of this printer. You choose it in the settings |

A second printer has the same address with another last part, for example
`/garage` and `/office`. The address stays the same after a restart and when your
internet provider gives you a new number.

### 💪 Why this way is better for a printer

- **No extra app.** Every browser works, and so does your OctoPrint app. A VPN such
  as Tailscale needs its own app on every phone and computer.
- **No server to set up.** PiNozCam puts the gateway into your own free Cloudflare
  account. You rent nothing, and there is nothing to look after.
- **Your own way in.** Your data goes through your own Cloudflare account, not through
  a server of PiNozCam or of a 3D printing service.
- **A much larger network.** Cloudflare has servers in [more than 340 cities](https://www.cloudflare.com/network/).
  When Tailscale finds no direct way, it sends your data through one of its relay
  servers in [about 27 cities](https://tailscale.com/kb/1232/derp-servers).
- **28 hours of HD video each day**, at 20 fps. That is more than a day has.
- **Several connections at the same time**, for example Chrome on your computer and an
  app on your phone.
- **All your printers share one gateway.** A view has no time limit. The free plan of
  some other services allows only one printer, or only 5 fps.
- **Log in with Face ID, Touch ID or your fingerprint.** Save a **passkey** once. After that
  your browser opens the address without a password.
- **Encrypted, with two logins:** one for the address, and the one of your OctoPrint.
- **You see who is online.** The PiNozCam tab shows the connected apps and browsers, for
  example "Chrome · Mac +2". Move the mouse over it to see all of them. Is one of them
  unknown? **New password** logs out everybody at once.
- **It switches itself off.** Set **Turn off after** to some minutes, hours or days.
  Remote access then ends without you.

### 📱 Works with the apps you know, besides your browser

**iPhone**

| [OctoApp](https://apps.apple.com/us/app/octoapp-for-octoprint-klipper/id1658133862) | [OctoPod](https://apps.apple.com/us/app/octopod-for-octoprint/id1412557625) (open source) | [Polymer](https://apps.apple.com/us/app/polymer-octoprint-3d-printing/id1260531874) |
|:---:|:---:|:---:|
| <img src="assets/images/app-octoapp-iphone.jpg" alt="OctoApp on an iPhone shows the printer through PiNozCam remote access" width="250"> | <img src="assets/images/app-octopod-iphone.jpg" alt="OctoPod on an iPhone shows the printer through PiNozCam remote access" width="250"> | <img src="assets/images/app-polymer-iphone.jpg" alt="Polymer on an iPhone shows the printer through PiNozCam remote access" width="250"> |

**Android**

| [Printoid](https://play.google.com/store/apps/details?id=fr.yochi76.printoid.phones.premium) | Printoid, live video at 20 fps | [OctoRemote](https://play.google.com/store/apps/details?id=com.kabacon.octoremote) |
|:---:|:---:|:---:|
| <img src="assets/images/app-printoid-android.jpg" alt="Printoid on Android shows the printer through PiNozCam remote access" width="250"> | <img src="assets/images/app-printoid-video-android.jpg" alt="Printoid on Android shows live video at 20 fps" width="250"> | <img src="assets/images/app-octoremote-android.jpg" alt="OctoRemote on Android shows the printer through PiNozCam remote access" width="250"> |

| App | Phone | Get it | Price of the app |
|---|---|---|---|
| **OctoPod** | iPhone | [App Store](https://apps.apple.com/us/app/octopod-for-octoprint/id1412557625) · [source code](https://github.com/gdombiak/OctoPod) | free, **open source** |
| **OctoApp** | iPhone, Android | [App Store](https://apps.apple.com/us/app/octoapp-for-octoprint-klipper/id1658133862) · [Google Play](https://play.google.com/store/apps/details?id=de.crysxd.octoapp) | free, some extras cost money |
| **Polymer** | iPhone | [App Store](https://apps.apple.com/us/app/polymer-octoprint-3d-printing/id1260531874) | free |
| **OctoRemote** | Android | [Google Play](https://play.google.com/store/apps/details?id=com.kabacon.octoremote) | free, some extras cost money |
| **Printoid** | Android | [Lite](https://play.google.com/store/apps/details?id=fr.yochi76.printoid.phones.trial) · [Premium](https://play.google.com/store/apps/details?id=fr.yochi76.printoid.phones.premium) | Lite is free; the video needs Premium, which costs money |

Other people make these apps. You need no app: the browser of every phone, tablet
or computer works too.

### 🎥 HD live video, no paid plan

| Video of one camera | Free time each day |
|---|---|
| **20 fps**, HD (1280x720), the default | **about 28 hours: all day and all night** |
| **30 fps**, HD (1280x720) | **about 18 hours** |
| **Direct video (WebRTC)** | the video uses nothing of the daily limit |

These times are for one viewer and Cloudflare's free plan. One view has no time
limit. A second viewer or a second printer uses the same daily limit.
Do you need more video time? Use direct video, enter a lower **Video speed**, or use
the paid plan of Cloudflare.

**Direct video (WebRTC)** goes straight from your board to you, not through
Cloudflare. It needs much less data. It works in the browser and in the paid
version of OctoApp, if your camera runs with camera-streamer. When the direct way
does not work, you see the normal video
([details](docs/camera.md#direct-video-through-remote-access)).

### 🔐 Safe login and private video

- **Two locks:** the address has its own login name and password. Behind it is
  the login of your OctoPrint.
- **Passkey:** your face or your finger never leaves your phone or computer. The gateway
  keeps only a public key, in your own account. No other service takes part. The
  password still works, and the apps use it
  ([how to add one](docs/remote-access.md#log-in-with-a-passkey)).
- **Your own account:** the gateway is a small program in your own Cloudflare
  account. The way to it and from it is encrypted (TLS). Cloudflare itself can read
  the data, so this is not end-to-end encryption
  ([details](docs/remote-access.md#privacy)).
- **A private camera picture:** use direct video (WebRTC). Your board encrypts the
  video and sends it straight to you. It does not go through Cloudflare
  ([what it needs](docs/camera.md#direct-video-through-remote-access)).

### 🛠️ Set it up once

1. Make a free account at [Cloudflare](https://dash.cloudflare.com/sign-up).
2. In OctoPrint open **Settings → PiNozCam → Remote Control**. Open the link
   **Cloudflare API Token** and make a token with the permission
   **Developer → Workers → Admin**.
3. Select **Enable Remote Access**, paste the token and press **Lock**.
4. Press **Test**, then **Save this printer and test**. Wait for four check
   marks.
5. Scan the **QR code** with your phone, or copy the address into your app.

Every step, and what to enter in each app:
[docs/remote-access.md](docs/remote-access.md)

## 🧩 Supported platforms

PiNozCam needs Python 3.7 or newer and one of these systems:

- Linux on ARM (64-bit or 32-bit)
- Linux on x86-64
- macOS 14 or newer on Apple Silicon

It does not run on Windows, Intel Macs, FreeBSD or Android (Octo4a).

| Board | What does the work | State in this version |
|---|---|---|
| Raspberry Pi 5, Raspberry Pi 4, CM4 | ARM CPU | tested on a Pi 5 and a CM4 |
| Raspberry Pi Zero 2 W, CM0 | ARM CPU | tested on a Zero 2 W |
| Raspberry Pi 3, CM3 | ARM CPU | tested on a Pi 3 B+ |
| Orange Pi 3B, Radxa Zero 3, BIQU Pi 2 and CB2 (RK3566) | NPU | tested on an Orange Pi 3B, a Radxa Zero 3 and a BIQU Pi 2 |
| LubanCat-4 and other RK3588 boards | NPU | tested on a LubanCat-4 |
| D-Robotics RDK X5 | NPU (BPU) | tested |
| Jetson Orin | GPU | tested on an Orin Nano Super |
| PC with NVIDIA, AMD or Intel graphics | GPU | tested on an NVIDIA card; AMD was tested with version 1.1.0 |
| Other PC | CPU | tested |
| Mac with Apple Silicon | Neural Engine | tested on a Mac mini M4 |
| Radxa ROCK 4D (RK3576) | NPU | tested |
| Radxa Cubie A7S (Allwinner A733) | NPU | tested |
| WalnutPi 2B (Allwinner T527) | NPU | tested |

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

**💡 Raspberry Pi with 512 MB (Zero 2 W, CM0, 3 A+): more memory for your plugins.**
PiNozCam runs on these boards as they are. Sometimes the system gives 128 MB to the
video chip. Then PiNozCam works, but little memory is left for other plugins and
programs. You can change this in a few minutes:

| Video memory | On a Zero 2 W |
|---|---|
| 128 MB | PiNozCam works: about 3 s for one check. Use no other large plugins or programs. |
| 64 MB | 2.5 to 2.8 s, also with other programs. Good for WebRTC video. |
| **32 MB, our advice** | **2.5 s**, also with other programs. It leaves the most memory. |

[How to change the video memory and switch zram on](docs/performance.md#video-memory-of-a-512-mb-raspberry-pi).
If you have a ribbon camera, read this page first.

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
4. **Your phone.** Telegram, Discord, browser notifications and the webhook are
   off. You can connect them in the settings ([docs/notifications.md](docs/notifications.md)).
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
data leave your network only when **you** turn on one of these or press its test
button:

- **Telegram or Discord.** Alerts, **Check**, the connection test and the first
  message after a save send a camera picture and text to that service.
  [What each message contains](docs/notifications.md#privacy-notes)
- **Browser notifications.** The text of an alert goes through your own Cloudflare
  account, which encrypts it for your device, and through the push service of
  Google, Apple, Mozilla or Microsoft, which cannot read it. It has the link to the
  picture only with **Send Picture Link**.
- **Custom Webhook.** Alerts go to the address that you enter. Outside your own
  network it must be an address with `https://`. They have a picture only if you
  select **Send Picture**, or a link to it with **Send Picture Link**.
  Everybody who has the link can see this one picture for 16 hours.
- **Remote Access.** Your OctoPrint pages, your commands and the camera
  pictures go through the gateway in your own Cloudflare account. All connections
  between your device, Cloudflare and your board are encrypted (TLS). Cloudflare can
  read all data that goes through it, for example the camera pictures and your
  commands. This is **not** end-to-end encryption.
  [Details](docs/remote-access.md#privacy)
  - **If the camera picture is what matters most to you, use direct video
    (WebRTC).** Your board encrypts the video and sends it straight to you. It does
    not go through Cloudflare. Single pictures, for example of an alert, and the
    normal video do. You see the normal video until the direct video starts, and
    when the direct way does not work.

The board also downloads files: the packages of an installation or an update, and the
package for your board again
[if a file of the AI is damaged](docs/octoprint/install.md#when-the-ai-model-is-damaged).
They come from PyPI or GitHub. These downloads send no picture and no printer data.

Keep the bot tokens, the webhook URL, the Cloudflare token and the remote
password secret.

## 🖥️ OctoPrint interface

PiNozCam adds its own tab to OctoPrint. The settings are under
**Settings → PiNozCam**. They have four parts: **AI Detection**,
**Monitoring & Alerts**, **Remote Control** and **Debug**
([all settings](docs/octoprint/settings.md)).

<p align="center">
  <img src="assets/images/interface-tab.png" alt="PiNozCam tab in OctoPrint" width="629">
</p>

**Everything is fine.** The status shows the AI, the board temperature, Telegram,
Discord and who is connected:

<p align="center">
  <img src="assets/images/interface-status.png" alt="PiNozCam status: the AI watches the print, Telegram and Discord are on, three viewers are connected" width="629">
</p>

**A failure.** The bar is red, and **Recent detections** shows what the AI saw:

<p align="center">
  <img src="assets/images/interface-failure.png" alt="PiNozCam status with a detected failure and pictures of the last detections" width="629">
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

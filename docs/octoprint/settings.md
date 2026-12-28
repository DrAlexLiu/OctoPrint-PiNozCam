# PiNozCam for OctoPrint: settings

[← Back to README](../../README.md)

Open **Settings → PiNozCam**. The page has four tabs. To read the help text of a
setting, press the small **i** beside it.

| Tab | What is there | Guide |
| --- | --- | --- |
| **AI Detection** | Detection on or off, **Sensitivity** and its three thresholds, **Black Box Length (s)**, **Action on Failure**, **Detection Start Delay (s)**, three advanced settings | [Detection and tuning](../detection-and-tuning.md) |
| **AI Detection → Performance** | **Compute Backend** (leave it on **Auto**), **CPU Cores Used**, **Min. Check Interval (s)**, **Speed Test** | [Performance](../performance.md) |
| **AI Detection → Camera** | **Custom camera URL** with a **Test**, for a camera that OctoPrint does not use | [Camera setup](../camera.md) |
| **Monitoring & Alerts** | The number of alerts and the time between them, **Telegram**, **Discord**, a **Connection Test** for each | [Telegram and Discord](../notifications.md) |
| **Remote Control** | An address for your OctoPrint from anywhere, for a browser and for phone apps | [Remote access](../remote-access.md) |
| **Debug** | **Debug Logging** for all of the above | below |

The **Undetect Zone** is not in the settings. Draw it on the PiNozCam tab, with
the button that shows a crossed-out eye.

**Debug Logging** writes every step to the log files. Select it only while you
look for an error, because it writes a lot to the SD card. It starts when you
press **Save**. PiNozCam never writes passwords and tokens to the logs.

| Part | Log file |
| --- | --- |
| **AI Detection**, **Monitoring & Alerts** | `octoprint.log`, in OctoPrint under **Settings → Logging** |
| **Remote Control** | `data/pinozcam/gateway/board.log` in the folder of OctoPrint |

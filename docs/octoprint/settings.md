# PiNozCam for OctoPrint: settings

[← Back to README](../../README.md)

Open **Settings → PiNozCam**. The page has four tabs. To read the help text of a
setting, press the small **i** beside it.

| Tab | What is there | Guide |
| --- | --- | --- |
| **AI Detection** | Detection on or off, **Sensitivity** and its three thresholds, **Black Box Duration (s)**, **Action on Failure**, **Detection Start Delay (s)**, three advanced settings | [Detection and tuning](../detection-and-tuning.md) |
| **AI Detection → Performance** | **Compute Backend** (leave it on **Auto**), **CPU Cores Used**, **Min. Check Interval (s)**, **Speed Test** | [Performance](../performance.md) |
| **AI Detection → Camera** | **Custom camera URL** with a **Test**, for a camera that OctoPrint does not use | [Camera setup](../camera.md) |
| **Monitoring & Alerts** | The number of alerts and the time between them, **Telegram**, **Discord**, **Browser Notifications**, **Custom Webhook**, a test for each | [Telegram, Discord, browser and webhook](../notifications.md) |
| **Remote Control** | An address for your OctoPrint from anywhere, for a browser and for phone apps | [Remote access](../remote-access.md) |
| **Debug** | **Debug Logging** for all of the above | below |

The **Undetect Zone** is not in the settings. Draw it on the PiNozCam tab, with
the button that shows a crossed-out eye.

**Custom Webhook** in **Monitoring & Alerts** has four settings:

| Setting | Default | What it does |
| --- | --- | --- |
| **Enable Webhook** | off | PiNozCam sends each alert to the **Webhook URL**: to Home Assistant, Node-RED, n8n or your own server. See [how to set it up](../notifications.md#custom-webhook). |
| **Webhook URL** | empty | The address that gets the alerts. It starts with `https://`, or in your own network with `http://`. Keep it secret. |
| **Send Picture** | off | PiNozCam adds the picture of the alert, as base64 text. Leave it off for Home Assistant. |
| **Send Picture Link** | off | PiNozCam adds a link to the picture, for a notification on your phone. It counts for browser notifications too, also without **Enable Webhook**. It needs remote access. Everybody who has [the link](../notifications.md#a-link-to-the-picture) can see this one picture for 16 hours. |

**Debug Logging** writes every step to the log files. Select it only while you
look for an error, because it writes a lot to the SD card. It starts when you
press **Save**. PiNozCam never writes passwords, tokens or the webhook URL to the
logs.

| Part | Log file |
| --- | --- |
| **AI Detection**, **Monitoring & Alerts** | `octoprint.log`, in OctoPrint under **Settings → Logging** |
| **Remote Control** | `data/pinozcam/gateway/board.log` in the folder of OctoPrint |

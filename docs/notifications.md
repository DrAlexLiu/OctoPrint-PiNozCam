# Telegram, Discord and webhook setup

[← Back to README](../README.md)

With Telegram or Discord you get alerts on your phone. You can also look at the
camera and control the print from the chat. A [custom webhook](#custom-webhook)
sends the alerts to Home Assistant, Node-RED, n8n or your own server.

All three are off on a new install. You can use one or more of them.

These buttons are under the messages in Telegram and Discord:

- 🔍 **Check** sends the camera picture of this moment and the printer status.
- 🔇 **Mute / Unmute** stops the alerts for this print, in Telegram, in Discord
  and to the webhook, and starts them again. If a failure began in between and
  continues, you get its alert after **Unmute**.
- ⏸️ **Pause / Resume** pauses the print and continues it.
- 🛑 **Stop** cancels the print.

**Pause**, **Resume** and **Stop** first ask **Yes** or **No** (**Cancel** in
Discord). You have 60 seconds to answer. A failure alert for this chat waits
until you answer or the time is over. A second message tells you when the
printer has done it.

During a print you also get a short message when

- the camera sends no pictures for 30 seconds, and when it is back,
- the AI cannot start or fails on several pictures in a row, and when it works
  again,
- the print stopped because the connection to the printer was lost.

**Mute** stops these too. If the camera or the AI still does not work after
**Unmute**, you get the message then.

All settings are under **Settings → PiNozCam → Monitoring & Alerts**.

## <img src="../assets/images/logo-telegram.svg" alt="" width="28">&nbsp;Telegram

### Telegram Bot Token

1. In Telegram, write to [@BotFather](https://t.me/BotFather).
2. Send `/newbot`. Give the bot a name, and a user name that ends in `bot`.
3. BotFather answers with the token: a number, a colon and 35 characters. Copy
   all of it.

### Telegram Chat ID

1. Send one message to your new bot, because a bot cannot write first. For a
   group, add the bot to the group.
2. Find the ID of the chat. It can be a chat with only you, or a group. The ID
   has at least five digits. For a group it starts with a minus sign: copy that
   too. The name **Telegram Chat ID** in the settings is a link that explains how.

### Connect Telegram

1. In the settings select **Enable Telegram**. Enter **Telegram Bot Token** and
   **Telegram Chat ID**. The eye button shows the hidden token.
2. Press **Test Telegram connection**. A test message without buttons arrives.
3. Press **Save**. The bot starts and sends a message with the buttons.

**Use one bot for each printer.** Two printers must not use the same token:
Telegram then gives each button press to only one of them, and you do not know
to which one. The Telegram label on the **PiNozCam** tab then shows "failed".

## <img src="../assets/images/logo-discord.svg" alt="" width="30">&nbsp;Discord

### Discord Bot Token

1. Open the
   [Discord developer page](https://discord.com/developers/applications) and
   press **New Application**.
2. Open its **Bot** page. Press **Reset Token** and copy the token. Discord
   shows it only once. Do not copy the Client Secret or the Application ID.
3. If you want to type commands such as `!check`, switch on
   **Message Content Intent** on the same page. The buttons work without it.
4. Open the **OAuth2** page. In the **URL Generator** select `bot`, then
   **View Channels**, **Send Messages** and **Attach Files**.
5. Open the address that Discord makes, and add the bot to your server.

### Discord Channel ID

1. In Discord switch on **Developer Mode** (User Settings → Advanced).
2. Right-click the channel and select **Copy Channel ID**. It has 17 to 19
   digits.

### Connect Discord

1. In the settings select **Enable Discord**. Enter **Discord Bot Token** and
   **Discord Channel ID**. The eye button shows the hidden token.
2. Press **Test Discord connection**, then **Save**.

You need no open port and no web address. If the connection to Discord breaks
for a moment, alerts still arrive. The buttons work again after that.

Commands that you can type: `!check`, `!status`, `!pause`, `!resume`, `!stop`,
`!mute`, `!unmute`, `!help`. In Telegram you can send `/hi` for a picture.

## Custom Webhook

A webhook is a web address that receives messages. PiNozCam sends each alert to
the address that you enter, as one HTTP `POST` with JSON. It works with every
program that accepts this, for example [Home Assistant](#home-assistant),
[Node-RED](#node-red), [n8n](#n8n) or [your own server](#your-own-server). It
only sends: it has no buttons and no commands.

### Connect a webhook

1. Make the address in the program that gets the alerts. See the parts below.
2. In OctoPrint open **Settings → PiNozCam → Monitoring & Alerts** and select
   **Enable Webhook**. Enter the address in **Webhook URL**. The eye button shows
   the hidden address.
3. If your program can use the picture of the alert, select **Send Picture**.
4. Press **Test webhook** and make sure that the test message arrived in your
   program. Then press **Save**.

The address is a secret, like a password: everybody who knows it can send
messages to it. Do not use an address from an example. In your home network an
address with `http://` is normal. If the program is not in your home network, use
an address with `https://`.

### What the message contains

PiNozCam sends a JSON object in UTF-8, with `Content-Type: application/json`:

| Key | Value |
|---|---|
| `id` | a different text for each message. If PiNozCam sends a message again, the `id` is the same. |
| `event` | the kind of message, see below |
| `message` | the same text as in Telegram and Discord |
| `printer` | the name of the printer |
| `file` | the name of the print file that the message is about, or `null` |
| `state` | the state of the printer: `printing`, `pausing`, `paused`, `resuming`, `finishing`, `idle`, `connecting`, `disconnected` or `error`, or `null`. If the printer can already have the next print, or none, only the last four are possible, or `null`. |
| `action` | the setting **Action on Failure**: `none`, `pause` or `stop`. It is `none` if PiNozCam did not touch the printer because that print was over. |
| `time` | the local time, for example `2026-12-28T15:20:00-05:00` |
| `version` | the version of PiNozCam |
| `image` | only with **Send Picture**, and only if the message has a picture: the JPEG as base64 text. In an alert it has the boxes of the AI. The JPEG has at most 180 kB: PiNozCam makes a larger one smaller. |

| Event | When PiNozCam sends it |
|---|---|
| `failure` | The AI found a failure. `message` also says if PiNozCam paused or stopped the print at once, or if that did not work. |
| `action` | PiNozCam paused or stopped the print after an earlier alert. |
| `action_failed` | The pause or the stop did not work, or PiNozCam is not sure. |
| `camera_lost` | The camera sends no pictures, or they are too large. |
| `camera_back` | The camera works again. |
| `ai_error` | The AI cannot start or fails. |
| `ai_back` | The AI works again. |
| `printer_lost` | The print stopped because the connection to the printer was lost. |
| `test` | You pressed **Test webhook**. |
| `message` | Reserved for other messages. |

For conditions in your program use `event` and `action`, not `state`. When PiNozCam
sends an alert, the printer is often between two states: with **Pause** the alert
usually has `pausing`, with **Stop** `finishing`.

Your program must answer in 10 seconds with an HTTP status from 200 to 299. Answer
first, and then do the work. If the answer comes too late or has another status,
PiNozCam tries 3 times. After that it can send the alert again, see
[How many alerts](#how-many-alerts). The same alert can then arrive several times,
always with the same `id`: ignore a message if you already have its `id`. PiNozCam
does not follow a redirect.

### <img src="../assets/images/logo-home-assistant.svg" alt="" width="24">&nbsp;Home Assistant

The names in these steps are from Home Assistant 2026.12. The page
[Webhook trigger](https://www.home-assistant.io/triggers/webhook/) of Home
Assistant tells more.

1. In Home Assistant open **Settings → Automations & scenes**. Press
   **Create automation**, then **Create new automation**.
2. Under **When** press **Add trigger**. Search for `webhook` and select
   **Webhook**. Home Assistant makes a secret webhook ID.
3. Press the copy button next to the webhook ID (**Copy URL to clipboard**). It
   copies the complete address.
4. Under **Then do** press **Add action**. Search for `persistent` and select
   **Persistent Notification: Create persistent notification**. Enter this in
   **Message**:

    ```text
    {{ trigger.json.message }}
    {% if trigger.json.image is defined %}

    ![](data:image/jpeg;base64,{{ trigger.json.image }})
    {% endif %}
    ```
    The last three lines show the picture of the alert.

    Select **Title** and enter this:

    ```text
    {{ trigger.json.printer }}
    ```

    Select **Notification ID** and enter this. A repeated alert then replaces the
    first one:

    ```text
    {{ trigger.json.id }}
    ```

5. Press **Save**, enter a name and press **Save** again.
6. In OctoPrint open **Settings → PiNozCam → Monitoring & Alerts** and select
   **Enable Webhook**. Paste the address into **Webhook URL**. To get pictures,
   select **Send Picture**.
7. Press **Test webhook**. In Home Assistant the test message appears under
   **Notifications**.
8. In OctoPrint press **Save**.

Do not use a webhook for a door or for other things that must be safe.

#### If no message appears

Home Assistant answers "success" to every message, also if the webhook ID is
wrong. The test in PiNozCam cannot find this error. Check these points:

- The webhook ID must be the same in the automation and in the
  **Webhook URL**. Copy the address again.
- Open the automation and press **Traces**. It shows the last 5 messages that
  started the automation.
- The gear button next to the webhook ID has the setting **Only accessible from
  the local network**. It is on by default. Home Assistant then ignores messages
  from other networks and shows no error on the page. A public IPv6 address is
  also "not local": use the IPv4 address of Home Assistant.
- If OctoPrint is in another network, clear this setting. Then everybody who
  knows the address can send messages to it.

If the test shows an error:

- The copied address starts like the address in your browser. If PiNozCam does
  not find this name, for example `homeassistant.local`, use the IP address:
  `http://192.168.1.20:8123/api/webhook/YOUR-WEBHOOK-ID`.
- If the address starts with `https://`, the certificate must be valid for the
  name in the address.

#### Alerts on your phone, with a picture

Install the Home Assistant app on your phone. Add the camera to Home Assistant,
for example with its **OctoPrint** integration. Then open the automation, open the
menu with the three dots and select **Edit in YAML**. Replace the text from
`actions:` to `mode: single` with this:

```yaml
actions:
  - action: camera.snapshot
    continue_on_error: true
    target:
      entity_id: camera.your_camera
    data:
      filename: /media/pinozcam.jpg
  - action: notify.mobile_app_your_phone
    data:
      title: "{{ trigger.json.printer }}"
      message: "{{ trigger.json.message }}"
      data:
        tag: "{{ trigger.json.id }}"
        image: /media/local/pinozcam.jpg
mode: queued
```

- The name of your phone is under **Settings → Tools → Actions**. Look for
  `mobile_app`.
- The phone shows the picture of the camera at this moment, without the boxes of
  the AI.
- Keep the line `continue_on_error: true`. With it, the text also arrives when the
  camera does not work. The phone then shows the last picture.
- The phone loads the picture from Home Assistant. Away from home it can do this
  only if you can open Home Assistant from there.
- Text on the phone needs no paid service. If you want only text, remove the
  action `camera.snapshot` and the line with `image:`.
- With the line `tag:`, a repeated alert replaces the first one.
- With `mode: queued`, an alert waits until Home Assistant has done the one
  before it. With `mode: single` it is lost.

**Send Picture** does not help here: the phone can only load a picture from an
address. The picture with the boxes of the AI is on the page of Home Assistant,
under **Notifications**.

#### Only some alerts

To get only failure alerts, open the automation, open the menu with the three dots
and select **Edit in YAML**. Replace the line `conditions: []` with this:

```yaml
conditions:
  - condition: template
    value_template: "{{ trigger.json.event == 'failure' }}"
```

### Node-RED

Add an **http in** node with the method **POST** and a long random URL, for example
`/pinozcam-YOUR-RANDOM-TEXT`. Connect an **http response** node to it, or the test
fails. Then press **Deploy**. The text of the alert is in `msg.payload.message`.
The **Webhook URL** is `http://<IP address>:1880/pinozcam-YOUR-RANDOM-TEXT`.

### n8n

Add a **Webhook** node with the method **POST**. Copy its **Production URL** to
PiNozCam. If this address starts with `http://localhost`, replace `localhost` with
the IP address of the n8n computer. Then publish the workflow: before that, the
address does not work. The text of the alert is in `$json.body.message`.

### Your own server

This small Python server shows each alert. The **Webhook URL** is
`http://<IP address>:8000/`.

```python
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Alerts(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        alert = json.loads(body)
        print(alert["event"], alert["message"])
        self.send_response(204)
        self.end_headers()


HTTPServer(("", 8000), Alerts).serve_forever()
```

## How many alerts

- One failure gives one alert, also when it continues for a long time.
- **Min. Alert Interval (s)** is the shortest time between two alerts. The
  default is 60. If an alert comes too early, PiNozCam never sends it. Pause and
  stop still work at once.
- **Max. Alerts per Print** stops the alerts after this number. The default
  `0` means no limit.

If an alert reaches no chat, for example because the network is down, PiNozCam
sends it again every 3 minutes:

- while the failure continues, with a new picture. If the failure is over before
  that, no alert comes.
- after PiNozCam paused or stopped the print, with the first picture, for up to
  3 hours or until the next print starts.

It sends the messages about the camera, the AI and the lost connection again in
the same way. The first two stop when the camera or the AI works again. If one
of Telegram and Discord got a message, the other one does not get it again.

If the webhook is the only one that is on, the same rules apply to it. If Telegram
or Discord is on too, only these two count: PiNozCam repeats the alert while no
chat gets it. The webhook gets the repeated alert only if it did not accept the
alert before.

## Monitoring several printers

- **Telegram:** use one bot for each printer. All can write into one group.
- **Discord:** the printers can share one bot and one channel. A button only
  reaches the printer that sent the message.
- **Webhook:** the printers can use the same address. The key `printer` has the
  name of the printer.
- A typed command reaches **every** printer in the channel, also `!stop`. Use
  the buttons there.

Give each OctoPrint its own name under **Settings → Appearance → Name**. Alerts
and answers start with this name.

## Privacy notes

The AI runs on your board and sends nothing. When Telegram or Discord is on,
these things go to that service:

| What | Picture | Text |
|---|---|---|
| **Failure alert** | the picture that the AI checked, with its boxes | printer name, state, progress, temperatures, name of the file, result of the AI |
| **Check**, `/hi`, `!check` | the whole camera picture of this moment, **without** the black Undetect Zone | printer name, state, progress, temperatures, name of the file |
| `!status` | none | the same as **Check** |
| **Connection test** | a camera picture with the Undetect Zone in black | a fixed test text |
| **First message** after you switched the channel on or changed it | a camera picture with the Undetect Zone in black | a fixed text with the buttons |
| **Camera lost**, **AI cannot start** | none | what happened, and why |
| **Connection to the printer lost** | none | the progress, the name of the file and the error of the printer |

If there is no camera, PiNozCam sends a drawn picture in its place.

The **webhook** gets the alerts, the connection test and the other messages of
this table, but no **Check** and no first message. They go only to the address
that you enter, with [these data](#what-the-message-contains). They have a
picture only if you select **Send Picture**.

If you switched on **Message Content Intent**, the bot also gets the messages of
every channel that it can see. PiNozCam reads only the commands in your channel
and ignores the rest.

**Remote access is separate.** It has its own switch and uses your own
Cloudflare account. See [what is encrypted there](remote-access.md#privacy).

**Everybody in the chat or channel can press the buttons.** They can look at
your printer and stop the print. Use a private chat.

Keep the bot tokens and the webhook URL secret. PiNozCam does not write them
into the log. Users of OctoPrint who can change its settings can see them. If you
made no groups of your own, these are the administrators. Only an administrator
can test new ones.

---

The logos belong to Telegram, Discord and the Open Home Foundation. PiNozCam is
not part of them.

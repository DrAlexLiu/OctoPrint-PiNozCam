# Telegram and Discord setup

[← Back to README](../README.md)

With Telegram or Discord you get alerts on your phone. You can also look at the
camera and control the print from the chat. Both are off on a new install. You
can use one of them or both.

These buttons are under the messages:

- 🔍 **Check** sends the camera picture of this moment and the printer status.
- 🔇 **Mute / Unmute** stops the alerts for this print, in Telegram and in
  Discord, and starts them again. If a failure began in between and continues,
  you get its alert after **Unmute**.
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

## ✈️ Telegram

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

## 💬 Discord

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
of your chats got a message, the other one does not get it again.

## Monitoring several printers

- **Telegram:** use one bot for each printer. All can write into one group.
- **Discord:** the printers can share one bot and one channel. A button only
  reaches the printer that sent the message.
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

If you switched on **Message Content Intent**, the bot also gets the messages of
every channel that it can see. PiNozCam reads only the commands in your channel
and ignores the rest.

**Remote access is separate.** It has its own switch and uses your own
Cloudflare account. See [what is encrypted there](remote-access.md#privacy).

**Everybody in the chat or channel can press the buttons.** They can look at
your printer and stop the print. Use a private chat.

Keep the bot tokens secret. PiNozCam does not write them into the log. Users of
OctoPrint who can change its settings can see them. If you made no groups of
your own, these are the administrators. Only an administrator can test new ones.

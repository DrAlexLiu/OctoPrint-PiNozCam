# Remote access: your OctoPrint from anywhere

[← Back to README](../README.md)

This part is optional. It gives your printer a fixed web address, for example
`https://pz.your-name.workers.dev/my-printer`. There you can open your whole
OctoPrint from anywhere, in a browser or in a phone app. You need no domain and
no VPN, and you change nothing in your router. The address has three names:

- `pz` is the name of the gateway ([step 3](#step-3-lock)).
- `your-name` is the name of your Cloudflare account ([step 3](#step-3-lock)).
- `my-printer` is the name of this printer
  ([step 4](#step-4-name-login-and-password)).

Cloudflare is a company that runs computers all over the world. PiNozCam puts a
small program, the **gateway**, into **your own Cloudflare account**. Your board
and your phone both connect to it. PiNozCam has no server of its own.

Before you start, read [what is encrypted and what is not](#privacy).

## What it costs

Nothing. You need only the free plan and no bank card. The free plan has limits
for each day:

| Shown on the page as | Free for one day |
|---|---|
| **Page and app requests** | 100,000: every page, picture and app request of all your printers |
| **Requests and live updates** | 100,000: the same requests, and also live data (20 messages count as one) |
| **Gateway time** | 13,000 GB-seconds: about 28 hours of an open connection |

- The day starts again at midnight UTC.
- One hour of video from one camera uses about 4% of a daily limit at 20 fps, and
  about 6% at 30 fps. [How many hours that is](#video)
- When nobody is connected, only visits to the address count.
- At a limit, the address can stop until the day starts again. The print and
  the AI continue.
- **Daily usage** in the **Remote Control** settings shows today's use.

## Setup

You do this once, at home. You need the login of an OctoPrint administrator.

### Step 1: make a Cloudflare account

1. Open <https://dash.cloudflare.com/sign-up>.
2. Make an account with an e-mail address and a password.
3. If Cloudflare asks you to, confirm the e-mail address.

Skip every offer to buy or add something. If you use Cloudflare for other
things, a second account only for your printers is safer.

### Step 2: make a token

A token is a long password for programs. With it PiNozCam puts the gateway into
your account.

1. In OctoPrint open **Settings → PiNozCam → Remote Control**.
2. Open the link **Cloudflare API Token**. It goes to
   **Manage account → Account API tokens** at Cloudflare.
3. Press **Create token**.
4. Give the token one permission: **Developer → Workers → Admin**.
   **Editor** is not enough.
5. Leave the end date and the IP filter empty.
6. Make the token and copy it. Cloudflare shows it only once.

### Step 3: Lock

1. Go back to **Remote Control** in OctoPrint.
2. Select **Enable Remote Access**.
3. **Gateway name** is the first part of the address. Leave `pz`, or enter
   another name: at most 63 lowercase letters, digits and dashes.
4. Paste the token into **Cloudflare API Token**.
5. Press **Lock**.

PiNozCam puts the gateway into your account. If a PiNozCam gateway with this name
is there already, this printer joins it. After **Lock** the name and the token
are saved, and their fields are locked. To use another name later, see
[Change the gateway name](#change-the-gateway-name).

**If your account has a PiNozCam gateway with another name:** PiNozCam adds
nothing and shows the name. Press **Use** with this name, and the printer joins
that gateway. Press **Add a second gateway** only if you want two gateways.

**If the page says "Subdomain is required":** your account has no
`workers.dev` name. Press **Update ↗** and choose a name at Cloudflare. Then go
back to OctoPrint and press **Lock** again.

**Look at the name in the row Subdomain.** Everybody who gets your address can
read it. Cloudflare sometimes makes it from your e-mail address. If you want
another name, press **Update ↗** and change it before you set up your phone. A
later change gives every printer a new address. If the page does not show the
new name, press **Refresh**.

### Step 4: name, login and password

PiNozCam fills in the name of your board, your OctoPrint user and a random
password. You can change them:

1. **Printer name** is the last part of the address: at most 63 lowercase
   letters, digits and dashes. After the first save, only
   [**Rename**](#change-the-printer-name) changes it.
2. **Login name:** at most 32 letters and digits.
3. **Password:** 6 to 64 letters and digits. A long one is safer. The random one
   has 32.

This login is only for the remote address. You also need your OctoPrint login.

### Step 5: save and test

1. Press **Test**.
2. If the page asks about changes, press **Save this printer and test**.
3. Wait 10 to 60 seconds, until all computers of Cloudflare know the printer.

The page must say **Online: the address works.** and show four check marks. If
it shows a cross, see [When it does not work](#when-it-does-not-work).

### Step 6: open it on your phone

**In a browser:**

1. Clear **Include the login name and password**. The QR code then contains no
   password.
2. Scan the **QR code** with the camera of your phone. The address opens.
3. The login page of the gateway opens. Enter the login name and the password
   of step 4.
4. If you want to, press **Add a passkey**. See
   [Log in with a passkey](#log-in-with-a-passkey).
5. OctoPrint opens. Log in there as you do at home.

If OctoPrint says **Possible external access detected**, press **Ignore**. The
message is correct, because you come from outside. OctoPrint remembers your
answer for this browser.

On a computer, Chrome and Firefox can log in without typing. See
[The two addresses](#the-two-addresses).

**In an app:** see [Phone apps](#phone-apps).

For a test from outside, switch off the Wi-Fi of your phone.

## The two addresses

The page shows two addresses of the same printer:

- **Address for browsers** contains the login name and the password. Copy it and
  open it in a browser. The eye button shows the password. If you select
  **Include the login name and password**, the QR code contains this address.
  **Treat this address like a password.** Do not send screenshots of it.
- **Address for apps** contains no login. Enter it in an app, and enter the login
  name and the password in the login fields of the app. In a browser it opens the
  login page of the gateway. Use it for bookmarks and for
  [passkeys](#log-in-with-a-passkey).

| Browser | What the **Address for browsers** does |
|---|---|
| Chrome, Firefox | The browser logs in at the gateway by itself. |
| Safari, and every browser on an iPhone or iPad | The login page opens. Enter the login name and the password. |

After the login, press **Add a passkey** or **Continue**. Then OctoPrint asks for
its own login.

## Phone apps

Enter the **Address for apps**, the login name and the password. **OctoApp is
different:** it needs the **Address for browsers**, because it reads the login
name and the password from the address.

Use the address exactly as the page shows it. It ends with the printer name,
without a slash.

| App | Phone and store | What to enter |
|---|---|---|
| **OctoApp** | [iPhone](https://apps.apple.com/us/app/octoapp-for-octoprint-klipper/id1658133862), [Android](https://play.google.com/store/apps/details?id=de.crysxd.octoapp) | The **Address for browsers**. It contains the login name and the password. |
| **OctoPod**, [open source](https://github.com/gdombiak/OctoPod) | [iPhone](https://apps.apple.com/us/app/octopod-for-octoprint/id1412557625) | The **Address for apps**, and login name and password in the reverse-proxy fields. |
| **Polymer** | [iPhone](https://apps.apple.com/us/app/polymer-octoprint-3d-printing/id1260531874) | Manual Setup, the **Address for apps**, and login name and password under HTTP Authentication. |
| **Printoid** | Android: [Lite](https://play.google.com/store/apps/details?id=fr.yochi76.printoid.phones.trial), [Premium](https://play.google.com/store/apps/details?id=fr.yochi76.printoid.phones.premium) | The **Address for apps**, login name and password in the basic authentication settings, and an API key. |
| **OctoRemote** | [Android](https://play.google.com/store/apps/details?id=com.kabacon.octoremote) | The same as Printoid. |

Printoid Lite is free. The video needs Printoid Premium.

We tested these apps with OctoPrint 2.0.3. Other people make them, and some cost
money. PiNozCam gets nothing from them.

**The key of OctoPrint**

- **OctoApp, OctoPod and Polymer** ask OctoPrint for a key the first time.
  Approve the question on OctoPrint's page. Keep the app open on the phone: it
  waits only a few seconds.
- **Printoid and OctoRemote** need a key that you make. In OctoPrint open
  **Settings → Application Keys**. Enter the name of the app, make a key and
  copy it into the app. This is easiest in the browser of the phone.

### Video

Apps show the camera as MJPEG pictures through the gateway.
**Video speed (fps)** is the number of pictures each second. The default is 20,
the maximum is 30, and `0` means no limit. The view at home does not change.

| Video speed | Free video of one camera each day, for one viewer |
|---|---|
| 20 fps (default) | about 28 hours: all day and all night |
| 30 fps | about 18 hours |
| Direct video (WebRTC) | the video uses nothing of the daily limit |

One view has no time limit. A second viewer or a second printer uses the same
daily limit. Each picture is one message to the gateway, and 20 messages count as
one request.

With 20 pictures of 1280x720, each viewer uses about 1.1 MB each second. That is
9 Mbit/s of your upload at home, and 4 GB in one hour on the phone. If your
internet is slow or you pay for mobile data, enter a lower number.

In a browser the PiNozCam tab can show
[direct video](camera.md#direct-video-through-remote-access), which does not go
through Cloudflare. This needs a camera with camera-streamer.

**Direct video in OctoApp** needs the paid version of OctoApp and a camera with
WebRTC (camera-streamer).

1. In **Remote Control** press **Show advanced settings**.
2. Select **WebRTC video in OctoApp** and press **Save**.
3. Close OctoApp completely and open it again.

OctoApp first shows MJPEG. It changes to direct video when that works, and back
when it does not. The free version asks for money for a few seconds each time
you open it. Then it shows MJPEG.

While this setting is on, the address of this one camera works without the
password of the gateway, for one day at most. Everybody who has that address can
watch the camera, and learns the public address of your home and the addresses
of your board. Nothing else is open. The address ends at once when you clear the
setting or save a new password.

## Every day

**Switch it off and on.** To switch it off, clear **Enable Remote Access** and
press **Save**. To switch it on, select it: PiNozCam turns remote access on at
once, tests the address and shows the result. When it is off, your board closes the connection. The gateway, the address and the
login stay: after the login the address only says that remote access is off.

**Set a time limit.** **Turn off after** is the time that remote access stays on,
in minutes, hours or days: at most 90 days. `0`, the default, means no limit. The
time starts when you switch remote access on, or when you save a new time. A
restart does not change it.

**Use several devices.** Browsers and apps can connect at the same time, for
example Chrome on a computer and an app on a phone.

**Stop a print during an upload or a video.** A large file, or a video that fills
your internet line, gets a second connection from your board to the gateway. So
**Pause** and **Cancel** do not wait behind it. On a slow line (2 Mbit/s) they
usually need about half a second during an upload. With one connection they need
about four seconds. The board opens the second connection by itself, and closes it
10 seconds after the end. Each time this uses one request of the daily limit. If
it does not open, everything uses the first connection.

**See who is connected.** The label with a globe on the PiNozCam tab says
"ready", or the name of the connected app or browser. "Chrome · Mac +2" means that
two more are connected. Move the mouse over the label to see all of them. An
administrator can press it to open the settings. If you do not know one of them,
make a new password.

**Make a new password.** If somebody saw the **Address for browsers**, press
**New password**, then **Save**. This logs out all browsers and apps of this
printer at once. Then enter the new password in your apps. OctoApp needs the new
**Address for browsers**. The board also gets a new key for the gateway: a copy of
its SD card cannot connect any more. A new login name does the same.

**Get the alerts on your phone.** With remote access on, your phone or computer
can show each alert as a notification, without Telegram or Discord. See
[Browser notifications](notifications.md#browser-notifications).

### Log in with a passkey

A passkey is Face ID, Touch ID or the lock of your device. It replaces the
password of the gateway in a browser. Apps do not use it.

1. Open the **Address for apps** in the browser and log in with the password.
2. Press **Add a passkey**.
3. At the next login press **Use a passkey**.

If the browser is logged in already, add `/__pinozcam_login` to the address to
open the login page.

- A printer keeps at most 10 passkeys. Each printer has its own.
- The password still works. If you lose the device, log in with the password.
- A passkey has no end date. It stays when you rename the printer. If this
  printer's board has an older PiNozCam than the gateway, update PiNozCam first.
- A new password, a new login name and **Unlock** remove all passkeys of the
  printer. A new gateway name or a new `workers.dev` name makes them useless.
- Your device can still show an old passkey. Delete it in the Passwords app of
  the iPhone or Mac, or in the password manager of Chrome.

## More than one printer

One gateway serves all printers of your account, at most 60. Each printer has its
own address, login and password.

Set up one printer after the other: first finish step 3 on one board. Then
do steps 2 to 6 on the next board too. Use a token of the **same** Cloudflare
account and the **same Gateway name**. Give each printer another **Printer name**.

**Put only printers that you trust equally on one gateway.** A browser treats
them as one website, so a bad plugin on one printer can use another printer
where you are logged in. For the printer of another person, use another
Cloudflare account.

## Update the gateway

After an update of PiNozCam, the gateway in your account can be older than the
plugin. The row **Gateway version** then shows the button **Update gateway**.
Press it on one of your printers. This updates the gateway for all of them.
Names, logins and addresses stay. Open pages sometimes connect again.

## Change the printer name

1. Press **Rename** next to the printer name.
2. Enter the new name and press **Rename this printer**.
3. Give the new address to every app, or scan the new QR code.

The old address stops working. Login name, password, passkeys and the devices with
browser notifications stay. If the new name is
taken, the old one stays in use.

If you restore a backup of OctoPrint from before a rename, the printer keeps the
name that it has on the gateway. Open **Remote Control** in the settings one time.
If you also changed the password after the backup, press **New password**, then
**Save**. The name on the gateway stays then, too.

## Change the gateway name

All printers of the gateway get a new address.

1. On each printer press **Unlock**, then **Remove this printer only**. On the
   last printer press **Remove the gateway**.
2. On each printer enter the same new **Gateway name** and press **Lock**.
3. On each printer do [step 5](#step-5-save-and-test) again.
4. Give the new address to every app, or scan the new QR code.
5. Add the passkeys and the devices with browser notifications again.

## Remove it: Unlock

Press **Unlock**. The page first says what each button removes.

- **Remove this printer only** removes the address and the login of this
  printer. Other printers continue.
- **Remove the gateway** also deletes the gateway from your Cloudflare account.
  You see this button only when no other printer uses the gateway.
- **Remove the gateway for all printers** does the same while other printers
  still use it, for example when one of them is broken. The page asks once
  more. Remote access then stops for all of them. To use another one again,
  press in its own settings **Unlock**, **Remove this printer only**, and then
  **Lock**.

If the token has expired, the page asks for a new one of the same account.

After **Unlock** the token stays in the field, for the next **Lock**. To remove
it from the board:

1. Empty the field and press **Save**.
2. Restart OctoPrint. Until then it keeps a copy of its old settings.
3. Delete the token at Cloudflare too, under
   **Manage account → Account API tokens**.

**Cancel** in the settings window does not undo a **Lock** or an **Unlock**.

## Privacy

| Way | Encrypted? | Who can read it |
|---|---|---|
| Your phone to Cloudflare | yes (TLS) | nobody on the way |
| Inside the gateway at Cloudflare | **no** | the gateway, and so Cloudflare can read it |
| Cloudflare to your board | yes (TLS) | nobody on the way |
| Direct video | yes, straight from the board to the viewer | it does not pass Cloudflare |

**This is not end-to-end encryption.** Cloudflare can read everything that
passes the gateway: OctoPrint's pages, your commands, the camera pictures, your
OctoPrint login and the keys of your apps. If you do not want this, do not use
remote access.

**If the camera picture is what matters most to you, use direct video (WebRTC).**
Your board encrypts the video and sends it straight to you. It does not go through
Cloudflare. It needs a camera with camera-streamer
([direct video](camera.md#direct-video-through-remote-access)). Single pictures, for
example of an alert, and the normal video go through Cloudflare. You see the normal
video until the direct video starts, and when the direct way does not work. On the
PiNozCam tab the line **Live video, direct from the printer** tells you that the
video is direct.

- Your board opens the connection to Cloudflare. No port of your home network
  is open for it.
- **A backup of OctoPrint and a copy of the SD card have your secrets in them:**
  the Cloudflare token, the login of the gateway, the key of your board, and the
  bot tokens of Telegram and Discord. Give them to nobody.
- **If somebody has an old backup or card,** a new password makes the login and
  the key of the board in it useless. It does not change the tokens. You must
  change them at their services. Use this order:
    1. At Cloudflare, delete the token and make a new one
       ([step 2](#step-2-make-a-token)).
    2. In PiNozCam, press **New password**, then **Test**. Cloudflare refuses the
       old token, so the page asks for the new one. Paste it into
       **Cloudflare API Token** and press **Test** again.
    3. In **Monitoring & Alerts → Browser Notifications**, remove every device that
       you do not know. A new password does not remove a device, and each device on
       the list gets every alert.
    4. Make new bot tokens at Telegram and Discord, and enter them in
       the settings.
- The login of the gateway comes first. Then OctoPrint asks for its own login.
- The gateway stores a salted hash of your password, not the password itself. When
  you log in with a [passkey](#log-in-with-a-passkey), you send no password at all.
- Use a password for OctoPrint that you use nowhere else.
- **The camera needs only the login of the gateway.** Everybody who has it can
  see the camera pictures without an OctoPrint login.
- **The link to the picture of an alert needs no login.** It exists only if you
  select [**Send Picture Link**](notifications.md#a-link-to-the-picture). It shows
  one picture and ends after 16 hours.
- After five different wrong passwords the gateway makes that visitor wait 1
  minute. After five more the wait is 5 minutes, then 15 and 60 minutes, 4
  hours, and one day. A new password ends every wait. A passkey works during a
  wait.
- The gateway also counts the wrong passwords of all visitors together. After 50
  of them everybody waits, but not from a network where somebody logged in during
  the last 30 days.
- A browser stays logged in at the gateway for about a week.
- With direct video the viewer learns the public address of your home and the
  addresses of your board.
- The token can change every Worker (program) in your Cloudflare account. Your
  board saves it and sends it only to Cloudflare.
- Users of OctoPrint who can change its settings can see the token. If you made
  no groups of your own, these are the administrators.
- PiNozCam sends nothing to its makers.

**OctoPrint's autologinLocal.** With this option OctoPrint lets people at home
in without a password. While it is on, remote access does not work, because
visitors from outside could come in too. Set `autologinLocal: false` under
`accessControl` in OctoPrint's `config.yaml` and restart OctoPrint.

## When it does not work

First press **Test** in **Settings → PiNozCam → Remote Control**. The answer
says what is wrong.

### It says "Offline"

**Offline: this board is not connected to the gateway.** Cloudflare works, but
your board does not reach it.

1. Make sure that OctoPrint opens at home and that the board has internet.
2. Make sure that **Enable Remote Access** is selected and saved.
3. Wait a minute. After a break the board connects again by itself.
4. Restart OctoPrint.
5. If it stays offline, select **Debug Logging** in the **Debug** settings and
   press **Save**. Wait a minute. Then read `data/pinozcam/gateway/board.log` in
   OctoPrint's folder. Passwords and tokens are not in this file.

### An app says "connection lost", but the page works

The board answers too slowly. Apps wait only a few seconds.

- Use a good power supply. A weak one can make the Wi-Fi very slow while the AI
  works.
- Use a network cable, or move the board closer to the router.
- Set **Min. Check Interval (s)** in **AI Detection** to `2`. The AI then makes
  pauses.

### Other messages

| What you see | What to do |
|---|---|
| **Configured; remote access is off** | Select **Enable Remote Access**. Perhaps **Turn off after** switched it off. |
| **The gateway reaches this board, but OctoPrint does not answer** | OctoPrint starts or is very busy. Wait and test again. |
| **The gateway refused the saved login** | Press **Test** again. If the message stays, save a new password. |
| **The gateway refused this board's key** | You see this after you restored an old backup. Press **New password**, then **Save**. |
| **Too many wrong passwords** | Wait, or save a new password. After five different wrong passwords the gateway [makes visitors wait](#privacy). |
| **The gateway cannot work now** | Today's [free limit](#what-it-costs) is probably used up. Look at **Daily usage**. The limit is for your whole Cloudflare account: a second gateway or another program there uses it, too, and is not in these numbers. |
| Your browser says **Not found** | The printer name in the address is missing or wrong. |
| **The API token lacks a permission**, or **This API token reaches more than one account** | Make a new token as in [step 2](#step-2-make-a-token), for one account only. |
| **A Worker with this name already exists** | Your account has another program with the name of the gateway. PiNozCam does not change it. Enter another **Gateway name** and press **Lock** again. |
| **This account already has a PiNozCam gateway with another name** | Press **Use** with its name, and this printer joins it. See [step 3](#step-3-lock). |
| **Another printer on this gateway already uses this name** | Enter another printer name, or rename the other printer. If it was an earlier installation of this printer, for example before a new SD card, choose another name. The old name is free again only after you press **Unlock** on a printer, remove the gateway for all printers, and set them up again. |
| **Another board connected with this printer's identity** | Somebody copied the SD card, or used a backup on a second board. On the original press **This is** with its name. On the copy press **This is another printer**. If you do not know the other board, press **New password** on the original after that, then **Save**. The other board can then not connect any more. |
| **Removal not confirmed** | Press **Unlock** again. |
| An app never asks for a login and never connects | The app has no login. Enter the login name and the password in the login fields of the app. In OctoApp, enter the **Address for browsers**. |
| Pages work, but there is no camera picture | Look at the camera address in OctoPrint's webcam settings. Remote access shows only cameras that are set up there. |
| No camera picture on an iPhone only | See [the camera guide](camera.md#no-picture-on-an-iphone-ipad-or-in-safari). |
| You cannot upload a file of more than 100 MB | Cloudflare does not take it. Upload the file at home. |

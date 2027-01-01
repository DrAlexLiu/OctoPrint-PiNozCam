# Changes to the gateway

Each printer has its own gateway: one Cloudflare Worker in the user's own
Cloudflare account. Every board with a token for the account can change each Worker
in it. The code is in `octoprint_pinozcam/gateway/control.py` (the steps) and
`cloudflare.py` (the API calls).

## What PiNozCam checks before a change

| Change | PiNozCam does it only if |
| --- | --- |
| Add the Worker | Cloudflare finds no Worker with this name |
| Use the Worker that is there, or update it | The Worker has the marker of PiNozCam, is not newer than the plugin, and has no record of another board |
| Write or delete a record | It is the record of this board |
| Delete the Worker | The list of records is complete, and the record of this board is the only one in it |

Two boards with the same printer name are the reason for the rule about the other
records. A Worker with the record of another board is not taken over, not updated
and not deleted.

Before it deletes the Worker, PiNozCam does these steps:

1. It asks the user, and keeps the question for 10 minutes. The answer counts only
   for the account, the Worker and the installation of the question. An old page
   thus cannot remove a newer registration.
2. It reads the list when the user answers.
3. It freezes the gateway. Another board cannot finish **Lock** there now.
4. It waits 20 seconds, and reads the list and the marker again.
5. Directly before it sends the DELETE, it makes sure that at least 60 of the 300
   seconds of the freeze are left. If not, it starts again at step 3, at most two
   times.
6. It deletes the Worker, and makes sure that the Worker is gone.

If something is different, PiNozCam deletes nothing and ends the freeze. An error
before step 6, for example a full disk, has the same result: the state is as
before, and the printer connects again. An answer from Cloudflare that is not a
complete list is an error. It never means "no other board".

If the Worker has the record of another board, or cannot answer, the page offers
**Remove this printer only**: the board deletes only its own record.

A gateway can belong to another board, or not know this printer any more. Then **Test**,
**Update gateway** and a new password give the same text: press **Unlock**, and then
**Lock**.

An older version of PiNozCam can refuse a gateway that a newer version updated. The
same two steps repair this.

## The time between the last check and the change

The last check and the change are two API calls. PiNozCam sends no version
condition with the change. Another program can replace the Worker between the two
calls, and PiNozCam does not see it. Then:

- an update can write over the new Worker
- a delete can remove the new Worker

This is the time of one or two API calls. Each call has a limit of 30 seconds.
Only a delete with a condition at Cloudflare can prevent this.

The freeze stops only other boards with PiNozCam. It does not stop the
Cloudflare dashboard, `wrangler`, or another program with a token for the
account. Error 11024 of Cloudflare ("modified concurrently") covers only two
changes at the same moment.

For this reason:

- Do not put another Worker under the name of the gateway.
- Do not change the gateway in the Cloudflare dashboard while **Lock**,
  **Update gateway** or **Unlock** runs.
- If Cloudflare gives a version condition for these two calls, add it to
  `upload` and `delete_worker` in `cloudflare.py`. Test it on a test account
  first.

## The name of the gateway

**Printer name** on the page is the name of the printer and of its Worker. The user
enters it before **Lock**. The page suggests the name of the board.

- A board finds the gateway only by its name. **Lock** writes the name to the
  setting `remoteWorkerName`.
- The default of this setting is empty. OctoPrint does not store a value that is
  equal to the default. A stored name thus does not depend on the default name.
- `Controller.gateway_name()` gives the name to every step. Do not read the
  setting in another place.
- The Worker does not know its name. Its cookies and passkeys belong to the host
  name of the address. Thus a new name needs new logins and new passkeys.
- A new name is a new Worker: **Unlock**, the new name, **Lock**.

**Lock** stops and changes nothing if the name is in use:

- `name_used`: a PiNozCam gateway with the record of another board has the name. A
  gateway without any record is used again.
- `foreign_worker`: another program has the name.
- A first upload replaces the Worker that has the name. Thus the name is only free
  if two answers of Cloudflare say so: the settings of the Worker and the list of
  all Workers. If the list is not complete, **Lock** stops.
- `account_full`: the account has no room for one more Worker (the free plan allows
  100). Cloudflare's codes are 10037 for Workers and 10067 for classes of Durable
  Objects. We did not see them on a real account.
- **Lock** stores the name and the token before it writes to Cloudflare. After a
  break, the page continues with this name in the same account.
- If the user enters another name after a break, **Lock** first removes what the
  earlier one left (`_drop_left`). It uses the name, the installation ID and the key
  that are stored. If this board is the only one on that gateway, it deletes the
  gateway with the checks of **Unlock**. If not, or if the gateway does not answer,
  it deletes only the record of this board. It does not touch a Worker that is not
  ours, that is newer, or that does not list this board.
- Cloudflare has no lock for an account. If two boards lock with the same new name in
  the same second, the second upload replaces the first one. The first board then
  does not find its record, and its **Lock** fails. The guide says to give each
  printer another name.

## A new address

Cloudflare needs time until a new address answers, for example 1 to 2 minutes for
the first `workers.dev` name of an account. Until then a connection to it fails, and
the board cannot see the difference to a broken connection.

- The setting `remoteNewAddress` notes the time of the change, if there was another
  address before, and if the new one answered already. It stays after a restart.
- An address is new when its subdomain changed, or when the first connection to it
  fails while the internet works. Cloudflare does not say how old a subdomain is.
- While the note is there, every step waits for the address: **Lock**, **Save this
  printer**, **Test** and **Update gateway**. After 5 minutes the step fails with
  `address_not_ready`. Each step has its own 5 minutes, and each **Lock** makes a new
  note.
- The wait uses a clock that nobody can set. The time in the note counts only after a
  restart, and only if it is not in the future and not older than a day.
- The board tries the address itself every 5 seconds (`_watch_address`). After 5
  minutes the pauses are longer: from 30 seconds to 10 minutes. The page looks every 2
  seconds, and later every 30 seconds.
- Only an answer of the Worker counts. While Cloudflare prepares an address, it can
  answer with an error of its own.
- When the address answers, the board connects at once.
- The note goes away when the address answered and the user pressed **Got it**. While
  the gateway is unlocked, for example after a **Lock** that failed, the user can close
  it at any time.
- An address that answered before has the usual short tries. If it does not answer
  while the internet works, the error is `gateway_unreachable`.

A locked board finds a new subdomain with **Refresh**. The page also does this when the
user comes back from **Update ↗**. The other boards of the account hear nothing of the
change, so each one looks by itself (`_tend_subdomain`):

- Remote access is on, and the last connection to the gateway ended 2 minutes ago. Then it
  asks Cloudflare with the saved token. This is two requests.
- If the subdomain is another one, the board does the same as with **Refresh**.
- If it is the same, the board asks again after 10 minutes, then after 30 minutes, then
  each hour.
- Without the internet it tries again every 2 minutes.
- If there is no token, or Cloudflare refuses it, the board writes one line to the log.
  It asks again when another token is saved.
- While the board is connected, it asks nothing. No chat gets a message about this.

## The version of a printer's login

Each record has a `credVersion`. The gateway uses it to end the connections with
an old login. A version must never stand for two logins.

The cloud and the board cannot change at the same moment. Thus the board writes
`registration.pending.json` (mode 0600) before it sends a record:

- The next version is one more than the version in the settings, in this file and
  on the gateway. If the gateway does not say its version for 30 seconds, the
  board sends nothing.
- A server of Cloudflare can show an old record for about half a minute. So the
  gateway also names the newest login that any server showed (`newest`). It says
  which login that is (`loginId`, a digest of the `cookieKey`).
- A saved login is on the gateway only when the gateway names its `loginId`. The
  same version is not sufficient.
- The passkeys do not depend on this number. They belong to the `cookieKey` of
  the record. A new password or login name gets a new key.
- After a restart, and when a user opens the settings, the board asks the gateway
  first. If the gateway has the noted login, the board finishes the change.
- If the board cannot write this file, it sends nothing.
- While a change is open, each save of the settings sends it again. It never
  replaces a newer login on the gateway. Only a login that the user typed does.
- A new password also brings a new board key. Then the gateway refuses the key of
  an older backup, and the board says at once that the gateway has a newer login.
  A new password and Save first write a record with a new key and without a login,
  with the Cloudflare token. After that, Save continues as usual.
- An answer counts only if it comes within the time that the board waits.

The `hello` of the gateway must name the same printer, address and installation
as `gateway.json`. A different `credVersion` is only logged: the servers of
Cloudflare get a new record one by one, for about half a minute.

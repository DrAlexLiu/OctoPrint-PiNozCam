# Changes to the shared gateway

One Cloudflare Worker serves all printers of a user. It is in the user's own
Cloudflare account. Every board with a token for that account can change it. The
code is in `octoprint_pinozcam/gateway/control.py` (the steps) and
`cloudflare.py` (the API calls).

## What PiNozCam checks before a change

| Change | PiNozCam does it only if |
| --- | --- |
| Add the Worker | Cloudflare finds no Worker with this name |
| Update the Worker | The Worker has the marker of PiNozCam and is older than the plugin |
| Write or delete a printer's record | It is the record of this board |
| Delete the Worker | The list of printers is complete, this printer is in it, and it has exactly the printers that the user agreed to |

Before it deletes the Worker, PiNozCam does these steps:

1. It keeps the list of printers that the question was about, for 10 minutes.
2. It compares the list again when the user answers.
3. It freezes the gateway. A new printer cannot finish **Lock** now.
4. It waits 20 seconds, reads the list and the marker again, and compares.
5. Directly before it sends the DELETE, it makes sure that at least 60 of the 300
   seconds of the freeze are left. If not, it starts again at step 3, at most two
   times.
6. It deletes the Worker, and makes sure that the Worker is gone.

If something is different, PiNozCam deletes nothing, ends the freeze and asks
again. An error before step 6, for example a full disk, has the same result: the
state is as before, and the printer connects again. An answer from Cloudflare
that is not a complete list is an error. It never means "no other printer".

## The time between the last check and the change

The last check and the change are two API calls. PiNozCam sends no version
condition with the change. Another program can replace the Worker between the two
calls, and PiNozCam does not see it. Then:

- an update can write over the new Worker
- a delete can remove the new Worker

This is the time of one or two API calls. Each call has a limit of 30 seconds.
If the DELETE is on its way for longer than the freeze holds, a printer that does
**Lock** in this time loses the gateway. Only a delete with a condition at
Cloudflare can prevent this.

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
  the record. A new password or login name gets a new key. A new printer name
  keeps the key. The gateway keeps the passkeys for the installation, not for the
  printer name. So a rename does not copy them.
- An older PiNozCam did not keep the `cookieKey`. The board gets it back from the
  gateway, but only with the right login and password. Without this proof, the
  board does not rename the printer.
- After a restart, and when a user opens the settings, the board asks the gateway
  first. If the gateway has the noted login, the board finishes the change.
- If the board cannot write this file, it sends nothing.
- A rename sends the login again. So the board first finishes an open change. If
  the gateway has a newer login, or does not show the login that was saved last,
  the board does not rename the printer. If a rename fails, the board puts the
  old name back only when no newer login came.
- A rename claims the new name and the old name. Then no other printer can take
  the old name for 10 minutes, and the board can put it back.
- A restored backup can be from before a rename. If the gateway has the same login
  (`loginId`) under a later name, the board takes this name. If it has another
  login, the user saves a new password. The board first asks which name the
  gateway has for this printer, and saves the password under that name.
- An open change notes if it is a new login (`form`) or only a new name. If the
  board finishes a new login later, the settings get this login. A new name does
  not change the login in the settings.
- While a change is open, each save of the settings sends it again. It never
  replaces a newer login on the gateway. Only a login that the user typed does.
- A new password also brings a new board key. Then the gateway refuses the key of
  an older backup, and the board says at once that the gateway has a newer login.
  A new password and Save first write a record with a new key and without a login,
  with the Cloudflare token. After that, Save continues as usual.
- An answer counts only if it comes within the time that the board waits.
- A gateway of before build 12 does not say which login it has. A Save and a
  rename update it first.

The `hello` of the gateway must name the same printer, address and installation
as `gateway.json`. A different `credVersion` is only logged: the servers of
Cloudflare get a new record one by one, for about half a minute.

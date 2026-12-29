# The remote gateway

Source of the two generated files of PiNozCam's Remote Control. The user's
guide is [docs/remote-access.md](../docs/remote-access.md).

One Worker (default name `pinozcam`) and one `Gateway` Durable Object class in
the user's own Cloudflare account serve every printer of that account, each
under its own path (`https://pinozcam.<subdomain>.workers.dev/<printer>/`) with
its own login, password, board key and board link. The root is a generic 404.
The link is encrypted on both legs, but not end to end: the traffic is plain
text inside the Durable Object.

| Files | Run on | What they do |
|---|---|---|
| `worker/src/` | Cloudflare | The Worker and its Durable Object: finds the printer, asks for its login, relays to its board. The plugin's management calls are under `/__pz/v2/` |
| `settings/src/` | the browser | The Remote Control page of the settings |
| `shared/` | both | Rules for printer names and addresses. Their Python twin is `octoprint_pinozcam/gateway/names.py` |

The other side is Python, in `octoprint_pinozcam/gateway/`:

| File | What it does |
|---|---|
| `board.py` | Runs on the printer's board while Remote Control is on. Keeps one WebSocket to `/__board/<printer>/` and answers it from OctoPrint and the configured cameras. A camera in the local network gets an address below the printer's path; WebRTC and HLS addresses become an MJPEG stream where there is one |
| `board_process.py` | Starts and stops `board.py` |
| `control.py`, `cloudflare.py` | Lock, Save, Test and Unlock: the calls to Cloudflare |
| `records.py`, `names.py`, `machine.py` | The printers of an account, their names, and how a copied SD card is told from the original |
| `live.py` | Direct video (WebRTC) between a phone and the camera program |

## Build

`octoprint_pinozcam/gateway/worker.js` and
`octoprint_pinozcam/static/js/pinozcam_remote.js` are built from these sources
and committed, because a board has no Node. After a change:

```sh
npm ci
npm run typecheck
npm run build
npm run build:check   # rebuilds in memory and compares
```

When the Worker changes, count `GATEWAY_BUILD` in `worker/src/version.ts` up:
the plugin then offers the update to the user.

## Run directory

The plugin keeps the board's state in `<plugin data folder>/gateway/` (mode
0700), never next to `board.py`:

| File | Written by | What it holds |
|---|---|---|
| `gateway.json` (0600) | the plugin, after a confirmed Save | Who the board is: origin, printer, installation, board key, version of the login |
| `registration.json` (0600) | the plugin | The login in effect and the address for apps |
| `registration.pending.json` (0600) | the plugin, before it sends a new login to the gateway | That login and its version, until the board has them in effect |
| `control.json` | the plugin | The switch and its lease, `maxFps`, `octoAppDirect`, `debug` |
| `live.json` (0600) | `board.py` | Open direct video sessions, for the clean-up after a crash |
| `clients.json`, `notify.sock`, `control-anchor.json` | both | Who is connected, and the state of the connection |
| `board.log`, `board.log.1` (0600, 1 MB each) | `board.py` | The log |
| `board-crash.log` (0600) | the launcher | What Python writes past the log, such as a traceback |

The Cloudflare API token stays in the plugin's settings and goes to
api.cloudflare.com only.

## Wire protocol

Version 2, between `board.py` and the Durable Object, on one WebSocket. Text
frames are JSON messages with an `op`. Binary frames are
`kind (1 byte) + stream id (uint32, big endian) + payload`; kind 1 is an HTTP
body, 2 a WebSocket text, 3 a WebSocket binary. Ids are random and unique among
the open streams.

| To the board | Meaning |
|---|---|
| `hello` | First message: the printer, prefix, origin and installation this link is for. The board serves nothing until it matches |
| `req`, `req_end` | An HTTP request, and the end of its body |
| `ws`, `ws_close` | An app opens or closes a WebSocket |
| `cancel` | The client of this request is gone |
| `pause`, `resume` | The client of this stream is slow, or has caught up |
| `note` | A message for the board's log |

| From the board | Meaning |
|---|---|
| `res`, `end` | Status and headers of an answer, and the end of its body. `length`: of a body that passes as OctoPrint sends it |
| `err` | The request failed. After `res`: the body broke off |
| `credit` | Of an upload: the board has `got` bytes and may be sent the first `n` |
| `ws_close` | The WebSocket to OctoPrint is closed. `code`: the one OctoPrint gave |
| `drop_clients` | The login changed: end every open connection |
| `state` | `off`: Remote Control is switched off. `view on`, `view off`: whether the signed address of a camera's page works without the login. `credit <bytes>`: this board gives credit, and each upload may start with so many bytes |

- **Bodies** go in pieces of 64 KiB. An answer that comes before the end of an
  upload is final. An upload that is silent for 60 s ends with 408.
- **Uploads:** the object sends no more than the board's credit: 8 KiB at the
  start, then up to 1 MiB that the board has not written yet. Several uploads
  share the credit. All together never have more than 2 MiB, with the first
  8 KiB of each. So a large file never fills the object's memory (128 MB), and
  other requests do not wait behind it. The board keeps up to 4 MiB of a body
  in memory, and up to about 16 MiB of all bodies. The rest is in files on its
  disk. A board of before build 7 gives no credit:
  then the object waits while more than 1 MiB is queued for its link. If the
  board takes nothing for 60 s, the upload ends with 504. The time for
  OctoPrint's answer (30 s, a browser 90 s) starts when the board has all of it.
- **Downloads:** with `length` the client gets a Content-Length. A body that
  ends too early breaks off for the client.
- **WebSocket closes:** an app gets OctoPrint's code. Without one it gets 1012,
  because OctoPrint's page does not connect again after 1000.
- **Slow clients:** the object sends `pause` when 1 MiB waits for a client and
  `resume` at 256 KiB. The board drops camera pictures meanwhile. A camera
  stream paused for 10 s ends, another body after 60 s.
- **A new link** of the same board ends everything of the old one: a waiting
  request gets 502, an app's WebSocket is closed with 1012.
- **Requests in line:** a board works on `min(32, cores + 4)` requests at a
  time and lets 256 more wait. Commands to the printer go first, then the
  questions of phone apps, then all else. One place is for commands only. A
  command that waits for more than 10 s gets 503 "not executed", and the board
  never executes it after that.
- **Session:** each switch-on of Remote Control starts a new session. A request
  or a WebSocket message of an older session never reaches OctoPrint.
- **Keepalive:** a text `ping` every 25 s. The runtime answers it without waking
  the object, and notes the time. When a request comes and the board was not
  heard for 90 s, the board is offline at once and its link is closed.

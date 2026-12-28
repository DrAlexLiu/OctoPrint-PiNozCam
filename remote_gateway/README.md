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
| `res`, `end` | Status and headers of an answer, and the end of its body |
| `err` | The request failed |
| `ws_close` | OctoPrint closed the WebSocket |
| `drop_clients` | The login changed: end every open connection |
| `state` | `off`: Remote Control is switched off. `view on`, `view off`: whether the signed address of a camera's page works without the login |

- **Bodies** go in pieces of 64 KiB. An answer that comes before the end of an
  upload is final. An upload that is silent for 60 s ends with 408.
- **Slow clients:** the object sends `pause` when 1 MiB waits for a client and
  `resume` at 256 KiB. The board drops camera pictures meanwhile. A camera
  stream paused for 10 s ends, another body after 60 s.
- **A new link** of the same board ends everything of the old one: a waiting
  request gets 502, an app's WebSocket is closed with 1012.
- **Requests in line:** a board works on `min(32, cores + 4)` requests at a
  time and lets 256 more wait. Commands to the printer go first, then the
  questions of phone apps, then all else.
- **Session:** each switch-on of Remote Control starts a new session. A request
  or a WebSocket message of an older session never reaches OctoPrint.
- **Keepalive:** a protocol ping every 25 s, which does not wake the object.

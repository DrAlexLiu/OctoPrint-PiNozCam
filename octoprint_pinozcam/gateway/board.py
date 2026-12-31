#!/usr/bin/env python3
"""The board's side of the remote gateway. NOT end-to-end encrypted.

Keeps one WebSocket to the gateway Durable Object while it runs and proxies
what arrives over it to the local OctoPrint: HTTP requests (bodies streamed
back with pause/resume from the object) and WebSockets. Camera URLs that
point into the LAN, and relative ones (OctoPi's "/webcam/...", fetched from
the board's local web front that serves them as a picture), are handed to
clients as same-origin aliases and fetched here, the configured URLs only, so
the gateway never becomes a door into the LAN. A relative stream URL that no
local front serves is made from the configured absolute snapshot URL
(Board.relay_snapshots). WebRTC and HLS stream URLs never reach a client: an
MJPEG alias stands in where one can be derived, else they are blanked
(camera_entry). The messages and frames are described in
remote_gateway/README.md, "Wire protocol".

The plugin writes this board's identity to --gateway-config (origin, printer,
install ID, board key, credential version); the board dials
wss://<host>/__board/<printer>/ with it and serves nothing until the
Worker's "hello" names exactly that identity. A printer with a gateway of its
own ("root" in that file) is at the root of the address, as OctoPrint is at
home. A gateway from before 1.1.2rc7 can have many printers, each under its own
path: every request then carries the trusted prefix "/<printer>" the Worker
routed on, and OctoPrint gets it as X-Script-Name and builds its own links and
cookie paths. At the root that header is there, too, and empty. A request for
another prefix is refused (421) without reaching OctoPrint.

Usage: board.py --gateway-config <run dir>/gateway.json [--run-dir <run dir>]
                [--port 5000] [--config ~/.octoprint/config.yaml] [--max-fps 20]
                [--ping protocol|text]
                [--web-front auto|http://127.0.0.1:80] [--no-control] [--parent-pid <pid>]
                [--log-file <run dir>/board.log]

Exit status 2: a configuration error (gateway.json missing or invalid,
OctoPrint's config.yaml unreadable, autologinLocal on); the plugin fixes
the configuration before it starts the board again. The board keeps its
state files (control.json, clients.json, notify.sock, control-anchor.json,
live.json) in --run-dir, by default the directory of --gateway-config.

A camera stream (multipart/x-mixed-replace, as MJPEG cameras send it) is
split into its parts here -- by each part's Content-Length, or at the next
boundary -- and at most the plugin's "Video speed (fps)" of them are passed
on (control.json "maxFps"; --max-fps when it has none; 0 = every part).
Parts that arrive while the gateway asks us to pause are dropped instead of
queued, so a slow phone always gets the newest picture. No decoding or
re-encoding, and a part need not be a JPEG.
"""

import argparse
import base64
import collections
import errno
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import logging.handlers
import math
import os
import re
import select
import shutil
import signal
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse

import websocket
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
KIND_BODY, KIND_TEXT, KIND_BINARY = 1, 2, 3
CHUNK = 64 * 1024
MAX_BODY = 200 * 1024 * 1024
MAX_JSON_REWRITE = 4 * 1024 * 1024
# OctoPrint's responses that carry the camera URLs (its webcam settings and
# the classic webcam plugin's). One of these too large to parse is withheld
# rather than scanned: the scanner only knows the forms real encoders write.
CAMERA_SETTINGS_PATHS = ("/api/settings",)
PING_SECONDS = 25
STATS_SECONDS = 60
MAX_FRAME = 8 * 1024 * 1024
# The limits below are sized for the smallest board we support, a Pi Zero 2 W (512 MB, most of it
# used by OctoPrint and the detector; a CM4 has 1-2 GB). A queued message also costs a tuple, a
# bytes header and a deque slot (about 100 bytes), so many tiny messages are bounded by their count
# as well as by their bytes: at worst 16 sockets x (1 MiB + 256 x ~100 B), about 16.4 MiB, plus two
# threads per socket.

# Bytes from an app to OctoPrint queued on one socket. More closes that socket.
MAX_SOCKET_QUEUE = 1024 * 1024
# Messages from an app to OctoPrint queued on one socket. More closes that socket.
MAX_SOCKET_MESSAGES = 256
# A send to OctoPrint's socket that takes longer ends that socket: OctoPrint does not read it.
SOCKET_WRITE_SECONDS = 10
# A socket writer with nothing to send ends its thread after this. The next message starts one.
SOCKET_IDLE_SECONDS = 30
# Open app WebSockets. One more is refused: each holds threads and an OctoPrint session.
MAX_APP_SOCKETS = 16
# HTTP requests with a thread each: OctoPrint works on them or their body is passed on.
MAX_STREAMS = 64
# Requests that wait for that (Turns). One more gets a 503, and so does a 65th upload, because an
# upload holds memory.
MAX_WAITING = 256
CORES = os.cpu_count() or 1
# OctoPrint works on so many requests at once: the size Python gives its thread pool.
WORKERS = min(32, CORES + 4) if sys.version_info >= (3, 8) else CORES * 5
# So many of WORKERS are not for one client's questions alone. Its commands may take them.
RESERVED = 2
# So many of WORKERS are for commands (ACT) only: a pause must not wait until OctoPrint has done
# other work. Fewer than RESERVED, so that a page still leaves a turn for another client.
RESERVED_ACTS = 1
# So many commands are taken when others fill MAX_STREAMS or MAX_WAITING.
MORE_ACTS = 8
# What a client is told when a request is not given to OctoPrint. For a command it must be clear.
BUSY = "the board is busy"
NOT_EXECUTED = "not executed: the board was busy. Send the command again."
# OctoPrint had all of a command and gave no answer.
NOT_KNOWN = "OctoPrint did not answer. Look at the printer before you send the command again."
# So many of MAX_STREAMS are never for one client, so a phone that reads slowly holds up only
# itself.
RESERVED_STREAMS = 16
# How much a request matters. OctoPrint treats all alike. Its page asks about forty things when
# it opens, most of them for the settings window: 1-2 s each on an Orange Pi 3B that prints.
ACT, STATUS, NORMAL, LATER = range(4)
LEVEL_NAMES = ("act", "status", "normal", "later")  # in the log
ACTS = re.compile(
    r"/api/(?:job|connection|printer|system/commands)(?:/|\Z)|/api/files/[^/]+/."
    r"|/api/plugin/(?!tracking\Z)"
)
STATES = re.compile(
    r"/api/(?:job|printer|connection|version|currentuser|login)/?\Z"
    r"|/plugin/pinozcam/(?:check|frame\.jpg)\Z"
)
EXTRAS = re.compile(
    r"/plugin/(?:logging|backup|pluginmanager|softwareupdate|announcements|achievements)/"
    r"|/api/(?:languages|slicing|access|timelapse|system/(?:startup|info|commands))(?:/|\Z)"
    r"|/api/plugin/(?:appkeys|file_check|firmware_check|health_check|pi_support|tracking)\Z"
    r"|/plugin/pinozcam/remote/fixed/usage\Z"
)
# The one way a file comes to OctoPrint from an app or a slicer: a form, sent with POST. A longer
# path is a command for a file that is there.
UPLOADS = re.compile(r"/api/files/[\w-]+\Z")
# A request that waits counts one level more after each of these (never as an ACT), so none waits
# for good.
STEP_SECONDS = 10
# An app no longer listens after this (OctoApp 5-8 s, OctoPod 10 s). A browser still waits. No
# command is executed after it, whoever sent it: the print went on, and the user may have done
# something else since. It counts from the request's first message until OctoPrint gets it: the end
# of its body can come late, and so can its turn.
APP_WAIT_SECONDS = 10
# An upload with no chunk, end or cancel for this long is dropped with its buffer.
UPLOAD_IDLE_SECONDS = 30
# So much of one upload may be on its way: sent by the gateway, and not kept here yet. The gateway
# (from CREDIT_BUILD on) sends no more until this board says that it has it (Board.credit), so an
# upload never fills the gateway's memory, and a request behind it waits 0.8 s at 10 Mbit/s instead
# of for all of the file. 1 MiB is also enough for 80 Mbit/s when an answer takes 100 ms. Several
# uploads share it.
CREDIT_ONE = 1024 * 1024
# So much of all uploads together, however many come and in which order. More than CREDIT_ONE,
# because what one of them was given cannot be taken back when the next ones come.
CREDIT_BYTES = 2 * 1024 * 1024
# The gateway lets each upload start with this before the board has heard of it. So it is small,
# and CREDIT_BYTES keeps it free for every request that can still come. A command, a login or the
# signalling of a video fits in there and never waits.
CREDIT_FREE = 8 * 1024
# A longer body is given its first credit after this. A short one is whole by then: no message.
CREDIT_SECONDS = 0.02
# So many uploads never wait for each other, even while one holds its credit and sends nothing.
CREDIT_SURE = 8
CREDIT_BUILD = 7
# A body up to this size is kept as it comes. A longer one gets a thread that keeps it (Body), and
# with each piece that it keeps it asks for credit. So this is not more than CREDIT_FREE.
SMALL_BODY = CREDIT_FREE
# So much of all bodies together may be in memory, beyond the first CHUNK of each. One body may
# take MAX_JSON_REWRITE of it. What does not fit waits in a file.
BODY_MEMORY = 16 * 1024 * 1024
# An upload stops (507) before the disk has less than this and a copy of what came so far:
# OctoPrint writes the file once more, and must still be able to save its settings after it.
KEEP_FREE = 50 * 1024 * 1024
# So little of what this board sends waits unsent in the kernel. Without a limit a camera fills up
# to 4 MB there, and the answer to an app waits behind it: 2 s at 10 Mbit/s, 0.2 s with it.
LINK_UNSENT_BYTES = 128 * 1024
UNSENT_OPTION = getattr(
    socket, "TCP_NOTSENT_LOWAT", {"linux": 25, "darwin": 0x201}.get(sys.platform)
)
# A polite close of the gateway link gets this long. Then its socket is shut down.
CLOSE_GRACE = 1.0
# Said to the Worker before a link closes because remote access went off: visitors get "off"
# instead of "offline" until the board is back.
SWITCHED_OFF = {"op": "state", "state": "off"}
# The gateway pauses a response its client is not reading. A phone that went
# away without closing (an iOS app sent to the background) leaves the pause
# in place for good, and its client would count as present for ever. So a
# stream paused this long has lost its reader and is ended.
STALL_SECONDS = 10  # camera streams: a live picture nobody looks at
BODY_STALL_SECONDS = 60  # other responses: a slow phone may pause a download for a while
MAX_PART_HEADERS = 16 * 1024  # a camera stream part's header block; longer means it is not one
MAX_FPS = 60  # a larger control.json "maxFps" is ignored
# The cap when control.json names none: the default of the plugin's setting (remoteMaxFps).
DEFAULT_FPS = 20.0
FAKE_CLIENT_IP = "192.0.2.10"  # TEST-NET-1: a remote client must never look local to OctoPrint
WEBCAM_PATH = "/__pinozcam_webcam/"
DROP_REQUEST = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
    "te",
    "trailer",
    "host",
    "content-length",
    "accept-encoding",
    "authorization",
    "x-script-name",
    "x-scheme",
    "x-real-ip",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-forwarded-server",
}
# OctoPrint also takes the prefix from X-Forwarded-Prefix when X-Script-Name is
# absent. So this one of a client is dropped, too: no client can ever name the
# prefix.
DROP_REQUEST_PROTOCOL_2 = {"x-forwarded-prefix"}
# OctoPrint logs a visitor in by these when it trusts a login proxy on its own
# machine (accessControl "trustedAuthProxies", in older ones "trustRemoteUser"):
# no password is asked for. The board is on that machine, so a client must
# never set them. config.yaml can give them other names (login_headers).
LOGIN_HEADERS = frozenset(("remote-user", "remote-groups"))
DROP_RESPONSE = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
    "te",
    "trailer",
    "content-length",
}
# Hosts of a Location that points at the board itself (OctoPrint behind it).
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
# OctoApp shows a web page as the camera when the address says so (its wiki:
# octoAppIframe). For that app, told by its User-Agent, app_settings puts a page
# of our own there (pinozcam_view.js): MJPEG at once, direct video when it
# plays, and back. The app's web view has neither the gateway's login nor
# OctoPrint's key, so the address carries the right itself: behind the camera's
# alias "<end>.<user>.<signature>/", and there only the names in VIEW_PATH. The
# Worker checks the signature, the end and the name (worker/src/view.ts) and
# lets it in without the login while this board says "view on"; view_user
# checks all of it again, and asks for the user of the app's login. Whoever has
# such an address can look at this camera until it ends, so it ends soon.
# Only the paid OctoApp opens the page. The free one asks for payment in the
# camera's place and never asks us for the page: then it gets the MJPEG address
# again, in the same visit. Each opening of the app is judged by itself (Visit):
# all phones of one user have one key, because OctoPrint gives the same one
# again to an app of the same name.
APP_NAME = "OctoApp"
VIEW_PATH = re.compile(
    re.escape(WEBCAM_PATH)
    + r"([0-9a-f]{32})/([1-9][0-9]{9,11})\.([0-9a-f]{16})\.([A-Za-z0-9_-]{43})/"
    r"(view(?:-(?=[hvr])h?v?r?)?|stream|live(?:/[A-Za-z0-9_-]{1,64}){1,3})\Z"
)
# `app` holds the view_tag of the login and the Visit's mark.
View = collections.namedtuple("View", "token end app sign name")
# An address holds 18 to 24 hours. OctoApp opens the one it kept when it starts
# and reads the settings right after, so an old one is replaced at once; when it
# only comes back from the background it keeps the one it has. The same for
# VIEW_STEP, or the app would open its camera anew with every look at the
# settings. The Worker takes nothing beyond 24 hours.
VIEW_SECONDS, VIEW_STEP = 24 * 3600, 6 * 3600
VIEW_STREAMS = 4  # open MJPEG streams of one address
VIEW_CHECK_SECONDS = 15  # how often an open MJPEG stream of the page is checked again
# A board that just started waits so long for the app's own first request, which shows its login.
VIEW_WAIT_SECONDS = 3
# An app that is open so long with the page's address and did not ask for the page gets MJPEG. The
# paid one asks after 0.2 to 0.7 s, and a slow mobile network adds about a second. check_views
# looks every second, so it happens after 2.5 to 3.5 s.
VIEW_MISSING_SECONDS = 2.5
# All that belongs to one opening of the app comes within this: login, socket, settings, page.
VIEW_START_SECONDS = 5
# The app reads the settings twice, 0.4 to 2.3 s apart.
VIEW_AGAIN_SECONDS = 3
# So many logins of the app, and openings of each, are remembered, in memory only.
APP_LOGINS, APP_VISITS = 8, 16
APP_POLLS = 32
# So many of the 16 digits in a page address stand for the login. The others are the Visit's mark.
LOGIN_TAG = 10
SOCKJS_POLL = re.compile(r"/sockjs/[^/]{1,64}/([^/]{1,64})/(xhr|xhr_send)\Z")
LIVE_NAME = "live.json"  # the camera program's ids of the direct video sessions that are open
UA = "pinozcam-board/0.2"
GATEWAY_PROTOCOL = 2
HELLO_SECONDS = 10  # the Worker's hello must arrive this soon after the board link opened
# Close code for a hello that names another identity.
CLOSE_IDENTITY_MISMATCH = 4002
# The Worker's close code for a link that a newer one of the same printer
# replaced. This board only dials after its own link is gone, so on a live link
# it means that another board dialled with the same install ID and key: a cloned
# SD card or a restored backup.
CLOSE_REPLACED = 4000
# What a refused board link means. Other statuses (a Cloudflare outage, 5xx)
# are retried as "connecting".
HANDSHAKE_STATES = {
    404: "not_found",
    403: "auth_failed",
    409: "conflict",
    400: "incompatible_gateway",
    401: "incompatible_gateway",
    426: "incompatible_gateway",
}
# A new board key needs up to a minute to reach all of Cloudflare's servers; the
# others refuse it. For so long after a change the board dials again this soon.
KEY_SPREAD_SECONDS = 90
KEY_RETRY_SECONDS = 3
# Gateway states that stay in clients.json across redials until another outcome replaces them.
FAILURE_STATES = (
    "identity_mismatch",
    "incompatible_gateway",
    "conflict",
    "auth_failed",
    "not_found",
    "duplicate",
)
# State files, all in the run dir (--run-dir) the plugin owns.
CLIENTS_NAME = "clients.json"
# The plugin's switch: {"enabled": true|false, "maxFps", "updated", "session",
# "offAt", "leaseUntil"}. "offAt" (unix time) is the auto-off deadline; the board
# enforces it itself. "leaseUntil" (unix time) is the plugin's lease: the plugin
# renews it while it runs, and an "on" without a lease that is still ahead
# means off: remote access must not outlive the plugin (OctoPrint crashed,
# killed, or the plugin disabled). "updated" changes on every write (each lease
# renewal too); "session" (an opaque string) stays the same from one switch-on
# to its switch-off, so a renewal never moves the auto-off.
CONTROL_NAME = "control.json"
LEASE_SECONDS = 120  # "leaseUntil" = "updated" + this (the plugin's LEASE_SECONDS)
LEASE_SLACK = 10  # a lease further ahead than LEASE_SECONDS + this is refused
# The longest auto-off the plugin offers (remoteAutoOffMinutes <= 129600).
MAX_SESSION_SECONDS = 129600 * 60
DEADLINE_SLACK = 60
# The monotonic deadlines of the auto-off and of the current lease, kept
# across a restart of this process (not of the machine): {"boot": kernel boot
# id, "anchors": {"offAt": {"key": [...], "mono": deadline}, "lease": {...}}}.
# (An older version saved {"boot", "key", "mono"}, for the auto-off only.)
ANCHOR_FILE = "control-anchor.json"
INF = float("inf")
# Board.start_lease until a look at the control file gave a known answer: the
# file read (its lease, or None without one) or absent (None). A read error
# says nothing about the lease the file held when the board started.
START_UNKNOWN = object()
# A start look at the control file that said nothing (a read error, contents
# not a JSON object) is tried again after each of these pauses, about 1 s in
# all: the plugin replaces the file atomically, so such an error is
# transient, and a later look with a known answer is a normal start. Only a
# start that still knows nothing after them keeps the START_UNKNOWN rule.
START_READ_RETRIES = (0.05, 0.1, 0.15, 0.2, 0.25, 0.25)
_sleep = time.sleep  # the retries' real pause, also when `time` is replaced
# A client counts as gone (and a return is a new arrival) once it has had
# nothing open for this long: CLIENT_GRACE if it held a WebSocket, CLIENT_IDLE
# if it only polls. The plugin's GRACE_SECONDS / ACTIVE_SECONDS, same values.
CLIENT_GRACE = 4
CLIENT_IDLE = 15
NOTIFY_NAME = "notify.sock"  # the plugin listens; one datagram per change
CLIENT_FORGET = 600  # dropped from clients.json after this long
CLIENT_APPS = ("OctoApp", "OctoPod", "Polymer", "Printoid", "OctoRemote")
# An unnamed OkHttp client ("Android app") is named by the first request only
# that app makes at startup. OctoRemote (okhttp/4.9.1) asks PSU Control for
# its state right after logging in; Printoid asks its own companion plugin.
# A heuristic: another OkHttp app asking PSU Control would be called OctoRemote
# too.
APP_REQUESTS = {
    ("POST", "/api/plugin/psucontrol"): "OctoRemote",
    ("POST", "/api/plugin/printoid"): "Printoid",
}
# Printoid's REST calls carry this fixed 2009 Firefox 3 string (its WebSocket
# says okhttp/4.12.0). No real Firefox 3 can run OctoPrint's page, so nothing
# else sends it to us.
PRINTOID_UA = (
    "Mozilla/5.0 (Windows; U; Windows NT 6.0; en-US; rv:1.9.0.10) Gecko/2009042316 "
    "Firefox/3.0.10 (.NET CLR 3.5.30729)"
)

log = logging.getLogger("board")
LOG_MAX = 1024 * 1024  # of --log-file, and of the one before it, which is kept as "<name>.1"


class LogFile(logging.handlers.RotatingFileHandler):
    """--log-file. With Debug Logging an app that asks once a second writes
    about 9 MB a day, so the limit holds while the board runs. Only the user
    of OctoPrint can read it."""

    def __init__(self, path):
        logging.handlers.RotatingFileHandler.__init__(
            self, path, maxBytes=LOG_MAX, backupCount=1, encoding="utf-8"
        )

    def _open(self):
        fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        return os.fdopen(fd, "a", encoding=self.encoding)


def log_everything(on):
    """The plugin's setting Debug Logging (control.json "debug"). Off:
    warnings and errors only, to spare the SD card. On: also a line for every
    request, client and connection. True when this turned it on."""
    level = logging.DEBUG if on else logging.WARNING
    if log.level == level:
        return False
    log.setLevel(logging.INFO)
    log.info("Debug Logging is %s", "on" if on else "off: only warnings and errors from here on")
    log.setLevel(level)
    return on


def boot_id():
    """The kernel's id of this boot, or None (not Linux). time.monotonic()
    (CLOCK_MONOTONIC) counts from boot, so a value saved under the same boot
    id still means the same instant to a restarted process."""
    try:
        with open("/proc/sys/kernel/random/boot_id") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def forwarded_for(ip):
    """`ip` if it is a public address, else FAKE_CLIENT_IP."""
    try:
        return ip if ipaddress.ip_address(ip).is_global else FAKE_CLIENT_IP
    except ValueError:
        return FAKE_CLIENT_IP


def is_live(path):
    """True for a request of the direct video signalling (live.py)."""
    base = path.split("?", 1)[0] if isinstance(path, str) else ""
    return live is not None and (base == live.PATH or base.startswith(live.PATH + "/"))


def is_picture(path):
    """Whether this is the link to the picture of an alert (gateway/pictures.py), right or not."""
    return pictures is not None and isinstance(path, str) and path.startswith(pictures.PATH)


def view_path(path):
    """The View of a path that OctoApp's page may ask for, or None."""
    m = (
        VIEW_PATH.match(path.split("?", 1)[0])
        if live is not None and isinstance(path, str)
        else None
    )
    return None if m is None else View(*m.groups())


def camera_parts(obj):
    """[(the part of OctoPrint's settings that says how a camera is turned,
    that camera's stream URL)]"""

    def part(value):
        return value if isinstance(value, dict) else {}

    obj = part(obj)
    webcam, classic = part(obj.get("webcam")), part(part(obj.get("plugins")).get("classicwebcam"))
    cams = webcam.get("webcams") if isinstance(webcam.get("webcams"), list) else []
    return [(webcam, webcam.get("streamUrl")), (classic, classic.get("stream"))] + [
        (part(c), part(part(c).get("compat")).get("stream")) for c in cams
    ]


TURNS = (("h", "flipH"), ("v", "flipV"), ("r", "rotate90"))


def valid_path(path):
    return isinstance(path, str) and path.startswith("/") and not path.startswith("//")


# -- identity (protocol 2) ---------------------------------------------------


class GatewayConfigError(ValueError):
    """gateway.json is missing or invalid. The message never holds the key."""


def load_names():
    """octoprint_pinozcam/gateway/names.py, the printer name rules shared with
    the Worker and the plugin, next to this file (board.py ships in the same
    package). Loaded by path, so the board never imports the plugin (and
    OctoPrint) itself."""
    import importlib.util

    for path in (os.path.join(HERE, "names.py"),):
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("pinozcam_gateway_names", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise GatewayConfigError("names.py (the printer name rules) not found next to board.py")


def load_beside(name):
    """octoprint_pinozcam/gateway/<name>.py, next to this file; None without it, and the
    board then does nothing of what is in there."""
    import importlib.util

    path = os.path.join(HERE, name + ".py")
    if not os.path.isfile(path):
        return None
    spec = importlib.util.spec_from_file_location("pinozcam_gateway_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


live = load_beside("live")  # direct camera video
pictures = load_beside("pictures")  # the links to pictures of alerts
push = load_beside("push")  # notifications for browsers
datalink = load_beside("datalink")  # None: large transfers stay on the board link

# The board's identity on the gateway, from gateway.json:
#   origin: https://<worker>.<subdomain>.workers.dev (http://127.0.0.1:N or
#           http://localhost:N for local tests only), no trailing slash;
#   printer: the registered printer name;
#   install: the installation ID (32 lowercase hex);
#   key: the board key (43 base64url characters);
#   cred_version: the credential version the plugin last wrote;
#   root: the printer is alone there, at the root (prefix ""), not below "/" + printer.
Identity = collections.namedtuple(
    "Identity", "origin printer install key cred_version root", defaults=(False,)
)
_HTTPS_ORIGIN = re.compile(
    r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z"
)
_LOCAL_ORIGIN = re.compile(r"http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})\Z")
_INSTALL = re.compile(r"[0-9a-f]{32}\Z")
_BOARD_KEY = re.compile(r"[A-Za-z0-9_-]{43}\Z")
CRED_VERSION_MAX = 2**31 - 1


def valid_origin(origin):
    if not isinstance(origin, str):
        return False
    if _HTTPS_ORIGIN.match(origin):
        return True
    local = _LOCAL_ORIGIN.match(origin)
    return local is not None and 0 < int(local.group(1)) < 65536


def parse_gateway_config(data, names=None):
    """The Identity in a gateway.json object; GatewayConfigError naming the
    first bad field (never its value)."""
    if not isinstance(data, dict):
        raise GatewayConfigError("gateway.json is not a JSON object")
    if data.get("v") != 1 or isinstance(data.get("v"), bool):
        raise GatewayConfigError("gateway.json: unknown version %r" % (data.get("v"),))
    origin, printer = data.get("origin"), data.get("printer")
    install, key, cred = data.get("install"), data.get("boardKey"), data.get("credVersion")
    if not valid_origin(origin):
        raise GatewayConfigError(
            "gateway.json: origin is not https://<host> (or a local http test origin)"
        )
    names = names or load_names()
    if not isinstance(printer, str) or names.printer_name_problem(printer) is not None:
        raise GatewayConfigError("gateway.json: printer is not a valid printer name")
    if not isinstance(install, str) or not _INSTALL.match(install):
        raise GatewayConfigError("gateway.json: install is not 32 lowercase hex digits")
    if not isinstance(key, str) or not _BOARD_KEY.match(key):
        raise GatewayConfigError("gateway.json: boardKey is not 43 base64url characters")
    if isinstance(cred, bool) or not isinstance(cred, int) or not 0 <= cred <= CRED_VERSION_MAX:
        raise GatewayConfigError(
            "gateway.json: credVersion is not an integer from 0 to %d" % CRED_VERSION_MAX
        )
    root = data.get("root", False)
    if not isinstance(root, bool):
        raise GatewayConfigError("gateway.json: root is not true or false")
    return Identity(origin, printer, install, key, cred, root)


def read_gateway_config(path, names=None):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise GatewayConfigError("gateway.json not found: %s" % path) from None
    except (OSError, ValueError) as exc:
        raise GatewayConfigError(
            "gateway.json could not be read: %s" % type(exc).__name__
        ) from exc
    return parse_gateway_config(data, names)


def board_url(identity):
    """The board link URL of `identity`: https://H -> wss://H/__board/<printer>/,
    http://127.0.0.1:N -> ws://... (local tests)."""
    scheme, _, host = identity.origin.partition("://")
    return "%s://%s/__board/%s/" % ("wss" if scheme == "https" else "ws", host, identity.printer)


def prefix_of(identity):
    return None if identity is None else "" if identity.root else "/" + identity.printer


def hello_problems(hello, identity):
    """The fields of the Worker's hello that do not match `identity`, in a
    fixed order; [] when it may be served."""
    problems = []
    protocol = hello.get("protocol")
    if isinstance(protocol, bool) or protocol != GATEWAY_PROTOCOL:
        problems.append("protocol")
    for field, want in (
        ("printer", identity.printer),
        ("prefix", prefix_of(identity)),
        ("origin", identity.origin),
        ("install", identity.install),
    ):
        if hello.get(field) != want:
            problems.append(field)
    return problems


class GatewayRefused(ConnectionError):
    """The board link must not be served: `state` goes to clients.json."""

    def __init__(self, state, message):
        ConnectionError.__init__(self, message)
        self.state = state


def closed_by_gateway(data, when=""):
    """The exception for a close frame from the Worker: GatewayRefused with
    the state "duplicate" if another board took the link over."""
    if len(data or b"") >= 2 and int.from_bytes(data[:2], "big") == CLOSE_REPLACED:
        return GatewayRefused(
            "duplicate",
            "another board connected with this printer's identity and took the link "
            "over; not dialling again until remote access is switched off and on",
        )
    return ConnectionError("closed by the gateway" + when)


def header_value(pairs, name):
    """The first value of header `name` (lowercase) in the Worker's header
    pairs, or None."""
    for pair in pairs or ():
        if isinstance(pair, (list, tuple)) and len(pair) == 2 and str(pair[0]).lower() == name:
            return str(pair[1])
    return None


def plain_path(path):
    """The path as OctoPrint reads it: without the query, and "/api/j%6Fb" is "/api/job"."""
    return urllib.parse.unquote((path or "").split("?", 1)[0])


def header_key(name):
    """A header's name as OctoPrint tells it from others: any letter case, "_" as "-"."""
    return str(name).lower().replace("_", "-")


def login_headers(cfg):
    """LOGIN_HEADERS and the names OctoPrint's config.yaml gives them."""
    access = cfg.get("accessControl")
    if not isinstance(access, dict):
        return LOGIN_HEADERS
    named = access.get("remoteUserHeader"), access.get("remoteGroupsHeader")
    return LOGIN_HEADERS.union(header_key(name) for name in named if name)


def octoprint_headers(pairs, host, ip, prefix=None, login=LOGIN_HEADERS):
    """Headers for OctoPrint: the client's own, minus hop-by-hop, `login` and
    any forwarding headers it tried to supply, plus ours. OctoPrint trusts
    X-Forwarded-* from localhost and builds https://<host> URLs and cookie
    names from them; with `prefix` (protocol 2: "/<printer>", the board's
    own, never a client's; "" for a printer at the root) also X-Script-Name, so
    OctoPrint serves itself under that path -- its links, redirects, static
    files, SockJS base and cookie paths and names (session_P443_R|<printer>) --
    by its native reverse-proxy support, with no rewriting here. The empty one
    is sent, too: without the header OctoPrint takes the prefix of the user's
    own proxy at home (server.reverseProxy.prefixFallback)."""
    drop = DROP_REQUEST | login
    if prefix is not None:
        drop = drop | DROP_REQUEST_PROTOCOL_2
    out = {}
    for pair in pairs or ():
        if isinstance(pair, (list, tuple)) and len(pair) == 2 and header_key(pair[0]) not in drop:
            out[str(pair[0])] = str(pair[1])
    out["Accept-Encoding"] = "identity"
    out["X-Forwarded-Host"] = host
    out["X-Forwarded-Proto"] = "https"
    out["X-Scheme"] = "https"
    out["X-Forwarded-For"] = forwarded_for(ip)
    if prefix is not None:
        out["X-Script-Name"] = prefix
    return out


def with_prefix(path, prefix):
    """`path` (from "/", possibly with a query) carrying `prefix` exactly once."""
    if path == prefix or path.startswith((prefix + "/", prefix + "?", prefix + "#")):
        return path
    return prefix + path


def scope_location(value, prefix, host):
    """A Location from OctoPrint as the client must see it. OctoPrint
    behind X-Script-Name already answers /<printer>/... or
    https://<host>/<printer>/...: that passes unchanged. Only a redirect
    that misses the prefix (a handler that ignores X-Script-Name) gets it,
    once, and one that names the board's own local address is moved to the
    gateway origin, so no 127.0.0.1 URL reaches a client. Relative
    references and other hosts pass unchanged."""
    v = value.strip()
    if v.startswith("/") and not v.startswith("//"):
        return with_prefix(v, prefix)
    try:
        parts = urllib.parse.urlsplit(v)
        hostname = (parts.hostname or "").lower()
    except ValueError:
        return value
    if parts.scheme.lower() not in ("http", "https") or not hostname:
        return value
    if hostname not in LOCAL_HOSTS and parts.netloc.lower() != host.lower():
        return value
    path = with_prefix(parts.path or "/", prefix)
    return urllib.parse.urlunsplit(("https", host, path, parts.query, parts.fragment))


def scope_cookie(value, prefix):
    """A Set-Cookie from OctoPrint kept to this printer's path. OctoPrint
    behind X-Script-Name sets Path=/<printer>/ itself: that passes
    unchanged. A Path outside the prefix (one that would reach every
    printer on the shared origin) becomes "<prefix>/", and a Domain is
    dropped (host-only). No Path stays as it is: the browser's default is
    the request's directory, inside the prefix."""
    pieces = value.split(";")
    out = [pieces[0]]
    for attr in pieces[1:]:
        name, _, val = attr.partition("=")
        low = name.strip().lower()
        if low == "domain":
            continue
        if low == "path":
            path = val.strip()
            if not (path == prefix or path.startswith(prefix + "/")):
                attr = " Path=%s/" % prefix
        out.append(attr)
    return ";".join(out)


def scope_response_headers(pairs, prefix, host):
    """Response header pairs with Location and Set-Cookie kept to the prefix."""
    out = []
    for k, v in pairs:
        low = k.lower()
        if low == "location":
            v = scope_location(v, prefix, host)
        elif low == "set-cookie":
            v = scope_cookie(v, prefix)
        out.append([k, v])
    return out


# Content types a relative or derived camera alias may pass on (see
# Cameras). Such an alias reaches the board's local web front, which also
# fronts OctoPrint itself, or a path the board worked out rather than one the
# user typed: only pictures and picture streams go through.
CAMERA_TYPES = ("multipart/x-mixed-replace", "image/")
# Response headers of a camera that reach a client: what a picture needs. The
# rest is dropped, because the answer arrives on the origin all printers share:
# a camera's Set-Cookie (Path=/ or another printer's path), Clear-Site-Data or
# WWW-Authenticate would act on every printer, and Location or Link would show
# the camera's LAN address, which the alias hides.
CAMERA_RESPONSE_HEADERS = {
    "content-type",
    "content-disposition",
    "content-encoding",
    "cache-control",
    "pragma",
    "expires",
    "date",
    "age",
    "etag",
    "last-modified",
    "x-timestamp",
}
# A camera that answers with a page, or with an SVG picture that has a script:
# opened by its alias, it must not act as OctoPrint, whose origin it is on.
CAMERA_GUARD = [
    ["X-Content-Type-Options", "nosniff"],
    ["Content-Security-Policy", "sandbox allow-scripts"],
]
# --web-front auto (WebFronts): a relative camera URL ("/webcam/?action=stream",
# OctoPi's default) is fetched from this port on 127.0.0.1 -- OctoPi's haproxy,
# which serves /webcam/ next to OctoPrint; nginx on hosts that front OctoPrint
# with it -- or else from OctoPrint's own port, whichever answers that path
# with a picture. A probe gives up after FRONT_PROBE_SECONDS per step; its
# answer (found or not) is kept FRONT_CACHE_SECONDS; a path no front serves is
# warned about once per FRONT_WARN_SECONDS.
FRONT_PROBE_PORT = 80
FRONT_PROBE_SECONDS = 0.5
FRONT_CACHE_SECONDS = 60
FRONT_WARN_SECONDS = 3600
# The thread that watches the switch looks each second, and logs its errors this often.
WATCH_WARN_SECONDS = 600
# A relative stream URL no front serves, made from the configured snapshot URL
# (Board.relay_snapshots): this rate while the stream cap is off (nothing else
# would bound the polling), this boundary, this timeout for one snapshot.
SNAPSHOT_STREAM_FPS = 10
SNAPSHOT_BOUNDARY = "pinozcamsnapshot"
SNAPSHOT_SECONDS = 10


def is_hls_or_webrtc(url):
    """True for an HLS or WebRTC stream URL. The same rule as the plugin's
    camera._is_hls_or_webrtc_stream_url (and OctoPrint's own player choice):
    a webrtc* scheme, or a path ending in .m3u8 (a query does not hide it)."""
    parts = urllib.parse.urlparse(url)
    return parts.scheme.lower().startswith("webrtc") or parts.path.lower().endswith(".m3u8")


def absolute_target(url):
    """(scheme, host, port, path?query) of an absolute http(s) URL, or None.
    User info in the URL is not used."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    return (
        scheme,
        parts.hostname.lower(),
        port or (443 if scheme == "https" else 80),
        (parts.path or "/") + ("?" + parts.query if parts.query else ""),
    )


# How the board reaches one camera URL from OctoPrint's settings.
#   target: (scheme, host, port, path) for an absolute one, ("rel", path) for
#           one fetched from the local web front, None for none (blanked);
#   secret: it names a host, or its query holds more than mjpg-streamer's
#           "action" (a password may be in it), so it must never reach a
#           client -- not even inside a large response;
#   whole:  replaced only where it is a whole JSON string (a relative path
#           that is not secret), not inside longer strings;
#   strict: only a picture or picture stream may come back (CAMERA_TYPES).
#   signal: camera-streamer's own signalling address of a webrtc URL
#           (as target; direct video, live.py), else None.
CameraEntry = collections.namedtuple(
    "CameraEntry", "target secret whole strict signal", defaults=(None,)
)


def private_query(query):
    """True if a query holds anything but mjpg-streamer's "action" (stream,
    snapshot): a camera password or token may be in it."""
    return any(
        k.lower() != "action" for k, _ in urllib.parse.parse_qsl(query, keep_blank_values=True)
    )


def camera_form(path):
    """(path without its last "/", the query's fields as a set) of a camera
    address on the web front, to compare two spellings of it."""
    where, _, query = path.partition("?")
    return where.rstrip("/"), frozenset(urllib.parse.parse_qsl(query, keep_blank_values=True))


def camera_entry(raw):
    """The CameraEntry of a camera URL string from OctoPrint's settings, or
    None for one the gateway leaves alone (empty, an alias, another scheme).

    - http(s)://host...: fetched as it is.
    - //host/... (protocol-relative): as http://host/... .
    - /path (relative, as OctoPi's defaults): fetched from the local web front
      that serves it as a picture (Board.web_front), exactly that path.
    - WebRTC and HLS (is_hls_or_webrtc) cannot go through the HTTP tunnel:
      WebRTC media is ICE/UDP, and HLS needs the playlist's other paths, which
      the gateway never fetches. camera-streamer's WebRTC endpoint (a webrtc://
      or webrtcs:// URL whose path ends in /webrtc, e.g.
      webrtc://<host>/webcam/webrtc) becomes its MJPEG sibling /stream on the
      same host and port (http for webrtc, https for webrtcs; a host-less
      webrtc:///webcam/webrtc on the local web front), with no query. That
      path is fixed by this rule, never chosen by a client, and only a picture
      stream may come back. Anything else is blanked ("" in responses), so no
      LAN address reaches a remote client and OctoPrint's UI shows no stream
      (snapshots still work)."""
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or url.startswith(WEBCAM_PATH):
        return None
    if is_hls_or_webrtc(url):
        parts = urllib.parse.urlsplit(url)
        scheme, path = parts.scheme.lower(), parts.path.rstrip("/")
        target = signal_at = None
        if scheme in ("webrtc", "webrtcs") and (path == "/webrtc" or path.endswith("/webrtc")):
            stream = path[: -len("webrtc")] + "stream"
            if parts.netloc:
                base = ("https" if scheme == "webrtcs" else "http") + "://" + parts.netloc
                target, signal_at = absolute_target(base + stream), absolute_target(base + path)
            else:
                target, signal_at = ("rel", stream), ("rel", path)
        secret = bool(parts.netloc) or private_query(parts.query)
        return CameraEntry(target, secret, not secret, True, signal_at)
    low = url.lower()
    if low.startswith(("http://", "https://")):
        target = absolute_target(url)
        return CameraEntry(target, True, False, False) if target else None
    if url.startswith("//"):
        target = absolute_target("http:" + url)
        return CameraEntry(target, True, False, False) if target else None
    if url.startswith("/"):
        secret = private_query(urllib.parse.urlsplit(url).query)
        return CameraEntry(("rel", url), secret, not secret, True)
    return None


class ForeignAlias(ValueError):
    """A body posted to OctoPrint holds a camera alias this board did not
    issue for its current configuration."""


class AliasUnchecked(ValueError):
    """A JSON body posted to OctoPrint may hold a camera alias but is larger
    than MAX_JSON_REWRITE, so it is not parsed here and cannot be checked."""


def _json_escapable(text):
    """A regex (bytes) for `text` as it can appear inside a JSON string: each
    character literally or as a \\u escape, hex digits in either case."""
    out = []
    for ch in text:
        hexed = "%04x" % ord(ch)
        esc = "".join("[%s%s]" % (h, h.upper()) if h.isalpha() else h for h in hexed)
        out.append("(?:%s|\\\\u%s)" % (re.escape(ch), esc))
    return re.compile("".join(out).encode())


# The alias segment in any JSON spelling. restore_json parses a body only if
# it holds this: a camera alias cannot hide in a body without it.
ALIAS_SEGMENT = WEBCAM_PATH.strip("/").encode()
ALIAS_SEGMENT_IN_JSON = _json_escapable(WEBCAM_PATH.strip("/"))


def may_hold_alias(data):
    """True if `data` holds the alias segment in some JSON spelling. Reads
    the body in place (an upload is never copied or decoded); the regex runs
    only if the body holds "\\u00" at all, the start of every escape of an
    ASCII character, so a large upload costs two fast substring searches."""
    if ALIAS_SEGMENT in data:
        return True
    return b"\\u00" in data and ALIAS_SEGMENT_IN_JSON.search(data) is not None


def file_may_hold_alias(file):
    """may_hold_alias() for a body that is in a file, or True if it is
    UTF-16/32. Reads 1 MiB at a time and goes back to the start."""
    held, longest = b"", 6 * len(ALIAS_SEGMENT)  # "\\u005f" for each character
    file.seek(0)
    try:
        while True:
            piece = file.read(1024 * 1024)
            if not piece:
                return False
            if (not held and b"\x00" in piece[:4]) or may_hold_alias(held + piece):
                return True
            held = piece[-longest:]
    finally:
        file.seek(0)


def is_json_type(content_type):
    """True for application/json and any */*+json media type."""
    media = (content_type or "").split(";", 1)[0].strip().lower()
    return media == "application/json" or (media.endswith("+json") and "/" in media)


class Cameras:
    """Configured camera URLs and their same-origin aliases.

    With `origin` and `prefix` an alias is the full same-origin URL origin +
    prefix + "/__pinozcam_webcam/" + token, because a relative one cannot
    serve every client: OctoPod joins it to a base URL that ends in
    /<printer> already, so the prefix would stand there twice, and a browser
    would lose a prefix that is left out. The Worker strips the prefix, so
    the board still receives the path "/__pinozcam_webcam/<token>". Without
    origin and prefix the alias is that path.

    An alias is opaque: an HMAC of the URL as configured (keyed with the
    board key, so it stays the same across restarts and cannot be guessed or
    reversed). It carries nothing of the URL -- a camera password in its
    query string never reaches a client, Cloudflare or the log -- and it
    reaches exactly that one configured URL (or the one URL camera_entry
    derives from it), no other path on the camera's host. Relative URLs are
    fetched from the board's local web front; WebRTC and HLS URLs become an
    MJPEG alias or are blanked (camera_entry).

    `pairs` are the (stream, snapshot) URLs of one camera (camera_pairs): a
    relative stream URL whose snapshot URL is absolute can be made from that
    snapshot URL when no local front serves it (stand_in)."""

    def __init__(self, urls, key=b"", pairs=(), origin=None, prefix=None):
        self.key = key.encode() if isinstance(key, str) else bytes(key)
        self.raw_urls, self.raw_pairs = list(urls), list(pairs)
        self.base = origin + prefix if origin and prefix is not None else ""
        self.entries = {}
        for raw in urls:
            entry = camera_entry(raw)
            if entry is not None:
                self.entries[raw] = entry
        self.urls = sorted(self.entries)
        self.by_token = {self.token(u): u for u, e in self.entries.items() if e.target is not None}
        # Scanned for in responses too large to parse: the URLs that must
        # never leave. triggers (every URL) send a small body to the parser.
        self.forms = self.needles([u for u, e in self.entries.items() if e.secret])
        self.triggers = self.needles(self.urls)
        self.whole = {u: self.alias(u) for u, e in self.entries.items() if e.whole}
        self.parts = [(u, self.alias(u)) for u, e in self.entries.items() if not e.whole]
        self.snapshot_for = {}
        for stream, snap in pairs:
            se, pe = self.entries.get(stream), self.entries.get(snap)
            if (
                se is not None
                and se.target is not None
                and se.target[0] == "rel"
                and pe is not None
                and pe.target is not None
                and pe.target[0] != "rel"
            ):
                self.snapshot_for[stream] = snap

    def describe(self):
        """Where the cameras are reached, for the log: host:port pairs and
        "local web front" for relative ones; no paths or queries."""
        out = set()
        for e in self.entries.values():
            if e.target is None:
                out.add("(a WebRTC/HLS stream blanked)")
            elif e.target[0] == "rel":
                out.add("local web front")
            else:
                out.add("%s:%d" % e.target[1:3])
        return ", ".join(sorted(out)) or "none"

    def rebased(self, key, origin, prefix):
        """The same cameras for another identity (board key, origin, prefix)."""
        return Cameras(self.raw_urls, key, self.raw_pairs, origin, prefix)

    def token(self, url):
        return hmac.new(self.key, url.encode(), hashlib.sha256).hexdigest()[:32]

    def alias_path(self, url):
        """The path the board receives for a configured URL's alias; "" for one blanked."""
        entry = self.entries.get(url)
        if entry is not None and entry.target is None:
            return ""
        return WEBCAM_PATH + self.token(url)

    def alias(self, url):
        """The alias handed to clients: the full same-origin URL in protocol 2
        (the path without an origin); "" for one blanked."""
        path = self.alias_path(url)
        return self.base + path if path else ""

    def restored(self, s):
        """The configured URL a client's alias string stands for, or None.
        Exactly two forms are accepted for a token of the current
        configuration: the full alias this board hands out
        (origin + prefix + "/__pinozcam_webcam/" + token) and the bare path
        "/__pinozcam_webcam/" + token. Another origin, another printer's
        prefix, a prefixed path without origin, an unknown token or anything
        appended give None."""
        for head in (self.base + WEBCAM_PATH, WEBCAM_PATH) if self.base else (WEBCAM_PATH,):
            if s.startswith(head):
                view = view_path(s[len(head) - len(WEBCAM_PATH) :])
                if view is not None and view.name.startswith("view"):
                    # The page OctoApp was given instead.
                    return self.by_token.get(view.token)
                return self.by_token.get(s[len(head) :])
        return None

    def _url(self, path):
        """The configured URL behind an alias path, or None. A query or path
        a client appends (a cache buster) is ignored."""
        return self.by_token.get(path[len(WEBCAM_PATH) :].split("?", 1)[0].split("/", 1)[0])

    def lookup(self, path):
        """The CameraEntry behind an alias path, or None."""
        url = self._url(path)
        return None if url is None else self.entries[url]

    def typed(self, path):
        """The alias path of the camera a client asks for by the address it
        has in the printer's own network, or None. Printoid keeps OctoPi's
        /webcam/?action=stream for itself and never reads the alias from
        OctoPrint's settings. At home the web front answers that address;
        OctoPrint itself, behind the gateway, only has a 404 for it.

        A relative URL of the settings counts with every query field it has
        (one of them may be a password) and whatever the client appends. Else
        OctoPi's two addresses mean the first camera's stream and snapshot,
        wherever these are. So it reaches configured cameras only, for a
        client that is through the gateway's login, as an alias does."""
        want, fields = camera_form(path)
        for url, entry in self.entries.items():
            if (
                url.strip().startswith("/")
                and not url.strip().startswith("//")
                and entry.target is not None
            ):
                form, has = camera_form(url.strip())
                if (
                    form == want
                    and has <= fields
                    and dict(has).get("action") == dict(fields).get("action")
                ):
                    return self.alias_path(url)
        action = dict(fields).get("action")
        if want == "/webcam" and action in ("stream", "snapshot"):
            for pair in self.raw_pairs:
                url = pair[action == "snapshot"]
                if url in self.entries:
                    return self.alias_path(url) or None
        return None

    def stand_in(self, path):
        """(scheme, host, port, path) of the configured absolute snapshot URL
        that may stand in for the relative stream URL behind an alias path,
        or None. Never anything but that configured URL."""
        snap = self.snapshot_for.get(self._url(path))
        return None if snap is None else self.entries[snap].target

    def resolve(self, path, front=None):
        """(scheme, host, port, path) of the URL behind an alias path, or
        None. A relative one is on the local web front: `front` is its
        (scheme, host, port), or a function of the relative path that gives
        it or None (no front serves it); without one, None."""
        entry = self.lookup(path)
        if entry is None:
            return None
        if entry.target[0] != "rel":
            return entry.target
        if callable(front):
            front = front(entry.target[1])
        return None if front is None else front + (entry.target[1],)

    def _walk(self, value, swap):
        if isinstance(value, dict):
            return {k: self._walk(v, swap) for k, v in value.items()}
        if isinstance(value, list):
            return [self._walk(v, swap) for v in value]
        if isinstance(value, str):
            return swap(value)
        return value

    @staticmethod
    def _replace(pairs, whole=None):
        """A string function: a string equal to a key of `whole` becomes its
        value; otherwise each `old` (longest first) is replaced by its
        `new`."""
        pairs = sorted(pairs, key=lambda kv: -len(kv[0]))
        whole = whole or {}

        def swap(s):
            if s in whole:
                return whole[s]
            for old, new in pairs:
                if old in s:
                    s = s.replace(old, new)
            return s

        return swap

    @staticmethod
    def needles(urls):
        """Every URL in `urls` as the bytes it takes inside a JSON string in
        the forms real encoders write: raw UTF-8 or \\u-escaped non-ASCII
        (Python's ensure_ascii), "/" escaped as "\\/" (Tornado, PHP), "&<>'"
        escaped as \\u00XX (HTML-safe encoders), hex digits in either case.
        Arbitrary \\u escapes of plain ASCII letters are not covered: a body
        that holds a backslash-u is parsed instead (rewrite_json)."""
        out = set()
        for url in urls:
            for ascii_only in (False, True):
                base = json.dumps(url, ensure_ascii=ascii_only)[1:-1]
                for slash in (False, True):
                    s = base.replace("/", "\\/") if slash else base
                    for html in (False, True):
                        t = s
                        if html:
                            for ch in "&<>'":
                                t = t.replace(ch, "\\u%04x" % ord(ch))
                        out.add(t)
                        out.add(
                            re.sub(r"\\u([0-9a-f]{4})", lambda m: "\\u" + m.group(1).upper(), t)
                        )
        return sorted({n.encode("utf-8") for n in out if n})

    def rewrite_json(self, data):
        """Camera URLs in a JSON body from OctoPrint replaced by aliases (""
        for a blanked one): absolute ones also inside a longer string,
        relative ones where they are a whole string. Works on the parsed
        structure, so every valid encoding of a URL ("\\/", \\u escapes) is
        found. Raises ValueError for a non-empty body that does not parse:
        the caller must not pass it on (it cannot be checked), and for one
        that still holds a secret URL afterwards (in an object key, which
        the rewrite does not touch). An unchanged body comes back as it was."""
        if not self.urls or not data.strip():
            return data
        # Fast path, still exact: a URL can only hide behind an escape if the
        # body holds one ("\\/" or a backslash-u); without either it appears
        # in one of the plain forms. UTF-16/32 bodies (NUL bytes) are parsed.
        if (
            b"\\u" not in data
            and b"\\/" not in data
            and b"\x00" not in data[:4]
            and not any(n in data for n in self.triggers)
        ):
            return data
        try:
            obj = json.loads(data)
        except RecursionError:
            raise ValueError("JSON nested too deeply") from None
        new = self._walk(obj, self._replace(self.parts, self.whole))
        out = data if new == obj else json.dumps(new).encode()
        # The leak check after the rewrite: the forms a secret URL takes in
        # the output (json.dumps writes \\u escapes and plain "/").
        if any(n in out for n in self.forms):
            raise ValueError("a camera URL is still in the rewritten body")
        return out

    def scanner(self):
        """A CameraScan for a JSON body too large to parse here."""
        return CameraScan(self.forms)

    def restore_json(self, data, content_type=None):
        """Aliases in a JSON body posted to OctoPrint (a settings save) put
        back to the configured URLs, strictly: a string that is exactly an
        accepted alias (restored) becomes its URL; any other string holding
        "/__pinozcam_webcam/" -- another printer's alias, another origin, an
        unknown or stale token, the alias inside a longer string -- raises
        ForeignAlias, and the caller forwards nothing. So neither the public
        origin nor an alias ever reaches OctoPrint's config.yaml. Every JSON
        encoding is seen: the body is parsed whenever it holds the segment in
        any JSON spelling (may_hold_alias: literal or \\u-escaped characters)
        or is UTF-16/32. Any other body -- an upload, a G-code file, a zip --
        is returned as it is without being decoded or copied, so an upload
        costs no memory here (a Pi Zero 2 W has 512 MB for OctoPrint, the
        detector and this board). A body that matches but is larger than
        MAX_JSON_REWRITE is not parsed either: with a JSON `content_type` it
        raises AliasUnchecked (the caller refuses it), else it goes on as it
        is (OctoPrint reads JSON only from JSON requests). A body that does
        not parse goes on as it is. A blanked WebRTC/HLS URL has no alias to
        restore: a client that posts the blank back sets it blank
        (OctoPrint's own settings page posts only what changed)."""
        wide = b"\x00" in data[:4]
        if not wide and not may_hold_alias(data):
            return data
        if len(data) > MAX_JSON_REWRITE:
            if is_json_type(content_type):
                raise AliasUnchecked("JSON body too large to check for camera aliases")
            return data
        try:
            obj = json.loads(data)
        except (ValueError, RecursionError):
            return data
        for part, url in camera_parts(obj):  # OctoApp was told that the page does the turning
            view = view_path(
                url[len(self.base) :]
                if isinstance(url, str) and url.startswith(self.base)
                else None
            )
            for letter, key in TURNS if view is not None else ():
                if key in part:
                    part[key] = letter in view.name.partition("-")[2]

        def swap(s):
            if WEBCAM_PATH not in s:
                return s
            url = self.restored(s)
            if url is None:
                raise ForeignAlias(s)
            return url

        new = self._walk(obj, swap)
        return data if new == obj else json.dumps(new).encode()


def loggable(path):
    """A relative camera URL for the log: its query only if it holds nothing
    but mjpg-streamer's "action" (else a password may be in it)."""
    base, _, query = path.partition("?")
    if not query:
        return base
    return base + ("?(query hidden)" if private_query(query) else "?" + query)


def serves_picture(front, path):
    """True if `front` (scheme, host, port) answers a GET of `path` with a
    2xx picture or picture stream (CAMERA_TYPES). Only the status line and
    headers are read; a redirect is not followed (http.client never does)."""
    scheme, host, port = front
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=FRONT_PROBE_SECONDS)
    try:
        conn.request("GET", path, headers={"User-Agent": UA})
        res = conn.getresponse()
        return 200 <= res.status < 300 and (
            res.getheader("Content-Type") or ""
        ).lower().lstrip().startswith(CAMERA_TYPES)
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()  # also closes the response: a stream's body is never read


class WebFronts:
    """--web-front auto: for each relative camera path, the local web front
    that serves it as a picture, or None.

    Candidates, in order: FRONT_PROBE_PORT on 127.0.0.1 (OctoPi's haproxy
    serves /webcam/ on port 80), then OctoPrint's own port. Something that
    listens is not enough: port 80 may be an unrelated server, for example
    one that sends every request on to https. A candidate is chosen only if
    it answers exactly the configured path with a picture (serves_picture).
    The answer, found or not, is kept FRONT_CACHE_SECONDS and then asked
    again, so a front that starts after the board is found; a chosen front
    that stops answering with a picture is dropped at once (forget). A path
    that no candidate serves is warned about once per FRONT_WARN_SECONDS."""

    def __init__(self, octoprint_port):
        self.octoprint_port = octoprint_port
        self.lock = threading.Lock()
        self.known = {}  # path -> (front or None, monotonic time of the probe)
        self.warned = {}  # path -> monotonic time of its last warning

    def candidates(self):
        out = [("http", "127.0.0.1", FRONT_PROBE_PORT)]
        if self.octoprint_port != FRONT_PROBE_PORT:
            out.append(("http", "127.0.0.1", self.octoprint_port))
        return out

    def find(self, path, stand_in=False):
        """The front of `path`, or None. `stand_in`: the configured snapshot
        URL stands in for it (said in the warning)."""
        with self.lock:
            hit = self.known.get(path)
        if hit is not None and time.monotonic() - hit[1] < FRONT_CACHE_SECONDS:
            return hit[0]
        tried = self.candidates()
        front = next((c for c in tried if serves_picture(c, path)), None)
        now = time.monotonic()
        with self.lock:
            before = self.known.get(path, (False,))[0]
            self.known[path] = (front, now)
            warn = front is None and now - self.warned.get(path, -INF) >= FRONT_WARN_SECONDS
            if warn:
                self.warned[path] = now
            elif front is not None:
                self.warned.pop(path, None)  # served again: warn again if it stops
        if front is not None and front != before:
            log.info(
                "relative camera URL %s is served by %s:%d", loggable(path), front[1], front[2]
            )
        if warn:
            log.warning(
                "relative camera URL %s is not served on this board (tried %s); set an absolute "
                "camera URL (http://host:port/...) in OctoPrint's webcam settings%s",
                loggable(path),
                ", ".join("%s:%d" % c[1:] for c in tried),
                "; until then its stream is made from the configured snapshot URL"
                if stand_in
                else "",
            )
        return front

    def forget(self, path):
        with self.lock:
            self.known.pop(path, None)


class CameraLeak(Exception):
    """A response too large to rewrite carries a camera URL."""


class CameraScan:
    """Passes a body that is too large to parse on in pieces, holding back
    just enough bytes to see a camera URL that spans two pieces. feed()
    raises CameraLeak before any byte of a URL in one of Cameras.needles()'
    forms has gone out; the caller then ends the response."""

    def __init__(self, needles):
        self.needles = needles
        self.keep = max(map(len, needles)) - 1 if needles else 0
        self.carry = b""

    def feed(self, chunk):
        """The bytes of carry + chunk that are safe to send now."""
        buf = self.carry + bytes(chunk)
        for needle in self.needles:
            if needle in buf:
                raise CameraLeak()
        cut = max(0, len(buf) - self.keep)
        self.carry = buf[cut:]
        return buf[:cut]

    def flush(self):
        """What was held back, at the end of the body (already checked)."""
        out, self.carry = self.carry, b""
        return out


def multipart_boundary(content_type):
    """The delimiter line of a multipart/x-mixed-replace response, or None.
    As in Chrome, a boundary parameter that already starts with "--" is the
    whole delimiter (some cameras send it that way)."""
    ctype = content_type or ""
    if not ctype.lower().startswith("multipart/x-mixed-replace"):
        return None
    for param in ctype.split(";")[1:]:
        name, _, value = param.strip().partition("=")
        if name.strip().lower() == "boundary":
            value = value.strip().strip('"').encode("latin-1", "replace")
            if value:
                return value if value.startswith(b"--") else b"--" + value
    return None


class MultipartParts:
    """Splits a multipart/x-mixed-replace body into its parts as it arrives.

    A part ends after its Content-Length bytes; one without that header ends
    at the next delimiter, as browsers read it. Nothing inside a part is
    looked at: the thumbnail inside a JPEG has an end mark (FF D9) of its own
    and must not end the picture, and PNG parts pass as well. feed() raises
    ValueError on a body that does not parse; the caller then passes the rest
    on untouched."""

    HEAD_END = re.compile(rb"\r?\n\r?\n")

    def __init__(self, delimiter):
        self.delimiter = delimiter
        self.buf = bytearray()

    def feed(self, chunk):
        """Add `chunk`; returns the parts it completed, as
        (content type, body) pairs."""
        self.buf += chunk
        parts = []
        while True:
            part = self._next()
            if part is None:
                return parts
            parts.append(part)

    def _next(self):
        buf, delim = self.buf, self.delimiter
        at = buf.find(delim)
        if at < 0:
            if len(buf) > MAX_FRAME:
                raise ValueError("no boundary in %d bytes" % len(buf))
            return None
        head = self.HEAD_END.search(buf, at + len(delim))
        if head is None:
            if len(buf) - at > MAX_PART_HEADERS:
                raise ValueError("part headers longer than %d bytes" % MAX_PART_HEADERS)
            return None
        fields = {}
        for line in bytes(buf[at + len(delim) : head.start()]).decode("latin-1").splitlines():
            name, sep, value = line.partition(":")
            if sep:
                fields[name.strip().lower()] = value.strip()
        start = head.end()
        length = fields.get("content-length", "")
        if length.isdigit():
            if int(length) > MAX_FRAME:
                raise ValueError("a part of %s bytes" % length)
            end = start + int(length)
            if len(buf) < end:
                return None
            body = bytes(buf[start:end])
        else:
            end = buf.find(delim, start)
            if end < 0:
                if len(buf) - start > MAX_FRAME:
                    raise ValueError("a part longer than %d bytes" % MAX_FRAME)
                return None
            body = bytes(buf[start:end])
            if body.endswith(b"\r\n"):
                body = body[:-2]
            elif body.endswith(b"\n"):
                body = body[:-1]
        del buf[:end]
        return fields.get("content-type") or "image/jpeg", body


def mjpeg_part(delimiter, ctype, frame):
    """One part of a multipart camera stream under `delimiter`."""
    return (
        delimiter
        + b"\r\nContent-Type: "
        + ctype.encode("latin-1", "replace")
        + b"\r\nContent-Length: %d\r\n\r\n" % len(frame)
        + frame
        + b"\r\n"
    )


def fps_text(fps):
    return "%g fps" % fps if fps > 0 else "off"


VIEW_STREAM_HEADERS = [
    ["Content-Type", "application/octet-stream"],
    ["Cache-Control", "no-store, no-transform"],
    ["X-Content-Type-Options", "nosniff"],
]
VIEW_CSS = (
    "html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000;touch-action:none;"
    "-webkit-user-select:none;user-select:none;-webkit-touch-callout:none}"
    "video,img{position:fixed;left:50%;top:50%;width:100vw;height:100vh;object-fit:contain;"
    "transform:translate(-50%,-50%) rotate(var(--r,0deg)) scale(var(--h,1),var(--v,1))}"
    ".h{--h:-1}.v{--v:-1}.r{--r:-90deg}.r video,.r img{width:100vh;height:100vw}"
    "[hidden]{display:none}"
    "video[hidden]{display:block;opacity:0}"
    "p{position:fixed;left:0;right:0;bottom:0;margin:0;padding:8px;color:#fff;background:#0009;"
    "font:14px -apple-system,sans-serif;text-align:center}"
)
_view_scripts = []


def view_page(token, turn):
    """(headers, HTML) of the page for the camera `token`, turned as `turn`
    says (letters of TURNS); None when the plugin's scripts are not there. All
    in one answer; only its own two scripts and its style may run, and it can
    ask nobody but this gateway. It may be shown in a frame: how OctoApp shows
    it is not known, and there is nothing to click."""
    if not _view_scripts:
        try:
            for name in ("pinozcam_live.js", "pinozcam_view.js"):
                with open(os.path.join(HERE, "..", "static", "js", name), encoding="utf-8") as fh:
                    _view_scripts.append(fh.read())
        except OSError:
            del _view_scripts[:]
            return None

    def allowed(text):
        return "'sha256-%s'" % base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()

    policy = "; ".join(
        (
            "default-src 'none'",
            "script-src " + " ".join(map(allowed, _view_scripts)),
            "style-src " + allowed(VIEW_CSS),
            "img-src blob: data:",
            "connect-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
        )
    )
    page = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Camera</title>'
        '<meta name="viewport" '
        'content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">'
        "<style>%s</style></head>"
        '<body class="%s" data-camera="%s">'
        '<video id="video" muted autoplay playsinline disablepictureinpicture hidden></video>'
        '<img id="picture" alt="" hidden><p id="text" hidden></p>'
        "<script>%s</script><script>%s</script></body></html>"
        % (VIEW_CSS, " ".join(turn), token, _view_scripts[0], _view_scripts[1])
    )
    return [
        ["Content-Type", "text/html; charset=utf-8"],
        ["Cache-Control", "no-store"],
        ["Content-Security-Policy", policy],
        ["Referrer-Policy", "no-referrer"],
        ["X-Content-Type-Options", "nosniff"],
    ], page.encode()


class LinkSocket:
    """The gateway link's socket: one thread reads it while others write.

    OpenSSL allows one call at a time on a connection and Python's ssl does
    not enforce that: a read and a write that overlap spoil each other, and a
    healthy link ends with a false end of file or a bad record. So the
    connected socket never blocks, every call on it holds `turn`, and the
    waiting happens outside: a send stuck on a slow network never holds up
    the reader (a "pause", a "cancel").

    websocket-client uses this in place of the socket it connected. Its own
    locks let one reader and one sender in at a time. The timeout is the
    longest wait without any progress."""

    def __init__(self, sock):
        self.sock = sock
        self.turn = threading.Lock()
        self.timeout = sock.gettimeout()
        self._closed = False  # by this name websocket-client asks for it
        sock.setblocking(False)
        self.keep_unsent(LINK_UNSENT_BYTES)

    def keep_unsent(self, size):
        """So much may wait in the kernel until the network takes it."""
        if UNSENT_OPTION is not None:
            try:
                self.sock.setsockopt(socket.IPPROTO_TCP, UNSENT_OPTION, size)
            except OSError:  # an old kernel: as before
                pass

    def fileno(self):
        return self.sock.fileno()

    def gettimeout(self):
        return self.timeout

    def settimeout(self, timeout):
        self.timeout = timeout

    def _call(self, name, arg, event):
        while True:
            try:
                with self.turn:
                    # Never on a file number that another socket may have by now.
                    if self._closed:
                        raise OSError(errno.EBADF, "the gateway link is closed")
                    return getattr(self.sock, name)(arg)
            except ssl.SSLWantReadError:
                event = select.POLLIN
            except ssl.SSLWantWriteError:
                event = select.POLLOUT
            except BlockingIOError:  # ws:// (local tests)
                pass
            poll, timeout = select.poll(), self.timeout
            try:
                poll.register(self.sock, event)
            except ValueError:  # closed since: the next turn says so
                continue
            if not poll.poll(None if timeout is None else timeout * 1000):
                raise socket.timeout("timed out")

    def recv(self, size):
        return self._call("recv", size, select.POLLIN)

    def send(self, data):
        # After a wait _call repeats the same bytes, as OpenSSL demands. When
        # it gives up, part of a message may be out: nothing can follow that,
        # so the link ends here and the reader notices.
        try:
            return self._call("send", data, select.POLLOUT)
        except OSError:
            self.shutdown(socket.SHUT_RDWR)
            raise

    def shutdown(self, how):
        """End the TCP connection; wakes whoever waits for it. Not by
        SSLSocket.shutdown(): that drops the TLS state first, and a thread
        still at work would go on in plain text."""
        try:
            socket.socket.shutdown(self.sock, how)
        except OSError:
            pass

    def close(self):
        self.shutdown(socket.SHUT_RDWR)
        with self.turn:
            self._closed = True
            self.sock.close()


class BoardLink(websocket.WebSocket):
    """websocket-client's WebSocket on a LinkSocket."""

    def connect(self, url, **options):
        super().connect(url, **options)  # the handshakes: one thread, an ordinary socket
        self.sock = LinkSocket(self.sock)

    def close(self, *args, **options):
        super().close(*args, **options)  # does nothing after send_close()
        self.shutdown()


class Turns:
    """Which request is next. OctoPrint works on WORKERS requests at a time.
    Sent more, it lets them wait in the order they came, and an app's one
    small question stands behind the sixty files of a page a browser opens:
    5 s on a CM4 that prints, and OctoApp has given up by then. So they wait
    here (0.1 s in the same case): the one that matters most is next
    (Board.level), of those the client with the fewest at work, and one
    client's questions never take them all. The questions of all clients
    together leave a turn and some threads for commands.

    A request gives its turn back when OctoPrint has answered: passing the
    body on to a slow phone is not OctoPrint's work. What OctoPrint's thread
    pool does not answer (Board.works) needs no turn, only a thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.line = []  # Streams that wait, in the order they came
        self.threads = 0  # Streams that have one
        self.open = collections.Counter()  # the same for each client
        self.busy = 0  # those OctoPrint works on
        self.at_work = collections.Counter()  # the same for each client

    def join(self, s):
        with self.lock:
            self.line.append(s)

    def next(self):
        """Take the request that starts now out of the line; None: none may."""
        with self.lock:
            if self.threads >= MAX_STREAMS + MORE_ACTS:
                return None
            best, least, now = None, None, time.monotonic()
            for s in self.line:
                if s.level != ACT and (
                    self.threads >= MAX_STREAMS
                    or self.open[s.client] >= MAX_STREAMS - RESERVED_STREAMS
                ):
                    continue
                if not s.works:
                    rank = (ACT, 0)
                else:
                    mine, level = self.at_work[s.client], s.level
                    if self.busy >= WORKERS or (
                        level != ACT
                        and (mine >= WORKERS - RESERVED or self.busy >= WORKERS - RESERVED_ACTS)
                    ):
                        continue
                    if level > STATUS:
                        level = max(STATUS, level - int((now - s.waiting_since) / STEP_SECONDS))
                    rank = (level, mine)
                if best is None or rank < least:
                    best, least = s, rank
            if best is None:
                return None
            self.line.remove(best)
            self.threads += 1
            self.open[best.client] += 1
            if best.works:
                best.turn = True
                self.busy += 1
                self.at_work[best.client] += 1
            return best

    def heard(self, s):
        """OctoPrint has answered `s`. True: a turn is free."""
        with self.lock:
            return self._give_back(s)

    def done(self, s):
        with self.lock:
            self.threads -= 1
            self._less(self.open, s.client)
            self._give_back(s)

    def _give_back(self, s):
        if not s.turn:
            return False
        s.turn = False
        self.busy -= 1
        self._less(self.at_work, s.client)
        return True

    @staticmethod
    def _less(counter, client):
        counter[client] -= 1
        if not counter[client]:
            del counter[client]

    def leave(self, s):
        """`s` was cancelled: it no longer waits. False: it did not, or its turn has come."""
        with self.lock:
            if s not in self.line:
                return False
            self.line.remove(s)
            return True

    def clear(self):
        with self.lock:
            self.line.clear()


class Room:
    """What the bodies of all requests have in memory together. Each of them
    has its own limits, but 64 uploads at once would take 320 MB with those."""

    def __init__(self):
        self.lock = threading.Condition()
        self.kept = 0  # bytes in Body.data beyond the first CHUNK of each
        self.queued = 0  # bytes in Body.queue, or let in for it
        self.files = set()  # the bodies that need the disk (on_disk)
        self.disk = threading.Lock()  # one looks at the disk at a time; the link's thread never
        # Until when the link stood still, because a piece waited in let_in().
        self.held = 0.0

    def on_disk(self):
        """What the disk must still take: the copy that OctoPrint makes of each file, and what is
        not written yet of those that do not stay in memory. Uploads share the disk, so one alone
        cannot tell."""
        with self.lock:
            return sum(
                len(b) + (max(0, len(b) - b.written) if b.spills else 0) for b in self.files
            )

    def take(self, size):
        """Whether `size` more bytes may stay in memory; a negative one gives back."""
        with self.lock:
            if size > 0 and self.kept + size > BODY_MEMORY:
                return False
            self.kept += size
            return True

    def let_in(self, body, size):
        """Wait until `size` more bytes may be queued for `body`, and count them. False: it needs
        them no more. A piece that is longer than all the room is let in alone. While one waits,
        others have something queued, and whatever ends that wakes this one (give_back)."""
        with self.lock:
            while not (body.closed or body.broken) and (
                body.queued
                and body.queued + size > CREDIT_ONE
                or self.queued
                and self.queued + size > CREDIT_BYTES
            ):
                self.held = float("inf")
                self.lock.wait()
                self.held = time.monotonic()
            if body.closed or body.broken:
                return False
            self.queued += size
            return True

    def give_back(self, size):
        with self.lock:
            self.queued -= size
            self.lock.notify_all()


class Body:
    """What arrived of a request's body. The first MAX_JSON_REWRITE bytes stay
    in memory: every body that this board has to read fits there. A longer
    one, a G-code file, goes to a file without a name in the board's folder:
    99 MB in memory are too much for a Pi Zero 2 W, and /tmp is often memory
    itself. The file has no name, so nothing of it stays after a crash. A
    shorter one goes there, too, when the others fill the memory (Room).

    An SD card can take seconds for a write, and all other requests come
    through the thread that calls add(). So a body over SMALL_BODY has a
    thread of its own that keeps it, and add() only puts the piece in a
    queue. A gateway that waits for credit never sends more than fits in
    there; for an older one add() has to wait.

    `kept` is called after each piece, `failed` with the error when the disk
    is full: both by that thread, and never after close()."""

    def __init__(self, folder=None, kept=None, failed=None, room=None, saved=False):
        self.folder = folder
        self.saved = saved  # OctoPrint writes it to the disk, however short it is
        self.spills = False  # it does not stay in memory: it is in `file`, or soon
        self.written = 0  # bytes in `file`
        self.kept, self.failed = kept, failed
        self.room = room or Room()
        self.data = bytearray()
        self.counted = 0  # of `data`, in room.kept
        self.file = None
        self.size = 0  # that arrived
        self.stored = 0  # of it in `data` or `file`
        self.queue, self.queued = collections.deque(), 0
        self.cond = threading.Condition()
        self.writing = False  # the thread runs: `data` and `file` are its own
        self.closed = self.broken = False
        self.then = None  # finish()

    def __len__(self):
        return self.size

    def __bytes__(self):
        """All of it in memory: for a body that has to be read after all."""
        if self.file is None:
            return bytes(self.data)
        self.file.seek(0)
        return self.file.read()

    def add(self, payload):
        """Raises RuntimeError if the system has no thread for it."""
        with self.cond:
            if self.closed or self.broken:
                return
            self.size += len(payload)
            if not self.writing:
                if self.size <= SMALL_BODY:
                    self.data += payload
                    self.stored = self.size
                    return
                threading.Thread(target=self._write, daemon=True).start()
                self.writing = True
        # Not under self.cond: the thread that makes room needs it.
        if not self.room.let_in(self, len(payload)):
            return
        with self.cond:
            if self.closed or self.broken:  # since then
                self.room.give_back(len(payload))
                return
            self.queue.append(payload)
            self.queued += len(payload)
            self.cond.notify_all()

    def _less(self, size):
        """`size` bytes are queued no more. Under self.cond, and also with none of them when this
        body ends: add() may wait for that."""
        self.queued -= size
        self.room.give_back(size)

    def finish(self, then):
        """Nothing more comes: call `then` once all of it is kept."""
        with self.cond:
            if self.closed or self.broken:
                return
            if self.writing:
                self.then = then
                self.cond.notify_all()
                return
        then()

    def _write(self):
        error = None
        try:
            while True:
                with self.cond:
                    while not self.queue and self.then is None and not self.closed:
                        self.cond.wait()
                    if self.closed or not self.queue:
                        break
                    payload = self.queue[0]
                self._keep(payload)
                with self.cond:
                    if self.closed:
                        break
                    self.queue.popleft()
                    self._less(len(payload))
                    self.stored += len(payload)
                    self.cond.notify_all()
                if self.kept is not None:
                    self.kept()
            if self.file is not None and not self.closed:
                self.file.flush()
        except Exception as exc:  # noqa: BLE001 -- whatever it is, others wait for its room
            error = exc
        with self.cond:
            self.writing, self.broken = False, error is not None
            self.queue.clear()
            self._less(self.queued)
            closed = self.closed
            self.cond.notify_all()
            if closed:
                self._drop()
        if closed:
            return
        if error is None:
            self.then()
        elif self.failed is not None:
            self.failed(error)

    def _keep(self, payload):
        if self.file is None:
            size = len(self.data) + len(payload)
            more = max(0, size - CHUNK) - self.counted
            if size <= MAX_JSON_REWRITE and self.room.take(more):
                self.counted += more
                if self.saved:
                    self._need_disk()
                self.data += payload
                return
            self.spills = True
        self._need_disk()  # before anything is written
        if self.file is None:
            self.file = tempfile.TemporaryFile(dir=self.folder)
            self.file.write(self.data)
            self.written = len(self.data)
            self._forget()
        self.file.write(payload)
        self.written += len(payload)

    def _need_disk(self):
        """Raise ENOSPC if there is no room for this body beside the others. (A file of up to
        SMALL_BODY does not come here: it is nothing beside KEEP_FREE.)"""
        with self.room.disk:
            with self.room.lock:
                self.room.files.add(self)
            # In this order: what another body writes in between counts twice, and is never missed.
            needed = self.room.on_disk()
            if shutil.disk_usage(self.folder or tempfile.gettempdir()).free < KEEP_FREE + needed:
                with self.room.lock:
                    self.room.files.discard(self)  # it ends here: the next one can have its room
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    def take(self):
        """The body for http.client: None, the bytes, or the file from its
        start."""
        if self.file is None:
            return self.data or None
        self.file.seek(0)
        return self.file

    def _forget(self):
        self.data = bytearray()
        self.room.take(-self.counted)
        self.counted = 0

    def _drop(self):
        self._forget()
        with self.room.lock:
            self.room.files.discard(self)
        if self.file is not None:
            try:
                self.file.close()
            except OSError:  # what it still had to write does not matter
                pass

    def close(self):
        """Never waits for the disk: a write that runs ends first, and its
        thread then gives the file back."""
        with self.cond:
            self.closed, self.size = True, 0
            self.queue.clear()
            self._less(self.queued)
            self.cond.notify_all()
            if not self.writing:
                self._drop()


class Stream:
    """One relayed HTTP request. Dispatch to the local server and
    cancellation compete for one lock: a request cancelled (or rejected)
    before dispatch never reaches OctoPrint or a camera; one cancelled after
    has an unknown outcome and is never sent again."""

    def __init__(self, meta, generation=None, folder=None, kept=None, failed=None, room=None):
        self.meta = meta
        self.id = meta["id"]
        # The board's generation at arrival: the remote session it belongs to.
        self.generation = generation
        self.body = Body(
            folder,
            kept and (lambda: kept(self)),
            failed and (lambda e: failed(self, e)),
            room,
            saved=meta.get("method") == "POST"
            and bool(UPLOADS.match(plain_path(meta.get("path")))),
        )
        self.allowed = CREDIT_FREE  # so much of its body the gateway may send (Board.credit)
        self.dealt = 0  # when it was allowed more last
        self.cancelled = threading.Event()
        self.running = threading.Event()  # cleared while the gateway asks us to pause
        self.running.set()
        self.conn = None
        self.lock = threading.Lock()
        self.dispatched = False
        self.ended = False  # its req_end arrived: the upload is whole and waits for dispatch
        self.expired = False  # dropped by the upload idle deadline (answered 408)
        # The last word from the gateway about it (an upload's inactivity clock).
        self.asked = self.touched = time.monotonic()
        self.client = self.waiting_since = None  # who asks, since when it waits (Board.answer)
        self.works = True  # OctoPrint's thread pool answers it (Board.works)
        self.level = NORMAL  # how much it matters (Board.level)
        self.turn = False  # and is at it now (Turns)
        # The data link that the rest of the answer, or of the upload, takes (datalink.py). None:
        # the board link. size: of the answer's body, if known; sent: of it; began: when.
        self.down = self.up = self.size = self.began = None
        # shown: when a picture went out last (DataLink.leave_out). took: the last piece on the
        # board link, in seconds.
        self.sent = self.shown = self.took = 0
        self.answered, self.moved = threading.Event(), False  # the gateway's word on `down`

    def beyond(self):
        """How many bytes of its body may be on their way or wait for the disk, beyond the
        CREDIT_FREE that every upload has."""
        most = len(self.body) if self.ended else self.allowed
        return max(0, most - self.body.stored - CREDIT_FREE)

    def touch(self, end=False):
        """Note word from the gateway about this upload (a body chunk, or
        with `end` its req_end). False once it was cancelled or expired: the
        caller drops what came. Under the lock, so the idle deadline sees
        either this word or none of it (expire_idle)."""
        with self.lock:
            if self.cancelled.is_set():
                return False
            self.touched = time.monotonic()
            if end:
                self.ended = True
            return True

    def expire_idle(self, seconds):
        """One atomic step for the upload idle deadline: True only if the
        upload has had no word for `seconds`, has not ended, is not
        dispatched and not cancelled, and nothing of it still waits for the
        disk -- it is then marked expired and cancelled, so dispatch can no
        longer claim it, and the caller answers 408. If dispatch (or the
        upload's end) won, nothing changes. The time in which the link stood
        still does not count: no client was heard then."""
        with self.lock:
            if (
                self.dispatched
                or self.ended
                or self.body.queued
                or self.cancelled.is_set()
                or time.monotonic() - max(self.touched, self.body.room.held) <= seconds
            ):
                return False
            self.expired = True
            self.cancelled.set()
        self.running.set()
        return True

    def begin(self):
        """Claim the request for dispatch; False once it was cancelled."""
        with self.lock:
            if self.cancelled.is_set():
                return False
            self.dispatched = True
            return True

    def cancel(self):
        with self.lock:
            self.cancelled.set()
        self.running.set()
        conn = self.conn
        if conn is not None and conn.sock is not None:
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Socket:
    """One relayed WebSocket. Messages from the app go into a bounded queue
    (MAX_SOCKET_QUEUE bytes and MAX_SOCKET_MESSAGES messages) that a writer
    thread sends to OctoPrint, in order; those that arrive before OctoPrint
    accepted the upstream socket wait in it. The gateway receiver never
    blocks on OctoPrint: a socket whose queue fills (OctoPrint is not reading
    it) is closed, the others go on. A send that takes longer than the
    socket's timeout (SOCKET_WRITE_SECONDS) closes it too. The writer thread
    ends after SOCKET_IDLE_SECONDS with nothing to send and is started again
    by the next message, so an idle socket holds only its reader thread.

    `allowed` (a function) says whether the remote session the socket was
    opened in is still on (not expired, not switched off or replaced). It is
    asked when OctoPrint's socket is attached and before every send: once
    it says no, the socket is closed and what is queued is dropped, never
    sent."""

    def __init__(self, allowed=None):
        self.allowed = allowed or (lambda: True)
        self.conn = None
        self.client = None  # who it is (ClientTracker)
        # What it calls itself (client_label), and from where.
        self.name = self.ip = None
        self.session = None  # session_hash of what it logged in with (on_frame)
        self.opened = time.monotonic()
        self.pending = collections.deque()
        self.pending_bytes = 0
        self.closed = False
        self.sending = False
        self.writer = False  # a writer thread is running (or starting)
        self.peak_msgs = self.peak_bytes = 0
        self.cond = threading.Condition()

    @staticmethod
    def _send(conn, kind, payload):
        if kind == KIND_TEXT:
            conn.send(payload.decode("utf-8", "replace"))
        else:
            conn.send_binary(payload)

    def _start_writer(self):
        """Under self.cond: make sure a writer thread runs once there is a conn."""
        if self.conn is not None and not self.writer:
            self.writer = True
            threading.Thread(target=self._write, daemon=True).start()

    def forward(self, kind, payload):
        """Queue one message. False when the queue is full (bytes or
        messages): the caller closes this socket."""
        with self.cond:
            if self.closed:
                return True
            if (
                len(self.pending) >= MAX_SOCKET_MESSAGES
                or self.pending_bytes + len(payload) > MAX_SOCKET_QUEUE
            ):
                return False
            self.pending.append((kind, payload))
            self.pending_bytes += len(payload)
            self.peak_msgs = max(self.peak_msgs, len(self.pending))
            self.peak_bytes = max(self.peak_bytes, self.pending_bytes)
            self._start_writer()
            self.cond.notify()
            return True

    def _discard(self):
        """Under self.cond: closed for good, nothing queued is sent."""
        self.closed = True
        self.pending.clear()
        self.pending_bytes = 0

    def attach(self, conn):
        """Bind OctoPrint's socket and start sending what is queued. False
        when this socket was closed meanwhile (remote access turned off, the
        client left) or its session is over now (the lease or the auto-off
        ran out while OctoPrint answered): the caller must close conn, and
        nothing queued is sent."""
        with self.cond:
            if self.closed:
                return False
            if not self.allowed():
                self._discard()
                return False
            self.conn = conn
            if self.pending:
                self._start_writer()
        return True

    def _write(self):
        conn = self.conn
        while True:
            with self.cond:
                while not self.pending and not self.closed:
                    if (
                        not self.cond.wait(SOCKET_IDLE_SECONDS)
                        and not self.pending
                        and not self.closed
                    ):
                        self.writer = False
                        return  # idle: this thread ends, the socket stays open
                if self.closed:
                    break
                if not self.allowed():
                    self._discard()  # the session ended with this queued: dropped, not sent
                    break
                kind, payload = self.pending.popleft()
                self.pending_bytes -= len(payload)
                self.sending = True
            try:
                self._send(conn, kind, payload)
            except Exception:  # noqa: BLE001  (a timeout too: OctoPrint is not reading)
                with self.cond:
                    self.sending = False
                    self._discard()
                break
            with self.cond:
                self.sending = False
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    def close(self):
        """Final: drops what is queued, and a later attach() is refused.
        Never blocks: a writer thread closes OctoPrint's socket (one is
        started if none runs); one stuck in a send is woken by shutting the
        socket down."""
        with self.cond:
            self._discard()
            conn, busy = self.conn, self.sending
            self._start_writer()
            self.cond.notify_all()
        if conn is not None and busy:
            try:
                conn.abort()
            except Exception:  # noqa: BLE001
                pass


def session_hash(session):
    """What ties an app's socket to its login (Board.app_sockets): a hash of
    OctoPrint's session, in memory only; None for anything else."""
    return (
        hashlib.sha256(session.encode()).hexdigest()
        if session and isinstance(session, str)
        else None
    )


def client_label(ua):
    """(name, device) for the plugin's status chip: an app's name, or the
    browser and the device it runs on."""
    low = ua.lower()
    for app in CLIENT_APPS:
        if app.lower() in low:
            return app, ""
    if ua == PRINTOID_UA:
        return "Printoid", ""
    if low.startswith("okhttp/"):
        # OkHttp's default User-Agent: an Android app that does not name itself
        # (OctoRemote sends "okhttp/4.9.1").
        return "Android app", ""
    device = next(
        (
            name
            for marker, name in (
                ("iPhone", "iPhone"),
                ("iPad", "iPad"),
                ("Android", "Android"),
                ("Macintosh", "Mac"),
                ("Windows", "Windows"),
                ("Linux", "Linux"),
            )
            if marker in ua
        ),
        "",
    )
    if "Edg" in ua:
        browser = "Edge"
    elif "Firefox/" in ua or "FxiOS" in ua:
        browser = "Firefox"
    elif "Chrome/" in ua or "CriOS" in ua:
        browser = "Chrome"
    elif "Safari/" in ua:
        browser = "Safari"
    else:
        browser = ua.split("/", 1)[0][:24] or "Unknown"
    return browser, device


class ClientTracker:
    """Who is using the gateway, for the plugin's status chip.

    Only requests that passed the gateway's password reach the board, so
    every entry is a logged-in client. Keyed by label and address; the
    address is never written out. Traffic means what the client asked for:
    requests and the messages it sends, not what OctoPrint pushes to it.
    """

    def __init__(self, path, host, notify=None, printer=None, origin=None):
        self.path, self.host = path, host
        self.notify_path = notify or os.path.join(
            os.path.dirname(os.path.abspath(path)), NOTIFY_NAME
        )
        # The board's gateway state for the plugin: online, connecting, off,
        # identity_mismatch, incompatible_gateway, conflict, auth_failed,
        # not_found or duplicate, and since when (epoch s).
        self.printer, self.origin = printer, origin
        self.build = None  # the gateway's, from its last hello
        self.state, self.since = "off", time.time()
        self.lock = threading.Lock()
        self.clients = {}
        self.connected = False
        self.enabled = True
        self.control_version = None  # the plugin's control file this board has applied
        self.dirty = threading.Event()

    def changed(self):
        """Something the chip shows may have changed: write and notify now."""
        self.dirty.set()

    def set_state(self, state, keep_failure=False):
        """A new gateway state. With `keep_failure`, a failure state the
        last attempt left (FAILURE_STATES) stays until another outcome."""
        with self.lock:
            if keep_failure and self.state in FAILURE_STATES:
                return
            if state != self.state:
                self.state, self.since = state, time.time()
                self.dirty.set()

    def set_identity(self, printer, origin, host):
        with self.lock:
            self.printer, self.origin, self.host = printer, origin, host
            self.dirty.set()

    def key_for(self, meta):
        headers = meta.get("headers") or []
        ua = next((v for k, v in headers if k.lower() == "user-agent"), "")
        ip = meta.get("ip", "")
        if ua.startswith("pinozcam-"):
            return None  # our own checks (the plugin's Test button, scripts) are nobody
        now = time.time()
        with self.lock:
            if not ua:
                # Some app sockets carry no User-Agent: credit the address's latest client.
                same = [k for k, c in self.clients.items() if c["ip"] == ip]
                if same:
                    return max(same, key=lambda k: self.clients[k]["last"])
            name, device = client_label(ua)
            if name == "Android app":
                # An unnamed OkHttp socket from the address of a named app that is
                # active right now belongs to that app (Printoid's WebSocket).
                same = [
                    k
                    for k, c in self.clients.items()
                    if c["ip"] == ip
                    and c["name"] in CLIENT_APPS
                    and now - c["last"] <= CLIENT_IDLE
                ]
                if same:
                    return max(same, key=lambda k: self.clients[k]["last"])
            key = hashlib.sha256(("%s|%s|%s" % (name, device, ip)).encode()).hexdigest()[:12]
            c = self.clients.get(key)
            if c is None or (
                c["open"] <= 0
                and now - c["last"] > (CLIENT_GRACE if c["persist"] else CLIENT_IDLE)
            ):
                self.clients[key] = {
                    "name": name,
                    "device": device,
                    "ip": ip,
                    "start": now,
                    "last": now,
                    "open": 0,
                    "persist": False,
                }
                self.dirty.set()
                # The User-Agent as it came: the log then tells how to name an app
                # that client_label does not know yet.
                log.info(
                    "client arrived: %s%s | UA %r",
                    name,
                    " on " + device if device else "",
                    ua[:300],
                )
            c = self.clients[key]
            app = APP_REQUESTS.get(
                ((meta.get("method") or "").upper(), (meta.get("path") or "").split("?", 1)[0])
            )
            if app and c["name"] == "Android app":
                c["name"] = app
                self.dirty.set()
                log.info("client named by its requests: %s", app)
            return key

    def seen(self, key, opened=0, persist=False):
        """persist: the client holds a WebSocket, so the plugin may count it
        gone soon after its last connection closes rather than waiting out
        the gap between two polls."""
        with self.lock:
            c = self.clients.get(key)
            if c is not None:
                c["last"] = time.time()
                c["open"] = max(0, c["open"] + opened)
                c["persist"] = c["persist"] or persist
                if opened:
                    self.dirty.set()

    def write_forever(self):
        """Rewrite the file on every change (a burst coalesced into one
        write) and at least every 2 s, which tells the plugin we are alive."""
        notify = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        while True:
            changed = self.dirty.wait(2)
            if changed:
                time.sleep(0.05)
                self.dirty.clear()
            now = time.time()
            with self.lock:
                for k in [
                    k
                    for k, c in self.clients.items()
                    if c["open"] <= 0 and now - c["last"] > CLIENT_FORGET
                ]:
                    del self.clients[k]
                state = {
                    "updated": now,
                    "gateway": {
                        "connected": self.connected,
                        "host": self.host,
                        "enabled": self.enabled,
                        "control": self.control_version,
                        "state": self.state,
                        "printer": self.printer,
                        "origin": self.origin,
                        "build": self.build,
                        "since": self.since,
                    },
                    "clients": [
                        dict(
                            key=k,
                            name=c["name"],
                            device=c["device"],
                            start=c["start"],
                            last=c["last"],
                            open=c["open"],
                            persist=c["persist"],
                        )
                        for k, c in self.clients.items()
                    ],
                }
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w") as fh:
                    json.dump(state, fh)
                os.replace(tmp, self.path)
            except OSError as exc:
                log.warning("could not write %s: %s", self.path, exc)
                continue
            if changed:
                try:
                    notify.sendto(b"board", self.notify_path)
                except OSError:
                    pass  # the plugin is not listening; it still reads the file every 2 s


class Poll:
    """A client of OctoPrint's socket that has no WebSocket: it asks again and
    again (SockJS, "xhr"). OctoApp does after a restart of OctoPrint."""

    name = APP_NAME

    def __init__(self):
        # `session` as in Socket; `say` is (event, Visit, told) for the next answer.
        self.session = self.say = None
        self.busy, self.opened = 0, time.monotonic()
        self.seen = self.opened

    def lasts(self):
        return self.busy > 0 or time.monotonic() - self.seen < VIEW_START_SECONDS

    def add(self, body):
        """An answer of OctoPrint's with our event in it. (To end a waiting
        request at once would end its session in OctoPrint.)"""
        if self.say and body[:1] in (b"a", b"h"):
            (event, visit, told), self.say = self.say, None
            visit.told, visit.told_at = told, time.monotonic()
            return b"a[" + event.encode() + (b"," + body[2:] if body[:2] == b"a[" else b"]\n")
        return body


class Visit:
    """One opening of OctoApp: a session OctoPrint gave it (/api/login), which
    its socket logs in with. `mark` is its part of the page's address, so a
    request for the page tells whose it is. `state` is what it has:
      None      nothing yet: it has not read the settings
      "wait"    the page's address, and did not ask for the page yet
      "page"    the page's address, and it did
      "left"    the page's address, and is left alone
      "mjpeg"   the usual address
    `told`: it was sent OctoPrint's event, and gets this with the settings;
    `read`: when it did. `again`: tell it once more, that long after."""

    mark = state = told = read = again = None
    given = told_at = -INF
    shown = False  # with "mjpeg": somebody opened the MJPEG stream since

    def __init__(self):
        self.born = time.monotonic()


class Board:
    # The plugin's setting "WebRTC video in OctoApp" (control.json; None: not told yet), and what
    # of it was applied.
    control_app, app_was = None, False
    # The OctoPrint that started this board (--parent-pid). None: started by hand, it runs on.
    parent_pid = None
    login_names = LOGIN_HEADERS  # with the names in config.yaml, read with the cameras
    far_ahead = None  # the deadline before_deadline refused last as too far ahead
    gives_credit = False  # the gateway of this link waits for it (serve, credit)
    door, takes_push = None, False  # push.Door; the gateway of this link knows {"op": "push"}
    credit_lock = threading.Lock()  # Stream.allowed and what is left of CREDIT_BYTES
    _pictures = None  # picture_store
    data = None  # the second connection, for large bodies (datalink.py)

    def __init__(
        self,
        url,
        key,
        port,
        cameras,
        max_fps=DEFAULT_FPS,
        ping="text",
        clients=None,
        control_path=None,
        config_path=None,
        web_front="auto",
        identity=None,
        gateway_config_path=None,
    ):
        self.url, self.key, self.port, self.cameras = url, key, port, cameras
        # Who this board is on the gateway (Identity, from gateway.json). url
        # and key follow it, and so does the prefix every request must carry
        # (prefix_of). Without one nothing is ever dialled (serve refuses) and
        # the prefix is None.
        self.identity = None
        self.prefix = self.origin = None
        if identity is not None:
            self.set_identity(identity)
        # gateway.json, re-read when it changes (check_gateway_config).
        self.gateway_config_path = gateway_config_path
        self.gateway_raw = self.read_raw(gateway_config_path) if gateway_config_path else None
        self.exit_code = None  # set when the board must stop (its gateway.json went away)
        self.new_key_until = -INF  # time.monotonic(): KEY_SPREAD_SECONDS after a new key
        # Where relative camera URLs are fetched: --web-front, or on auto WebFronts (web_front).
        self.web_front_setting = web_front
        self.control_path = control_path
        # OctoPrint's config.yaml: camera URLs are read again when it changes,
        # so a new camera URL is rewritten (and reachable) without a restart.
        self.config_path, self.config_stamp = config_path, None
        # enabled, session, generation and ws change together under
        # state_lock. Every switch-off bumps the generation, and so does a
        # change of the applied session while on (the plugin switched off and
        # on again between two looks at its file: a new "session"). Work
        # started under an older generation -- a gateway handshake, an app
        # socket and what is queued for it, a request -- is closed or dropped
        # instead of carried into the new session.
        self.state_lock = threading.Lock()
        self.generation = 0
        self.duplicate_generation = None  # the generation another board took the link over in
        self.enabled, self.control_version, self.session = False, None, None
        # max_fps is read for every frame: a new "Video speed (fps)" applies
        # to streams already open. default_fps is --max-fps, used while the
        # control file names none.
        self.default_fps = max_fps
        # The lease the control file holds as this process starts. Without a
        # saved anchor of it (ANCHOR_FILE: another boot, a missing or broken
        # file) nothing tells how old it is, so it is not trusted: only a
        # lease written after the start (a renewal) turns remote access on.
        # Set by the first read_control that gets a known answer. A start
        # look that says nothing is tried again for about 1 s
        # (START_READ_RETRIES); the first known answer then is the start
        # exactly as without the error. Still nothing after that: the first
        # lease read later is the baseline, never a lease taken as new.
        self.start_lease = START_UNKNOWN
        self.enabled, self.control_version, fps = self.read_control()
        if self.control_path:
            for pause in START_READ_RETRIES:
                if self.start_lease is not START_UNKNOWN:
                    break
                _sleep(pause)
                self.enabled, self.control_version, fps = self.read_control()
            if self.start_lease is START_UNKNOWN:
                log.warning(
                    "control.json could not be read as the board started (%d tries): off until "
                    "the plugin renews its lease",
                    1 + len(START_READ_RETRIES),
                )
        self.session = self.control_session if self.enabled else None
        self.max_fps = max_fps if fps is None else float(fps)
        # New work (a request, an app socket, a message) is taken only before
        # this monotonic instant: the nearer of the auto-off and the lease. The
        # receiver checks it itself, so expiry stops dispatch at once, not at
        # the next look at the control file.
        self.permit_until = self.control_until if self.enabled else -INF
        # A text "ping" is answered by the object's auto-response, without
        # waking it, and leaves the time there: the gateway sees when a board
        # without power went silent. A protocol ping leaves nothing. At most
        # 3,456 messages a day, which bill as 173 of the 100,000 requests.
        self.ping = ping
        self.clients = clients
        self.ws = None
        self.send_lock = threading.Lock()
        self.view_lock = threading.Lock()  # tell_view
        self.streams = {}
        self.room = Room()
        self.turns = Turns()
        self.sockets = {}
        self.data = None if datalink is None else datalink.DataLink(self, log)
        self.live = (
            None
            if live is None
            else live.LiveSessions(
                self.live_source,
                os.path.join(os.path.dirname(gateway_config_path), LIVE_NAME)
                if gateway_config_path
                else None,
                log,
            )
        )
        self.live_finder = None if live is None else live.Finder()
        self.app_logins = collections.OrderedDict()  # see remember_app
        # The tag of a page's address, and when an app asked for it last.
        self.app_asked = collections.OrderedDict()
        self.app_polls = collections.OrderedDict()  # id in SockJS -> Poll
        self.app_lock = threading.RLock()
        self.stats = {
            "requests": 0,
            "sockets": 0,
            "bytes_down": 0,
            "bytes_up": 0,
            "msgs_sent": 0,
            "msgs_recv": 0,
            "pings": 0,
            "pongs": 0,
            "ws_queue_peak_msgs": 0,
            "ws_queue_peak_bytes": 0,
            "refused": 0,
            "waited": 0,
            "late": 0,
        }

    def permitted(self, generation=None):
        """Whether new work may be dispatched now; with `generation`, also
        that no switch-off happened since it (the work belongs to the
        session that was on then)."""
        return (
            self.enabled
            and time.monotonic() < self.permit_until
            and (generation is None or generation == self.generation)
        )

    # -- gateway connection ------------------------------------------------

    def _send(self, data, opcode, ws=None):
        ws = ws or self.ws
        if ws is None:
            raise ConnectionError("gateway not connected")
        with self.send_lock:
            ws.send(data, opcode)
            if (
                opcode in (websocket.ABNF.OPCODE_TEXT, websocket.ABNF.OPCODE_BINARY)
                and data != "ping"
            ):
                self.stats["msgs_sent"] += 1

    def send_json(self, obj):
        self._send(json.dumps(obj, separators=(",", ":")), websocket.ABNF.OPCODE_TEXT)

    def send_frame(self, kind, sid, payload):
        self.stats["bytes_down"] += len(payload)
        self._send(bytes([kind]) + sid.to_bytes(4, "big") + payload, websocket.ABNF.OPCODE_BINARY)

    def send_body(self, s, payload):
        """A piece of the answer to `s`, on the link that its body takes."""
        if self.data is not None:
            self.data.choose(s)
            if s.cancelled.is_set():
                return
        if s.down is None:
            began = time.monotonic()
            self.send_frame(KIND_BODY, s.id, payload)
            s.took = time.monotonic() - began
        else:
            self.data.give_way(s)
            self.stats["bytes_down"] += len(payload)
            data = bytes([KIND_BODY]) + s.id.to_bytes(4, "big") + payload
            self.data.send(s.down, data, websocket.ABNF.OPCODE_BINARY)
        s.sent += len(payload)

    def send_end(self, s):
        """The end of an answer's body: behind it, so on the same link."""
        end = {"op": "end", "id": s.id}
        if s.down is None or not s.moved:  # cancelled before the gateway answered
            self.send_json(end)
        else:
            self.data.send(
                s.down, json.dumps(end, separators=(",", ":")), websocket.ABNF.OPCODE_TEXT
            )

    def broke(self, s):
        """The data link of `s` ended, or a piece came on the wrong link: how
        much of the body arrived is not known, so the request ends."""
        s.cancel()
        if not s.dispatched:
            self.drop_stream(s)
        msg = "the connection for large transfers broke"
        try:
            self.send_json({"op": "err", "id": s.id, "status": 502, "msg": msg})
        except Exception:  # noqa: BLE001 -- the board link is gone, too
            pass

    def report(self):
        while True:
            time.sleep(STATS_SECONDS)
            store = self.picture_store()
            if store is not None:
                store.prune()
            log.info("stats %s", json.dumps(self.stats, separators=(",", ":")))

    def end_live(self, why):
        """End every direct video session. Not part of drop_all(): a gateway
        link that breaks for a moment does not stop the video, the lease of
        each session does (live.LEASE_SECONDS). What takes the permission
        away does, at once."""
        sessions = getattr(self, "live", None)
        if sessions is not None:
            sessions.close_all(why)

    # -- identity --------------------------------------------------------

    def set_identity(self, identity):
        """Take `identity` (Identity) for the next link: url, key, prefix, origin."""
        self.identity = identity
        self.url, self.key = board_url(identity), identity.key
        self.prefix, self.origin = prefix_of(identity), identity.origin
        cameras = getattr(self, "cameras", None)
        if cameras is not None:
            # Aliases are made from the key, the origin and the prefix.
            self.cameras = cameras.rebased(identity.key, identity.origin, self.prefix)

    def set_state(self, state, keep_failure=False):
        setter = getattr(self.clients, "set_state", None)
        if setter is not None:
            setter(state, keep_failure)

    @staticmethod
    def read_raw(path):
        """The bytes of a small file, or None if it cannot be read."""
        try:
            with open(path, "rb") as fh:
                return fh.read(64 * 1024)
        except OSError:
            return None

    def check_gateway_config(self):
        """One look at gateway.json (the plugin rewrites it atomically). A new
        credential version only drops the clients still connected with the old
        credentials (the Worker closes them as well); a new origin, printer,
        install or key closes the link, and the board dials with the new
        identity, with camera aliases made from it. A file that does not
        parse keeps the identity in use (logged once per version of the
        file); a file that is gone stops the board with exit status 2 (the
        plugin removed this printer)."""
        path = getattr(self, "gateway_config_path", None)
        if not path:
            return
        # Compared by content, not by mtime/size/inode: two atomic writes of
        # the same size within one timestamp tick can reuse the freed inode
        # and look unchanged. The file is a few hundred bytes.
        raw = self.read_raw(path)
        if raw is None:
            if not os.path.exists(path):
                log.error("gateway.json is gone (%s): stopping", path)
                self.stop(2)
            return
        if raw == self.gateway_raw:
            return
        self.gateway_raw = raw
        try:
            ident = read_gateway_config(path)
        except GatewayConfigError as exc:
            log.warning("%s; keeping the identity in use", exc)
            return
        old = self.identity
        if ident == old:
            return
        if old is not None and ident[:4] == old[:4]:
            self.identity = ident
            log.info(
                "credentials changed (version %d -> %d): asked the gateway to drop "
                "existing clients",
                old.cred_version,
                ident.cred_version,
            )
            self.end_live("the credentials changed")
            try:
                self.send_json({"op": "drop_clients"})
            except Exception as exc:  # noqa: BLE001
                log.info("the gateway is not connected (%r); it drops them itself", exc)
            if self.data is not None:
                self.data.close(for_good=False)
            return
        if old is None or ident.key != old.key:
            self.new_key_until = time.monotonic() + KEY_SPREAD_SECONDS
        with self.state_lock:
            self.set_identity(ident)
            # Camera aliases are made from the key, origin and prefix.
            self.config_stamp = None
            self.generation += 1  # retire everything of the old identity's link
            ws = self.ws
        log.info("gateway identity changed: printer %s at %s", ident.printer, ident.origin)
        setter = getattr(self.clients, "set_identity", None)
        if setter is not None:
            setter(ident.printer, ident.origin, urllib.parse.urlsplit(ident.origin).netloc)
        self.set_state("connecting" if self.enabled else "off")
        self.end_live("the gateway identity changed")
        if ws is not None:
            self.disconnect(ws)
            self.drop_all()

    def stop(self, code):
        """End run_forever with exit status `code` and close the link."""
        with self.state_lock:
            self.exit_code = code
            self.generation += 1
            ws = self.ws
        self.end_live("the board stops")
        if ws is not None:
            self.disconnect(ws)
            self.drop_all()

    def read_control(self):
        """The plugin's on/off switch, its version (the file's "updated")
        and the camera frame cap ("maxFps", None if absent). Without a control
        file path (--no-control, the board run on its own) it is always on.
        With one, only a valid file saying "enabled": true turns it on: a
        missing, unreadable or invalid file means off, because a broken
        control file must never open the relay. An off board keeps reporting
        the version it last applied. Sets self.control_until: the monotonic
        instant the nearer deadline ends, self.control_session: the file's
        "session" (None without one), and self.control_app: its
        "octoAppDirect" (False without one). Its "debug" sets how much is
        logged (log_everything); a file without it changes nothing."""
        self.control_until = INF
        self.control_session = None
        if not self.control_path:
            return True, None, None
        data, known = self.read_control_file()
        if known and getattr(self, "start_lease", None) is START_UNKNOWN:
            self.start_lease = self.lease_key(data)
        if data is None:
            return False, (self.control_version if not self.enabled else None), None
        if isinstance(data.get("debug"), bool) and log_everything(data["debug"]):
            self.log_state()
        self.control_app = data.get("octoAppDirect") is True
        version = data.get("updated")
        if isinstance(version, bool) or not isinstance(version, (int, float)):
            version = None
        fps = data.get("maxFps")
        if isinstance(fps, bool) or not isinstance(fps, (int, float)) or not 0 <= fps <= MAX_FPS:
            fps = None
        session = data.get("session")
        if not isinstance(session, str) or not session:
            session = None  # an older plugin writes none: offAt alone keys the deadline
        self.control_session = session
        enabled = data.get("enabled") is True
        if enabled and "offAt" in data:
            # The auto-off deadline is enforced here, so a session ends on time
            # even when the plugin (OctoPrint) is gone. One that does not parse
            # must never keep the relay open. Keyed by the session, not by
            # "updated": a lease renewal rewrites the file and must not move it.
            off_at = data["offAt"]
            if (
                isinstance(off_at, bool)
                or not isinstance(off_at, (int, float))
                or not self.before_deadline(
                    ("offAt", session, off_at),
                    off_at,
                    MAX_SESSION_SECONDS + DEADLINE_SLACK,
                    persist=True,
                )
            ):
                enabled = False
                self.deadline_passed = True
        if enabled:
            # Each renewal is a new lease with its own monotonic anchor, saved
            # like the auto-off's: a restart on the same boot keeps its
            # deadline. A lease that was already there when this process
            # started counts only with that saved anchor.
            lease, key = data.get("leaseUntil"), self.lease_key(data)
            if key is None or not self.before_deadline(
                key,
                lease,
                LEASE_SECONDS + LEASE_SLACK,
                persist=True,
                fresh=key != getattr(self, "start_lease", None),
            ):
                enabled = False
                self.lease_lapsed = True
        return enabled, version, fps

    def log_state(self):
        """What the log of a start says, for one that is switched on later."""
        ident, link = getattr(self, "identity", None), getattr(self, "ws", None)
        log.info(
            "printer %s at %s; gateway link: %s; cameras: %s",
            ident and ident.printer,
            ident and ident.origin,
            "open" if link is not None else "not open",
            self.cameras.describe(),
        )
        log.info("stats %s", json.dumps(getattr(self, "stats", {}), separators=(",", ":")))

    def read_control_file(self):
        """(the control file as a dict or None, known). `known` is True when
        the answer is certain: the file was read, or it does not exist (the
        plugin writes it atomically, so it is never missing in between). A
        read error or contents that are not a JSON object say nothing about
        what the file holds: (None, False)."""
        if not self.control_path:
            return None, True
        try:
            with open(self.control_path) as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return None, True
        except (OSError, ValueError):
            return None, False
        return (data, True) if isinstance(data, dict) else (None, False)

    @staticmethod
    def lease_key(data):
        """The identity of the lease in control file `data`: ("lease",
        session, updated, leaseUntil), or None without a valid lease. Every
        plugin write has a new "updated", so each renewal is a new key."""
        if not isinstance(data, dict):
            return None
        lease = data.get("leaseUntil")
        if (
            isinstance(lease, bool)
            or not isinstance(lease, (int, float))
            or not math.isfinite(lease)
        ):
            return None
        session, version = data.get("session"), data.get("updated")
        return (
            "lease",
            session if isinstance(session, str) else None,
            version
            if isinstance(version, (int, float)) and not isinstance(version, bool)
            else None,
            lease,
        )

    def before_deadline(self, key, deadline, max_ahead, persist=False, fresh=True):
        """Whether `deadline` (unix time) is still ahead: on the wall clock
        (so a restart after it stays off) and on a monotonic clock anchored
        when `key` was first seen (so setting the wall clock back cannot
        stretch it). key[0] names the kind ("offAt" or "lease"); one anchor
        per kind, replaced when the key changes.

        A new anchor rests on the wall clock alone, so it must be plausible:
        a deadline more than `max_ahead` seconds ahead is refused (the clock
        was set back before this process saw the file, or the file is not
        the plugin's): a lease for good, an "offAt" until it is plausible.
        With `persist`, the anchor is also saved (ANCHOR_FILE): a restarted
        board on the same boot keeps the original monotonic deadline instead
        of trusting the wall clock again. Without `fresh` (the key was in the
        file before this process started) a key with no saved anchor is
        refused: its age is unknown, and the wall clock may have been set back
        since it was written."""
        now, mono = time.time(), time.monotonic()
        anchors = self.__dict__.setdefault("deadline_anchors", {})
        kind = key[0]
        if kind not in anchors or anchors[kind][0] != key:
            anchor = mono + (deadline - now)
            saved = self.saved_anchor(key) if persist else None
            if saved is not None:
                anchor = min(anchor, saved)
            elif deadline - now > max_ahead:
                # Refused, and logged once for this key.
                if self.far_ahead != key:
                    self.far_ahead = key
                    log.warning(
                        "control.json %s is %.0f s ahead, more than the plugin ever writes: off",
                        kind,
                        deadline - now,
                    )
                if kind == "offAt":
                    # Not kept: a board without a clock of its own starts with a wrong time and
                    # corrects it within minutes, and this key stays for the whole session.
                    return False
                anchor = -INF  # each renewal brings a new key
            elif not fresh:
                log.warning(
                    "control.json %s was written before this board started and its deadline "
                    "was not saved on this boot: off until the plugin renews it",
                    kind,
                )
                anchor = -INF
            elif persist:
                self.save_anchor(key, anchor)
            anchors[kind] = (key, anchor)
        anchor = anchors[kind][1]
        self.control_until = min(getattr(self, "control_until", INF), anchor)
        return now < deadline and mono < anchor

    def anchor_path(self):
        return os.path.join(os.path.dirname(os.path.abspath(self.control_path)), ANCHOR_FILE)

    def saved_anchors(self):
        """{kind: [key as a list, monotonic deadline]} saved by a run of this
        board on the same boot; {} without a boot id or a valid file."""
        boot = boot_id()
        if boot is None:
            return {}
        try:
            with open(self.anchor_path()) as fh:
                saved = json.load(fh)
        except (OSError, ValueError):
            return {}
        if not isinstance(saved, dict) or saved.get("boot") != boot:
            return {}
        entries = saved.get("anchors")
        if not isinstance(entries, dict):
            entries = {"offAt": saved}  # an older version's file: the auto-off anchor alone
        out = {}
        for kind, entry in entries.items():
            try:
                key, mono = entry["key"], float(entry["mono"])
            except (TypeError, KeyError, ValueError):
                continue
            if isinstance(key, list) and key and key[0] == kind and math.isfinite(mono):
                out[kind] = [key, mono]
        return out

    def saved_anchor(self, key):
        """The monotonic deadline a run of this board on the same boot saved
        for `key`, or None."""
        entry = self.saved_anchors().get(key[0])
        return entry[1] if entry is not None and entry[0] == list(key) else None

    def save_anchor(self, key, anchor):
        """Save `anchor` for key's kind, keeping the other kind's."""
        boot = boot_id()
        if boot is None:
            return
        entries = {
            kind: {"key": k, "mono": mono} for kind, (k, mono) in self.saved_anchors().items()
        }
        entries[key[0]] = {"key": list(key), "mono": anchor}
        path = self.anchor_path()
        try:
            with open(path + ".tmp", "w") as fh:
                json.dump({"boot": boot, "anchors": entries}, fh)
            os.replace(path + ".tmp", path)
        except OSError as exc:
            log.warning("could not save the %s anchor: %s", key[0], exc)

    def apply_control(self):
        """One look at the plugin's switch. Off closes the gateway link at
        once; the gateway then answers every visitor that remote access is off
        or the board offline. The version applied goes into the status report,
        so the plugin can tell that THIS switch-off was carried out, not an
        earlier one."""
        self.deadline_passed = self.lease_lapsed = False
        now, version, fps = self.read_control()
        session = self.control_session if now else None
        self.permit_until = self.control_until if now else -INF
        fps = self.default_fps if fps is None else float(fps)
        if fps != self.max_fps:
            log.info("camera stream cap: %s (was %s)", fps_text(fps), fps_text(self.max_fps))
            self.max_fps = fps
        if self.app_was != self.view_on():
            self.app_was = self.view_on()
            log.info("direct video in OctoApp is %s", "on" if self.app_was else "off")
            self.tell_view()
            if not self.app_was:
                self.end_views()
        if (
            now == self.enabled
            and version == self.control_version
            and session == self.session
            and (now or self.ws is None)
        ):
            return
        with self.state_lock:
            changed = now != self.enabled
            # Still on, but another session: the plugin switched off and on
            # again since the last look. That is a switch-off for everything
            # of the old session; a renewal keeps the session (and its work).
            replaced = now and self.enabled and session != self.session
            self.enabled = self.clients.enabled = now
            self.session = session
            ws = None
            if not now or replaced:
                # Retire a handshake, socket or request of the old session.
                self.generation += 1
                ws = self.ws  # and close a link that is up, also on a repeated off
        if changed:
            log.info(
                "remote access turned %s by the plugin%s",
                "on" if now else "off",
                " (its auto-off deadline passed)"
                if getattr(self, "deadline_passed", False)
                else " (its lease lapsed: OctoPrint or the plugin stopped)"
                if getattr(self, "lease_lapsed", False)
                else "",
            )
        elif replaced:
            log.info(
                "remote access switched off and on again by the plugin (a new session): "
                "everything of the old session is closed"
            )
        if changed or replaced:
            self.set_state("connecting" if now else "off")
        if not now or replaced:
            self.end_live("remote access was turned off")
        if ws is not None:
            self.disconnect(ws, None if now else SWITCHED_OFF)
            self.drop_all()
        # Reported only now: no older connection attempt can come up any more.
        self.control_version = self.clients.control_version = version
        self.clients.changed()

    def disconnect(self, ws, notice=None):
        """Close the gateway link within CLOSE_GRACE seconds, whatever holds
        send_lock: a send blocked on a slow network must not delay a
        switch-off. The polite close frame (after `notice`, a message for the
        Worker, if given) is tried on a helper thread; the socket is shut
        down after the grace either way, which also wakes a send or receive
        blocked on it."""

        def polite():
            if self.send_lock.acquire(timeout=CLOSE_GRACE):
                try:
                    if notice is not None:
                        ws.send(
                            json.dumps(notice, separators=(",", ":")), websocket.ABNF.OPCODE_TEXT
                        )
                    ws.send_close(reason=b"remote access turned off")
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    self.send_lock.release()

        try:
            closer = threading.Thread(target=polite, daemon=True)
            closer.start()
            closer.join(CLOSE_GRACE)
        except RuntimeError:  # no memory for one more thread: without the polite part
            pass
        try:
            ws.abort()
        except Exception:  # noqa: BLE001
            pass

    def check_parent(self):
        """End this program when the OctoPrint that started it is gone. One
        that was killed stops nothing, and the next one starts a board of its
        own: two boards with one identity take the link from each other.
        getppid() changes as soon as the parent is dead. The main loop may
        pause for 30 s, so it is not asked to end."""
        if self.parent_pid is not None and os.getppid() != self.parent_pid:
            log.warning(
                "OctoPrint (process %d) ended without stopping this board: stopping",
                self.parent_pid,
            )
            self.stop(0)
            os._exit(0)

    def open_door(self, run_dir):
        """Take notifications for browsers from the plugin (push.py)."""
        if push is not None:
            self.door = push.Door(run_dir, self.push_problem, self.send_json)
            self.door.open()

    def push_problem(self):
        if not self.permitted():
            return "off"
        if self.ws is None:
            return "offline"
        return None if self.takes_push else "old"

    def watch_control(self):
        """Nobody starts this thread again: an error ends one look, not the thread."""
        told = -INF
        while True:
            (time.sleep if self.door is None else self.door.wait)(1)
            try:
                self.check_parent()
                self.check_gateway_config()
                self.apply_control()
            except Exception:  # noqa: BLE001 -- an open link is closed by the next look
                if time.monotonic() - told >= WATCH_WARN_SECONDS:
                    told = time.monotonic()
                    log.exception("a look at the switch ended with an error")

    def housekeeping(self):
        """All of this sends on the link, and a send can wait for more than a minute. What must
        end in time is in sweep_live()."""
        while True:
            time.sleep(1)
            self.credit()  # for uploads that waited for others which have ended
            if self.data is not None:
                self.data.sweep()
            self.sweep_uploads()
            self.sweep_line()
            if self.live is not None:
                self.check_views()

    def sweep_live(self):
        """A thread of its own: the lease of direct video ends in time, whatever the link does."""
        while True:
            time.sleep(1)
            self.live.sweep()

    def sweep_uploads(self):
        """Drop uploads the gateway has said nothing about (no chunk, no end,
        no cancel) for UPLOAD_IDLE_SECONDS, and their buffers: a client that
        stopped sending mid-upload must not hold board memory for good."""
        for s in list(self.streams.values()):
            # expire_idle() decides under the stream's lock, against dispatch
            # and the upload's end: a 408 goes out only if the expiry won, and
            # then nothing of the upload reaches OctoPrint.
            if s.meta.get("body") and s.expire_idle(UPLOAD_IDLE_SECONDS):
                size = len(s.body)
                self.drop_stream(s)
                log.info(
                    "upload stalled %ds with %dB received; dropped", UPLOAD_IDLE_SECONDS, size
                )
                try:
                    self.send_json(
                        {"op": "err", "id": s.id, "status": 408, "msg": "upload stalled"}
                    )
                except Exception:  # noqa: BLE001
                    pass

    def run_forever(self):
        threading.Thread(target=self.report, daemon=True).start()
        if self.live is not None:
            self.live.recover()
        self.clients.enabled = self.enabled
        self.set_state("connecting" if self.enabled else "off")
        self.clients.control_version = self.control_version
        threading.Thread(target=self.clients.write_forever, daemon=True).start()
        threading.Thread(target=self.watch_control, daemon=True).start()
        threading.Thread(target=self.housekeeping, daemon=True).start()
        if self.live is not None:
            threading.Thread(target=self.sweep_live, daemon=True).start()
        if not self.enabled:
            log.info("remote access is off; waiting for the plugin to turn it on")
        delay = 1
        while True:
            if self.exit_code is not None:
                return self.exit_code
            if not self.permitted():
                time.sleep(1)
                delay = 1
                continue
            if self.duplicate_generation == self.generation:
                # Another board has this identity. Dialling again would take
                # the link back, that board would do the same, and visitors
                # would reach one printer or the other by turns. A new
                # session (off and on), a new identity or a restart dials.
                time.sleep(0.5)
                delay = 1
                continue
            started, generation = time.monotonic(), self.generation
            try:
                self.serve()
            except Exception as exc:  # noqa: BLE001
                if self.enabled and self.exit_code is None:
                    log.warning("gateway connection lost: %r", exc)
                    if not isinstance(exc, GatewayRefused):  # serve stated a refusal itself
                        self.set_state("connecting")
                if isinstance(exc, GatewayRefused) and exc.state == "duplicate":
                    self.duplicate_generation = generation
            self.drop_all()
            if not self.enabled or self.exit_code is not None:
                continue
            if time.monotonic() - started > 60 or self.generation != generation:
                # A link that lasted, or one closed for a new session: dial again soon.
                delay = 1
            self.rest(delay)
            spreads = time.monotonic() < self.new_key_until
            delay = min(delay * 2, KEY_RETRY_SECONDS if spreads else 30)

    def rest(self, seconds):
        """The pause before the next dial. A new identity or session ends it:
        a board whose key was just replaced must not sit out a refusal."""
        end, generation = time.monotonic() + seconds, self.generation
        while self.generation == generation and time.monotonic() < end:
            time.sleep(min(0.5, seconds))

    @staticmethod
    def connect_headers(identity, ticket=None):
        headers = [
            "Authorization: Bearer " + identity.key,
            "X-PiNozCam-Install: " + identity.install,
            "X-PiNozCam-Protocol: %d" % GATEWAY_PROTOCOL,
            "User-Agent: " + UA,
        ]
        if ticket:
            headers.append("X-PiNozCam-Ticket: " + ticket)
        elif pictures is not None:
            # What an older board cannot do. A header costs no message, and an older gateway
            # takes no notice of it.
            headers.append("X-PiNozCam-Can: pictures")
        return headers

    def dial(self, identity, ticket=None):
        """Open the board link of `identity`, or with a `ticket` its data link
        (datalink.py; a Worker that does not know it answers 404); a refusal
        the Worker states (404, 403, 409, or a Worker that does not speak
        protocol 2) raises GatewayRefused with the state it means."""
        try:
            ws = websocket.create_connection(
                board_url(identity) + ("data/" if ticket else ""),
                header=self.connect_headers(identity, ticket),
                timeout=20,
                suppress_origin=True,
                class_=BoardLink,
            )
            if ticket:
                ws.sock.keep_unsent(datalink.UNSENT_BYTES)
            return ws
        except websocket.WebSocketBadStatusException as exc:
            status = getattr(exc, "status_code", None)
            state = HANDSHAKE_STATES.get(status)
            if state is None:
                raise ConnectionError(
                    "the gateway answered the board link with HTTP %s" % status
                ) from exc
            raise GatewayRefused(
                state, "the gateway refused the board link: HTTP %s (%s)" % (status, state)
            ) from exc

    def await_hello(self, ws, identity):
        """The Worker's hello on a new link, checked against `identity`
        before anything is served. No hello within HELLO_SECONDS, or another
        message first: incompatible_gateway (an older Worker, of protocol 1,
        sends requests at once). A hello naming another protocol, printer,
        prefix, origin or install: the link is closed with 4002 and the state
        is identity_mismatch."""
        deadline = time.monotonic() + HELLO_SECONDS
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise GatewayRefused(
                    "incompatible_gateway", "no hello from the gateway within %ds" % HELLO_SECONDS
                )
            ws.settimeout(left)
            try:
                op, data = ws.recv_data(control_frame=True)
            except websocket.WebSocketTimeoutException:
                raise GatewayRefused(
                    "incompatible_gateway", "no hello from the gateway within %ds" % HELLO_SECONDS
                ) from None
            if op in (websocket.ABNF.OPCODE_PING, websocket.ABNF.OPCODE_PONG):
                continue
            if op == websocket.ABNF.OPCODE_CLOSE:
                raise closed_by_gateway(data, " before its hello")
            try:
                hello = json.loads(data.decode()) if op == websocket.ABNF.OPCODE_TEXT else None
            except ValueError:
                hello = None
            if not isinstance(hello, dict) or hello.get("op") != "hello":
                raise GatewayRefused(
                    "incompatible_gateway", "the gateway did not start with hello (protocol 1?)"
                )
            problems = hello_problems(hello, identity)
            if problems:
                try:
                    ws.close(
                        status=CLOSE_IDENTITY_MISMATCH, reason=b"identity mismatch", timeout=1
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise GatewayRefused(
                    "identity_mismatch",
                    "the gateway's hello names another %s" % ", ".join(problems),
                )
            if hello.get("credVersion") != identity.cred_version:
                log.info(
                    "the gateway has credential version %r, gateway.json %d "
                    "(the plugin rewrites it)",
                    hello.get("credVersion"),
                    identity.cred_version,
                )
            return hello

    def serve(self):
        with self.state_lock:
            if not self.permitted():
                return
            generation, identity = self.generation, self.identity
        if identity is None:
            raise ConnectionError("no gateway identity (gateway.json)")
        self.set_state("connecting", keep_failure=True)
        try:
            ws = self.dial(identity)
        except GatewayRefused as exc:
            self.set_state(exc.state)
            raise
        try:
            build = self.await_hello(ws, identity).get("build")
        except BaseException as exc:
            try:
                ws.abort()
                ws.close()
            except Exception:  # noqa: BLE001
                pass
            if isinstance(exc, GatewayRefused):
                self.set_state(exc.state)
            raise
        # Published only if remote access is still on and was not switched
        # off (nor the identity changed) while the handshake ran.
        with self.state_lock:
            current = self.enabled and generation == self.generation
            if current:
                self.ws = ws
                self.clients.connected = True
        if not current:
            try:
                ws.abort()
                ws.close()
            except Exception:  # noqa: BLE001
                pass
            log.info("gateway handshake finished after remote access was turned off; closed it")
            return
        # Cloudflare answers every ping, so silence means a dead link.
        ws.settimeout(PING_SECONDS * 3)
        self.clients.build = build if type(build) is int else None
        self.set_state("online")
        self.clients.changed()
        log.info("connected to the gateway as printer %s", identity.printer)
        if self.view_on():  # said for every link; a gateway that hears nothing serves none
            self.tell_view()
        self.gives_credit = isinstance(build, int) and build >= CREDIT_BUILD
        self.takes_push = push is not None and isinstance(build, int) and build >= push.BUILD
        stop = threading.Event()
        threading.Thread(target=self.pinger, args=(ws, stop), daemon=True).start()
        after = "connecting"
        try:
            if self.gives_credit:
                self.send_json({"op": "state", "state": "credit %d" % CREDIT_FREE})
            if self.data is not None and isinstance(build, int) and build >= datalink.BUILD:
                self.send_json({"op": "state", "state": "data"})  # it answers with a ticket
            while True:
                op, data = ws.recv_data(control_frame=True)
                if op in (
                    websocket.ABNF.OPCODE_TEXT,
                    websocket.ABNF.OPCODE_BINARY,
                ) and not self.permitted(generation):
                    # The lease or the auto-off ran out, or the session this
                    # link was opened in was switched off or replaced: nothing
                    # more is dispatched, even before the control watcher
                    # closes the link.
                    if not self.permitted():
                        self.disconnect(ws, SWITCHED_OFF)
                    raise ConnectionError("remote access ended (lease, auto-off or a new session)")
                if op == websocket.ABNF.OPCODE_PONG:
                    self.stats["pongs"] += 1
                elif op == websocket.ABNF.OPCODE_TEXT:
                    text = data.decode()
                    if text != "pong":
                        self.stats["msgs_recv"] += 1
                        self.on_control(json.loads(text), generation)
                elif op == websocket.ABNF.OPCODE_BINARY:
                    self.stats["msgs_recv"] += 1
                    self.on_frame(data)
                elif op == websocket.ABNF.OPCODE_CLOSE:
                    raise closed_by_gateway(data)
        except GatewayRefused as exc:
            after = exc.state
            raise
        finally:
            stop.set()
            with self.state_lock:
                if self.ws is ws:
                    self.ws = None
                self.clients.connected = False
                lost = self.enabled and getattr(self, "exit_code", None) is None
            if lost:
                self.set_state(after)
            self.clients.changed()
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    def pinger(self, ws, stop):
        """The first ping goes at once: the gateway knows a board that lost its
        power by the time of its last ping."""
        while True:
            try:
                if self.ping == "text":
                    self._send("ping", websocket.ABNF.OPCODE_TEXT, ws)
                else:
                    self._send(b"", websocket.ABNF.OPCODE_PING, ws)
                self.stats["pings"] += 1
            except Exception:  # noqa: BLE001
                return
            if stop.wait(PING_SECONDS):
                return

    def drop_all(self):
        if self.data is not None:
            self.data.close()
        for s in list(self.streams.values()):
            s.cancel()
            if not s.dispatched:  # else the thread that sends it to OctoPrint ends it
                s.body.close()
        for sock in list(self.sockets.values()):
            sock.close()
        self.turns.clear()
        self.streams.clear()
        self.sockets.clear()
        if self.door is not None:
            self.door.dropped()

    # -- dispatch ----------------------------------------------------------

    def drop_stream(self, s):
        """Forget a request that will not be (or was not) dispatched, and its body."""
        if self.streams.get(s.id) is s:
            self.streams.pop(s.id, None)  # pop: another thread may have removed it meanwhile
        self.turns.leave(s)
        s.body.close()

    @staticmethod
    def works(path):
        """Whether OctoPrint's thread pool answers this path. Its web server
        itself serves static files, downloads and SockJS; the camera (also at
        its usual address at home) and direct video never reach it."""
        return not (
            path.startswith((WEBCAM_PATH, "/webcam", "/sockjs/", "/static/", "/downloads/"))
            or is_live(path)
            or is_picture(path)
        )

    @staticmethod
    def level(method, path):
        """ACT: it does something with the printer. STATUS: whether it is
        there and what it does, all that decides if an app says "lost".
        LATER: what fills the settings window and the corners of the page."""
        path = plain_path(path)
        if method not in ("GET", "HEAD") and ACTS.match(path):
            return ACT
        return STATUS if STATES.match(path) else LATER if EXTRAS.match(path) else NORMAL

    def answer(self, s):
        """Answer a request that is whole, now or when its turn comes."""
        s.client = s.meta.get("ip"), header_value(s.meta.get("headers"), "user-agent")
        path = s.meta.get("path") or ""
        s.works, s.level, s.waiting_since = (
            self.works(path),
            self.level(s.meta.get("method", "GET"), path),
            time.monotonic(),
        )
        self.turns.join(s)
        self.start_next()
        if s in self.turns.line:
            self.stats["waited"] = self.stats.get("waited", 0) + 1

    def start_next(self):
        """Give every request whose turn it is a thread. Never raises: the
        caller may be in the middle of another request."""
        while True:
            s = self.turns.next()
            if s is None:
                return
            try:
                threading.Thread(target=self.answer_in_turn, args=(s,), daemon=True).start()
            except Exception:  # noqa: BLE001 -- no memory for one more thread
                log.exception("no thread for a request")
                self.turns.done(s)
                self.refuse(s)

    def refuse(self, s):
        """Answer a request that waited 503; OctoPrint never sees it."""
        self.drop_stream(s)
        msg = NOT_EXECUTED if s.level == ACT else BUSY
        try:
            self.send_json({"op": "err", "id": s.id, "status": 503, "msg": msg})
        except Exception:  # noqa: BLE001 -- the link is gone, and the client with it
            pass

    def too_late(self, s):
        return time.monotonic() - s.asked > APP_WAIT_SECONDS and self.gave_up(s)

    def refuse_late(self, s):
        self.stats["late"] = self.stats.get("late", 0) + 1
        log.info(
            "%s %s -> 503, it waited %.0fs: too long",
            s.meta.get("method"),
            (s.meta.get("path") or "").split("?", 1)[0],
            time.monotonic() - s.asked,
        )
        self.refuse(s)

    def sweep_line(self):
        """Answer the ones in the line that waited too long. Not only when their turn comes: that
        can take minutes, and the user must know that the command was not executed."""
        for s in list(self.turns.line):
            if self.too_late(s) and self.turns.leave(s):
                self.refuse_late(s)

    def answer_in_turn(self, s):
        try:
            if s.cancelled.is_set():  # drop_all() may cancel it just as its turn comes
                pass
            elif self.too_late(s):
                self.refuse_late(s)
            else:
                self.proxy_request(s)
        except Exception:  # noqa: BLE001
            log.exception("a request ended with an error")
        finally:
            self.turns.done(s)
            self.start_next()

    @staticmethod
    def gave_up(s):
        """`s` waited APP_WAIT_SECONDS: whether it must not run any more. A
        command is too old, whoever sent it and with whatever body. A phone
        app then shows an error, but for a file that it uploads. All else of a
        browser or a slicer still waits."""
        if s.level == ACT:
            return True
        headers = s.meta.get("headers")
        if client_label(header_value(headers, "user-agent") or "")[0] not in CLIENT_APPS:
            return False
        return not (
            s.meta.get("method") == "POST"
            and UPLOADS.match(plain_path(s.meta.get("path")))
            and (header_value(headers, "content-type") or "").lower().startswith("multipart/")
        )

    def heard(self, s):
        """OctoPrint has done its part of `s`: the next one can start."""
        if self.turns.heard(s):
            self.start_next()

    def forget_socket(self, sid, sock):
        """Unregister `sock` if it still is the socket for `sid`; True if it was."""
        if self.sockets.get(sid) is sock:
            return self.sockets.pop(sid, None) is not None
        return False

    def on_control(self, m, generation=None):
        """One control message from the gateway link opened in `generation`
        (default: the current one). What it opens belongs to that session."""
        if generation is None:
            generation = self.generation
        op, sid = m.get("op"), m.get("id")
        if op in ("req", "ws") and m.get("prefix") != getattr(self, "prefix", None):
            # The Worker routes by the first path segment and names it here;
            # another printer's prefix (or none) is never served by this
            # board, and nothing reaches OctoPrint.
            self.stats["refused"] = self.stats.get("refused", 0) + 1
            log.warning(
                "a %s for prefix %r reached printer %s; refused",
                op,
                str(m.get("prefix"))[:70],
                getattr(self, "prefix", None) or "/",
            )
            if op == "req":
                return self.send_json(
                    {"op": "err", "id": sid, "status": 421, "msg": "misdirected request"}
                )
            return self.send_json({"op": "ws_close", "id": sid})
        if op == "note":
            log.info("gateway: %s", m.get("msg"))
        elif op == "push" and self.door is not None:
            self.door.answered(m)
        elif op == "req":
            level = self.level(m.get("method", "GET"), m.get("path") or "")
            most = MAX_STREAMS + (MORE_ACTS if level == ACT else 0)
            if (
                len(self.streams) >= most + MAX_WAITING
                or m.get("body")
                and sum(bool(x.meta.get("body")) for x in list(self.streams.values())) >= most
            ):
                self.stats["refused"] = self.stats.get("refused", 0) + 1
                log.warning("%d requests in flight; refused one more", len(self.streams))
                msg = NOT_EXECUTED if level == ACT else BUSY
                return self.send_json({"op": "err", "id": sid, "status": 503, "msg": msg})
            s = self.streams[sid] = Stream(
                m,
                generation,
                getattr(self, "run_dir", None),
                self.credit,
                self.no_room,
                getattr(self, "room", None),
            )
            s.level = level
            if not m.get("body"):
                self.answer(s)
            elif self.gives_credit:
                # By a thread of its own: this one reads the link and never waits to send.
                first = threading.Timer(CREDIT_SECONDS, lambda: s.ended or self.credit())
                first.daemon = True
                try:
                    first.start()
                except RuntimeError:  # no memory for one more thread: housekeeping() does it
                    pass
        elif op == "req_end":
            s = self.streams.get(sid)
            if s is not None and s.up is not None:  # it must come behind the last piece
                self.broke(s)
            elif s is not None and s.touch(end=True):
                s.body.finish(lambda: self.whole(s))
        elif op == "ws":
            if len(self.sockets) >= MAX_APP_SOCKETS:
                self.stats["refused"] = self.stats.get("refused", 0) + 1
                log.warning("%d app sockets open; refused one more", len(self.sockets))
                return self.send_json({"op": "ws_close", "id": sid})
            # Registered before its thread starts: a message or a close right
            # behind "ws" finds the socket (a message is queued). It belongs
            # to the session of the link it came on: it sends nothing once
            # that expires or a switch-off (or a new session) retires its
            # generation.
            sock = self.sockets[sid] = Socket(lambda: self.permitted(generation))
            threading.Thread(target=self.proxy_socket, args=(m, sock), daemon=True).start()
        elif op == "ws_close" and sid in self.sockets:
            self.sockets.pop(sid).close()
        elif op == "cancel" and sid in self.streams:
            s = self.streams[sid]
            s.cancel()
            if not s.dispatched:
                # Never dispatched (an upload cut off, or not started yet):
                # nothing else would remove it, and its body goes now.
                self.drop_stream(s)
        elif op == "pause" and sid in self.streams:
            self.streams[sid].running.clear()
        elif op == "resume" and sid in self.streams:
            self.streams[sid].running.set()
        elif op == "data" and self.data is not None:
            self.data.heard(m)

    # -- uploads -----------------------------------------------------------

    def credit(self, s=None, whole=False):
        """Tell the gateway how much of each upload is kept here, and up to
        which byte it may send now. Called when more of `s` is kept, and
        without one to look at all of them. Not for every piece: each message
        bills as 1/20 request. The last one, for a `whole` upload, starts the
        time that the gateway waits for the answer.

        All uploads together never have more than CREDIT_BYTES. An upload
        that cannot send one more piece comes first, the one that waited
        longest before the others, and the rest of the credit waits for it:
        so none stops for good, however many there are."""
        now = time.monotonic()
        if s is not None:
            s.touched = now  # it moves, if only to the disk
        if not self.gives_credit or whole and s.body.stored <= CREDIT_FREE:
            return  # the gateway knows that it needs no word
        said = [(s, s.body.stored, s.allowed)] if whole else []
        with self.credit_lock:
            uploads = [x for x in list(self.streams.values()) if x.meta.get("body")]
            coming = [x for x in uploads if not x.ended and not x.cancelled.is_set()]
            held = {x: x.beyond() for x in uploads}
            spare = CREDIT_BYTES - CREDIT_FREE * (MAX_STREAMS + MORE_ACTS) - sum(held.values())
            least = CREDIT_FREE + CHUNK  # with this the next piece fits, whatever its size
            window = max(least, CREDIT_ONE // max(1, len(coming)))
            # Left for the next uploads, which would else wait for a slow one of these.
            kept_back = CHUNK * max(0, CREDIT_SURE - len(coming))
            used_up = False
            for x in sorted(coming, key=lambda x: (x.allowed - x.body.stored >= CHUNK, x.dealt)):
                got = x.body.stored
                ahead, most = x.allowed - got, CREDIT_FREE + held[x] + spare
                n = min(window, max(min(most, least), most - kept_back))
                if self.data is not None and self.data.takes(x):
                    n = min(n, least + CHUNK)  # commands wait behind it until then
                if ahead < CHUNK:
                    if used_up or n < least:
                        used_up = True
                        x.touched = now  # it waits for us, not for its client
                        continue
                elif used_up or n - ahead < window // 4:
                    continue
                spare += held[x] - max(0, n - CREDIT_FREE)
                x.allowed, x.dealt = got + n, now
                said.append((x, got, x.allowed))
        for x, got, allowed in said:
            try:
                self.send_json({"op": "credit", "id": x.id, "got": got, "n": allowed})
            except Exception:  # noqa: BLE001 -- the link is gone, and the upload with it
                pass

    def whole(self, s):
        """All of the upload `s` is kept: it can go to OctoPrint."""
        self.credit(s, whole=True)
        if not s.cancelled.is_set():
            self.answer(s)

    def no_room(self, s, exc):
        log.warning("no room for an upload after %d bytes: %s", len(s.body), exc)
        s.cancel()
        self.drop_stream(s)
        try:
            self.send_json(
                {"op": "err", "id": s.id, "status": 507, "msg": "no space left on the board"}
            )
        except Exception:  # noqa: BLE001 -- the link is gone, and the client with it
            pass

    def on_frame(self, data, link=None):
        """`link`: the data link that it came on. None: the board link."""
        if len(data) < 5 or link is not None and data[0] != KIND_BODY:
            return
        kind, sid, payload = data[0], int.from_bytes(data[1:5], "big"), data[5:]
        self.stats["bytes_up"] += len(payload)
        if kind == KIND_BODY:
            s = self.streams.get(sid)
            if s is not None and s.up is not link:
                return self.broke(s)
            if s is not None and s.touch():
                try:
                    s.body.add(payload)
                except RuntimeError:  # no memory for one more thread
                    log.exception("no thread for an upload")
                    s.cancel()
                    return self.refuse(s)
                small = is_live(s.meta.get("path")) or view_path(s.meta.get("path"))
                if len(s.body) > (live.MAX_BODY if small else MAX_BODY):
                    # Final: the rest of the upload and its req_end find nothing,
                    # nothing reaches OctoPrint, and the buffer goes now.
                    s.cancel()
                    self.drop_stream(s)
                    self.send_json(
                        {"op": "err", "id": sid, "status": 413, "msg": "request body too large"}
                    )
        else:
            sock = self.sockets.get(sid)
            if sock is not None:
                self.clients.seen(sock.client)
                if kind == KIND_TEXT and b'"auth"' in payload[:32]:
                    # {"auth": "<user>:<session>"}: the session of the app's own /api/login.
                    try:
                        sock.session = session_hash(json.loads(payload)["auth"].rpartition(":")[2])
                    except (ValueError, KeyError, TypeError, AttributeError):
                        pass
                full = not sock.forward(kind, payload)
                stats = self.stats
                stats["ws_queue_peak_msgs"] = max(
                    stats.get("ws_queue_peak_msgs", 0), sock.peak_msgs
                )
                stats["ws_queue_peak_bytes"] = max(
                    stats.get("ws_queue_peak_bytes", 0), sock.peak_bytes
                )
                if full:
                    log.info(
                        "WS queue to OctoPrint full (%d messages, %dB); closed that socket",
                        len(sock.pending),
                        sock.pending_bytes,
                    )
                    self.forget_socket(sid, sock)
                    sock.close()
                    self.send_json({"op": "ws_close", "id": sid})

    # -- HTTP --------------------------------------------------------------

    def current_cameras(self):
        """The camera URLs of OctoPrint's config.yaml as it is now: read
        again whenever the file changed (a camera added or changed in
        OctoPrint's settings, also through the gateway), so its URL is
        rewritten from the first response that carries it. A config.yaml
        that cannot be read keeps the previous set."""
        path = getattr(self, "config_path", None)
        if not path:
            return self.cameras
        try:
            st = os.stat(os.path.expanduser(path))
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return self.cameras
        if stamp != self.config_stamp:
            try:
                cfg = octoprint_config(path)
                self.login_names = login_headers(cfg)
                cameras = Cameras(
                    camera_urls(cfg),
                    self.key,
                    camera_pairs(cfg),
                    getattr(self, "origin", None),
                    getattr(self, "prefix", None),
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("could not read %s for camera URLs: %r", path, exc)
                return self.cameras
            if cameras.urls != self.cameras.urls:
                log.info("camera URLs in OctoPrint's settings: %s", cameras.describe())
            self.cameras, self.config_stamp = cameras, stamp
        return self.cameras

    def headers_for(self, m):
        """octoprint_headers of `m`, a request or a socket from the gateway."""
        self.current_cameras()  # config.yaml may name another login header by now
        return octoprint_headers(
            m.get("headers"),
            m.get("host", ""),
            m.get("ip", ""),
            getattr(self, "prefix", None),
            self.login_names,
        )

    def web_front(self, path, stand_in=False):
        """(scheme, host, port) the relative camera URL `path` is fetched
        from, or None: --web-front as given, else the front that serves it
        as a picture (WebFronts; `stand_in` as there)."""
        setting = getattr(self, "web_front_setting", "auto")
        if setting and setting != "auto":
            target = absolute_target(setting)
            if target is not None:
                return target[:3]
        return self.web_fronts().find(path, stand_in)

    def web_fronts(self):
        fronts = self.__dict__.get("fronts")
        if fronts is None:
            fronts = self.__dict__.setdefault("fronts", WebFronts(self.port))
        return fronts

    def check_web_fronts(self):
        """Look for the front of each relative camera URL now, so the log
        says at the start which front serves it, or warns."""
        cameras = self.cameras
        for url, entry in cameras.entries.items():
            if entry.target is not None and entry.target[0] == "rel":
                self.web_front(entry.target[1], url in cameras.snapshot_for)

    def proxy_request(self, s):
        if is_picture(s.meta.get("path")):
            return self.picture_request(s)
        m, sid = s.meta, s.id
        t0, sent, status = time.monotonic(), 0, "-"
        self.stats["requests"] += 1
        view = view_path(m.get("path"))
        # The app's web view calls itself a browser; it is the app.
        client = self.clients.key_for(
            m if view is None else dict(m, headers=[["User-Agent", APP_NAME]])
        )
        self.clients.seen(client, 1)
        conn = poll = None
        cameras = self.current_cameras()
        prefix = getattr(self, "prefix", None)
        entry, head_sent, asked = None, False, False
        try:
            path = m.get("path")
            method = m.get("method", "GET")
            if not valid_path(path):
                return self.send_json({"op": "err", "id": sid, "status": 400, "msg": "bad path"})
            size, body = len(s.body), s.body.take()
            if is_live(path):
                status = self.live_request(s, method, path, body)
                return
            if view is not None and not (method == "GET" and view.name == "stream"):
                status = self.view_request(s, view, method, body)
                return
            if view is not None:
                s.view, s.view_checked = view, time.monotonic()
                try:
                    self.view_user(view, VIEW_WAIT_SECONDS)
                    if (
                        sum(getattr(x, "view", None) == view for x in list(self.streams.values()))
                        > VIEW_STREAMS
                    ):
                        raise live.Refused(429, "too many viewers of this address")
                except live.Refused as exc:
                    status = exc.status
                    return self.send_json(
                        {"op": "err", "id": sid, "status": status, "msg": exc.msg}
                    )
            if view is None and method in ("GET", "HEAD") and not path.startswith(WEBCAM_PATH):
                path = cameras.typed(path) or path  # the camera's address at home (Printoid)
            for_app = (
                method == "GET"
                and path.split("?", 1)[0].rstrip("/") in CAMERA_SETTINGS_PATHS
                and self.is_app(m)
                and self.view_on()
                and self.view_camera(m, cameras)
            )
            camera, strict, entry = None, False, None
            poll = self.app_poll(method, path, body)
            if path.startswith(WEBCAM_PATH):
                if method not in ("GET", "HEAD"):
                    return self.send_json(
                        {"op": "err", "id": sid, "status": 405, "msg": "a camera answers GET only"}
                    )
                entry = cameras.lookup(path)
                if entry is None:
                    return self.send_json(
                        {"op": "err", "id": sid, "status": 404, "msg": "unknown camera"}
                    )
                # The camera's answer, also to its address at home, is not OctoPrint's work.
                self.heard(s)
                strict = entry.strict
                headers = {"User-Agent": UA}
                body = None
            else:
                headers = self.headers_for(m)
                if self.is_app(m) and self.view_on():
                    self.remember_app(m)
                if for_app:  # OctoPrint's "not modified" knows nothing of the page
                    headers = {
                        k: v
                        for k, v in headers.items()
                        if k.lower() not in ("if-none-match", "if-modified-since")
                    }
                if s.body.file is not None:
                    # Without a length http.client would send it in chunks.
                    headers["Content-Length"] = str(size)
                if body is not None:
                    kind = header_value(m.get("headers"), "content-type")
                    try:
                        if isinstance(body, (bytes, bytearray)):
                            body = cameras.restore_json(body, kind)
                        elif is_json_type(kind) and file_may_hold_alias(body):
                            raise AliasUnchecked("JSON body too large to check for camera aliases")
                    except ForeignAlias:
                        # Not an alias of this printer's current cameras: nothing is forwarded.
                        status = "refused:foreign camera alias"
                        s.cancel()
                        return self.send_json(
                            {"op": "err", "id": sid, "status": 400, "msg": "foreign camera alias"}
                        )
                    except AliasUnchecked:
                        status = "refused:too large to check"
                        s.cancel()
                        code, msg = 413, "JSON body too large to check for camera aliases"
                        if size <= MAX_JSON_REWRITE:  # it was not in memory because of others
                            code, msg = 503, "too many large requests at once; send this one again"
                        return self.send_json({"op": "err", "id": sid, "status": code, "msg": msg})
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=90)
            if not self.permitted(s.generation):
                # The lease or the auto-off ran out after this request
                # arrived, or its session was switched off (or replaced).
                s.cancel()
                return self.send_json(
                    {"op": "err", "id": sid, "status": 503, "msg": "remote access is off"}
                )
            if self.too_late(s):  # since its turn came: the camera addresses took long
                status = "late"
                return self.refuse_late(s)
            if not s.begin():
                return  # cancelled before dispatch: nothing reaches the local server
            if entry is not None:
                stand_in = cameras.stand_in(path) if view is None else None
                camera = cameras.resolve(
                    path, lambda rel: self.web_front(rel, stand_in is not None)
                )
                if camera is None:
                    # A relative URL that no local front serves as a picture
                    # (WebFronts). Its configured absolute snapshot URL may
                    # stand in; else nothing is fetched at all.
                    if stand_in is not None:
                        sent, status = self.relay_snapshots(s, stand_in, method)
                        return
                    status = "refused:not served here"
                    return self.send_json(
                        {
                            "op": "err",
                            "id": sid,
                            "status": 502,
                            "msg": "this camera address is not served on this board",
                        }
                    )
                scheme, host, port, path = camera
                cls = (
                    http.client.HTTPSConnection
                    if scheme == "https"
                    else http.client.HTTPConnection
                )
                conn = cls(host, port, timeout=30)
            s.conn = conn
            if s.body.file is not None:
                conn.blocksize = CHUNK
            conn.request(method, path, body=body, headers=headers)
            asked = True
            res = conn.getresponse()
            self.heard(s)
            status = res.status
            if strict and not (res.getheader("Content-Type") or "").lower().lstrip().startswith(
                CAMERA_TYPES
            ):
                # A relative URL reaches the local web front, which also
                # serves OctoPrint; a derived one a path the user never typed.
                # Only a picture or picture stream passes.
                status = "refused:not a picture"
                if entry.target[0] == "rel" and "fronts" in self.__dict__:
                    self.fronts.forget(entry.target[1])  # look for its front again next time
                return self.send_json(
                    {
                        "op": "err",
                        "id": sid,
                        "status": 502,
                        "msg": "the camera address did not answer with a picture",
                    }
                )
            if camera is not None and 300 <= res.status < 400:
                # Followed by the client it would leave the alias: to a LAN
                # address, or (a relative one) into OctoPrint.
                status = "refused:redirect"
                return self.send_json(
                    {
                        "op": "err",
                        "id": sid,
                        "status": 502,
                        "msg": "the camera address redirects; "
                        "set the final camera URL in OctoPrint",
                    }
                )
            if camera is not None:
                out = [[k, v] for k, v in res.getheaders() if k.lower() in CAMERA_RESPONSE_HEADERS]
                out += CAMERA_GUARD
            else:
                out = [[k, v] for k, v in res.getheaders() if k.lower() not in DROP_RESPONSE]
                if prefix is not None:
                    out = scope_response_headers(out, prefix, m.get("host", ""))
            delimiter = (
                multipart_boundary(res.getheader("Content-Type")) if camera is not None else None
            )
            if view is not None:
                out = VIEW_STREAM_HEADERS
                if delimiter is None:
                    return self.send_json(
                        {"op": "err", "id": sid, "status": 502, "msg": "no MJPEG stream"}
                    )
            elif delimiter is not None and "Mozilla" not in (
                header_value(m.get("headers"), "user-agent") or ""
            ):
                self.mjpeg_shown()
            first, head_sent, scan = b"", False, None
            if poll is not None and poll.say and status == 200:
                first = poll.add(res.read())
            if delimiter is not None:
                # The camera's own Content-Type stays: parts go out under its boundary,
                # so a body that stops parsing can still be passed on as it is.
                self.send_json({"op": "res", "id": sid, "status": res.status, "headers": out})
                head_sent, s.size = True, math.inf
                sent, status, rest = self.relay_mjpeg(s, res, delimiter)
                if rest is None or view is not None:
                    if not s.cancelled.is_set():
                        self.send_end(s)
                    return
                first = rest
            elif (
                camera is None
                and cameras.urls
                and "json" in (res.getheader("Content-Type") or "").lower()
            ):
                # Camera URLs never leave in a JSON response. One that fits is
                # parsed and rewritten (any encoding); a larger one -- known
                # from Content-Length before reading, or from reading one byte
                # past the limit -- is scanned as it streams and cut off before
                # a URL in a known form goes out. One that does not parse is
                # withheld: it cannot be checked.
                length = res.getheader("Content-Length") or ""
                if not (length.isdigit() and int(length) > MAX_JSON_REWRITE):
                    first = res.read(MAX_JSON_REWRITE + 1)
                if len(first) > MAX_JSON_REWRITE or (
                    length.isdigit() and int(length) > MAX_JSON_REWRITE
                ):
                    if path.split("?", 1)[0].rstrip("/") in CAMERA_SETTINGS_PATHS:
                        # Where the camera URLs live, a body that cannot be
                        # parsed is not passed on: the scanner below would
                        # miss a URL in an unusual encoding.
                        log.warning(
                            "a settings response too large to check for camera URLs; withheld"
                        )
                        status = "withheld"
                        return self.send_json(
                            {
                                "op": "err",
                                "id": sid,
                                "status": 502,
                                "msg": "the board could not check this response "
                                "for camera addresses",
                            }
                        )
                    scan = cameras.scanner()
                    first = scan.feed(first)
                else:
                    try:
                        first = cameras.rewrite_json(first)
                    except ValueError:
                        log.warning(
                            "a JSON response from OctoPrint does not parse, or a camera URL "
                            "survived its rewrite; withheld"
                        )
                        status = "withheld"
                        return self.send_json(
                            {
                                "op": "err",
                                "id": sid,
                                "status": 502,
                                "msg": "the board could not check this response "
                                "for camera addresses",
                            }
                        )
                    if (
                        method == "POST"
                        and status == 200
                        and path.split("?", 1)[0] == "/api/login"
                        and self.is_app(m)
                    ):
                        self.remember_session(m, first)
                    if for_app and status == 200:
                        paged = self.app_settings(m, first, cameras)
                        if paged is not first:
                            first = paged
                            out = [h for h in out if h[0].lower() not in ("etag", "last-modified")]
            if not head_sent:
                head = {"op": "res", "id": sid, "status": res.status, "headers": out}
                # Only for a body that passes as it comes, so never for one read above.
                as_it_comes = not first and scan is None and method != "HEAD"
                if as_it_comes and getattr(res, "length", None) is not None:
                    head["length"] = res.length
                self.send_json(head)
                head_sent = True
                s.size = head.get("length", len(first) if first and scan is None else None)
            for off in range(0, len(first), CHUNK):
                self.send_body(s, first[off : off + CHUNK])
                sent += len(first[off : off + CHUNK])
            while not s.cancelled.is_set():
                if not s.running.wait(BODY_STALL_SECONDS):
                    status = self.end_stalled(s, BODY_STALL_SECONDS)
                    break
                if s.cancelled.is_set():
                    break
                chunk = res.read1(CHUNK)
                if not chunk:
                    if getattr(res, "length", None):
                        # read1() ends without an error when OctoPrint breaks off. Said to the
                        # client, or half a file would look like all of it.
                        raise http.client.IncompleteRead(b"", res.length)
                    if scan is not None:
                        chunk = scan.flush()
                        scan = None
                        if chunk:
                            self.send_body(s, chunk)
                            sent += len(chunk)
                    break
                if scan is not None:
                    chunk = scan.feed(chunk)
                    if not chunk:
                        continue
                self.send_body(s, chunk)
                sent += len(chunk)
            if not s.cancelled.is_set():
                self.send_end(s)
        except CameraLeak:
            log.warning(
                "a JSON response too large to rewrite carries a camera URL; cut off before it"
            )
            status = "withheld"
            s.cancel()
            try:
                self.send_json(
                    {
                        "op": "err",
                        "id": sid,
                        "status": 502,
                        "msg": "response carries a camera address",
                    }
                )
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            if not s.cancelled.is_set():
                status = "err:" + type(exc).__name__
                if entry is None and not head_sent and isinstance(exc, OSError):
                    # OctoPrint itself did not answer (refused, reset, timed
                    # out before its head): the Worker shows "unreachable", not
                    # a bad gateway.
                    msg = {
                        "op": "err",
                        "id": sid,
                        "status": 503,
                        "msg": NOT_KNOWN if asked and s.level == ACT else "OctoPrint unreachable",
                        "state": "unreachable",
                    }
                else:
                    msg = {
                        "op": "err",
                        "id": sid,
                        "status": 502,
                        "msg": "upstream: " + type(exc).__name__,
                    }
                try:
                    self.send_json(msg)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if conn is not None:
                conn.close()
            if poll is not None:
                poll.busy, poll.seen = poll.busy - 1, time.monotonic()
            self.drop_stream(s)
            self.clients.seen(client, -1)
            # The query string is never logged: OctoPrint accepts ?apikey=.
            shown = (m.get("path") or "").split("?", 1)[0]
            if is_live(shown):
                shown = re.sub(r"(/sessions/)[^/]+", r"\1...", shown)
            elif view is not None:  # neither the signature nor a session's id
                shown = "%s%s/.../%s" % (
                    WEBCAM_PATH,
                    view.token,
                    re.sub(r"(/sessions/)[^/]+", r"\1...", view.name),
                )
            log.info(
                "%s %s -> %s %dB %.0fms%s%s",
                m.get("method"),
                shown,
                status,
                sent,
                (time.monotonic() - t0) * 1000,
                " cancelled" if s.cancelled.is_set() else "",
                " (%s, waited %.0fms)" % (LEVEL_NAMES[s.level], (t0 - s.waiting_since) * 1000)
                if s.works and s.waiting_since is not None
                else "",
            )

    # -- pictures of alerts --------------------------------------------------

    def picture_store(self):
        """The pictures the plugin keeps (gateway/pictures.py), or None."""
        folder = getattr(self, "run_dir", None)
        if pictures is None or folder is None:
            return None
        if self._pictures is None:
            self._pictures = pictures.Store(os.path.join(folder, pictures.FOLDER))
        return self._pictures

    def picture_request(self, s):
        """The picture of one alert, for the link in a message. The gateway let it in without a
        login, so the link is checked again here, and OctoPrint never sees the request. Whoever
        asks is no client for the status chip: a notification loads it by itself."""
        t0, status, jpeg, store = time.monotonic(), 503, None, self.picture_store()
        try:
            if s.meta.get("method") != "GET":
                status = 405
            elif store is not None and self.permitted(s.generation) and s.begin():
                who = self.identity
                status, jpeg = store.answer(
                    s.meta.get("path"), who.key, who.printer, who.cred_version
                )
            if jpeg is None:
                self.send_json({"op": "err", "id": s.id, "status": status, "msg": "no picture"})
                return
            head = [["Content-Type", "image/jpeg"], ["Cache-Control", "no-store"]]
            self.send_json(
                {"op": "res", "id": s.id, "status": 200, "headers": head, "length": len(jpeg)}
            )
            for at in range(0, len(jpeg), CHUNK):  # in pieces: others send between them
                if s.cancelled.is_set():
                    return
                self.send_frame(KIND_BODY, s.id, jpeg[at : at + CHUNK])
            self.send_json({"op": "end", "id": s.id})
        except Exception as exc:  # noqa: BLE001 -- the link is gone, and the client with it
            status = "err:" + type(exc).__name__
        finally:
            self.drop_stream(s)
            log.info(
                "%s %s... -> %s %dB %.0fms",
                s.meta.get("method"),
                pictures.PATH if pictures is not None else "",
                status,
                len(jpeg or b""),
                (time.monotonic() - t0) * 1000,
            )

    # -- direct video ------------------------------------------------------

    def live_source(self, token):
        """The media source of the camera with this alias token, or None:
        only a camera in OctoPrint's settings, only at the signalling address
        its URL names."""
        entry = self.current_cameras().lookup(WEBCAM_PATH + token)
        signal_at = entry.signal if entry is not None else None
        if entry is None or entry.target is None:
            return None
        if signal_at is None:
            # An MJPEG or snapshot URL: a camera-streamer may stand behind it.
            signal_at = entry.target
        if signal_at[0] == "rel":
            front = self.web_front(entry.target[1])
            signal_at = None if front is None else front + (signal_at[1],)
        signal_at = None if signal_at is None else self.live_finder.find(signal_at)
        return None if signal_at is None else live.CameraStreamer(signal_at)

    def live_user(self, m):
        """The OctoPrint user behind a request, if it may watch the webcam;
        None if not. OctoPrint decides, from the request's own cookies or API
        key: the gateway password alone does not open direct video."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = self.headers_for(m)
            for name in [
                n
                for n in headers
                if n.lower() in ("content-type", "if-none-match", "if-modified-since")
            ]:
                del headers[name]
            conn.request("GET", "/api/currentuser", headers=headers)
            res = conn.getresponse()
            data = json.loads(res.read(256 * 1024)) if res.status == 200 else {}
            allowed = data.get("permissions")
            if isinstance(allowed, list) and ("WEBCAM" in allowed or "ADMIN" in allowed):
                return "user:" + str(data.get("name") or "")
        except ValueError:
            pass
        finally:
            conn.close()
        return None

    def live_request(self, s, method, path, body, who=None):
        """One request on live.PATH. Returns the status for the log. `who`
        gives the user when it is not the one of the request's own login
        (view_request); it raises live.Refused for none."""
        m, sid = s.meta, s.id
        origin = header_value(m.get("headers"), "origin")
        kind = (
            (header_value(m.get("headers"), "content-type") or "").split(";", 1)[0].strip().lower()
        )
        user = None
        if origin is not None and origin != "https://" + m.get("host", ""):
            # A browser adds cached Basic credentials to a page of another site, too.
            status, answer = 403, {"error": "cross-site request"}
        elif method == "POST" and kind != "application/json":
            status, answer = 415, {"error": "application/json only"}
        elif not self.permitted(s.generation) or not s.begin():
            status, answer = 503, {"error": "remote access is off"}
        else:
            why = 403, "log in to OctoPrint first"
            try:
                user = self.live_user(m) if who is None else who()
            except live.Refused as exc:
                why = exc.status, exc.msg
            if user is None and why[0] != 403:
                status, answer = why[0], {"error": why[1]}
            elif user is None:
                parts = path.split("?", 1)[0][len(live.PATH) :].strip("/").split("/")
                if len(parts) > 1 and parts[0] == "sessions":
                    self.live.end_user(parts[1], "the user may no longer watch")
                status, answer = why[0], {"error": why[1]}
            else:
                status, answer = self.live.handle(method, path, body, user)
                opened = (
                    self.live.sessions.get(answer["id"])
                    if who is not None and status == 201
                    else None
                )
                if opened is not None:
                    opened.view = True  # for end_views
        return self.send_answer(
            sid,
            status,
            [["Content-Type", "application/json"], ["Cache-Control", "no-store"]],
            json.dumps(answer).encode(),
        )

    def send_answer(self, sid, status, headers, body):
        self.send_json({"op": "res", "id": sid, "status": status, "headers": headers})
        self.send_frame(KIND_BODY, sid, body)
        self.send_json({"op": "end", "id": sid})
        return status

    # -- the page OctoApp shows as its camera --------------------------------

    def view_on(self):
        return self.control_app is True and getattr(self, "live", None) is not None

    def tell_view(self):
        """Tell the gateway whether signed camera addresses are served: it
        lets them in without its login only then. An older gateway takes no
        notice. One at a time, so that the last word is the present one."""
        with self.view_lock:
            try:
                self.send_json(
                    {"op": "state", "state": "view on" if self.view_on() else "view off"}
                )
            except Exception as exc:  # noqa: BLE001
                log.debug("the gateway is not connected (%r); it is told when it is", exc)

    @staticmethod
    def is_app(m):
        return client_label(header_value(m.get("headers"), "user-agent") or "")[0] == APP_NAME

    @staticmethod
    def app_login(m):
        """The hash of the login (the API key) of a request OctoApp made; None without one."""
        login = header_value(m.get("headers"), "x-api-key") or header_value(
            m.get("headers"), "cookie"
        )
        return hashlib.sha256(login.encode()).hexdigest() if login else None

    def remember_app(self, m):
        """Keep the login of a request OctoApp made, in memory: the only way to
        ask OctoPrint later whether its user may still watch."""
        login = self.app_login(m)
        if login is None:
            return None
        with self.app_lock:
            tag = self.view_tag(login)
            held = self.app_logins.setdefault(
                tag, {"tag": tag, "visits": collections.OrderedDict(), "loose": None}
            )
            held.update((k, m.get(k)) for k in ("headers", "host", "ip"))
            self.app_logins.move_to_end(tag)
            while len(self.app_logins) > APP_LOGINS:
                self.app_logins.popitem(last=False)
            return held

    def remember_session(self, m, data):
        """OctoPrint's answer to the app's /api/login names the session its
        socket will log in with: a new Visit, or the one whose settings were
        answered a moment before (OctoApp on Android asks for them first)."""
        try:
            session = session_hash(json.loads(data).get("session"))
        except (ValueError, AttributeError):
            return
        held = self.remember_app(m)
        if held is None or session is None:
            return
        with self.app_lock:
            loose, held["loose"] = held["loose"], None
            visit = Visit()
            if loose is not None and visit.born - loose.given < VIEW_START_SECONDS:
                visit, loose.born = loose, visit.born
            held["visits"][session] = visit
            lasting = self.app_sockets()
            for old in [k for k in held["visits"] if k not in lasting][
                : max(0, len(held["visits"]) - APP_VISITS)
            ]:
                if old != session:
                    del held["visits"][old]

    def app_poll(self, method, path, body):
        """The Poll whose turn this request is, or None. Its login comes with
        "xhr_send": ["{\"auth\": ...}"]."""
        match = SOCKJS_POLL.match(path.split("?", 1)[0]) if method == "POST" else None
        if match is None:
            return None
        with self.app_lock:
            poll = self.app_polls.setdefault(match[1], Poll())
            self.app_polls.move_to_end(match[1])
            while len(self.app_polls) > APP_POLLS:
                self.app_polls.popitem(last=False)
            poll.busy += 1
        # A login is short: one that waits in a file (Body) is none.
        short = isinstance(body, (bytes, bytearray))
        if match[2] == "xhr_send" and short and b"auth" in body[:64]:
            try:
                for say in json.loads(body):
                    poll.session = (
                        session_hash(json.loads(say).get("auth", "").rpartition(":")[2])
                        or poll.session
                    )
            except (ValueError, TypeError, AttributeError):
                pass
        return poll

    def app_sockets(self):
        """session -> [(number of the socket, Socket or Poll)] of what is open
        to OctoPrint now. An app closes its socket in the background."""
        found = {}
        for sid, sock in list(self.sockets.items()) + [
            (None, p) for p in list(self.app_polls.values()) if p.lasts()
        ]:
            found.setdefault(sock.session, []).append((sid, sock))
        found.pop(None, None)
        return found

    def app_starts(self):
        """Whether an app's socket was just opened that has not logged in yet."""
        now = time.monotonic()
        return any(
            s.session is None
            and s.name in (APP_NAME, "Android app", "Unknown")
            and now - s.opened < VIEW_START_SECONDS
            for s in list(self.sockets.values())
            + [p for p in list(self.app_polls.values()) if p.lasts()]
        )

    def view_mac(self, *parts):
        key = self.key.encode() if isinstance(self.key, str) else bytes(self.key)
        return hmac.new(key, ".".join(("pzview.v1",) + parts).encode(), hashlib.sha256).digest()

    def view_tag(self, login):
        """The login's part of a page address."""
        return self.view_mac("app", login).hex()[:LOGIN_TAG]

    def view_visit(self, held):
        """Which opening of the app reads the settings now, and so what it
        gets. The request itself does not say: every phone of a user has the
        same key. In doubt it is the page's address, and the same as before,
        so that a phone that plays direct video keeps it and does not start
        it anew; the others are told once more (check_views)."""
        now, lasting = time.monotonic(), self.app_sockets()
        with self.app_lock:
            visits = [
                v
                for session, v in held["visits"].items()
                if session in lasting or now - v.born < VIEW_START_SECONDS
            ]
            loose = held["loose"]
            if loose is not None and now - loose.given >= VIEW_START_SECONDS:
                loose = held["loose"] = None
            new = [v for v in visits if v.state is None]
            starts = new or (loose is None and (not visits or self.app_starts()))
            for poll in [p for p in list(self.app_polls.values()) if p.say and starts]:
                poll.say[1].again, poll.say = now, None
            for visit in [v for v in visits if v.told]:
                if not starts:  # what it was told to do
                    if visit.read is None:
                        visit.read = visit.given = now
                        log.info(
                            "OctoApp has read the settings again: %s",
                            "MJPEG" if visit.told == "mjpeg" else "the page",
                        )
                    if visit.state != visit.told:
                        visit.state, visit.shown = visit.told, False
                    return visit
                # Another phone is opening: once more later.
                visit.told, visit.given, visit.again = None, now, now
            if not starts:  # one that lasts reads them again
                known = visits + ([loose] if loose is not None else [])
                paged = [v for v in known if v.state != "mjpeg"]
                recent = [v for v in paged if now - v.given < VIEW_START_SECONDS]
                if paged and not recent:
                    for visit in known:
                        visit.again = now if visit.state == "mjpeg" else None
                visit = max(recent or paged or known, key=lambda v: v.given)
                if visit.state == "wait" and not recent:
                    visit.given = now
                return visit
            # A new opening. The app first asks for the address it kept, and reads the settings
            # then.
            used = {v.mark for session, v in held["visits"].items() if session in lasting}
            kept = [
                tag[LOGIN_TAG:]
                for tag, at in self.app_asked.items()
                if tag.startswith(held["tag"])
                and now - at < VIEW_START_SECONDS
                and tag[LOGIN_TAG:] not in used
            ]
            mark = kept[-1] if kept else os.urandom(8).hex()[LOGIN_TAG:]
            self.app_asked.pop(held["tag"] + mark, None)
            if not new:
                held["loose"] = Visit()
            # Two phones open at once (OctoPrint started again): which of them has the address is
            # not known, so none is told.
            doubt = (
                sum(v.state is None for session, v in held["visits"].items() if session in lasting)
                > 1
            )
            for visit in new or [held["loose"]]:
                visit.mark, visit.state, visit.given = (
                    mark,
                    "page" if kept else "left" if doubt else "wait",
                    now,
                )
            return visit

    def page_asked(self, tag, opens):
        """An app asks for the page (`opens`), or the page for a picture."""
        lasting = self.app_sockets()
        with self.app_lock:
            held = self.app_logins.get(tag[:LOGIN_TAG])
            visits = [
                (session, v)
                for session, v in (
                    [] if held is None else list(held["visits"].items()) + [(None, held["loose"])]
                )
                if v is not None and v.mark == tag[LOGIN_TAG:]
            ]
            # The address it kept (view_visit).
            if opens and not any(session in lasting for session, _ in visits):
                self.app_asked[tag] = time.monotonic()
                self.app_asked.move_to_end(tag)
                while len(self.app_asked) > APP_VISITS:
                    self.app_asked.popitem(last=False)
            for session, visit in visits:
                if visit.state != "page":
                    if visit.state == "mjpeg":  # it was only slow: the page after all
                        self.tell_app(session, visit, "page")
                    else:
                        visit.state, visit.told, visit.again = "page", None, None

    def mjpeg_shown(self):
        """An app opened the camera's MJPEG stream."""
        for held in list(self.app_logins.values()):
            for visit in list(held["visits"].values()):
                visit.shown = visit.shown or visit.state == "mjpeg"

    def view_camera(self, m, cameras):
        """Whether this request for the settings may be answered with the
        page's address: a camera has direct video. Else OctoApp is an app
        like all others."""
        try:
            return self.app_login(m) is not None and any(
                self.live_source(cameras.token(url)) is not None for url in cameras.urls
            )
        except (OSError, http.client.HTTPException, live.Refused):
            return False  # the camera is just starting: MJPEG until the app starts again

    def view_sign(self, token, end, app):
        """Over the printer and its credential version too: a new gateway
        password ends every address. The Worker has the same key and checks
        it as well (records.ts viewSignature)."""
        mac = self.view_mac(
            "page", self.identity.printer, str(self.identity.cred_version), token, end, app
        )
        return base64.urlsafe_b64encode(mac).decode().rstrip("=")

    def app_settings(self, m, data, cameras):
        """OctoPrint's settings (aliases already in place) as OctoApp gets
        them: the stream address of the default camera, when it is a
        camera-streamer with WebRTC, is the page's. The page also flips and
        rotates, so the app is told not to. Nothing else changes."""
        try:
            obj = json.loads(data)
            webcam = obj["webcam"]
            alias, url = webcam["streamUrl"], cameras.restored(webcam["streamUrl"])
            if (
                url is None
                or not webcam["webcamEnabled"]
                or not view_page("", "")
                or self.live_source(cameras.token(url)) is None
                or self.live_user(m) is None
            ):
                return data
            held = self.remember_app(m)
            visit = self.view_visit(held)
            if visit.state == "mjpeg":
                return data
            turn = "".join(letter for letter, key in TURNS if webcam[key])
            size = (960, 720) if webcam["streamRatio"] == "4:3" else (1280, 720)
            token, tag = cameras.token(url), held["tag"] + visit.mark
            end = str(int(time.time()) // VIEW_STEP * VIEW_STEP + VIEW_SECONDS)
            page = (
                "%s/%s.%s.%s/view%s?octoAppIframe&octoAppVideoWidth=%d&octoAppVideoHeight=%d"
                % (
                    (alias, end, tag, self.view_sign(token, end, tag), "-" + turn if turn else "")
                    + (size[::-1] if "r" in turn else size)
                )
            )
            obj = cameras._walk(obj, lambda s: page if s == alias else s)
            for part, stream in camera_parts(obj):
                if stream == page:
                    part.update((key, False) for _, key in TURNS if key in part)
            # Told again: right after an update of the gateway its object may still run the old
            # code.
            self.tell_view()
            return json.dumps(obj).encode()
        except (
            KeyError,
            TypeError,
            AttributeError,
            ValueError,
            OSError,
            http.client.HTTPException,
            live.Refused,
        ):
            return data

    def view_user(self, view, wait=0):
        """The user of the login an address of the page was made for. It holds
        until its end, as long as the switch is on and OctoPrint accepts the
        login and lets its user watch. A board that has just started knows no
        login yet: `wait` for it. Raises live.Refused: 403 for good, 503 for
        what a moment may change."""
        if not self.view_on():
            raise live.Refused(403, "direct video in OctoApp is switched off")
        if (
            not hmac.compare_digest(view.sign, self.view_sign(view.token, view.end, view.app))
            or int(view.end) <= time.time()
        ):
            raise live.Refused(403, "this camera address is no longer valid")
        end = time.monotonic() + wait
        while view.app[:LOGIN_TAG] not in self.app_logins:
            if time.monotonic() >= end:
                raise live.Refused(503, "OctoApp has not logged in yet")
            time.sleep(0.1)
        user = self.live_user(self.app_logins[view.app[:LOGIN_TAG]])
        if user is None:
            raise live.Refused(403, "the user may no longer watch")
        return user

    def view_request(self, s, view, method, body):
        """The page itself, or its signalling for direct video. Returns the
        status for the log. The page shows nothing private and is there for
        any address: it can say that its address has ended, and ask again
        when OctoApp is not ready yet; an error in its place could not."""
        if view.name == "live/sessions" or not view.name.startswith("live/"):
            self.page_asked(view.app, not view.name.startswith("live/"))
        if view.name.startswith("live/"):
            if view.name == "live/sessions":
                # This camera, whatever was asked for.
                body = json.dumps({"camera": view.token}).encode()
            wait = VIEW_WAIT_SECONDS if view.name == "live/sessions" else 0
            return self.live_request(
                s, method, live.PATH + view.name[4:], body, lambda: self.view_user(view, wait)
            )
        page = view_page(view.token, view.name.partition("-")[2]) if method == "GET" else None
        if page is not None and self.permitted(s.generation) and s.begin():
            return self.send_answer(s.id, 200, *page)
        status = 405 if method != "GET" else 503
        self.send_json({"op": "err", "id": s.id, "status": status, "msg": "not available"})
        return status

    def end_view(self, s, why):
        """End an open MJPEG stream of the page."""
        log.info("a live view of OctoApp ended: %s", why)
        s.cancel()
        try:
            self.send_end(s)
        except Exception:  # noqa: BLE001
            pass

    def end_views(self):
        for s in [s for s in list(self.streams.values()) if getattr(s, "view", None)]:
            self.end_view(s, "switched off")
        for s in [s for s in list(self.live.sessions.values()) if getattr(s, "view", None)]:
            self.live.end(s, "direct video in OctoApp was switched off")

    def check_views(self):
        """Every second: an open stream of the page is checked again every
        VIEW_CHECK_SECONDS (direct video is with each renewal), and an app
        that is open and does not ask for the page gets MJPEG."""
        now = time.monotonic()
        for s in list(self.streams.values()):
            if getattr(s, "view", None) and now - s.view_checked >= VIEW_CHECK_SECONDS:
                s.view_checked = now
                threading.Thread(target=self.check_view, args=(s,), daemon=True).start()
        lasting = self.app_sockets() if self.view_on() else {}
        with self.app_lock:
            for held in list(self.app_logins.values()):
                self.check_visits(held["visits"], lasting, now)

    def check_visits(self, visits, lasting, now):
        """One is told at a time, and none while another opens: what reads the
        settings next must be that one."""
        visits = [
            (session, v, max(v.given, lasting[session][0][1].opened))
            for session, v in visits.items()
            if session in lasting
            and not any(isinstance(sock, Poll) and sock.say for _, sock in lasting[session])
        ]
        for _, v, _ in visits:
            if v.told and v.read is not None and now - v.read >= VIEW_AGAIN_SECONDS:
                v.told = None
            elif v.told and v.read is None and now - v.told_at >= VIEW_START_SECONDS:
                log.info("OctoApp did not read the settings again")
                v.told, v.shown = None, True
                if v.state == "wait":
                    v.state = "left"
            elif v.told:
                return
        for session, v, since in visits:
            if any(
                o is not v and o.state != "mjpeg" and now - o.given < VIEW_START_SECONDS
                for _, o, _ in visits
            ):
                continue
            if v.state == "wait" and now - since >= VIEW_MISSING_SECONDS:
                log.info(
                    "OctoApp did not ask for the page for direct video (its free version does "
                    "not): it is told to read the settings again"
                )
                return self.tell_app(session, v, "mjpeg")
            if v.state == "mjpeg" and not v.shown and now - v.given >= VIEW_START_SECONDS:
                # It does not show the camera at all: also a paid one is like this, which wants the
                # page later.
                return self.tell_app(session, v, "left")
            if (
                v.state == "mjpeg"
                and v.again is not None
                and now - v.again >= VIEW_MISSING_SECONDS
            ):
                return self.tell_app(session, v, "mjpeg")

    def tell_app(self, session, visit, what):
        """OctoPrint's own event after a change of the settings, to this app's
        socket alone: it reads them again (3.2.37 on iOS within a second) and
        gets `what`. Nothing goes to OctoPrint or the printer."""
        changed = os.urandom(16).hex()  # OctoPrint's hash of its settings: another one
        text = json.dumps(
            {
                "event": {
                    "type": "SettingsUpdated",
                    "payload": {"config_hash": changed, "effective_hash": changed},
                }
            }
        )
        visit.read = visit.again = None
        for sid, sock in self.app_sockets().get(session, ()):
            if isinstance(sock, Poll):
                sock.say = text, visit, what
                continue
            visit.told, visit.told_at = what, time.monotonic()
            try:
                self.send_frame(KIND_TEXT, sid, text.encode())
            except Exception:  # noqa: BLE001
                # The link broke: the app reads the settings when it starts again.
                pass

    def check_view(self, s):
        try:
            self.view_user(s.view)
        except live.Refused as exc:
            if exc.status == 403:
                self.end_view(s, exc.msg)
        except (OSError, http.client.HTTPException):
            # OctoPrint does not answer: asked again; without it the plugin's lease ends everything
            pass

    def relay_mjpeg(self, s, res, delimiter):
        """Pass at most self.max_fps parts a second of a camera's multipart
        stream. Returns (bytes sent, a status note for the log, rest): rest
        is None, or the unparsed bytes of a body that stopped parsing -- the
        caller passes those and everything after on untouched."""
        parts = MultipartParts(delimiter)
        due, sent, passed, dropped = 0.0, 0, 0, 0
        paused_at = None
        while not s.cancelled.is_set():
            if s.running.is_set():
                paused_at = None
            elif paused_at is None:
                paused_at = time.monotonic()
            elif time.monotonic() - paused_at > STALL_SECONDS:
                return (
                    sent,
                    "multipart %d parts passed, %d dropped, %s"
                    % (passed, dropped, self.end_stalled(s, STALL_SECONDS)),
                    None,
                )
            chunk = res.read1(CHUNK)
            if not chunk:
                break
            try:
                frames = parts.feed(chunk)
            except ValueError as exc:
                log.warning(
                    "camera stream does not parse (%s); the rest is passed on untouched", exc
                )
                return (
                    sent,
                    "multipart %d parts passed, %d dropped, then untouched" % (passed, dropped),
                    bytes(parts.buf),
                )
            for ctype, frame in frames:
                now = time.monotonic()
                interval = 1.0 / self.max_fps if self.max_fps > 0 else 0.0
                # A schedule rather than a minimum gap: a 15 fps camera capped at
                # 10 passes two frames in three, not one in two. The tolerance
                # absorbs arrival jitter. No catching up after a pause: the
                # schedule starts again one interval after the first frame.
                if not s.running.is_set() or now < due - 0.25 * interval:
                    dropped += 1
                    continue
                if self.data is not None and self.data.leave_out(s, now):
                    dropped += 1
                    continue
                due = due + interval if now - due < interval else now + interval
                # Our own page gets each picture behind its length: nothing to look for.
                part = (
                    mjpeg_part(delimiter, ctype, frame)
                    if getattr(s, "view", None) is None
                    else len(frame).to_bytes(4, "big") + frame
                )
                # One WebSocket message per frame: the object bills inbound messages
                # 20:1, and a frame (MAX_FRAME) is far below its 32 MiB message cap.
                self.send_body(s, part)
                sent += len(part)
                passed += 1
        return (
            sent,
            "multipart %d parts passed in %d messages, %d dropped" % (passed, passed, dropped),
            None,
        )

    def relay_snapshots(self, s, target, method):
        """A relative stream URL that no local front serves, made from its
        configured absolute snapshot URL (Cameras.stand_in; `target` is that
        URL's (scheme, host, port, path), never a client's choice): fetched
        again and again, each picture sent as one part of a multipart
        stream, at most self.max_fps a second (read for every picture, like
        relay_mjpeg; SNAPSHOT_STREAM_FPS while the cap is off). Nothing is
        fetched while the gateway asks us to pause; a stream paused
        STALL_SECONDS is ended. A fetch that fails, or answers with anything
        but a 200 picture, ends the stream and nothing of it passes; if the
        first one does, the client gets a 502 and no stream at all. Returns
        (bytes sent, a status note for the log)."""
        scheme, host, port, path = target
        head = {
            "op": "res",
            "id": s.id,
            "status": 200,
            "headers": [
                ["Content-Type", "multipart/x-mixed-replace;boundary=" + SNAPSHOT_BOUNDARY],
                ["Cache-Control", "no-store"],
            ],
        }
        if method != "GET":
            self.send_json(head)
            self.send_json({"op": "end", "id": s.id})
            return 0, "from snapshots: HEAD"
        delimiter = b"--" + SNAPSHOT_BOUNDARY.encode()
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = s.conn = cls(host, port, timeout=SNAPSHOT_SECONDS)
        due, sent, passed, paused_at, why = 0.0, 0, 0, None, "ended"
        try:
            while not s.cancelled.is_set():
                now = time.monotonic()
                if not s.running.is_set():
                    if paused_at is None:
                        paused_at = now
                    elif now - paused_at > STALL_SECONDS:
                        why = self.end_stalled(s, STALL_SECONDS)
                        break
                    s.running.wait(0.25)
                    continue
                paused_at = None
                interval = 1.0 / (self.max_fps if self.max_fps > 0 else SNAPSHOT_STREAM_FPS)
                if now < due:
                    s.cancelled.wait(min(due - now, 0.25))
                    continue
                if self.data is not None and self.data.leave_out(s, now):
                    s.cancelled.wait(0.05)
                    continue
                # The schedule of relay_mjpeg, without its tolerance: here the
                # board decides when a picture is taken.
                due = due + interval if now - due < interval else now + interval
                conn.request("GET", path, headers={"User-Agent": UA})
                res = conn.getresponse()
                kind = (res.getheader("Content-Type") or "").split(";", 1)[0].strip()
                if res.status != 200 or not kind.lower().startswith("image/"):
                    why = "the snapshot URL answered %d %s" % (res.status, kind or "(no type)")
                    break
                frame = res.read(MAX_FRAME + 1)
                if len(frame) > MAX_FRAME:
                    why = "a snapshot larger than %d bytes" % MAX_FRAME
                    break
                if s.cancelled.is_set():
                    break
                if head is not None:
                    self.send_json(head)
                    head, s.size = None, math.inf
                piece = mjpeg_part(delimiter, kind, frame)
                self.send_body(s, piece)
                sent += len(piece)
                passed += 1
        except (OSError, http.client.HTTPException) as exc:
            why = "the snapshot URL failed: " + type(exc).__name__
        finally:
            conn.close()
        if not s.cancelled.is_set():
            if head is not None:
                self.send_json(
                    {
                        "op": "err",
                        "id": s.id,
                        "status": 502,
                        "msg": "the camera's snapshot address did not answer with a picture",
                    }
                )
            else:
                self.send_end(s)
        return sent, "from snapshots: %d parts, %s" % (passed, why)

    def end_stalled(self, s, seconds):
        """Abort a response nobody has read for `seconds`: the gateway drops
        it, the upstream connection closes, the client's count goes down."""
        try:
            self.send_json({"op": "err", "id": s.id, "status": 504, "msg": "nobody is reading"})
        except Exception:  # noqa: BLE001
            pass
        s.cancel()
        return "stalled %ds, ended" % seconds

    # -- WebSocket ---------------------------------------------------------

    def proxy_socket(self, m, sock):
        sid, path = m["id"], m.get("path")
        closed = {"op": "ws_close", "id": sid}
        self.stats["sockets"] += 1
        if sock.closed:
            return  # closed (the client left) before this thread ran
        if not sock.allowed():
            self.forget_socket(sid, sock)
            sock.close()
            return self.send_json({"op": "ws_close", "id": sid})
        if not valid_path(path):
            self.forget_socket(sid, sock)
            return self.send_json({"op": "ws_close", "id": sid})
        headers = self.headers_for(m)
        origin = next((v for k, v in headers.items() if k.lower() == "origin"), None)
        if origin is not None and origin != "https://" + m.get("host", ""):
            # The gateway already refuses these; checked again so the board never vouches for one.
            log.info("WS %s -> refused, foreign Origin %s", path.split("?", 1)[0], origin[:100])
            self.forget_socket(sid, sock)
            return self.send_json({"op": "ws_close", "id": sid})
        for name in list(headers):
            if name.lower() in ("origin", "accept-encoding") or name.lower().startswith(
                "sec-websocket"
            ):
                headers.pop(name)
        t0 = time.monotonic()
        try:
            # Tornado compares Origin with Host after X-Forwarded-Proto made the
            # request https; anything else gets 403 and SockJS falls back to polling.
            # Only same-origin or Origin-less (native app) sockets get this far.
            conn = websocket.create_connection(
                "ws://127.0.0.1:%d%s" % (self.port, path),
                header=["%s: %s" % kv for kv in headers.items()],
                timeout=30,
                origin="https://127.0.0.1:%d" % self.port,
            )
        except Exception as exc:  # noqa: BLE001
            log.info("WS %s -> refused (%s)", path.split("?", 1)[0], type(exc).__name__)
            self.forget_socket(sid, sock)
            try:
                self.send_json({"op": "ws_close", "id": sid})
            except Exception:  # noqa: BLE001
                pass
            return
        # A deadline for every send to OctoPrint (the writer, a close frame).
        # Reads time out too and are simply retried: OctoPrint may stay quiet.
        conn.settimeout(SOCKET_WRITE_SECONDS)
        if not sock.attach(conn):
            # Closed while OctoPrint was answering (the client left), or its
            # session is over now (the lease or the auto-off ran out, or a
            # switch-off): attach() checked that just before binding, and
            # nothing queued goes through.
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            if self.forget_socket(sid, sock):
                try:
                    self.send_json({"op": "ws_close", "id": sid})
                except Exception:  # noqa: BLE001
                    pass
            log.info("WS %s -> closed before OctoPrint accepted it", path.split("?", 1)[0])
            return
        sock.client = self.clients.key_for(m)
        sock.name, sock.ip = (
            client_label(header_value(m.get("headers"), "user-agent") or "")[0],
            m.get("ip"),
        )
        self.clients.seen(sock.client, 1, persist=True)
        log.info("WS %s -> open", path.split("?", 1)[0])
        try:
            while True:
                try:
                    op, data = conn.recv_data()
                except websocket.WebSocketTimeoutException:
                    if sock.closed:
                        break
                    continue  # websocket-client keeps a partly read frame for the next call
                if op == websocket.ABNF.OPCODE_CLOSE:
                    # Only then with a code: OctoPrint's page connects again after every other
                    # end, but not after a normal one (1000).
                    if len(data or b"") >= 2:
                        closed["code"] = int.from_bytes(data[:2], "big")
                    break
                if op in (websocket.ABNF.OPCODE_TEXT, websocket.ABNF.OPCODE_BINARY):
                    self.send_frame(
                        KIND_TEXT if op == websocket.ABNF.OPCODE_TEXT else KIND_BINARY, sid, data
                    )
        except Exception:  # noqa: BLE001
            pass
        finally:
            if self.forget_socket(sid, sock):
                try:
                    self.send_json(closed)
                except Exception:  # noqa: BLE001
                    pass
            sock.close()
            self.clients.seen(sock.client, -1)
            log.info("WS %s -> closed after %.0fs", path.split("?", 1)[0], time.monotonic() - t0)


def octoprint_config(path):
    with open(os.path.expanduser(path)) as fh:
        return yaml.safe_load(fh) or {}


def camera_sections(cfg):
    """OctoPrint's camera settings: the classic webcam plugin's, then the
    legacy webcam section."""
    return ((cfg.get("plugins") or {}).get("classicwebcam") or {}, cfg.get("webcam") or {})


def camera_urls(cfg):
    urls = []
    for section in camera_sections(cfg):
        for key in ("stream", "snapshot"):
            if section.get(key):
                urls.append(section[key])
    return urls


def camera_pairs(cfg):
    """The (stream, snapshot) URLs of each camera that has both."""
    return [
        (sec["stream"], sec["snapshot"])
        for sec in camera_sections(cfg)
        if sec.get("stream") and sec.get("snapshot")
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--gateway-config",
        required=True,
        help="gateway.json the plugin writes: origin, printer, install, boardKey, credVersion",
    )
    ap.add_argument(
        "--run-dir",
        help="directory of the state files (default: the directory of --gateway-config)",
    )
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--config", default="~/.octoprint/config.yaml")
    ap.add_argument(
        "--max-fps",
        type=float,
        default=DEFAULT_FPS,
        help="camera stream frame cap while control.json names none, 0 = off",
    )
    ap.add_argument("--ping", choices=("protocol", "text"), default="text", help="keepalive kind")
    ap.add_argument(
        "--web-front",
        default="auto",
        help="http://host:port that serves relative camera URLs (/webcam/...); "
        "auto = 127.0.0.1:80 (OctoPi's haproxy) or OctoPrint's port, whichever serves the URL "
        "as a picture",
    )
    ap.add_argument(
        "--no-control",
        action="store_true",
        help="run without the plugin: always on (by default it waits for control.json to say on)",
    )
    ap.add_argument(
        "--parent-pid",
        type=int,
        help="stop when this process, the one that started the board, is gone",
    )
    ap.add_argument("--log-file", help="write the log there, at most twice 1 MB (default: stderr)")
    args = ap.parse_args()
    if args.web_front != "auto" and absolute_target(args.web_front) is None:
        ap.error("--web-front must be auto or an http(s)://host:port URL")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[LogFile(args.log_file)] if args.log_file else None,
    )
    try:
        identity = read_gateway_config(args.gateway_config)
    except GatewayConfigError as exc:
        log.error("%s", exc)
        return 2
    run_dir = os.path.abspath(
        args.run_dir or os.path.dirname(os.path.abspath(args.gateway_config))
    )
    if not os.path.isdir(run_dir):
        log.error("the run directory %s does not exist", run_dir)
        return 2
    if not args.no_control:
        # Before the lines of the start: Debug Logging says whether they are wanted.
        try:
            with open(os.path.join(run_dir, CONTROL_NAME)) as fh:
                log_everything(json.load(fh).get("debug") is True)
        except (OSError, ValueError, AttributeError):
            log_everything(False)
    try:
        cfg = octoprint_config(args.config)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        log.error("OctoPrint's config %s could not be read: %s", args.config, type(exc).__name__)
        return 2
    if not isinstance(cfg, dict):
        log.error("OctoPrint's config %s is not a mapping", args.config)
        return 2
    if (cfg.get("accessControl") or {}).get("autologinLocal"):
        log.error(
            "OctoPrint's autologinLocal is on; refusing to relay "
            "(remote clients would be logged in)"
        )
        return 2
    host = urllib.parse.urlsplit(identity.origin).netloc
    log.info(
        "printer %s at %s%s/ (install %s..., protocol %d)",
        identity.printer,
        identity.origin,
        prefix_of(identity),
        identity.install[:8],
        GATEWAY_PROTOCOL,
    )
    cameras = Cameras(camera_urls(cfg), identity.key, camera_pairs(cfg))
    log.info("cameras reachable through the gateway: %s", cameras.describe())
    if args.web_front == "auto":
        log.info(
            "relative camera URLs are fetched from 127.0.0.1:%d or 127.0.0.1:%d, whichever "
            "serves them as a picture (--web-front auto)",
            FRONT_PROBE_PORT,
            args.port,
        )
    else:
        log.info(
            "relative camera URLs are fetched from: %s://%s:%d (--web-front)",
            *absolute_target(args.web_front)[:3],
        )
    log.info("camera stream cap without the plugin's setting: %s", fps_text(args.max_fps))
    log.info("keepalive: %s ping every %ds", args.ping, PING_SECONDS)
    clients = ClientTracker(
        os.path.join(run_dir, CLIENTS_NAME),
        host,
        os.path.join(run_dir, NOTIFY_NAME),
        identity.printer,
        identity.origin,
    )
    b = Board(
        board_url(identity),
        identity.key,
        args.port,
        cameras,
        args.max_fps,
        args.ping,
        clients,
        None if args.no_control else os.path.join(run_dir, CONTROL_NAME),
        args.config,
        args.web_front,
        identity=identity,
        gateway_config_path=os.path.abspath(args.gateway_config),
    )
    b.parent_pid = args.parent_pid
    b.run_dir = run_dir
    b.open_door(run_dir)

    def terminate(signum, frame):
        # The plugin stops the board (shutdown, disable, Unlock): leave the
        # main loop; serve's cleanup closes the link.
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    b.check_web_fronts()
    try:
        return b.run_forever()
    except SystemExit as exc:
        b.stop(0)
        log.info("stopped")
        return exc.code
    except KeyboardInterrupt:
        b.stop(0)
        return 0


if __name__ == "__main__":
    sys.exit(main())

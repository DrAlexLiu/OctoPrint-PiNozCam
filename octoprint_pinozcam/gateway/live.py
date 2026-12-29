"""Direct camera video (WebRTC): the board's side of the signalling.

A viewer behind the gateway posts to /__pinozcam_live/v1/... over the same
HTTP tunnel as every other request. board.py ends that path here: nothing a
viewer sends is passed on as it is. The camera program (camera-streamer)
gets messages this module writes itself, because a raw tunnel to its /webrtc
would let one malformed message end it (0.4.2: a body that is not JSON, a
candidate it cannot parse, more than 10 KiB), let a viewer choose its STUN
and TURN servers and the length of the session, and give no way to end one.

The video itself goes from the camera program to the viewer. So the board
owns the permission, not the media: every session has a lease the viewer
renews, a longest life the camera program itself keeps (timeout_s), and an
end the board can cause at any time (CameraStreamer.close).

No address, SDP or session id is ever logged. Standard library only; loaded
by path next to board.py, never imports the plugin.
"""

import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import struct
import threading
import time

PATH = "/__pinozcam_live/v1"
MAX_BODY = 16 * 1024  # a request body on PATH; more is answered 413
CAMERA_BODY = 10 * 1024 - 1  # camera-streamer cuts a longer JSON body off and then dies of it
MAX_REPLY = 64 * 1024  # what is read of the camera program's answer
MAX_SESSIONS = 4  # per printer, and so per user; those being opened or closed included
# When all are in use, a session not renewed for longer makes room (a page the phone killed).
STALE_SECONDS = 20
CREATE_BURST, CREATE_PER_MINUTE = 6, 10
ANSWER_SECONDS = 15  # a session nobody answered is closed
LEASE_SECONDS = 45  # a session nobody renewed is closed
RENEW_SECONDS = 15  # what the viewer is told
# The camera program ends a session after this. The viewer opens the next one before it.
SESSION_SECONDS = 900
MAX_CANDIDATES = 6  # viewer addresses the camera program may send checks to, per session
MAX_POSTS = 12  # candidate posts per session
CAMERA_SECONDS = 5  # one call to the camera program (it gathers for at most 3 s)
CLOSE_SECONDS = 2  # one close call, and how long close_all waits
MIN_PORT = 1024
# Both sides ask it for their public address. It carries no video.
STUN = ("stun:stun.cloudflare.com:3478",)
# After it did not answer, offers are made without it for this long: each failure leaves a
# connection in camera-streamer 0.4.2 that only a later session ends.
STUN_AGAIN = 3600
# GET .../status of a camera program, and how long its answer holds
PROBE_SECONDS, PROBE_KEEP = 1.0, 60

_SDP_LINE = re.compile(r"[a-z]=[\x20-\x7e]{0,1000}\Z")
_CANDIDATE = re.compile(
    r"(?:a=)?candidate:([A-Za-z0-9+/]{1,32}) 1 (?:udp|UDP) ([0-9]{1,10}) ([0-9A-Fa-f:.]{2,45}) "
    r"([0-9]{1,5}) typ (host|srflx|prflx)(?: .*)?\Z"
)
# Ranges that Python calls global but that lead somewhere else than the
# address says (6to4, Teredo, NAT64: an IPv4 address inside).
_EMBEDDED = tuple(
    ipaddress.ip_network(n) for n in ("2002::/16", "2001::/32", "64:ff9b::/96", "::ffff:0:0/96")
)
_VPN = tuple(ipaddress.ip_network(n) for n in ("100.64.0.0/10", "fd7a:115c:a1e0::/48"))
# On another computer: docker's own range, and IPv6 of a private network. Handed out only when the
# board is in it, too.
_UNKNOWN = tuple(ipaddress.ip_network(n) for n in ("172.16.0.0/12", "fc00::/7"))


class Refused(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status, self.msg = status, msg


def on_link_networks(path="/proc/net/if_inet6"):
    """The global IPv6 networks of this board's own interfaces."""
    out = set()
    try:
        with open(path) as fh:
            for line in fh:
                parts = line.split()
                addr = ipaddress.IPv6Address(int(parts[0], 16))
                if addr.is_global:
                    out.add(
                        ipaddress.ip_network(
                            (addr, max(1, min(int(parts[2], 16), 64))), strict=False
                        )
                    )
    except (OSError, ValueError, IndexError):
        pass
    return tuple(out)


def interface_ipv4():
    """[(interface, address, netmask)] of this board."""
    out = []
    try:
        import fcntl

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for _, name in socket.if_nameindex():
                request = struct.pack("256s", name.encode()[:15])
                try:  # SIOCGIFADDR, SIOCGIFNETMASK
                    out.append(
                        (name,)
                        + tuple(
                            socket.inet_ntoa(fcntl.ioctl(sock.fileno(), what, request)[20:24])
                            for what in (0x8915, 0x891B)
                        )
                    )
                except OSError:
                    pass  # an interface without IPv4
    except (ImportError, OSError):
        pass
    return out


def home_addresses(net="/proc/net", interfaces="/sys/class/net", ipv4=interface_ipv4):
    """({address of this board: True on an interface with a default route},
    networks of those interfaces): what a viewer may be told. A docker
    bridge or a second network card has no default route; a WireGuard, tun
    or tap interface may have one and is still not the home network."""

    def rows(name):
        try:
            with open(os.path.join(net, name)) as fh:
                return [line.split() for line in fh]
        except OSError:
            return []

    def vpn(name):
        at = os.path.join(interfaces, name)
        try:
            with open(at + "/type") as fh:
                return fh.read().strip() == "65534" or os.path.exists(at + "/tun_flags")
        except OSError:
            return False

    home = {r[0] for r in rows("route") if len(r) > 7 and r[1] == r[7] == "00000000"}
    home |= {
        r[9] for r in rows("ipv6_route") if len(r) > 9 and r[0] == "0" * 32 and r[1] == "00"
    } - {"lo"}
    home = {name for name in home if not vpn(name)}
    if not home:
        return {}, ()
    addresses, networks = {}, set()
    found = [(name, address, mask) for name, address, mask in ipv4()]
    found += [
        (r[5], ipaddress.IPv6Address(int(r[0], 16)), int(r[2], 16))
        for r in rows("if_inet6")
        if len(r) > 5
    ]
    for name, address, prefix in found:
        address = ipaddress.ip_address(address)
        addresses[address] = name in home
        if name in home:
            networks.add(ipaddress.ip_network("%s/%s" % (address, prefix), strict=False))
    return addresses, tuple(networks)


def may_tell(ip, own):
    """Whether a viewer is told this address of the camera's offer. `own` is
    home_addresses()'s answer."""
    addresses, networks = own
    if ip.is_loopback or ip.is_link_local or any(ip in n for n in _VPN):
        return False
    if ip in addresses:
        return addresses[ip]
    # Found by STUN, or the camera is on another computer, whose interfaces
    # cannot be seen from here.
    return not any(ip in n for n in _UNKNOWN) or any(ip in n for n in networks)


def viewer_candidate(line, own=()):
    """The viewer's candidate as the camera program gets it, or None for one
    it must not get. Only UDP to a public address and an unprivileged port.
    A private, link-local or .local (mDNS) address, or one in the board's own
    networks, is never passed on: the camera program would look the name up
    or send packets into the LAN at a viewer's word. A phone on the same LAN
    connects all the same: it sends the first check to the board's address
    and the camera program answers where that came from (peer reflexive)."""
    m = _CANDIDATE.match(line.strip()) if isinstance(line, str) else None
    if m is None:
        return None
    foundation, priority, address, port, kind = m.groups()
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    if (
        not ip.is_global
        or ip.is_multicast
        or not MIN_PORT <= int(port) <= 65535
        or int(priority) > 0xFFFFFFFF
    ):
        return None
    if ip.version == 6 and any(ip in net for net in _EMBEDDED + tuple(own)):
        return None
    return "candidate:%s 1 UDP %s %s %s typ %s" % (foundation, priority, ip, port, kind)


def viewer_answer(sdp):
    """(the answer without addresses, its candidate lines). Raises Refused
    for anything that is not one browser's answer to one video."""
    if not isinstance(sdp, str) or len(sdp) > MAX_BODY:
        raise Refused(400, "bad answer")
    out, candidates, media, prints = [], [], [], set()
    for line in sdp.replace("\r\n", "\n").strip("\n").split("\n"):
        if not _SDP_LINE.match(line):
            raise Refused(400, "bad answer")
        if line.startswith("a=candidate:"):
            candidates.append(line[2:])
            continue
        if line.startswith(("a=end-of-candidates", "a=remote-candidates", "a=rtcp:")):
            continue
        if line.startswith("c="):
            line = "c=IN IP4 0.0.0.0"
        elif line.startswith("m="):
            parts = line.split(" ", 2)
            if len(parts) < 3 or parts[0] not in ("m=video", "m=application"):
                raise Refused(400, "bad answer")
            media.append(parts[0])
            line = " ".join((parts[0], "0" if parts[1] == "0" else "9", parts[2]))
        elif line.startswith("a=fingerprint:"):
            if not line.lower().startswith("a=fingerprint:sha-256 "):
                continue  # a peer may name its certificate with several hashes
            prints.add(line.lower())
        elif line.startswith("a=setup:") and line[8:] not in ("active", "passive"):
            raise Refused(400, "bad answer")
        out.append(line)
    if (
        not out
        or out[0] != "v=0"
        or media.count("m=video") != 1
        or media.count("m=application") > 1
        or len(prints) != 1
    ):
        raise Refused(400, "bad answer")
    return "\r\n".join(out) + "\r\n", candidates


def board_offer(sdp, own=({}, ())):
    """The camera program's offer with the addresses a viewer has a use for:
    of the network the board is at home in, and what STUN found. Not of
    docker, a VPN or another network card (may_tell), and not the private
    address behind a public one."""
    out = []
    for line in sdp.replace("\r\n", "\n").strip("\n").split("\n"):
        if line.startswith("a=candidate:"):
            try:
                if not may_tell(ipaddress.ip_address(line.split(" ")[4]), own):
                    continue
            except (IndexError, ValueError):
                continue
            line = re.sub(r" raddr \S+ rport \d+", " raddr 0.0.0.0 rport 0", line)
        elif line.startswith("c="):
            line = "c=IN IP4 0.0.0.0"
        out.append(line)
    return "\r\n".join(out) + "\r\n"


def signal_path(path):
    """camera-streamer's (/status, /webrtc) next to the camera path an
    OctoPrint setting names: "/webcam/?action=stream" (OctoPi's default),
    "/webcam/stream", "/webcam/snapshot", "/webcam/webrtc" and the same at
    the root. None for any other path: nothing else is ever asked."""
    base, _, query = path.partition("?")
    folder, name = base.rsplit("/", 1)
    if (name in ("stream", "snapshot", "webrtc", "stream.mjpg", "snapshot.jpg") and not query) or (
        name == "" and query in ("action=stream", "action=snapshot")
    ):
        return folder + "/status", folder + "/webrtc"
    return None


class Finder:
    """Whether a configured camera is served by a camera-streamer with WebRTC
    on: its own /status says so. OctoPi's default stream URL is the MJPEG
    one, so the URL in OctoPrint's settings does not tell."""

    def __init__(self, clock=time.monotonic):
        self.clock, self.lock, self.known = clock, threading.Lock(), {}

    def find(self, target):
        """(scheme, host, port, path) of the signalling address of the camera
        at `target` (the same shape), or None. Refused(503) while its web
        server is starting: that says nothing about the camera, and a None
        ends every attempt of the page that asked."""
        paths = signal_path(target[3])
        if paths is None:
            return None
        key = target[:3] + (paths[1],)
        with self.lock:
            held = self.known.get(key)
        if held is None or self.clock() - held[1] > PROBE_KEEP:
            held = (self.probe(target[:3], paths[0]), self.clock())
            if held[0] is None:
                raise Refused(503, "the camera is not running")
            with self.lock:
                self.known[key] = held
        return key if held[0] else None

    @staticmethod
    def probe(front, path):
        """True, False, or None when the camera's web server is away."""
        scheme, host, port = front
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = cls(host, port, timeout=PROBE_SECONDS)
        try:
            conn.request("GET", path)
            res = conn.getresponse()
            if res.status >= 500:  # OctoPi's haproxy without the camera program behind it
                return None
            data = json.loads(res.read(MAX_REPLY)) if res.status == 200 else {}
            return data["endpoints"]["webrtc"]["enabled"] is True
        except ConnectionError:
            return None
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            return False
        finally:
            conn.close()


class CameraStreamer:
    """camera-streamer's /webrtc (measured with 0.4.2)."""

    stun_failed = None  # when STUN last did not answer (all cameras of this board)

    def __init__(self, target, ice_servers=STUN):
        self.target, self.ice_servers = target, tuple(ice_servers)

    def call(self, message, timeout=CAMERA_SECONDS):
        body = json.dumps(message).encode()
        if len(body) > CAMERA_BODY:
            raise Refused(413, "too long for the camera")
        scheme, host, port, path = self.target
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = cls(host, port, timeout=timeout)
        try:
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
            res = conn.getresponse()
            return res.status, res.read(MAX_REPLY + 1)
        finally:
            conn.close()

    def open(self):
        """(the camera program's own session id, its offer)."""
        # keepAlive false: with it, camera-streamer 0.4.2 aborts when a viewer
        # stops answering and then freezes (a phone that sleeps); the lease
        # does its job here.
        base = {"type": "request", "keepAlive": False, "timeout_s": SESSION_SECONDS}
        failed = CameraStreamer.stun_failed
        status = asked = None
        if self.ice_servers and (failed is None or time.monotonic() - failed > STUN_AGAIN):
            status, body = self.call(
                dict(base, iceServers=[{"urls": u} for u in self.ice_servers])
            )
            asked = status  # 500 "Not complete": STUN did not answer within its 3 s
        if status != 200:
            # Without STUN one offer in three takes 3 s in 0.4.2 (it misses its
            # own signal that all addresses are there), with it none did.
            status, body = self.call(base)
            if status == 200 and asked is not None:
                CameraStreamer.stun_failed = time.monotonic()
        if status != 200 or len(body) > MAX_REPLY:
            raise Refused(502, "the camera gave no offer")
        try:
            reply = json.loads(body)
            sid, sdp = reply["id"], reply["sdp"]
            if reply["type"] != "offer" or not isinstance(sid, str) or not isinstance(sdp, str):
                raise ValueError
        except (ValueError, KeyError, TypeError) as exc:
            raise Refused(502, "the camera gave no offer") from exc
        return sid, sdp

    def answer(self, sid, sdp):
        if self.call({"type": "answer", "id": sid, "sdp": sdp})[0] != 200:
            raise Refused(502, "the camera refused the answer")

    def candidates(self, sid, mid, lines):
        self.call(
            {
                "type": "remote_candidate",
                "id": sid,
                "candidates": [{"candidate": c, "sdpMid": mid} for c in lines],
            }
        )

    def close(self, sid):
        """True when the camera program no longer has the session. It has no
        message to end one; an answer it cannot use makes it drop the client
        and close its connection at once (webrtc.cc http_webrtc_answer). The
        second time it must not know the id any more."""
        message = {"type": "answer", "id": sid, "sdp": "v=0"}
        if self.call(message, CLOSE_SECONDS)[0] == 404:
            return True
        return self.call(message, CLOSE_SECONDS)[0] == 404


class Session:
    def __init__(self, sid, user, camera, source, now):
        self.id, self.user, self.camera, self.source = sid, user, camera, source
        self.answered = False
        self.sent = self.posts = 0
        self.mid = "0"
        self.born = self.renewed = now
        self.until = now + ANSWER_SECONDS


class LiveSessions:
    """The direct video sessions of this board.

    source(token) -> the CameraStreamer (or another media source with open,
    answer, candidates, close) of a configured camera, or None.
    state: a file with the camera program's ids of the open sessions, so a
    board that was killed can end them when it starts again."""

    def __init__(
        self,
        source,
        state=None,
        log=None,
        clock=time.monotonic,
        own=on_link_networks,
        home=home_addresses,
    ):
        self.source, self.state, self.log, self.clock, self.own, self.home = (
            source,
            state,
            log,
            clock,
            own,
            home,
        )
        self.lock = threading.Lock()
        self.opening = threading.Lock()  # one offer at a time: it can take 3 s
        self.sessions = {}
        self.pending = 0  # places taken for sessions the camera has not opened yet (create)
        self.closing = []  # [source, camera id, when to give up]
        # Raised by close_all: an offer that comes back later is closed.
        self.epoch = 0
        self.tokens, self.refilled = float(CREATE_BURST), clock()
        self.stats = {"opened": 0, "refused": 0, "closed": 0}

    # -- requests ----------------------------------------------------------

    def handle(self, method, path, body, user):
        """(status, JSON object or None) of one request of `user`."""
        rest = path.split("?", 1)[0][len(PATH) :].strip("/").split("/")
        try:
            if rest == [""]:
                if method != "GET":
                    raise Refused(405, "GET only")
                return 200, {
                    "v": 1,
                    "lease": LEASE_SECONDS,
                    "renew": RENEW_SECONDS,
                    "life": SESSION_SECONDS,
                }
            if method != "POST":
                raise Refused(405, "POST only")
            try:
                data = json.loads(body or b"{}")
            except (ValueError, RecursionError):
                data = None
            if not isinstance(data, dict):
                raise Refused(400, "bad JSON")
            if rest == ["sessions"]:
                return self.create(user, data)
            if (
                len(rest) == 3
                and rest[0] == "sessions"
                and rest[2] in ("answer", "candidates", "renew", "close")
            ):
                with self.lock:
                    s = self.sessions.get(rest[1])
                    if s is None or s.user != user or self.clock() >= s.until:
                        raise Refused(404, "no such session")
                return getattr(self, "do_" + rest[2])(s, data)
            raise Refused(404, "not found")
        except Refused as exc:
            self.stats["refused"] += 1
            return exc.status, {"error": exc.msg}
        except (OSError, http.client.HTTPException) as exc:
            return 502, {"error": "the camera did not answer: " + type(exc).__name__}

    def full(self):
        """Under self.lock."""
        return len(self.sessions) + self.pending + len(self.closing) >= MAX_SESSIONS

    def create(self, user, data):
        source = self.source(data.get("camera")) if isinstance(data.get("camera"), str) else None
        if source is None:
            raise Refused(404, "this camera has no direct video")
        with self.lock:
            now = self.clock()
            self.tokens = min(
                float(CREATE_BURST), self.tokens + (now - self.refilled) * CREATE_PER_MINUTE / 60.0
            )
            self.refilled = now
            if self.tokens < 1:
                raise Refused(429, "too many attempts")
            old = min(self.sessions.values(), key=lambda s: s.renewed, default=None)
            full = self.full()
        if full and old is not None and now - old.renewed > STALE_SECONDS:
            self.end(old, "not renewed, and the place is needed")
        with self.lock:
            if self.tokens < 1:  # another request took it since
                raise Refused(429, "too many attempts")
            if self.full():
                raise Refused(429, "too many viewers")
            self.tokens -= 1
            # The place is taken before the wait for the camera, or pages that press play
            # together would all find it free.
            self.pending += 1
            epoch = self.epoch
        try:
            if not self.opening.acquire(timeout=CAMERA_SECONDS):
                raise Refused(503, "busy")
            try:
                if epoch != self.epoch:
                    raise Refused(503, "switched off")
                camera, sdp = source.open()
            finally:
                self.opening.release()
            s = Session(secrets.token_urlsafe(24), user, camera, source, self.clock())
        except BaseException:
            with self.lock:
                self.pending -= 1
            raise
        with self.lock:
            self.pending -= 1  # from here on the session holds the place, open or closing
            stale = epoch != self.epoch
            if stale:
                self.closing.append([source, camera, self.clock() + SESSION_SECONDS])
            else:
                self.sessions[s.id] = s
                self.stats["opened"] += 1
            self.save()
        if stale:
            self.sweep()
            raise Refused(503, "switched off")
        return 201, {
            "id": s.id,
            "type": "offer",
            "sdp": board_offer(sdp, self.home()),
            "lease": LEASE_SECONDS,
            "renew": RENEW_SECONDS,
            "life": SESSION_SECONDS,
            "iceServers": [{"urls": u} for u in getattr(source, "ice_servers", ())],
        }

    def do_answer(self, s, data):
        sdp, lines = viewer_answer(data.get("sdp"))
        with self.lock:
            if s.answered:
                raise Refused(409, "already answered")  # a second answer would end the session
            s.answered = True
            s.renewed = self.clock()
            s.until = s.renewed + LEASE_SECONDS
        mid = re.search(r"^a=mid:([A-Za-z0-9_-]{1,32})\r?$", sdp, re.M)
        s.mid = mid.group(1) if mid else "0"
        try:
            s.source.answer(s.camera, sdp)
        except Exception:
            self.end(s, "answer refused")
            raise
        self.pass_on(s, lines)
        return 200, {}

    def do_candidates(self, s, data):
        lines = data.get("candidates")
        if not isinstance(lines, list) or len(lines) > 32:
            raise Refused(400, "bad candidates")
        with self.lock:
            if not s.answered:
                raise Refused(409, "answer first")
            s.posts += 1
            if s.posts > MAX_POSTS:
                raise Refused(429, "too many candidates")
        self.pass_on(s, [c.get("candidate") if isinstance(c, dict) else c for c in lines])
        return 200, {}

    def pass_on(self, s, lines):
        own = self.own()
        good = []
        for line in lines:
            c = viewer_candidate(line, own)
            if c is not None and c not in good:
                good.append(c)
        with self.lock:
            good = good[: max(0, MAX_CANDIDATES - s.sent)]
            s.sent += len(good)
        if good:
            s.source.candidates(s.camera, s.mid, good)

    def do_renew(self, s, data):
        with self.lock:
            if self.sessions.get(s.id) is not s:
                raise Refused(404, "no such session")
            if s.answered:
                s.renewed = self.clock()
                s.until = min(s.renewed + LEASE_SECONDS, s.born + SESSION_SECONDS)
            return 200, {"left": int(s.born + SESSION_SECONDS - self.clock())}

    def do_close(self, s, data):
        self.end(s, "the viewer left")
        return 200, {}

    # -- the end of a session ----------------------------------------------

    def end(self, s, why):
        with self.lock:
            if self.sessions.pop(s.id, None) is None:
                return
            self.closing.append([s.source, s.camera, s.born + SESSION_SECONDS])
        self.say("direct video ended: %s", why)
        self.sweep()

    def end_user(self, session_id, why):
        """End the session a request named, whoever it says it is: its id is
        a secret of its viewer, who has just lost the right to watch."""
        with self.lock:
            s = self.sessions.get(session_id)
        if s is not None:
            self.end(s, why)

    def close_all(self, why):
        """Remote access off, other credentials, another identity, the board
        stopping. Returns within about CLOSE_SECONDS."""
        with self.lock:
            self.epoch += 1
            gone, self.sessions = list(self.sessions.values()), {}
            self.closing += [[s.source, s.camera, s.born + SESSION_SECONDS] for s in gone]
        if gone:
            self.say("direct video ended (%d): %s", len(gone), why)
        self.sweep()

    def sweep(self):
        """End what ran out and close what is waiting for it; every second."""
        with self.lock:
            now = self.clock()
            for s in [s for s in self.sessions.values() if now >= s.until]:
                del self.sessions[s.id]
                self.closing.append([s.source, s.camera, s.born + SESSION_SECONDS])
                self.say("direct video ended: %s", "not renewed" if s.answered else "not answered")
            todo = list(self.closing)
        workers = [
            threading.Thread(target=self.close_one, args=(entry,), daemon=True) for entry in todo
        ]
        for w in workers:
            w.start()
        end = time.monotonic() + CLOSE_SECONDS
        for w in workers:
            w.join(max(0.0, end - time.monotonic()))
        if todo:
            with self.lock:
                self.save()

    def close_one(self, entry):
        try:
            done = entry[0].close(entry[1])
        except (OSError, http.client.HTTPException, Refused):
            done = False  # the camera program is busy or gone: again in a second
        with self.lock:
            if entry in self.closing and (done or self.clock() >= entry[2]):
                self.closing.remove(entry)
                self.stats["closed"] += 1
                if not done:
                    self.say(
                        "a direct video session could not be closed; "
                        "the camera's own limit has passed"
                    )

    # -- a board that was killed -------------------------------------------

    def save(self):
        if not self.state:
            return
        rows = [
            [list(src.target), cam]
            for src, cam in [(s.source, s.camera) for s in self.sessions.values()]
            + [(c[0], c[1]) for c in self.closing]
            if getattr(src, "target", None)
        ]
        tmp = self.state + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump({"v": 1, "sessions": rows}, fh)
            os.replace(tmp, self.state)
        except OSError:
            pass

    def recover(self):
        """End the sessions an earlier process of this board left open."""
        try:
            with open(self.state or "") as fh:
                rows = json.load(fh)["sessions"]
            entries = [
                [CameraStreamer(tuple(t)), str(cam), self.clock() + SESSION_SECONDS]
                for t, cam in rows[:16]
            ]
        except (OSError, ValueError, KeyError, TypeError):
            return
        with self.lock:
            self.closing += entries
        self.sweep()

    def say(self, *args):
        if self.log is not None:
            self.log.info(*args)

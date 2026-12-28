// Native WebRTC playback for the PiNozCam tab's live view.
//
// When OctoPrint's webcam stream URL is webrtc:// or webrtcs:// (camera-
// streamer), or the page came through the gateway and a camera-streamer is
// behind its MJPEG alias, the tab plays it as real-time video with an
// RTCPeerConnection instead of showing one camera snapshot a second. The
// pure helpers (URL rewrite, fallback decision, backoff, layout, mask runs)
// are exported, and WebrtcPlayer takes its fetch, RTCPeerConnection and
// timers from an environment object, so that both also run without a browser. Viewing only: detection keeps reading snapshots.
(function (root, factory) {
    var api = factory();
    if (typeof module === "object" && module.exports) {
        module.exports = api;
    } else {
        root.PiNozCamLive = api;
    }
}(typeof window !== "undefined" ? window : this, function () {
    "use strict";

    // Signaling + ICE + the first decoded frame must fit in this. The
    // snapshot view stays on screen meanwhile, so a slow start costs
    // nothing visible. On the test CM4 (camera-streamer 0.4.2, 720p) the
    // first frame came after 0.5-1.0 s, and after 3.6-3.7 s on one
    // reconnect in three.
    var CONNECT_TIMEOUT_MS = 8000;
    // OctoPrint's offer/answer path waits for ICE gathering before it
    // posts the offer; an unreachable STUN server can hold that for
    // seconds. Host candidates are ready at once, so post after this.
    var GATHER_MAX_MS = 2000;
    // Retries after a failure: 2 s, doubling, at most 60 s.
    var RETRY_MIN_MS = 2000, RETRY_MAX_MS = 60000;
    // A session that played this long resets the backoff when it ends.
    var STABLE_MS = 30000;
    // A playing video whose clock does not move for this long is reopened.
    var STALL_MS = 10000;
    // ICE "disconnected" often recovers by itself; "failed" never does.
    var DISCONNECT_GRACE_MS = 5000;
    var WATCH_MS = 1000;
    // Direct video through the gateway page: MJPEG can take over at once,
    // so a frozen picture is given up much sooner than on the LAN.
    var DIRECT_STALL_MS = 2500;
    var DIRECT_WATCH_MS = 250;
    // While the browser refuses play() (iOS Low Power Mode), the open
    // connection waits this long for a tap.
    var TAP_WAIT_MS = 60000;
    // Local candidates are posted together, this long after the first.
    var CANDIDATE_BATCH_MS = 100;
    // A session that is about to reach its life is replaced this early.
    var RENEW_AHEAD_S = 20;

    function noop() {}

    function stripBrackets(host) {
        var h = String(host || "").toLowerCase();
        if (h.charAt(0) === "[" && h.charAt(h.length - 1) === "]") {
            h = h.slice(1, -1);
        }
        return h;
    }

    // webrtc://host/path -> http://host/path, webrtcs:// -> https://, the
    // rewrite OctoPrint's own player (helpers.js negotiateWebRTC) does.
    // The scheme test matches OctoPrint's validateWebcamUrl: exactly
    // "webrtc:" or "webrtcs:", case-insensitive. null for anything else,
    // and for a URL with credentials, which fetch() refuses to send.
    function parseWebrtcUrl(url) {
        if (typeof url !== "string") return null;
        var trimmed = url.trim(), lower = trimmed.toLowerCase(), secure;
        if (lower.indexOf("webrtcs:") === 0) {
            secure = true;
        } else if (lower.indexOf("webrtc:") === 0) {
            secure = false;
        } else {
            return null;
        }
        var parsed;
        try {
            parsed = new URL("http" + trimmed.slice("webrtc".length));
        } catch (e) {
            return null;
        }
        if (!parsed.hostname || parsed.username || parsed.password) return null;
        return {signalUrl: parsed.href, secure: secure,
                hostname: stripBrackets(parsed.hostname)};
    }

    // The gateway hands out a camera as <page>/__pinozcam_webcam/<token>
    // (MJPEG). The board's signaling for its direct video is
    // <page>/__pinozcam_live/v1 (gateway/live.py), which knows the camera
    // by the same token. null for any other address, so a page on the LAN
    // and a camera of its own never ask for it.
    var ALIAS_RE = /^(\/(?:[^\/?#]+\/)*)__pinozcam_webcam\/([0-9a-f]{32})$/;
    function directTarget(url, loc) {
        var parsed;
        try {
            parsed = new URL(url, loc.href);
        } catch (e) {
            return null;
        }
        if (parsed.origin !== new URL(loc.href).origin) return null;
        var m = ALIAS_RE.exec(parsed.pathname);
        if (!m) return null;
        return {signalUrl: parsed.origin + m[1] + "__pinozcam_live/v1", camera: m[2],
                secure: parsed.protocol === "https:", hostname: stripBrackets(parsed.hostname),
                gateway: true};
    }

    // The same feature test as OctoPrint's isWebRTCAvailable().
    function isWebrtcAvailable(RTC) {
        if (typeof RTC !== "function" || !RTC.prototype) return false;
        var p = RTC.prototype;
        return ["addEventListener", "removeEventListener", "addTransceiver",
                "createOffer", "createAnswer", "setLocalDescription",
                "setRemoteDescription", "close"].every(function (name) {
            return typeof p[name] === "function";
        });
    }

    function isLoopbackHost(host) {
        var h = stripBrackets(host);
        return h === "localhost" || /\.localhost$/.test(h)
            || /^127\.\d+\.\d+\.\d+$/.test(h) || h === "::1";
    }

    // A name or address that only resolves or routes inside a home network.
    function isPrivateHost(host) {
        var h = stripBrackets(host);
        if (!h) return false;
        if (isLoopbackHost(h)) return true;
        var m = /^(\d+)\.(\d+)\.(\d+)\.(\d+)$/.exec(h);
        if (m) {
            var a = +m[1], b = +m[2];
            return a === 10 || (a === 172 && b >= 16 && b <= 31)
                || (a === 192 && b === 168) || (a === 169 && b === 254)
                // carrier-grade NAT, also Tailscale's range
                || (a === 100 && b >= 64 && b <= 127);
        }
        if (h.indexOf(":") >= 0) return /^f[cd]/.test(h) || /^fe[89ab]/.test(h);
        // A single label ("octopi") is a LAN name.
        if (h.indexOf(".") < 0) return true;
        // Tailscale MagicDNS names resolve only inside the tailnet.
        return /\.(local|lan|home|internal|home\.arpa|ts\.net)$/.test(h);
    }

    // A page host that says the browser is outside the camera's network:
    // a public name or a public IPv4 address (a reverse proxy, a port
    // forward). A global IPv6 address does not say so: with no NAT it is
    // how a browser on the same LAN often reaches the Pi, and if the
    // camera is not reachable after all the connect timeout falls back.
    function isRemotePage(host) {
        var h = stripBrackets(host);
        if (!h || isPrivateHost(h)) return false;
        return h.indexOf(":") < 0;
    }

    // Whether this page should try WebRTC for `stream` (the /check
    // "stream" object), and why not. Every "no" leaves the snapshot view.
    //   not-webrtc     not a WebRTC stream (MJPEG, HLS, none)
    //   bad-url        webrtc: but not a URL fetch() can post to
    //   no-webrtc      this browser has no usable RTCPeerConnection
    //   mixed-content  an https page may not call an http camera
    //   remote-origin  the camera is on a home network and this page is
    //                  on a public name or IPv4 address (a public proxy,
    //                  a port forward; isRemotePage)
    function webrtcDecision(o) {
        var s = o && o.stream;
        var direct = s && s.url && o.location && o.location.href
            && directTarget(s.url, o.location);
        if (direct) {
            return isWebrtcAvailable(o.rtc) ? {ok: true, reason: "", target: direct}
                : {ok: false, reason: "no-webrtc"};
        }
        if (!s || s.kind !== "webrtc") return {ok: false, reason: "not-webrtc"};
        var target = parseWebrtcUrl(s.url);
        if (!target) return {ok: false, reason: "bad-url"};
        if (!isWebrtcAvailable(o.rtc)) return {ok: false, reason: "no-webrtc"};
        var loc = o.location || {};
        var page = stripBrackets(loc.hostname);
        if (loc.protocol === "https:" && !target.secure
                && !isLoopbackHost(target.hostname)) {
            return {ok: false, reason: "mixed-content"};
        }
        if (page !== target.hostname && isPrivateHost(target.hostname)
                && isRemotePage(page)) {
            return {ok: false, reason: "remote-origin"};
        }
        return {ok: true, reason: "", target: target};
    }

    // A failure that every later attempt of this page would repeat: not
    // allowed, no such camera or board without direct video, no H.264 here.
    function isFinal(info) {
        return [403, 404, 415, 501].indexOf(info.status) >= 0;
    }

    function Backoff(min, max) {
        this.min = min || RETRY_MIN_MS;
        this.max = max || RETRY_MAX_MS;
        this.delay = this.min;
    }
    // The wait before the next attempt; the one after doubles, capped.
    Backoff.prototype.next = function () {
        var wait = this.delay;
        this.delay = Math.min(this.delay * 2, this.max);
        return wait;
    };
    Backoff.prototype.reset = function () { this.delay = this.min; };

    // Where the video, its box and the mask go. The box gets the picture's
    // displayed size (rotated if rotate90), at most availWidth wide and,
    // when given, maxHeight high, never upscaled: the same size the
    // snapshot <img> takes. The <video> element keeps the camera's own
    // orientation (swapped sides when rotated), is centred in the box and
    // turned by CSS. Flips first, then the quarter turn counter-clockwise:
    // the order the server applies them to snapshots (image.py
    // transform_image) and OctoPrint's webcam CSS uses. `content` is the
    // rectangle the picture fills inside the box after object-fit:
    // contain; the mask is drawn there, in displayed coordinates, which
    // is the system the Undetect Zone is stored in.
    function videoLayout(o) {
        var known = o.videoWidth > 0 && o.videoHeight > 0;
        var vw = known ? o.videoWidth : 16, vh = known ? o.videoHeight : 9;
        var rot = !!o.rotate90;
        var natW = rot ? vh : vw, natH = rot ? vw : vh;
        var avail = Math.max(0, Math.floor(o.availWidth || 0));
        var boxW = known ? Math.min(avail, natW) : avail;
        var boxH = Math.round(boxW * natH / natW);
        if (o.maxHeight > 0 && boxH > o.maxHeight) {
            boxH = Math.floor(o.maxHeight);
            if (natW / natH * boxH < boxW) boxW = Math.round(natW / natH * boxH);
        }
        var elW = rot ? boxH : boxW, elH = rot ? boxW : boxH;
        var scale = Math.min(elW / vw, elH / vh);
        var cw = vw * scale, ch = vh * scale;
        var dispW = rot ? ch : cw, dispH = rot ? cw : ch;
        var t = [];
        if (rot) t.push("rotate(-90deg)");
        if (o.flipH) t.push("scaleX(-1)");
        if (o.flipV) t.push("scaleY(-1)");
        return {
            boxWidth: boxW, boxHeight: boxH,
            videoWidth: elW, videoHeight: elH,
            videoLeft: (boxW - elW) / 2, videoTop: (boxH - elH) / 2,
            transform: t.join(" "),
            content: {x: (boxW - dispW) / 2, y: (boxH - dispH) / 2,
                      width: dispW, height: dispH}
        };
    }

    // The mask as filled rectangles [x, y, w, h] over `rect`, multiplied by
    // `scale` (the canvas's device pixel ratio). `cells` is the row-major
    // "0"/"1" grid string of /live_mask. One rectangle per run of masked
    // cells in a row, as the server paints them (mask.py
    // apply_mask_to_image), with its edges: floor(size * index / n), so
    // at 1:1 the rectangles are the server's pixel for pixel, and
    // neighbouring cells share an edge and leave no seam.
    function maskRuns(cells, rect, scale) {
        var out = [];
        if (typeof cells !== "string" || cells.indexOf("1") < 0 || !rect) return out;
        var n = Math.round(Math.sqrt(cells.length));
        if (!n || n * n !== cells.length) return out;
        var k = scale > 0 ? scale : 1;
        var x0 = rect.x * k, y0 = rect.y * k, w = rect.width * k, h = rect.height * k;
        for (var r = 0; r < n; r++) {
            var y1 = Math.floor(y0 + h * r / n), y2 = Math.floor(y0 + h * (r + 1) / n);
            var c = 0;
            while (c < n) {
                if (cells.charAt(r * n + c) !== "1") { c++; continue; }
                var e = c;
                while (e < n && cells.charAt(r * n + e) === "1") e++;
                var x1 = Math.floor(x0 + w * c / n), x2 = Math.floor(x0 + w * e / n);
                if (x2 > x1 && y2 > y1) out.push([x1, y1, x2 - x1, y2 - y1]);
                c = e;
            }
        }
        return out;
    }

    // Which way the video takes, from getStats(): "lan", "ipv6", "ipv4",
    // "relay", or "direct" when the browser hides the other end's address.
    // The chosen pair is transport.selectedCandidatePairId (Chrome,
    // Safari) or the pair's own "selected" (Firefox). Safari gives no
    // address (LibWebRTCStatsCollector.cpp empties it): the camera's offer
    // does, for the candidate with the same priority.
    function describePath(report, offerSdp) {
        var all = {}, pair = null, video = null;
        report.forEach(function (x) { all[x.id] = x; });
        Object.keys(all).forEach(function (id) {
            var x = all[id];
            if (x.type === "transport" && x.selectedCandidatePairId) {
                pair = all[x.selectedCandidatePairId] || pair;
            }
            if (x.type === "inbound-rtp" && (x.kind || x.mediaType) === "video") video = x;
        });
        if (!pair) {
            Object.keys(all).forEach(function (id) {
                var x = all[id];
                if (x.type !== "candidate-pair" || x.state !== "succeeded") return;
                if (x.selected || (x.nominated && !(pair && pair.selected))) pair = x;
            });
        }
        if (!pair) return null;
        var local = all[pair.localCandidateId] || {}, remote = all[pair.remoteCandidateId] || {};
        var addr = remote.address || remote.ip || "", kind;
        if (!addr && remote.priority) {
            String(offerSdp || "").replace(/^a=candidate:\S+ \d+ \S+ (\d+) (\S+) /gm, function (all0, prio, ip) {
                if (+prio === remote.priority) addr = ip;
            });
        }
        if (local.candidateType === "relay" || remote.candidateType === "relay") kind = "relay";
        else if (!addr) kind = "direct";
        else if (isPrivateHost(addr)) kind = "lan";
        else kind = addr.indexOf(":") >= 0 ? "ipv6" : "ipv4";
        return {kind: kind, local: local.candidateType || "", remote: remote.candidateType || "",
                rttMs: pair.currentRoundTripTime >= 0 ? Math.round(pair.currentRoundTripTime * 1000) : null,
                bytes: video ? video.bytesReceived || 0 : 0,
                frames: video ? video.framesDecoded || 0 : 0,
                lost: video ? video.packetsLost || 0 : 0};
    }

    function browserEnv() {
        var g = typeof window !== "undefined" ? window : {};
        return {
            RTCPeerConnection: g.RTCPeerConnection,
            fetch: g.fetch ? g.fetch.bind(g) : null,
            AbortController: g.AbortController,
            setTimeout: g.setTimeout.bind(g),
            clearTimeout: g.clearTimeout.bind(g),
            setInterval: g.setInterval.bind(g),
            clearInterval: g.clearInterval.bind(g),
            now: function () { return Date.now(); },
            document: g.document
        };
    }

    // One peer connection at a time into one <video>. start() replaces
    // whatever ran before; every callback of an older attempt sees a newer
    // generation and does nothing. onstate(state, detail) reports
    // "playing" (first frame decoded) and "failed" (detail says why);
    // stop() reports nothing.
    //
    // Signaling: camera-streamer's own protocol first -- {type: "request"}
    // answered with the server's offer, our answer and our ICE candidates
    // posted back (camera-streamer 0.4.2 refuses a browser offer: its
    // answer comes back with the video line rejected, port 0). A server
    // that does not answer "request" with an offer gets OctoPrint's
    // protocol: the browser's offer, posted once ICE gathering is done
    // (or GATHER_MAX_MS passed), answered with the server's answer.
    function WebrtcPlayer(video, env) {
        var self = this;
        this.video = video;
        this.env = env;
        this.gen = 0;
        this.pc = null;
        this.ctl = null;
        this.state = "idle";
        this.playingSince = null;
        this.session = null;      // the board's address of this attempt's session
        this.attached = false;    // this attempt's video track is in the element
        this.onstate = null;
        this.onpath = null;       // describePath() after the first frame, then every 5 s
        this.stallMs = STALL_MS;
        this._timers = [];
        this._intervals = [];
        if (video && video.addEventListener) {
            ["loadeddata", "playing", "resize", "timeupdate"].forEach(function (name) {
                video.addEventListener(name, function () { self._checkFrame(self.gen); });
            });
        }
    }

    WebrtcPlayer.prototype._later = function (fn, ms) {
        var id = this.env.setTimeout(fn, ms);
        this._timers.push(id);
        return id;
    };

    WebrtcPlayer.prototype._clearTimers = function () {
        var env = this.env;
        this._timers.forEach(function (id) { env.clearTimeout(id); });
        this._intervals.forEach(function (id) { env.clearInterval(id); });
        this._timers = [];
        this._intervals = [];
    };

    WebrtcPlayer.prototype._teardown = function () {
        this._clearTimers();
        this._closeSession();
        if (this.ctl) {
            try { this.ctl.abort(); } catch (e) { /* already done */ }
            this.ctl = null;
        }
        if (this.pc) {
            try { this.pc.close(); } catch (e) { /* already closed */ }
            this.pc = null;
        }
        if (this.video) {
            try { this.video.srcObject = null; } catch (e) { /* not a media element */ }
        }
        this.playingSince = null;
        this.attached = false;
    };

    WebrtcPlayer.prototype.stop = function () {
        this.gen++;
        this._teardown();
        this.state = "idle";
    };

    WebrtcPlayer.prototype._emit = function (state, detail) {
        if (typeof this.onstate === "function") this.onstate(state, detail);
    };

    WebrtcPlayer.prototype._fail = function (gen, why, status) {
        if (gen !== this.gen || this.state === "failed" || this.state === "idle") return;
        var played = this.playingSince === null ? 0 : this.env.now() - this.playingSince;
        var still = this.playingSince === null || !this.direct ? "" : this.still(this.env.document);
        this.gen++;
        this._teardown();
        this.state = "failed";
        this._emit("failed", {why: why, playedMs: played, still: still, status: status || 0});
    };

    // iOS in Low Power Mode refuses play() without a tap, muted or not
    // (WebKit RequireUserGestureForVideoDueToLowPowerMode). The connection
    // stays open for TAP_WAIT_MS; tap(), called from a click handler,
    // starts the picture and lifts the rule for this <video> element.
    WebrtcPlayer.prototype._play = function (gen) {
        var self = this, video = this.video;
        var playing = video.play && video.play();
        if (!playing || !playing.catch) return;
        playing.catch(function (err) {
            if (gen !== self.gen || self.state !== "connecting"
                    || !err || err.name !== "NotAllowedError") return;
            self.state = "blocked";
            self._later(function () {
                if (self.state === "blocked") self._fail(gen, "waiting for a tap");
            }, TAP_WAIT_MS);
            self._emit("blocked", {});
        });
    };

    WebrtcPlayer.prototype.tap = function () {
        if (this.state !== "blocked") return false;
        this.state = "connecting";
        this._play(this.gen);
        return true;
    };

    // The picture on screen now as a JPEG data: URL ("" if none), so the
    // view that takes over is not blank until its first frame.
    WebrtcPlayer.prototype.still = function (doc) {
        var v = this.video;
        if (!v || !(v.videoWidth > 0) || !doc) return "";
        try {
            var c = doc.createElement("canvas");
            c.width = v.videoWidth;
            c.height = v.videoHeight;
            c.getContext("2d").drawImage(v, 0, 0);
            return c.toDataURL("image/jpeg", 0.7);
        } catch (e) {
            return "";
        }
    };

    WebrtcPlayer.prototype._readPath = function (gen) {
        var self = this, pc = this.pc;
        if (!this.onpath || !pc || !pc.getStats) return;
        pc.getStats().then(function (report) {
            var offer = pc.remoteDescription && pc.remoteDescription.sdp;
            var path = gen === self.gen ? describePath(report, offer) : null;
            if (path) self.onpath(path);
        }).catch(noop);
    };

    WebrtcPlayer.prototype._checkFrame = function (gen) {
        if (gen !== this.gen || this.state !== "connecting" || !this.attached) return;
        var v = this.video;
        if (!v || !(v.videoWidth > 0) || !(v.readyState >= 2)) return;
        // Safari has the first frame of a refused play() too, standing still.
        if (v.paused) return;
        this.state = "playing";
        this.playingSince = this.env.now();
        this._emit("playing", {width: v.videoWidth, height: v.videoHeight});
        this._readPath(gen);
    };

    // Runs every WATCH_MS for the whole attempt: catches a first frame
    // whose events were missed, and a playing video that stopped.
    WebrtcPlayer.prototype._watch = function (gen) {
        var self = this, last = null, lastMove = this.env.now(), ticks = 0;
        var every = this.direct ? DIRECT_WATCH_MS : WATCH_MS, pathTicks = 5000 / every;
        // Counts pictures where the browser can (Safari 15.4, Chrome 83,
        // Firefox 132): the media clock runs on for a while without any.
        var video = this.video, shown = 0;
        var counts = this.direct && video && typeof video.requestVideoFrameCallback === "function";
        if (counts) {
            video.requestVideoFrameCallback(function next() {
                if (gen !== self.gen) return;
                shown++;
                video.requestVideoFrameCallback(next);
            });
        }
        var id = this.env.setInterval(function () {
            if (gen !== self.gen) return;
            self._checkFrame(gen);
            if (self.state !== "playing") return;
            var t = counts ? shown : self.video ? self.video.currentTime : 0;
            var now = self.env.now();
            if (++ticks % pathTicks === 0) self._readPath(gen);
            if (t !== last) {
                last = t;
                lastMove = now;
            } else if (now - lastMove >= self.stallMs) {
                self._fail(gen, "stalled: no new frame for " + self.stallMs / 1000 + " s");
            }
        }, every);
        this._intervals.push(id);
    };

    WebrtcPlayer.prototype._post = function (url, body) {
        var opts = {method: "POST", headers: {"Content-Type": "application/json"},
                    body: JSON.stringify(body), cache: "no-store"};
        if (this.ctl) opts.signal = this.ctl.signal;
        return this.env.fetch(url, opts).then(function (res) {
            if (!res.ok) {
                var err = new Error("signaling answered HTTP " + res.status);
                err.status = res.status;
                throw err;
            }
            return res.text().then(function (text) {
                if (!text) return {};
                try {
                    return JSON.parse(text);
                } catch (e) {
                    var bad = new Error("signaling answered something that is not JSON");
                    bad.status = res.status;
                    throw bad;
                }
            });
        });
    };

    WebrtcPlayer.prototype.start = function (target, iceServers) {
        this.stop();
        var self = this, env = this.env, gen = this.gen, video = this.video;
        // Through the gateway the board owns the session: a lost network
        // path is answered with a new session at once, never waited out
        // (camera-streamer drops a client on the first "disconnected").
        this.direct = !!target.gateway;
        this.stallMs = this.direct ? DIRECT_STALL_MS : STALL_MS;
        var config = {};
        var ice = (iceServers || []).filter(function (u) {
            return typeof u === "string" && u.trim();
        });
        if (ice.length) config.iceServers = [{urls: ice}];
        var pc;
        try {
            pc = new env.RTCPeerConnection(config);
        } catch (e) {
            this.state = "connecting";
            this._fail(gen, "RTCPeerConnection: " + e.message);
            return;
        }
        this.pc = pc;
        this.ctl = env.AbortController ? new env.AbortController() : null;
        this.state = "connecting";
        this._later(function () {
            if (self.state === "connecting") {
                self._fail(gen, "no picture within " + CONNECT_TIMEOUT_MS / 1000 + " s");
            }
        }, CONNECT_TIMEOUT_MS);
        this._watch(gen);

        pc.addEventListener("track", function (evt) {
            if (gen !== self.gen || !evt.track || evt.track.kind !== "video") return;
            var stream = evt.streams && evt.streams[0];
            if (!stream && typeof MediaStream === "function") stream = new MediaStream([evt.track]);
            if (video) {
                video.muted = true;
                video.srcObject = stream;
                self.attached = true;
                self._play(gen);
            }
            if (evt.track.addEventListener) {
                evt.track.addEventListener("ended", function () {
                    self._fail(gen, "the camera ended the video track");
                });
            }
        });
        var graceTimer = null;
        pc.addEventListener("connectionstatechange", function () {
            if (gen !== self.gen) return;
            var st = pc.connectionState;
            if (st === "failed" || st === "closed") {
                self._fail(gen, "connection " + st);
            } else if (st === "disconnected" && self.direct) {
                self._fail(gen, "connection lost");
            } else if (st === "disconnected") {
                if (graceTimer === null) {
                    graceTimer = self._later(function () {
                        graceTimer = null;
                        if (pc.connectionState === "disconnected") {
                            self._fail(gen, "connection lost");
                        }
                    }, DISCONNECT_GRACE_MS);
                }
            }
        });
        // A camera-streamer that opens its keepalive channel unasked: it
        // pings, a live client answers.
        pc.addEventListener("datachannel", function (evt) {
            var dc = evt.channel;
            if (!dc || dc.label !== "keepalive") return;
            dc.addEventListener("message", function () {
                if (gen !== self.gen) return;
                try { dc.send("pong"); } catch (e) { /* closing */ }
            });
        });

        (this.direct ? this._signalBoard(gen, pc, target)
            : this._signal(gen, pc, target.signalUrl)).catch(function (err) {
            var why = (err && err.name === "AbortError") ? "signaling aborted"
                : "signaling failed: " + ((err && err.message) || err);
            self._fail(gen, why, err && err.status);
        });
    };

    // OctoPrint's ICE servers configure only the browser's peer connection
    // (as OctoPrint's own player does); they are not sent to the camera.
    // camera-streamer 0.4.2 adds a request's iceServers to its own peer
    // connection, waits up to 3 s for gathering and answers 500 "Not
    // complete" when it cannot reach one -- a printer network without
    // WAN, UDP blocked -- and refuses the browser-offer fallback too, so
    // every attempt failed. A camera that needs STUN for its own public
    // address has its own --webrtc-ice_servers setting.
    WebrtcPlayer.prototype._signal = function (gen, pc, url) {
        var self = this;
        // No keepalive: with it camera-streamer 0.4.2 aborts when the viewer
        // is a phone that went to sleep. Without it a viewer that is gone is
        // dropped by ICE after about 30 s.
        var body = {type: "request", keepAlive: false};
        return this._post(url, body).then(function (reply) {
            if (gen !== self.gen) return null;
            if (reply && reply.type === "offer" && typeof reply.sdp === "string") {
                return self._answerOffer(gen, pc, url, reply);
            }
            return self._sendOffer(gen, pc, url);
        }, function (err) {
            // Answered, but not to "request": try OctoPrint's protocol.
            // Unreachable (no status) fails here: the offer would too.
            if (gen !== self.gen || !err || !err.status) throw err;
            return self._sendOffer(gen, pc, url);
        });
    };

    // camera-streamer: the server offered; answer it and trickle our
    // candidates to it, as its own webrtc page does.
    WebrtcPlayer.prototype._answerOffer = function (gen, pc, url, offer) {
        var self = this, id = offer.id;
        pc.addEventListener("icecandidate", function (evt) {
            if (gen !== self.gen || !evt.candidate) return;
            self._post(url, {type: "remote_candidate", id: id,
                             candidates: [evt.candidate]}).catch(noop);
        });
        pc.addTransceiver("video", {direction: "recvonly"});
        return pc.setRemoteDescription({type: "offer", sdp: offer.sdp})
            .then(function () { return pc.createAnswer(); })
            .then(function (answer) { return pc.setLocalDescription(answer); })
            .then(function () {
                if (gen !== self.gen) return null;
                return self._post(url, {type: "answer", id: id,
                                        sdp: pc.localDescription.sdp});
            });
    };

    // The board's signaling (gateway/live.py): POST sessions -> its offer,
    // <session>/answer, <session>/candidates, <session>/renew before the
    // lease ends, <session>/close. Each is a request through the gateway,
    // so the candidates of CANDIDATE_BATCH_MS go together.
    WebrtcPlayer.prototype._signalBoard = function (gen, pc, target) {
        var self = this, url = target.signalUrl + "/sessions", batch = [], answered = false, timer = null;
        function flush() {
            timer = null;
            if (gen !== self.gen || !answered || !batch.length) return;
            self._post(url + "/candidates", {candidates: batch}).catch(noop);
            batch = [];
        }
        pc.addEventListener("icecandidate", function (evt) {
            if (gen !== self.gen || !evt.candidate || !evt.candidate.candidate) return;
            batch.push(evt.candidate.candidate);
            if (timer === null) timer = self._later(flush, CANDIDATE_BATCH_MS);
        });
        return this._post(url, {camera: target.camera}).then(function (offer) {
            url += "/" + offer.id;
            if (gen !== self.gen) { self._postClose(url); return null; }
            self.session = url;
            self._renewEvery(gen, url, offer.renew || 15);
            try {
                if (offer.iceServers && pc.setConfiguration) pc.setConfiguration({iceServers: offer.iceServers});
            } catch (e) { /* OctoPrint's own servers stay */ }
            pc.addTransceiver("video", {direction: "recvonly"});
            return pc.setRemoteDescription({type: "offer", sdp: offer.sdp})
                .then(function () { return pc.createAnswer(); })
                .then(function (answer) {
                    // A browser without H.264 turns the video line down; no
                    // later attempt can end differently.
                    if (/^m=video 0 /m.test(answer.sdp)) {
                        var err = new Error("this browser cannot play the camera's video");
                        err.status = 415;
                        throw err;
                    }
                    return pc.setLocalDescription(answer);
                })
                .then(function () {
                    if (gen !== self.gen) return null;
                    batch = [];         // those found so far are in the answer
                    return self._post(url + "/answer", {sdp: pc.localDescription.sdp});
                })
                .then(function () { answered = true; flush(); });
        });
    };

    // The board ends a session nobody renews, and every session after its
    // life. RENEW_AHEAD_S before that the player asks for a new one.
    WebrtcPlayer.prototype._renewEvery = function (gen, url, seconds) {
        var self = this;
        this._intervals.push(this.env.setInterval(function () {
            if (gen !== self.gen) return;
            self._post(url + "/renew", {}).then(function (r) {
                if (r && r.left <= Math.max(RENEW_AHEAD_S, seconds)) self._fail(gen, "renewal");
            }, function (err) {
                // Gone on the board: over. No answer: the gateway may be
                // away for a moment; the video itself does not need it.
                if (err && err.status === 404) self._fail(gen, "the board ended the session");
            });
        }, seconds * 1000));
    };

    // The board can close the camera's side at once; keepalive lets the
    // request outlive a page that is being left.
    WebrtcPlayer.prototype._postClose = function (url) {
        try {
            this.env.fetch(url + "/close", {method: "POST", headers: {"Content-Type": "application/json"},
                                            body: "{}", keepalive: true, cache: "no-store"}).catch(noop);
        } catch (e) { /* the lease ends it */ }
    };
    WebrtcPlayer.prototype._closeSession = function () {
        if (this.session) this._postClose(this.session);
        this.session = null;
    };

    // OctoPrint's protocol (helpers.js negotiateWebRTC): our offer, the
    // server's answer.
    WebrtcPlayer.prototype._sendOffer = function (gen, pc, url) {
        var self = this;
        pc.addTransceiver("video", {direction: "recvonly"});
        pc.addTransceiver("audio", {direction: "recvonly"});
        return pc.createOffer()
            .then(function (offer) { return pc.setLocalDescription(offer); })
            .then(function () { return self._gathered(gen, pc); })
            .then(function () {
                if (gen !== self.gen) return null;
                var offer = pc.localDescription;
                return self._post(url, {sdp: offer.sdp, type: offer.type});
            })
            .then(function (answer) {
                if (gen !== self.gen || answer === null) return null;
                if (!answer || answer.type !== "answer" || typeof answer.sdp !== "string") {
                    throw new Error("no answer to the offer");
                }
                if (/^m=video 0 /m.test(answer.sdp)) {
                    throw new Error("the camera refused the video");
                }
                return pc.setRemoteDescription({type: "answer", sdp: answer.sdp});
            });
    };

    WebrtcPlayer.prototype._gathered = function (gen, pc) {
        var self = this;
        return new Promise(function (resolve) {
            if (pc.iceGatheringState === "complete") { resolve(); return; }
            var done = false;
            function finish() {
                if (done) return;
                done = true;
                pc.removeEventListener("icegatheringstatechange", check);
                resolve();
            }
            function check() { if (pc.iceGatheringState === "complete") finish(); }
            pc.addEventListener("icegatheringstatechange", check);
            self._later(finish, GATHER_MAX_MS);
        });
    };

    return {
        CONNECT_TIMEOUT_MS: CONNECT_TIMEOUT_MS,
        GATHER_MAX_MS: GATHER_MAX_MS,
        RETRY_MIN_MS: RETRY_MIN_MS,
        RETRY_MAX_MS: RETRY_MAX_MS,
        STABLE_MS: STABLE_MS,
        STALL_MS: STALL_MS,
        DISCONNECT_GRACE_MS: DISCONNECT_GRACE_MS,
        DIRECT_STALL_MS: DIRECT_STALL_MS,
        parseWebrtcUrl: parseWebrtcUrl,
        directTarget: directTarget,
        isFinal: isFinal,
        describePath: describePath,
        isWebrtcAvailable: isWebrtcAvailable,
        isPrivateHost: isPrivateHost,
        isRemotePage: isRemotePage,
        isLoopbackHost: isLoopbackHost,
        webrtcDecision: webrtcDecision,
        Backoff: Backoff,
        videoLayout: videoLayout,
        maskRuns: maskRuns,
        browserEnv: browserEnv,
        WebrtcPlayer: WebrtcPlayer
    };
}));

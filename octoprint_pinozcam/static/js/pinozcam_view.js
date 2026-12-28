// The page OctoApp shows as its camera (gateway/board.py view_page).
//
// MJPEG through the gateway at once, the direct video of pinozcam_live.js in
// its place as soon as that plays, MJPEG again when it stops. Only one of the
// two runs, but for the seconds a direct video needs to start. The page has no
// controls: how much of a tap OctoApp hands on is not known.
//
// The MJPEG stream of this page is each JPEG behind its length (4 bytes, big
// endian), read with fetch() so that it can be stopped.
(function (root, factory) {
    if (typeof module === "object" && module.exports) module.exports = factory;
    else factory(root);
}(typeof window !== "undefined" ? window : this, function (win) {
    "use strict";
    var Live = win.PiNozCamLive, doc = win.document;
    var MAX_JPEG = 16 * 1024 * 1024;
    // A stream without a picture for this long is opened again.
    var STALL_MS = 5000;
    var REOPEN_MIN_MS = 1000, REOPEN_MAX_MS = 10000;
    // A network that never let the video through is asked again rarely: an
    // attempt costs 3-4 gateway requests.
    var DIRECT_RETRY_MAX_MS = 600000;
    // The board ends every session after its life; the next one usually plays
    // before this, and no MJPEG is opened for nothing.
    var RENEWAL_MS = 1500;
    // A clock that jumps this far: the phone was asleep.
    var ASLEEP_MS = 3000;

    // Not location.href: with a login in the address fetch() refuses it.
    var base = win.location.origin + win.location.pathname.replace(/[^\/]*$/, "");
    var target = {signalUrl: base + "live", camera: doc.body.getAttribute("data-camera"), gateway: true};
    var video = doc.getElementById("video"), img = doc.getElementById("picture"), text = doc.getElementById("text");
    var player = new Live.WebrtcPlayer(video, Live.browserEnv());
    var backoff = new Live.Backoff(0, DIRECT_RETRY_MAX_MS), reopen = new Live.Backoff(REOPEN_MIN_MS, REOPEN_MAX_MS);
    var usable = Live.isWebrtcAvailable(win.RTCPeerConnection);     // direct video, as far as known
    var awake = false, direct = false;      // direct: the video has the screen
    var stream = null, lastPicture = 0, broke = false;
    var directTimer = null, streamTimer = null, textTimer = null, tick = Date.now();

    function say(words, ms) {
        win.clearTimeout(textTimer);
        text.textContent = words;
        text.hidden = !words;
        if (ms) textTimer = win.setTimeout(say, ms, "");
    }

    // -- MJPEG ---------------------------------------------------------------

    var loading = false, waiting = null;
    function draw(jpeg) {       // one at a time, and always the newest
        waiting = jpeg;
        if (loading || !jpeg) return;
        var url = win.URL.createObjectURL(new win.Blob([jpeg], {type: "image/jpeg"}));
        loading = true;
        waiting = null;
        img.onload = img.onerror = function () {
            win.URL.revokeObjectURL(url);
            loading = false;
            draw(waiting);
        };
        img.src = url;
    }

    function picture(jpeg) {
        draw(jpeg);
        img.hidden = false;
        lastPicture = Date.now();
        reopen.reset();
        say("");
        // The first one after a break: the phone is online again, perhaps on
        // another network.
        if (broke) {
            broke = false;
            retryDirect();
        }
    }

    function openStream() {
        win.clearTimeout(streamTimer);
        if (stream || direct || !awake) return;
        var ctl = stream = new win.AbortController(), rest = new Uint8Array(0);
        lastPicture = Date.now();
        function read(reader) {
            return reader.read().then(function (r) {
                if (r.done || ctl !== stream) return null;
                var buf = new Uint8Array(rest.length + r.value.length), at = 0, jpeg = null, size;
                buf.set(rest);
                buf.set(r.value, rest.length);
                while (buf.length - at >= 4) {
                    size = new DataView(buf.buffer, at, 4).getUint32(0);
                    if (size > MAX_JPEG) throw new Error("not a picture stream");
                    if (buf.length - at - 4 < size) break;
                    jpeg = buf.subarray(at + 4, at + 4 + size);
                    at += 4 + size;
                }
                rest = buf.subarray(at);
                if (jpeg) picture(jpeg);
                return read(reader);
            });
        }
        win.fetch(base + "stream", {cache: "no-store", signal: ctl.signal}).then(function (res) {
            if (res.ok) return read(res.body.getReader());
            var err = new Error("HTTP " + res.status);
            err.status = res.status;
            throw err;
        }).then(function () { streamEnded(ctl, 0); }, function (err) { streamEnded(ctl, err && err.status); });
    }

    function closeStream() {
        win.clearTimeout(streamTimer);
        if (stream) stream.abort();
        stream = null;
    }

    function streamEnded(ctl, status) {
        if (ctl !== stream) return;
        closeStream();
        broke = true;
        if (status === 401 || status === 403 || status === 404) {
            sleep();
            img.hidden = true;
            say("This camera address has ended. Close OctoApp and open it again.");
            return;
        }
        if (reopen.delay > REOPEN_MIN_MS) say("No picture from the camera. Trying again\u2026");
        streamTimer = win.setTimeout(openStream, reopen.next());
    }

    // -- direct video --------------------------------------------------------

    function startDirect() {
        win.clearTimeout(directTimer);
        if (awake && usable && !direct) player.start(target, []);
    }

    function retryDirect() {
        backoff.reset();
        if (player.state !== "blocked") startDirect();
    }

    // The video leaves the screen; its last picture stays until the next one.
    function leaveVideo(still) {
        direct = false;
        if (still) {
            img.onload = img.onerror = null;
            loading = false;
            waiting = null;
            img.src = still;
            img.hidden = false;
        }
        video.hidden = true;
    }

    player.onstate = function (state, info) {
        if (state === "playing") {
            direct = true;
            video.hidden = false;
            img.hidden = true;
            closeStream();
            reopen.reset();
            say("Direct video", 2000);
        } else if (state === "blocked") {       // iOS in Low Power Mode wants a tap; MJPEG does not
            backoff.delay = DIRECT_RETRY_MAX_MS;
        } else if (state === "failed") {
            var renewal = info.why === "renewal";
            leaveVideo(info.still);
            if (renewal) streamTimer = win.setTimeout(openStream, RENEWAL_MS);
            else openStream();
            if (Live.isFinal(info)) {
                usable = false;
                return;
            }
            if (info.playedMs >= Live.STABLE_MS) {
                backoff.reset();
                broke = broke || !renewal;      // a new network, most likely: again with its first picture
            }
            directTimer = win.setTimeout(startDirect, renewal ? 0 : backoff.next());
        }
    };

    // Where the app does not allow video inside a page, iOS plays it full
    // screen: MJPEG then.
    video.addEventListener("webkitbeginfullscreen", function () {
        usable = false;
        leaveVideo(player.still(doc));
        player.stop();
        if (video.webkitExitFullscreen) video.webkitExitFullscreen();
        openStream();
    });

    // -- the phone -----------------------------------------------------------

    function sleep() {
        awake = false;
        if (direct) leaveVideo(player.still(doc));
        player.stop();
        closeStream();
        win.clearTimeout(directTimer);
    }

    function wake() {
        tick = Date.now();
        if (awake && direct) return;        // the player itself sees a video that stands still
        awake = true;
        broke = false;
        closeStream();
        reopen.reset();
        openStream();
        retryDirect();
    }

    win.addEventListener("pagehide", sleep);
    win.addEventListener("pageshow", function (e) { if (e.persisted) wake(); });
    win.addEventListener("online", wake);
    doc.addEventListener("visibilitychange", function () { (doc.hidden ? sleep : wake)(); });
    doc.addEventListener("click", function () { if (!player.tap() && !direct) wake(); });
    doc.addEventListener("contextmenu", function (e) { e.preventDefault(); });
    win.setInterval(function () {
        var now = Date.now(), slept = now - tick > ASLEEP_MS;
        tick = now;
        if (slept && awake) wake();
        else if (stream && now - lastPicture > STALL_MS) streamEnded(stream, 0);
    }, 1000);
    wake();
}));

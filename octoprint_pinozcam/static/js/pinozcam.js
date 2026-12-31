$(function () {
    // ---- multipart/x-mixed-replace (MJPEG) parsing for the live view ----
    // The browser twin of MultipartParts in octoprint_pinozcam/gateway/board.py:
    // a part ends after its Content-Length bytes, or at the next delimiter;
    // nothing inside a part is looked at.
    var LIVE_MAX_PART = 8 * 1024 * 1024, LIVE_MAX_HEAD = 16 * 1024;

    // The delimiter line ("--" + boundary) as bytes, or null. As in Chrome,
    // a boundary that already starts with "--" is the whole delimiter.
    function multipartDelimiter(contentType) {
        var ct = contentType || "";
        if (!/^multipart\/x-mixed-replace/i.test(ct)) return null;
        var m = /;\s*boundary\s*=\s*("?)([^";]+)\1/i.exec(ct);
        var b = m ? m[2].trim() : "";
        if (!b) return null;
        if (b.indexOf("--") !== 0) b = "--" + b;
        var out = new Uint8Array(b.length);
        for (var i = 0; i < b.length; i++) out[i] = b.charCodeAt(i) & 0xff;
        return out;
    }

    function bytesIndexOf(buf, pat, from) {
        var last = buf.length - pat.length;
        outer: for (var i = from || 0; i <= last; i++) {
            if (buf[i] !== pat[0]) continue;
            for (var j = 1; j < pat.length; j++) {
                if (buf[i + j] !== pat[j]) continue outer;
            }
            return i;
        }
        return -1;
    }

    // Where a part's header block ends: the first empty line (CRLF or LF).
    function headerEnd(buf, from) {
        for (var i = from; i < buf.length - 1; i++) {
            if (buf[i] !== 10) continue;
            if (buf[i + 1] === 10) return {start: i, end: i + 2};
            if (buf[i + 1] === 13 && i + 2 < buf.length && buf[i + 2] === 10) {
                return {start: i, end: i + 3};
            }
        }
        return null;
    }

    function MultipartParts(delimiter) {
        this.delim = delimiter;
        this.buf = new Uint8Array(0);
    }
    // Adds a chunk; returns the parts it completed as {type, body}. Throws
    // on a body that does not parse.
    MultipartParts.prototype.feed = function (chunk) {
        var joined = new Uint8Array(this.buf.length + chunk.length);
        joined.set(this.buf, 0);
        joined.set(chunk, this.buf.length);
        this.buf = joined;
        var parts = [], part;
        while ((part = this.next()) !== null) parts.push(part);
        return parts;
    };
    MultipartParts.prototype.next = function () {
        var buf = this.buf, d = this.delim;
        var at = bytesIndexOf(buf, d, 0);
        if (at < 0) {
            if (buf.length > LIVE_MAX_PART) throw new Error("no boundary");
            return null;
        }
        var head = headerEnd(buf, at + d.length);
        if (!head) {
            if (buf.length - at > LIVE_MAX_HEAD) throw new Error("part headers too long");
            return null;
        }
        var text = String.fromCharCode.apply(null, buf.subarray(at + d.length, head.start));
        var type = "image/jpeg", length = -1;
        text.split(/\r?\n/).forEach(function (line) {
            var c = line.indexOf(":");
            if (c < 0) return;
            var name = line.slice(0, c).trim().toLowerCase();
            var value = line.slice(c + 1).trim();
            if (name === "content-type" && value) type = value;
            if (name === "content-length" && /^\d+$/.test(value)) length = parseInt(value, 10);
        });
        var start = head.end, end, stop;
        if (length >= 0) {
            if (length > LIVE_MAX_PART) throw new Error("part too large");
            end = stop = start + length;
            if (buf.length < end) return null;
        } else {
            end = bytesIndexOf(buf, d, start);
            if (end < 0) {
                if (buf.length - start > LIVE_MAX_PART) throw new Error("part too large");
                return null;
            }
            stop = end;
            if (stop > start && buf[stop - 1] === 10) {
                stop--;
                if (stop > start && buf[stop - 1] === 13) stop--;
            }
        }
        var body = buf.slice(start, stop);
        this.buf = buf.slice(end);
        return {type: type, body: body};
    };

    // One GET of the plugin's own API, for its parsed JSON answer.
    function getFromPlugin(path) {
        return OctoPrint.get(OctoPrint.getBlueprintUrl("pinozcam") + path);
    }

    // 75 -> "01:15"
    function clockText(seconds) {
        return (seconds < 600 ? "0" : "") + Math.floor(seconds / 60)
            + ":" + ("0" + seconds % 60).slice(-2);
    }

    // The seconds of the warm-up, each second also between two answers of
    // /check: changed([seconds left, seconds in all]), or changed(null). An
    // answer moves the clock only if it is 2 s off or more: another warm-up,
    // or a page that slept.
    function Countdown(changed, env) {
        env = env || {
            now: function () { return Date.now(); },
            setTimeout: function (f, ms) { return setTimeout(f, ms); },
            clearTimeout: function (id) { clearTimeout(id); }
        };
        var end = null, total = 0, timer = null;

        function tick() {
            env.clearTimeout(timer);
            if (end === null) { changed(null); return; }
            var ms = Math.max(0, end - env.now());
            changed([Math.ceil(ms / 1000), total]);
            if (ms > 0) timer = env.setTimeout(tick, (ms % 1000 || 1000) + 20);
        }

        this.answer = function (left) {
            var at = left ? env.now() + left[0] * 1000 : null;
            if (!left || end === null || left[1] !== total
                    || Math.abs(at - end) >= 2000) {
                end = at;
            }
            if (left) total = left[1];
            tick();
        };
    }

    function PiNozCAMViewModel(parameters) {
        var self = this;

        self.settingsViewModel = parameters[0];
        self.loginState = parameters[1];

        function validated(initial, parse, min, max, label, hint) {
            var obs = ko.observable(initial);
            obs.error = ko.observable("");
            obs.subscribe(function (value) {
                if (value === undefined || value === null || value === "") {
                    obs.error(label + " cannot be empty.");
                    return;
                }
                var n = parse(value);
                if (isNaN(n) || n < min || n > max) {
                    obs.error(label + " must be between " + min + " and "
                              + max + (hint ? " (" + hint + ")" : "") + ".");
                } else {
                    obs.error("");
                }
            });
            return obs;
        }

        function validatedOptionalId(initial, pattern, message) {
            var obs = ko.observable(initial);
            obs.error = ko.observable("");
            function validate(value) {
                var clean = value === undefined || value === null
                    ? "" : String(value).trim();
                obs.error(clean === "" || pattern.test(clean) ? "" : message);
            }
            obs.subscribe(validate);
            validate(initial);
            return obs;
        }

        function trimmedString(value) {
            return value === undefined || value === null
                ? "" : String(value).trim();
        }

        function normalizeAction(value) {
            var parsed = parseInt(value, 10);
            if (isNaN(parsed)) return "0";
            return String(Math.max(0, Math.min(2, parsed)));
        }

        self.currentMaskImageData = ko.observable('0'.repeat(4096));
        self.newMaskImageData = ko.observable('0'.repeat(4096));

        self.currentEnableAI = ko.observable(false);
        self.newEnableAI = ko.observable(false);

        self.currentAction = ko.observable();
        self.newAction = ko.observable("");

        self.currentAiBackend = ko.observable();
        // The Compute Backend menu offers only what this board can run
        // (/backends). A saved value this board cannot run (a settings file
        // from another board) is shown as Auto, so the next Save
        // stores auto. Until /backends answers, or if it cannot be read,
        // every backend is offered.
        var BACKEND_LABELS = {auto: "Auto", cpu: "CPU", rknn: "Rockchip NPU",
                              awnn: "a733 NPU", bpu: "D-Robotics BPU", vulkan: "GPU",
                              coreml: "Apple Neural Engine"};
        var BACKEND_ORDER = ["auto", "cpu", "rknn", "awnn", "bpu", "vulkan", "coreml"];
        self.availableBackends = ko.observable(null);
        self.backendOptions = ko.pureComputed(function () {
            var avail = self.availableBackends() || BACKEND_ORDER;
            return BACKEND_ORDER.filter(function (v) {
                return avail.indexOf(v) >= 0;
            }).map(function (v) { return {value: v, text: BACKEND_LABELS[v]}; });
        });
        // Explicit, not knockout's fallback to the first item: for a backend
        // picked before /backends answered.
        self._fitBackendToBoard = function () {
            var avail = self.availableBackends();
            if (avail && avail.indexOf(self.newAiBackend()) < 0) self.newAiBackend("auto");
        };
        self.refreshBackends = function () {
            if (self.availableBackends()) return;   // hardware does not change
            getFromPlugin("backends")
                .done(function (r) {
                    if (!r || !Array.isArray(r.available)) return;
                    self.availableBackends(r.available);
                    self._fitBackendToBoard();
                });
        };
        self.newAiBackend = ko.observable("");

        self.currentAiStartDelay = ko.observable();
        self.newAiStartDelay = validated(undefined, function (v) { return parseInt(v, 10); }, 0, 60000, "Detection Start Delay (s)");

        self.currentImgSensitivity = ko.observable();
        self.newImgSensitivity = validated(undefined, parseFloat, 0.0001, 1, "Failure Area Threshold");

        self.currentScoresThreshold = ko.observable();
        self.newScoresThreshold = validated(undefined, parseFloat, 0, 1, "Score Threshold");

        self.currentMaxCount = ko.observable();
        self.newMaxCount = validated(undefined, function (v) { return parseInt(v, 10); }, 1, 100, "Max Failure Count");

        self.currentEnableMaxFailureCountNotification = ko.observable();
        self.newEnableMaxFailureCountNotification = ko.observable();

        self.currentCountTime = ko.observable();
        self.newCountTime = validated(undefined, function (v) { return parseInt(v, 10); }, 10, 3600, "Black Box Duration (s)");

        self.currentFailureRatio = ko.observable();
        self.newFailureRatio = validated(undefined, parseFloat, 0.01, 1, "Failure Ratio Threshold");

        var LEVELS = [
            null,
            {scoresThreshold: 0.93, imgSensitivity: 0.06,
             failureRatio: 0.1},
            {scoresThreshold: 0.90, imgSensitivity: 0.05,
             failureRatio: 0.08},
            {scoresThreshold: 0.87, imgSensitivity: 0.04,
             failureRatio: 0.05},
            {scoresThreshold: 0.84, imgSensitivity: 0.03,
             failureRatio: 0.03},
            {scoresThreshold: 0.80, imgSensitivity: 0.02,
             failureRatio: 0.01}
        ];
        var LEVEL_NAMES = [null, "Strictest", "Strict", "Medium", "Loose", "Loosest"];
        var PRESET_FIELDS = {
            scoresThreshold: "newScoresThreshold",
            imgSensitivity: "newImgSensitivity",
            failureRatio: "newFailureRatio"
        };

        self.wizardCameraOk = ko.observable(true);

        self.sensitivityLevel = ko.observable(3);
        self.sensitivityIsCustom = ko.observable(false);
        self.sensitivityLabel = ko.computed(function () {
            if (self.sensitivityIsCustom()) return "Custom";
            return LEVEL_NAMES[parseInt(self.sensitivityLevel(), 10) || 3];
        });
        self.showAdvanced = ko.observable(false);
        self.advancedLabel = ko.computed(function () {
            return self.showAdvanced() ? "Hide advanced settings"
                                       : "Show advanced settings";
        });
        self.toggleAdvanced = function () {
            self.showAdvanced(!self.showAdvanced());
        };

        var applyingPreset = false;

        self.matchLevel = function () {
            for (var n = 1; n < LEVELS.length; n++) {
                var level = LEVELS[n], all = true;
                Object.keys(PRESET_FIELDS).forEach(function (key) {
                    var value = parseFloat(self[PRESET_FIELDS[key]]());
                    if (Math.abs(value - level[key]) > 1e-9) all = false;
                });
                if (all) return n;
            }
            return 0;
        };

        self.syncSensitivity = function () {
            var n = self.matchLevel();
            if (n) {
                applyingPreset = true;
                self.sensitivityLevel(n);
                applyingPreset = false;
                self.sensitivityIsCustom(false);
            } else {
                self.sensitivityIsCustom(true);
            }
        };

        function applyLevel(n) {
            if (!LEVELS[n]) return false;
            applyingPreset = true;
            self.sensitivityLevel(n);
            Object.keys(PRESET_FIELDS).forEach(function (key) {
                self[PRESET_FIELDS[key]](LEVELS[n][key]);
            });
            applyingPreset = false;
            self.sensitivityIsCustom(false);
            return true;
        }

        self.sensitivityLevel.subscribe(function (raw) {
            if (applyingPreset) return;
            applyLevel(parseInt(raw, 10));
        });

        Object.keys(PRESET_FIELDS).forEach(function (key) {
            var name = PRESET_FIELDS[key];
            if (self[name] && self[name].subscribe) {
                self[name].subscribe(function () {
                    if (!applyingPreset) {
                        self.syncSensitivity();
                    }
                });
            }
        });

        self.currentCpuSpeedControl = ko.observable();
        self.newCpuSpeedControl = ko.observable("");

        self.currentDetectionInterval = ko.observable();
        self.newDetectionInterval = validated(undefined, function (v) { return parseInt(v, 10); }, 0, 3600, "Min. Check Interval (s)", "0 = as fast as the hardware allows");

        self.currentFrameSampleInterval = ko.observable();
        self.newFrameSampleInterval = validated(undefined, function (v) { return parseInt(v, 10); }, 10, 1000, "Sampling Interval (ms)", "PiNozCam needs the pictures, so it cannot be 0");

        self.currentFrameBufferMaxAge = ko.observable();
        self.newFrameBufferMaxAge = validated(undefined, function (v) { return parseInt(v, 10); }, 4, 16, "Max. Picture Age (s)", "older candidates are discarded after this many seconds");

        self.currentFrameBufferCapacity = ko.observable();
        self.newFrameBufferCapacity = validated(undefined, function (v) { return parseInt(v, 10); }, 2, 16, "Picture Buffer Size");

        self.currentCustomSnapshotURL = ko.observable();
        self.newCustomSnapshotURL = ko.observable();

        self.currentMaxNotification = ko.observable();
        self.newMaxNotification = validated(undefined, function (v) { return parseInt(v, 10); }, 0, 60000, "Max. Alerts per Print");

        self.currentNotifyInterval = ko.observable();
        self.newNotifyInterval = validated(undefined, function (v) { return parseInt(v, 10); }, 0, 3600, "Min. Alert Interval (s)");

        self.currentEnableTelegram = ko.observable();
        self.newEnableTelegram = ko.observable();

        self.currentEnableDiscord = ko.observable();
        self.newEnableDiscord = ko.observable();

        self.currentTelegramBotToken = ko.observable();
        self.newTelegramBotToken = ko.observable();
        self.showTelegramBotToken = ko.observable(false);

        self.currentTelegramChatId = ko.observable();
        self.newTelegramChatId = validatedOptionalId(
            undefined, /^-?[0-9]{5,}$/,
            "Telegram Chat ID must be at least 5 digits, optionally starting with a minus sign for a group.");

        self.currentDiscordBotToken = ko.observable();
        self.newDiscordBotToken = ko.observable();
        self.showDiscordBotToken = ko.observable(false);

        self.currentDiscordChannelID = ko.observable();
        self.newDiscordChannelID = validatedOptionalId(
            undefined, {
                // Discord's API accepts ids up to 9223372036854775807
                // (NUMBER_TYPE_MAX above it): at most 19 digits, and a
                // 19-digit one at most this (same-length strings compare
                // as numbers).
                test: function (v) {
                    return /^[0-9]{17,19}$/.test(v)
                        && (v.length < 19 || v <= "9223372036854775807");
                }
            },
            "Discord Channel ID must be 17-19 digits, at most 9223372036854775807.");

        self.currentEnableWebhook = ko.observable();
        self.newEnableWebhook = ko.observable();
        self.currentWebhookURL = ko.observable();
        self.newWebhookURL = validatedOptionalId(
            undefined, {
                // A scheme, a login if there is one, a host and perhaps a
                // port, 1 to 65535: as credentials.webhook_url_error. Only
                // an IPv6 address has brackets. http:// goes only to
                // credentials.HOME_HOST.
                test: function (v) {
                    var m = /^http(s?):\/\/(?:[^\/?#\s\x1c-\x1f\x85\ufeff\[\]\\]*@)?(\[[\da-f]*:[\da-f]*:[\da-f.:]*(?:%[^\]\/?#\s\x1c-\x1f\x85\ufeff]+)?\]|[^\/?#@:\s\x1c-\x1f\x85\ufeff\[\]\\]+)(?::(\d*))?(?:[\/?#]|$)/i.exec(v),
                        home = /^(?:(?:::ffff:)?(?:(?:10|127)(?:\.[0-9]{1,3}){3}|(?:192\.168|169\.254|172\.(?:1[6-9]|2[0-9]|3[01])|100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7]))(?:\.[0-9]{1,3}){2})|::1|(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):.*|(?![0-9]+\.?$|0x)[a-z0-9_-]+\.?|[a-z0-9_.-]+\.(?:local|lan|home|home\.arpa|internal|intranet|private|localdomain|localhost|fritz\.box|ts\.net)\.?)$/i;
                    return !!m && (!m[3] || (+m[3] > 0 && +m[3] < 65536))
                        && (!!m[1] || home.test(m[2].replace(/[\[\]]/g, "")));
                }
            },
            "Webhook URL must start with https:// and have a host. http:// works only for an address in your own network, for example http://192.168.1.20:8123.");
        self.showWebhookURL = ko.observable(false);
        self.currentWebhookPicture = ko.observable();
        self.newWebhookPicture = ko.observable();
        self.currentWebhookPictureLink = ko.observable();
        self.newWebhookPictureLink = ko.observable();

        self.currentEnableRemote = ko.observable();
        self.newEnableRemote = ko.observable();
        self.currentDebugLogging = ko.observable();
        self.newDebugLogging = ko.observable();
        // "Alert only" with no alert channel on sends nothing anywhere: the
        // settings page says so under Action on Failure.
        self.pushStatus = ko.observable("UNSET");
        self.alertOnlyNoChannel = ko.pureComputed(function () {
            function on(enabled, token, id) {
                return !!enabled() && !!trimmedString(token()) && !!trimmedString(id());
            }
            return self.newAction() === "0"
                && !on(self.newEnableTelegram, self.newTelegramBotToken, self.newTelegramChatId)
                && !on(self.newEnableDiscord, self.newDiscordBotToken, self.newDiscordChannelID)
                && !(self.newEnableWebhook() && trimmedString(self.newWebhookURL()))
                && (self.pushStatus() === "UNSET" || self.pushStatus() === "OFF");
        });

        self.aiImage = ko.observable("");
        self.streamInfo = ko.observable(null);
        self.aiFlashActive = ko.observable(false);
        self.alertFrameShown = ko.observable(false);
        self._flashTimer = null;
        self.pageVisible = ko.observable(true);
        self.liveShowing = ko.computed(function () {
            var s = self.streamInfo();
            return !!(s && s.url) && !self.aiFlashActive();
        });
        // The snapshots come turned from the server, the camera's own
        // pictures (rawShowing) do not.
        self.liveTransform = ko.pureComputed(function () {
            var s = self.streamInfo();
            if (!s || !self.rawShowing()) return "";
            var t = [];
            if (s.flipH) t.push("scaleX(-1)");
            if (s.flipV) t.push("scaleY(-1)");
            return t.join(" ");
        });
        // ---- WebRTC live view ----
        // A webrtc:// webcam stream (camera-streamer) is played as video
        // by pinozcam_live.js; /check reports it as stream.kind "webrtc",
        // kept in webrtcInfo (streamInfo stays the MJPEG path's). The
        // snapshot view stays on screen until the first frame is decoded
        // and comes back at once when the video fails, stalls, or cannot
        // be tried at all (webrtcDecision); a failed attempt is retried
        // after 2 s, doubling to 60 s. Hidden tab or page: the peer
        // connection is closed, and opened again when shown.
        var Live = window.PiNozCamLive || null;
        self.webrtcInfo = ko.observable(null);
        self.webrtcPlaying = ko.observable(false);
        self.liveMaskCells = ko.observable("");
        self._liveMaskLoaded = ko.observable("");   // id of liveMaskCells
        self._liveMaskWanted = "";                   // id loaded or loading
        self._webrtcPlayer = null;
        self._webrtcRetryTimer = null;
        self._webrtcBackoff = Live ? new Live.Backoff() : null;
        self._webrtcReason = null;
        self.webrtcDecision = ko.pureComputed(function () {
            var s = self.webrtcInfo();
            if (!Live) return {ok: false, reason: s ? "no-player" : "not-webrtc"};
            return Live.webrtcDecision({stream: s, rtc: window.RTCPeerConnection,
                                        location: window.location});
        });
        // What to connect to now, as a string so a poll that repeats the
        // same stream changes nothing; "" while hidden or not possible.
        self._webrtcTarget = ko.pureComputed(function () {
            var d = self.webrtcDecision(), s = self.webrtcInfo();
            if (!d.ok || !self.pageVisible()) return "";
            return JSON.stringify([d.target.signalUrl, s.iceServers || []]);
        });
        // The camera's own pictures (video, MJPEG, the last one of a video)
        // are shown only with the Undetect Zone they must carry.
        self._maskReady = ko.pureComputed(function () {
            var s = self.webrtcInfo() || self.streamInfo();
            return ((s && s.maskId) || "") === self._liveMaskLoaded();
        });
        self.webrtcShowing = ko.pureComputed(function () {
            return self.webrtcPlaying() && !!self._webrtcTarget()
                && !self.aiFlashActive() && self._maskReady();
        });
        // The video's native context menu (Show controls -> fullscreen,
        // Picture-in-Picture, Save video) would show the raw stream on
        // its own, without the Undetect Zone, flips or rotation. Bound
        // as a knockout event handler: returning false prevents the
        // default.
        self.blockVideoMenu = function () { return false; };
        // Why the last attempt failed, until the next one starts.
        self.webrtcFailure = ko.observable("");
        // Through the gateway the stream address is an MJPEG alias that also
        // has a direct way (pinozcam_live.js directTarget): the pictures
        // come through the gateway until the direct video plays, stop while
        // it plays, and come back when it fails. The first DIRECT_HEAD_START_MS
        // belong to the direct video alone: it usually plays before then,
        // and no MJPEG is opened for nothing.
        var DIRECT_HEAD_START_MS = 1500;
        // A network that never let the video through is asked again rarely:
        // an attempt costs 3-4 gateway requests. A new network, a page shown
        // again or a tap asks at once.
        var DIRECT_RETRY_MAX_MS = 600000;
        self.directHeadStart = ko.observable(false);
        self.directBlocked = ko.observable(false);     // the browser wants a tap first
        self.directPath = ko.observable(null);         // describePath() of the playing video
        self.directStill = ko.observable("");          // the last picture of a video that ended
        self._directUnsupported = false;               // the board said: no direct video here
        self._directTimer = null;
        self.isDirect = ko.pureComputed(function () {
            var d = self.webrtcDecision();
            return !!(d.ok && d.target.gateway);
        });
        // The direct video has the picture, or its head start.
        self.directHolds = ko.pureComputed(function () {
            return self.isDirect() && (self.webrtcPlaying() || self.directHeadStart());
        });
        self._endHeadStart = function () {
            if (self._directTimer !== null) clearTimeout(self._directTimer);
            self._directTimer = null;
            self.directHeadStart(false);
        };
        self.startDirectByTap = function () {
            if (!self._webrtcPlayer || !self._webrtcPlayer.tap()) self.retryDirect();
        };
        // The network changed or came back: do not wait out the backoff,
        // nor an attempt that began on the old network.
        self.retryDirect = function () {
            if (!self.isDirect() || !self._webrtcTarget() || self.webrtcPlaying()
                    || self.directBlocked() || self._directUnsupported) return;
            clearTimeout(self._webrtcRetryTimer);
            self._webrtcRetryTimer = null;
            self._webrtcBackoff.reset();
            self._startWebrtc();
        };
        // Safari tells nothing about a new network. The gateway's first
        // picture after a break does: the phone is online again.
        self._directBroke = false;
        self._gatewayPicture = function () {
            if (!self._directBroke) return;
            self._directBroke = false;
            self.retryDirect();
        };
        var DIRECT_PATH_TEXT = {
            // An IPv6 address looks the same at home and away.
            lan: "home network", ipv6: "IPv6", ipv4: "over the internet",
            relay: "through a relay", direct: ""
        };
        self._directStatus = function () {
            if (self.webrtcShowing()) {
                var how = DIRECT_PATH_TEXT[(self.directPath() || {}).kind] || "";
                return "Live video, direct from the printer" + (how ? " (" + how + ")" : "");
            }
            // The gateway's pictures need no words, only what the visitor
            // can do.
            return self.directBlocked() ? "Tap here for direct video" : "";
        };
        // One line under the picture: that this is live video and, for
        // snapshots, why. Only for a WebRTC stream: with none, or with
        // the setting off, the snapshots are simply the live view, and so
        // are the MJPEG pictures that come through the gateway.
        var WEBRTC_REASON_TEXT = {
            "remote-origin": "Snapshots: the camera is on a home network this page cannot reach",
            "mixed-content": "Snapshots: an https page cannot open the camera's http video",
            "no-webrtc": "Snapshots: this browser cannot play WebRTC video",
            "no-player": "Snapshots: the live video player did not load",
            "bad-url": "Snapshots: OctoPrint's WebRTC stream address cannot be used here"
        };
        self.liveViewStatus = ko.pureComputed(function () {
            if (!self.webrtcInfo()) return "";
            var d = self.webrtcDecision();
            var mjpeg = self.streamInfo();
            if (!d.ok) return mjpeg && mjpeg.url ? "" : WEBRTC_REASON_TEXT[d.reason] || "";
            var flash = self.aiFlashActive();
            if (flash && self.webrtcPlaying()) {
                return "Showing the picture of the alert; the live video comes back in a moment";
            }
            if (d.target.gateway) return self._directStatus();
            if (self.webrtcShowing()) return "Live video (WebRTC)";
            if (self.webrtcPlaying()) return "Snapshots: aligning the Undetect Zone with the video\u2026";
            // The alert frame is what belongs there now, no stand-in for a video.
            if (flash || self.alertFrameShown()) return "";
            var why = self.webrtcFailure();
            if (why) return "Snapshots: the live video failed (" + why + "); trying again shortly";
            return "Snapshots: connecting to the live video\u2026";
        });
        self._stopWebrtc = function () {
            if (self._webrtcRetryTimer !== null) {
                clearTimeout(self._webrtcRetryTimer);
                self._webrtcRetryTimer = null;
            }
            if (self._webrtcPlayer) self._webrtcPlayer.stop();
            self._endHeadStart();
            self.directBlocked(false);
            self.directPath(null);
            self.directStill("");
            self.webrtcPlaying(false);
            self.webrtcFailure("");
        };
        self._startWebrtc = function () {
            var d = self.webrtcDecision(), s = self.webrtcInfo();
            if (!d.ok || !self._webrtcTarget()) return;
            if (d.target.gateway && self._directUnsupported) return;
            if (!self._webrtcPlayer) {
                var video = document.getElementById("ai-video");
                if (!video) return;
                self._webrtcPlayer = new Live.WebrtcPlayer(video, Live.browserEnv());
                self._webrtcPlayer.onstate = self._onWebrtcState;
                self._webrtcPlayer.onpath = self.directPath;
            }
            if (!d.target.gateway) self.webrtcFailure("");
            self._webrtcPlayer.start(d.target, s.iceServers || []);
        };
        self._onWebrtcState = function (state, info) {
            if (state === "playing") {
                self.directBlocked(false);
                self.webrtcFailure("");
                self.webrtcPlaying(true);
                self.directStill("");
                self._endHeadStart();
                self.layoutLiveVideo();
                return;
            }
            if (state === "blocked") {
                self._endHeadStart();
                self.directBlocked(true);
                return;
            }
            if (state !== "failed") return;
            var direct = self.isDirect(), had = self.webrtcPlaying();
            self._endHeadStart();
            self.directBlocked(false);
            self.directPath(null);
            var still = direct && had && info && info.still;
            if (still && info.why === "renewal") {
                // Planned: the next session has the same head start.
                self.directHeadStart(true);
                self._directTimer = setTimeout(self._endHeadStart, DIRECT_HEAD_START_MS);
            }
            self.directStill(still || "");     // on screen until the next picture, of whichever way
            self.webrtcPlaying(false);         // the MJPEG opens here
            if (direct) {
                self._directBroke = had;

                // Not on this board (no such camera, no encoder, an older
                // plugin): never asked again on this page.
                if (info && Live.isFinal(info)) {
                    self._directUnsupported = true;
                    self.webrtcFailure("not available");
                    return;
                }
                self._webrtcBackoff.max = DIRECT_RETRY_MAX_MS;
            }
            self.webrtcFailure((info && info.why) || "failed");
            if (info && info.playedMs >= Live.STABLE_MS) self._webrtcBackoff.reset();
            // A direct video that ran and broke: the phone changed networks,
            // most likely. The new one is tried at once.
            var wait = direct && had ? 0 : self._webrtcBackoff.next();
            console.log("PiNozCam: WebRTC live view: " + ((info && info.why) || "failed")
                        + "; showing snapshots, trying the video again in "
                        + wait / 1000 + " s");
            if (self._webrtcRetryTimer !== null) clearTimeout(self._webrtcRetryTimer);
            self._webrtcRetryTimer = setTimeout(function () {
                self._webrtcRetryTimer = null;
                self._startWebrtc();
            }, wait);
        };
        self._webrtcTarget.subscribe(function (key) {
            // Switched off in the settings: the video's last picture stays
            // until the gateway's first one, as when it breaks.
            var still = !key && self.pageVisible() && self.webrtcPlaying() && self._webrtcPlayer.direct
                ? self._webrtcPlayer.still(document) : "";
            self._stopWebrtc();
            if (self._webrtcBackoff) self._webrtcBackoff.reset();
            self.directStill(still);
            if (!key) return;
            if (self.isDirect() && !self._directUnsupported) {
                self.directHeadStart(true);
                self._directTimer = setTimeout(self._endHeadStart, DIRECT_HEAD_START_MS);
            }
            self._startWebrtc();
        });
        self.webrtcDecision.subscribe(function (d) {
            // Said once per change, not once per poll.
            if (d.reason === self._webrtcReason) return;
            self._webrtcReason = d.reason;
            if (d.reason && d.reason !== "not-webrtc") {
                console.log("PiNozCam: WebRTC live view not used here ("
                            + d.reason + "); showing snapshots");
            }
        });
        // The Undetect Zone of the live pictures: fetched when maskId moves.
        self._loadLiveMask = function () {
            var s = self.webrtcInfo() || self.streamInfo();
            var id = (s && s.maskId) || "";
            if (id === self._liveMaskWanted) return;
            self._liveMaskWanted = id;
            // The grid is being realigned to a new flip/rotation: nothing
            // to load yet, and the video waits (webrtcShowing) until the
            // realigned grid's id comes.
            if (id.indexOf("pending:") === 0) return;
            if (!id) {
                self.liveMaskCells("");
                self._liveMaskLoaded("");
                return;
            }
            getFromPlugin("live_mask")
                .done(function (r) {
                    if (self._liveMaskWanted !== id) return;
                    if (r && r.id === id) {
                        self.liveMaskCells(r.cells || "");
                        self._liveMaskLoaded(id);
                    } else {
                        self._liveMaskWanted = "";   // moved on: the next poll asks again
                    }
                })
                .fail(function () {
                    if (self._liveMaskWanted === id) self._liveMaskWanted = "";
                });
        };
        self.webrtcInfo.subscribe(self._loadLiveMask);
        self.streamInfo.subscribe(self._loadLiveMask);
        // Box, video and mask sizes from the tab's width and the picture.
        self.layoutLiveVideo = function () {
            var box = document.getElementById("ai-video-box");
            var video = document.getElementById("ai-video");
            var canvas = document.getElementById("ai-video-mask");
            var wrap = document.getElementById("ai-image-wrap");
            if (!Live || !box || !video || !canvas || !wrap || !wrap.parentNode) return;
            var parent = wrap.parentNode, cs = window.getComputedStyle(parent);
            var avail = parent.clientWidth - (parseFloat(cs.paddingLeft) || 0)
                - (parseFloat(cs.paddingRight) || 0);
            if (!(avail > 0)) return;
            var s = self.webrtcInfo() || {};
            var g = Live.videoLayout({availWidth: avail,
                                      videoWidth: video.videoWidth,
                                      videoHeight: video.videoHeight,
                                      rotate90: !!s.rotate90,
                                      flipH: !!s.flipH, flipV: !!s.flipV});
            box.style.width = g.boxWidth + "px";
            box.style.height = g.boxHeight + "px";
            video.style.width = g.videoWidth + "px";
            video.style.height = g.videoHeight + "px";
            video.style.left = g.videoLeft + "px";
            video.style.top = g.videoTop + "px";
            video.style.transform = g.transform;
            var dpr = window.devicePixelRatio || 1;
            canvas.style.width = g.boxWidth + "px";
            canvas.style.height = g.boxHeight + "px";
            canvas.width = Math.round(g.boxWidth * dpr);
            canvas.height = Math.round(g.boxHeight * dpr);
            var ctx = canvas.getContext("2d");
            ctx.clearRect(0, 0, canvas.width, canvas.height);
            ctx.fillStyle = "#000";      // as apply_mask_to_image paints it
            Live.maskRuns(self.liveMaskCells(), g.content, dpr).forEach(function (r) {
                ctx.fillRect(r[0], r[1], r[2], r[3]);
            });
        };
        self._liveVideoShape = ko.pureComputed(function () {
            var s = self.webrtcInfo() || {};
            return [!!s.rotate90, !!s.flipH, !!s.flipV].join();
        });
        self._liveVideoShape.subscribe(function () { self.layoutLiveVideo(); });
        self.liveMaskCells.subscribe(function () {
            self.layoutLiveVideo();
            self.drawOverlay();
        });
        self.webrtcShowing.subscribe(function (on) { if (on) self.layoutLiveVideo(); });
        // Under the video the <img> asks for nothing, and between prints
        // only a /frame.jpg request refreshes the server's held camera
        // frame. Fetching the newest snapshot every few seconds keeps
        // that frame, and the browser's copy of it, recent, so the
        // snapshot that takes over when the video drops is seconds old,
        // not as old as the video session. Not under the direct video: its
        // own last picture stays until the next one (directStill).
        var LIVE_KEEP_FRESH_MS = 5000;
        self._keepFreshTimer = null;
        self.webrtcShowing.subscribe(function (on) {
            if (self._keepFreshTimer !== null) {
                clearInterval(self._keepFreshTimer);
                self._keepFreshTimer = null;
            }
            if (!on || self.isDirect() || typeof window.Image !== "function") return;
            self._keepFreshTimer = setInterval(function () {
                var url = self.aiImage();
                if (url) new window.Image().src = url;
            }, LIVE_KEEP_FRESH_MS);
        });

        // ---- Live stream ----
        // Chrome's <img> fires one load for an MJPEG stream's first frame
        // and nothing at all when the stream ends, also when it is cut
        // between frames or inside one. A stream that breaks (the gateway's
        // link to the board reconnects, the network drops, the camera
        // streamer restarts) would leave its last frame, or a blank
        // picture, until the page is reloaded.
        // A same-origin stream (the remote address, OctoPi's /webcam/) is
        // therefore read here with fetch(): each part is shown as it
        // arrives, and a stream that ends, fails or shows nothing for
        // LIVE_STALL_MS is opened again. A script may not read a
        // cross-origin one; that stays a plain <img>, opened again on an
        // error event or when /check answers again after failing.
        var LIVE_RETRY_MS = 2000, LIVE_RETRY_MAX_MS = 30000, LIVE_STALL_MS = 10000;
        self.liveFrame = ko.observable("");          // blob: URL of the newest part
        self.liveReopening = ko.observable(false);   // plain <img>: src cleared for a moment
        self._livePlain = ko.observable({});         // URLs the reader gave up on
        self._liveGen = 0;
        self._liveCtl = null;
        self._liveRetryDelay = LIVE_RETRY_MS;
        self._liveRetryTimer = null;
        self._liveStallTimer = null;
        self._liveStale = false;
        // The stream to show now: none while the tab or page is hidden.
        self._liveTarget = ko.pureComputed(function () {
            var s = self.streamInfo();
            return self.liveShowing() && self.pageVisible() && s && s.url
                && !self.directHolds() ? s.url : "";
        });
        self._liveCanRead = function (url) {
            if (typeof fetch !== "function" || typeof AbortController !== "function"
                    || typeof URL !== "function" || typeof Blob !== "function"
                    || !URL.createObjectURL || !window.location) return false;
            try {
                return new URL(url, window.location.href).origin === window.location.origin;
            } catch (e) {
                return false;
            }
        };
        // A plain function too: inside a _liveTarget notification the
        // computed below may not have caught up yet.
        self._liveReadable = function (url) {
            return !!url && !self._livePlain()[url] && self._liveCanRead(url);
        };
        self.liveReading = ko.pureComputed(function () {
            return self._liveReadable(self._liveTarget());
        });
        // The camera's own picture for the <img>: no zone in it, not turned.
        // "" for none, null for a plain stream that is being opened again.
        self._rawSrc = ko.pureComputed(function () {
            var s = self.streamInfo();
            if (!self.liveShowing() || !self.pageVisible() || !self._maskReady()) return "";
            if (self.directHolds()) return self.directStill();
            if (self.liveReading()) return self.liveFrame() || self.directStill();
            return self.liveReopening() ? null : s.url;
        });
        self.rawShowing = ko.pureComputed(function () {
            return !self.webrtcShowing() && !!self._rawSrc();
        });
        self.displaySrc = ko.computed(function () {
            // Under the playing WebRTC video the <img> loads nothing; the
            // newest snapshot URL is ready for the moment it stops.
            if (self.webrtcShowing()) return null;
            var raw = self._rawSrc();
            if (raw || raw === null) return raw;
            if (self.liveShowing() && !self.pageVisible() && !self.directHolds()) return "";
            // The snapshot stays until the first picture of the stream.
            return self.aiImage() || (self.liveShowing() && !self.directHolds() ? null : "");
        });
        self._setLiveFrame = function (url) {
            var old = self.liveFrame();
            self.liveFrame(url);
            if (old) URL.revokeObjectURL(old);
        };
        // Retires the attempt in progress: its late callbacks see a newer
        // generation and do nothing.
        self._retireLive = function () {
            self._liveGen++;
            if (self._liveStallTimer !== null) {
                clearTimeout(self._liveStallTimer);
                self._liveStallTimer = null;
            }
            if (self._liveCtl) {
                try { self._liveCtl.abort(); } catch (e) { /* already done */ }
                self._liveCtl = null;
            }
        };
        self._stopLive = function () {
            self._retireLive();
            if (self._liveRetryTimer !== null) {
                clearTimeout(self._liveRetryTimer);
                self._liveRetryTimer = null;
            }
            if (self.liveFrame()) self._setLiveFrame("");
        };
        self._armLiveStall = function (gen) {
            if (self._liveStallTimer !== null) clearTimeout(self._liveStallTimer);
            self._liveStallTimer = setTimeout(function () {
                self._liveStallTimer = null;
                self._liveEnded(gen, "showed nothing for " + LIVE_STALL_MS / 1000 + " s");
            }, LIVE_STALL_MS);
        };
        self._openLive = function (url) {
            if (!self._liveReadable(url)) return;
            self._retireLive();
            var gen = self._liveGen, ctl = new AbortController();
            self._liveCtl = ctl;
            self._armLiveStall(gen);
            fetch(url, {signal: ctl.signal, cache: "no-store", credentials: "same-origin"})
                .then(function (res) {
                    if (gen !== self._liveGen) return null;
                    var delim = res.ok && res.body
                        && multipartDelimiter(res.headers.get("Content-Type"));
                    if (!delim) {
                        // Answered, but not with a stream this can read (a
                        // single picture, say): the <img> gets it as it is.
                        if (res.ok) throw {plain: true, message: "not a multipart stream"};
                        throw new Error("HTTP " + res.status);
                    }
                    return self._pumpLive(res.body.getReader(), delim, gen);
                })
                .then(function () { self._liveEnded(gen, "ended"); },
                      function (err) { self._liveEnded(gen, (err && err.message) || "failed", err); });
        };
        self._pumpLive = function (reader, delim, gen) {
            var parts = new MultipartParts(delim);
            function step() {
                return reader.read().then(function (r) {
                    if (gen !== self._liveGen) {
                        try { reader.cancel(); } catch (e) { /* closed */ }
                        return null;
                    }
                    if (r.done) return null;
                    var got;
                    try {
                        got = parts.feed(r.value);
                    } catch (e) {
                        throw {plain: true, message: "stream does not parse: " + e.message};
                    }
                    if (got.length) {
                        // Only the newest part is worth decoding.
                        var last = got[got.length - 1];
                        self._setLiveFrame(URL.createObjectURL(
                            new Blob([last.body], {type: last.type})));
                        self._liveRetryDelay = LIVE_RETRY_MS;
                        self._armLiveStall(gen);
                        self.directStill("");
                        self._gatewayPicture();
                    }
                    return step();
                });
            }
            return step();
        };
        self._liveEnded = function (gen, why, err) {
            if (gen !== self._liveGen) return;
            var url = self._liveTarget();
            self._retireLive();
            if (err && err.plain && url) {
                console.log("PiNozCam: live view " + url + ": " + why + "; showing it as a plain picture");
                var plain = {}, had = self._livePlain();
                Object.keys(had).forEach(function (k) { plain[k] = had[k]; });
                plain[url] = true;
                self._livePlain(plain);      // liveReading turns false; displaySrc shows the URL
                self._setLiveFrame("");
                return;
            }
            console.log("PiNozCam: live stream " + why + "; opening it again in "
                        + self._liveRetryDelay / 1000 + " s");
            self._scheduleLiveRetry();
        };
        self._scheduleLiveRetry = function () {
            if (self._liveRetryTimer !== null) return;
            var wait = self._liveRetryDelay;
            self._liveRetryDelay = Math.min(wait * 2, LIVE_RETRY_MAX_MS);
            self._liveRetryTimer = setTimeout(function () {
                self._liveRetryTimer = null;
                self.reopenLive();
            }, wait);
        };
        // Opens the live stream again now, read or plain.
        self.reopenLive = function () {
            if (self._liveRetryTimer !== null) {
                clearTimeout(self._liveRetryTimer);
                self._liveRetryTimer = null;
            }
            var url = self._liveTarget();
            if (!url) return;
            if (self._liveReadable(url)) {
                self._openLive(url);
                return;
            }
            if (self.liveReopening()) return;
            self.liveReopening(true);        // src removed (no error event), then set again
            setTimeout(function () { self.liveReopening(false); }, 0);
        };
        self._liveTarget.subscribe(function (url) {
            self._stopLive();
            self._liveRetryDelay = LIVE_RETRY_MS;
            if (url) self._openLive(url);
        });
        // A plain <img> event about the live stream itself.
        self._liveEventIsCurrent = function (event) {
            var s = self.streamInfo(), url = self._eventSrc(event);
            return !!(s && s.url) && self.displaySrc() === s.url
                && url.slice(-s.url.length) === s.url;
        };
        self.frameBoxes = ko.observableArray([]);
        self.frameSeverity = ko.observable(null);
        self._lastFrameId = null;
        self._pendingFrame = null;
        self._displayedFrameId = null;
        self._lastGoodSrc = "";
        self._revertedOnce = false;

        // The camera's own picture is the one on screen until the <img> has
        // loaded the next: its zone goes with it, not before.
        self._rawLoaded = false;
        self.drawOverlay = function () {
            var img = document.getElementById("ai-image");
            var canvas = document.getElementById("ai-overlay");
            if (!img || !canvas) return;
            var w = img.clientWidth, h = img.clientHeight;
            if (!w || !h) return;
            canvas.width = w;
            canvas.height = h;
            var ctx = canvas.getContext("2d");
            if (self.rawShowing() || self._rawLoaded) {
                // The same zone as over the video; a snapshot has it already.
                if (!Live) return;
                ctx.fillStyle = "#000";
                Live.maskRuns(self.liveMaskCells(), {x: 0, y: 0, width: w, height: h}, 1)
                    .forEach(function (r) { ctx.fillRect(r[0], r[1], r[2], r[3]); });
                return;
            }
            if (self.liveShowing()) return;
            var boxes = self.frameBoxes();
            if (!boxes || !boxes.length) return;
            var sev = self.frameSeverity();
            var color = sev > 0.66 ? "red" : (sev > 0.33 ? "yellow" : "green");
            ctx.strokeStyle = color;
            ctx.fillStyle = color;
            ctx.lineWidth = 2;
            ctx.font = "14px sans-serif";
            boxes.forEach(function (b) {
                var x1 = b[0] * w, y1 = b[1] * h;
                var x2 = b[2] * w, y2 = b[3] * h;
                ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
                if (typeof b[4] === "number") {
                    ctx.fillText(b[4].toFixed(2), Math.max(0, x1),
                                 y1 > 16 ? y1 - 4 : y2 + 14);
                }
            });
        };
        self.liveShowing.subscribe(self.drawOverlay);
        self.rawShowing.subscribe(function (on) { if (on) self.drawOverlay(); });

        var AI_FLASH_MS = 3000;
        self._cancelFlash = function () {
            self._flashFrameId = null;
            self.aiFlashActive(false);
            if (self._flashTimer !== null) {
                clearTimeout(self._flashTimer);
                self._flashTimer = null;
            }
        };
        self._flashFrameId = null;
        self._noteAnalysis = function (r) {
            // The snapshot stays the alert frame longer than the flash, until
            // the next check.
            self.alertFrameShown(r.frameKind === "analysis" && r.alarming === true);
            if (!self.alertFrameShown()) return;
            // Keep flash suppression bound to the currently loaded frame id.
            if (r.frameId && r.frameId === self._flashFrameId) return;
            self._flashFrameId = r.frameId;
            self.aiFlashActive(true);
            if (self._flashTimer !== null) {
                clearTimeout(self._flashTimer);
            }
            self._flashTimer = setTimeout(function () {
                self._flashTimer = null;
                self.aiFlashActive(false);
            }, AI_FLASH_MS);
        };

        self._eventSrc = function (event) {
            var t = event && (event.currentTarget || event.target);
            return (t && (t.currentSrc || t.src)) || "";
        };
        self._eventIsCurrent = function (event) {
            var expected = self.aiImage() || "";
            var url = self._eventSrc(event);
            return !!expected
                && url.slice(-expected.length) === expected;
        };
        self._onFrameLoad = function (event) {
            self._rawLoaded = self.rawShowing();
            if (self.liveShowing() && !self.liveReading() && self._liveEventIsCurrent(event)) {
                self._liveRetryDelay = LIVE_RETRY_MS;
            }
            if (!self.liveShowing()) {
                if (!self._eventIsCurrent(event)) return;
                var url = self.aiImage() || "";
                var m = url.match(/[?&]fid=([^&#]+)/);
                var fid = m ? decodeURIComponent(m[1]) : null;
                // The picture already on screen loaded again: the revert
                // after a newer fid missed. Its boxes are still its own.
                var same = fid !== null && fid === self._displayedFrameId;
                self._displayedFrameId = fid;
                self._lastGoodSrc = url;
                var p = self._pendingFrame;
                if (p && p.id === fid) {
                    self.frameBoxes(p.boxes);
                    self.frameSeverity(p.severity);
                } else if (!same) {
                    self.frameBoxes([]);
                    self.frameSeverity(null);
                }
            }
            self.drawOverlay();
        };
        self._onFrameError = function (event) {
            if (self.liveShowing()) {
                if (!self.liveReading() && self._liveEventIsCurrent(event)) {
                    self._scheduleLiveRetry();
                }
                return;
            }
            if (!self._eventIsCurrent(event)) return;
            var st = self.streamInfo();
            if (self.aiFlashActive() && ((st && st.url) || self.webrtcPlaying())) {
                self._cancelFlash();
                return;
            }
            if (self._lastGoodSrc && !self._revertedOnce
                    && self.aiImage() !== self._lastGoodSrc) {
                self._revertedOnce = true;
                self._lastFrameId = self._displayedFrameId;
                self.aiImage(self._lastGoodSrc);
            } else {
                self._lastFrameId = null;
                self._pendingFrame = null;
                self.aiImage("");
            }
        };

        self.aiOn = ko.observable(false);
        self.aiState = ko.observable("idle");
        self.telegramState = ko.observable("unconfigured");
        self.armed = ko.observable(false);
        // [seconds left, seconds in all] while the warm-up fills the Black
        // Box, or null.
        self.warmUp = ko.observable(null);
        var warmUpClock = new Countdown(self.warmUp);
        self.telegramOn = ko.observable(false);
        self.cpuTemperature = ko.observable(0);
        self.failureCount = ko.observable(0);
        self.windowFrames = ko.observable(0);
        self.countTime = ko.observable(120);
        self.ratio = ko.observable(null);
        self.ratioAct = ko.observable(0.3);
        self.inferenceMs = ko.observable(null);
        self.videoMemoryTooLarge = ko.observable(false);
        self.detectionInterval = ko.observable(0);
        self.cores = ko.observable(null);
        self.totalCores = ko.observable(null);
        self.affinityPoolCores = ko.observable(null);
        self.heterogeneousCpu = ko.observable(false);
        // The CPU plan in use (/check scoreCpus, affinityMode).
        self.scoreCpus = ko.observable("");
        self.affinityMode = ko.observable("");
        // Set while the daemon runs on other CPUs than the plan's.
        self.affinityProblem = ko.observable("");
        // Set while Python decodes the camera's pictures: why.
        self.pythonPictures = ko.observable("");
        self.backendKind = ko.observable("");
        self.backendError = ko.observable("");
        // {from, label, to, reason} when auto mode gave up on an
        // accelerator and runs on the CPU; null otherwise.
        self.backendFallback = ko.observable(null);
        // The board has an NPU that is not used: why, and what happens now.
        self.acceleratorNote = ko.observable("");
        // {message, detail, reasons: [{backend, label, reason}]} when no
        // backend passed its start ("AI cannot start"); null otherwise.
        self.aiUnavailable = ko.observable(null);
        self.aiUnavailableNote = ko.pureComputed(function () {
            var u = self.aiUnavailable();
            if (!u) return "";
            return (u.message || "AI cannot start")
                + ": print failure detection is OFF."
                + (u.detail ? " " + u.detail : "");
        });
        // When backendError is the "AI cannot start" error itself, the note
        // above says it once. Any other error (a later failure of the same
        // run, a new backend's own error) is shown beside the note.
        self.backendErrorShown = ko.pureComputed(function () {
            var u = self.aiUnavailable(), err = self.backendError() || "";
            if (u && err.indexOf(u.message || "AI cannot start") === 0) {
                return "";
            }
            return err;
        });
        self.backendFallbackNote = ko.pureComputed(function () {
            var fb = self.backendFallback();
            // "Runs on the CPU" is wrong once the CPU has failed too.
            if (!fb || self.aiUnavailable()) return "";
            return "Detection runs on the CPU, not on the " + (fb.label || fb.from)
                + (fb.reason ? ": " + fb.reason : ".");
        });
        self.maskWarning = ko.observable("");
        self.cameraWarning = ko.observable("");
        self.evidence = ko.observableArray([]);

        function clamp01(x) { return Math.max(0, Math.min(1, x)); }

        var AI_LABEL = {
            disabled: "AI disabled",
            idle: "AI not started",
            starting: "AI starting",
            warming: "AI warming up",
            watching: "AI watching",
            unavailable: "AI cannot start"
        };
        var AI_CLASS = {
            disabled: "chip-off",
            idle: "chip-off",
            starting: "chip-warm",
            warming: "chip-warm",
            watching: "chip-on",
            unavailable: "chip-hot"
        };
        self.aiChipText = ko.computed(function () {
            return AI_LABEL[self.aiState()] || "AI not started";
        });
        self.aiChipClass = ko.computed(function () {
            return "chip " + (AI_CLASS[self.aiState()] || "chip-off");
        });
        // An administrator's click on the Telegram, Discord, webhook or remote
        // chip opens that feature's settings. Switching happens only there,
        // with its checkbox and Save: a chip that switches on a click is too
        // easy to hit by accident. Settings are administrator-only, so the
        // click is too. isAdmin is an observable; access.permissions.* are
        // plain properties registered only once the server connects. A
        // computed that reads one before that records no dependency and
        // stays false for good.
        self.canSwitch = ko.pureComputed(function () {
            return !!self.loginState.isAdmin();
        });
        var OPEN_HINT = " -- click to open its settings";
        // The switches as the server last reported them; a change made
        // elsewhere (auto-off, a chat command, another browser) is copied into
        // the settings form so a later Save does not undo it. A box the user
        // has changed and not saved yet is left as they set it. Returns whether
        // OctoPrint has to read the settings again. It has not when the server
        // reports the switch that a running Save of this page sent: the answer
        // to the Save is a new reading.
        function syncSwitch(value, current, edited, key) {
            if (typeof value !== "boolean" || current() === value) return false;
            if (edited() === current()) edited(value);
            current(value);
            var stored = self.settingsViewModel.settings.plugins.pinozcam[key];
            var saving = self.settingsViewModel.sending() && stored() === value;
            stored(value);
            return !saving;
        }
        // Whether a reading of the server came before `last`, an earlier one.
        // The server's clock starts again with OctoPrint: another `boot`.
        function older(reading, last) {
            return reading.boot === last.boot && reading.at < last.at;
        }
        // From /check and from pushes; only a newer reading than the last
        // one applied may change the form. Every change pushes afterwards,
        // so the last word is always the server's current one.
        self._switchesAt = {at: 0};
        self._setSwitches = function (sw) {
            if (!sw || typeof sw.at !== "number" || older(sw, self._switchesAt)) return;
            self._switchesAt = {at: sw.at, boot: sw.boot};
            var on = sw.enabled || {};
            var telegram = syncSwitch(on.telegram, self.currentEnableTelegram,
                                      self.newEnableTelegram, "enableTelegram");
            var discord = syncSwitch(on.discord, self.currentEnableDiscord,
                                     self.newEnableDiscord, "enableDiscord");
            var webhook = syncSwitch(on.webhook, self.currentEnableWebhook,
                                     self.newEnableWebhook, "enableWebhook");
            var gateway = syncSwitch(on.remote, self.currentEnableRemote,
                                     self.newEnableRemote, "enableRemote");
            // OctoPrint's Save sends only what differs from its last reading.
            // Without a new one it would not send a switch that the user sets
            // back to the old value. true: OctoPrint keeps its own edits.
            if (telegram || discord || webhook || gateway) self.settingsViewModel.requestData(true);
        };

        self.discordStatus = ko.observable("UNSET");
        self.discordChipText = ko.computed(function () {
            var s = self.discordStatus();
            if (s === "ON") return "on";
            if (s === "MUTED") return "muted";
            if (s === "FAILED") return "failed";
            if (s === "CONNECTING") return "connecting";
            if (s === "OFF") return "off";
            return "not set";
        });
        self.discordChipClass = ko.computed(function () {
            var s = self.discordStatus();
            var click = self.canSwitch() ? " chip-click" : "";
            if (s === "ON") return "chip chip-on" + click;
            if (s === "FAILED") return "chip chip-hot" + click;
            if (s === "MUTED" || s === "CONNECTING") return "chip chip-warm" + click;
            return "chip chip-off" + click;
        });
        self.discordChipTitle = ko.computed(function () {
            var s = self.discordStatus();
            var hint = self.canSwitch() ? OPEN_HINT : "";
            if (s === "UNSET") return "Discord monitoring and alerts: not set up" + hint;
            return "Discord monitoring and alerts" + hint;
        });
        self.discordChipClick = function () {
            self.openSettingsAt("notify", "pinozcam-section-discord");
        };

        // A webhook only sends, so nothing connects. ERROR: the last message
        // failed. The chip is hidden while no address is set (UNSET).
        self.webhookStatus = ko.observable("UNSET");
        var WEBHOOK_LABEL = {OFF: "off", ON: "on", MUTED: "muted", ERROR: "failed"};
        var WEBHOOK_CLASS = {OFF: "chip-off", ON: "chip-on", MUTED: "chip-warm",
                             ERROR: "chip-hot"};
        self.webhookChipText = ko.computed(function () {
            return WEBHOOK_LABEL[self.webhookStatus()] || "not set";
        });
        self.webhookChipClass = ko.computed(function () {
            return "chip " + (WEBHOOK_CLASS[self.webhookStatus()] || "chip-off")
                + (self.canSwitch() ? " chip-click" : "");
        });
        self.webhookChipTitle = ko.computed(function () {
            var failed = self.webhookStatus() === "ERROR";
            return "Custom Webhook alerts" + (failed ? ": the last message failed" : "")
                + (self.canSwitch() ? OPEN_HINT : "");
        });
        self.webhookChipClick = function () {
            self.openSettingsAt("notify", "pinozcam-section-webhook");
        };

        // Browsers that get notifications (octoprint_pinozcam/browser_push.py).
        // Off with remote access; the chip is hidden without a device (UNSET).
        self.pushChipText = ko.computed(function () {
            return WEBHOOK_LABEL[self.pushStatus()] || "not set";
        });
        self.pushChipClass = ko.computed(function () {
            return "chip " + (WEBHOOK_CLASS[self.pushStatus()] || "chip-off")
                + (self.canSwitch() ? " chip-click" : "");
        });
        self.pushChipTitle = ko.computed(function () {
            var s = self.pushStatus();
            return "Browser notifications"
                + (s === "ERROR" ? ": the last one failed"
                    : s === "OFF" ? ": remote access is off" : "")
                + (self.canSwitch() ? OPEN_HINT : "");
        });
        self.pushChipClick = function () {
            self.openSettingsAt("notify", "pinozcam-section-push");
        };

        function tester(url, busy, result, okFlag, badFlag, draft, memoryFlag) {
            return function () {
                if (busy()) return;
                busy(true);
                okFlag(false);
                badFlag(false);
                if (memoryFlag) memoryFlag(false);
                result("");
                var body = {};
                Object.keys(draft || {}).forEach(function (key) {
                    var value = ko.unwrap(draft[key]);
                    if (typeof value === "function") {
                        throw new Error("tester(): '" + key + "' must be a "
                            + "ko observable, not a function returning one");
                    }
                    body[key] = value === undefined || value === null
                        ? "" : String(value);
                });
                $.ajax({url: url, type: "POST", dataType: "json",
                        contentType: "application/json",
                        data: JSON.stringify(body)})
                    .done(function (r) {
                        result(r.message || "");
                        // A Speed Test that measured the CPU fallback is not
                        // a pass for the accelerator the user chose.
                        okFlag(r.ok === true && !r.fallback);
                        badFlag(r.ok === false || !!r.fallback);
                        if (memoryFlag) {
                            memoryFlag(r.ok === true && !!r.videoMemoryTooLarge);
                        }
                    })
                    .fail(function (xhr) {
                        // A refusal (400 bad draft, 409 busy) says why.
                        var reply = xhr.responseJSON;
                        result((reply && reply.message)
                               || "Request failed (HTTP " + (xhr.status || 0)
                               + "). The plugin did not answer.");
                        badFlag(true);
                    })
                    .always(function () { busy(false); });
            };
        }

        self.testSnapshotBusy = ko.observable(false);
        self.testSnapshotResult = ko.observable("");
        self.testSnapshotOk = ko.observable(false);
        self.testSnapshotBad = ko.observable(false);
        self.testSnapshot = tester("plugin/pinozcam/test_snapshot",
                                   self.testSnapshotBusy,
                                   self.testSnapshotResult,
                                   self.testSnapshotOk, self.testSnapshotBad,
                                   {customSnapshotURL:
                                        self.newCustomSnapshotURL});

        self.testInferenceBusy = ko.observable(false);
        self.testInferenceResult = ko.observable("");
        self.testInferenceOk = ko.observable(false);
        self.testInferenceBad = ko.observable(false);
        self.testInferenceMemory = ko.observable(false);
        self.testInferenceLabel = ko.observable("Test");
        self.testInference = tester("plugin/pinozcam/test_inference",
                                    self.testInferenceBusy,
                                    self.testInferenceResult,
                                    self.testInferenceOk,
                                    self.testInferenceBad,
                                    {cpuSpeedControl:
                                         self.newCpuSpeedControl,
                                     aiBackend: self.newAiBackend},
                                    self.testInferenceMemory);

        self.testTelegramBusy = ko.observable(false);
        self.testTelegramResult = ko.observable("");
        self.testTelegramOk = ko.observable(false);
        self.testTelegramBad = ko.observable(false);
        self.testTelegramLabel = ko.observable("Test Telegram connection");
        self.testTelegram = tester(
            "plugin/pinozcam/test_notify?channel=telegram",
            self.testTelegramBusy, self.testTelegramResult,
            self.testTelegramOk, self.testTelegramBad,
            {telegramBotToken: self.newTelegramBotToken,
             telegramChatID: self.newTelegramChatId,
             customSnapshotURL: self.newCustomSnapshotURL});

        self.testDiscordBusy = ko.observable(false);
        self.testDiscordResult = ko.observable("");
        self.testDiscordOk = ko.observable(false);
        self.testDiscordBad = ko.observable(false);
        self.testDiscordLabel = ko.observable("Test Discord connection");
        self.testDiscord = tester(
            "plugin/pinozcam/test_notify?channel=discord",
            self.testDiscordBusy, self.testDiscordResult,
            self.testDiscordOk, self.testDiscordBad,
            {discordBotToken: self.newDiscordBotToken,
             discordChannelID: self.newDiscordChannelID,
             customSnapshotURL: self.newCustomSnapshotURL});

        self.testWebhookBusy = ko.observable(false);
        self.testWebhookResult = ko.observable("");
        self.testWebhookOk = ko.observable(false);
        self.testWebhookBad = ko.observable(false);
        self.testWebhookLabel = ko.observable("Test webhook");
        self.testWebhook = tester(
            "plugin/pinozcam/test_notify?channel=webhook",
            self.testWebhookBusy, self.testWebhookResult,
            self.testWebhookOk, self.testWebhookBad,
            {webhookURL: self.newWebhookURL,
             webhookPicture: self.newWebhookPicture,
             webhookPictureLink: self.newWebhookPictureLink,
             customSnapshotURL: self.newCustomSnapshotURL});

        // The PiNozCam tab's remote-access chip (remote_fixed.py's state,
        // pushed on change and in /check). The Remote Access settings
        // themselves -- Gateway, Credentials, Test, addresses, QR code,
        // usage -- are in pinozcam_remote.js (TypeScript sources in
        // remote_gateway/settings/src), which OctoPrint loads before this
        // file; attachRemoteSettings adds them to this view model.
        var remote = typeof PinozcamRemote !== "undefined"
            ? PinozcamRemote.attachRemoteSettings(self, {
                ko: ko,
                $: $,
                setTimeout: function (f, ms) { return setTimeout(f, ms); },
                clearTimeout: function (id) { clearTimeout(id); },
                // "Copied" is a quick confirmation; anything else stays
                // for PNotify's usual time.
                notify: function (title, text, type) {
                    var options = {title: title, text: text, type: type, text_escape: true};
                    if (type === "success") options.delay = 1500;
                    new PNotify(options);
                },
                qrcode: typeof qrcode === "function" ? qrcode : null,
                window: typeof window !== "undefined" ? window : null,
                document: typeof document !== "undefined" ? document : null
            })
            : null;
        // The devices that get notifications, in the same script.
        var push = remote && PinozcamRemote.attachPush && typeof window !== "undefined"
            ? PinozcamRemote.attachPush(self, {ko: ko, $: $, get: getFromPlugin, window: window})
            : null;
        // A new password ends every login, but no notification of a device.
        self.pushLookAtDevices = ko.pureComputed(function () {
            var op = remote && self.remoteRegisterOp();
            return !!op && !op.running && !op.error && self.pushStatus() !== "UNSET";
        });
        function notifyTabInView() {
            if (push && self.canSwitch() && $("#pinozcam_pane_notify").is(":visible")) push.shown();
        }
        self.remoteState = ko.observable(null);   // pushed on change; /check too
        self._remoteAt = {at: 0};
        // A poll answered before a push can arrive after it: keep the newer.
        self._setRemoteState = function (s) {
            if (s && s.at) {
                if (older(s, self._remoteAt)) return;
                self._remoteAt = {at: s.at, boot: s.boot};
            }
            self.remoteState(s || null);
        };
        self.onDataUpdaterPluginMessage = function (plugin, data) {
            if (plugin !== "pinozcam" || !data) return;
            if (remote && remote.onMessage(data)) return;
            if (data.type === "remote") self._setRemoteState(data.remote);
            if (data.type === "switches") self._setSwitches(data.switches);
        };
        function remoteLabel(c) {
            return c.name + (c.device ? " · " + c.device : "");
        }

        function clockTime(seconds) {
            var d = new Date(seconds * 1000);
            return ("0" + d.getHours()).slice(-2) + ":"
                + ("0" + d.getMinutes()).slice(-2);
        }

        // not set (no address yet), off (the board confirmed it), closing
        // (switched off, not confirmed yet), error (the board could not be
        // told), connecting (switched on, link not up yet), offline (the
        // board is not running), ready (nobody logged in), or who is.
        function remoteOffState(s) {
            if (s.controlProblem) return "error";
            return s.offConfirmed ? "off" : "closing";
        }
        self.remoteChipText = ko.computed(function () {
            var s = self.remoteState();
            if (!s || !s.setup) return "not set";
            if (!s.enabled) return remoteOffState(s);
            if (s.gateway === "connected") {
                if (!s.client) return "ready";
                return remoteLabel(s.client) + (s.count > 1 ? " +" + (s.count - 1) : "");
            }
            return s.gateway === "connecting" ? "connecting" : "offline";
        });
        self.remoteChipClass = ko.computed(function () {
            var s = self.remoteState();
            var click = self.canSwitch() ? " chip-click" : "";
            if (!s || !s.setup) return "chip chip-off" + click;
            if (!s.enabled) {
                return "chip " + {off: "chip-off", closing: "chip-warm", error: "chip-hot"}[
                    remoteOffState(s)] + click;
            }
            if (s.gateway === "connected") {
                return "chip " + (s.client ? "chip-live" : "chip-on") + click;
            }
            return "chip " + (s.gateway === "connecting" ? "chip-warm" : "chip-hot") + click;
        });
        self.remoteChipTitle = ko.computed(function () {
            var s = self.remoteState();
            var hint = self.canSwitch() ? OPEN_HINT : "";
            if (!s || !s.setup) return "Remote access: not set up" + hint;
            var retry = self.canSwitch() ? " -- click to open its settings and save the switch again" : "";
            if (!s.enabled && remoteOffState(s) === "error") {
                return "Remote access is switched off in the settings, but the board could not be "
                    + "told (" + s.controlProblem + "). It may still be reachable." + retry;
            }
            if (!s.enabled && remoteOffState(s) === "closing") {
                return "Remote access is switched off; waiting for the board to report that it "
                    + "has disconnected. If this stays, it did not get the switch or is not "
                    + "reporting, and may still be reachable." + retry;
            }
            if (!s.enabled) return "Remote access is off" + hint;
            if (s.gateway !== "connected") {
                return (s.gateway === "connecting" ? "Remote access is connecting"
                        : "Remote access is on, but the board is not running") + hint;
            }
            if (!s.clients || !s.clients.length) {
                return "Remote access is ready; no one is logged in through the address" + hint;
            }
            return "Remote access, logged in now:\n" + s.clients.map(function (c) {
                return remoteLabel(c) + " (since " + clockTime(c.since) + ")";
            }).join("\n") + (self.canSwitch() ? "\nClick to open its settings" : "");
        });
        self.remoteChipClick = function () {
            self.openSettingsAt("remote");
        };

        // The answer of a Test button belongs to the visit it was pressed in:
        // the next one starts without it (Remote Access does the same in
        // dialogOpened). One that still runs stays, its answer comes while
        // the user looks.
        var TESTS = ["testSnapshot", "testInference", "testTelegram",
                     "testDiscord", "testWebhook"];
        // OctoPrint closes the settings when the answer to Save comes. If the
        // user closed them before that, as can happen on a slow board, this
        // second closing leaves a dialog behind without its smallest height,
        // and the next opening shows a window 30 px high. Runs before the
        // dialog is laid out; same height as OctoPrint's own show().
        self._repairSettingsDialog = function () {
            var modal = window.jQuery && window.jQuery("#settings_dialog").data("modal");
            if (!modal || !modal.options || modal.options.minHeight) return;
            modal.options.minHeight = function () {
                return Math.max(window.jQuery.fn.modal.defaults.maxHeight() - 80, 250);
            };
        };
        self.onSettingsShown = function () {
            self._repairSettingsDialog();
            TESTS.forEach(function (name) {
                if (self[name + "Busy"]()) return;
                self[name + "Result"]("");
                self[name + "Ok"](false);
                self[name + "Bad"](false);
            });
            if (remote) remote.dialogOpened();
        };
        // Closed without Save: the edits are dropped, or a later Save would
        // send them. After a Save the stored values are the edits. When the
        // Save was refused OctoPrint closes its dialog all the same: the user
        // still has to correct the values, so they stay for the next visit.
        self._saveRefused = false;
        // Only OctoPrint closes the dialog while it takes in an answer. The
        // user who closes it after a refusal drops the edits, for example
        // after the save of another page.
        self._onSettingsDialogHide = function (e) {
            if (e.target.id === "settings_dialog" && !self.settingsViewModel.receiving()) {
                self._saveRefused = false;
            }
        };
        self.onSettingsHidden = function () {
            self.showTelegramBotToken(false);
            self.showDiscordBotToken(false);
            self.showWebhookURL(false);
            if (!self._saveRefused) self._dropEdits();
            self._saveRefused = false;
            if (remote) remote.dialogClosed();
        };
        // onSettingsShown runs before the dialog is visible, and reopening
        // it on the Remote Access tab fires no tab event: look again once
        // the dialog is shown, and when PiNozCam is picked in its menu.
        self._onSettingsDialogShown = function (e) {
            if (e.target.id === "settings_dialog" && self.canSwitch()) self.refreshBackends();
            if (e.target.id === "settings_dialog" && remote && self._remoteTabInView()) {
                self.onRemoteTabShown();
            }
            if (e.target.id === "settings_dialog") notifyTabInView();
        };
        self._onPluginPageShown = function () {
            self.refreshBackends();
            if (remote && self._remoteTabInView()) self.onRemoteTabShown();
            notifyTabInView();
        };
        var TG_LABEL = {unconfigured: "not set",
                        off: "off",
                        failed: "failed",
                        starting: "connecting",
                        muted: "muted",
                        on: "on"};
        var TG_CLASS = {unconfigured: "chip-off",
                        off: "chip-off",
                        failed: "chip-hot",
                        starting: "chip-warm",
                        muted: "chip-warm",
                        on: "chip-on"};
        self.telegramChipText = ko.computed(function () {
            return TG_LABEL[self.telegramState()] || "Telegram not enabled";
        });
        self.telegramChipClass = ko.computed(function () {
            var s = self.telegramState();
            return "chip " + (TG_CLASS[s] || "chip-off")
                + (self.canSwitch() ? " chip-click" : "");
        });
        self.telegramChipTitle = ko.computed(function () {
            var s = self.telegramState();
            var hint = self.canSwitch() ? OPEN_HINT : "";
            if (s === "unconfigured") return "Telegram monitoring and alerts: not set up" + hint;
            return "Telegram monitoring and alerts" + hint;
        });
        self.telegramChipClick = function () {
            self.openSettingsAt("notify", "pinozcam-section-telegram");
        };
        self.tempChipText = ko.computed(function () {
            var t = self.cpuTemperature();
            return t ? t + "\u00b0C" : "temp n/a";
        });
        self.tempChipClass = ko.computed(function () {
            return "chip" + (self.cpuTemperature() >= 80 ? " chip-hot" : "");
        });

        // ---- the failure-ratio bar. While the warm-up fills the Black Box it
        // is a green countdown with the time in its middle: full at first,
        // empty at the end. Then it is red, and as long as the ratio.
        self.gaugeFraction = ko.computed(function () {
            var w = self.warmUp();
            if (w) return clamp01(w[0] / w[1]);
            var act = self.ratioAct() || 0.3;
            return clamp01(self.ratio() === null ? 0 : self.ratio() / act);
        });
        self.gaugeWidth = ko.computed(function () {
            return (self.gaugeFraction() * 100).toFixed(1) + "%";
        });
        self.gaugeClass = ko.computed(function () {
            return self.warmUp() ? "gauge-fill gauge-wait" : "gauge-fill";
        });
        self.gaugeClock = ko.computed(function () {
            return self.warmUp() ? clockText(self.warmUp()[0]) : "";
        });
        self.actMarkStyle = ko.computed(function () {
            return { left: "100%", display: self.warmUp() ? "none" : "" };
        });
        self.gaugeValue = ko.computed(function () {
            var w = self.warmUp();
            if (w) {
                // A long Black Box is not full when the warm-up is over.
                return w[1] < self.countTime() ? "warming up"
                                               : "filling the Black Box";
            }
            if (self.ratio() === null) {
                return "no data yet";
            }
            return self.ratio().toFixed(2) + " / " + self.ratioAct().toFixed(2);
        });

        self.gaugeDetail = ko.computed(function () {
            if (self.ratio() === null) {
                return self.aiOn()
                    ? "collecting the first pictures before it decides"
                    : "detection starts when a print does";
            }
            var text = self.failureCount() + " of " + self.windowFrames()
                     + " pictures with a failure";
            if (self.warmUp()) {
                return text + " so far (ratio " + self.ratio().toFixed(2) + ")";
            }
            text += " (last " + self.countTime() + "s)";
            if (!self.armed()) text += "  \u00b7  still warming up";
            return text;
        });

        self.gaugeLabel = ko.computed(function () {
            return self.gaugeValue() + "  \u00b7  " + self.gaugeDetail();
        });

        self.rateDetail = ko.computed(function () {
            var u = self.aiUnavailable();
            if (u) {
                var failed = (u.reasons || []).map(function (r) {
                    return r.label || r.backend;
                });
                return (u.message || "AI cannot start") + (failed.length
                    ? " (" + failed.join(" and ") + " failed)" : "");
            }
            var ms = self.inferenceMs();
            if (!ms) return "";
            var backendLabels = {
                cpu: "CPU \u00b7 XNNPACK",
                rknn: "NPU \u00b7 RKNN",
                awnn: "NPU \u00b7 VIPLite",
                bpu: "NPU \u00b7 D-Robotics BPU",
                acl: "NPU \u00b7 Ascend CANN",
                vulkan: "GPU \u00b7 Vulkan",
                coreml: "Neural Engine \u00b7 CoreML"
            };
            var kind = self.backendKind();
            var fb = self.backendFallback();
            var parts = [];
            if (backendLabels[kind]) {
                parts.push(backendLabels[kind] + (fb
                    ? " (fallback: " + (fb.label || fb.from) + " failed)"
                    : ""));
            }
            parts.push(ms + " ms per check");
            // On an NPU or a GPU the cores say nothing about the speed.
            if (self.cores() && (!kind || kind === "cpu")) parts.push(coresText());
            if (self.affinityProblem()) {
                parts.push("AI " + self.affinityProblem());
            }
            if (self.affinityMode() === "unavailable") {
                parts.push("CPU affinity unavailable");
            }
            if (self.pythonPictures()) {
                parts.push("pictures decoded in Python: "
                           + self.pythonPictures());
            }
            return parts.join("  \u00b7  ");
        });
        // Beside the time only: without one there is nothing to explain.
        self.memoryNote = ko.computed(function () {
            return self.videoMemoryTooLarge() && !!self.inferenceMs()
                && !self.aiUnavailable();
        });
        function coresText() {
            return self.cores() + "/" + (self.affinityPoolCores() || self.totalCores())
                + (self.heterogeneousCpu() ? " performance cores" : " cores");
        }
        // Which CPU cores do what: for a bug report, not for every day, so
        // only under the mouse.
        self.rateTitle = ko.computed(function () {
            var lines = [];
            if (self.cores()) lines.push("AI program: " + coresText() + " of the CPU");
            if (self.scoreCpus()) {
                lines.push("Sharpness filter: CPU " + self.scoreCpus()
                    + (self.affinityMode() === "shared-single-core" ? ", shared with the AI" : ""));
            }
            return lines.join("\n");
        });

        self.hasEvidence = ko.computed(function () {
            return self.evidence().length > 0;
        });

        self.openEvidence = function (item) {
            var w = window.open("");
            if (!w) return;
            var doc = w.document;
            var body = doc.body;
            if (!body) {
                body = doc.createElement("body");
                doc.documentElement.appendChild(body);
            }
            body.textContent = "";
            body.style.margin = "0";
            var img = doc.createElement("img");
            img.src = item.image();
            img.style.maxWidth = "100%";
            body.appendChild(img);
        };

        self.maskEditor = ko.observable(null);
        self.maskTool = ko.observable("brush");
        self.brushCells = ko.observable(3);
        self.maskCoverage = ko.observable("0.0%");
        self.maskStatus = ko.observable("");
        self.maskSaving = ko.observable(false);
        self.canUndo = ko.observable(false);
        self.canRedo = ko.observable(false);

        self.maskGridSize = ko.observable(128);
        self.draftMaskImageData = ko.observable("");

        self.onMaskStatus = function (editor) {
            self.maskCoverage(editor.coverage().toFixed(1) + "%");
            self.canUndo(editor.undoStack.length > 0);
            self.canRedo(editor.redoStack.length > 0);
            self.maskStatus(editor.background
                ? editor.canvas.width + "x" + editor.canvas.height
                  + " editing view, " + editor.grid + "x" + editor.grid
                  + " mask grid"
                : "No camera -- drawing on a placeholder");
        };

        self.pickTool = function (tool) {
            self.maskTool(tool);
            if (self.maskEditor()) self.maskEditor().setTool(tool);
        };
        self.brushSmaller = function () {
            self.brushCells(Math.max(1, self.brushCells() - 2));
            if (self.maskEditor()) self.maskEditor().setBrush(self.brushCells());
        };
        self.brushBigger = function () {
            self.brushCells(Math.min(31, self.brushCells() + 2));
            if (self.maskEditor()) self.maskEditor().setBrush(self.brushCells());
        };
        self.maskUndo = function () { if (self.maskEditor()) self.maskEditor().undo(); };
        self.maskRedo = function () { if (self.maskEditor()) self.maskEditor().redo(); };
        self.maskClear = function () { if (self.maskEditor()) self.maskEditor().clear(); };

        self.openSettings = function () {
            self.settingsViewModel.show("#settings_plugin_pinozcam");
        };

        // PiNozCam's settings on one tab, scrolled to `anchor` (an element
        // id) once the dialog is up. The tab is picked first: the panes are
        // in the page even while the dialog is closed, and reopening the
        // dialog keeps whichever tab was last shown.
        self.openSettingsAt = function (pane, anchor) {
            if (!self.canSwitch()) return;
            var link = document.querySelector('a[href="#pinozcam_pane_' + pane + '"]');
            if (link && window.jQuery && window.jQuery(link).tab) window.jQuery(link).tab("show");
            if (anchor && window.jQuery) {
                // Tabs inside the dialog fire "shown" too and it bubbles up
                // here; wait for the dialog's own.
                var dialog = window.jQuery("#settings_dialog");
                var onShown = function (e) {
                    if (e.target.id !== "settings_dialog") return;
                    dialog.off("shown", onShown);
                    var el = document.getElementById(anchor);
                    if (el && el.scrollIntoView) el.scrollIntoView({block: "start"});
                };
                dialog.on("shown", onShown);
            }
            self.openSettings();
        };

        self.openMaskDialog = function () {
            var dialog = document.getElementById("mask-dialog");
            if (!dialog) return;
            self.draftMaskImageData(self.currentMaskImageData());
            self.maskStatus("Loading the camera picture...");
            dialog.showModal();
            var editor = self.maskEditor();
            if (editor) {
                editor.undoStack.length = 0;
                editor.redoStack.length = 0;
                editor.setMask(self.currentMaskImageData());
                editor.setTool(self.maskTool());
                editor.setBrush(self.brushCells());
                // The user can already paint while the picture comes.
                editor.loadBackground(function () {
                    editor.setMask(self.draftMaskImageData());
                });
            }
        };
        // The zone alone: the form may hold edits that the user has not saved.
        // The dialog stays open until it is saved, so a failure loses no paint.
        self.saveMask = function () {
            if (self.maskSaving()) return;
            var mask = self.draftMaskImageData();
            self.maskSaving(true);
            OctoPrint.settings
                .savePluginSettings("pinozcam", {maskImageData: mask})
                .done(function () {
                    self.maskSaving(false);
                    new PNotify({
                        title: "Success",
                        text: "Settings have been saved.",
                        type: "success",
                    });
                    self.newMaskImageData(mask);
                    self.currentMaskImageData(mask);
                    document.getElementById("mask-dialog").close();
                })
                .fail(function (xhr) {
                    self.maskSaving(false);
                    // In the dialog: a message of the page would be behind it.
                    self.maskStatus(xhr && xhr.status === 403
                        ? "Not saved: only an administrator can change the zone."
                        : "Not saved. Check the connection to OctoPrint, then press Save again.");
                });
        };
        self.cancelMask = function () {
            document.getElementById("mask-dialog").close();
        };

        // newX is what the form shows, currentX what the server has stored.
        // This is how newX is posted. An edit is a value that is posted
        // differently from the stored one: the "0" of an input is the
        // stored 0.
        function asIs(value) { return value; }
        function flag(value) { return !!value; }
        function whole(value) { return parseInt(value, 10); }
        function text(value) {
            return value === undefined || value === null ? "" : String(value);
        }
        function onThisBoard(backend) {
            var avail = self.availableBackends.peek();
            return avail && avail.indexOf(backend) < 0 ? "auto" : backend;
        }
        var POSTED_AS = {
            maskImageData: asIs,
            enableAI: flag,
            action: whole,
            aiBackend: onThisBoard,
            aiStartDelay: whole,
            imgSensitivity: parseFloat,
            scoresThreshold: parseFloat,
            maxCount: whole,
            enableMaxFailureCountNotification: function (value) { return value === "true"; },
            countTime: whole,
            failureRatio: parseFloat,
            cpuSpeedControl: parseFloat,
            detectionInterval: whole,
            frameSampleInterval: whole,
            frameBufferMaxAge: whole,
            frameBufferCapacity: whole,
            customSnapshotURL: text,
            maxNotification: whole,
            notifyInterval: whole,
            enableTelegram: flag,
            enableDiscord: flag,
            telegramBotToken: text,
            telegramChatID: trimmedString,
            discordBotToken: text,
            discordChannelID: trimmedString,
            enableWebhook: flag,
            webhookURL: trimmedString,
            webhookPicture: flag,
            webhookPictureLink: flag,
            enableRemote: flag,
            debugLogging: flag
        };
        // How a stored value is shown, where the form does not show it as is.
        var SHOWN_AS = {
            enableAI: flag,
            action: normalizeAction,
            aiBackend: onThisBoard,
            enableMaxFailureCountNotification: String,
            cpuSpeedControl: String,
            enableTelegram: flag,
            enableDiscord: flag,
            enableWebhook: flag,
            webhookPicture: flag,
            webhookPictureLink: flag,
            enableRemote: flag,
            debugLogging: flag
        };
        function shown(key, value) {
            return SHOWN_AS[key] ? SHOWN_AS[key](value) : value;
        }
        function fieldName(key) {
            return key === "telegramChatID" ? "TelegramChatId"
                : key.charAt(0).toUpperCase() + key.slice(1);
        }
        function isEdited(key) {
            var name = fieldName(key), posted = POSTED_AS[key];
            // As text: NaN, an empty number field, is not equal to itself.
            return String(posted(self["new" + name].peek()))
                !== String(posted(self["current" + name].peek()));
        }

        self._following = [];
        self.onBeforeBinding = function () {
            var stored = self.settingsViewModel.settings.plugins.pinozcam;
            // OctoPrint writes every value of an answer. "always" tells of an
            // unchanged one too: the answer to a Save repeats what the Save
            // sent, and only then has the server stored it.
            Object.keys(stored).forEach(function (key) {
                if (ko.isObservable(stored[key])) stored[key].extend({notify: "always"});
            });
            // OctoPrint reads the settings after every save, also after one
            // in another browser: a form with old values would put them back.
            // A field that the user has edited keeps the edit.
            self._following.forEach(function (sub) { sub.dispose(); });
            self._following = Object.keys(POSTED_AS).map(function (key) {
                var name = fieldName(key);
                self["new" + name](shown(key, stored[key].peek()));
                self["current" + name](shown(key, stored[key].peek()));
                return stored[key].subscribe(function (value) {
                    if (self._copying) return;
                    if (!isEdited(key)) self["new" + name](shown(key, value));
                    self["current" + name](shown(key, value));
                });
            });
            self.syncSensitivity();
            if (remote) remote.load(stored);
        };

        self.settingsPayload = function () {
            var stored = self.settingsViewModel.settings.plugins.pinozcam;
            var payload = {};
            Object.keys(POSTED_AS).forEach(function (key) {
                // null: OctoPrint hides the value from this user, and an
                // empty field posted back would delete it.
                if (stored[key]() === null && !isEdited(key)) return;
                payload[key] = POSTED_AS[key](self["new" + fieldName(key)]());
            });
            if (remote) {
                var extra = remote.payload();
                Object.keys(extra).forEach(function (key) { payload[key] = extra[key]; });
            }
            return payload;
        };

        // The stored values again, in place of what was typed and not saved.
        self._dropEdits = function () {
            Object.keys(POSTED_AS).forEach(function (key) {
                var name = fieldName(key);
                self["new" + name](shown(key, self["current" + name]()));
            });
            if (remote) remote.dropEdits();
        };

        self.validationErrors = function () {
            var out = [];
            Object.keys(self).forEach(function (k) {
                if (k.indexOf('new') !== 0 || !self[k]) return;
                if (typeof self[k].error !== 'function') return;
                var e = self[k].error();
                if (e) out.push(e);
            });
            return out;
        };


        self.handleHelpButtons = function () {
            ["tab_plugin_pinozcam", "settings_plugin_pinozcam",
             "wizard_plugin_pinozcam"].forEach(
                    function (id) {
                var root = document.getElementById(id);
                if (root) self.bindHelpRoot(root);
            });
        };

        self.bindHelpRoot = function (root) {
            root.addEventListener("click", function (event) {
                var icon = event.target.closest(".pinozcam-help-icon");
                if (!icon) return;
                event.preventDefault();
                var panel = document.getElementById(icon.dataset.help);
                if (!panel) return;
                var open = panel.hasAttribute("hidden");
                if (open) {
                    panel.removeAttribute("hidden");
                } else {
                    panel.setAttribute("hidden", "");
                }
                icon.setAttribute("aria-expanded", open ? "true" : "false");
            });
        };

        self._pollInFlight = false;

        var POLL_MS = 1000;
        var POLL_MAX_MS = 30000;
        self._pollDelay = POLL_MS;
        self._pollTimer = null;
        self._pollStopped = false;

        self.stopPolling = function (why) {
            self._pollStopped = true;
            if (self._pollTimer !== null) {
                clearTimeout(self._pollTimer);
                self._pollTimer = null;
            }
            if (why) console.log("PiNozCam: stopped polling -- " + why);
        };

        self.schedulePoll = function () {
            if (self._pollStopped || self._pollPaused
                    || self._pollTimer !== null) return;
            self._pollTimer = setTimeout(function () {
                self._pollTimer = null;
                self.pollStatus();
            }, self._pollDelay);
        };

        self.pollStatus = function () {
            if (self._pollInFlight) return;
            self._pollInFlight = true;
            var release = function () { self._pollInFlight = false; };
            getFromPlugin("check")
                .done(function (r) {
                    release();
                    self._pollDelay = POLL_MS;
                    self.schedulePoll();
                    if (self._liveStale) {
                        // A plain <img> cannot tell that its stream broke
                        // meanwhile; a reader waiting out a backoff may try now.
                        self._liveStale = false;
                        if (!self.liveReading() || self._liveRetryTimer !== null) {
                            self.reopenLive();
                        }
                    }
                    if (r.frameId && r.frameId !== self._lastFrameId) {
                        self._lastFrameId = r.frameId;
                        self._revertedOnce = false;
                        self._pendingFrame = {
                            id: r.frameId,
                            boxes: (r.frameKind === "analysis"
                                    ? (r.boxes || []) : []),
                            severity: r.severity
                        };
                        self.aiImage("plugin/pinozcam/frame.jpg?fid="
                                     + encodeURIComponent(r.frameId));
                    }
                    var stream = r.stream || null;
                    var rtc = !!(stream && stream.kind === "webrtc");
                    // An MJPEG address from the gateway may have a direct
                    // video as well; on the LAN it is just an MJPEG stream.
                    var maybe = !!(stream && stream.direct && Live
                                   && Live.directTarget(stream.url, window.location));
                    self.webrtcInfo(rtc || maybe ? stream : null);
                    // Through the gateway a WebRTC camera has an MJPEG address
                    // too. Not when turned: an <img> cannot follow that, the
                    // snapshots can.
                    self.streamInfo(rtc && (!self.isDirect() || stream.rotate90) ? null : stream);
                    self._noteAnalysis(r);
                    self.aiOn(r.aiStatus === "ON");
                    self.aiState(r.aiState
                                 || (r.aiStatus === "ON" ? "watching" : "idle"));
                    self.telegramState(r.telegramState
                                       || (r.telegramStatus === "ON"
                                           ? "on" : "unconfigured"));
                    self.armed(!!r.armed);
                    warmUpClock.answer(r.warmUp || null);
                    self.telegramOn(r.telegramStatus === "ON"
                                    || r.telegramState === "muted"
                                    || r.telegramState === "starting");
                    self.discordStatus(r.discordStatus || "UNSET");
                    self.webhookStatus(r.webhookStatus || "UNSET");
                    self.pushStatus(r.pushStatus || "UNSET");
                    self._setRemoteState(r.remote || null);
                    self._setSwitches(r.switches);
                    self.cpuTemperature(r.cpuTemperature);
                    self.failureCount(r.failureCount);
                    self.windowFrames(r.windowFrames);
                    self.countTime(r.countTime);
                    self.ratio(r.failureRatio);
                    self.ratioAct(r.failureRatioThreshold);
                    self.inferenceMs(r.inferenceMs);
                    self.videoMemoryTooLarge(!!r.videoMemoryTooLarge);
                    self.detectionInterval(r.detectionInterval);
                    self.cores(r.cores);
                    self.totalCores(r.totalCores);
                    self.affinityPoolCores(r.affinityPoolCores
                                           || r.totalCores);
                    self.heterogeneousCpu(!!r.heterogeneousCpu);
                    self.scoreCpus(r.scoreCpus || "");
                    self.affinityMode(r.affinityMode || "");
                    self.affinityProblem(r.affinityProblem || "");
                    self.pythonPictures(r.pythonPictures || "");
                    self.backendKind(r.backendKind || "");
                    self.backendError(r.backendError || "");
                    self.backendFallback(r.backendFallback || null);
                    self.acceleratorNote(r.acceleratorNote || "");
                    self.aiUnavailable(r.aiUnavailable || null);
                    self.maskWarning(r.maskWarning || "");
                    self.cameraWarning(r.cameraState === "offline"
                        ? "Camera offline: no pictures reach the "
                          + "detector. Print failure detection is blind "
                          + "until the camera returns."
                        : r.cameraState === "too_large"
                        ? "Camera pictures too large for AI detection. "
                          + "Print failure detection is blind until you "
                          + "choose a lower camera resolution."
                        : "");
                    self.syncEvidence(r.evidence || []);
                })
                .fail(function (xhr) {
                    release();
                    var status = xhr && xhr.status;
                    if (status === 404 || status === 410) {
                        self.stopPolling("plugin/pinozcam/check returned "
                                         + status + "; reload the page");
                        return;
                    }
                    self._liveStale = true;
                    self._pollDelay = Math.min(self._pollDelay * 2,
                                               POLL_MAX_MS);
                    self.schedulePoll();
                });
        };

        self._pollPaused = false;
        self._tabActive = true;

        self.pausePolling = function () {
            self._pollPaused = true;
            if (self._pollTimer !== null) {
                clearTimeout(self._pollTimer);
                self._pollTimer = null;
            }
        };

        self.resumePolling = function () {
            if (self._pollStopped || !self._pollPaused) return;
            self._pollPaused = false;
            self.pollStatus();
        };

        self._syncPolling = function () {
            var visible = self._tabActive && !document.hidden
                    && self._serverConnected !== false;
            if (self.pageVisible) self.pageVisible(visible);
            if (visible) {
                self.resumePolling();
            } else {
                self.pausePolling();
            }
        };

        self.onAfterTabChange = function (current) {
            self._tabActive = (current === "#tab_plugin_pinozcam");
            self._syncPolling();
        };

        // A failed evidence image is asked for again on a later poll, after
        // 1, 2, 4 ... up to 30 s; a 404 means the frame aged out and is
        // never asked for again.
        var EVIDENCE_RETRY_MS = 1000, EVIDENCE_RETRY_MAX_MS = 30000;
        self._loadEvidenceImage = function (vm) {
            vm._loading = true;
            getFromPlugin("evidence/" + vm.id)
                .done(function (r) {
                    vm._loading = false;
                    vm.image(r.image);
                })
                .fail(function (xhr) {
                    vm._loading = false;
                    if (xhr && xhr.status === 404) {
                        vm._gone = true;
                        return;
                    }
                    vm._failures += 1;
                    vm._retryAt = Date.now() + Math.min(
                        EVIDENCE_RETRY_MAX_MS,
                        EVIDENCE_RETRY_MS * Math.pow(2, vm._failures - 1));
                });
        };

        // One view model per evidence id, kept for as long as the id is
        // listed: a list that gains a new picture keeps the others' image,
        // their request in flight, their 404 and their retry time, so
        // nothing already loaded or asked for is fetched again.
        self.syncEvidence = function (items) {
            var have = self.evidence(), byId = {}, changed;
            have.forEach(function (vm) { byId[vm.id] = vm; });
            changed = have.length !== items.length;
            var next = items.map(function (item, idx) {
                var vm = byId[item.id];
                if (vm) {
                    vm.age(Math.round(item.age));
                } else {
                    vm = {
                        id: item.id,
                        age: ko.observable(Math.round(item.age)),
                        severity: item.severity.toFixed(2),
                        area: (item.area || 0).toFixed(2),
                        failureCount: item.failureCount,
                        windowFrames: item.windowFrames,
                        image: ko.observable(""),
                        _loading: false,
                        _gone: false,
                        _failures: 0,
                        _retryAt: 0
                    };
                }
                if (have[idx] !== vm) changed = true;
                if (!vm.image() && !vm._loading && !vm._gone
                        && Date.now() >= vm._retryAt) {
                    self._loadEvidenceImage(vm);
                }
                return vm;
            });
            if (changed) self.evidence(next);
        };

        var FIELD_PANES = {
            newMaxNotification: "notify",
            newNotifyInterval: "notify",
            newTelegramChatId: "notify",
            newDiscordChannelID: "notify",
            newWebhookURL: "notify",
            newRemotePrinterName: "remote",
            newRemoteAppUser: "remote",
            newRemoteAppPassword: "remote"
        };

        self.showTabFor = function (fieldName) {
            var pane = FIELD_PANES[fieldName] || "detection";
            var link = document.querySelector(
                'a[href="#pinozcam_pane_' + pane + '"]');
            if (link && window.jQuery && window.jQuery(link).tab) {
                window.jQuery(link).tab("show");
            }
        };

        self.firstInvalidField = function () {
            var found = null;
            Object.keys(self).forEach(function (k) {
                if (found || k.indexOf("new") !== 0 || !self[k]) return;
                if (typeof self[k].error !== "function") return;
                if (self[k].error()) found = k;
            });
            return found;
        };

        // OctoPrint calls this before every save. Some saves send only the
        // values of another page, such as the Plugin Manager's, and nothing
        // here tells which save it is. So the form is copied to where
        // OctoPrint looks for changes, but the copy does not count as stored:
        // an edit stays an edit until the server's answer has it.
        self._copying = false;
        self.onSettingsBeforeSave = function () {
            var problems = self.validationErrors();
            self._saveRefused = problems.length > 0;
            if (problems.length) {
                self.showTabFor(self.firstInvalidField());
                new PNotify({title: "PiNozCam setting not saved",
                             text: problems.join("  "), type: "error",
                             text_escape: true});
                return;
            }
            var target = self.settingsViewModel.settings.plugins.pinozcam;
            var payload = self.settingsPayload();
            self._copying = true;
            try {
                Object.keys(payload).forEach(function (key) {
                    if (typeof target[key] === "function") target[key](payload[key]);
                });
            } finally {
                self._copying = false;
            }
        };

        self.onServerDisconnect = function () {
            self._serverConnected = false;
            self._syncPolling();
            return true;
        };

        self.onServerReconnect = function () {
            self._serverConnected = true;
            self._pollDelay = POLL_MS;
            self._syncPolling();
        };
        // OctoPrint sends onServerReconnect only if its offline overlay was
        // already showing; after a quick restart it sends onServerConnect
        // instead. Without this the live view stays paused, an empty white
        // picture, until the page is reloaded.
        self.onServerConnect = self.onServerReconnect;

        self.onStartupComplete = function() {
            self.handleHelpButtons();
            $('a[href="#pinozcam_pane_remote"]').on("shown", self.onRemoteTabShown);
            $('a[href="#pinozcam_pane_notify"]').on("shown", notifyTabInView);
            $("#settings_dialog").on("shown", self._onSettingsDialogShown);
            $("#settings_dialog").on("hide", self._onSettingsDialogHide);
            $('#settings_dialog a[href="#settings_plugin_pinozcam"]').on("shown", self._onPluginPageShown);
            $("#ai-image").on("load", self._onFrameLoad);
            $("#ai-image").on("error", self._onFrameError);
            $(window).on("resize", self.drawOverlay);
            $(window).on("resize", self.layoutLiveVideo);
            $("#ai-video").on("loadedmetadata resize", self.layoutLiveVideo);
            // Leaving the page closes the peer connection rather than
            // leaving it to the camera's keepalive timeout.
            window.addEventListener("pagehide", self._stopWebrtc);
            window.addEventListener("online", self.retryDirect);
            if (navigator.connection && navigator.connection.addEventListener) {
                navigator.connection.addEventListener("change", self.retryDirect);
            }
            document.addEventListener("visibilitychange",
                                      self._syncPolling);
            self.pollStatus();
            // Only the wizard shows the answer, and the request takes a full
            // camera picture. OctoPrint puts the wizard on the page while it
            // is due.
            if (document.getElementById("wizard_plugin_pinozcam")) {
                getFromPlugin("snapshot_raw")
                    .done(function (r) { self.wizardCameraOk(!!r.hasCamera); })
                    .fail(function () { self.wizardCameraOk(false); });
            }
        };
    }

    // Cloudflare refuses a request over 100 MiB. OctoPrint would send the whole
    // file and then only say that the upload failed. The form around the file
    // needs some of the space.
    var REMOTE_UPLOAD_MAX = 100 * 1024 * 1024 - 64 * 1024;

    // Why this file cannot go through the remote address, or null.
    function remoteUploadProblem(host, size) {
        if (!/\.workers\.dev$/i.test(host) || !(size > REMOTE_UPLOAD_MAX)) return null;
        return "This file has " + Math.ceil(size / 1048576) + " MB. Through the remote "
            + "address, Cloudflare accepts files up to 100 MB. Open OctoPrint in your "
            + "home network and upload the file there.";
    }

    $(document).on("fileuploadsubmit", function (event, data) {
        var file = (data && data.files && data.files[0]) || {};
        var problem = remoteUploadProblem(window.location.hostname, file.size);
        if (!problem) return;
        event.preventDefault();
        new PNotify({title: "File too large: " + file.name, title_escape: true,
                     text: problem, text_escape: true, type: "error", hide: false});
    });

    // Through the gateway, a command that waits too long is never given to
    // OctoPrint (NOT_EXECUTED in gateway/board.py). OctoPrint's page shows no
    // error for its own Pause and Cancel: the user would think that the print
    // has stopped. So this looks at the failed requests of the whole page.
    function notExecuted(xhr) {
        if (!xhr || xhr.status !== 503) return false;
        var answer = xhr.responseJSON;
        if (!answer) {
            try {
                answer = JSON.parse(xhr.responseText);
            } catch (e) {
                return false;
            }
        }
        return /^not executed: the board was busy/.test((answer && answer.error) || "");
    }

    $(document).on("ajaxError", function (event, xhr) {
        if (!notExecuted(xhr)) return;
        new PNotify({title: "Command not executed",
                     text: "The printer did not get this command, because the board was "
                         + "busy. Send it again.",
                     type: "error", hide: false});
    });

    OCTOPRINT_VIEWMODELS.push({
        construct: PiNozCAMViewModel,
        dependencies: ["settingsViewModel", "loginStateViewModel"],
        elements: ["#tab_plugin_pinozcam", "#settings_plugin_pinozcam",
                   "#wizard_plugin_pinozcam"]
    });
});

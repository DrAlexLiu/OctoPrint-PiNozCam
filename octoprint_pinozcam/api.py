"""HTTP endpoints, and who is allowed to reach them.

Every route here is behind a dedicated permission resolved AT REQUEST
TIME. A decorator cannot do it: Permissions.PLUGIN_PINOZCAM_CONTROL is a
lazy placeholder while the module is imported, so a decorator evaluated
then raises AttributeError on every call.
"""

import functools
import hashlib
import json
import multiprocessing
import time

import flask
import octoprint.access
import octoprint.plugin
from flask import Response
from octoprint.access.permissions import Permissions

from pinozcam import cpu_affinity, cpu_class, settings_schema, webhook
from pinozcam.host import HostError, Picture, PictureInfo
from pinozcam.image import AnalysisFrame
from pinozcam.mask import MASK_GRID
from pinozcam.nozcam_backend import (
    BACKEND_LABELS,
    CPU_LABEL,
    AiCannotStart,
    BackendRetired,
    NozcamBackend,
    available_backends,
)

from . import camera


@functools.lru_cache(maxsize=1)
def _video_memory_too_large():
    """cpu_class.video_memory_too_large() of this board. Read once: neither
    value changes while OctoPrint runs, and /check asks every second."""
    return cpu_class.video_memory_too_large(cpu_class.read_board_model(),
                                            cpu_class.mem_total_mib())


def _sample_undervoltage(logger):
    """Return whether the board reports under-voltage right now, or None.

    Isolated from the caller so a missing or unreadable sensor can never
    affect the speed measurement it annotates: any failure is logged once
    and reported as "unknown".
    """
    try:
        return cpu_affinity.read_power_state().undervoltage
    except Exception:
        logger.exception("Could not read the board power state.")
        return None


class ApiMixin:
    """Mixed into PinozcamPlugin; see the module docstring."""

    def _affinity_core_summary(self):
        """Describe the live affinity mask in terms the UI can display.

        ``totalCores`` remains the machine total for API compatibility.
        ``poolCores`` is the denominator the percentage setting actually
        uses: all allowed CPUs on a homogeneous board, performance CPUs on
        a heterogeneous one (one per physical core).  ``ai``, ``score``
        and ``mode`` are the CPU plan in use (comma lists and
        separate / shared-single-core / unavailable), None before the
        detector computed one.  The topology attribute is created during
        detector setup, so startup/status paths must retain a safe fallback.
        """
        topology = getattr(self, "cpu_topology", None)
        if topology is None:
            pool_cores = multiprocessing.cpu_count()
            heterogeneous = False
        else:
            pool_cores = len(topology.performance_pool)
            heterogeneous = topology.is_heterogeneous
        plan = getattr(self, "cpu_plan", None)
        backend = getattr(self, "backend", None)
        problem = getattr(backend, "affinity_problem", None)
        sampler_problem = getattr(self, "sampler_problem", None)
        if not isinstance(problem, str):
            problem = sampler_problem
        # The plan's scoring CPU and mode, but only while they are true.
        scores_as_planned = (sampler_problem is None and getattr(
            backend, "scoring_off_plan", False) is not True)

        def cpu_text(cpus):
            """Ascending comma list, or None without a plan."""
            if plan is None:
                return None
            return ",".join(str(cpu) for cpu in sorted(cpus))
        return {
            "selected": getattr(self, "num_threads", 0),
            "pool": pool_cores,
            "total": multiprocessing.cpu_count(),
            "heterogeneous": heterogeneous,
            "ai": cpu_text(plan.ai if plan else ()),
            "score": cpu_text(plan.score if plan and scores_as_planned
                              else ()),
            "mode": (None if plan is None else plan.mode
                     if scores_as_planned else "unavailable"),
            # The running daemon is not on the plan's AI cores, or frames
            # are not scored on its scoring core
            # (NozcamBackend.affinity_problem, DetectMixin.sampler_problem).
            "problem": problem,
        }

    def _stream_info(self):
        """The SNAPSHOT webcam's own stream, if the browser could use it.

        Feeds the tab's Live Camera toggle -- a direct browser-to-stream
        connection costs this plugin nothing. None hides the toggle, and
        None is the answer whenever the stream could show something other
        than what the detector sees:

        * a customSnapshotURL is set, so the detector watches a DIFFERENT
          camera than OctoPrint streams;
        * the snapshot webcam has no stream URL. The stream of another
          webcam is never used: a live view of a camera that the AI cannot
          see is worse than none;
        * the last snapshot did not come from this webcam;
        * rotate90 is set on an MJPEG stream. Frames are rotated
          server-side; doing the same to a stream in CSS needs rotated-box
          layout or the image overflows the tab.

        The flip flags ride along: the raw stream is untransformed, so only
        it needs them applied in CSS.

        A webrtc:// or webrtcs:// stream is offered with kind "webrtc"
        (unless Live view WebRTC is off): the tab plays it itself
        (static/js/pinozcam_live.js), lays out rotate90 itself, and draws
        the Undetect Zone over it from /live_mask -- maskId says which
        mask that is, "" for none, "pending:..." while the grid has not
        yet realigned to a flip/rotate change (the tab shows snapshots
        meanwhile). The page still decides per browser whether it can
        reach the camera; it falls back to snapshots.
        """
        if self.custom_snapshot_url:
            return None
        try:
            import octoprint.webcams
            provided = octoprint.webcams.get_snapshot_webcam()
        except Exception:
            return None
        config = getattr(provided, "config", None)
        compat = getattr(config, "compat", None)
        stream = getattr(compat, "stream", None) if compat else None
        if not stream:
            return None
        # Match against snapshot_source_name so the live stream always comes
        # from the same webcam used for detection.
        if self.snapshot_source_name != getattr(config, "name", None):
            return None
        stream = str(stream)
        if camera._is_webrtc_stream_url(stream):
            ice = getattr(compat, "streamWebrtcIceServers", None) or []
            flips = {name: bool(getattr(config, name, False))
                     for name in ("flipH", "flipV", "rotate90")}
            return dict(flips, url=stream, kind="webrtc",
                        iceServers=[str(u) for u in ice if u],
                        maskId=self._live_mask_id(flips))
        if getattr(config, "rotate90", False):
            return None
        # <img> speaks MJPEG and nothing else. OctoPrint's stream URL can
        # also be HLS or WebRTC (its own UI switches players on these
        # same markers); offering those would render a broken image.
        # Shared with CameraSourceFactory (camera.py), which needs the
        # identical check for its own, unrelated reason -- so the two
        # can never disagree about what counts as either.
        if camera._is_hls_or_webrtc_stream_url(stream):
            return None
        flips = {name: bool(getattr(config, name, False))
                 for name in ("flipH", "flipV")}
        # direct: through the gateway this camera may have a direct video
        # too (OctoPi's default stream URL is camera-streamer's MJPEG).
        # Either carries the Undetect Zone as a WebRTC stream does.
        return dict(flips, url=stream, direct=True,
                    maskId=self._live_mask_id(dict(flips, rotate90=False)))

    def _live_mask_id(self, flips):
        """The id of the Undetect Zone a live video must carry, "" for none.

        "pending:..." after a flip or rotation was just changed in
        OctoPrint's webcam settings: the video turns at once, but the grid
        realigns only on a fetched frame (_note_source_frame). An id the tab
        never loads keeps the snapshots, which are realigned per frame, on
        screen until then. Between prints nothing else would fetch that frame.
        """
        mask_id = self._live_mask()[0]
        if mask_id and self._live_mask_misaligned(flips):
            if not (self.sampler_active and self.enable_AI):
                self._request_live_snapshot_refresh()
            mask_id = "pending:" + mask_id
        return mask_id

    def _live_mask_misaligned(self, flips):
        """True when the stored Undetect Zone was drawn for other
        flip/rotate flags than `flips` (the stream's, from OctoPrint).

        No stored signature, or one that cannot be read, is not a
        mismatch: the next frame reconciles it either way.
        """
        try:
            stored = self._stored_mask_signature()
        except HostError:
            return False
        if not stored:
            return False
        return any(bool(stored.get(name)) != value
                   for name, value in flips.items())

    def _live_mask(self):
        """(mask id, cells) of the Undetect Zone the snapshots show.

        cells is the MASK_GRID x MASK_GRID grid as a row-major "0"/"1"
        string, after the same decoding apply_mask_to_image uses (an old
        64x64 mask comes back upscaled). ("", "") when nothing is drawn or
        the mask is suspended (mask_warning): then the snapshots show no
        mask either. The id is a digest of the stored string, cheap enough
        for every /check; the grid is only built for /live_mask.
        """
        data = self.mask_image_data or ""
        if self.mask_warning or "1" not in data:
            return "", ""
        return (hashlib.sha1(data.encode("utf-8")).hexdigest()[:16],
                data)

    def _fresh_analysis(self, with_generation=False):
        """The latest analysis while it is still the current picture.

        A result is held for detection_interval seconds, and at least 5 s:
        a fixed 5 s would blank it for the rest of a 10 s cycle.
        `with_generation` as in FrameStore.analysis().
        """
        return self.frames.analysis(max(5, self.detection_interval),
                                    with_generation=with_generation)

    def _current_frame_jpeg(self, want=None):
        """(etag, jpeg_bytes) for the current frame, or (None, None).

        `want` is the fid the browser asked for. For ANALYSIS frames it is
        honoured EXACTLY: the boxes came from the /check reply that named
        that fid, so serving a different frame would let one picture wear
        another's boxes -- a real race, the analysis moves every ~440 ms on
        a Pi 5. (None, None) makes the route 404 and the browser keeps its
        last consistent picture. A camera fid of this lifetime gets the
        current picture: it carries no boxes and rolls once a second by
        design. No fid at all gets the current picture too. Anything else
        -- a camera fid of an earlier lifetime, an empty or malformed fid --
        is a 404, never some other frame.

        Encoding is single-flight on cache misses and uses a single lock order
        to avoid duplicate work and lock inversions.

        The frame object is never mutated -- the notification path draws on
        a copy -- so encoding from a local reference is safe against the
        detector replacing latest_analysis mid-encode.
        """
        if (want is not None and not want.startswith("a")
                and not self.frames.is_camera_fid(want)):
            return None, None
        # The cache generation is read with the frame, in one locked
        # section: an invalidation while this request waits for the encode
        # lock must keep its JPEG out of the cache.
        analysis, generation = self._fresh_analysis(with_generation=True)
        if analysis is None:
            if want is not None and want.startswith("a"):
                return None, None
            return self._cached_masked_snapshot()
        etag = self.frames.analysis_etag(analysis['frame_id'])
        frame = analysis['frame']
        if want is not None and want.startswith("a") and want != etag:
            # Serve only the requested ID's own pixels to keep boxes aligned
            # to the same frame; a stale ID is never remapped to a newer one.
            frame, generation = self.frames.frame_for(
                want, with_generation=True)
            if frame is None:
                # Superseded and no longer held (always the case with the
                # low-memory history of 0): its own JPEG if it was encoded
                # once -- what the browser reverts to after a miss -- or 404.
                cached = self.frames.cached_jpeg(want)
                if cached is None:
                    return None, None
                return want, cached
            etag = want
        jpeg = self.frames.jpeg(etag, frame, self.analysis_jpeg,
                                generation=generation)
        # Unreadable now although it was judged: a 404, never another frame.
        return (None, None) if jpeg is None else (etag, jpeg)

    def check_response(self):
        """
        Construct a JSON response describing the AI processing status.

        Returns:
        - Flask.Response: JSON response containing the frame metadata and
          additional status information. The picture itself is exposed via
          /frame.jpg (binary, ETag-cached). The browser fetches it only when
          frameId changes and draws the boxes locally.
        """
        analysis = self._fresh_analysis()
        if analysis is not None:
            frame_kind = "analysis"
            frame_id = self.frames.analysis_etag(analysis['frame_id'])
            frame_boxes = analysis['boxes']
            frame_severity = round(analysis['severity'], 3)
            # The criterion's own per-frame judgement -- what the live
            # view's alert flash keys on. NOT the box colour: severity
            # saturates at 1.0 on most scenes, so a colour-based flash
            # would never end.
            frame_alarming = bool(analysis.get('alarming'))
        else:
            # The camera fallback re-encodes at most once a second, so
            # its id only needs to move at the same cadence. int() of the
            # monotonic clock does exactly that; /frame.jpg's own ETag is
            # the JPEG's version and is what guarantees correctness.
            frame_kind = "camera"
            frame_id = self.frames.camera_fid(time.monotonic())
            frame_boxes = []
            frame_severity = None
            frame_alarming = False
        may_watch = self._may_watch()
        if not may_watch:
            # The state is for every logged-in user, the camera is not.
            frame_id, frame_boxes = "", []
        with self.lock:
            failure_count = self.count
            # Newest first, without the JPEGs -- the list is polled once a
            # second and three base64 frames would be ~120 KB per poll.
            # The image is fetched separately, only when one is opened.
            evidence = [
                {'id': item[1],
                 'age': round(time.monotonic() - item[2]['time'], 1),
                 'severity': round(item[2]['severity'], 3),
                 'area': round(item[2].get('percentage_area', 0.0), 4),
                 # The window state that actually tripped this episode --
                 # this frame's own severity can be 0 when an old frame
                 # aging out of the window is what crossed the ratio.
                 'failureCount': item[2].get('failure_count', 0),
                 'windowFrames': item[2].get('window_frames', 0)}
                for item in sorted(self.evidence, key=lambda i: -i[2]['time'])
            ]
        thread = self.ai_thread
        # A detection worker is alive...
        worker_on = bool(
            self.enable_AI and self.ai_running
            and thread is not None and thread.is_alive()
        )
        # ...and AI is ON only while it has a selected backend whose last
        # call produced a verdict: a worker that is still selecting, or
        # retrying a backend that fails, watches nothing.
        ai_on = worker_on and self.ai_verdicts_flowing()
        now = time.monotonic()
        affinity = self._affinity_core_summary()
        backend = self.backend
        backend_kind = (getattr(backend, "kind", None)
                        if backend is not None else None)
        if backend_kind is None:
            backend_kind = getattr(self, "backend_kind", None)
        # The three backend records of the configuration in use (or saved):
        # after a backend change the old backend's failure is not shown.
        backend_error, ai_unavailable, backend_fallback = (
            self.backend_status())
        backend_fallback = self._fallback_info(backend_fallback)
        response_data = {
            # What the live view should be showing. frameId is a cheap
            # change detector: the browser refetches /frame.jpg only when
            # it moves. Boxes are normalised to 0..1, already filtered by
            # the same display rule the annotated view used
            # (boxes_to_draw), and only present for kind "analysis" --
            # boxes from one frame must never be drawn over another.
            "frameKind": frame_kind,
            "frameId": frame_id,
            "boxes": frame_boxes,
            "severity": frame_severity,
            "alarming": frame_alarming,
            # null hides the Live Camera toggle. Cheap enough to resolve
            # per poll: attribute reads plus one walk over the webcam
            # registry.
            "stream": self._stream_info() if may_watch else None,
            "failureCount": failure_count,
            "aiStatus": "ON" if ai_on else "OFF",
            "telegramStatus": "ON" if self.telegram_server_running else "OFF",
            "aiState": self._ai_state(ai_on, worker_on),
            "telegramState": self._telegram_state(),
            "discordStatus": self._discord_status(),
            "webhookStatus": self._webhook_status(),
            "pushStatus": self.push_status(),
            # Who is using the fixed remote address right now (names only).
            "remote": self.remote_fixed_state(),
            # The switches a chip click can change, so an open settings
            # dialog follows a change made elsewhere (auto-off included).
            "switches": self.switch_state(),
            "cpuTemperature": int(self.get_cpu_temperature()),
            "detectionInterval": self.detection_interval,
            "failureRatio": None if self.last_ratio is None
            else round(self.last_ratio, 3),
            "failureRatioThreshold": self.failure_ratio,
            "windowFrames": self.ai_results.seen,
            "countTime": self.count_time,
            "evidence": evidence,
            # The warm-up is complete. A resumed print keeps its warm-up,
            # but while its run has no working backend nothing is armed.
            "armed": bool(self._armed(now) and (ai_on or not worker_on)),
            # [seconds left, seconds in all] while the warm-up fills the
            # Black Box; null otherwise.
            "warmUp": self.warm_up_left(now) if ai_on else None,
            "cores": affinity["selected"],
            "totalCores": affinity["total"],
            "affinityPoolCores": affinity["pool"],
            "heterogeneousCpu": affinity["heterogeneous"],
            # The CPU plan in use: the AI cores, the sharpness-scoring core
            # and the mode (separate / shared-single-core / unavailable).
            "aiCpus": affinity.get("ai"),
            "scoreCpus": affinity.get("score"),
            "affinityMode": affinity.get("mode"),
            "affinityProblem": affinity.get("problem"),
            # Why Python decodes the camera's pictures and rates their
            # sharpness in place of the AI program, which is slower: a
            # picture it cannot read, an older runtime, or a failure. null
            # in normal operation.
            "pythonPictures": self.redact(self.python_pictures()) or None,
            "inferenceMs": None if self.last_elapsed_time is None
            else int(self.last_elapsed_time * 1000),
            # The tab says beside the time that the video chip of this
            # Raspberry Pi takes memory the AI needs, and what to do.
            "videoMemoryTooLarge": _video_memory_too_large(),
            "backendKind": backend_kind,
            # The accelerator auto mode gave up on, and why; null when the
            # backend in use is the one that was selected.
            "backendFallback": backend_fallback,
            # The board has an NPU that is not used: its library is being
            # downloaded or not to be had, or the user must change
            # something; null otherwise.
            "acceleratorNote": self.redact(self.accelerator_note()) or None,
            "backendError": self.redact(backend_error) or None,
            # No backend passed its start ("AI cannot start"): which ones
            # were tried and why each failed; null otherwise. Kept after
            # the run ends, like backendError. Redacted when recorded.
            "aiUnavailable": ai_unavailable,
            # Same reasoning as backendError: a mask that no longer
            # matches the frame is only actionable if the person looking
            # at the tab is told about it.
            "maskWarning": self.mask_warning,
            # The camera outage the chat channels are told about, for
            # people with neither channel configured: the AI state chip
            # alone says "watching" also over a dead camera.
            # Gated on a live worker: between prints nothing watches the
            # camera, so a stale flag from a print that ENDED offline
            # must not read as a live outage.
            "cameraState": self.camera_state() if worker_on else "ok",
        }
        return Response(json.dumps(response_data), mimetype="application/json")

    @octoprint.plugin.BlueprintPlugin.route("/check", methods=["GET"])
    def check(self):
        """AI status and current-frame metadata; the picture itself is
        /frame.jpg. Polled once a second by every open tab."""
        return self.check_response()

    @octoprint.plugin.BlueprintPlugin.route("/frame.jpg", methods=["GET"])
    def frame_jpg(self):
        """The picture /check describes, as plain JPEG bytes.

        Not behind _require_control(), and neither is /check: whoever may
        watch OctoPrint's webcam may see the live view (_may_watch).

        Caching: the ETag names the frame. An analysis ?fid= that is no
        longer current gets a 404, never a silently different frame --
        those boxes are already in the browser's hands. no-cache means
        "revalidate", so a second tab on the same frame gets a 304.
        set_etag/if_none_match rather than raw headers, so the quoting is
        RFC form and a client's `If-None-Match: "a17"` matches.
        """
        if not self._may_watch():
            return self._not_permitted()
        etag, jpeg = self._current_frame_jpeg(flask.request.args.get("fid"))
        if etag is None:
            return Response(status=404)
        if flask.request.if_none_match.contains(etag):
            response = Response(status=304)
        else:
            response = Response(jpeg, mimetype="image/jpeg")
        response.set_etag(etag)
        response.headers["Cache-Control"] = "no-cache"
        return response

    @octoprint.plugin.BlueprintPlugin.route("/live_mask", methods=["GET"])
    def live_mask(self):
        """The Undetect Zone for the WebRTC live view to draw over the video.

        Same audience as /frame.jpg: the snapshot that route serves already
        shows this mask painted in. Fetched by the tab only when /check's
        stream.maskId changes.
        """
        if not self._may_watch():
            return self._not_permitted()
        mask_id, data = self._live_mask()
        cells = ""
        if mask_id:
            cells = "".join("1" if cell else "0"
                            for row in self._mask_matrix(data) for cell in row)
        response = Response(
            json.dumps({"id": mask_id, "grid": MASK_GRID, "cells": cells}),
            mimetype="application/json")
        response.headers["Cache-Control"] = "no-store"
        return response

    @octoprint.plugin.BlueprintPlugin.route("/evidence/<int:eid>",
                                            methods=["GET"])
    def evidence_image(self, eid):
        """One retained annotated frame, by id.

        Served on demand rather than inlined into /check: three base64
        JPEGs are ~120 KB, and /check is polled once a second by every
        open tab.
        """
        denied = self._require_control()
        if denied is not None:
            return denied
        with self.lock:
            entry = next(
                (item[2] for item in self.evidence if item[1] == eid), None)
        if entry is None:
            return Response(
                json.dumps({"error": "no such evidence frame"}),
                status=404, mimetype="application/json")
        return Response(
            json.dumps({"image": entry['image'],
                        "age": round(time.monotonic() - entry['time'], 1),
                        "severity": entry['severity']}),
            mimetype="application/json")

    def _ai_state(self, ai_on, worker_on=None):
        """Which of the six AI situations this is.

        disabled  -- Enable AI Failure Analysis is unticked
        unavailable -- no backend passed its start ("AI cannot start"), or
                     the running worker's backend has failed since its
                     last verdict; the detection run, if any, only retries
        watching  -- verdicts flowing and past the warm-up
        warming   -- verdicts flowing, still building the baseline
        starting  -- asked to run, no verdict yet in this run: the worker is
                     not up, is selecting its backend, or waits out the AI
                     Start Delay, which can be minutes
        idle      -- enabled, but nothing is printing

        ``ai_on``: the worker is alive AND its backend produces verdicts
        (DetectMixin.ai_verdicts_flowing). ``worker_on``: the worker is
        alive at all; defaults to ``ai_on``.
        """
        if worker_on is None:
            worker_on = ai_on
        if not self.enable_AI:
            return "disabled"
        if self.backend_status()[1]:
            return "unavailable"
        if worker_on and not ai_on:
            # Never "watching" without a working backend, whatever the
            # warm-up a resumed print kept.
            return "unavailable" if self.run_backend_failed() else "starting"
        if ai_on:
            try:
                return "watching" if self._armed(time.monotonic()) else (
                    "warming")
            except Exception:                                 # noqa: BLE001
                return "watching"
        if getattr(self, "want_ai_running", False):
            # A thread that ended with an error does not start by itself.
            ended = (self.backend_status()[0]
                     and not getattr(self, "ai_starter_active", False))
            return "unavailable" if ended else "starting"
        return "idle"

    def _telegram_state(self):
        """unconfigured / off / starting / on / muted / failed.

        "off" means set up but switched off; "failed" means Telegram
        credentials exist but are not connected.
        """
        if not (self.telegram_bot_token and self.telegram_chat_id):
            return "unconfigured"
        if not self.enable_telegram:
            return "off"
        if self.telegram_error:
            return "failed"
        bot = self.telegram_bot
        if bot is not None and not bot.running:
            # Polling gave up (409 conflict, or refused token): alerts
            # may still go out; buttons cannot.
            return "failed"
        if bot is not None and getattr(bot, "post_error", None):
            return "failed"          # the chat exists but refuses posts
        if not self.telegram_server_running:
            if self.channel_setup_running("telegram"):
                return "starting"
            return "failed"
        if self.alerts_muted:
            return "muted"
        return "on"

    @octoprint.plugin.BlueprintPlugin.route("/enable", methods=["POST"])
    def enable_feature(self):
        """A click on a status chip: {"feature": "telegram" | "discord" |
        "webhook" | "remote", "on": true | false}. Administrators only, like
        the settings it changes."""
        denied = self._remote_admin_only()
        if denied is not None:
            return denied
        body = flask.request.get_json(silent=True) or {}
        feature, on = body.get("feature"), body.get("on")
        if (feature not in ("telegram", "discord", "webhook", "remote")
                or not isinstance(on, bool)):
            return Response(json.dumps({"ok": False, "message": "bad request"}),
                            status=400, mimetype="application/json")
        if on and feature == "remote" and not self._remote_registered():
            # Only a printer registered on a locked gateway has an address.
            return flask.jsonify(ok=False, message="Lock the gateway and save this printer first.")
        if on and feature == "telegram" and not (
                self.telegram_bot_token and self.telegram_chat_id):
            return flask.jsonify(ok=False, message="Add the Telegram bot token and chat ID first.")
        if on and feature == "discord" and not (
                self.discord_bot_token and self.discord_channel_id):
            return flask.jsonify(
                ok=False, message="Add the Discord bot token and channel ID first.")
        if on and feature == "webhook" and not self.webhook_url:
            return flask.jsonify(ok=False, message="Add the webhook URL first.")
        if feature == "remote":
            problem = self.set_remote_enabled(on, "status chip")
            if problem:
                # Stored, but not in effect: never report a switch-off that
                # the board did not get.
                return flask.jsonify(ok=False, feature=feature, on=on, message=(
                    "Remote access is switched %s in the settings, but the board did not get it "
                    "(%s). It may still be %s." % ("off" if not on else "on", problem,
                                                    "reachable" if not on else "off")))
        else:
            try:
                saved = self.set_channel_enabled(feature, on)
            except HostError:
                self._logger.exception("Could not save or undo the %s switch.", feature)
                return flask.jsonify(ok=False, feature=feature, on=on, message=(
                    "The switch could not be saved, nor fully undone; %s is not switched %s. "
                    "Check octoprint.log." % (feature.capitalize(), "on" if on else "off")))
            if not saved:
                return flask.jsonify(ok=False, feature=feature, on=on, message=(
                    "The switch could not be saved; %s stays as it was."
                    % feature.capitalize()))
        return flask.jsonify(ok=True, feature=feature, on=on)

    def _draft(self, *names):
        """Values the browser sent for fields the user has edited
        but not saved.

        Returns only the names actually PRESENT, so a missing key means
        "use the saved value" and an empty string means "the user cleared
        it" -- different answers that `or` cannot tell apart.

        This uses the same cleaning and key parsing as save.
        """
        try:
            body = flask.request.get_json(silent=True) or {}
        except Exception:                                   # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            return {}
        return {name: ("" if body[name] is None
                       else self._clean_setting_string(name, str(body[name])))
                for name in names if name in body}

    @octoprint.plugin.BlueprintPlugin.route("/test_notify", methods=["POST"])
    def test_notify(self):
        """Test one selected channel or every configured channel."""
        denied = self._require_control()
        if denied is not None:
            return denied
        # An omitted channel retains the combined-test API behaviour.
        wanted = (flask.request.args.get("channel") or "").strip().lower()
        if wanted and wanted not in ("telegram", "discord", "webhook"):
            return Response(
                json.dumps({"error": f"unknown channel {wanted!r}"}),
                status=400, mimetype="application/json")
        # Read once and never log the draft credentials.
        posted = self._draft("telegramBotToken", "telegramChatID",
                             "discordBotToken", "discordChannelID",
                             "webhookURL", "webhookPicture",
                             "webhookPictureLink", "customSnapshotURL")
        # ONE snapshot of the saved settings. Everything below works from
        # it and from the posted values, never from self again: fetching the
        # picture can block, and a Save arriving meanwhile must not change
        # where this test goes. Under self.lock, which on_settings_save holds
        # while it publishes, so the five reads see one saved state (never
        # an old token with a new destination); released before any I/O.
        with self.lock:
            saved = {"telegramBotToken": self.telegram_bot_token or "",
                     "telegramChatID": self.telegram_chat_id or "",
                     "discordBotToken": self.discord_bot_token or "",
                     "discordChannelID": self.discord_channel_id or "",
                     "webhookURL": self.webhook_url or "",
                     "webhookPicture": bool(self.webhook_picture),
                     "webhookPictureLink": bool(self.webhook_picture_link),
                     "customSnapshotURL": self.custom_snapshot_url or ""}
            enabled = {"telegram": bool(self.enable_telegram),
                       "discord": bool(self.enable_discord),
                       "webhook": bool(self.enable_webhook)}
        for flag in ("webhookPicture", "webhookPictureLink"):
            if flag in posted:
                posted[flag] = settings_schema.parse_bool(
                    posted[flag], saved[flag])
        # What this test sends with: the posted value where the page sent
        # one, the snapshot where it did not.
        use = dict(saved, **posted)
        # The settings page posts every field, edited or not. Only a value
        # that differs from the saved one is a draft, and a draft needs
        # ADMIN. So does a channel that is switched off: nobody else sends
        # anything there. That is all this set decides; which client sends
        # is decided by _running_bot_for().
        draft = {name: value for name, value in posted.items()
                 if value != saved[name]}
        off = {name for name, target in (("telegram", "telegramBotToken"),
                                         ("discord", "discordBotToken"),
                                         ("webhook", "webhookURL"))
               if wanted in ("", name) and use[target] and not enabled[name]}
        denied = self._require_admin_for_draft(off.union(draft))
        if denied is not None:
            return denied

        id_checks = []
        if wanted in ("", "telegram"):
            id_checks.append(self.telegram_chat_id_error(
                use["telegramChatID"]))
        if wanted in ("", "discord"):
            id_checks.append(self.discord_channel_id_error(
                use["discordChannelID"]))
        if wanted in ("", "webhook"):
            id_checks.append(self.webhook_url_error(use["webhookURL"]))
        for problem in id_checks:
            if problem:
                self._logger.warning(
                    "Notification connection test rejected: %s", problem)
                return Response(json.dumps({"ok": False,
                                            "message": problem}),
                                mimetype="application/json")
        # The URL from the snapshot too. The camera geometry is recorded
        # for the saved URL, not for an unsaved one.
        image = None
        if wanted != "webhook" or (use["webhookURL"]
                                   and (use["webhookPicture"]
                                        or use["webhookPictureLink"])):
            image = self.notification_image(
                "PiNozCam test", url_override=use["customSnapshotURL"],
                record_geometry="customSnapshotURL" not in draft)
        caption = ("PiNozCam test message. If you can read this, monitoring "
                   "replies and failure alerts from this printer can reach "
                   "you.")
        results = {}
        # Per channel, which client sent: "bot" (buttons), "connecting"
        # (the Discord bot before READY: no buttons) or "draft" (none).
        via = {}
        if wanted in ("discord", "webhook"):
            pass
        elif use["telegramBotToken"] and use["telegramChatID"]:
            use_token, use_chat = use["telegramBotToken"], use["telegramChatID"]
            try:
                bot = self._running_bot_for("telegram", use_token, use_chat)
                if bot is None:
                    # Unsaved, not enabled as saved, or the running bot is
                    # not (yet) the one for this pair: the isolated client,
                    # with exactly the pair under test.
                    self.telegram_send_draft(use_token, use_chat,
                                             image=image, caption=caption)
                # Through _send_telegram, so the control row is built in ONE
                # place -- the same place an alert builds it -- but through
                # THIS bot, checked a moment ago, not whichever one self
                # holds by the time the message goes out.
                elif not self._send_telegram(caption, image, True, True,
                                             bot=bot, chat_id=use_chat):
                    raise RuntimeError(
                        "Telegram refused the message; the reason is in "
                        "octoprint.log.")
                results["telegram"] = "sent"
                via["telegram"] = "draft" if bot is None else "bot"
            except Exception as exc:
                detail = self.redact(str(exc))
                hint = self.describe_telegram_problem(use_token, use_chat)
                if hint:
                    detail = f"{detail} ({hint})"
                results["telegram"] = f"failed: {detail}"
        else:
            results["telegram"] = "not configured"

        if wanted in ("telegram", "webhook"):
            pass
        else:
            use_token = use["discordBotToken"]
            use_channel = use["discordChannelID"]
            if not (use_token and use_channel):
                if use_token or use_channel:
                    results["discord"] = "failed: {}".format(
                        self.describe_discord_problem(use_token, use_channel))
                else:
                    results["discord"] = "not configured"
            else:
                try:
                    bot = self._running_bot_for("discord", use_token,
                                                use_channel)
                    # discord_deliver drops the buttons before READY.
                    ready = bot is not None and bot.connected
                    if bot is None:
                        # Same rule as Telegram above.
                        self.discord_send_draft(use_token, use_channel,
                                                image=image, caption=caption)
                    elif not self._send_discord(caption, image, True, True,
                                                bot=bot):
                        raise RuntimeError(
                            "Discord refused the message; the reason is in "
                            "octoprint.log.")
                    results["discord"] = "sent"
                    via["discord"] = ("draft" if bot is None
                                      else "bot" if ready else "connecting")
                except Exception as exc:              # noqa: BLE001
                    # redact(): requests puts the failing URL in its
                    # exception message and for Discord that URL carries the
                    # token. This string goes to the browser AND, one line
                    # below, into octoprint.log.
                    detail = self.redact(str(exc))
                    hint = self.describe_discord_problem(use_token,
                                                         use_channel)
                    if hint:
                        detail = f"{detail} ({hint})"
                    results["discord"] = f"failed: {detail}"

        # What the user reads of the webhook. It names scheme and host, but
        # only to an administrator: with some services the host is the secret.
        # The log line below never names them.
        webhook_text = ""
        if wanted in ("", "webhook") and use["webhookURL"]:
            admin = Permissions.ADMIN.can()
            host = webhook.place(use["webhookURL"]) if admin else "The webhook"
            try:
                payload = self.webhook_payload(
                    "test", "PiNozCam test message. Failure alerts from "
                    "this printer can reach this address.")
                picture = None
                if image is not None and (use["webhookPicture"]
                                          or use["webhookPictureLink"]):
                    picture = self._encoded("webhook", image, webhook.jpeg)
                # Not before Save: a Save without a change does not come here,
                # so nothing would end the link of a box that is clear again.
                linked = use["webhookPictureLink"] and self.webhook_picture_link
                if picture and linked:
                    payload = self.webhook_picture_url(payload, picture)
                self.webhook_post(use["webhookURL"], payload,
                                  picture if use["webhookPicture"] else None)
                results["webhook"] = "sent"
                webhook_text = "Working: {} accepted the test message.".format(
                    host if admin else "the webhook")
                if picture and use["webhookPictureLink"] and not linked:
                    webhook_text += (
                        " It has no link to the picture yet. Press Save, "
                        "then press Test webhook again.")
                elif picture and linked and "picture_url" not in payload:
                    webhook_text += (
                        " It has no link to the picture. Make sure that "
                        "remote access is on and that the gateway is up to "
                        "date (Remote Control).")
                if "/api/webhook/" in use["webhookURL"]:
                    webhook_text += (
                        " Home Assistant also accepts an unknown webhook ID. "
                        "Make sure that your automation ran.")
            except Exception as exc:                    # noqa: BLE001
                detail = self.redact(str(exc))
                results["webhook"] = f"failed: {detail}"
                webhook_text = f"{host} did not accept the test message. {detail}"

        if wanted in ("", "discord") and (self.discord_bot_token
                                          and self.discord_channel_id):
            # A separate line because it answers a different question:
            # "discord" says whether a message got through, this says whether
            # a BUTTON would work. Sending is REST and needs no gateway, so
            # "sent" plus "not running" is a real and coherent state.
            bot = self.discord_bot
            results["discordButtons"] = (
                "connected" if bot is not None and bot.connected
                else ("connecting" if bot is not None else "not running"))
        self._logger.info("Test notification: %s", results)
        attempted = {k: v for k, v in results.items()
                     if v not in ("not configured",)}
        failed = [k for k, v in attempted.items()
                  if not (v == "sent" or v in ("connected", "connecting"))]
        if not attempted:
            return Response(
                json.dumps({"ok": None,
                            "message": "Nothing configured for this "
                                       "channel."}),
                mimetype="application/json")
        # What the user reads. A sent message says what to do next to get
        # the buttons; "discordButtons" is diagnostic and stays in the log.
        parts = []
        for channel in ("telegram", "discord"):
            if channel not in results:
                continue
            if results[channel] == "sent":
                parts.append(self._test_sent_message(
                    channel, via[channel], enabled[channel],
                    any(name.lower().startswith(channel) for name in draft)))
            else:
                parts.append(f"{channel}: {results[channel]}")
        if webhook_text:
            parts.append(webhook_text)
        message = " ".join(parts)
        # Button connectivity is diagnostic. A REST message that arrived is
        # still a successful connection test while the gateway reconnects.
        failed = [key for key in failed if key != "discordButtons"]
        return Response(
            json.dumps({"ok": not failed, "message": message}),
            mimetype="application/json")

    @staticmethod
    def _test_sent_message(channel, via, enabled, edited):
        """The result line for a test message that arrived.

        Only a running bot can answer a button press, so only its messages
        carry buttons. A channel that is ticked on or edited but not saved
        has none yet: Save starts it, and the message it sends then (the
        "welcome") brings the buttons.
        """
        name = channel.capitalize()
        if via == "bot":
            return (f"Working: the test message reached {name} with its "
                    f"buttons. You can press Check there any time to see "
                    f"the printer.")
        if via == "connecting" or (enabled and not edited):
            # Sent, but without buttons: the bot is not (yet) connected.
            return (f"Working: the test message reached {name}. Its bot is "
                    f"not connected yet, so this message has no buttons; "
                    f"press Test again in a few seconds (if they still do "
                    f"not come, octoprint.log says why).")
        return (f"Working: the test message reached {name}. Click Save: "
                f"the bot starts and sends a message with the buttons, and "
                f"from then on you can press Check any time to watch the "
                f"printer.")

    @octoprint.plugin.BlueprintPlugin.route("/test_snapshot", methods=["POST"])
    def test_snapshot(self):
        """Fetch one frame and report what came back.

        Answers "can this URL be read", which is otherwise only discoverable
        by starting a print and seeing whether detection does anything. The
        camera is the one thing the plugin cannot supply for itself, so it is
        also the most common thing to have wrong.

        Says only whether an image is there and can be used, and which of the
        three places it came from -- a local file, a URL, or OctoPrint's own
        webcam. Deliberately no resolution and no timing: the question this
        button answers is "have I pointed it at something that exists", and
        the speed of one fetch is the Speed Test's job.

        A custom URL that fails is reported as URL-specific and does not fall
        back to the webcam.
        """
        denied = self._require_control()
        if denied is not None:
            return denied
        # The URL in the box, not the one last saved. Pressing Test beside a
        # field you have just edited and having it check the previous value is
        # worse than having no button.
        draft = self._draft("customSnapshotURL")
        # The same rule as for the notification test. A draft URL makes this
        # endpoint fetch anything the caller names, from the printer's own
        # network or its filesystem, and CONTROL reaches down to the USER
        # group. Testing the SAVED url stays open; naming a new one is admin
        # work. The reply says only whether a picture came, so it tells less
        # than the notification test, but it is still a request on the
        # server's behalf to an address that a non-admin chose.
        denied = self._require_admin_for_draft(draft)
        if denied is not None:
            return denied
        override = draft.get("customSnapshotURL")
        try:
            image = self.get_snapshot(url_override=override)
        except Exception as exc:
            return Response(
                json.dumps({"ok": False,
                            "message": f"{type(exc).__name__}: {self.redact(str(exc))}"}),
                mimetype="application/json")
        if image is None:
            return Response(json.dumps({
                "ok": False,
                "message": ("No picture. Check the URL, that the camera is "
                            "reachable from this machine, and that it serves "
                            "a still image -- RTSP is not supported.")}),
                            mimetype="application/json")
        # override is None is the only way to distinguish "no draft" from
        # "user cleared the box"; empty draft means webcam source.
        url = ((self.custom_snapshot_url if override is None else override)
               or "").strip()
        if not url:
            where = "OctoPrint's own webcam"
        elif url.startswith("file://"):
            where = "the local file"
        else:
            where = "the URL"
        return Response(json.dumps({
            "ok": True,
            "message": f"PiNozCam got a picture from {where} and can use it."}),
            mimetype="application/json")

    @octoprint.plugin.BlueprintPlugin.route(
        "/test_inference", methods=["POST"])
    def test_inference(self):
        """Run ONE frame end to end and report how long it took.

        "Will detection keep up on this board" cannot be answered from
        specs -- the same binary is 271 ms on a 64-bit Pi 5 and 7.7 s on a
        Pi 3B+ -- so it is measured here, on the user's own hardware.

        The displayed metric is the time of one check as detection makes it
        -- the camera's JPEG decoded and fitted by the daemon (in Python only
        where detection would decode it there too) and the model run -- with
        throughput derived from it. `fetch_ms` and `total_ms` are returned
        separately so camera speed does not affect it.
        """
        denied = self._require_control()
        if denied is not None:
            return denied
        draft = self._draft("cpuSpeedControl", "aiBackend")
        wanted = draft.get("aiBackend") or self.ai_backend
        if wanted not in settings_schema.BY_KEY["aiBackend"].choices:
            return Response(json.dumps({
                "ok": False,
                "message": "PiNozCam does not know this Compute Backend."}),
                status=400, mimetype="application/json")
        cpu_speed_control = self.cpu_speed_control
        if "cpuSpeedControl" in draft:
            # The same normalizer as a save: a tier, or an old page's 1
            # as 75%; anything else is refused before any test runs.
            try:
                cpu_speed_control = settings_schema.normalize_cpu_share(
                    draft["cpuSpeedControl"],
                    settings_schema.BY_KEY["cpuSpeedControl"].default,
                    legacy=False)
            except ValueError:
                return Response(json.dumps({
                    "ok": False,
                    "message": "CPU Cores Used must be 25%, 50% or 75%."}),
                    status=400, mimetype="application/json")
        if not self._test_inference_lock.acquire(blocking=False):
            return Response(json.dumps({
                "ok": False,
                "message": "A speed test is already running; wait for it "
                           "to finish."}),
                status=409, mimetype="application/json")
        try:
            return self._test_inference_locked(cpu_speed_control, wanted)
        finally:
            self._test_inference_lock.release()

    def _test_inference_locked(self, cpu_speed_control=None, wanted=None):
        """The body of /test_inference; caller holds the one-test lock.
        `wanted` is the Compute Backend to test, else the saved one."""
        wanted = wanted or self.ai_backend
        if cpu_speed_control is None:
            cpu_speed_control = self.cpu_speed_control
        if self.backend is None:
            # Detection plans again itself while it runs.
            self._refresh_cpu_plan()
        topology = getattr(self, "cpu_topology", None)
        if topology is None:
            topology = cpu_affinity.detect_cpu_topology(
                cpu_affinity.read_cpu_topology())
        # The detector's plan function on the detector's topology: the
        # measurement runs on exactly the AI cores detection would use at
        # this share, and never on the sharpness-scoring core.
        plan = cpu_affinity.plan_cpu_sets(
            topology, settings_schema.normalize_cpu_share(
                cpu_speed_control,
                settings_schema.BY_KEY["cpuSpeedControl"].default,
                legacy=True))
        cpus = frozenset(plan.ai)
        shared = self.backend
        if shared is not None:
            if wanted not in (shared.requested, shared.kind):
                return self._other_backend_response(shared)
            if cpus != self.ai_cpus:
                # infer() on another CPU set would restart the daemon the
                # print is being watched with, on the draft's cores.
                return self._speed_test_busy_response(topology)
            # The detector owns its backend; the Speed Test only borrows
            # it. Detection may stop meanwhile: its teardown waits for this
            # measurement, and a backend it has retired starts no daemon
            # (BackendRetired), so the test then runs on a backend of its
            # own instead of leaving an unowned daemon behind.
            try:
                with shared.borrow():
                    return self._measure_inference(shared, cpus, topology, wanted)
            except BackendRetired:
                self._logger.info(
                    "Speed test: detection stopped its inference backend; "
                    "measuring on a temporary one.")
        return self._test_temporary_backend(cpus, topology, wanted)

    def _other_backend_response(self, running):
        """409: detection is running on another backend than the test asks for."""
        return Response(json.dumps({
            "ok": False,
            "busy": True,
            "message": f"Detection is running on the {self._backend_label(running.kind)}. "
                       "Test another Compute Backend when it has stopped."}),
            status=409, mimetype="application/json")

    @staticmethod
    def _backend_label(kind):
        return BACKEND_LABELS.get(kind, CPU_LABEL)

    def _speed_test_busy_response(self, topology):
        """409: detection is running on other cores than the test asks for."""
        cores = len(self.ai_cpus or ())
        pool = len(topology.performance_pool) or 1
        return Response(json.dumps({
            "ok": False,
            "busy": True,
            "message": (f"Detection is running on {cores} of {pool} cores. "
                        "A test at another CPU Cores Used value would "
                        "restart its AI, so it was not run. Test when "
                        "detection has stopped, or save the setting "
                        "first.")}),
            status=409, mimetype="application/json")

    def _test_temporary_backend(self, cpus, topology, wanted):
        """Speed Test on a backend it creates, owns and always stops."""
        try:
            backend = NozcamBackend(
                self.plugin_dir, self._logger, backend=wanted,
                verbose=self._debug_logging_on)
        except AiCannotStart as exc:
            return self._cannot_start_response(exc, wanted)
        except Exception as exc:
            return Response(json.dumps({
                "ok": False,
                "message": f"Inference backend unavailable: {self.redact(str(exc))}"}),
                mimetype="application/json")
        try:
            try:
                # In auto mode a missing accelerator file switches to the
                # CPU fallback here, as detection does; only a forced
                # backend or a missing CPU payload is an error.
                backend.preflight()
            except AiCannotStart as exc:
                return self._cannot_start_response(exc, wanted)
            except Exception as exc:
                return Response(json.dumps({
                    "ok": False,
                    "message": f"Inference backend unavailable: {self.redact(str(exc))}"}),
                    mimetype="application/json")
            try:
                warm, warm_source = self._speed_test_frame()
                # The start's warm-up self-check runs on the camera frame
                # when there is one, else on the backend's own test image
                # (not the no-camera artwork).
                backend.ensure_started(
                    self.scores_threshold, self.img_sensitivity, cpus,
                    warm_image=(warm.decoded if warm_source == "camera"
                                else None))
                # One throwaway check: ExecuTorch grows its arena on the
                # first execute and the JPEG decoder its buffers on the
                # first picture, which is measurable on its own. A camera
                # is not required to benchmark the runner, so the
                # placeholder JPEG keeps the warm-up contract intact
                # offline.
                self._speed_test_check(backend, warm, cpus)
            except AiCannotStart as exc:
                return self._cannot_start_response(exc, wanted)
            except Exception as exc:
                return Response(json.dumps({
                    "ok": False,
                    "message": f"Backend would not start: {self.redact(str(exc))}"}),
                    mimetype="application/json")
            return self._measure_inference(backend, cpus, topology, wanted)
        finally:
            # Never leave a daemon behind. It is a child process holding
            # 146 MB, and one per Test press would accumulate.
            try:
                backend.stop()
            except Exception:
                self._logger.exception(
                    "Could not stop the temporary test daemon.")

    def _measure_inference(self, backend, cpus, topology, wanted):
        """Time one frame on ``backend`` and build the Speed Test answer.

        BackendRetired propagates: the caller borrowed the detector's
        backend and measures on a temporary one instead.
        """
        started = time.monotonic()
        try:
            frame, frame_source = self._speed_test_frame()
            fetch_ms = (time.monotonic() - started) * 1000.0
            # Timed here, around the whole call: the daemon's elapsed time
            # leaves out a decode in Python, and infer()'s the fit.
            checked = time.monotonic()
            self._speed_test_check(backend, frame, cpus)
            check_ms = (time.monotonic() - checked) * 1000.0
            # Sampled here, not after the teardown below: the alarm tracks
            # the voltage right now and clears within milliseconds of the
            # load stopping, so a reading taken once the daemon has been
            # stopped reports a healthy board that was throttled throughout
            # the measurement it is attached to.
            undervoltage = _sample_undervoltage(self._logger)
            round_trip_ms = (time.monotonic() - started) * 1000.0
        except BackendRetired:
            raise
        except AiCannotStart as exc:
            # The detector's own backend is in its retry backoff.
            return self._cannot_start_response(exc, wanted)
        except Exception as exc:
            return Response(json.dumps({
                "ok": False,
                "message": f"{type(exc).__name__}: {self.redact(str(exc))}"}),
                            mimetype="application/json")
        total_ms = round_trip_ms
        self._logger.info(
            "Speed test: %.0f ms per check (decode and model), %.0f ms "
            "fetch, %.0f ms round trip", check_ms, fetch_ms, total_ms)
        # num_threads is what _thread_calculation() actually pinned to, not
        # what the setting asked for -- the two differ, because the lower
        # settings deliberately leave a core for the gcode streamer.
        cores = len(cpus) or 1
        pool_cores = len(topology.performance_pool) or 1
        pool_label = ("performance core" if topology.is_heterogeneous
                      else "core")
        kind = getattr(backend, "kind", None)
        if kind in BACKEND_LABELS:
            # The cores only feed an accelerator: they do not explain its time.
            where = f"on the {BACKEND_LABELS[kind]}"
        elif cpus:
            where = (f"on the {CPU_LABEL}, {cores} of {pool_cores} {pool_label}"
                     f"{'' if pool_cores == 1 else 's'}")
        else:
            # Unavailable plan: nothing was pinned.
            where = f"on the {CPU_LABEL}, not pinned (%s)" % (
                "this system does not pin threads"
                if topology.method == cpu_affinity.NOT_PINNABLE
                else "no confirmed performance core is allowed")
        # per_min is derived from the CHECK time (decode, fit and model, as
        # in detection), and the field names say which is which so a reader
        # does not have to guess.
        per_min = 60000.0 / check_ms if check_ms > 0 else 0.0
        # A sagging supply halves this number, and the user sees only a
        # slow result to blame the detector for. Reporting it beside the
        # figure it explains is the point; a standing banner would separate
        # cause from effect. None where the board cannot report it, and
        # nothing is said then -- "not measurable" is not "healthy".
        power_note = (" -- the board was under-voltage during this test, "
                      "which throttles it below its rated clock; a better "
                      "power supply should raise this"
                      if undervoltage else "")
        frame_note = ("; using the built-in no-camera test image"
                      if frame_source == "placeholder" else "")
        # The canvas of the daemon that ran this frame, for a bug report; the
        # message leaves it out: the board decides it, not the user.
        canvas = getattr(backend, "canvas", None)
        canvas_text = ("%dx%d" % tuple(canvas)) if canvas else None
        # A fallback is the one result a fast-enough number must not hide:
        # 1690 ms on the CPU looks like a slow NPU.
        fallback = self._fallback_info(getattr(backend, "fallback", None))
        fallback_note = ""
        if fallback:
            fallback_note = (f". Ran on the CPU, not on the {fallback['label']} "
                             f"({self._short(fallback['reason'])})")
        return Response(json.dumps({
            "ok": True,
            "backend": kind,
            "requested_backend": wanted,
            "fallback": fallback,
            "check_ms": round(check_ms, 1),
            "canvas": canvas_text,
            "fetch_ms": round(fetch_ms, 1),
            "total_ms": round(total_ms, 1),
            "frame_source": frame_source,
            "per_min_basis": "check_ms",
            "undervoltage": undervoltage,
            "videoMemoryTooLarge": _video_memory_too_large(),
            "message": (f"{check_ms:.0f} ms per check {where} "
                        f"= at most {per_min:.0f} checks/min"
                        f"{frame_note}{power_note}"
                        f"{fallback_note}")}),
                        mimetype="application/json")

    def _cannot_start_response(self, exc, wanted):
        """The Speed Test's answer when no backend passed its start."""
        return Response(json.dumps({
            "ok": False,
            "requested_backend": wanted,
            "ai_unavailable": exc.record(self.redact),
            "message": self.redact(str(exc))}),
            mimetype="application/json")

    def _fallback_info(self, fallback):
        """A backend's fallback record for the browser, reason redacted."""
        if not fallback:
            return None
        kind = fallback.get("from")
        return {"from": kind,
                "label": fallback.get("label")
                or BACKEND_LABELS.get(kind, kind),
                "to": "cpu",
                "reason": self.redact(str(fallback.get("reason") or ""))}

    @staticmethod
    def _short(text, limit=120):
        """``text`` cut to ``limit`` characters for a one-line note."""
        text = " ".join(str(text).split())
        return text if len(text) <= limit else text[:limit - 3] + "..."

    def _speed_test_frame(self):
        """(AnalysisFrame, where it came from) for the Speed Test.

        The camera's picture as detection's camera source delivers it (its
        JPEG, the turn still to apply) under the Undetect Zone of now, as
        detection judges it.

        Speed Test measures the local runner, not camera availability. The
        snapshot test owns camera diagnosis, so an offline or not-yet-set-up
        camera must not prevent users from checking whether inference works:
        then the in-memory no-camera artwork, made a JPEG, goes the same way.
        """
        picture, source = self.camera_picture(), "camera"
        if picture is None:
            picture = Picture(
                self.encode_image_to_jpeg_bytes(
                    self.create_no_camera_image()),
                PictureInfo("placeholder"), time.monotonic())
            source = "placeholder"
        return (AnalysisFrame(picture, self.mask_snapshot(),
                              self._decode_candidate), source)

    def _speed_test_check(self, backend, frame, cpus):
        """One check of `frame` on `backend`, as detection makes it.

        The camera's JPEG goes to the daemon (command 5); Pillow decodes it
        only where detection would too: a daemon without JPEG input, a
        picture it leaves to Pillow, a camera that delivers decoded
        pictures. Same thresholds and CPU set as the detection loop: they
        affect the time, and a mismatch would make ensure_started restart
        the daemon mid-timing.
        """
        return backend.measure_jpeg(
            frame.picture, None if frame.mask is None else frame.mask.packed,
            frame.decoded, self.scores_threshold, self.img_sensitivity, cpus)

    @octoprint.plugin.BlueprintPlugin.route("/backends", methods=["GET"])
    def backends(self):
        """The Compute Backend values this machine can run, for the settings
        menu. Readable by whoever may read settings, like the menu itself."""
        if not Permissions.SETTINGS_READ.can():
            return flask.abort(403)
        return flask.jsonify(
            available=available_backends(plugin_dir=self.plugin_dir))

    @octoprint.plugin.BlueprintPlugin.route("/snapshot_raw", methods=["GET"])
    def snapshot_raw(self):
        """Return an unmasked snapshot for the mask editor."""
        denied = self._require_control()
        if denied is not None:
            return denied
        raw = self.get_snapshot()
        if raw is None:
            return Response(
                json.dumps({"image": self._encode_no_camera_image(),
                            "hasCamera": False}),
                mimetype="application/json",
            )
        return Response(
            json.dumps({"image": self.encode_image_to_base64(raw),
                        "hasCamera": True,
                        "width": raw.size[0], "height": raw.size[1],
                        "maskGrid": MASK_GRID}),
            mimetype="application/json",
        )

    def _running_bot_for(self, channel, token, destination):
        """The running bot for a test of (token, destination), or None.

        Returned only when the channel is enabled as saved, no rebuild is
        pending, and the client itself holds exactly these credentials. A
        saved value equal to the posted one is not enough: a save publishes
        the new values at once while the old bot keeps running until the
        rebuild finishes, and a channel ticked on but not yet saved has no
        bot. The caller sends through the INSTANCE returned here, read once,
        so a Save landing between this check and the send cannot swap in a
        bot for another destination.
        """
        if channel == "telegram":
            enabled, bot = self.enable_telegram, self.telegram_bot
            held = (getattr(bot, "token", None), getattr(bot, "chat_id", None))
        else:
            enabled, bot = self.enable_discord, self.discord_bot
            held = (getattr(bot, "token", None),
                    getattr(bot, "channel_id", None))
        if (enabled and bot is not None
                and not self.channel_setup_running(channel)
                and held == (token, str(destination))):
            return bot
        return None

    def _require_admin_for_draft(self, draft):
        """Refuse a test of unsaved values, or of a channel that is off,
        unless the caller is an admin.

        Returns a 403 Response to return, or None to continue.

        A test of the saved values is open to the USER group. A draft makes
        the server use an address or a token that the caller names, so it
        needs ADMIN.
        """
        if not draft:
            return None
        try:
            if Permissions.ADMIN.can():
                return None
        except Exception:                                   # noqa: BLE001
            # Unresolvable permission: refuse, rather than fall open. The
            # same fail-closed choice _require_control makes.
            pass
        self._logger.warning(
            "Refusing a test of unsaved values or of a channel that is off "
            "from a non-admin caller (%s).", ", ".join(sorted(draft)))
        return Response(
            json.dumps({
                "ok": False,
                "message": "Only an administrator can test unsaved values "
                           "or a channel that is switched off."}),
            status=403, mimetype="application/json")

    def _require_control(self):
        """Refuse the request unless the caller may control this plugin.

        Not a decorator. Permissions.PLUGIN_PINOZCAM_CONTROL is a lazy
        placeholder at import time -- the real permission does not exist
        until OctoPrint has registered it -- so a decorator evaluated while
        the module loads raises AttributeError on every request. Resolving
        it here, per request, is what makes it work.

        Returns a 403 Response to return, or None to continue.
        """
        try:
            permission = Permissions.PLUGIN_PINOZCAM_CONTROL
            if permission.can():
                return None
        except Exception:
            # If the permission cannot be resolved at all, fall back to
            # requiring an admin rather than letting everyone through.
            try:
                if Permissions.ADMIN.can():
                    return None
            except Exception:
                pass
        return self._not_permitted()

    @staticmethod
    def _not_permitted():
        return Response(
            json.dumps({"error": "not permitted"}),
            status=403, mimetype="application/json")

    @staticmethod
    def _may_watch():
        """If the caller may see the camera: OctoPrint's webcam permission,
        or this plugin's own, which shows the pictures of the alerts too."""
        for name in ("WEBCAM", "PLUGIN_PINOZCAM_CONTROL", "ADMIN"):
            try:
                if getattr(Permissions, name).can():
                    return True
            except Exception:                               # noqa: BLE001
                continue            # not resolvable: it opens nothing
        return False

    def get_additional_permissions(self):
        """A permission for the endpoints that see or change things.

        Being logged in is not a sufficient bar for these: snapshot_raw
        returns the unmasked camera view, and test_notify sends a message
        to the owner's phone.
        OctoPrint's own model is that a viewer-level account can watch a
        print but not reconfigure it, and these belong on the other side of
        that line.

        The permission defaults to the admin and user groups, so an
        existing installation keeps working; a read-only account does not
        get it.
        """
        return [
            {
                "key": "CONTROL",
                "name": "Control PiNozCam",
                "description": "Read the raw camera view, and test "
                               "monitoring or alert channels.",
                "roles": ["control"],
                "dangerous": False,
                "default_groups": [octoprint.access.ADMIN_GROUP,
                                   octoprint.access.USER_GROUP],
            }
        ]

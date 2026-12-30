"""OctoPrint camera acquisition and run-bound frame production."""

import base64
import logging
import math
import sys
import threading
import time
from email.message import Message
from functools import partial
from io import BytesIO
from urllib.parse import urlparse

import octoprint.access
import octoprint.plugin
import requests
from PIL import Image

from pinozcam.host import Picture, PictureInfo
from pinozcam.image import ImageMixin
from pinozcam.picture import SnapshotInput

from . import framesource


class CameraMixin(ImageMixin):
    """Mixed into PinozcamPlugin; see the module docstring."""

    _camera_producer_lock = threading.RLock()
    _camera_producer = None

    def picture_info(self):
        """Describe the next raw picture without acquiring it."""
        if (not self.custom_snapshot_url and not self.snap_new_method
                and not self._default_snapshot_url()):
            return None
        geometry = self._raw_geometry_now()
        if geometry[0] == "global":
            url = self._default_snapshot_url()
            if url and url.startswith("file://"):
                geometry = ("global", "", False, False, False)
        return PictureInfo(*geometry)

    def take_picture(self):
        return self._take_picture()

    def camera_picture(self, timeout=None):
        """One picture as detection's camera source delivers it, or None.

        The camera's own JPEG with the turn still to apply (a decoded
        picture only from a camera that delivers those), from a source
        built as for detection and closed before this returns. The Speed
        Test measures what detection does with it. `timeout` defaults to the
        time that a silent stream needs until the snapshots take over: two
        tries (framesource) and the first snapshot.
        """
        timeout = 25.0 if timeout is None else timeout
        try:
            source = self._build_camera_source()
        except Exception as exc:                          # noqa: BLE001
            self._logger.info("No camera picture: %s", self.redact(str(exc)))
            return None
        try:
            frame = source.wait_next(0, threading.Event(), timeout)
            if frame is None:
                return None
            return self._picture_from_frame(source, frame)
        finally:
            self._close_source(source)

    def get_snapshot(self, url_override=None, record_geometry=None, quiet=False, input=None):
        """Legacy platform snapshot API; raw acquisition, core preparation."""
        input = SnapshotInput(self) if input is None else input
        raw = self._take_picture(url_override, record_geometry, quiet)
        if raw is None or not input.current:
            return None
        if record_geometry is None:
            record_geometry = url_override is None
        info = raw.info
        image = self._prepare_source_image(raw.data, (
            info.source, info.detail, info.flip_h, info.flip_v, info.rotate90),
            record_geometry, input=input)
        return image if input.current else None

    def camera_start(self, sink):
        """Replace acquisition without joining any old reader or closer."""
        with self._camera_producer_lock:
            self.camera_stop()
            producer = _CameraProducer(sink)
            self._camera_producer = producer
            producer.thread = threading.Thread(
                target=self._produce_pictures, args=(producer,),
                name="pinozcam-camera", daemon=True)
            producer.thread.start()

    def camera_stop(self):
        with self._camera_producer_lock:
            producer, self._camera_producer = self._camera_producer, None
            if producer is not None:
                producer.stop()

    @staticmethod
    def _sampler_wait(stop, seconds):
        if seconds > 0:
            stop.wait(seconds)
        return not stop.is_set()

    def _build_camera_source(self):
        source = CameraSourceFactory(self, logger=self._logger).create()
        try:
            source.start()
        except Exception:
            self._close_source(source)
            raise
        return source

    def _close_source(self, source):
        try:
            source.close()
        except Exception as exc:
            self._logger.warning("Camera source close failed: %s", type(exc).__name__)

    def _picture_from_frame(self, source, frame):
        # A real FrameSource binds geometry before publishing encoded bytes.
        # Test sources may supply the old three-field EncodedFrame instead.
        info = getattr(frame, "info", None)
        if info is None:
            provider = getattr(getattr(source, "_spec", None), "geometry_provider", None)
            info = provider() if provider is not None else self.picture_info()
        if not isinstance(info, PictureInfo):
            info = PictureInfo(*info)
        return Picture(frame.jpeg_bytes, info, frame.captured_at,
                       getattr(frame, "began_at", -math.inf))

    def _produce_pictures(self, producer):
        """Platform acquisition loop. Every delayed operation owns this sink.

        Setup outages retry at one second; a structural producer failure
        closes the sink and is restarted by the core's bounded run budget.
        FrameSource handles protocol reconnect and its capacity-one IO slot.
        """
        sink, stop = producer.sink, producer.stopped
        source = None
        source_generation = settings_saved = setup = None
        last_sequence = 0
        warned_at = picture_at = 0.0
        try:
            while not stop.is_set() and not sink.closed:
                generation = self._camera_source_generation
                # A second way that works is kept. New camera settings can
                # open the first one, so it is tried again then.
                changed = source_generation != generation
                if (source is not None and not changed
                        and getattr(source, "fallback", False)
                        and settings_saved != self._settings_saved_at()):
                    settings_saved = self._settings_saved_at()
                    changed = setup != self._camera_setup()
                if source is not None and changed:
                    producer.release_source(self._close_source)
                    source = None
                if source is None:
                    source_generation = generation
                    settings_saved = self._settings_saved_at()
                    setup = self._camera_setup()
                    # The source starts its own reader thread, which
                    # inherits this thread's CPUs: place this one first.
                    place = getattr(sink, "place_reader", None)
                    if place is not None:
                        place()
                    try:
                        source = self._build_camera_source()
                    except Exception as exc:
                        now = time.monotonic()
                        if now - warned_at > 30:
                            self._logger.warning(
                                "Camera source unavailable: %s", type(exc).__name__)
                            warned_at = now
                        if not self._sampler_wait(stop, 1.0):
                            break
                        continue
                    producer.set_source(source, self._close_source)
                    last_sequence = 0
                    picture_at, fell_back = time.monotonic(), False
                frame = source.wait_next(last_sequence, stop, 1.0)
                if getattr(source, "fallback", False) and not fell_back:
                    # The second way has its own time for a first picture.
                    picture_at, fell_back = time.monotonic(), True
                if frame is None:
                    # The second way can be an old address without a camera,
                    # and the first one can work again by now.
                    if (getattr(source, "fallback", False)
                            and time.monotonic() - picture_at
                            > framesource.KEEP_WAY_SECONDS
                            and not source.overdue()):
                        producer.release_source(self._close_source)
                        source = None
                    continue
                last_sequence = frame.sequence
                picture_at = time.monotonic()
                if (stop.is_set() or sink.closed
                        or source_generation != self._camera_source_generation):
                    continue
                raw = self._picture_from_frame(source, frame)
                sink.offer(raw, paced=(
                    getattr(source, "fallback", False)
                    or not isinstance(source, framesource.MjpegFrameSource)))
        except Exception as exc:
            if not stop.is_set() and not sink.closed:
                self._logger.exception("Camera producer stopped: %s", type(exc).__name__)
                sink.fail(exc)
        finally:
            producer.release_source(self._close_source)

    @staticmethod
    def _camera_setup():
        """What OctoPrint says of the camera that detection reads, to see
        whether a save changed it; None if unknown. Never log it: an address
        can have a password in it."""
        try:
            # OctoPrint has loaded it since 1.9; before, there is none.
            config = sys.modules["octoprint.webcams"].get_snapshot_webcam().config
        except Exception:                                 # noqa: BLE001
            return None
        compat = getattr(config, "compat", None)
        return (getattr(config, "name", None),
                getattr(config, "canSnapshot", None),
                getattr(compat, "stream", None),
                getattr(compat, "snapshot", None))

    def _settings_saved_at(self):
        """When OctoPrint last wrote its settings file, None if unknown."""
        try:
            return self._settings.settings.last_modified
        except Exception:                                 # noqa: BLE001
            return None

    def initialize_cameras(self):
        """Find the webcam providers OctoPrint offers, if any.

        Re-run on settings save, because a provider plugin may have been
        enabled since startup."""
        self._logger.info("Initialize the camera")
        if hasattr(octoprint.plugin.types, "WebcamProviderPlugin"):
            webcam_type = octoprint.plugin.types.WebcamProviderPlugin
            self.cameras = self._plugin_manager.get_implementations(
                webcam_type)
            self.snap_new_method = True
        else:
            self.cameras = []
            self.snap_new_method = False

    def _encode_no_camera_image(self):
        """Return the cached no-camera placeholder as a data URL."""
        return ("data:image/jpeg;base64,"
                + base64.b64encode(self._no_camera_jpeg()).decode("utf-8"))

    def _global_flips(self):
        """The user's webcam transform, from wherever this OctoPrint keeps it.

        OctoPrint 1.9 moved flipH, flipV and rotate90 into the settings of
        its classic webcam plugin and removed the global keys. Read there,
        they give the default and not the user's choice, and detection is
        not the same on a flipped picture. So the webcam's configuration is
        asked first, and the global keys serve OctoPrint before 1.9.

        For the two paths without a webcam provider: a custom camera URL and
        the default snapshot URL.
        """
        if self.snap_new_method:
            config = self._default_webcam_config()
            if config is not None:
                return (bool(getattr(config, "flipH", False)),
                        bool(getattr(config, "flipV", False)),
                        bool(getattr(config, "rotate90", False)))
        # Only an OctoPrint before 1.9 comes here, or one without a camera.
        return (
            # nosemgrep: BRK-PY-STG-0007
            bool(self._settings.global_get_boolean(["webcam", "flipH"])),
            # nosemgrep: BRK-PY-STG-0008
            bool(self._settings.global_get_boolean(["webcam", "flipV"])),
            # nosemgrep: BRK-PY-STG-0009
            bool(self._settings.global_get_boolean(["webcam", "rotate90"])),
        )

    def _default_snapshot_url(self):
        """The snapshot URL for the last-resort path, or "".

        OctoPrint 1.9 moved `webcam.snapshot` into the settings of its
        classic webcam plugin and removed the global key. So the designated
        snapshot webcam is asked first, and the global key serves OctoPrint
        before 1.9. The debug line tells which of the two gave the URL.
        """
        config = self._default_webcam_config() if self.snap_new_method \
            else None
        if config is not None:
            compat = getattr(config, "compat", None)
            url = getattr(compat, "snapshot", None) if compat else None
            if url:
                self._logger.debug(
                    "Default snapshot URL came from the snapshot webcam's "
                    "configuration, not the legacy webcam.snapshot setting")
                return url
        # nosemgrep: DEP-PY-STG-0002 -- for an OctoPrint before 1.9
        return self._settings.global_get(["webcam", "snapshot"])

    def _default_webcam_config(self):
        """The snapshot webcam's configuration object, or None.

        Separate from _provider_candidates() on purpose: that one enumerates
        every webcam to find one that answers, which is the right question
        when actually taking a picture. Here the question is only "what
        transform did the user configure", so the designated snapshot webcam
        is the answer, and a camera that happens to be unreachable does not
        change it.
        """
        try:
            import octoprint.webcams
            provided = octoprint.webcams.get_snapshot_webcam()
        except Exception as exc:                              # noqa: BLE001
            self._logger.debug("get_snapshot_webcam failed: %s", exc)
            return None
        return getattr(provided, "config", None) if provided else None

    # One JPEG is less than 10 MB, even at 4K. A provider can answer
    # take_webcam_snapshot() with its MJPEG stream, which never ends. With
    # this limit that costs one failed try and not a thread that never ends.
    SNAPSHOT_MAX_BYTES = 16 * 1024 * 1024

    # Time limit for one snapshot, its whole body included. The timeout of
    # requests is for each read, not for the total. An MJPEG stream behind a
    # snapshot URL, a common mistake, sends all the time, so no read times
    # out and each try would run up to the 16 MB of the size limit.
    SNAPSHOT_DEADLINE = 20.0

    def _read_snapshot(self, chunks, deadline=None):
        """b"".join of a provider's byte iterator, with a size bound.

        join, not repeated +=, which copies the whole buffer for each chunk.

        A provider that blocks without yielding cannot be bounded in here:
        the iterator owns the blocking read.
        """
        parts = []
        total = 0
        for chunk in chunks:
            total += len(chunk)
            if total > self.SNAPSHOT_MAX_BYTES:
                raise OSError(
                    f"snapshot passed {self.SNAPSHOT_MAX_BYTES // (1024 * 1024)} "
                    "MB and is still going -- this looks like a stream, "
                    "not a snapshot")
            if deadline is not None and time.monotonic() > deadline:
                raise OSError(
                    f"snapshot still arriving after {self.SNAPSHOT_DEADLINE:.0f} s -- this looks "
                    "like a stream, not a snapshot")
            parts.append(chunk)
        return b"".join(parts)

    def _fetch_snapshot_image(self, url, quiet=False):
        """Fetch one snapshot URL with bounded download and decoding."""
        raw = framesource._fetch_snapshot_bytes(
            url, self.SNAPSHOT_MAX_BYTES, self.SNAPSHOT_DEADLINE)
        return framesource._decode_source_image(raw)

    def _camera_error(self, exc):
        """`exc` for the log. The text of a failed request has the address in
        it, and a camera can have its password there under any name."""
        if not isinstance(exc, requests.RequestException):
            return self.redact(str(exc))
        status = getattr(exc.response, "status_code", None)
        return type(exc).__name__ + (" (HTTP %d)" % status if status else "")

    def _log_camera_failure(self, name, exc):
        """Log one outage line once per camera outage cycle."""
        text = self._camera_error(exc)
        state = self._camera_failures.get(name)
        if state is not None and state["text"] == text:
            state["n"] += 1
            return
        self._camera_failures[name] = {"text": text, "n": 1}
        self._logger.error("Camera %s failed: %s",
                           name if name else "(unnamed)", text)

    def _note_camera_recovered(self, name):
        """Close out a logged outage for `name`, if there was one."""
        state = self._camera_failures.pop(name, None)
        if state is not None:
            self._logger.info(
                "Camera %s is answering again (%d failed attempt%s "
                "suppressed).", name if name else "(unnamed)", state["n"],
                "" if state["n"] == 1 else "s")

    def _provider_candidates(self):
        """(provider, config) pairs in the order snapshots are tried.

        The webcam OctoPrint designates for snapshots comes first: with
        several cameras, "the first provider that answers" need not be
        the one the user pointed at the printer, and the detector, the
        Live Camera toggle and the Undetect Zone must all mean the same
        device. get_snapshot_webcam() also covers a stale designation by
        falling back to the first snapshot-capable webcam itself.

        The other webcams come after it, so a designated camera that is down
        still leaves a picture while another one answers.
        snapshot_source_name records who served, and the Live Camera toggle
        hides itself when that is not the designated one.
        """
        candidates = []
        seen = set()
        try:
            import octoprint.webcams
            provided = octoprint.webcams.get_snapshot_webcam()
        except Exception as exc:
            # Covers OctoPrint < 1.9 too (no octoprint.webcams module),
            # though snap_new_method is False there anyway.
            provided = None
            self._logger.debug("get_snapshot_webcam failed: %s", exc)
        if provided is not None:
            config = getattr(provided, "config", None)
            camera = getattr(provided, "providerPlugin", None)
            if config is not None and camera is not None:
                candidates.append((camera, config))
                seen.add(getattr(config, "name", None))
        for camera in self.cameras:
            try:
                configs = camera.get_webcam_configurations()
            except Exception as exc:
                # A provider that cannot describe itself must not take
                # snapshots down for everyone else.
                self._logger.debug(
                    "Cannot read webcam configuration: %s", exc)
                continue
            for config in configs:
                name = getattr(config, "name", None)
                if name in seen:
                    continue
                seen.add(name)
                candidates.append((camera, config))
        return candidates

    def _raw_geometry_now(self):
        """(source, detail, flipH, flipV, rotate90) for the NEXT snapshot.

        Mirrors get_snapshot()'s own decision order rather than reading
        the global webcam settings for everything, because the three
        paths genuinely disagree:
          * a custom file:// URL never reaches transform_image(), so no
            flip is applied there no matter what the settings say;
          * a WebcamProviderPlugin carries its own flipH/flipV/rotate90 in
            its configuration. OctoPrint 1.9 moved the classic webcam's
            flips out of the global webcam settings, so a settings-only
            guess would miss a flip change on that path entirely -- the
            frame would turn over and the mask would not follow.
        Predicting the FIRST provider config, where get_snapshot() takes
        the first one that answers, is the single approximation here; it
        only matters on a machine with several webcams, one of them dead.
        """
        if self.custom_snapshot_url:
            # A hash, never the URL. The detail is stored in maskSignature,
            # and a camera URL often has its password in it, as in
            # http://user:pass@cam/snap. The detail only has to tell whether
            # the camera is still the same one.
            detail = self._url_fingerprint(self.custom_snapshot_url)
            if self.custom_snapshot_url.startswith("file://"):
                return ("custom", detail, False, False, False)
            return ("custom", detail) + self._global_flips()

        if self.snap_new_method:
            # Same order as get_snapshot() itself -- the point of this
            # method is to predict THAT choice, so they must share it.
            for camera, config in self._provider_candidates():
                detail = "{}/{}".format(
                    getattr(camera, "_identifier", "?"),
                    getattr(config, "name", "") or "?",
                )
                return ("provider", detail,
                        bool(getattr(config, "flipH", False)),
                        bool(getattr(config, "flipV", False)),
                        bool(getattr(config, "rotate90", False)))

        return ("global", "") + self._global_flips()

    def _global_webcam_flags(self):
        """Read webcam flip and rotate flags in one call.

        A second name for _global_flips(), so the two can never differ.
        """
        return self._global_flips()

    def _take_picture(self, url_override=None, record_geometry=None,
                      quiet=False):
        """Fetch one unmasked frame, or None if unavailable."""
        captured_at = time.monotonic()
        url = (self.custom_snapshot_url if url_override is None
               else url_override)
        if record_geometry is None:
            record_geometry = url_override is None
        if url:
            self._logger.debug("Using custom URL")
            try:
                if url.startswith("file://"):
                    # Handle local file paths
                    file_path = url.partition('file://')[2]
                    with open(file_path, "rb") as file:
                        img = Image.open(file)
                        img.load()
                        return Picture(img.copy(), PictureInfo(
                            "custom", self._url_fingerprint(url)), captured_at)

                else:
                    # Classify HTTP URLs before reading; they may be MJPEG.
                    kind = _classify_custom_url(url)
                    if kind == "mjpeg":
                        img = _grab_one_mjpeg_frame(
                            url, logger=self._logger)
                    else:
                        img = self._fetch_snapshot_image(url, quiet=quiet)
                    # Bind the raw geometry before the core prepares the
                    # picture: the mask signature stores the aspect ratio of
                    # the source. The flags are read once, for the record and
                    # for the transform. With two reads, a settings save
                    # between them gave the picture a record of flips that it
                    # did not have. The record has a hash and not the URL,
                    # which can contain a password.
                    flip_h, flip_v, rotate = self._global_webcam_flags()
                    geometry = (
                        "custom", self._url_fingerprint(url),
                        flip_h, flip_v, rotate)
                    return Picture(img, PictureInfo(*geometry), captured_at)
            except requests.RequestException as e:
                if not quiet:
                    self._logger.error(
                        "Failed to fetch custom snapshot URL (%s)",
                        type(e).__name__)
                return None
            except ValueError as e:
                # The camera answered, but neither with an MJPEG stream nor
                # with a still image. The text has only the Content-Type in
                # it, never the URL; redact() is for safety.
                if not quiet:
                    self._logger.error(
                        "Custom snapshot URL did not answer usably: %s",
                        self.redact(str(e)))
                return None
            except OSError as e:
                if not quiet:
                    self._logger.error(
                        "Failed to open local file from custom snapshot "
                        "URL: %s", self.redact(str(e)))
                return None

        if self.snap_new_method:
            for camera, config in self._provider_candidates():
                try:
                    # The documented parameter is the webcam's name.
                    # OctoPrint's classic webcam ignores it, but another
                    # provider can look its webcam up by it.
                    snapshot_iter = camera.take_webcam_snapshot(
                        getattr(config, "name", ""))
                    snapshot = self._read_snapshot(snapshot_iter)

                    must_flip_h = config.flipH
                    must_flip_v = config.flipV
                    must_rotate = config.rotate90

                    # Create an Image object from the snapshot bytes
                    img = Image.open(BytesIO(snapshot))
                    # The geometry of this camera, not a predicted one. The
                    # prediction names the designated webcam. When that one is
                    # down and another one answers, the picture would be
                    # filed under flips that it does not have, and the
                    # Undetect Zone would be realigned to a wrong place. The
                    # shape is that of _snapshot_geometry_now().
                    geometry = (
                        "provider",
                        "{}/{}".format(
                            getattr(camera, "_identifier", "?"),
                            getattr(config, "name", "") or "?"),
                        bool(must_flip_h), bool(must_flip_v),
                        bool(must_rotate))
                    img.load()
                    raw_picture = Picture(img.convert("RGB"), PictureInfo(*geometry), captured_at)
                    # Which camera answered. Normally this is the designated
                    # snapshot webcam, which is tried first. When another one
                    # answered, the Live Camera toggle sees the difference and
                    # hides itself, so it never streams a camera that the
                    # detector does not watch.
                    self.snapshot_source_name = getattr(
                        config, "name", None)
                    self._note_camera_recovered(self.snapshot_source_name)
                    return raw_picture
                except Exception as e:
                    if not quiet:
                        self._log_camera_failure(
                            getattr(config, "name", None), e)

        self._logger.debug("Falling back to default snapshot method")
        # Not a provider, so no identity to compare -- the Live Camera
        # toggle stays hidden rather than guessing.
        self.snapshot_source_name = None
        snapshot = None
        snapshot_url = self._default_snapshot_url()
        if not snapshot_url:
            if not quiet:
                self._logger.error("No snapshot URL configured")
            return None

        try:
            if snapshot_url.startswith("file://"):
                # Handling local file paths
                file_path = snapshot_url.partition('file://')[2]
                with open(file_path, "rb") as file:
                    # copy() inside the with block. Pillow is lazy: an image
                    # left open past its file has a working .size and then
                    # raises ValueError at the first real access, which no
                    # except clause below catches.
                    img = Image.open(file).copy()
            else:
                # Handling URLs
                img = self._fetch_snapshot_image(snapshot_url, quiet=quiet)

            # One read, for the record and for the transform, as on the
            # custom URL path above. "global" and "" are the names of this
            # path in _raw_geometry_now().
            must_flip_h, must_flip_v, must_rotate = \
                self._global_webcam_flags()
            if snapshot_url.startswith("file://"):
                must_flip_h = must_flip_v = must_rotate = False
            geometry = ("global", "", must_flip_h, must_flip_v, must_rotate)
            return Picture(img, PictureInfo(*geometry), captured_at)
        except requests.RequestException as e:
            if not quiet:
                self._logger.error("Failed to fetch default snapshot: %s",
                                   self._camera_error(e))
            return None
        except OSError as e:
            if not quiet:
                self._logger.error("Failed to open local snapshot file: %s",
                                   self.redact(str(e)))
            return None


class _CameraProducer:
    def __init__(self, sink, stopped=None):
        self.sink = sink
        self.stopped = stopped if stopped is not None else threading.Event()
        self.lock = threading.Lock()
        self.source = None
        self.thread = None

    def set_source(self, source, close):
        with self.lock:
            if not self.stopped.is_set():
                self.source = source
                return
        close(source)

    def release_source(self, close):
        with self.lock:
            source, self.source = self.source, None
        if source is not None:
            close(source)

    def stop(self):
        self.stopped.set()
        with self.lock:
            source, self.source = self.source, None
        if source is not None:
            def close():
                try:
                    source.close()
                except Exception:
                    pass
            threading.Thread(target=close, name="pinozcam-camera-close", daemon=True).start()


# A webcam's flip and rotation flags are read again after this time. One read
# asks every webcam plugin for all its settings: 2.9 ms of CPU on a Jetson
# Orin, too much for each of 30 pictures a second.
GEOMETRY_KEEP_SECONDS = 1.0


def _keep(read, seconds=GEOMETRY_KEEP_SECONDS):
    """A function that answers with read()'s last result for `seconds`."""
    kept = []

    def current():
        now = time.monotonic()
        if not kept or now - kept[0][0] >= seconds:
            kept[:] = [(now, read())]
        return kept[0][1]
    return current


class CameraSourceUnavailable(Exception):
    """No FrameSource can be built from the current configuration.

    One exception for every reason: a custom URL that does not answer, or
    answers with neither MJPEG nor a still image; no snapshot webcam in
    OctoPrint; or a designated webcam with neither a compatible MJPEG stream
    nor a snapshot URL, whose plugin takes no snapshots.
    """


def _classify_content_type(content_type):
    """The media type of a Content-Type header: lower case, no parameters.

    Not mjpegstream.parse_boundary(): multipart/x-mixed-replace is an MJPEG
    stream here also when its boundary is missing or malformed.
    MjpegFrameSource finds that when it connects, and tries again.
    """
    message = Message()
    message["content-type"] = content_type or ""
    return message.get_content_type()


def _classify_custom_url(url):
    """Classify an HTTP(S) URL as "mjpeg" or "snapshot"."""
    response = requests.get(
        url, stream=True,
        timeout=(framesource.SNAPSHOT_CONNECT_TIMEOUT,
                 framesource.SNAPSHOT_READ_TIMEOUT))
    try:
        response.raise_for_status()
        media_type = _classify_content_type(
            response.headers.get("Content-Type", ""))
    finally:
        response.close()
    if media_type == "multipart/x-mixed-replace":
        return "mjpeg"
    if media_type.startswith("image/"):
        return "snapshot"
    raise ValueError(
        f"unrecognised Content-Type {media_type!r} -- neither an MJPEG stream nor "
        "a still image")


def _grab_one_mjpeg_frame(
        url, logger=None,
        timeout=framesource.MJPEG_CONNECT_TIMEOUT
        + framesource.MJPEG_STALL_TIMEOUT):
    """One decoded frame from the MJPEG stream at `url`, or raise.

    For a custom URL that _classify_custom_url() calls "mjpeg".
    _fetch_snapshot_image() cannot read it: it takes the whole body for one
    JPEG, and a stream has no end. This uses the reader of detection,
    MjpegFrameSource, for one frame and always closes it again, so no reader
    thread stays behind.

    Raises OSError when no frame arrives within `timeout`. The reader tries
    again after every connection or HTTP error, so an address that does not
    answer and a stream that is silent look the same here. Also raises what
    _decode_source_image() raises for a frame that is damaged.

    `timeout` defaults to the longest time that one connection can take.
    `logger` gets the lines of the reader; without it they go to the logger
    of framesource.py, which the plugin does not configure.
    """
    identity = CameraMixin._url_fingerprint(url)
    # No geometry provider: the caller binds the flags to the picture.
    spec = framesource.SourceSpec("mjpeg", identity, url, None)
    source = framesource.MjpegFrameSource(spec, logger=logger)
    try:
        source.start()
        frame = source.wait_next(0, threading.Event(), timeout)
    finally:
        source.close()
    if frame is None:
        raise OSError(
            f"no frame received from MJPEG stream within {timeout:.0f} s")
    return framesource._decode_source_image(frame.jpeg_bytes)


def _is_hls_or_webrtc_stream_url(url):
    """True if `url` is HLS or WebRTC.

    OctoPrint's own webcam view changes players on the same signs. Neither
    is something that an <img> tag or the MJPEG parser can read.

    Parsed, not compared as text: endswith(".m3u8") misses a URL like
    /stream.m3u8?token=..., and startswith("webrtc") takes a path that only
    begins with those letters. ApiMixin._stream_info() (api.py) uses this
    function too, so the two always agree.
    """
    parts = urlparse(url)
    return (parts.scheme.lower().startswith("webrtc")
            or parts.path.lower().endswith(".m3u8"))


def _is_webrtc_stream_url(url):
    """True if `url` is a WebRTC stream OctoPrint's own player plays:
    scheme exactly webrtc or webrtcs (OctoPrint's validateWebcamUrl
    accepts those two and no other "webrtc..." scheme) and a host. The
    tab's live view plays these itself (static/js/pinozcam_live.js);
    every other HLS/WebRTC URL stays excluded."""
    parts = urlparse(url)
    return parts.scheme.lower() in ("webrtc", "webrtcs") and bool(parts.netloc)


def _is_fetchable_stream_url(url):
    """True if `url` is an absolute http(s) URL, neither HLS nor WebRTC.

    The classic webcam of OctoPrint has a relative stream URL by default,
    like "/webcam/?action=stream". The browser resolves it against the page,
    but there is no page here. requests raises MissingSchema for it, which
    MjpegFrameSource takes for an outage and tries again for good. So such a
    URL is no stream for detection, and the snapshots are used.
    """
    parts = urlparse(url)
    if parts.scheme.lower() not in ("http", "https"):
        return False
    return not _is_hls_or_webrtc_stream_url(url)


class CameraSourceFactory:
    """Build one frame source from a custom URL or OctoPrint webcam config."""

    def __init__(self, plugin, logger=None):
        """Bind the plugin configuration used to select a frame source."""
        self._plugin = plugin
        self._logger = logger or getattr(plugin, "_logger", None) \
            or logging.getLogger(__name__)

    def create(self):
        """Return a new unstarted source or raise CameraSourceUnavailable."""
        custom_url = self._plugin.custom_snapshot_url
        if custom_url:
            return self._from_custom_url(custom_url)
        return self._from_provider()

    def _from_custom_url(self, url):
        """Build a source from the configured custom URL."""
        identity = self._plugin._url_fingerprint(url)

        @_keep
        def geometry():
            flips = ((False, False, False) if url.startswith("file://")
                     else self._plugin._global_flips())
            return PictureInfo("custom", identity, *flips)
        if url.startswith("file://"):
            spec = framesource.SourceSpec("file", identity, url, geometry)
            self._logger.info("Camera source: static file (%s)", identity)
            return framesource.StaticFileFrameSource(
                spec, logger=self._logger)
        try:
            kind = _classify_custom_url(url)
        except ValueError as exc:
            # This controlled error contains a response header, not the URL.
            raise CameraSourceUnavailable(
                f"the custom camera URL did not answer usably: {exc}") from exc
        except requests.RequestException as exc:
            # Exception text may contain URL credentials.
            raise CameraSourceUnavailable(
                f"the custom camera URL did not answer usably: {type(exc).__name__}") from exc
        spec = framesource.SourceSpec(kind, identity, url, geometry)
        if kind == "mjpeg":
            self._logger.info(
                "Camera source: custom URL, MJPEG stream (%s)", identity)
            return framesource.MjpegFrameSource(spec, logger=self._logger)
        self._logger.info(
            "Camera source: custom URL, HTTP snapshot (%s)", identity)
        return framesource.HttpSnapshotFrameSource(spec, logger=self._logger)

    def _from_provider(self):
        """Build a source from OctoPrint's designated snapshot webcam."""
        try:
            import octoprint.webcams
            provided = octoprint.webcams.get_snapshot_webcam()
        except Exception as exc:
            # Keep the user-facing error independent of provider internals.
            self._logger.debug("get_snapshot_webcam failed: %s", exc)
            raise CameraSourceUnavailable(
                "could not ask OctoPrint for its designated snapshot "
                f"webcam: {type(exc).__name__}") from exc
        config = getattr(provided, "config", None)
        if config is None:
            raise CameraSourceUnavailable(
                "no snapshot webcam is configured in OctoPrint")
        name = getattr(config, "name", "") or "?"
        camera = getattr(provided, "providerPlugin", None)
        provider_detail = "{}/{}".format(
            getattr(camera, "_identifier", "?"), name)

        @_keep
        def geometry():
            # Webcam settings may replace the config object. Read the live
            # flags for THIS source's provider/name, even after designation
            # moves to another camera; the source still reads its own URL.
            current_config = config
            for candidate, candidate_config in self._plugin._provider_candidates():
                detail = "{}/{}".format(
                    getattr(candidate, "_identifier", "?"),
                    getattr(candidate_config, "name", "") or "?")
                if detail == provider_detail:
                    current_config = candidate_config
                    break
            return PictureInfo("provider", provider_detail,
                               bool(getattr(current_config, "flipH", False)),
                               bool(getattr(current_config, "flipV", False)),
                               bool(getattr(current_config, "rotate90", False)))
        compat = getattr(config, "compat", None)
        stream_url = getattr(compat, "stream", None)
        if stream_url and not _is_fetchable_stream_url(stream_url):
            # Relative, HLS and WebRTC stream URLs are not MJPEG sources.
            self._logger.debug(
                "Camera source: OctoPrint webcam %s's stream URL is "
                "not directly fetchable (relative, HLS or WebRTC); "
                "trying its snapshot URL instead", provider_detail)
            stream_url = None
        provider = None
        take = getattr(camera, "take_webcam_snapshot", None)
        if getattr(config, "canSnapshot", False) and callable(take):
            provider = partial(take, getattr(config, "name", ""))
        snapshot_url = getattr(compat, "snapshot", None)
        if (provider is not None and snapshot_url
                and not _is_fetchable_stream_url(snapshot_url)):
            # A relative address is for the browser; its plugin knows better.
            snapshot_url = None
        snapshots = None
        if snapshot_url or provider is not None:
            identity = (self._plugin._url_fingerprint(snapshot_url)
                        if snapshot_url else provider_detail)
            spec = framesource.SourceSpec(
                "snapshot", identity, snapshot_url, geometry)
            snapshots = framesource.HttpSnapshotFrameSource(
                spec, logger=self._logger, provider=provider)
        if stream_url:
            identity = self._plugin._url_fingerprint(stream_url)
            spec = framesource.SourceSpec(
                "mjpeg", identity, stream_url, geometry)
            self._logger.info(
                "Camera source: OctoPrint webcam %s, MJPEG stream",
                provider_detail)
            return framesource.MjpegFrameSource(
                spec, logger=self._logger, snapshots=snapshots)
        if snapshots is not None:
            self._logger.info(
                "Camera source: OctoPrint webcam %s, %s", provider_detail,
                "HTTP snapshot" if snapshot_url
                else "snapshots through its plugin")
            return snapshots
        raise CameraSourceUnavailable(
            f"OctoPrint's designated snapshot webcam {provider_detail} has neither a "
            "compatible MJPEG stream nor a snapshot")

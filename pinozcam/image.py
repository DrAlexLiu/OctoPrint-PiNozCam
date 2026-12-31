"""Pure image preparation and rendering shared by the detection core."""
import base64
import hashlib
import logging
import os
import threading
import time
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from . import cropdec
from .host import Picture
from .logthrottle import RepeatLimiter
from .picture import SnapshotInput


def url_fingerprint(url):
    """A stable opaque URL identity that exposes no URL components."""
    return "url#" + hashlib.sha256((url or "").encode("utf-8")).hexdigest()[:16]


def masked_image(image, mask):
    """`image` as RGB under `mask`, a MaskSnapshot or None (nothing drawn);
    the input itself when nothing changes it, so treat it as read-only."""
    if mask is not None:
        return mask.paint(image)
    return image if image.mode == "RGB" else image.convert("RGB")


# The tag that tells a viewer to turn the picture before showing it.
EXIF_ORIENTATION = 0x0112


# Flip left-right, then top-bottom, then 90 degrees to the left: all in one
# step, so that there is one more picture in the memory and not two.
TURNS = {
    (True, False, False): Image.FLIP_LEFT_RIGHT,
    (False, True, False): Image.FLIP_TOP_BOTTOM,
    (True, True, False): Image.ROTATE_180,
    (False, False, True): Image.ROTATE_90,
    (True, False, True): Image.TRANSPOSE,
    (False, True, True): Image.TRANSVERSE,
    (True, True, True): Image.ROTATE_270,
}


def _shown_as_decoded(picture):
    """True when a browser shows this camera JPEG as detection sees it.

    Not while the core has a turn to apply, and not with an EXIF
    orientation: browsers follow that, the decode for detection does not,
    and the boxes would lie elsewhere on the picture.
    """
    info = picture.info
    if info.flip_h or info.flip_v or info.rotate90:
        return False
    try:
        with Image.open(BytesIO(picture.data)) as header:
            return header.getexif().get(EXIF_ORIENTATION, 1) in (0, 1)
    except Exception:                                       # noqa: BLE001
        return False                    # the decode says what is wrong


class AnalysisFrame:
    """The picture of one verdict, as it was when it was judged.

    Everything that shows a verdict takes its pixels from here -- the live
    view (FrameStore), the evidence, the alert -- so they are always the
    pixels its boxes belong to. It keeps the candidate itself and the
    Undetect Zone of that moment, and never looks at a newer frame or at
    the zone as it is now.

    A camera JPEG stays one until somebody needs pixels (image(), copy(),
    jpeg()). Those decode, for tens of milliseconds on a small board: call
    them without a lock of the core.
    """

    def __init__(self, source, mask, decode):
        """source: the candidate, a Picture or a turned PIL image.
        mask: the MaskSnapshot it is judged under, or None.
        decode: Picture -> turned RGB image, or None when Pillow cannot
        read it (DetectMixin._decode_encoded_frame)."""
        self.picture = source if isinstance(source, Picture) else None
        self.mask = mask
        self._decode = decode
        self._image = (None if self.picture is not None
                       else masked_image(source, mask))

    @property
    def size(self):
        """(width, height) as shown: the pixels its boxes are in."""
        if self._image is not None:
            return self._image.size
        size = cropdec.jpeg_size(self.picture.data)
        return size[::-1] if self.picture.info.rotate90 else size

    def image(self):
        """The turned and masked RGB picture, read-only, or None when Pillow
        cannot read it."""
        if self._image is not None:
            return self._image
        decoded = self._decode(self.picture)
        return None if decoded is None else masked_image(decoded, self.mask)

    def decoded(self):
        """image(), kept from now on: for a verdict that needed the pixels
        in Python, so that showing it does not decode them again."""
        self._image = self.image()
        return self._image

    def copy(self):
        """image() as a picture of the caller's own, to draw on."""
        image = self.image()
        return image.copy() if image is self._image else image

    def jpeg(self, encode):
        """The picture for a browser, or None when it cannot be read: the
        camera's own JPEG when that shows the same, else `encode` of it."""
        if (self.picture is not None and self.mask is None
                and _shown_as_decoded(self.picture)):
            return self.picture.data
        image = self.image()
        return None if image is None else encode(image)


class ImageMixin:
    """Image operations; acquisition is supplied by Host.take_picture."""
    _logged_transform = None
    font = None
    _no_camera_cache = None
    _url_fingerprint = staticmethod(url_fingerprint)

    def _snapshot_geometry_now(self):
        """Predict plain geometry through Host.picture_info, without a grab."""
        info = self.picture_info()
        if info is None:
            return ("unavailable", "", False, False, False)
        return (info.source, info.detail, info.flip_h, info.flip_v, info.rotate90)

    SYSTEM_FONTS = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
    )


    def load_font(self, font_size=28):
        """Return a scalable system or built-in font without raising."""
        for path in self.SYSTEM_FONTS:
            if not os.path.exists(path):
                continue
            try:
                return ImageFont.truetype(path, font_size)
            except (OSError, ImportError):
                continue
        try:
            return ImageFont.load_default(size=font_size)
        except (TypeError, ImportError):
            # Pillow before 10.1 has no size. A Pillow that was built without
            # FreeType (OctoPrint's Docker image for 32-bit ARM) raises
            # ImportError for every font but its own small one.
            return ImageFont.load_default()


    def initialize_font(self, font_size=28):
        """Load the label font once and cache it on the instance."""
        self.font = self.load_font(font_size)
        self._logger.info("Label font: %s",
                          getattr(self.font, "path", "Pillow built-in"))


    def transform_image(self, img, must_flip_h, must_flip_v, must_rotate):
        """Apply webcam flip/rotate transforms to a frame."""
        if must_flip_h or must_flip_v or must_rotate:
            # Logged on a change, not per frame: at the default sampling
            # interval of 200 ms that would be 18,000 lines an hour. Once is
            # worth it, because a wrong flip is invisible in the numbers and
            # obvious in this line.
            flags = (bool(must_flip_h), bool(must_flip_v), bool(must_rotate))
            if flags != self._logged_transform:
                self._logged_transform = flags
                self._logger.info(
                    "Transformations : FlipH=%s, FlipV=%s Rotate=%s",
                    must_flip_h, must_flip_v, must_rotate)

            img = img.transpose(TURNS[flags])
        return img


    def _prepare_source_image(self, image, geometry, record_geometry=True, input=None):
        """Optionally record source geometry and apply transforms."""
        if record_geometry:
            if input is None:
                self._note_source_frame(image, geometry)
            else:
                self._note_source_frame(image, geometry, input=input)
        return self.transform_image(
            image, geometry[2], geometry[3], geometry[4])


    # (key, box) of the last sharpness_box() answer; see there.
    _sharpness_box_cache = None
    # Edge of the sharpness square on this board; read once, see there.
    _sharpness_size = None
    # Why the camera's last picture went to Pillow although the daemon scores
    # the frames, for the status; None while it takes them.
    unread_picture = None
    # At most one log line per such reason in this many seconds (a camera can
    # send 30 pictures a second).
    CROP_FALLBACK_LOG_INTERVAL = 600.0
    _crop_fallback_log = None


    def sharpness_size(self):
        """Edge of this board's sharpness square; the hardware is read once."""
        if self._sharpness_size is None:
            from .nozcam_backend import board_sharpness_size
            self._sharpness_size = board_sharpness_size()
        return self._sharpness_size


    def sharpness_box(self, size):
        """(left, top, w, h) of the sharpness crop of a turned frame `size`.

        A sharpness_size() square at the centre of the largest area
        the Undetect Zone leaves to detection (the zone marks background,
        so the print is in what is left), or at the frame centre without a
        zone, with a suspended one, or with one covering at most 10 %.
        Recomputed only when the frame size or the zone changes.
        """
        data = (None if getattr(self, "mask_warning", None)
                else getattr(self, "mask_image_data", None))
        key = (tuple(size), data)
        cached = self._sharpness_box_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        centre = None
        matrix_of = getattr(self, "_mask_matrix", None)
        if data and "1" in data and matrix_of is not None:
            centre = cropdec.roi_centre(matrix_of(data))
        box = cropdec.sharpness_box(size[0], size[1], centre,
                                    self.sharpness_size())
        self._sharpness_box_cache = (key, box)
        return box


    def measure_sharpness(self, image):
        """High-pass energy of the sharpness crop of a turned frame.

        Pillow, without NumPy. The daemon computes the identical number
        from the camera JPEG (crop_score) without decoding the frame.
        """
        return cropdec.pillow_sharpness(image, self.sharpness_box(image.size))


    def crop_score(self, picture, scorer):
        """(score, source size) of a camera JPEG from its sharpness crop.

        `scorer` is the daemon's scoring thread (NativeFrameBuffer.scorer).
        None means "use the Pillow path": a decoded PIL picture, or a JPEG
        the daemon does not score (progressive, CMYK, arithmetic, corrupt)
        -- Pillow decides what to make of those.
        """
        data = picture.data
        if not isinstance(data, bytes):
            return None
        size = cropdec.jpeg_size(data)
        if size is None:
            self._note_crop_fallback("not a baseline single-picture JPEG",
                                     None, logging.WARNING)
            return None
        width, height = size
        info = picture.info
        turned = (height, width) if info.rotate90 else (width, height)
        rect = cropdec.source_rect(
            width, height, self.sharpness_box(turned),
            info.flip_h, info.flip_v, info.rotate90)
        status, score = scorer.score(data, rect, info.rotate90)
        if status == cropdec.UNSUPPORTED:
            self._note_crop_fallback("unsupported JPEG", size,
                                     logging.WARNING)
            return None
        if status != cropdec.OK:
            self._note_crop_fallback("decode error %d" % status, size,
                                     logging.INFO)
            return None
        self.unread_picture = None
        return score, size

    def _note_crop_fallback(self, reason, size, level):
        """Note a frame sent to the Pillow path; the log line is rate-limited
        per reason. `level`: a kind of picture the daemon never reads is a
        warning, once; a damaged one is not."""
        self.unread_picture = "the daemon cannot read %s (%s)" % (
            "a %dx%d camera picture" % size if size else "a camera picture",
            reason)
        limiter = self._crop_fallback_log
        if limiter is None:
            limiter = self._crop_fallback_log = RepeatLimiter(
                self.CROP_FALLBACK_LOG_INTERVAL)
        dropped = limiter.admit(reason)
        if dropped is None:
            return
        self._logger.log(
            logging.INFO if dropped else level,
            "Sharpness filter: %s; Pillow does, at the Sampling "
            "Interval%s", self.unread_picture,
            " (%d more since the last line)" % dropped if dropped else "")


    def decoded_view(self, held):
        """A stored live frame as a turned RGB PIL image, or None.

        The sampler keeps the camera's JPEG (a Picture) when the daemon
        scored it, and a decoded image otherwise; this decodes the former
        on demand with the detector's own decode.
        """
        if not isinstance(held, Picture):
            return held
        return self._decode_encoded_frame(held, self._view_decode_warnings())


    def _view_decode_warnings(self):
        """The rate-limit state of live-view decode failures."""
        warnings = getattr(self, "_view_warnings", None)
        if warnings is None:
            warnings = self._view_warnings = {"count": 0, "at": 0.0}
        return warnings


    def live_view_jpeg(self, held):
        """The live-view JPEG of a stored camera frame.

        The camera's own JPEG is served as it is when nothing would change
        it: no turn left to apply and no Undetect Zone to paint. Anything
        else is decoded, masked and re-encoded.
        """
        if isinstance(held, Picture):
            if not self.mask_paints() and _shown_as_decoded(held):
                return held.data
            held = self.decoded_view(held)
            if held is None:
                return self._no_camera_jpeg()
        return self.encode_image_to_jpeg_bytes(self.apply_mask_to_image(held))


    def analysis_jpeg(self, frame):
        """The JPEG of a published analysis frame, or None when it cannot be
        read. `frame` is what publish_analysis() stored: an AnalysisFrame,
        or a turned and masked PIL image."""
        if isinstance(frame, AnalysisFrame):
            return frame.jpeg(self.encode_image_to_jpeg_bytes)
        return self.encode_image_to_jpeg_bytes(frame)


    def boxes_to_draw(self, scores, boxes):
        """The (box, score) pairs the annotated view shows.

        One definition for the display rule, used both by
        draw_response_data below and by the /check payload the browser
        draws its canvas from -- so the two views can never disagree
        about which detections are visible.

        A `break`, not a filter: the scores arrive sorted, the highest
        first (the backend's NMS guarantees it).
        """
        shown = []
        for box, score in zip(boxes, scores):
            if score < self.scores_threshold:
                break
            shown.append((box, score))
        return shown


    def draw_response_data(self, scores, boxes, labels, severity, image,
                           shown=None):
        """Render inference boxes and labels onto the image.

        `shown` is what boxes_to_draw() said when the frame was judged; the
        threshold it uses may be another one by now.
        """
        draw = ImageDraw.Draw(image)
        color = "green"  # Default color for bounding boxes

        # The color tells the severity. The browser draws the same colors
        # (pinozcam.js, drawOverlay): change both together.
        if severity > 0.66:
            color = "red"
        elif severity > 0.33:
            color = "yellow"

        for box, score in (self.boxes_to_draw(scores, boxes)
                           if shown is None else shown):
            x1, y1, x2, y2 = box
            draw.rectangle([(x1, y1), (x2, y2)], outline=color, width=2)

            # Text to be drawn
            spaghetti_text = ""
            score_text = f"{score:.2f}"  # Format the score to two decimal places

            # Adjust text position so it does not overlap with the bounding box
            spaghetti_text_position = (x1, y1 - 32)
            score_text_position = (x2 - 56, y1 - 26)

            # Ensure the text stays within the image boundaries
            if spaghetti_text_position[1] < 0:
                spaghetti_text_position = (x1, y2 + 5)
            if score_text_position[1] < 0:
                score_text_position = (x2 - 5, y2 + 5)

            # Draw text
            draw.text(
                spaghetti_text_position, spaghetti_text,
                fill=color, font=self.font)
            draw.text(score_text_position, score_text, fill=color, font=self.font)

        return image


    def create_image_with_text(self, text, image_size=None, text_color="black"):
        """A plain image with centred text, for placeholders.

        Loads the font itself if startup has not run yet -- a blueprint
        route can be reached before on_after_startup."""
        if image_size is None:
            image_size = (self.proc_img_width, self.proc_img_height)

        # Create a blank image
        image = Image.new('RGB', image_size, (255, 255, 255))
        draw = ImageDraw.Draw(image)

        # self.font is None until on_after_startup, and a blueprint route can
        # be reached before that. The caller wants a picture with words on
        # it, not a specific typeface.
        font = self.font
        if font is None:
            font = self.load_font(28)

        mask = font.getmask(text)
        bbox = mask.getbbox()
        if bbox is None:
            # An empty or whitespace-only string has no ink and therefore no
            # bounding box.
            x = y = 0
        else:
            x = (image.width - (bbox[2] - bbox[0])) / 2
            y = (image.height - (bbox[3] - bbox[1])) / 2

        draw.text((x, y), text, fill=text_color, font=font)

        return image


    NO_CAMERA_SUPERSAMPLE = 2


    def create_no_camera_image(self, image_size=None):
        """The "no camera" placeholder: black screen, "NO SIGNAL" in gray.

        It looks like the --blank picture of ustreamer on purpose. That one
        says that the camera device is offline. This one says that PiNozCam
        got no picture: the address of the custom camera is wrong, or the
        network failed, and the camera itself may work. For the user who
        looks at the webcam view it is the same problem.

        It is drawn and not loaded from a file, so it cannot be missing. Its
        size is the placeholder size (proc_img_width x proc_img_height), not
        the model canvas.

        All geometry is a fraction of the shorter side, so it is correct at
        any size and any aspect ratio.
        """
        if image_size is None:
            image_size = (self.proc_img_width, self.proc_img_height)
        scale = self.NO_CAMERA_SUPERSAMPLE
        width, height = image_size[0] * scale, image_size[1] * scale
        side = min(width, height)
        image = Image.new("RGB", (width, height), (0, 0, 0))
        draw = ImageDraw.Draw(image)

        text = "NO SIGNAL"
        gray_white = (176, 176, 176)
        font = self.load_font(int(round(side * 0.09)))
        mask = font.getmask(text)
        bbox = mask.getbbox()
        if bbox is None:
            x, y = width / 2.0, height / 2.0
        else:
            x = (width - (bbox[2] - bbox[0])) / 2.0 - bbox[0]
            y = (height - (bbox[3] - bbox[1])) / 2.0 - bbox[1]
        draw.text((x, y), text, fill=gray_white, font=font)

        return image.resize(image_size, Image.LANCZOS)


    def encode_image_to_jpeg_bytes(self, image):
        """A PIL image as plain JPEG bytes, for /frame.jpg.

        No base64: it makes every transfer 33% larger and costs a decode on
        the other side. convert("RGB") is defensive -- placeholder images can
        be RGBA/L, and JPEG cannot store either.
        """
        buffered = BytesIO()
        image.convert("RGB").save(buffered, format="JPEG")
        return buffered.getvalue()


    def encode_image_to_base64(self, image):
        """
        Encodes a PIL Image object to a base64 string for easy embedding or storage.
        """
        buffered = BytesIO()
        image.convert("RGB").save(buffered, format="JPEG")
        encoded = base64.b64encode(buffered.getvalue()).decode("utf-8")
        return "data:image/jpeg;base64," + encoded


    def get_snapshot(self, url_override=None, record_geometry=None, quiet=False, input=None):
        """Prepare a Host snapshot; custom draft URLs belong to the platform."""
        if url_override is not None:
            raise ValueError("this platform does not support a draft camera URL")
        if record_geometry is None:
            record_geometry = True
        input = SnapshotInput(self) if input is None else input
        raw = self.take_picture()
        if raw is None or not input.current:
            return None
        image = self._decode_encoded_frame(raw, {"count": 0, "at": 0.0})
        if image is not None and record_geometry:
            from types import SimpleNamespace
            info = raw.info
            size = image.size[::-1] if info.rotate90 else image.size
            self._note_source_frame(SimpleNamespace(size=size), (
                info.source, info.detail, info.flip_h, info.flip_v, info.rotate90), input=input)
        return image if input.current else None


    # Between prints the live view reads the camera itself, one background
    # snapshot at a time, and serves the last good frame meanwhile.
    #
    # A refresh is asked for once the held frame is older than this. It is
    # below the browser's 1 s /check cadence on purpose: a frame fetched
    # right after one poll is ~1 s old at the next, so a bound of 1 s would
    # miss every other poll and show each picture twice, up to ~2 s old. At
    # 0.5 s every poll starts the next fetch. Camera reads stay bounded:
    # one in flight at most, and none until the frame is 0.5 s old again,
    # however many tabs poll.
    LIVE_REFRESH_AFTER = 0.5
    # The last good frame is served until its refresh has been owed this
    # long: counted from the first request that found the frame older
    # than LIVE_REFRESH_AFTER, not from when the frame was taken. While
    # nobody asks for a frame (WebRTC video playing, the tab hidden or
    # closed) nothing is owed and the frame is not dead, only old: the
    # first poll after such a gap shows it while its refresh runs. A
    # healthy camera answers within ~1 s; 10 s is five missed refreshes
    # -- a slow snapshot (a busy Pi Zero 2 W, a Wi-Fi retry) still gets
    # through without a NO SIGNAL flash -- while a stalled fetch (connect
    # 5 s + read 15 s timeouts in framesource.py) cannot pass the old
    # picture off as live.
    LIVE_DEAD_AFTER = 10.0
    # Or sooner, when the camera really answers with nothing: this many
    # completed refresh attempts in a row failed since the held frame was
    # taken. One failure is a blip and keeps the picture; two mean the
    # camera is down, which NO SIGNAL should say within ~2 s.
    LIVE_FAILURES_FOR_NO_SIGNAL = 2
    # (held frame time, consecutive failed refreshes) -- failures count
    # against one held frame only; any newer frame clears them.
    _live_snapshot_failures = None
    # (held frame time, when its refresh was first owed) -- the first
    # request that found that frame older than LIVE_REFRESH_AFTER.
    _live_refresh_owed = None

    def _note_live_refresh_owed(self, held, now):
        """Record that a refresh of `held` is owed from `now`, unless an
        earlier request already owed it."""
        with self._live_snapshot_lock:
            owed = self._live_refresh_owed
            if owed is None or owed[0] != held[1]:
                self._live_refresh_owed = (held[1], now)

    def _live_frame_servable(self, held, now):
        """True while the between-print held frame may stand in as live."""
        if held is None:
            return False
        with self._live_snapshot_lock:
            owed = self._live_refresh_owed
            failures = self._live_snapshot_failures
        since = owed[1] if owed is not None and owed[0] == held[1] else held[1]
        if now - since > self.LIVE_DEAD_AFTER:
            return False
        return not (failures is not None and failures[0] == held[1]
                    and failures[1] >= self.LIVE_FAILURES_FOR_NO_SIGNAL)

    def _cached_masked_snapshot(self):
        """Return the live-view camera JPEG and its ETag.

        The JPEG is re-encoded at most once a second. Between prints the
        frame in it can be older: up to LIVE_DEAD_AFTER after its refresh
        was first owed, and after an idle gap as old as the gap, for the
        one poll that starts the refresh.

        The ETag is the JPEG's own version (FrameStore.store_camera_jpeg),
        so a different picture always has a different ETag. (None, None)
        only when the cache was invalidated twice while encoding.

        While the sampler owns the camera its frame is served as-is.
        Otherwise the last good frame is served (masked) while a background
        refresh fetches the next one, started as soon as the frame is
        LIVE_REFRESH_AFTER old; the placeholder serves only with no frame
        at all, a frame whose refresh has been owed for more than
        LIVE_DEAD_AFTER, or a camera that failed
        LIVE_FAILURES_FOR_NO_SIGNAL refreshes in a row.
        """
        cached = self.frames.camera_jpeg()
        if cached is not None:
            # A cached JPEG still asks for the next frame in time: another
            # tab polling between misses must not let the frame age.
            if not (self.sampler_active and self.enable_AI):
                held = self.frames.camera_raw()
                now = time.monotonic()
                if (held is not None
                        and now - held[1] > self.LIVE_REFRESH_AFTER):
                    self._note_live_refresh_owed(held, now)
                    self._request_live_snapshot_refresh()
            return cached

        refresh = False
        etag = jpeg = None
        # Serialise cache misses across browser tabs.
        with self.frames.encode_lock:
            # A second pass only when an invalidation landed mid-encode:
            # the frame it encoded may be gone, so it is not served.
            for _attempt in range(2):
                cached = self.frames.camera_jpeg()
                if cached is not None:
                    return cached
                # Read with the frame, in one locked section: an
                # invalidation after it makes store_camera_jpeg refuse
                # what is encoded below.
                now = time.monotonic()
                held, generation = self.frames.camera_raw(
                    with_generation=True)
                # Only an actively sampling producer owns the camera.
                sampler_owns_camera = self.sampler_active and self.enable_AI
                if sampler_owns_camera:
                    raw = held[0] if held is not None else None
                else:
                    # Keep a blocking provider out of the Flask request:
                    # the fetch runs in the background, the last good
                    # frame serves meanwhile.
                    refresh = (held is None
                               or now - held[1] > self.LIVE_REFRESH_AFTER)
                    if refresh and held is not None:
                        self._note_live_refresh_owed(held, now)
                    raw = (held[0] if self._live_frame_servable(held, now)
                           else None)
                if raw is None:
                    candidate = self._no_camera_jpeg()
                else:
                    candidate = self.live_view_jpeg(raw)
                etag = self.frames.store_camera_jpeg(
                    candidate, now, generation)
                if etag is not None:
                    jpeg = candidate
                    break
        # Publish this JPEG before the worker can replace it.
        if refresh:
            self._request_live_snapshot_refresh()
        return etag, jpeg


    def _request_live_snapshot_refresh(self):
        """Start at most one between-print camera refresh in the background."""
        if self.shutting_down.is_set():
            return
        with self._live_snapshot_lock:
            thread = self._live_snapshot_thread
            if thread is not None and thread.is_alive():
                return
            thread = threading.Thread(
                target=self._refresh_live_snapshot,
                name="pinozcam-live-snapshot", daemon=True)
            self._live_snapshot_thread = thread
            thread.start()


    def _note_live_snapshot_failure(self):
        """Count a failed refresh against the frame still held."""
        held = self.frames.camera_raw()
        when = None if held is None else held[1]
        with self._live_snapshot_lock:
            failures = self._live_snapshot_failures
            count = failures[1] + 1 if (failures is not None
                                        and failures[0] == when) else 1
            self._live_snapshot_failures = (when, count)


    def _refresh_live_snapshot(self):
        """Fetch one live-view frame without occupying an HTTP worker."""
        current = threading.current_thread()
        input = SnapshotInput(self)
        failed = False
        try:
            image = self.get_snapshot(quiet=True, input=input)
            if image is not None and input.current:
                with self._camera_lifecycle_lock, self.lock:
                    if not input.current:
                        return
                    # The frame and the end of the JPEG it replaces are
                    # one step, so no request can pair them wrongly.
                    published = self.frames.publish_camera(
                        image, time.monotonic(), input=input,
                        replace_jpeg=True)
                if published:
                    with self._live_snapshot_lock:
                        self._live_snapshot_failures = None
            elif image is None and input.current:
                # The camera answered with nothing. A superseded input is
                # not the camera's fault and counts for nothing.
                failed = True
        except Exception as exc:                           # noqa: BLE001
            failed = True
            self._logger.warning(
                "Background live-view snapshot failed: %s",
                self.redact(str(exc)))
        finally:
            if failed:
                self._note_live_snapshot_failure()
            with self._live_snapshot_lock:
                if self._live_snapshot_thread is current:
                    self._live_snapshot_thread = None


    def notification_image(self, fallback_text, url_override=None,
                           record_geometry=None):
        """Return a masked notification frame or generated fallback image."""
        image = None
        try:
            image = self.get_snapshot(url_override=url_override,
                                      record_geometry=record_geometry,
                                      quiet=True)
        except Exception:                                   # noqa: BLE001
            image = None
        if image is None:
            return self.create_image_with_text(fallback_text)
        return self.apply_mask_to_image(image)


    def current_view_image(self):
        """The newest frame already in hand, else a fresh grab. UNMASKED.

        For "show me the printer right now" -- the Telegram /hi and
        Check commands and Discord's check. While a print runs the
        sampler is already grabbing several frames a second, so its
        newest one answers without touching the camera again; PEEKED,
        never taken -- take() would steal a candidate from the detector.
        (A frame the daemon scored is held as the camera's JPEG and
        decoded here; the send re-encodes to JPEG.) Falls back to
        get_snapshot() when the sampler is off -- no print running -- or
        its frame has gone stale (2 s, CAMERA_FRESH). Stricter than the
        live view, which shows a frame up to LIVE_DEAD_AFTER old while
        its next one loads: a single picture sent on request has nothing
        coming after it.
        """
        held = self.decoded_view(self.frames.camera())
        if held is not None:
            return held
        return self.get_snapshot()


    def _no_camera_jpeg(self):
        """The 'no camera' placeholder as raw JPEG bytes.

        Cached, because the live view asks for this once a second for as
        long as the camera stays broken and the drawing is identical every
        time. Keyed on the size so a change to the placeholder size
        does not serve a stale one.
        """
        size = (self.proc_img_width, self.proc_img_height)
        cached = self._no_camera_cache
        if cached is not None and cached[0] == size:
            return cached[1]
        jpeg = self.encode_image_to_jpeg_bytes(
            self.create_no_camera_image(size))
        self._no_camera_cache = (size, jpeg)
        return jpeg

"""The undetect zone, and the coordinate system it lives in.

The mask is a grid the user paints on ONE camera frame. Everything here
exists because that frame can change underneath it: a different webcam
provider, a flip or rotation turned on, a different aspect ratio. The
signature machinery records which frame a mask was drawn against, detects
when that no longer matches, and converts the grid where the conversion is
exact.

Shared by every platform. The grid and its signature are stored through the
settings hooks (pinozcam/host.py); what the next frame will look like comes
from Host.picture_info(). Acquisition and provider enumeration stay in the
platform adapter.
"""

import math
import time

from PIL import ImageDraw

from . import native_wire
from .host import HostError
from .image import ImageMixin, masked_image
from .picture import SnapshotInput
from .settings_schema import MASK_GRID
from .settings_store import SettingsStoreMixin

# Re-exported: it is DECLARED in settings_schema, which owns it because it
# fixes the on-disk format of the maskImageData setting, and which must
# import nothing from this package to stay loadable by tree-level tools.
# Callers still reach it here, where the code that uses it lives.
MASK_GRID = MASK_GRID
# How far two aspect ratios may drift before they count as different
# cameras. Absolute, on the ratio itself: it has to absorb the rounding
# between equivalent resolutions (1920/1080 and 1280/720 both 1.7778)
# while still separating every ratio a webcam actually offers -- the
# closest pair in practice is 4:3 = 1.3333 against 5:4 = 1.25.
MASK_ASPECT_TOL = 0.02


class MaskSnapshot:
    """The Undetect Zone as it was for one frame.

    It never changes, and a redrawn zone is another object: whatever keeps
    it -- a frame waiting for its verdict, a picture shown later -- goes on
    with the cells the frame was judged under.
    """

    __slots__ = ("matrix", "_packed")

    def __init__(self, matrix):
        # MASK_GRID rows of MASK_GRID booleans, True = masked, in the
        # displayed orientation. Read-only.
        self.matrix = matrix
        self._packed = None

    @property
    def packed(self):
        """The cells as the native daemon takes them (native_wire)."""
        if self._packed is None:
            self._packed = native_wire.pack_mask(self.matrix)
        return self._packed

    def paint(self, image):
        """A new RGB image: `image` with the masked cells black."""
        matrix = self.matrix
        # Always a new image (convert copies even an RGB input), so the
        # rectangles below never reach the caller's frame.
        masked = image.convert("RGB")
        draw = ImageDraw.Draw(masked)
        width, height = masked.size
        for row in range(MASK_GRID):
            # Both edges come from the exact ratio. A block size rounded up
            # would leave the image where the height is not a multiple of
            # the grid: 128 * ceil(1080 / 128) = 1152.
            y1 = height * row // MASK_GRID
            y2 = height * (row + 1) // MASK_GRID
            col = 0
            while col < MASK_GRID:
                if not matrix[row][col]:
                    col += 1
                    continue
                # Merge horizontally adjacent cells into one rectangle:
                # 128x128 cells would otherwise be up to 16384 draw
                # calls per frame on a 1.0 GHz A53.
                start = col
                while col < MASK_GRID and matrix[row][col]:
                    col += 1
                x1 = width * start // MASK_GRID
                x2 = width * col // MASK_GRID
                # A frame smaller than the grid collapses cells to zero
                # extent -- 100 px of height over 128 rows leaves 28 rows
                # with y1 == y2 -- and Pillow rejects a rectangle whose
                # second corner precedes its first. Skipping them is
                # correct: sub-pixel cells have nothing to cover, and the
                # mask simply becomes as coarse as the frame allows.
                if x2 > x1 and y2 > y1:
                    draw.rectangle((x1, y1, x2 - 1, y2 - 1),
                                   fill=(0, 0, 0))
        return masked


def _grid_flip_h(grid):
    """Mirror left-right, i.e. Image.FLIP_LEFT_RIGHT on the frame."""
    return [row[::-1] for row in grid]


def _grid_flip_v(grid):
    """Mirror top-bottom, i.e. Image.FLIP_TOP_BOTTOM on the frame."""
    return grid[::-1]


def _grid_rot90_ccw(grid):
    """Rotate counter-clockwise, i.e. Image.rotate(90, expand=True).

    NOT a plain transpose. A transpose is a reflection about the main
    diagonal, which is orientation-reversing; a rotation is a transpose
    followed by reversing the row order. Verified against Pillow:
    [[a, b], [c, d]] rotates to [[b, d], [a, c]].
    """
    size = len(grid)
    return [[grid[c][size - 1 - r] for c in range(size)]
            for r in range(size)]


def _grid_rot90_cw(grid):
    """Rotate clockwise -- the inverse of _grid_rot90_ccw()."""
    size = len(grid)
    return [[grid[size - 1 - c][r] for c in range(size)]
            for r in range(size)]


def _grid_to_string(grid):
    """Encode a boolean grid back into the stored '0'/'1' string."""
    return "".join("1" if cell else "0" for row in grid for cell in row)


class MaskMixin(SettingsStoreMixin, ImageMixin):
    """Mixed into each platform's plugin class; see the module docstring.

    State the plugin class sets up: mask_lock, lock (the core state
    lock, taken after mask_lock), mask_image_data, mask_warning,
    frame_geometry, _masks_before_retarget, _mask_signature_unsaved and
    _mask_retry_at (both None).
    """

    # A reconciliation that could not finish is tried again on a later
    # frame, even one with the same geometry, at most this often.
    MASK_RETRY_SECONDS = 5.0

    # Geometry of the last frame detection MEASURES (the sampler's, not a
    # snapshot's); what a camera change is decided against. None until
    # the first one (_note_source_frame).
    _measured_geometry = None

    # Camera changes of the measured camera, counted once each under
    # self.lock together with the buffer epoch bump (_note_source_frame),
    # and the count the detection thread last restarted the measurement
    # for (DetectMixin._process_one_frame). A count instead of a flag: a
    # flag that the camera thread raises and the detection thread lowers
    # can be lowered after a newer change raised it (a change lost) or
    # raised again after the reset it asked for (a second reset that
    # erases the new camera's frames already counted).
    camera_changes = 0
    _camera_changes_reset = 0

    # (maskImageData, its MaskSnapshot or None): see mask_snapshot().
    _mask_snapshot_cache = None

    @property
    def camera_changed(self):
        """True while a camera change waits for its measurement reset."""
        return self.camera_changes != self._camera_changes_reset

    @camera_changed.setter
    def camera_changed(self, value):
        """True counts one more change; False marks every change so far
        as handled. For setup code and tests; the camera and detection
        threads use the counts."""
        if value:
            self.camera_changes += 1
        else:
            self._camera_changes_reset = self.camera_changes

    def _camera_signature(self):
        """The coordinate system the next snapshot will arrive in.

        aspect is the ratio of the SOURCE frame, i.e. before rotate90
        swaps the axes, and is None until a frame has actually been seen.
        Storing the post-transform ratio instead would be actively
        harmful: toggling rotate90 would move the ratio AND the flag at
        once, so a plain rotation would look like a camera swap -- the one
        case that must NOT be auto-corrected.
        """
        source, detail, flip_h, flip_v, rotate = self._snapshot_geometry_now()
        seen = self.frame_geometry or {}
        aspect = None
        if seen.get("source") == source and seen.get("detail") == detail:
            # A ratio measured on a different camera says nothing about
            # this one, and pretending it does would report an aspect
            # change when the real change is the camera.
            aspect = seen.get("aspect")
        return {
            "source": source,
            "detail": detail,
            "aspect": aspect,
            "flipH": flip_h,
            "flipV": flip_v,
            "rotate90": rotate,
        }

    def _describe_signature(self, signature):
        """One line for the log and for the tab. Human-readable only."""
        flips = [
            name for name in ("flipH", "flipV", "rotate90")
            if signature.get(name)
        ]
        aspect = signature.get("aspect")
        # The detail of a custom camera is a fingerprint of its URL, which
        # tells a reader nothing, so it is left out. For a provider it is
        # "identifier/name", which tells the user which camera moved.
        detail = signature.get("detail")
        if signature.get("source") == "custom":
            detail = None
        return "{}{}, aspect {}, {}".format(
            signature.get("source") or "?",
            " " + detail if detail else "",
            f"{aspect:.3f}" if aspect else "unknown",
            "+".join(flips) if flips else "no flip",
        )

    def _stored_mask_signature(self):
        """Return the stored mask signature, normalizing legacy custom URLs.

        One the platform could not save yet (_store_mask_signature) is the
        stored one: it says what the grid was drawn on, storage does not.
        """
        if self._mask_signature_unsaved is not None:
            return dict(self._mask_signature_unsaved)
        stored = self.setting_get("maskSignature")
        if not (isinstance(stored, dict) and stored):
            return None
        detail = stored.get("detail") or ""
        if stored.get("source") == "custom" and "://" in detail:
            stored = dict(stored)
            stored["detail"] = self._url_fingerprint(detail)
        return stored

    def _store_mask_signature(self, signature):
        """Record the signature the grid now belongs to; returns whether
        it is saved.

        When the platform cannot save it, it is kept in memory and saved
        by a later reconciliation. Dropping it would forget what the grid
        was drawn on, and the next flip would then be taken as the frame
        the grid belongs to -- an unturned grid stored as turned.
        """
        # Held first, so that however reading or saving fails below, the
        # grid keeps its anchor.
        pending, self._mask_signature_unsaved = (
            self._mask_signature_unsaved, dict(signature))
        if pending is None and signature == self.setting_get("maskSignature"):
            self._mask_signature_unsaved = None
            return True
        if self._save_mask_settings({"maskSignature": signature}):
            self._mask_signature_unsaved = None
            return True
        self._mask_retry_soon()
        return False

    def _save_unsaved_anchor(self):
        """Save the signature held only in memory, as it is. Returns
        whether nothing is left unsaved."""
        anchor = self._mask_signature_unsaved
        if anchor is None:
            return True
        if self._save_mask_settings({"maskSignature": anchor}):
            self._mask_signature_unsaved = None
            return True
        return False

    def _mask_retry_soon(self):
        """Have a later frame reconcile again, even an identical one."""
        self._mask_retry_at = time.monotonic() + self.MASK_RETRY_SECONDS

    def _mask_retry_due(self):
        return (self._mask_retry_at is not None
                and time.monotonic() >= self._mask_retry_at)

    def _save_mask_settings(self, values):
        """Store and save `values` (setting key -> value) as one change;
        returns whether it is saved.

        False when the platform could not (HostError): the keys are put
        back as they were, or, where even that fails, owed and put back
        before any later save (pinozcam/settings_store.py) -- so a later
        save of some other setting cannot write half of this one. Either
        way the zone is reconciled again later. Anything else is a bug
        and propagates, after the same undo.
        """
        what = "the Undetect Zone (%s)" % ", ".join(values)
        try:
            return self._store_settings(values, what)
        except HostError as exc:
            self._logger.error("%s", exc)
            return False

    def _retarget_mask(self, data, old, new):
        """Move a mask grid from one flip/rotate setting to another.

        The mask was drawn on a frame that already had the OLD transforms
        applied, so its coordinates are T_old(source); it has to end up as
        T_new(source). The grid therefore goes through T_new . T_old^-1.

        transform_image() applies flipH, flipV, rotate90, so T = R . V . H
        and T^-1 = H . V . R^-1 (both flips are involutions). Read
        right-to-left: undo the OLD transforms in REVERSE order (rotation,
        flipV, flipH), then apply the NEW ones FORWARD. Six steps.

        Undoing them in forward order would make a combined flip and rotate
        change silently wrong: the two do not commute.
        """
        grid = self._mask_matrix(data)
        if old.get("rotate90"):
            grid = _grid_rot90_cw(grid)
        if old.get("flipV"):
            grid = _grid_flip_v(grid)
        if old.get("flipH"):
            grid = _grid_flip_h(grid)
        if new.get("flipH"):
            grid = _grid_flip_h(grid)
        if new.get("flipV"):
            grid = _grid_flip_v(grid)
        if new.get("rotate90"):
            grid = _grid_rot90_ccw(grid)
        return _grid_to_string(grid)

    def _camera_moved(self, old, new):
        """True when the frame changed in a way the mask cannot follow."""
        if (old.get("source") != new.get("source")
                or old.get("detail") != new.get("detail")):
            return True
        old_aspect, new_aspect = old.get("aspect"), new.get("aspect")
        if not old_aspect or not new_aspect:
            # One side predates any frame being fetched. Unknown is not
            # the same as different: claiming a change here would nag
            # every user whose mask was drawn before the ratio was known.
            return False
        return abs(old_aspect - new_aspect) > MASK_ASPECT_TOL

    def _flips_moved(self, old, new):
        """True if flip or rotate differs between two mask signatures."""
        return any(old.get(name) != new.get(name)
                   for name in ("flipH", "flipV", "rotate90"))

    def _sync_mask_signature(self, signature=None, input=None):
        """Align stored signature and grid with the current frame in one lock.

        The settings hooks run inside the lock, which the contract allows:
        they never call back into the core. Whatever goes wrong, the grid is
        not left applied to frames it may not match: a reconciliation that
        cannot finish suspends the mask where it has to (mask_warning) and
        is tried again on a later frame. A HostError ends there with a log
        line; anything else is a bug and propagates, the mask suspended.
        """
        with self.mask_lock:
            try:
                finished = self._reconcile_mask(signature, input)
            except BaseException as exc:
                self._mask_retry_soon()
                if self.mask_image_data and "1" in self.mask_image_data:
                    self.mask_warning = (
                        "Undetect Zone could not be checked against the "
                        "camera because the settings could not be read or "
                        "saved. It is not applied until that works; it is "
                        "tried again shortly.")
                if not isinstance(exc, HostError):
                    raise
                self._logger.error("Undetect Zone could not be checked "
                                   "against the camera: %s", exc)
                return
            # Not finished while a signature is only in memory, whichever
            # branch ran.
            if finished and self._mask_signature_unsaved is None:
                self._mask_retry_at = None
            else:
                self._mask_retry_soon()

    def _reconcile_mask(self, signature=None, input=None):
        """The body of _sync_mask_signature, under mask_lock. Returns False
        when something could not be saved and has to be tried again."""
        current = signature if signature is not None else self._camera_signature()
        stored = self._stored_mask_signature()
        if (current.get("aspect") is None and stored and stored.get("aspect")
                and stored.get("source") == current.get("source")
                and stored.get("detail") == current.get("detail")):
            # No frame of this camera seen yet -- startup, or a settings
            # save before the first frame. The ratio is unknown, not
            # changed: keep the stored one. Storing None would make the
            # first real frame's comparison a no-op (_camera_moved), so a
            # resolution changed while the server was down would leave
            # the zone applied to a frame it was not drawn on, silently.
            current = dict(current, aspect=stored["aspect"])

        if not self.mask_image_data or '1' not in self.mask_image_data:
            self.mask_warning = None
            return self._store_mask_signature(current)

        if not stored:
            self.mask_warning = None
            saved = self._store_mask_signature(current)
            self._logger.info(
                "Undetect Zone carries no coordinate-system signature "
                "(drawn by an earlier version); assuming it matches the "
                "current frame: %s%s.", self._describe_signature(current),
                "" if saved else " (kept in memory until it can be saved)")
            return saved

        if self._camera_moved(stored, current):
            warning = (
                "Undetect Zone was drawn on a different camera frame "
                f"({self._describe_signature(stored)}) than the one being "
                f"analysed now ({self._describe_signature(current)}). It "
                "cannot be converted automatically -- please redraw it."
            )
            # Only log on a change of state: this runs whenever the
            # observed frame geometry moves, and a camera that alternates
            # resolutions would otherwise fill the log.
            if warning != self.mask_warning:
                self._logger.warning("%s", warning)
            self.mask_warning = warning
            # The grid, suspended, still belongs to the stored signature --
            # neither converted nor re-signed for this camera. One that is
            # only in memory still has to be saved, as it is: after a
            # restart nothing else would say what the grid was drawn on.
            return self._save_unsaved_anchor()

        self.mask_warning = None
        if not self._flips_moved(stored, current):
            return self._store_mask_signature(current)

        previous = self.mask_image_data
        realigned = self._retarget_mask(previous, stored, current)
        # Both keys then one save, rather than _store_mask_signature():
        # the grid and the signature it belongs to must never be stored
        # separately.
        if not self._save_mask_settings({"maskImageData": realigned,
                                         "maskSignature": current}):
            # Grid, signature and saved settings all stay as they were,
            # but the frames now come in the new orientation: applying
            # the old grid would black out the wrong part of them.
            # Suspended instead (apply_mask_to_image), as for a camera
            # change, until a later reconciliation saves.
            self.mask_warning = (
                "Undetect Zone could not be realigned to the camera's "
                "new flip/rotation because the settings could not be "
                "saved. It is not applied until that works; it is tried "
                "again shortly.")
            return False
        # The grid now describes the NEW orientation, so any candidate
        # frame captured in the old one would be masked with a zone
        # that has moved out from under it. This path is reached when
        # the flips change outside the plugin's own settings dialog --
        # OctoPrint's webcam settings -- so on_settings_save does not
        # run and nothing else would drop those frames. The grid and the
        # epoch move in one section: a frame judged with the new grid and
        # the old epoch would be counted (lock order: mask_lock, then lock).
        buffer = input.buffer if input is not None else self.frame_buffer
        with self.lock:
            self.mask_image_data = realigned
            epoch = buffer.bump_epoch()
        self._masks_before_retarget.add(previous)
        self._mask_signature_unsaved = None
        self._logger.info(
            "Undetect Zone realigned from %s to %s; the transform is exact, "
            "no redraw needed.", self._describe_signature(stored),
            self._describe_signature(current))
        # The live view's published frame is from the old orientation too.
        if input is not None and hasattr(input, "accept_epoch"):
            input.accept_epoch(epoch)
        # The whole store, not just the camera frame: the published frame and
        # its cached JPEG would otherwise be served under the moved mask.
        if input is None or not input.closed:
            self.frames.invalidate()
        return True

    def _note_source_frame(self, img, geometry_now=None, input=None):
        """Record the geometry of a frame we were fetching anyway.

        Called with the SOURCE image, before transform_image() touches it,
        so the aspect needs no un-rotating. Every frame path passes through
        here, which is why the signature never costs a fetch of its own --
        and why a flip toggled in OctoPrint's OWN webcam settings gets
        noticed, since that never reaches our on_settings_save().

        `geometry_now` is the geometry of the camera that actually produced
        `img`, and the provider path must pass it. Without it this predicts,
        and a prediction names the designated snapshot webcam. If that one
        is down and a spare answers, the frame would be recorded under the
        wrong camera's flips, and the Undetect Zone realigned into a
        coordinate system the picture never had. Prediction is right for the
        paths with no per-frame config to offer (custom URL, legacy snapshot
        URL).
        """
        width, height = img.size
        if not width or not height:
            return
        source, detail, flip_h, flip_v, rotate = (
            geometry_now if geometry_now is not None
            else self._snapshot_geometry_now())
        geometry = {
            "source": source,
            "detail": detail,
            "aspect": width / float(height),
            "flipH": flip_h,
            "flipV": flip_v,
            "rotate90": rotate,
        }
        # The compare, the store and the sync are one transaction. If the lock
        # were taken only after the compare, a second thread could pass the
        # same test and retarget the grid again.
        #
        # Only a frame detection measures -- the sampler's offer, or a
        # direct caller -- can be a change of the MEASURED camera. A
        # snapshot (the live view while the sampler is off, a chat Check,
        # a notification picture, Test Camera) is fetched from the
        # snapshot endpoint, which may answer at another aspect than the
        # stream, or from a spare camera: its geometry still reaches the
        # Undetect Zone below, but it says nothing about the frames in the
        # ratio window. Counted as a change, a live-view poll during our
        # own Pause would restart the measurement, the Pause would lose its
        # alert and evidence, and the next frame of the resumed stream would
        # reset it again.
        measured = not isinstance(input, SnapshotInput)
        camera_moved = False
        with self.mask_lock:
            if input is not None and not input.current:
                return
            previous = self.frame_geometry
            if measured:
                # Against the last MEASURED frame, so a snapshot that saw
                # camera B first does not hide the change from camera B's
                # first measured frame. Before any measured one, against
                # the last frame of any kind.
                before = (self._measured_geometry
                          if self._measured_geometry is not None
                          else previous)
                self._measured_geometry = geometry
                # A different SOURCE or a different aspect is a different
                # camera as far as the statistics are concerned -- this is
                # the same test the mask uses. Flips and rotations are
                # deliberately NOT a camera change: the grid realigns
                # exactly and the scene is the same scene.
                camera_moved = (before is not None
                                and self._camera_moved(before, geometry))
            if camera_moved:
                # The count hands the reset to the detection thread
                # (DetectMixin._process_one_frame), which runs it between
                # two frames: a verdict that already committed at
                # action_gate -- and may have paused or stopped the
                # printer -- finishes its alert and evidence first. A reset
                # from this thread would throw them away.
                #
                # The candidates of the old camera leave the buffer in the
                # same transaction. The detector takes the sharpest frame,
                # whichever camera produced it, and would count one of them
                # as the first measurement of the new camera.
                #
                # The epoch moves HERE, not with the reset: the sampler keeps
                # putting frames, and the window is reset there, so the very
                # first frame of the fresh window is the one most likely to
                # be stale. It also retires, at once, the verdicts of the
                # old camera still waiting for their candidate or in
                # inference (DetectMixin._process_one_frame checks the
                # buffer epoch before and after inference).
                #
                # The change is counted ONCE, in the same self.lock section
                # as the bump (lock order: mask_lock, then lock). The
                # detection thread reads the count and the buffer epoch in
                # one self.lock section too, so it sees both halves of the
                # change or neither: never the new camera's epoch without
                # the change (a frame of camera B counted in camera A's
                # measurement), never the change without the new epoch (a
                # candidate of camera A taken after the reset). It resets
                # once per new count, whatever the interleaving, and a
                # count that moves after a verdict was counted keeps that
                # verdict from committing at action_gate.
                buffer = input.buffer if input is not None else self.frame_buffer
                with self.lock:
                    self.camera_changes += 1
                    epoch = buffer.bump_epoch()
                if input is not None and hasattr(input, "accept_epoch"):
                    input.accept_epoch(epoch)
                if input is None or not input.closed:
                    self.frames.invalidate()
            if geometry == previous:
                # Same frame as before; only an unfinished reconciliation
                # has anything to do.
                if self._mask_retry_due():
                    self._note_source_frame_locked(input)
                return
            self.frame_geometry = geometry
            self._note_source_frame_locked(input)

    def _note_source_frame_locked(self, input=None):
        """Reconcile the mask with the geometry just recorded. Holds the lock."""
        try:
            self._sync_mask_signature(self.frame_geometry, input)
        except Exception as exc:
            # A signature problem must never break camera capture: on the
            # WebcamProviderPlugin path this call sits inside
            # get_snapshot()'s own try/except, where an exception would be
            # reported as a failed snapshot and skip to the next camera.
            # Logged with a traceback, not swallowed; _sync_mask_signature
            # has already suspended the mask and set a retry.
            self._logger.exception(
                "Undetect Zone signature check failed: %s", exc)

    def _mask_matrix(self, data=None):
        """Decode the stored mask string into a square boolean matrix.

        The grid resolution is derived from the string length rather than
        hardcoded, so a settings file written by an older version (64x64
        = 4096 chars) still loads. Anything smaller than MASK_GRID is
        upscaled by nearest-neighbour, which is exact for power-of-two
        ratios and means users never have to redraw their mask.
        """
        data = self.mask_image_data if data is None else data
        if not data:
            return [[False] * MASK_GRID for _ in range(MASK_GRID)]
        size = int(math.sqrt(len(data)))
        if size * size != len(data) or size == 0:
            self._logger.warning(
                "Mask data length %d is not a square; ignoring mask.",
                len(data),
            )
            return [[False] * MASK_GRID for _ in range(MASK_GRID)]
        rows = [
            [data[r * size + c] == '1' for c in range(size)]
            for r in range(size)
        ]
        if size == MASK_GRID:
            return rows
        return [
            [rows[r * size // MASK_GRID][c * size // MASK_GRID]
             for c in range(MASK_GRID)]
            for r in range(MASK_GRID)
        ]

    def mask_snapshot(self):
        """The zone frames are masked with now: a MaskSnapshot, or None when
        nothing would be painted.

        None without a drawn cell and while the zone is suspended.
        mask_warning is only ever set when the zone was drawn on a
        different camera or aspect (see _sync_mask_signature) --
        coordinates in a system the current frame does not have. Painting
        them anyway blacks out an arbitrary region of the new picture, and
        a failure inside that region is invisible: a silent detection hole.
        Suspending the mask trades that for the false positives the zone
        was drawn to hide, which the user can see and fix; the warning in
        the UI already says to redraw. Flips/rotations never set the
        warning -- the grid realigns exactly and stays in force.
        """
        data = self.mask_image_data
        if self.mask_warning or not data or "1" not in data:
            return None
        cached = self._mask_snapshot_cache
        if cached is None or cached[0] != data:
            matrix = self._mask_matrix(data)
            cached = self._mask_snapshot_cache = (
                data, MaskSnapshot(matrix)
                if any(any(row) for row in matrix) else None)
        return cached[1]

    def mask_paints(self):
        """True when apply_mask_to_image would paint anything.

        False without a drawn cell and while the zone is suspended, so a
        caller may skip the decode and serve the camera's picture as is.
        """
        return self.mask_snapshot() is not None

    def apply_mask_to_image(self, input_image):
        """Return an RGB frame with mask cells filled by black pixels.

        A drawn mask or a mode conversion always yields a new image and
        leaves input_image untouched. When nothing is drawn and the input
        is already RGB, the input itself is returned without a full-frame
        copy, so callers must treat the result as read-only.
        """
        return masked_image(input_image, self.mask_snapshot())

"""Bounded, run-bound raw-picture ingestion for the detection core."""
import os
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

from . import cpu_affinity, native_sampler
from .framebuffer import UNMEASURED
from .host import Picture, PictureSink

# The daemon's niceness (NozcamBackend.nice), for a sampler thread that has
# to share the performance cores with inference.
SAMPLER_NICE = 10


@dataclass(frozen=True)
class PictureOffer:
    """The immutable settings and buffer epoch this offer began under."""
    sink: object
    settings_generation: int
    epoch: int

    @property
    def buffer(self):
        return self.sink.buffer

    @property
    def closed(self):
        return self.sink.closed

    @property
    def current(self):
        return (not self.closed
                and self.settings_generation == getattr(self.sink.core, "settings_generation", 0)
                and self.epoch == self.buffer.epoch)


class SnapshotInput:
    """A one-shot request's original owner, settings and geometry epoch."""
    def __init__(self, core):
        self.core = core
        self.buffer = getattr(core, "frame_buffer", None)
        self.epoch = self.buffer.epoch if self.buffer is not None else None
        self.run = getattr(core, "run_generation", 0)
        self.source = getattr(core, "_camera_source_generation", 0)
        self.settings = getattr(core, "settings_generation", 0)
        self.owner = getattr(core, "_active_picture_sink", None)

    @property
    def closed(self):
        shutdown = getattr(self.core, "shutting_down", None)
        return ((shutdown is not None and shutdown.is_set())
                or self.run != getattr(self.core, "run_generation", 0)
                or self.source != getattr(self.core, "_camera_source_generation", 0)
                or self.settings != getattr(self.core, "settings_generation", 0)
                or self.owner is not getattr(self.core, "_active_picture_sink", None))

    def accept_epoch(self, epoch):
        """Acknowledge one increment made by this request under mask_lock."""
        if not self.closed and epoch == self.epoch + 1:
            self.epoch = epoch

    @property
    def current(self):
        return (not self.closed
                and (self.buffer is None or self.epoch == self.buffer.epoch))


class FramePictureSink(PictureSink):
    """One run's input, with no acquisition or platform objects.

    A busy offer is dropped; closing never waits for its decode. The short
    publication gate protects only candidate/live publication. Mask saves
    run outside it, with a bound input so their cleanup cannot reach a new
    buffer. A late waiter checks closure under mask_lock before geometry.

    The daemon scores every JPEG frame from a crop (cropdec.py) and the frame
    is kept as the camera's JPEG; the detector decodes only the one it takes.
    A picture the daemon cannot read, and every one where it has failed or is
    older (NozcamBackend.native_problem), is decoded here with Pillow,
    throttled by the Sampling Interval once the buffer is deep enough
    to rank. So is the daemon's way where the scores have no core of their
    own.

    While the daemon scores the frames (native_sampler.py) the reader only
    leaves its picture in a slot: the "pinozcam-sampler" thread waits for the
    score, and the picture shows in the live view once the queue has accepted
    it. The Pillow path runs on that thread too.
    """
    def __init__(self, core, buffer):
        self.core = core
        self.buffer = buffer
        self._closed = threading.Event()
        self._offering = threading.Lock()
        self._publication = threading.RLock()
        self._run = getattr(core, "run_generation", 0)
        self._source = getattr(core, "_camera_source_generation", 0)
        # When the Pillow path last kept a frame (its interval clock).
        # Frames the daemon scored set it only where the interval holds for
        # them too: in a stream that mixes both they arrive at camera rate
        # and would keep every Pillow-path frame inside the interval.
        self._last_accepted_at = 0.0
        self._warnings = {"count": 0, "at": 0.0}
        # By thread: the (ai_cpus, topology) last seen on it, and the
        # placement chosen for it then.
        self._placed = {}
        # The slot between the reader and the sampler thread, from the first
        # picture that finds the daemon scoring the frames.
        self._entry = None
        self.failed = False
        # The buffer again, when it can have the daemon score. A plain
        # FrameBuffer cannot, and every picture takes the synchronous way.
        self._native = (buffer if isinstance(
            buffer, native_sampler.NativeFrameBuffer) else None)
        if self._native is not None:
            buffer.connect(
                lambda: getattr(getattr(core, "backend", None),
                                "sampling_channel", None),
                wanted=lambda: not self.closed,
                on_retired=self._context_retired,
                max_bytes=(native_sampler.LOWMEM_HELD_BYTES
                           if getattr(core, "low_memory", False)
                           else native_sampler.HELD_BYTES),
                logger=core._logger)

    @property
    def closed(self):
        stop = getattr(self.core, "stop_event", None)
        return (self._closed.is_set()
                or (stop is not None and stop.is_set())
                or self._run != getattr(self.core, "run_generation", 0)
                or self._source != getattr(self.core, "_camera_source_generation", 0))

    def close(self):
        self._closed.set()
        with self._publication:
            self.buffer.close()
        if self._entry is not None:
            self._entry.close()

    def fail(self, error):
        """Producer termination: the detector may rebuild at most three times."""
        self.failed = True
        self.close()

    def offer(self, picture, paced=False):
        """See PictureSink.offer."""
        if not isinstance(picture, Picture):
            raise TypeError("offer requires Picture")
        if self.closed or not self._offering.acquire(blocking=False):
            return False
        try:
            core, buf = self.core, self.buffer
            if (self.closed or not core.enable_AI
                    or core.frame_sample_interval <= 0):
                return False
            if not self._place_thread():
                return False
            epoch = buf.epoch
            settings = getattr(core, "settings_generation", 0)
            input = PictureOffer(self, settings, epoch)
            if (self._entry is None and self._native is not None
                    and self._native.native):
                self._entry = native_sampler.EntrySlot(
                    self._sample, self._native.sync, "pinozcam-sampler")
                if self.closed:
                    # close() may have run before it could see the slot.
                    self._entry.close()
            if self._entry is not None:
                # Also after the daemon is gone: one thread samples.
                return self._entry.submit((picture, paced, input))
            return self._select(picture, paced, input)
        finally:
            self._offering.release()

    def _sample(self, job):
        """The sampler thread's part of offer(): one picture."""
        try:
            if not self.closed and self._place_thread():
                self._select(*job)
        except Exception as exc:                          # noqa: BLE001
            # Out of offer() this would end the camera reader, which reports
            # it. The same end here, with the same restart budget.
            self.core._logger.exception("Frame sampler stopped: %s",
                                        type(exc).__name__)
            self.fail(exc)

    def _context_retired(self):
        """The buffer's: let the sampler thread tell the daemon."""
        if self._entry is not None:
            self._entry.poke()

    def _select(self, picture, paced, input):
        """Score one picture, put it in the buffer, publish it if accepted.

        True only for a picture the buffer accepted.
        """
        core, buf = self.core, self.buffer
        epoch, settings = input.epoch, input.settings_generation
        if not input.current:
            return False
        # No core for the scores alone (one performance core, or none that is
        # known to be one): every score is inference time, so frames are taken
        # at the interval there. A system that places threads itself is not
        # one of them (macOS).
        mode = getattr(getattr(core, "cpu_plan", None), "mode", None)
        shares_core = mode == "shared-single-core" or (
            mode == "unavailable"
            and core.cpu_topology.method != cpu_affinity.NOT_PINNABLE)
        if shares_core and self._too_soon(paced):
            return False
        try:
            scored = self._crop_score(picture, epoch)
        except native_sampler.ContextRetired:
            return False
        if scored is not None:
            # Every frame, scored; the JPEG itself is the candidate. The daemon
            # scores none that the camera cut off, and Pillow refuses it below.
            score, size = scored
            image = picture
        else:
            if self._too_soon(paced):
                return False
            image = core._decode_encoded_frame(picture, self._warnings)
            if image is None or self.closed:
                return False
            score = UNMEASURED
            if buf.should_measure():
                try:
                    score = core.measure_sharpness(image)
                except Exception as exc:
                    core._note_sampler_failure(self._warnings, exc)
                    return False
            size = (image.size[::-1] if picture.info.rotate90
                    else image.size)
        if (self.closed or settings != getattr(core, "settings_generation", 0)
                or epoch != buf.epoch):
            return False
        info = picture.info
        core._note_source_frame(SimpleNamespace(size=size), (
            info.source, info.detail, info.flip_h, info.flip_v, info.rotate90),
            input=input)
        with self._publication:
            if (self.closed or not core.enable_AI
                    or settings != getattr(core, "settings_generation", 0)
                    or epoch != buf.epoch):
                return False
            accepted = core._put_and_publish(
                buf, image, score, picture.captured_at, epoch, input=input,
                began_at=picture.began_at)
            if accepted and (scored is None or shares_core):
                self._last_accepted_at = time.monotonic()
            return accepted

    def _too_soon(self, paced):
        """True inside the Sampling Interval, once there are enough
        candidates to rank. A source that paces itself is never too soon."""
        return (not paced and self.buffer.should_measure()
                and time.monotonic() - self._last_accepted_at
                < self.core.frame_sample_interval)

    def place_reader(self):
        """PictureSink.place_reader: the reader thread off the AI cores
        before it starts its frame source's threads."""
        if not self.closed:
            self._place_thread()

    def _crop_score(self, picture, epoch):
        """(score, source size) by the daemon, or None: Pillow's turn."""
        scorer = (None if self._native is None
                  else self._native.scorer(picture, epoch))
        if scorer is None:
            return None
        try:
            return self.core.crop_score(picture, scorer)
        except native_sampler.ChannelError:
            # The daemon was lost on this very frame; Pillow gets it.
            return None
        except native_sampler.ContextRetired:
            raise
        except Exception as exc:                          # noqa: BLE001
            # Never lose a frame to the fast path either.
            self.core._note_sampler_failure(self._warnings, exc)
            return None

    def _daemon_cpus(self):
        """The CPU set the running inference daemon was started with."""
        backend = getattr(self.core, "backend", None)
        live = getattr(backend, "_live_cpus", None)
        try:
            return frozenset(live or ())
        except TypeError:
            return frozenset()

    def _place_thread(self):
        """Keep the calling (sampler) thread off the AI cores.

        cpu_affinity.select_sampler_cpus decides; this applies it to the
        calling thread only (Linux: pid 0 is the thread). The interpreter's
        main thread is never moved: it is not a camera reader, and every
        thread it starts would inherit the mask.

        A placed thread is never moved again. When the AI cores change
        during a run (a settings save) so that its placement would change,
        this input ends (False) and the core starts a new one, on a new
        thread placed afresh: an unprivileged thread cannot lower its nice
        value again, and the frame source's threads keep the mask they
        were started with. The scoring core of the plan does not depend
        on the share, so only a topology change (CPU hotplug, cpuset)
        moves it.

        The sampler is never moved first onto a core the running daemon
        still uses: while the new scoring core is in the daemon's live AI
        set, the thread stays where it is and the placement is decided
        again at the next frame, after the daemon restarted on the new AI
        cores.
        """
        core = self.core
        topology = getattr(core, "cpu_topology", None)
        ai_cpus = getattr(core, "ai_cpus", None)
        ident = threading.get_ident()
        key = (ai_cpus, topology)
        previous, placed = self._placed.get(ident, (None, None))
        if previous == key:
            return True
        if threading.current_thread() is threading.main_thread():
            self._placed[ident] = (key, None)
            return True
        placement = cpu_affinity.select_sampler_cpus(topology, ai_cpus)
        if (placement is not None and not placement.renice
                and placement.cpus & self._daemon_cpus()):
            return True
        self._placed[ident] = (key, placement)
        if previous is not None:
            if placement == placed:
                return True
            core._logger.info(
                "Frame sampler: the AI cores changed; restarting the camera "
                "input to place it again")
            self.close()
            return False
        if placement is None or not hasattr(os, "sched_setaffinity"):
            return True
        nice = None
        try:
            os.sched_setaffinity(0, placement.cpus)
            if placement.renice:
                nice = getattr(getattr(core, "backend", None), "nice",
                               None) or SAMPLER_NICE
                # Linux keeps the nice value per thread, and PRIO_PROCESS
                # with who=0 is the calling thread (as pid 0 is for
                # sched_setaffinity). No thread id needed:
                # threading.get_native_id is Python 3.8+.
                if os.getpriority(os.PRIO_PROCESS, 0) < nice:
                    os.setpriority(os.PRIO_PROCESS, 0, nice)
        except Exception as exc:                          # noqa: BLE001
            # Placement is an optimisation: whatever goes wrong, the camera
            # keeps producing frames.
            core._logger.warning("Could not place the frame sampler: %s",
                                 exc)
            core.sampler_problem = "sharpness filter cannot use CPU %s: %s" % (
                ",".join(str(cpu) for cpu in sorted(placement.cpus)), exc)
            return True
        core.sampler_problem = None
        core._logger.info(
            "Frame sampler thread: CPUs %s%s",
            ",".join(str(cpu) for cpu in sorted(placement.cpus)),
            "" if nice is None else " at nice %d (AI uses every "
            "performance core)" % nice)
        return True

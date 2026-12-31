"""Detection loop and sustained-failure criterion.

The detection thread owns scheduling and process handoff.
The criterion owns the alarm signal: a sustained fraction of alarming
frames in the rolling window drives both notification and action.
"""

import heapq
import logging
import math
import threading
import time
from collections import namedtuple

from pinozcam import cpu_affinity
from pinozcam.nozcam_backend import (
    AI_CANNOT_START,
    BACKOFF_SECONDS,
    AiCannotStart,
    BackendUnavailable,
    FrameRefused,
    JpegContext,
    NozcamBackend,
    StaleContext,
    backend_label,
    describe_reasons,
    next_context_id,
    next_frame_id,
)

from . import lowmem, notify
from . import settings_schema as schema
from .host import (
    CapabilityMissing,
    Host,
    OtherJob,
    PrinterActionError,
    PrinterActionUnconfirmed,
    PrinterState,
    ask_printer,
    missing_capabilities,
    other_job,
    printer_status_or_unknown,
    shows_other_job,
)
from .image import AnalysisFrame, ImageMixin
from .logthrottle import RepeatLimiter
from .native_sampler import NativeFrameBuffer
from .pace import Pace
from .picture import FramePictureSink

# One CPU plan is made at a time, with the newest setting: a settings save
# and the detection thread may both ask for one.
_CPU_PLAN_LOCK = threading.Lock()
# How often a running detection looks for CPUs that came or went.
CPU_CHECK_EVERY = 10.0
# How many alarming frames are retained as recent evidence.
EVIDENCE_KEEP = 3
# The warm-up fills the Black Box, but a long one does not leave the print
# alone for longer than this.
WARM_UP_AT_MOST = 300.0
# So long without a judged picture is a gap that starts the warm-up again.
GAP_SECONDS = 30.0
# Two alarms or more are compared with this many pictures at least, or with
# those of so many seconds (DetectMixin._least_pictures).
ENOUGH_PICTURES = 20
ENOUGH_SECONDS = 30.0
# Pictures without the failure that end an open episode during the warm-up.
EPISODE_END_FRAMES = 5
# Rate-limit repeated sampler warnings.
SAMPLER_WARN_EVERY = 30.0
# Camera watch interval before emitting a blind-camera notice.
CAMERA_OFFLINE_AFTER = 30.0
# Wait time for a candidate before treating a cycle as frameless.
CONSUMER_WAIT = 1.0
# A picture that was judged, with the measurement it belongs to, what the
# backend found on it, and where it may be sent (_process_one_frame).
JudgedPicture = namedtuple("JudgedPicture", [
    "epoch", "frame", "scores", "boxes", "labels", "severity",
    "percentage_area", "shown", "picture_to", "linked"])
# Failed sends in a row before a message is given up; one more follows after
# each pause while it is still true (DetectMixin._alert_again). The printer
# action is decided separately.
NOTIFY_ATTEMPTS = 3
# How often the starter says that it still waits for the old detection thread.
STARTER_WAIT_LOG = 60.0
# Rebuild attempts for a failed platform producer before disabling detection.
CAMERA_INPUT_RESTARTS = 3
# Failed backend calls or starts in a row before the chats are told. Fewer
# may pass: a daemon that exits on a camera JPEG twice gets the third picture
# decoded.
BACKEND_FAILURES_TOLD = 3
# Longest reason, per backend, in the "AI cannot start" chat notice.
AI_REASON_CHARS = 120


def backend_config(core):
    """The saved backend configuration: (aiBackend,).

    The backend status records (backend_error, ai_unavailable,
    backend_fallback) belong to the configuration they were produced under;
    a record of another configuration is stale.
    """
    return (getattr(core, "ai_backend", None) or "auto",)


def backoff_delay(failures):
    """Seconds to wait after ``failures`` failures in a row: 1, 5, then 30."""
    return BACKOFF_SECONDS[max(1, min(failures, len(BACKOFF_SECONDS) - 1))]


# One detection run, captured when its worker starts: the detect_generation
# it was launched under, the print_serial of the print it watches and the
# run_generation (the printer-action generation) it may act under. A run
# publishes a backend failure or recovery, and claims a notice, only while
# it is still the current run (DetectMixin._run_is_current); it touches the
# printer only while all three are still current (_process_one_frame).
DetectRun = namedtuple("DetectRun", "generation serial action")


def _selection_failure(exc, config):
    """An AiCannotStart for a selection that failed with a plain
    BackendUnavailable (a forced accelerator that is absent, say).

    Selection builds the only backend the run would have, so its failure
    means no backend runs at all: the status says "AI cannot start" and the
    print is told, as for a CPU that fails.
    """
    requested = config[0] if config else "auto"
    label = ("AI backend" if requested in (None, "auto")
             else backend_label(requested))
    return AiCannotStart([{"backend": requested, "label": label,
                           "reason": str(exc)}], retry_in=exc.retry_in)


# The chats' notice of one failed printer action (_process_one_frame). `key`
# is (action, kind of failure); `reason` is the text of the first failure,
# kept until it is delivered. `state` is "pending" (waiting for a carrier),
# "alert" (in the caption of picture alert `carrier`), "text" (in text-only
# notice `carrier`), "told" (delivered, or no chat is set up), "lost"
# (NOTIFY_ATTEMPTS texts failed) or "muted" (Mute kept it back); the last two
# wait for _alert_again. `attempts` counts its text sends. `serial` and
# `about`, the print_serial and the notify.About of the print it belongs to,
# are those of its last text (_take_failure_notices), None before the first.
FailureNotice = namedtuple("FailureNotice",
                           "key reason state carrier attempts serial about",
                           defaults=(None, None))

# A picture alert kept for its receipt (DetectMixin._own_alert_settled).
# `own` is True once the alert resends itself: it was decided after the
# plugin's own printer action -- a Pause/Stop the printer took, or one it
# may have taken (unconfirmed) -- or that action landed later in its
# episode while it was still undelivered. The next alarming frame cannot
# retry such an alert as it does other alerts: the action stops the frames.
# With `own` False it is an ordinary alert, kept only so that action can
# adopt it. `serial` is the print_serial of the print it is about;
# `attempts` counts its episode's picture sends so far, the one in flight
# included. `about` is what the webhook tells with it, now and in a resend.
AlertResend = namedtuple("AlertResend",
                         "serial caption image attempts own about",
                         defaults=(True, notify.About()))

# An episode that sent no alert only because alerts of the print still in
# flight filled maxNotification (DetectMixin._over_quota): (print_serial,
# episode) and the AlertResend it would have sent (None until known).
QuotaHold = namedtuple("QuotaHold", "serial episode alert")

# An alert of print `serial` that no chat has (DetectMixin._alert_again): it
# was given up, or Mute kept it back (`muted`). `alert` is its AlertResend
# when it is one of our own action, else None.
OwedAlert = namedtuple("OwedAlert", "serial episode alert muted")

# An ordinary alert (AlertResend.own False) a pending Yes/No held back:
# its print_serial and episode, and the keys of the failure notices its
# caption carried (gone back to pending at the hold). Kept until the
# question ends, so that our own action landing in that episode meanwhile
# can still adopt it (_adopt_episode_alerts).
HeldAlert = namedtuple("HeldAlert", "serial episode carried")

# The text that tells our own Pause/Stop landed in an episode already
# alerted (_process_one_frame): the print_serial it is about, the text,
# the sends so far (the one in flight included), whether a pending
# Yes/No holds it (_deliver_held sends it when the question ends) and its
# notify.About.
ActionText = namedtuple("ActionText", "serial text attempts held about",
                        defaults=(notify.About(),))

# A message that one chat got while a pending Yes/No kept it from the chat
# `name`: a copy for that chat, sent when the question ends (_deliver_held)
# while `about`, (print_serial, episode), is still the current one.
LateCopy = namedtuple("LateCopy", "name about caption image")

# After a pending Yes/No held a notice or our own alert back: the wait
# past the question's expiry before it is tried again, and the wait when
# no question is open any more (answered between the send and the hold).
HELD_RETRY_GRACE = 0.5
HELD_RETRY_BLIND = 1.0


class DetectMixin(ImageMixin):
    """Detection policy driven by platform Host hooks."""

    _camera_lifecycle_lock = threading.RLock()
    # Orders detect_generation changes with a run's check-then-publish of a
    # backend failure or recovery (_run_is_current). Taken inside
    # thread_lock, never around it; nothing slow runs under it.
    _run_lock = threading.Lock()
    _active_picture_sink = None
    _picture_input_ready = False
    _picture_input_restarts = 0
    # The DetectRun whose input this is, set with _picture_input_ready;
    # None outside a run (then the current run is assumed).
    _picture_input_run = None
    _picture_buffer_policy = (5, 4.0)
    # Decided on the first detection run, not in the constructor (which
    # does no IO); MemTotal does not change while the process runs.
    low_memory = None
    mem_total_mib = None

    # Read by the platform's live view: the core has a picture input. It stays
    # True while the camera's producer recovers from an outage.
    sampler_active = False
    _camera_source_generation = 0
    # The pictures the camera watch misses do arrive, but are too large for
    # the daemon (camera_state()).
    _camera_too_large = False
    # The last one that was too large to decode in Python: its size, and when.
    _too_large = None, -math.inf
    # The camera-lost notice reached no chat and goes again while the outage
    # lasts (_camera_again).
    _camera_untold = False
    # Another number for each camera outage, and once the AI works again after
    # a failure: such a notice is a new message to the webhook
    # (NotifyMixin._notify_lasting).
    _outages = 0
    # The AI could not start, and no picture went through since. Another than
    # ai_unavailable, which the selection of another backend clears.
    _ai_failed = False
    # Why the camera input's thread is not on the plan's scoring CPU
    # (FramePictureSink._place_thread), or None.
    sampler_problem = None
    # When the running detection last looked for a CPU change.
    _cpus_checked_at = 0.0

    # {"message", "detail", "reasons"} while no backend can start (see
    # nozcam_backend.AiCannotStart), else None. Kept after the run ends, like
    # backend_error, so the tab still says why the last print was unwatched,
    # and cleared only by a frame that goes through.
    ai_unavailable = None
    backend_fallback = None
    # The backend configuration (backend_config()) that backend_error,
    # ai_unavailable and backend_fallback describe; None before the first
    # selection. backend_status() drops records of another configuration.
    backend_status_config = None
    # The configuration the running detection run selected; None between
    # runs, when the saved one is what the status is compared with.
    backend_config_in_use = None
    # The print being watched: lifecycle bumps it on every print start (not
    # on a resume), so the detection runs of one print share it.
    print_serial = 0
    # When that print started; None when no start was seen. A resume keeps
    # it, so it does not run the start delay again.
    print_started_at = None
    # The PrintFile that start named (None when unknown or no start was
    # seen); set with print_serial. A printer action is skipped while the
    # platform reports another job (_platform_job_moved).
    print_file = None
    # The print_serial whose "AI cannot start" notice, and whose "AI has
    # started" notice, went out: at most one of each per print, however
    # many detection runs or failure episodes it has.
    _ai_cannot_start_told = None
    _ai_started_told = None
    # Bumped under _run_lock whenever a detection run is launched or
    # retired (start_ai_thread, stop_ai_thread, the starter's launch). A
    # run whose generation is no longer this one has ended: its late
    # failure or recovery belongs to a print that is over and must neither
    # change the status nor take the current print's notice.
    detect_generation = 0
    # Bumped under self.lock by every reset of the measurement -- a print
    # start and reset_measurement() -- in the same section that clears the
    # window, the evidence and the alarm state. A verdict counted under an
    # older one belongs to a measurement that is gone (_verdict_is_current).
    measurement_epoch = 0
    # When the last picture was counted (_restart_warm_up_after_gap). Only
    # read while detect_started_at is set, so a new measurement needs no
    # reset of it.
    detect_last_at = None
    # The buffer that picture came from. A pause and Enable AI off close the
    # camera input, so the next picture comes out of another one.
    detect_last_buffer = None
    # What a full window holds now, and the most since the last alarm came: that
    # alarm does not become enough because the board is slower after it.
    pace = Pace()
    alarm_full = math.inf
    # Alarming pictures judged one after the other, the last one included;
    # below zero: pictures without an alarm. A gap between them does not
    # matter.
    alarm_run = 0
    # Whether all pictures since the last warm-up began were alarming.
    alarms_only = False
    # The newest alarming picture of this measurement, with what the backend
    # found on it, for an alert that is sent again on a normal one
    # (JudgedPicture).
    last_alarm = None
    # When the first picture after the last pause, outage or start of a warm-up
    # was counted.
    interrupted_at = None
    # Bumped under self.lock whenever an episode ends (the ratio falls
    # below the threshold). With measurement_epoch -- which a print start
    # and a reset bump -- it names one episode (_episode). An alert in
    # flight remembers its episode: its receipt re-arms, and spends a
    # retry of, only that episode (_alert_settled).
    episode_seq = 0
    # QuotaHold of an episode that sent no alert only because alerts of
    # the print still in flight filled maxNotification; one of those
    # failing re-arms it, or sends its alert at once once our own action
    # has landed in it (_release_quota_hold).
    _quota_held = None
    # Of the last alert: (print_serial, episode), what it told besides the
    # failure, and its id for the webhook. Under self.lock.
    _episode_alert = (None, frozenset(), None)
    # OwedAlert of this print, or None. Under self.lock.
    _alert_owed = None
    # True while a failure notice or our own alert waits only because a
    # chat Yes/No was pending (_deliver_held). Under self.lock.
    _confirm_held = False
    # LateCopy of each message a chat with an open question missed. Under
    # self.lock.
    _late_copies = ()
    # FailureNotice per (action, kind) of the failed printer actions of
    # this episode: each is told once, however many frames the printer
    # refuses, and is resent until delivered within NOTIFY_ATTEMPTS
    # (_process_one_frame). Cleared with the episode, the measurement and
    # the print, which retires any receipt still on its way.
    action_failures_told = frozenset()
    # Ids of the text-only failure notices, for their receipts.
    _notice_seq = 0
    # (detect_generation, ok) of the current run's last backend outcome:
    # ok True after a frame went through, False after selection or a
    # backend call failed; None before either. ai_verdicts_flowing() reads
    # it with the selected backend: both must hold for "AI watching".
    _run_backend = None

    def _frame_memory_policy(self):
        """Return this run's DECODED-candidate capacity (lowmem.py).

        JPEG candidates (scored by the daemon) always get the configured
        capacity.

        The first call reads MemTotal once and, on a low-memory board, also
        drops FrameStore's superseded-frame history to zero and logs the
        limits. Other boards keep the configured capacity and history.
        """
        if self.low_memory is None:
            self.mem_total_mib = lowmem.read_mem_total_mib()
            self.low_memory = lowmem.is_low_memory(self.mem_total_mib)
            self.frames.set_history(lowmem.frame_history(self.low_memory))
            if self.low_memory:
                self._logger.info(
                    "Low-memory board: decoded frame candidates %d, live-view "
                    "history %d (%s)",
                    lowmem.frame_capacity(self.frame_buffer_capacity, True),
                    lowmem.LOWMEM_FRAME_HISTORY,
                    lowmem.describe(self.mem_total_mib))
        return lowmem.frame_capacity(self.frame_buffer_capacity,
                                     self.low_memory)

    def _stop_picture_input(self, sink=None):
        """Close before stopping acquisition; never wait for a reader."""
        with self._camera_lifecycle_lock:
            active = self._active_picture_sink
            if sink is not None and sink is not active:
                sink.close()
                return
            if active is None:
                return
            active.close()
            self.frames.invalidate()
            self._active_picture_sink = None
            self.sampler_active = False
            try:
                self.camera_stop()
            except Exception as exc:
                self._logger.warning("Could not stop camera input: %s", exc)

    def _sync_picture_input(self):
        """Refresh run input after pause, source change or producer failure.

        The camera-failure notice is decided under _camera_lifecycle_lock
        and sent only after that lock is released.
        """
        buf, notice = self._refresh_picture_input()
        if notice is not None:
            self._notify_camera(notice, event="camera_lost")
        return buf

    def _refresh_picture_input(self):
        """Return (buffer, notice); the caller sends the notice unlocked."""
        with self._camera_lifecycle_lock:
            active = self._active_picture_sink
            wanted = (self._picture_input_ready and self.ai_running
                      and self.enable_AI and self.frame_sample_interval > 0
                      and not self.stop_event.is_set())
            if (active is not None and active.failed
                    and self._picture_input_ready and self.ai_running
                    and not self.stop_event.is_set()):
                self._picture_input_restarts += 1
                if self._picture_input_restarts > CAMERA_INPUT_RESTARTS:
                    # Published only while the run is current, checked
                    # and written under self.lock then _run_lock, like
                    # _note_backend_failed: a print start between STARTED
                    # and start_ai_thread() must not inherit this run's
                    # "detection is OFF" (status or chat). The run itself
                    # still retires either way.
                    run = self._picture_input_run or self._current_run()
                    with self.lock, self._run_lock:
                        current = self._run_is_current(run)
                        if current:
                            self.backend_error = (
                                "Camera input failed repeatedly; detection "
                                "is OFF.")
                    self._logger.error("Camera input exhausted its restart budget.")
                    self._stop_picture_input(active)
                    self.ai_running = False
                    self._picture_input_ready = False
                    if not current:
                        self._logger.info(
                            "Not reporting the camera failure of a "
                            "detection run that has ended.")
                        return None, None
                    return None, (
                        "⚠️ PiNozCam has stopped: the camera producer failed "
                        "repeatedly, so print failure detection is OFF.")
                self._logger.error("Camera input failed; restarting (%d of %d).",
                                   self._picture_input_restarts, CAMERA_INPUT_RESTARTS)
            if active is not None and (active.closed or not wanted):
                self._stop_picture_input(active)
                active = None
            if not wanted:
                return None, None
            if active is None:
                capacity, max_age, *decoded = self._picture_buffer_policy
                buf = NativeFrameBuffer(
                    capacity=capacity, max_age=max_age,
                    decoded_capacity=(decoded or [None])[0])
                self.frame_buffer = buf
                active = FramePictureSink(self, buf)
                self._active_picture_sink = active
                self.sampler_active = True
                try:
                    self.camera_start(active)
                except Exception as exc:
                    active.fail(exc)
                    self._logger.error("Camera start failed: %s", exc)
            return active.buffer, None

    def _prune_and_count(self):
        """Drop expired entries and recompute the failure count.

        The count is derived from the window on every prune to avoid stale
        state drift. Caller must hold self.lock.
        """
        cutoff = time.monotonic() - self.count_time
        self.ai_results.expire(cutoff)
        self.count = self.ai_results.alarms()
        if not self.count:
            self.last_alarm = None
        # Evidence is a tiny bounded heap; rebuild it after filtering.
        self.evidence = [
            item for item in self.evidence if item[2]['time'] >= cutoff
        ]
        heapq.heapify(self.evidence)
        return self.count

    def _warmed_up(self, now):
        """True once the warm-up is over: its first picture is as old as
        the Black Box is long."""
        return (self.detect_started_at is not None
                and now - self.detect_started_at >= self._warm_up_seconds())

    def _warm_up_seconds(self):
        return min(self.count_time, WARM_UP_AT_MOST)

    def warm_up_left(self, now):
        """[seconds left, seconds in all] of the warm-up that runs, or
        None. The status page asks without the lock."""
        started, needed = self.detect_started_at, self._warm_up_seconds()
        if started is None or now - started >= needed:
            return None
        return [math.ceil(started + needed - now), int(needed)]

    def _armed(self, now):
        """True once there is enough evidence to judge anything: the warm-up
        is over, and the ratio is not over the threshold only because the
        window holds fewer pictures than usual (_least_pictures), or only
        with alarms from before a pause: the user may have repaired the
        print since, and the pause took normal pictures out of the window."""
        if not self._warmed_up(now):
            return False
        seen, alarms = self.ai_results.seen, max(self.count, self.alarm_run)
        if not seen or self.count / seen < self.failure_ratio:
            return True
        return (alarms / self._least_pictures(alarms) >= self.failure_ratio
                and self._alarm_since_interruption())

    def _alarm_since_interruption(self):
        """Whether an alarm of the window is from after the last pause or
        outage. The status page asks without the lock."""
        since = self.interrupted_at
        try:
            return since is None or self.ai_results.alarm_since(since)
        except RuntimeError:            # a picture was counted meanwhile
            return True

    def _least_pictures(self, alarms):
        """The number of pictures that `alarms` are compared with, if the
        window does not hold more. Whatever took the others does not matter:
        a pause, a camera outage, 2 s of delay, or that the print began.

        One alarm alone (the picture before it was normal, too) is a false
        one as a rule. It is compared with the pictures of a full window
        (Pace), so it is enough only on a board that is so slow that it always
        is.

        More alarms are compared with 20 pictures or those of 30 s, or with a
        full window if that is less: so a failure in a print that pauses at
        each layer needs no full window.
        """
        if alarms == 1:
            return self.alarm_full
        # The status page reads this without the lock.
        step, enough = self.pace.mean, 0
        if step:
            # A longer interval counts at once when it is saved.
            step = max(step, getattr(self, "detection_interval", 0))
            enough = min(max(ENOUGH_PICTURES, 1 + int(ENOUGH_SECONDS / step)),
                         int(self.count_time / step))
        return max(1, self.ai_results.seen, enough)

    def _restart_warm_up_after_gap(self, now, judged_for, buf):
        """Start the warm-up again when no picture was counted for long.

        A pause, a camera outage or Enable AI off leaves the window thin or
        empty: one false alarm is then 1 of 1 = 100 % and would pause or
        cancel the print. The window, the evidence and an open episode stay.
        Call with self.lock held, before the picture is counted.

        A gap is more than 30 s and more than three usual steps. The time this
        picture was judged in is no gap, so a slow board never starts over. A
        shorter gap needs no warm-up, even if it empties the window: a few
        pictures alone decide nothing (_least_pictures).

        A gap in a warm-up does not start it again: the time so far counts,
        and that of the gap. With a new start each time, a camera that fails
        every 40 s would keep the detection off. Nor does a gap after a
        warm-up that had only alarms and has not acted yet: they are evidence
        enough. So if each picture shows the failure, gaps delay the action by
        one warm-up at most.

        A window that never holds more than one picture is as full as ever
        after a gap.

        Returns the gap in seconds when the warm-up starts again, else None.
        """
        last, self.detect_last_at = self.detect_last_at, now
        interrupted = buf is not self.detect_last_buffer
        self.detect_last_buffer = buf
        if self.detect_started_at is None or last is None:
            self.interrupted_at = now
            self.pace, self.alarm_full, self.alarm_run = Pace(), math.inf, 0
            self.alarms_only = True
            return None
        interval = getattr(self, "detection_interval", 0)
        mean = self.pace.mean               # without this step
        self.pace.picture(None if interrupted else now - last,
                          self.count_time,
                          (interval, getattr(self, "cpu_speed_control", None),
                           getattr(self.backend, "kind", None)))
        if interval >= self.count_time:
            return None
        gap = now - judged_for - last
        step = max(mean, interval)
        if interrupted or mean and gap > 3 * step:
            self.interrupted_at = now
        if (gap <= max(GAP_SECONDS, 3 * step)
                or not self._warmed_up(last)
                or self.alarms_only and not self.criterion_met):
            return None
        self.interrupted_at = self.detect_started_at = now
        self.detect_frames, self.alarms_only = 0, True
        return gap

    def _failure_still_in_view(self, ratio, failure_ratio):
        """Whether an open episode goes on in a warm-up, or in a window that
        a short gap made thin. Caller holds lock.

        After a pause the window starts empty or nearly so, and a ratio below
        the threshold proves nothing yet: a failure on 40 % of the pictures
        often misses the first ones. Ending the episode then would pause a
        print that the user resumed a second time for the same failure. It
        ends only when the ratio is below the threshold and the last
        EPISODE_END_FRAMES pictures and all since the pause are without an
        alarm. An alarm from before the pause that is still in the window
        does not keep it open: the user may have repaired the print since.
        """
        return (ratio >= failure_ratio
                or self.alarm_run > -EPISODE_END_FRAMES
                or self.ai_results.alarm_since(self.interrupted_at))

    def _decide(self, now):
        """One criterion, one threshold. Caller holds lock.

        Returns (threshold_met, ratio) using the configured ratio and
        window state.
        """
        ratio = 0.0
        if self.ai_results:
            ratio = self.count / float(self.ai_results.seen)
        self.last_ratio = ratio
        if not self._armed(now):
            return False, ratio
        return ratio >= self.failure_ratio, ratio

    def _action_escalates(self, threshold_met, decided_action):
        """True when this frame is a new escalation worth acting on.

        Escalation is decided by configured action level and existing
        episode level so notification-only frames do not block real actions.
        """
        return (threshold_met
                and decided_action > 0
                and decided_action > self.episode_action_level)

    def _push_evidence(self, entry):
        """Retain this alarming frame and evict oldest evidence entry if full.

        The sequence number stabilizes tie-breaking when timestamps match.
        Caller must hold self.lock.
        """
        self.evidence_seq += 1
        heapq.heappush(
            self.evidence, (entry['time'], self.evidence_seq, entry))
        while len(self.evidence) > EVIDENCE_KEEP:
            heapq.heappop(self.evidence)

    def _wait(self, seconds):
        """Interruptible delay. Returns False when asked to stop.

        Every wait in the detection loop goes through here and remains
        responsive to stop_event.
        """
        if seconds > 0:
            self.stop_event.wait(seconds)
        return self.ai_running and not self.stop_event.is_set()

    def _wait_for_next_check(self, interval, since, least):
        """_wait() until `interval` seconds after `since`, and at least
        `least`. A shorter Min. Check Interval that is saved meanwhile counts
        at once: it can have been 3600 s."""
        first = time.monotonic() + least
        while True:
            now = time.monotonic()
            due = max(first, since + min(interval, self.detection_interval))
            if not self._wait(min(max(0.0, due - now), CONSUMER_WAIT)):
                return False
            if time.monotonic() >= due:
                return True

    def _camera_watch(self, ok, now):
        """Edge-triggered camera-outage detector for the chat channels.

        Returns "offline" once per outage (after CAMERA_OFFLINE_AFTER
        seconds without a frame), "recovered" once when frames return after
        an alert, None otherwise.

        The loop moves camera_ok_at on by each wait of its own (the Minimum
        Check Interval, a backoff, Enable AI off): nobody looked for a frame
        then, so that time is no outage.

        Only the detection loop calls this, so it fires only during a print.
        """
        if ok:
            self.camera_ok_at = now
            if self.camera_alerted:
                self.camera_alerted = False
                return "recovered"
            return None
        if (not self.camera_alerted
                and now - self.camera_ok_at > CAMERA_OFFLINE_AFTER):
            self.camera_alerted = True
            self._outages += 1
            return "offline"
        return None

    def _watch_frameless_cycle(self, now, too_large=None):
        """A detection cycle without a usable frame: the camera watch, and
        its one camera-lost notice per outage, which goes again only if no
        chat got it. ``too_large``: the size of a picture that arrived and
        was over the memory budget for a picture."""
        self._camera_too_large = too_large is not None
        if (self._camera_watch(False, now) != "offline"
                and not (self.camera_alerted and self._camera_untold)):
            return
        self._camera_untold = False
        if too_large is not None:
            self._notify_camera(
                "⚠️ The camera's pictures are too large for AI detection "
                "(%d x %d pixels). Print failure detection is BLIND until "
                "you choose a lower camera resolution." % tuple(too_large),
                self._camera_again, event="camera_lost")
            return
        self._notify_camera(
            f"⚠️ Camera lost: no frame for {int(CAMERA_OFFLINE_AFTER)} "
            "s. Print failure detection is BLIND until the camera "
            "returns.", self._camera_again, event="camera_lost")

    def _too_large_picture(self, now):
        """The size of the pictures that arrive but are too large to decode in
        Python, or None."""
        size, at = self._too_large
        return size if now - at <= CAMERA_OFFLINE_AFTER else None

    def _camera_again(self):
        """No chat got the camera-lost notice (NotifyMixin._tell_later): the
        next cycle without a picture sends it, if the camera is still
        lost."""
        self._camera_untold = True

    def camera_state(self):
        """"ok", "offline" (no usable frame for a while) or "too_large"."""
        if not self.camera_alerted:
            return "ok"
        return "too_large" if self._camera_too_large else "offline"

    def _watch_judged_picture(self, run, usable, now, too_large=None):
        """The camera watch for a picture that went to the backend, and its
        notice. Only a decode tells if a camera JPEG is a frame, so this
        comes after an inference: a run that ended meanwhile neither
        reports to the next print's chats nor counts in its watch."""
        with self.lock, self._run_lock:
            if not self._run_is_current(run):
                return
        if not usable:
            self._watch_frameless_cycle(now, too_large)
        elif self._camera_watch(True, now) == "recovered":
            self._notify_camera("⚠️ Camera is back. Print failure detection "
                                "has resumed.", event="camera_back")

    def _notify_camera(self, text, again=None, event="message"):
        """One operational notice to every configured medium.

        Mute is respected. Used for camera-offline and AI-cannot-start
        events and is outside the normal notification budget. `again` is
        called later if no chat got it (NotifyMixin._notify_lasting).
        """
        self._logger.warning("%s", text)
        if again is None:
            self.notify_all(text, buttons=True, wait=False, event=event)
        else:
            self._notify_lasting(text, again, event, self._outages)

    def _publish_backend_failure(self, exc, config=None):
        """Record a failed backend selection or start under its configuration.

        All three records are replaced together, so the failure of a new
        selection never sits beside an "AI cannot start" record or a
        fallback of an earlier one. Every text is redacted here, before the
        status page or a chat notice can see it.
        """
        self.backend_status_config = (config or self.backend_config_in_use
                                      or backend_config(self))
        self.backend_error = self.redact(str(exc))
        self.backend_fallback = None
        self.ai_unavailable = (exc.record(self.redact)
                               if isinstance(exc, AiCannotStart) else None)

    def backend_status(self):
        """(backend_error, ai_unavailable, backend_fallback) for the status page.

        Records of another backend configuration than the one the detection
        run uses -- or, between runs, the saved one -- are left out: after
        a backend change, the old backend's failure is not the new one's.
        """
        backend = self.backend
        fallback = (getattr(backend, "fallback", None) if backend is not None
                    else self.backend_fallback)
        stamp = self.backend_status_config
        wanted = self.backend_config_in_use or backend_config(self)
        if stamp is not None and stamp != wanted:
            return None, None, None
        return self.backend_error, self.ai_unavailable, fallback

    def python_pictures(self):
        """Why camera pictures are decoded and filtered by sharpness in Python
        now, for the status page; None while the daemon does it."""
        backend = self.backend
        if backend is None:
            return None
        return (getattr(backend, "native_problem", None)
                or self.unread_picture)

    def _current_run(self):
        """The DetectRun a worker starting now belongs to."""
        return DetectRun(self.detect_generation, self.print_serial,
                         getattr(self, "run_generation", 0))

    def _run_is_current(self, run):
        """True while ``run`` is the detection run that may publish.

        Call with self.lock and then _run_lock held, so the answer cannot
        change before the caller has published: stop_ai_thread and
        start_ai_thread move detect_generation under _run_lock, and a
        print start moves print_serial under self.lock. The serial is
        checked too because a print start retires the old print at once,
        while detect_generation only moves later, in start_ai_thread:
        without it, an inference of print A that returns in that gap would
        send A's "AI has started" notice in print B and put A's backend
        error on B's status. stop_event covers the retirements that move
        neither (shutdown): a newer worker clears it only after this one
        has exited.
        """
        return (run.serial == self.print_serial
                and run.generation == self.detect_generation
                and not self.stop_event.is_set())

    def _verdict_is_current(self, run, epoch=None):
        """True while a verdict of ``run`` may still change detection state.

        **Caller holds self.lock**, and makes its write in the same locked
        section: a print start and reset_measurement() clear the state and
        bump measurement_epoch under self.lock, so a verdict either writes
        before the clear (which then removes it) or sees the new epoch and
        is discarded. Without this, a late evidence encode of print A would
        land in print B's cleared evidence list, set B's criterion and send
        A's alert.

        ``epoch`` is the measurement_epoch the verdict was counted under
        (None before it was counted). print_serial, detect_generation and
        stop_event also retire a run that was stopped or replaced without
        a reset; they only ever move forward, so reading them without
        _run_lock can only make a stale verdict look stale sooner.
        """
        return (run.serial == self.print_serial
                and run.generation == self.detect_generation
                and not self.stop_event.is_set()
                and (epoch is None or epoch == self.measurement_epoch))

    def _alert_is_current(self, run, epoch, own_action=False):
        """True while a COMMITTED verdict may still keep its evidence and
        send its alert. **Caller holds self.lock**, and writes in the same
        locked section.

        Weaker than _verdict_is_current on purpose: the run itself may
        have stopped. A verdict that passed action_gate may have paused or
        stopped the printer itself, and the PRINT_PAUSED / CANCELLED that
        follows stops its run while the alert is still being drawn; the
        failure it reports is still a failure of this print. It must be
        the same print (print_serial) and the same measurement
        (measurement_epoch): a print start bumps both, and a reset the
        epoch, under self.lock, so nothing of a verdict lands in a new
        print or a reset window.

        Except for a verdict that touched the printer itself
        (`own_action`): it committed at action_gate, where a reset cannot
        land, so a reset after that -- a detection-settings save -- comes
        after the commit and leaves its alert and evidence alone, as a
        camera change does. Such a verdict then writes nothing of the
        episode into the new measurement (_process_one_frame).
        """
        return (run.serial == self.print_serial
                and (own_action or epoch == self.measurement_epoch))

    def _alert_outlived_print(self, run, own_action):
        """True when a verdict that touched the printer itself has seen its
        print replaced by the next one. **Caller holds self.lock.**

        Its alert tells what PiNozCam did to a print that is over, so it
        still goes out -- as that print's, with the facts fixed when it
        committed, and touching nothing of the print running now
        (_send_outlived_alert). Any other verdict of an earlier print is
        discarded (_alert_is_current).
        """
        return own_action and run.serial != self.print_serial

    def _alert_quota_open(self, now):
        """True when an alert edge registered now would be sent: the
        maxNotification quota (_over_quota, without holding the episode)
        and notifyInterval as _process_one_frame applies them. **Caller
        holds self.lock.**"""
        if self._over_quota(False):
            return False
        return not (self.notify_interval > 0
                    and self.last_notify_at is not None
                    and now - self.last_notify_at < self.notify_interval)

    def _alert_resends(self):
        """Alert id -> AlertResend of the alerts that resend themselves.
        **Caller holds self.lock.** Made on first use."""
        resends = self.__dict__.get("_alert_resend_map")
        if resends is None:
            resends = self.__dict__.setdefault("_alert_resend_map", {})
        return resends

    def _platform_job_moved(self, expected):
        """The platform's current PrintFile when it is another job than
        ``expected``, the PrintFile the current print started with
        (print_file); else None.

        Called under action_gate, right before a printer action: the
        platform starts the next job before its start event reaches the
        core (and may send the old job's end even later), so until then
        print_serial still names the old print.

        A different file alone is not proof of another job: a printer
        running a job from its own storage may open other files within
        it (Marlin's M32 and subroutines), and the platform's job file
        follows them without a new start. Only a job the platform feeds
        the printer itself (on_printer False) keeps its file to the end,
        so only there does another file mean another job. A job from the
        other storage is another job, whatever its name (same_job). A
        switch from one printer file to another stays unresolved: it may
        be the same job. A failing status read is not a mismatch -- a
        broken reading must not disable the action. The same file printed
        again is not told apart.
        """
        if expected is None:
            return None
        try:
            current = printer_status_or_unknown(self, self._logger).file
        except Exception:                               # noqa: BLE001
            self._logger.exception("Could not read the current job before "
                                   "a printer action; acting anyway.")
            return None
        return other_job(expected, current)

    # Keys of the warnings that repeat on every alarming frame while an
    # episode lasts and the printer keeps refusing its action. The action
    # ones are families: the key also names the action, and for an
    # unexpected error its class, so one cannot hide another.
    _REPEATING = ("criterion", "action-request", "action-refused",
                  "action-error", "picture", "status")

    def _repeat_limiter(self):
        """This core's RepeatLimiter, made on first use."""
        limiter = self.__dict__.get("_warn_limiter")
        if limiter is None:
            limiter = self.__dict__.setdefault("_warn_limiter",
                                               RepeatLimiter())
        return limiter

    def _log_repeating(self, key, level, msg, *args, exc_info=False):
        """Log a line that repeats while one condition lasts.

        Debug Logging on: every time. Off: the first in full, then at most
        one a minute that also says how many were not logged, so a printer
        that refuses Pause for an hour writes about 60 lines per warning,
        not 3,600. Only the logging is limited: the caller still does
        whatever the line reports (the printer action is retried as
        before).
        """
        if not getattr(self, "debug_logging", False):
            dropped = self._repeat_limiter().admit(key)
            if dropped is None:
                return
            if dropped:
                msg += " [%d more like this in the last %.0fs not logged]"
                args += (dropped, self._repeat_limiter().interval)
        self._logger.log(level, msg, *args, exc_info=exc_info)

    def _warn_episode_over(self, keys=None):
        """End repeating warnings (default: all of an episode's), saying
        how many of each the limit kept out of the log.

        A key may be a family name ("action-refused"), which ends every
        key of that family (("action-refused", 1), ...)."""
        pending = self._repeat_limiter().reset(
            self._REPEATING if keys is None else keys)
        for key, dropped in sorted(pending.items(), key=lambda kv: str(kv[0])):
            if isinstance(key, tuple):
                key = ":".join(str(part) for part in key)
            self._logger.warning(
                "%d more '%s' warnings were not logged before the "
                "condition ended.", dropped, key)

    def _debug_logging_flipped(self):
        """The Debug Logging switch was flipped (SettingsMixin.save_settings).

        Every repeating warning starts over, both ways: what the limit
        kept out of the log so far is summarised now, and the first
        occurrence after the change is logged in full -- after switching
        it off, too, when the limit takes over again from a clean state.
        """
        self._warn_episode_over()

    def _debug_logging_on(self):
        """The Debug Logging switch now; NozcamBackend asks it per line."""
        return bool(getattr(self, "debug_logging", False))

    def _discard_late_verdict(self, what):
        """Log one discarded late verdict (at INFO: Debug Logging only)."""
        self._logger.info(
            "Discarding %s of a frame whose detection run or measurement "
            "has ended (print stopped, a new print started, or the window "
            "was reset).", what)

    def ai_verdicts_flowing(self):
        """True while the current run has a selected backend AND its last
        backend call produced a verdict.

        The two are checked separately: a run that has not yet selected a
        backend (or whose selection failed) has none, and a run that
        selected one has not watched anything until a frame went through
        -- after a resume, too, where the retained warm-up would otherwise
        read as "watching". A failed backend call ends it until the next
        frame goes through.
        """
        return (self.backend is not None
                and self._run_backend == (self.detect_generation, True))

    def run_backend_failed(self):
        """True when the current run's last backend outcome was a failure."""
        return self._run_backend == (self.detect_generation, False)

    def _note_backend_failed(self, run, error=None):
        """A backend call of ``run`` failed: no verdicts until one passes.

        ``error`` (already redacted) replaces backend_error. Returns False,
        changing nothing, when ``run`` has ended.
        """
        with self.lock, self._run_lock:
            if not self._run_is_current(run):
                return False
            self._run_backend = (run.generation, False)
            if error is not None:
                self.backend_error = error
            return True

    def _note_failure_in_a_row(self, run, exc, count):
        """The ``count``-th failed call or start of the backend in a row.

        The page gets the reason at once. From BACKEND_FAILURES_TOLD on it is
        "AI cannot start": such a backend passes every start or was chosen by
        hand, so nothing else tells the print that nobody watches it. Not
        while the CPU is about to take over: its own start says how that went.
        """
        reason = str(exc) or type(exc).__name__
        if (count < BACKEND_FAILURES_TOLD
                or getattr(self.backend, "cpu_next", False) is True):
            self._note_backend_failed(run, self.redact(reason))
            return
        kind = getattr(self.backend, "kind", None)
        self._note_ai_cannot_start(
            _selection_failure(BackendUnavailable(reason), (kind,)), run=run)

    def _note_ai_cannot_start(self, exc, config=None, run=None):
        """Publish an AiCannotStart: status, tab and one chat notice.

        Detection is OFF while this lasts, which a print must not learn from
        silence, so it is told like a lost camera: once per print, through
        the same operational notice, and once more when the AI does start.
        A second failure after that recovery, in the same print, updates
        the status but sends no further notice: one per print is enough. A
        notice that no chat got does not count (_ai_again).

        ``run`` is the detection run that failed (default: the one starting
        now). A run that has ended publishes nothing: its print is over,
        and a late failure of it must not take the notice of the print
        that replaced it. The notice is counted against the run's own
        print, captured when it started.
        """
        run = run or self._current_run()
        with self.lock, self._run_lock:
            if not self._run_is_current(run):
                self._logger.info(
                    "Ignoring a backend failure of a detection run that has "
                    "ended: %s", exc)
                return
            self._publish_backend_failure(exc, config)
            self._ai_failed = True
            self._run_backend = (run.generation, False)
            if self._ai_cannot_start_told == run.serial:
                return
            self._ai_cannot_start_told = run.serial
            short = [dict(r, reason=_shorten(r["reason"], AI_REASON_CHARS))
                     for r in self.ai_unavailable["reasons"]]
        # Outside the lock: a notice is the slow part, and the claim above
        # already makes it the only one of this print.
        self._notify_camera(
            f"⚠️ {AI_CANNOT_START}: print failure detection is OFF. "
            f"{describe_reasons(short)}", self._ai_again, event="ai_error")

    def _ai_again(self):
        """No chat got the AI-cannot-start notice of this print
        (NotifyMixin._tell_later): the next failed start sends it. An AI that
        runs by now has none, so nothing old is told."""
        with self.lock:
            self._ai_cannot_start_told = self._ai_started_told = None

    def _note_ai_started(self, run=None):
        """A frame went through: clear AI-cannot-start, and tell the chats
        once per print if they were told this print that it could not.

        Returns False, changing nothing, when ``run`` (default: the one
        starting now) has ended; its verdict is then discarded.
        """
        run = run or self._current_run()
        with self.lock, self._run_lock:
            if not self._run_is_current(run):
                return False
            if self._ai_failed:
                self._ai_failed = False
                self._outages += 1
            self.backend_error = None
            self.ai_unavailable = None
            self._run_backend = (run.generation, True)
            serial = run.serial
            tell = (self._ai_cannot_start_told == serial
                    and self._ai_started_told != serial)
            if tell:
                self._ai_started_told = serial
        if tell:
            self._notify_camera("⚠️ AI has started. Print failure detection "
                                "has resumed.", event="ai_back")
        return True

    def _decode_encoded_frame(self, frame, warn_state):
        """Decode raw JPEG or owned PIL and apply its paired orientation.

        Geometry is committed by the sink after its stale/closed checks;
        decoding itself cannot retarget the mask or publish a live frame.
        """
        try:
            from io import BytesIO

            from PIL import Image
            data, info = frame.data, frame.info
            # All turns together make one new picture, while the first is kept.
            turned = bool(info.flip_h or info.flip_v or info.rotate90)
            if isinstance(data, bytes):
                raw = Image.open(BytesIO(data))
                image = None
                try:
                    if raw.format != "JPEG":
                        raise ValueError("the encoded picture is not JPEG")
                    lowmem.load(raw, max(turned, raw.mode != "RGB"))
                    # A colour JPEG already decodes to RGB, and nothing else
                    # holds this freshly decoded image, so keep it instead of
                    # converting it into a second full-frame copy.
                    image = raw if raw.mode == "RGB" else raw.convert("RGB")
                finally:
                    # Release the decoder's copy only when a converted one
                    # replaced it; closing the kept image would discard it.
                    if image is not raw:
                        raw.close()
            else:
                # Only a copy is handed out; a turn makes one.
                lowmem.load(data, 1 + (turned and data.mode != "RGB"))
                image = (data if turned and data.mode == "RGB"
                         else data.convert("RGB"))
            return self.transform_image(
                image, info.flip_h, info.flip_v, info.rotate90)
        except Exception as exc:                        # noqa: BLE001
            if isinstance(exc, lowmem.PictureTooLarge):
                self._too_large = exc.size, time.monotonic()
            self._note_sampler_failure(warn_state, exc)
            return None

    def _put_and_publish(self, buf, image, score, captured_at, epoch,
                         input=None, began_at=None):
        """put() one candidate and, only on acceptance, publish it.

        Gating the publish on put()'s own return is what stops a
        frame refused for a stale epoch (or a closed buffer) from
        reaching the live view: it predates a settings/camera change
        and would be shown under a mask that has since moved.
        """
        if not buf.put(image, score, captured_at, epoch, began_at):
            return False
        # FrameStore rechecks the bound offer at its actual write. An epoch
        # may have moved after put() released the candidate-buffer lock.
        return self.frames.publish_camera(image, captured_at, input=input)

    def _decode_candidate(self, picture):
        """The turned RGB image of a chosen camera JPEG, or None.

        For a verdict without a daemon that takes JPEGs, and whenever a
        judged one is shown with a turn, a zone or boxes. Its time is part
        of no other number, so Debug Logging has a line for it.
        """
        started = time.monotonic()
        image = self._decode_encoded_frame(picture,
                                           self._candidate_decode_warnings())
        if self._debug_logging_on():
            self._logger.debug("camera JPEG decoded in Python: %.1f ms",
                               (time.monotonic() - started) * 1000.0)
        return image

    def _judge(self, frame, candidate):
        """What the backend finds on `frame`: NozcamBackend.infer's answer,
        boxes in frame.size pixels. Never under a lock of the core.

        A camera JPEG goes to the daemon as it is, with the turn and the
        zone to apply; the backend asks frame.decoded() for the pixels when
        the daemon takes no JPEGs or leaves this one to Pillow. Raises
        FrameRefused and StaleContext besides what infer() raises.
        """
        options = (self.scores_threshold, self.img_sensitivity, self.ai_cpus)
        if frame.picture is None:
            # Pillow decoded it (no JPEG input, or given up): counted with
            # the JPEG input's outcomes. A stand-in backend may not count.
            counted = getattr(self.backend, "count_decoded_in_python", None)
            if counted is not None:
                counted()
            return self.backend.infer(frame.image(), *options)
        # Where the daemon scores the frames, one is judged under the context
        # it was taken in, and refused once a newer one has retired that. Any
        # other gets a context of its own: an id kept over several frames
        # could be older than one the daemon has seen meanwhile (a sampling
        # channel that opened and failed), and every frame after that would
        # be refused.
        context = JpegContext(
            candidate.context_id or next_context_id(), next_frame_id(),
            None if frame.mask is None else frame.mask.packed, frame.decoded)
        return self.backend.infer_jpeg(frame.picture, context, *options)

    def _annotated_picture(self, frame, scores, boxes, labels, severity,
                           shown):
        """The judged frame with the boxes it was shown with, a picture of
        its own.

        Not under a lock: a frame the daemon judged is decoded here for the
        first time. If that fails now (no memory, say), the evidence and
        the alert say so instead of a picture. They go out all the same: the
        printer may be paused already, and nobody would know why. None if
        no picture can be drawn at all: the alert then goes as text.
        """
        try:
            image = frame.copy()
        except Exception as exc:                          # noqa: BLE001
            self._logger.error("Could not make the alert's picture: %s", exc)
            image = None
        try:
            if image is None:
                return self.create_image_with_text("Picture not available")
            return self.draw_response_data(scores, boxes, labels, severity,
                                           image, shown=shown)
        except Exception as exc:                          # noqa: BLE001
            self._no_picture(exc)
            return None

    def _no_picture(self, exc):
        """Log that an alert goes without its picture. Drawn again on each
        alarming frame until there is evidence, so it can repeat."""
        self._log_repeating("picture", logging.ERROR,
                            "Could not make the alert's picture; the alert "
                            "goes as text: %s", exc)

    def _candidate_decode_warnings(self):
        """The rate-limit state of the detector's candidate decodes."""
        warnings = getattr(self, "_candidate_warnings", None)
        if warnings is None:
            warnings = self._candidate_warnings = {"count": 0, "at": 0.0}
        return warnings

    def _note_sampler_failure(self, warn_state, exc):
        """Log one dropped candidate, rate-limited.

        The usual cause can fail on every picture, which would be several
        lines a second.
        """
        warn_state["count"] += 1
        now = time.monotonic()
        if now - warn_state["at"] > SAMPLER_WARN_EVERY:
            self._logger.warning(
                "Frame sampler could not use a frame (%d since the "
                "last message): %s", warn_state["count"], exc)
            warn_state["at"] = now
            warn_state["count"] = 0

    def process_ai_image(self):
        """Run the detector behind one thread-level exception boundary."""
        # This run's generation and print, captured before anything else:
        # the crash below is published against them, like every other
        # failure of the run.
        with self._run_lock:
            run = self._current_run()
        try:
            self._process_ai_image_impl(run)
        except Exception as exc:                           # noqa: BLE001
            self.ai_running = False
            error = "Detection thread stopped: {}".format(self.redact(
                str(exc)))
            # Not on the status of a print that started after this run
            # ended (_run_is_current, under self.lock then _run_lock).
            with self.lock, self._run_lock:
                current = self._run_is_current(run)
                if current:
                    self.backend_error = error
            self._logger.exception("Detection thread stopped unexpectedly: %s",
                                   exc)
            if current:
                # Nothing starts it again before the next print or resume.
                try:
                    self._notify_camera(
                        "\u26a0\ufe0f PiNozCam has stopped after an error: print "
                        "failure detection is OFF for this print. Pause and "
                        "resume the print to start it again.")
                except Exception:                          # noqa: BLE001
                    self._logger.exception("The notice was not sent.")
        finally:
            self.backend_config_in_use = None
            # These operations are idempotent and cover unexpected exits.
            self._picture_input_ready = False
            self._stop_picture_input()
            self.frame_buffer.close()
            self.frames.invalidate()
            # The run's repeating warnings end with it; the next run (the
            # next print, or this one resumed) logs its first in full.
            self._warn_episode_over()
            try:
                self._shutdown_backend()
            except Exception as exc:                      # noqa: BLE001
                self._logger.exception(
                    "Could not stop the inference backend after detection: %s",
                    exc)
            self.ai_running = False

    def _process_ai_image_impl(self, run=None):
        """Detection loop: one frame every detection_interval seconds.

        Runs in its own thread and ends when stop_ai_thread() sets
        stop_event, which every wait in here honours.

        The fixed interval keeps sample cadence stable across hardware and
        prevents runaway CPU usage.
        """
        if isinstance(self, Host):
            missing = missing_capabilities(self)
            if missing:
                raise CapabilityMissing("Required host hooks missing: " + ", ".join(missing))

        if run is None:
            # This run's generation and print, captured before anything
            # else: every failure or recovery it publishes is checked
            # against them.
            with self._run_lock:
                run = self._current_run()
        if not self._select_backend(run):
            self._logger.info(
                "Detection thread stopped while the backend was unavailable."
            )
            return

        delay = self.ai_start_delay
        if self.print_started_at is not None:
            # Only what is left of it: a resume is a run of its own.
            delay -= time.monotonic() - self.print_started_at
        if delay > 0:
            self._logger.info(
                "Waiting %.0fs before starting AI processing", delay)
        if not self._wait(max(0, delay)):
            self._logger.info(
                "Detection thread stopped during the start delay."
            )
            self._shutdown_backend()
            return

        # The camera watch starts its grace period NOW: a print that
        # begins with a dead camera deserves the same notice as one
        # whose camera dies mid-print.
        self.camera_ok_at = time.monotonic()
        self.camera_alerted = False

        self._picture_buffer_policy = (
            self.frame_buffer_capacity, self.frame_buffer_max_age,
            self._frame_memory_policy())
        self._picture_input_restarts = 0
        self._picture_input_run = run
        self._picture_input_ready = True
        buf = self._sync_picture_input()
        failures = 0        # failed calls and starts of the backend in a row

        while self.ai_running and not self.stop_event.is_set():
            cycle_started = time.monotonic()

            self._follow_cpu_changes(cycle_started)
            buf = self._sync_picture_input()
            if buf is None:
                if not self._wait(1):
                    break
                self.camera_ok_at += time.monotonic() - cycle_started
                continue

            # Seconds the backend's failure backoff still has to run.
            backoff = 0.0
            seen = True
            try:
                seen = self._process_one_frame(buf, run) is not False
                if not self.run_backend_failed():
                    failures = 0
            except AiCannotStart as exc:
                # No backend passed its start. Nothing is detected, the
                # loop stays (a later start may pass), and it waits out the
                # backoff instead of taking a frame per refusal: with the
                # default Min. Check Interval of 0 it would otherwise
                # spin through every frame the camera produces.
                self._note_ai_cannot_start(exc, run=run)
                backoff = exc.retry_in or 0.0
                self._logger.warning("Detection skipped: %s", exc)
            except BackendUnavailable as exc:
                # Expected while the backend is in restart backoff. Not a
                # traceback-worthy event, and explicitly NOT a reason to
                # stop the loop or touch the print: a monitor that gave up
                # looks exactly like one that sees nothing wrong. Waits
                # out the backoff, like AiCannotStart above.
                if exc.retry_in is None:
                    failures += 1
                    self._note_failure_in_a_row(run, exc, failures)
                else:
                    # A refused start is no new failure, and its "next
                    # attempt in 30s" must not replace the reason.
                    self._note_backend_failed(
                        run, None if self.backend_error
                        else self.redact(str(exc)))
                backoff = exc.retry_in or 0.0
                self._logger.warning("Detection skipped: %s", exc)
            except Exception as exc:
                # One bad frame must never end the print monitor. A failed
                # backend call has scheduled its restart; wait that out
                # rather than taking frames the backend would refuse.
                retry_in = getattr(self.backend, "retry_in", 0.0)
                if isinstance(retry_in, (int, float)):
                    backoff = retry_in
                if self.run_backend_failed():
                    failures += 1
                    self._note_failure_in_a_row(run, exc, failures)
                else:
                    failures = 0        # it judged the frame
                self._logger.error(
                    "Detection cycle failed: %s", exc, exc_info=True
                )

            elapsed = time.monotonic() - cycle_started
            # Log only when detection_interval is configured.
            if self.detection_interval and elapsed > self.detection_interval:
                self._logger.info(
                    "Cycle took %.1fs, longer than the %ds detection "
                    "interval; running as fast as the hardware allows.",
                    elapsed, self.detection_interval,
                )
            interval = self.detection_interval
            if not seen:
                # No check took place, so the next one is due at once. A
                # whole interval would leave the print unwatched for it.
                interval = min(interval, CONSUMER_WAIT)
            waited_from = time.monotonic()
            if not self._wait_for_next_check(interval, cycle_started, backoff):
                break
            if seen:
                self.camera_ok_at += time.monotonic() - waited_from

        self._picture_input_ready = False
        self._stop_picture_input()
        self.frames.invalidate()
        self._logger.info("Detection thread exiting.")
        self._shutdown_backend()

    def _select_backend(self, run=None):
        """Build the backend and check its files, retrying until they pass.

        A missing daemon or model (a CPU model being reinstalled, say) is
        not final: each attempt rebuilds the backend from the current
        settings and retries with the usual backoff (1 s, 5 s, then every
        30 s), so a restored file resumes detection without a restart.
        Every failure is "AI cannot start" -- selection builds the only
        backend this run would have -- told once per print; the error
        stays on the status page until a frame goes through.
        Returns True with self.backend set, False when the run stopped.
        """
        run = run or self._current_run()
        failures = 0
        # The plan is as old as the last start-up or save; the camera input
        # is placed by it before the daemon starts.
        self._refresh_cpu_plan()
        while True:
            config = backend_config(self)
            self.backend_config_in_use = config
            try:
                backend = NozcamBackend(
                    self.plugin_dir, self._logger, backend=config[0],
                    verbose=self._debug_logging_on)
                backend.preflight()
            except BackendUnavailable as exc:
                failures += 1
                delay = backoff_delay(failures)
                self._logger.error(
                    "Inference backend unavailable (%d in a row), retrying "
                    "in %.0fs: %s", failures, delay, exc)
                if not isinstance(exc, AiCannotStart):
                    exc = _selection_failure(exc, config)
                self._note_ai_cannot_start(exc, config, run)
                if not self._wait(delay):
                    return False
                continue
            with self.lock, self._run_lock:
                # Records of another configuration describe a backend this
                # run does not use. A run that has ended leaves the
                # status alone (_run_is_current).
                if (self.backend_status_config != config
                        and self._run_is_current(run)):
                    self.backend_error = None
                    self.ai_unavailable = None
                    self.backend_fallback = None
                    self.backend_status_config = config
            backend.replan = self._refresh_cpu_plan
            self.backend = backend
            self._tell_backend_scoring_cpus()
            self.backend_kind = getattr(
                backend, "kind", getattr(self, "backend_kind", None))
            self._logger.warning("Inference backend: %s",
                                 backend.describe())
            return True

    def reset_measurement(self):
        """Restart the ratio window, the warm-up and the evidence.

        One measurement: the window, its counters, the alarm edges and the
        retained evidence frames were all gathered under one set of
        conditions -- detection parameters AND the camera producing the
        frames. Whichever of those changes, statistics from before it are
        not comparable with statistics from after it, so the whole
        measurement restarts. Shared by the settings-save path and the
        camera-change path below.
        """
        # Under action_gate too (always before self.lock): a verdict
        # re-checks the epoch under the gate when it acts, so the reset
        # cannot land between that check and the printer call.
        with self.action_gate, self.lock:
            self._restart_measurement()
        # The warnings of the old measurement end with it: its episode is
        # gone, and the next one logs its first warning in full.
        self._warn_episode_over()

    def _restart_measurement(self):
        """reset_measurement()'s writes, for a caller that publishes what
        ends the measurement in the same section (_publish_settings).
        **Caller holds action_gate and self.lock.**"""
        self.measurement_epoch += 1
        self.detect_started_at = None
        self.detect_frames = 0
        self.ai_results.clear()
        self.last_alarm = None
        self.count = 0
        self.last_ratio = None
        self.criterion_met = self.notify_met = False
        self.episode_action_level = 0
        self.notify_attempts = 0
        self.action_failures_told = frozenset()
        self.evidence = []
        # In-flight alerts stay registered: they are alerts of this
        # print, and a delivery still counts toward its maxNotification
        # and notifyInterval. The bump above retires only their hold on
        # the measurement: their receipts no longer re-arm an episode
        # or spend its retries (_alert_settled).

    def _process_one_frame(self, buf, run=None):
        """Grab, mask, infer, annotate and act on a single frame.

        `buf` is this detection thread's own candidate buffer, passed in
        for the same reason the sampler's is: nothing here should be able
        to reach a previous generation's. `run` is the detection run it
        belongs to (default: the one starting now).

        Returns False when there was no picture, or none that can be judged.
        """
        run = run or self._current_run()
        while True:
            with self.lock:
                self._prune_and_count()
                # The measurement and the detection settings the candidate
                # is judged under, taken before it is (and so before
                # inference, 0.3-8 s): a print start, a reset or a
                # detection-settings save from here on retires the verdict
                # before it reaches the warm-up, the live view or the
                # window.
                epoch = self.measurement_epoch
                decided_generation = self.settings_generation
                # And the epoch of the buffer it is taken from. A camera
                # change bumps it (MaskMixin._note_source_frame), and a
                # save publishes its generation first and retires the
                # buffer only after applying the rest
                # (SettingsMixin.save_settings). Either way a candidate
                # whose buffer epoch has moved was taken under conditions
                # that are gone: the new camera's frame judged as the old
                # one's, or a frame taken while a save was still being
                # applied.
                buffer_epoch = buf.epoch
                # In the same self.lock section as the buffer epoch: the
                # camera thread counts a change and bumps the epoch in one
                # self.lock section (MaskMixin._note_source_frame), so an
                # epoch that is already the new camera's comes with its
                # count, and the measurement restarts before any of its
                # frames is counted.
                camera_changes = self.camera_changes
            if camera_changes == self._camera_changes_reset:
                break
            # A camera change ends the measurement HERE, between two
            # frames, and only here: a verdict that committed at
            # action_gate has finished its alert and evidence by now. The
            # camera thread only counts the change and moves the buffer
            # epoch, which retires the old camera's verdicts that have not
            # committed yet (the checks below and at action_gate). One
            # reset per count read, however many changes it covers; only
            # this thread writes _camera_changes_reset, and action_gate
            # compares the count with it.
            self._camera_changes_reset = camera_changes
            self.reset_measurement()
            self.frames.invalidate()
            self._logger.warning(
                "Camera identity or aspect changed; the ratio window, "
                "warm-up and evidence were reset. Statistics start over "
                "on the new camera's frames.")

        # Wait for a candidate from the buffer; do not initiate camera
        # reads here.
        entered = time.monotonic()
        candidate = buf.take(timeout=CONSUMER_WAIT)
        now_grab = time.monotonic()
        if candidate is None:
            # Frameless cycle: report it, never fetch. The camera watch
            # turns 30 s of these into ONE chat notice.
            self._watch_frameless_cycle(now_grab,
                                        self._too_large_picture(now_grab))
            # A CLOSED buffer returns None without waiting -- the
            # sampler closes it as it dies -- so make the empty cycle
            # cost the full tick either way: a dead sampler must poll
            # at 1 Hz, not spin the loop.
            self._wait(max(0.0, CONSUMER_WAIT - (now_grab - entered)))
            return False
        frame_age = now_grab - candidate.captured_at
        # A camera change (or a print start) while the candidate was being
        # waited for: no inference for a measurement that is gone. A
        # detection-settings save is left to the check after inference.
        with self.lock:
            retired = (decided_generation == self.settings_generation
                       and (epoch != self.measurement_epoch
                            or buf.epoch != buffer_epoch))
            # The webhook that may get this picture, "" for none. It can be
            # older than the last save, in the buffer or on its way from the
            # camera: the new address and the new permission are for pictures
            # that began later.
            picture_to = (self.webhook_url
                          if (getattr(self, "webhook_picture", False)
                              or getattr(self, "webhook_picture_link", False))
                          and candidate.began_at > self.webhook_changed_at
                          else "")
            # The same for the link that a browser gets.
            linked = (getattr(self, "webhook_picture_link", False)
                      and candidate.began_at > self.picture_link_changed_at)
        try:
            if not retired:
                # The frame from here on: the verdict, the live view, the
                # evidence and the alert all take their pixels from it.
                frame = AnalysisFrame(candidate.image, self.mask_snapshot(),
                                      self._decode_candidate)
                (scores, boxes, labels, severity, percentage_area,
                 elapsed_time) = self._judge(frame, candidate)
        except FrameRefused as exc:
            # Not a frame: damaged, or over the daemon's limits, or Pillow
            # cannot read it either (the Pillow-path sampler would have
            # dropped it). The camera watch counts it as frameless, so a
            # stream of them still raises the camera-lost notice. It is not
            # tried again; the next cycle takes the buffer's next candidate.
            if exc.reason != "undecodable":     # that decode has logged it
                self._note_sampler_failure(self._candidate_decode_warnings(),
                                           exc)
            self._watch_judged_picture(
                run, False, now_grab,
                frame.size if exc.reason == "limit"
                else self._too_large_picture(time.monotonic()))
            return False
        except StaleContext:
            # Such a change, or a save, and the daemon knew first: it was
            # told that the context this frame was chosen in is over.
            retired = True
        except Exception:
            # No verdict: the status stops saying "watching" until a frame
            # goes through again. The caller reports the error itself. The
            # camera did deliver.
            self._watch_judged_picture(run, True, now_grab)
            self._note_backend_failed(run)
            raise
        self._watch_judged_picture(run, True, now_grab)
        if retired:
            self._discard_late_verdict("a candidate")
            return
        image_width, image_height = frame.size
        # Infer can return after stop was requested; drop stale results if
        # the run is no longer active before publishing or acting.
        if self.stop_event.is_set():
            self._logger.info(
                "Discarding a verdict that finished after the run was "
                "stopped (%.3fs of inference).", elapsed_time)
            return
        if not self._note_ai_started(run):
            self._logger.info(
                "Discarding a verdict of a detection run that has ended.")
            return
        self.last_elapsed_time = elapsed_time
        # This frame is alarming when detected area exceeds the threshold.
        alarming = percentage_area > self.img_sensitivity
        shown = self.boxes_to_draw(scores, boxes)
        drawn_boxes = [
            [box[0] / float(image_width),
             box[1] / float(image_height),
             box[2] / float(image_width),
             box[3] / float(image_height),
             score]
            for box, score in shown
        ]

        stale = gap = None
        threshold_met = False
        with self.lock:
            if not self._verdict_is_current(run, epoch):
                stale = "the verdict"
            elif decided_generation != self.settings_generation:
                # Inferred under detection settings a save has replaced
                # (threshold, Undetect Zone, camera): neither shown nor
                # counted. Decided by what this frame captured, not by a
                # flag, so the first frame taken after the save counts
                # whichever check retired the frame before it.
                stale = "the verdict (detection settings changed)"
            elif buf.epoch != buffer_epoch:
                # The camera changed while it was judged (this may be the
                # new camera's frame, measured as the old one's), or the
                # frame was taken while a save was still being applied.
                stale = "the verdict (camera or settings changed)"
            else:
                now = time.monotonic()
                gap = self._restart_warm_up_after_gap(now, elapsed_time, buf)
                if self.detect_started_at is None:
                    self.detect_started_at = now
                self.detect_frames += 1
                previous_ratio = self.last_ratio
                # Published in the section that checked the verdict: a
                # print start invalidates the frames under this lock too,
                # so an old picture never outlives it.
                # Publish detections as data only; annotation is done on
                # the notify edge.
                self.frames.publish_analysis(
                    frame, now, boxes=drawn_boxes,
                    severity=severity, alarming=alarming)
                self.ai_results.append({
                    'time': now,
                    'alarming': alarming,
                    'severity': severity,
                    'percentage_area': percentage_area,
                    'elapsed_time': elapsed_time,
                })
                if alarming:
                    self.last_alarm = JudgedPicture(
                        epoch, frame, scores, boxes, labels, severity,
                        percentage_area, shown, picture_to, linked)
                    self.alarm_run = max(self.alarm_run, 0) + 1
                    self.alarm_full = self.pace.full
                else:
                    self.alarm_run = min(self.alarm_run, 0) - 1
                    self.alarm_full = max(self.alarm_full, self.pace.full)
                    self.alarms_only = False
                self._prune_and_count()
                threshold_met, ratio = self._decide(now)
                warming_up = not self._armed(now)
                thin = (now - self.interrupted_at < self.count_time and
                        self.ai_results.seen < self._least_pictures(0))
                decided_action = self.action
                # The alert's facts, fixed here: what is drawn, told
                # and kept later says what THIS verdict saw, whatever
                # the window or the settings have become by then.
                failure_count = self.count
                window_frames = self.ai_results.seen
                count_time = self.count_time
                failure_ratio = self.failure_ratio
                # Three edges derived from the same threshold:
                #  - new_episode: first threshold crossing in this
                #    episode.
                #  - new_notify: no alert has been sent yet this
                #    episode.
                #  - new_act: this cycle requires a stronger printer
                #    action (re-checked under action_gate).
                new_episode = not self.criterion_met
                new_notify = not self.notify_met
                in_episode = (self.criterion_met or self.notify_met
                              or self.episode_action_level > 0)
                new_act = self._action_escalates(threshold_met,
                                                 decided_action)
        if stale is not None:
            self._discard_late_verdict(stale)
            return
        if gap is not None:
            self._logger.info(
                "No picture was judged for %.0f s; the warm-up starts again.",
                gap)
        # One line per checked frame: Debug Logging only. Both must hold:
        # the plugin's own switch gates the high-rate lines (this one and
        # the daemon's stderr), so OctoPrint's Logging page cannot turn them
        # on while the switch is off; that page still sets the level of
        # everything else (pinozcam/settings.py apply_log_level).
        if (getattr(self, "debug_logging", False)
                and self._logger.isEnabledFor(logging.DEBUG)):
            self._logger.debug(
                "scores=%s severity=%.4f area=%.4f thr=%.4f alarming=%s "
                "ratio=%s age=%.2fs elapsed=%.3fs%s",
                [f"{s:.3f}" for s in scores], severity, percentage_area,
                self.img_sensitivity, alarming,
                "n/a" if previous_ratio is None
                else f"{previous_ratio:.2f}",
                frame_age,
                elapsed_time,
                " WARMUP" if warming_up else "",
            )
        if not threshold_met:
            with self.lock:
                if not self._verdict_is_current(run, epoch):
                    return
                if ((warming_up or thin)
                        and self._failure_still_in_view(ratio,
                                                        failure_ratio)):
                    return
                if self.criterion_met or self.notify_met:
                    self._logger.info("criterion cleared (ratio %.2f)", ratio)
                self.criterion_met = False
                self.notify_met = False
                self.episode_action_level = 0
                # The episode is over, so its retry allowance goes with it:
                # a scene that settles and later fails again gets a fresh
                # one.
                self.notify_attempts = 0
                self.action_failures_told = frozenset()
                # Alerts still in flight now belong to an episode that is
                # over: their receipts must not re-arm the next one.
                self.episode_seq += 1
            self._warn_episode_over()
            return

        if not alarming and not in_episode:
            # Over the threshold on a normal picture: the last one of the
            # warm-up, or the one at which old normal pictures left the
            # window. The next picture that shows the failure decides, so it
            # is also the one that the user gets.
            return

        if not new_episode and not new_notify and not new_act:
            # Already reported this episode; only a failure notice that a
            # pending Yes/No held back may still be waiting to go.
            self._send_held_failure_notices(run, epoch)
            return

        self._log_repeating(
            "criterion", logging.WARNING,
            "Failure criterion met: ratio %.2f / threshold %.2f, %d of "
            "%d frames", ratio, failure_ratio, failure_count, window_frames,
        )

        # The action gate is where this verdict commits. Under it, and
        # under self.lock for the fields, it must still belong to the run
        # (detect_generation, stop_event), to the action generation the
        # run was launched with (run_generation: a stop or a print start
        # moves it under this gate) and to the print and measurement it
        # was counted in. A print start and reset_measurement() take this
        # gate too, so none of that can change while the printer is being
        # asked. A verdict that fails here is stale: no printer action, no
        # evidence, no alert. One that passes may act, and its evidence
        # and alert survive the stop of its own run -- the stop its own
        # Pause or Stop causes -- for as long as the print and the
        # measurement are the same (_alert_is_current).
        did = self.ACTION_NAMES.get(decided_action) if new_act else None
        acted = False
        action_failed = failure_kind = None
        job_moved = None
        # Set when this verdict touched the printer itself (latch below).
        own_action = own_quota = False
        own_attempts = 0
        own_episode = None
        with self.action_gate:
            with self.lock:
                # A camera change after this frame was counted (the count
                # moved past the one this thread last reset for, at this
                # frame's top): the measurement it belongs to is over (the
                # reset waits for this thread's next frame), so it may not
                # commit. One that lands after this check is a change
                # after the commit, and this verdict keeps its alert.
                camera_moved = (self.camera_changes
                                != self._camera_changes_reset)
                committed = (self._verdict_is_current(run, epoch)
                             and run.action == self.run_generation
                             and not camera_moved)
                act = (committed and new_act
                       and decided_action > self.episode_action_level)
                settings_moved = decided_generation != self.settings_generation
                print_file = self.print_file
            if not committed:
                if camera_moved:
                    self._logger.info(
                        "The camera changed while this frame was being "
                        "judged; not touching the printer or sending its "
                        "alert.")
                else:
                    self._logger.info(
                        "Run was stopped or replaced while this frame was "
                        "being judged; not touching the printer or sending "
                        "its alert.")
                return
            moved_to = (self._platform_job_moved(print_file)
                        if act and not settings_moved else None)
            over = False

            def is_job(file):
                """Asked directly before the command. The end of the print,
                or the start of the next one, counts in the core at once, and
                then waits for this gate."""
                with self.lock:
                    runs = self._verdict_is_current(run, epoch)
                return (runs and self.action_tracker.mark()[1] != "ended"
                        and not self.action_tracker.starts
                        and other_job(print_file, file) is None)
            if act and settings_moved:
                self._logger.info(
                    "Settings changed while this frame was being judged; "
                    "not acting on it. The next frame decides under the new "
                    "parameters.")
            elif act and moved_to is None:
                latch = False
                try:
                    self.perform_action(decided_action, is_job)
                except OtherJob as exc:
                    moved_to = other_job(print_file, exc.current)
                    over = moved_to is None
                except PrinterActionUnconfirmed as exc:
                    action_failed = (
                        "PiNozCam could not confirm that the printer "
                        "took the requested action: " + self.redact(str(exc)))
                    failure_kind = "unconfirmed"
                    # An uncertain request may already be underway;
                    # do not issue it repeatedly in this episode.
                    latch = True
                    self._logger.warning("Printer action unconfirmed: %s", exc)
                except PrinterActionError as exc:
                    action_failed = (
                        "PiNozCam could not perform the requested "
                        "printer action: " + self.redact(str(exc)))
                    failure_kind = "refused"
                    self._log_repeating(
                        ("action-refused", decided_action), logging.WARNING,
                        "Printer action refused: %s", exc)
                except Exception as exc:             # noqa: BLE001
                    action_failed = (
                        "PiNozCam could not perform the requested "
                        "printer action. Check the printer connection "
                        "and the host log.")
                    failure_kind = "error"
                    self._log_repeating(
                        ("action-error", decided_action, type(exc).__name__),
                        logging.ERROR,
                        "Requested printer action %s failed: %s",
                        decided_action, exc, exc_info=True)
                else:
                    latch = acted = True
                    self._warn_episode_over(
                        ("action-request", "action-refused", "action-error"))
                if latch:
                    # Still this print and measurement: both change only
                    # under this gate.
                    with self.lock:
                        self.episode_action_level = decided_action
                        if not new_notify and (not self.notify_met
                                               or self._episode_owes_alert()):
                            # A receipt that failed after this frame was
                            # decided re-armed the episode and dropped its
                            # alert, or the alert was given up. This action
                            # stops the frames, so no later one comes to
                            # send it: this verdict does.
                            new_notify = True
                        # Fixed now, while this is still the print the
                        # action was for: whether its alert is due under
                        # this print's limits, and how many sends of this
                        # episode already failed. Should the next print
                        # start before the alert is registered, it still
                        # goes out as this print's (_send_outlived_alert).
                        own_action = True
                        own_quota = (new_notify
                                     and self._alert_quota_open(now))
                        own_attempts = self.notify_attempts
                        # The episode the action landed in: its alerts
                        # are registered under it even after a reset of
                        # the measurement, and those still undelivered
                        # now resend themselves.
                        own_episode = self._episode()
                        self._adopt_episode_alerts(
                            own_episode, did if acted else None)
                        if acted:
                            self._supersede_failure_notices(decided_action)
            if over or moved_to is not None:
                # The platform has moved on to another job whose start
                # has not reached the core yet, or the end of this print
                # came meanwhile: the printer is no longer running the
                # print this frame was judged in, so it is not touched. The
                # failure is still that print's, and still news (the next
                # job may be printing onto it): its evidence and alert go
                # on below, saying why nothing was done. The next job's
                # start retires them from its state.
                job_moved = "PiNozCam did not %s the printer: %s." % (
                    {1: "pause", 2: "stop"}.get(decided_action, "act on"),
                    "this print ended or was paused at that moment" if over
                    else "it now reports another job (%s) than the one this "
                         "alert is about (%s)" % (
                             _tell_apart(moved_to, print_file),
                             _tell_apart(print_file, moved_to)))
                self._logger.warning(
                    "The printer no longer runs the print this frame was "
                    "judged in; not touching the printer. Its alert still "
                    "goes out.")
        if acted and not new_notify and did:
            # The episode was alerted before this action landed: no new
            # picture, one text. It has a receipt, so a pending Yes/No
            # holds it until the question ends (_deliver_held) and a
            # failed send goes again (_action_text_settled).
            action_text = (
                f"⚠️ {did}. The failure is now sustained over "
                f"{ratio * 100:.0f}% of the last "
                f"{int(count_time)}s, past the "
                f"{failure_ratio * 100:.0f}% action threshold.")
            with self.lock:
                tell = self._alert_is_current(run, epoch, own_action)
                if tell:
                    self._notice_seq += 1
                    action_text_id = self._notice_seq
                    self._action_texts()[action_text_id] = ActionText(
                        run.serial, action_text, 1, False,
                        notify.About(print_file, id=notify.MessageId()))
            if tell:
                self._send_action_text(action_text_id, action_text, 1)

        # The alert shows a failure. This picture can be a normal one when an
        # alert that did not go out, or a picture that could not be drawn, is
        # tried again. Then it is the newest picture with the failure, and the
        # figures and the permission to send it are that picture's, too.
        with self.lock:
            last = self.last_alarm
        if not alarming and last is not None and last.epoch == epoch:
            (_, frame, scores, boxes, labels, severity, percentage_area,
             shown, picture_to, linked) = last

        # Drawn and encoded HERE, on the notification edge, not per frame,
        # and with no lock held. No error in it may end this frame: our own
        # Pause or Stop may have been the last thing it saw, and then no
        # later frame sends the alert.
        annotated = self._annotated_picture(frame, scores, boxes, labels,
                                            severity, shown)
        encoded_result = None
        if annotated is not None:
            try:
                encoded_result = self.encode_image_to_base64(annotated)
            except Exception as exc:                      # noqa: BLE001
                # The chats would need the same JPEG.
                self._no_picture(exc)
                annotated = None
        measured = (
            f"Failure Area: {percentage_area:.2f}\n"
            f"Severity: {severity * 100:.2f}%\n"
            f"Sustained: {ratio * 100:.0f}% of the last "
            f"{int(count_time)}s ({failure_count} of "
            f"{window_frames} frames)\n"
        )

        def send_outlived():
            self._send_outlived_alert(
                run, annotated, measured, print_file,
                did if acted else None, action_failed, own_quota,
                own_attempts, picture_to, linked)
        # Push evidence once per episode even if retry/act edges repeat.
        # Drawing and encoding take long enough for the print to end and
        # the next one to start meanwhile: the check and the writes are one
        # locked section, so a late result never enters the new print.
        with self.lock:
            outlived = self._alert_outlived_print(run, own_action)
            if not outlived and not self._alert_is_current(run, epoch,
                                                           own_action):
                self._discard_late_verdict("the evidence and alert")
                return
            # Evidence is a picture. Without one the episode stays "new"
            # here, so its next frame tries again; notify_met below keeps
            # that frame from a second alert.
            if new_episode and not outlived and encoded_result is not None:
                # The trigger is the sustained ratio, not this picture's own
                # severity -- record the window state too.
                self._push_evidence({
                    'time': now,
                    'image': encoded_result,
                    'severity': severity,
                    'percentage_area': percentage_area,
                    'ratio': ratio,
                    'failure_count': failure_count,
                    'window_frames': window_frames,
                })
                # Set criterion_met only after evidence is prepared so
                # a transient exception does not suppress future retries.
                # Not into a measurement a reset started after our own
                # action committed: that one has no episode yet.
                if epoch == self.measurement_epoch:
                    self.criterion_met = True
        if outlived:
            send_outlived()
            return

        # The picture of this verdict, or the last one with the failure
        # (None: it could not be drawn).
        notify_image = annotated

        # Stale already? Then skip reading the printer status. As with the
        # picture, no error in that may end this frame.
        with self.lock:
            outlived = self._alert_outlived_print(run, own_action)
            if not outlived and not self._alert_is_current(run, epoch,
                                                           own_action):
                self._discard_late_verdict("the alert")
                return
        if outlived:
            send_outlived()
            return

        def only_the_print():
            return f"Printer: {self.printer_label()}" + (
                "" if print_file is None else f"\nFile: {print_file.name}")

        no_status, shown = False, None
        try:
            title, state, progress, nozzle_temp, bed_temp, file_metadata = \
                self.get_printer_status()
        except Exception:                                 # noqa: BLE001
            no_status = True
            self._log_repeating(
                "status", logging.ERROR,
                "Could not read the printer status; the alert goes without "
                "it.", exc_info=True)
            status_message = only_the_print()
        else:
            status_message = (
                f"Printer: {title}\nStatus: {state}\nProgress: {progress}\n"
                f"Nozzle Temp: {nozzle_temp}°C\nBed Temp: {bed_temp}°C"
            )
            if file_metadata:
                # The print that was judged, whatever the platform shows by
                # now.
                name = (print_file.name if print_file is not None
                        else file_metadata.get("name", "Unknown"))
                status_message += f"\nFile: {name}"
                # State and figures are those of the job in the same reading.
                shown = notify.job_of(file_metadata)
        moved = (job_moved is not None
                 or other_job(print_file, shown) is not None
                 or self._platform_job_moved(print_file) is not None)
        next_job = moved or shows_other_job(print_file, shown)
        if next_job:
            # State, progress and temperatures are those of the next job, or
            # can be.
            status_message = only_the_print()

        # Notifying is separate from act; only one alert per episode is
        # emitted and notify_met is set before dispatch.
        alert_id = None
        caption = None
        text_id, texts = None, ()
        failure_key = (decided_action, failure_kind) if action_failed else None

        def caption_with(carried):
            # Every reason this alert tells: why nothing was done, this
            # verdict's own failed action, and the notices it carries.
            failures = [notice.reason for notice in carried]
            if failure_key and failure_key not in [n.key for n in carried]:
                failures.insert(0, action_failed)
            if job_moved:
                failures.insert(0, job_moved)
            elif (next_job or no_status) and acted:
                failures.insert(0, did)     # no status line tells it
            lines = status_message + "".join(
                f"\n⚠️ {reason}" for reason in failures)
            return f"{lines}\n{measured}"
        with self.lock:
            # Registered only for the print and measurement still current;
            # once registered, the alert describes a real alarm of this
            # print and goes out even if the print ends now. Our own
            # action's alert outlives its print (_send_outlived_alert) and
            # a reset of its measurement (_alert_is_current).
            outlived = self._alert_outlived_print(run, own_action)
            if not outlived and not self._alert_is_current(run, epoch,
                                                           own_action):
                self._discard_late_verdict("the alert")
                return
            if not outlived:
                # False only for our own action's alert after a reset of
                # this print's measurement: it still counts toward the
                # print's quota and interval, but the new measurement's
                # episode, edges and failure notices are not its own.
                same = epoch == self.measurement_epoch
                episode = own_episode if own_action else self._episode()
                attempt = (own_attempts if own_action
                           else self.notify_attempts) + 1
                suppressed = (new_notify
                              and self.notify_interval > 0
                              and self.last_notify_at is not None
                              and now - self.last_notify_at
                              < self.notify_interval)
                if suppressed:
                    self._logger.info(
                        "Alert suppressed: %.0fs since the last one, "
                        "minimum is %ds. The printer action, if any, "
                        "still ran.",
                        now - self.last_notify_at, self.notify_interval)
                # The quota, in the same section that registers the alert,
                # so a receipt cannot land between the count and the hold.
                hold_before = self._quota_held
                over_quota = new_notify and self._over_quota(not suppressed)
                held = over_quota and self._quota_held is not hold_before
                will_send = new_notify and not suppressed and not over_quota
                if will_send:
                    self.alert_seq += 1
                    alert_id = self.alert_seq
                    # Keyed by the PRINT, not the detection run: our own
                    # Pause retires the run while this alert is still
                    # being sent, and its receipt must still count against
                    # this print's quota, or a resume lets maxNotification
                    # through again. And by the episode, which only its
                    # receipt may re-arm.
                    self.alerts_inflight[alert_id] = (self.print_serial,
                                                      episode)
                    self._alert_owed = None     # this one tells it
                if new_notify and same:
                    # Only this verdict's own edge: a frame that came here
                    # to escalate the action must not undo a re-arm or a
                    # quota release that landed while it was being judged.
                    self.notify_met = True
                if (same and failure_key
                        and self._failure_notice(failure_key) is None):
                    # A failed action is told once per episode for each
                    # action and kind of failure, outside the alert quota:
                    # the printer is asked again on every frame, the chats
                    # are not. The notice keeps this first reason until it
                    # is delivered.
                    self.action_failures_told = self.action_failures_told | {
                        FailureNotice(failure_key, action_failed, "pending",
                                      None, 0)}
                # Every notice still waiting goes now: in this alert's
                # caption when there is one -- a re-armed alert carries the
                # reason its undelivered predecessor had -- otherwise as a
                # text of its own. After a reset they are the new
                # measurement's, and this alert tells only its own reason.
                carried = ()
                if same and will_send:
                    _, carried = self._take_failure_notices(alert_id)
                elif same:
                    text_id, texts = self._take_failure_notices()
                caption = caption_with(carried)
                about = notify.About(
                    print_file, act and moved and not own_action,
                    picture_to, linked=linked)
                if will_send or held:
                    # An alert that no chat got goes again with a later
                    # frame: still the same alert to the webhook, unless this
                    # verdict touched the printer or has another reason why
                    # nothing was done.
                    of, told, _ = self._episode_alert
                    tells = {notice.key for notice in carried}
                    if job_moved:
                        tells.add("job moved")
                    if (own_action or of != (run.serial, episode)
                            or not tells <= told):
                        self._episode_alert = (
                            (run.serial, episode), frozenset(tells),
                            notify.MessageId())
                    about = about._replace(id=self._episode_alert[2])
                kept = AlertResend(run.serial, caption, notify_image,
                                   attempt, own_action, about)
                if will_send:
                    # Kept for its receipt: an alert of our own action
                    # resends itself (_own_alert_settled), and any other
                    # can still be adopted by an action that lands later
                    # in its episode (_adopt_episode_alerts).
                    self._alert_resends()[alert_id] = kept
                elif held:
                    # Held only for alerts in flight: kept, so that once
                    # our own action has landed in its episode it goes
                    # the moment the quota has room (_release_quota_hold).
                    self._quota_held = QuotaHold(self.print_serial, episode,
                                                 kept)
        if outlived:
            send_outlived()
            return

        if texts:
            self._send_failure_text(text_id, texts)
        if will_send:
            self._dispatch_alert(alert_id, caption, notify_image, attempt)

    def _send_outlived_alert(self, run, image, measured, print_file, did,
                             failure, quota_open, attempts, picture_to="",
                             linked=False):
        """Send the alert of our own printer action after the next print
        started. Never under a lock.

        PiNozCam paused or stopped print A (or asked and could not
        confirm), and print B started before the alert was registered. The
        alert explains what happened to A, so it still goes out, built
        from the facts fixed when the verdict committed: A's file, the
        action and its failure, the measurement, and whether A's limits
        let it through (`quota_open`). The live printer status describes B
        and is left out. Nothing of B is touched -- evidence, episode,
        failure notices, quota -- and its retries are its own
        (_own_alert_settled).
        """
        if not quota_open:
            self._logger.info(
                "The alert of PiNozCam's own printer action on the previous "
                "print was not due (already sent this episode, or held back "
                "by that print's notification limits); not sending it.")
            return
        lines = [f"Printer: {self.printer_label()}",
                 "File: " + (print_file.name if print_file is not None
                             else "Unknown"),
                 "A new print has started since; this alert is about the "
                 "print above."]
        lines += [f"⚠️ {line}" for line in (did, failure) if line]
        caption = "\n".join(lines) + "\n" + measured
        with self.lock:
            self.alert_seq += 1
            alert_id = self.alert_seq
            self._alert_resends()[alert_id] = AlertResend(
                run.serial, caption, image, attempts + 1,
                about=notify.About(print_file, picture_to=picture_to,
                                   id=notify.MessageId(), linked=linked))
        self._logger.info(
            "Sending the alert of PiNozCam's own printer action on the "
            "previous print; the print running now is not affected.")
        self._dispatch_alert(alert_id, caption, image, attempts + 1)

    def _dispatch_alert(self, alert_id, caption, image, attempt=None):
        """Queue one picture alert. Never under a lock.

        Settled by its receipt, or here when nothing was queued and no
        receipt will come. `attempt` is the send of an alert that resends
        itself (_own_alert_settled), None for any other.
        """
        with self.lock:
            kept = self._alert_resends().get(alert_id)
            earlier = kept is not None and kept.serial != self.print_serial
            about = kept.about if kept is not None else None
            if kept is not None and kept.own:
                # An action that landed since has adopted it.
                about = about._replace(refused=False)
        held = []
        settled = self._receipt(
            held, caption, image, lambda any_sent, **how:
                self._alert_settled(any_sent, alert_id, attempt=attempt,
                                    **how))
        try:
            attempted, delivered = self.notify_all(
                caption, image=image, buttons=True,
                respect_confirm=True, wait=False,
                on_settled=settled, on_held=held.append,
                event="failure", earlier=earlier, about=about)
        except Exception as exc:                           # noqa: BLE001
            self._logger.error(
                "Alert dispatch failed before it could be queued: %s",
                self.redact(str(exc)))
            self._alert_settled(False, alert_id, attempt=attempt)
            return
        if attempted and not delivered:
            # Nothing was even accepted, so no receipt will ever come
            # for this id. Settle it here rather than leaking it into
            # alerts_inflight, where it would inflate the quota
            # projection for the rest of the print.
            settled(False)
        elif not attempted:
            # Every medium was filtered out (none configured, muted, or
            # a confirmation pending). Same reasoning: no receipt.
            muted = self.alerts_muted
            self._alert_settled(True, alert_id, silent=True,
                                held=not muted and self._held_by_confirm(),
                                attempt=attempt, muted=muted)

    def _receipt(self, held, caption, image, report):
        """notify_all's on_settled for one message of the current episode.
        Never under a lock.

        `held` names the chats a pending Yes/No keeps it from, and
        `report(any_sent, silent, held)` is the message's own receipt. If
        no other chat got the message, it is held back and not failed: a
        dead chat must not use up its sends while the only working one
        waits for an answer. If another chat got it, the held ones get a
        copy when the question ends.
        """
        with self.lock:
            about = (self.print_serial, self._episode())

        def settled(any_sent):
            waits = bool(held) and not any_sent
            report(any_sent or waits, silent=waits, held=waits)
            if held and any_sent:
                self._keep_late_copies([LateCopy(name, about, caption, image)
                                        for name in held])
        return settled

    def _keep_late_copies(self, copies):
        """Keep `copies` until the question ends (_deliver_held). Those of
        an episode that is over are dropped. Never under self.lock."""
        with self.lock:
            now = (self.print_serial, self._episode())
            self._late_copies = [copy for copy in [*self._late_copies, *copies]
                                 if copy.about == now]
            self._confirm_held = True
        self._arm_held_retry()

    def _send_late_copy(self, copy):
        """Send one LateCopy to its chat. Never under a lock.

        It belongs to a message that has already counted, so it spends no
        quota. The chat's worker does its usual tries; there is no other
        retry, because another chat has the message.
        """
        held = []
        self.notify_all(copy.caption, image=copy.image, buttons=True,
                        respect_confirm=True, only=(copy.name,), wait=False,
                        on_held=held.append)
        if held:
            self._keep_late_copies([copy])

    def _alert_settled(self, any_sent, alert_id, silent=False, held=False,
                       attempt=None, muted=False):
        """The receipt for one alert: every medium has sent or given up.

        Runs on whichever notification worker finished last -- or inline,
        when nothing was queued -- so every field it touches is under
        self.lock, the same lock the decision above used.

        Identity is the print: a receipt from an earlier print cannot
        affect a later one, while a receipt that lands after a pause or a
        stop of this same print -- or after a reset of its measurement --
        still counts toward the print's quota and interval. Only a receipt
        of the current episode re-arms it or spends its retries; a failed
        one of another episode may release an episode it held at the
        quota (_release_quota_hold).

        `silent` covers "there was nothing to send", which settles the id
        without claiming anything reached anyone. `held` (with `silent`)
        says a pending Yes/No was all that kept it from a chat: the
        failure notices it carried then wait for a later frame
        (_send_held_failure_notices) or the end of the question
        (_deliver_held) instead of counting as told. `muted` (with `silent`)
        says Mute kept it back: alert and notices wait for Unmute
        (_alert_again).

        A failed printer action told in the caption follows the alert: told
        when it lands, waiting for the next alert's caption when the episode
        is re-armed, and sent once as text only when the alert gives up.

        An alert of our own printer action is not re-armed: it resends
        itself (_own_alert_settled, which `attempt` is for).
        """
        if any_sent and not silent:
            self._note_delivered()
        if self._own_alert_settled(any_sent, alert_id, silent, attempt,
                                   held, muted):
            return
        text_id, texts, release = self._settle_alert(
            any_sent, alert_id, silent, held, muted)
        self._send_released(release)
        self._tell_owed_later()
        if held and silent:
            self._arm_held_retry()
        if texts:
            self._send_failure_text(text_id, texts)

    def _settle_alert(self, any_sent, alert_id, silent, held, muted):
        """_alert_settled's part under self.lock; call it without. Returns
        (text_id, texts, release): a failure text to send and a held alert
        to dispatch (_release_quota_hold), both once the lock is
        released."""
        text_id, texts, release = None, (), None
        with self.lock:
            entry = self.alerts_inflight.pop(alert_id, None)
            if entry is None:
                self._logger.info(
                    "Ignoring a receipt for alert %s: already settled.",
                    alert_id)
                return text_id, texts, release
            serial, episode = entry
            if serial != self.print_serial:
                self._logger.info(
                    "Ignoring a receipt for alert %s from an earlier print "
                    "(%s, now %s).", alert_id, serial, self.print_serial)
                return text_id, texts, release
            current = episode == self._episode()
            if silent:
                # Every medium was filtered out; a text would be too. Only
                # without a chat that is final.
                self._move_failure_notices(
                    "alert", alert_id,
                    "pending" if held else "muted" if muted else "told")
                if held:
                    self._confirm_held = True
                if muted and current:
                    self._alert_owed = OwedAlert(serial, episode, None, True)
                release = self._release_quota_hold()
                return text_id, texts, release
            if any_sent:
                self._move_failure_notices("alert", alert_id, "told")
                if current:
                    self.notify_attempts = 0
                self.notifications_sent += 1
                # The interval runs from the moment delivery SETTLED, which
                # is the earliest moment "an alert reached someone" is true.
                self.last_notify_at = time.monotonic()
                self._over_quota(False)     # latch the limit if reached
                return text_id, texts, release
            # Nothing reached anyone: the alert no longer fills the quota.
            release = self._release_quota_hold()
            if not current:
                # Its episode or measurement is over; the current one
                # neither retries it nor spends a retry on it.
                self._logger.warning(
                    "Alert %s was queued but no channel delivered it; its "
                    "episode is over, so it is not retried.", alert_id)
                return text_id, texts, release
            self.notify_attempts += 1
            if self.notify_attempts < NOTIFY_ATTEMPTS:
                # Re-arm the episode: the next frame that still meets the
                # criterion sends a fresh alert (with the then-current
                # picture, which is better than re-posting this one).
                self.notify_met = False
                self._move_failure_notices("alert", alert_id, "pending")
                self._logger.warning(
                    "Alert was queued but no channel delivered it (attempt "
                    "%d of %d); the episode is re-armed and the next "
                    "alarming frame will retry.",
                    self.notify_attempts, NOTIFY_ATTEMPTS)
                return text_id, texts, release
            self._logger.error(
                "Alert was queued but no channel delivered it after %d "
                "attempts. While the failure goes on, one more is tried in "
                "%.0f s. The printer action, if any, has already been "
                "performed.", self.notify_attempts, notify.TELL_AGAIN_AFTER)
            self._alert_owed = OwedAlert(serial, episode, None, False)
            # No picture until then, but a failed printer action the alert
            # carried is still news: one text-only notice, which may get
            # through where the picture did not.
            self._move_failure_notices("alert", alert_id, "pending")
            text_id, texts = self._take_failure_notices()
            return text_id, texts, release

    def _episode_owes_alert(self):
        """Under self.lock: True when no chat has the alert of the episode
        that goes on, and none is on its way."""
        owed = self._alert_owed
        return (owed is not None
                and (owed.serial, owed.episode) == (self.print_serial,
                                                    self._episode()))

    def _tell_owed_later(self):
        """After a receipt: if no chat has the alert, _alert_again comes
        after a pause, or at Unmute. Never under self.lock."""
        owed = self._alert_owed
        if owed is not None:
            self._tell_later(self._alert_again, muted=owed.muted)

    def _alert_again(self):
        """What was given up, or kept back by Mute, is told if it is still
        true. Called after a pause or at Unmute (NotifyMixin._tell_later),
        never under a lock.

        The episode is armed again: its next alarming frame sends a fresh
        picture, within the quota and the interval, and it carries the
        failure notices that no chat has. If that fails too, the next pause
        begins, so a dead network gets one alert per pause. An episode that
        is over stays silent. Notices without a picture go as one text.

        After our own Pause or Stop no frame comes: the kept picture goes,
        until the next print starts. Kept back by Mute, it goes only while
        the print is still there, paused for example.
        """
        state = self._printer_state()
        over = state not in (*PrinterState.ACTIVE, PrinterState.UNKNOWN)
        pausing = state in (PrinterState.PAUSING, PrinterState.PAUSED)
        text_id, texts, release = None, (), None
        with self.lock:
            owed, self._alert_owed = self._alert_owed, None
            if owed is not None and (owed.serial != self.print_serial
                                     or owed.muted and over):
                owed = None
            if (owed is not None and owed.alert is not None
                    and (pausing or self.stop_event.is_set())):
                if self._alert_quota_open(time.monotonic()):
                    self.alert_seq += 1
                    release = self.alert_seq, owed.alert
                    self.alerts_inflight[self.alert_seq] = (owed.serial,
                                                            owed.episode)
                    self._alert_resends()[self.alert_seq] = owed.alert
                    # Its caption tells them.
                    self._move_failure_notices("muted", None, "told")
            else:
                if owed is not None and owed.episode == self._episode():
                    self.notify_met = False
                    if not owed.muted:
                        self.notify_attempts = NOTIFY_ATTEMPTS - 1
                if not over:
                    self._move_failure_notices("lost", None, "pending")
                    self._move_failure_notices("muted", None, "pending")
                    if self.notify_met:
                        text_id, texts = self._take_failure_notices()
        self._send_released(release)
        if texts:
            self._send_failure_text(text_id, texts)

    def _held_by_confirm(self):
        """True when a message notify_all(respect_confirm=True) just sent
        to no medium was held back only by a pending Yes/No.

        That is, a configured, unmuted medium exists: notify_all skips
        such a medium for nothing else. Read after the call, so a
        question answered in between still reads as held -- the notice
        then goes on the next frame instead of being lost.
        """
        media = getattr(self, "_media", None)
        stopping = getattr(self, "shutting_down", None)
        if media is None or (stopping is not None and stopping.is_set()):
            return False
        return any(configured and not muted
                   for _name, configured, muted, _send in media())

    def _send_held_failure_notices(self, run, epoch):
        """On a frame that reports nothing new: send the failure notices a
        pending Yes/No held back (_failure_text_settled), as one text.

        Bounded: at most one try per frame, a held try spends none of a
        notice's NOTIFY_ATTEMPTS, and the notices go with the episode. A
        re-armed episode is left alone: its next picture carries them.
        """
        with self.lock:
            if not self._verdict_is_current(run, epoch) or not self.notify_met:
                return
            text_id, texts = self._take_failure_notices()
        if texts:
            self._send_failure_text(text_id, texts)

    def _episode(self):
        """The current episode's identity. Under self.lock."""
        return (self.measurement_epoch, self.episode_seq)

    def _alerts_in_flight(self):
        """Alerts of the current print not yet settled. Under self.lock."""
        return sum(1 for serial, _ in self.alerts_inflight.values()
                   if serial == self.print_serial)

    def _over_quota(self, hold):
        """Under self.lock: True when one more alert would exceed
        maxNotification for this print.

        Delivered alerts spend the quota for good: reaching the limit with
        them latches notification_reach_to_max until the print ends or the
        settings are saved. Alerts still in flight only fill it while they
        are in flight, so they latch nothing; with `hold`, the current
        episode is marked as held for them, and re-armed if one of them
        fails (_release_quota_hold).
        """
        limit = self.max_notification
        if self.notification_reach_to_max:
            return True
        if limit == 0:
            return False
        if self.notifications_sent >= limit:
            self.notification_reach_to_max = True
            self._logger.info(
                "Notification limit reached (%d of %d); staying quiet "
                "until the print ends.", self.notifications_sent, limit)
            return True
        in_flight = self._alerts_in_flight()
        if self.notifications_sent + in_flight < limit:
            return False
        if hold:
            self._quota_held = QuotaHold(self.print_serial, self._episode(),
                                         None)
            self._logger.info(
                "Alert held: %d delivered and %d still being sent fill the "
                "limit of %d; it goes if one of those is not delivered.",
                self.notifications_sent, in_flight, limit)
        return True

    def _release_quota_hold(self, serial=None):
        """Under self.lock, after an alert of print `serial` (default: the
        current one) settled without a delivery, so that it no longer
        fills the quota. Returns (alert_id, AlertResend) of a held alert to
        dispatch once the lock is released (_send_released), or None.

        An episode held only for alerts in flight goes again if the quota
        now has room: re-armed, so its next alarming frame sends -- unless
        our own action has landed in it (_adopt_episode_alerts). Then no
        frame may come, and the alert it held goes at once, resending
        itself as any alert of our own action does; a reset of the
        measurement since does not stop it.

        If the next print has started meanwhile, such an alert still goes
        as the old print's, counted nowhere (_own_alert_settled): an alert
        of that print in flight at the hold has failed, which frees the one
        slot of the old print's quota it was held for.
        """
        hold = self._quota_held
        if serial is None:
            serial = self.print_serial
        if hold is None or hold.serial != serial:
            return None
        own = hold.alert is not None and hold.alert.own
        current_print = hold.serial == self.print_serial
        if current_print:
            if not own and hold.episode != self._episode():
                return None
            if self._over_quota(False):
                return None
        elif not own:
            return None
        self._quota_held = None
        if not own:
            self.notify_met = False
            self._logger.info(
                "An alert in flight was not delivered; the alert it held "
                "back goes with the next alarming frame.")
            return None
        self.alert_seq += 1
        alert_id = self.alert_seq
        if current_print:
            self.alerts_inflight[alert_id] = (hold.serial, hold.episode)
        self._alert_resends()[alert_id] = hold.alert
        self._logger.info(
            "An alert in flight was not delivered; sending the alert of "
            "PiNozCam's own printer action that it held back.")
        return alert_id, hold.alert

    def _send_released(self, release):
        """Dispatch what _release_quota_hold released. Never under a
        lock."""
        if release is not None:
            alert_id, own = release
            self._dispatch_alert(alert_id, own.caption, own.image,
                                 own.attempts)

    def _adopt_episode_alerts(self, episode, landed=None):
        """Under self.lock, when our own printer action has landed in
        `episode` of the current print: from now on every alert of that
        episode not yet delivered -- in flight, held for the quota, or
        held back by a pending Yes/No -- resends itself without a frame
        (_own_alert_settled), the same picture, within the episode's
        NOTIFY_ATTEMPTS sends. One a question held goes when the question
        ends (_deliver_held), carrying its failure notices again.

        Such an alert was decided before the action, when frames still
        came to retry it; the action stops them. One a question held back
        was never offered to a chat, and its caption may tell an earlier
        refusal of this very action: `landed` (the action's name, when the
        printer took it) is added to it, so the user is not shown only
        "could not pause" for a print that is paused. An alert already on
        its way resends unchanged; the action's own text tells the rest.
        """
        mine = (self.print_serial, episode)
        resends = self._alert_resends()
        for alert_id, kept in list(resends.items()):
            if not kept.own and self.alerts_inflight.get(alert_id) == mine:
                resends[alert_id] = kept._replace(own=True)
        waiting = self._held_for_adoption()
        for alert_id, entry in list(waiting.items()):
            kept = resends.get(alert_id)
            if (entry.serial, entry.episode) != mine or kept is None:
                continue
            del waiting[alert_id]
            caption = kept.caption
            if landed:
                caption = (caption.rstrip("\n")
                           + f"\n⚠️ Since then: {landed}.")
            resends[alert_id] = kept._replace(own=True, caption=caption)
            # In flight again, against the print's quota, until it settles.
            self.alerts_inflight[alert_id] = mine
            # The notices it carried went back to pending at the hold.
            again = frozenset(n for n in self.action_failures_told
                              if n.state == "pending"
                              and n.key in entry.carried)
            self.action_failures_told = (
                (self.action_failures_told - again)
                | {n._replace(state="alert", carrier=alert_id)
                   for n in again})
            self._question_held().add(alert_id)
            self._confirm_held = True
        hold = self._quota_held
        if (hold is not None and hold.alert is not None
                and (hold.serial, hold.episode) == mine):
            self._quota_held = hold._replace(
                alert=hold.alert._replace(own=True))

    def _held_for_adoption(self):
        """Alert id -> HeldAlert of the ordinary alerts a pending Yes/No
        held back. **Caller holds self.lock.** Made on first use."""
        held = self.__dict__.get("_held_for_adoption_map")
        if held is None:
            held = self.__dict__.setdefault("_held_for_adoption_map", {})
        return held

    def _supersede_failure_notices(self, action):
        """Under self.lock, when our own `action` has landed: a failure
        notice of it, or of a milder action, not yet on its way is not
        sent any more -- the printer has since taken the action, which the
        chats hear of (the action's alert or text). Kept as "superseded",
        so the episode does not make it again."""
        gone = frozenset(n for n in self.action_failures_told
                         if n.state in ("pending", "lost", "muted")
                         and n.key[0] <= action)
        if gone:
            self.action_failures_told = (
                (self.action_failures_told - gone)
                | {n._replace(state="superseded", carrier=None)
                   for n in gone})

    def _question_held(self):
        """Ids of our own alerts a pending Yes/No held back, waiting for
        _deliver_held. **Caller holds self.lock.** Made on first use."""
        held = self.__dict__.get("_question_held_ids")
        if held is None:
            held = self.__dict__.setdefault("_question_held_ids", set())
        return held

    def _confirm_resolved(self):
        """A chat Yes/No was answered, withdrawn or retired (ConfirmMixin).
        Never under self.lock: what it held back goes now."""
        self._deliver_held()

    def _deliver_held(self):
        """Send what a pending Yes/No held back, without waiting for a
        frame. Never under a lock.

        After our own Pause or Stop no frame comes to send it
        (_send_held_failure_notices): our own alerts held back are sent
        again, the same picture and caption, and the failure notices still
        pending go as one text -- unless the episode was re-armed, whose
        next picture carries them. Runs when a question ends
        (_confirm_resolved) or has expired (_arm_held_retry). If another
        question still holds them, they wait for that one: never a loop
        while a question is open.

        The text of our own action held back goes too, if its print is
        still the current one. An ordinary alert held back reached no
        chat, so it re-arms its episode while that is the current one: the
        next alarming frame sends a fresh picture, and an episode that is
        over stays quiet. Once detection has stopped no frame comes, and
        the picture that was held goes instead. A chat that missed a
        message another chat got is sent its copy (_receipt).
        """
        stopping = getattr(self, "shutting_down", None)
        if stopping is not None and stopping.is_set():
            return
        with self.lock:
            if not self._confirm_held:
                return
            if self.stop_event.is_set():
                self._adopt_episode_alerts(self._episode())
            self._confirm_held = False
            held = self._question_held()
            resends = self._alert_resends()
            again = [(alert_id, resends[alert_id])
                     for alert_id in sorted(held) if alert_id in resends]
            held.clear()
            waiting = self._held_for_adoption()
            current = (self.print_serial, self._episode())
            for alert_id, entry in waiting.items():
                kept = resends.get(alert_id)
                if kept is not None and not kept.own:
                    del resends[alert_id]
                if (entry.serial, entry.episode) == current:
                    self.notify_met = False
            waiting.clear()
            copies, self._late_copies = self._late_copies, []
            text_id, texts = (self._take_failure_notices()
                              if self.notify_met else (None, ()))
            lines = []
            action_texts = self._action_texts()
            for line_id, line in sorted(action_texts.items()):
                if not line.held:
                    continue
                if line.serial != self.print_serial:
                    del action_texts[line_id]
                    continue
                action_texts[line_id] = line._replace(held=False)
                lines.append((line_id, line))
        for alert_id, own in again:
            self._dispatch_alert(alert_id, own.caption, own.image,
                                 own.attempts)
        if texts:
            self._send_failure_text(text_id, texts)
        for line_id, line in lines:
            self._send_action_text(line_id, line.text, line.attempts)
        for copy in copies:
            if copy.about == current:
                self._send_late_copy(copy)

    def _arm_held_retry(self):
        """After a pending Yes/No held something back: try once more when
        every question open now has expired (ConfirmMixin._confirm_wait),
        in case nobody answers it. Never under self.lock.

        One timer, replaced by each hold. With no question open any more
        -- it ended between the send and the hold, so _confirm_resolved
        found nothing yet -- it tries after HELD_RETRY_BLIND, at most
        NOTIFY_ATTEMPTS times in a row, so a hold that no question explains
        cannot loop. The count starts over with a hold while a question is
        open, and with any message that reaches a chat (_note_delivered).
        """
        wait = getattr(self, "_confirm_wait", None)
        wait = wait() if wait is not None else 0.0
        lock = self.__dict__.setdefault("_held_retry_lock", threading.Lock())
        with lock:
            if wait > 0:
                self._held_blind_retries = 0
                delay = wait + HELD_RETRY_GRACE
            else:
                blind = self.__dict__.get("_held_blind_retries", 0) + 1
                self._held_blind_retries = blind
                if blind > NOTIFY_ATTEMPTS:
                    return
                delay = HELD_RETRY_BLIND
            old = self.__dict__.get("_held_retry_timer")
            if old is not None:
                old.cancel()
            timer = threading.Timer(delay, self._deliver_held)
            timer.daemon = True
            self._held_retry_timer = timer
            timer.start()

    def _note_delivered(self):
        """A message reached a chat: the blind holds counted so far
        (_arm_held_retry) are no longer in a row. Never under self.lock."""
        lock = self.__dict__.setdefault("_held_retry_lock", threading.Lock())
        with lock:
            self._held_blind_retries = 0

    def _own_alert_settled(self, any_sent, alert_id, silent, attempt,
                           held=False, muted=False):
        """The receipt for an alert of our own printer action (AlertResend).
        Returns False, changing nothing, for any other alert. Never under a
        lock.

        Its own Pause or Stop ends the frames -- and an unconfirmed Pause
        may have landed -- so no alarming frame comes to retry it. Until
        NOTIFY_ATTEMPTS picture sends of its episode have failed, the
        receipt sends the same picture and caption again at once; each
        send already spent the medium worker's own spaced retries. When
        the last one fails, a failed printer action it carried goes once
        as text, as for any alert that gives up, and the picture goes again
        after a pause (_alert_again).

        It stays the alert of the print it was decided in. Once a print
        start has retired its id from alerts_inflight, it is still resent,
        but neither that nor its outcome touches the state or quota of
        what is running now. After
        a measurement reset of the same print its delivery still counts
        toward the print's quota and interval, but, as for any alert
        (_alert_settled), only a receipt of the current episode touches
        that episode's retries and failure notices.
        `attempt` names the send a report is for, so a second report of
        an earlier send (inline and from its receipt) changes nothing.
        `held` is as for _alert_settled, except that the alert itself is
        kept, still in flight, and goes again when the question ends or
        expires (_deliver_held) -- holding spends none of its sends.
        `muted` is as for _alert_settled.

        An alert kept only for adoption (AlertResend.own False) is left to
        _alert_settled, unless it is of a print that has been replaced
        since and did not reach anyone: then it may release our own alert
        of that print it held at the quota (_release_quota_hold). Held back
        by a pending Yes/No, it stays adoptable until the question ends
        (_held_for_adoption, _deliver_held).
        """
        text_id, texts = None, ()
        resend = release = None
        hold_armed = False
        with self.lock:
            resends = self._alert_resends()
            own = resends.get(alert_id)
            if own is None:
                return False
            if not own.own:
                inflight = self.alerts_inflight.get(alert_id)
                if (silent and held and inflight is not None
                        and own.serial == inflight[0] == self.print_serial):
                    # _alert_settled leaves its notices pending; should our
                    # own action land in its episode before the question
                    # ends, it is adopted and sent after it.
                    self._held_for_adoption()[alert_id] = HeldAlert(
                        inflight[0], inflight[1], frozenset(
                            n.key for n in self.action_failures_told
                            if n.state == "alert"
                            and n.carrier == alert_id))
                    return False
                del resends[alert_id]
                if own.serial == self.print_serial or (any_sent
                                                       and not silent):
                    return False
                release = self._release_quota_hold(own.serial)
                if release is None:
                    return False
            elif attempt != own.attempts:
                self._logger.info(
                    "Ignoring a repeated receipt for alert %s.", alert_id)
                return True
            else:
                resend, release, hold_armed, text_id, texts = (
                    self._settle_own_locked(own, alert_id, any_sent, silent,
                                            held, muted))
        if resend is not None:
            self._dispatch_alert(alert_id, resend.caption, resend.image,
                                 resend.attempts)
        self._send_released(release)
        if hold_armed:
            self._arm_held_retry()
        self._tell_owed_later()
        if texts:
            self._send_failure_text(text_id, texts)
        return True

    def _settle_own_locked(self, own, alert_id, any_sent, silent, held,
                           muted):
        """_own_alert_settled's part for an alert that resends itself.
        **Caller holds self.lock.** Returns (resend, release, hold_armed,
        text_id, texts) for the caller to act on once it is released."""
        resends = self._alert_resends()
        resend = release = None
        hold_armed = False
        text_id, texts = None, ()
        del resends[alert_id]
        inflight = self.alerts_inflight.pop(alert_id, None)
        if silent and held:
            # A pending Yes/No only: not delivered, not failed. It
            # waits, still in flight, for the question to end.
            resends[alert_id] = own
            if inflight is not None:
                self.alerts_inflight[alert_id] = inflight
            self._question_held().add(alert_id)
            self._confirm_held = hold_armed = True
            self._logger.info(
                "Alert %s waits for a pending Yes/No question to end.",
                alert_id)
        elif (not (silent or any_sent)
                and own.attempts < NOTIFY_ATTEMPTS):
            resend = resends[alert_id] = own._replace(
                attempts=own.attempts + 1)
            if inflight is not None:
                # Still in flight against its print's quota.
                self.alerts_inflight[alert_id] = inflight
            self._logger.warning(
                "Alert was queued but no channel delivered it (attempt "
                "%d of %d). PiNozCam acted on the printer, so no later "
                "frame may come to retry it; sending it again.",
                own.attempts, NOTIFY_ATTEMPTS)
        elif (inflight is None or own.serial != self.print_serial
              or inflight[0] != self.print_serial):
            # Retired by a print start: the print running now does
            # not hear of it. Not delivered, it frees a slot of its
            # own print's quota for our alert it held there.
            self._logger.info(
                "Alert %s of a print that has been replaced since %s.",
                alert_id,
                "was delivered" if any_sent and not silent
                else "had nowhere to go" if silent
                else "was not delivered after %d attempts"
                % own.attempts)
            if silent or not any_sent:
                release = self._release_quota_hold(own.serial)
        elif silent:
            # Muted, it waits for Unmute. Only without a chat that is final.
            self._move_failure_notices("alert", alert_id,
                                       "muted" if muted else "told")
            if muted:
                self._alert_owed = OwedAlert(inflight[0], inflight[1], own,
                                             True)
            release = self._release_quota_hold()
        elif any_sent:
            self._move_failure_notices("alert", alert_id, "told")
            if inflight[1] == self._episode():
                self.notify_attempts = 0
            self.notifications_sent += 1
            self.last_notify_at = time.monotonic()
            self._over_quota(False)     # latch the limit if reached
        else:
            again = own.attempts < NOTIFY_ATTEMPTS + notify.TELL_AGAIN_ROUNDS
            if again:
                self._alert_owed = OwedAlert(
                    inflight[0], inflight[1],
                    own._replace(attempts=own.attempts + 1), False)
            self._logger.error(
                "Alert was queued but no channel delivered it after %d "
                "attempts; %s. The printer action, if any, has already been "
                "performed.", own.attempts,
                "trying again in %.0f s" % notify.TELL_AGAIN_AFTER if again
                else "giving up on it")
            # Nothing reached anyone: it no longer fills the quota.
            release = self._release_quota_hold()
            if inflight[1] == self._episode():
                # A reset since has ended its episode and notices; the
                # current episode's own are not taken from it.
                self._move_failure_notices("alert", alert_id, "pending")
                text_id, texts = self._take_failure_notices()
        return resend, release, hold_armed, text_id, texts

    def _failure_notice(self, key):
        """This episode's notice of failure `key`, or None. Under self.lock."""
        for notice in self.action_failures_told:
            if notice.key == key:
                return notice
        return None

    def _move_failure_notices(self, state, carrier, to):
        """Under self.lock: move the notices in `state` with `carrier` to
        state `to`, carrier-less. Returns the notices as they were.

        A notice that is gone -- its episode, measurement or print reset
        action_failures_told -- is not found, so a late receipt changes
        nothing.
        """
        mine = frozenset(n for n in self.action_failures_told
                         if n.state == state and n.carrier == carrier)
        if mine:
            self.action_failures_told = (
                (self.action_failures_told - mine)
                | {n._replace(state=to, carrier=None) for n in mine})
        return mine

    def _take_failure_notices(self, alert_id=None):
        """Under self.lock: hand every pending failure notice to one carrier.

        With `alert_id` that picture alert's caption carries them; without,
        they go as one text-only notice under a fresh id, which counts as
        one of each notice's NOTIFY_ATTEMPTS. Returns (carrier, notices),
        the notices in a stable order, or (None, ()) when none is pending.
        Those of a text say which print they are about: the next one can
        start before the text is sent.
        """
        waiting = sorted((n for n in self.action_failures_told
                          if n.state == "pending"), key=lambda n: n.key)
        if not waiting:
            return None, ()
        if alert_id is None:
            self._notice_seq += 1
            state, carrier, spent = "text", self._notice_seq, 1
        else:
            state, carrier, spent = "alert", alert_id, 0
        self.action_failures_told = (
            self.action_failures_told.difference(waiting))
        if alert_id is None:
            about = notify.About(self.print_file, id=self._message_id(
                "action_failed", self.print_serial, self._episode(),
                [n.key for n in waiting]))
            waiting = [n._replace(serial=self.print_serial, about=about)
                       for n in waiting]
        self.action_failures_told |= {
            n._replace(state=state, carrier=carrier,
                       attempts=n.attempts + spent) for n in waiting}
        return carrier, tuple(waiting)

    def _send_failure_text(self, text_id, notices):
        """Send one text-only failure notice. Never under a lock.

        Settled like an alert: by its receipt, or here when nothing was
        queued and no receipt will come.
        """
        text = "\n".join(f"⚠️ {notice.reason}" for notice in notices)
        held = []
        with self.lock:
            earlier = notices[0].serial != self.print_serial
        try:
            attempted, delivered = self.notify_all(
                text, buttons=True, respect_confirm=True, wait=False,
                on_settled=self._receipt(
                    held, text, None, lambda any_sent, **how:
                        self._failure_text_settled(any_sent, text_id, **how)),
                on_held=held.append, event="action_failed",
                earlier=earlier, about=notices[0].about)
        except Exception as exc:                           # noqa: BLE001
            self._logger.error(
                "Failure notice dispatch failed before it could be queued: "
                "%s", self.redact(str(exc)))
            self._failure_text_settled(False, text_id)
            return
        if attempted and not delivered:
            self._failure_text_settled(False, text_id)
        elif not attempted:
            muted = self.alerts_muted
            self._failure_text_settled(
                True, text_id, silent=True, muted=muted,
                held=not muted and self._held_by_confirm())

    def _failure_text_settled(self, any_sent, text_id, silent=False,
                              held=False, muted=False):
        """The receipt for one text-only failure notice.

        Delivered, or nothing to send: told. Otherwise it goes again at
        once -- each send already spent the medium worker's own spaced
        retries -- until NOTIFY_ATTEMPTS sends have failed, and then once
        after each pause (_alert_again).

        `held`: nothing was sent only because a Yes/No is pending. The
        notices wait as pending, with the attempt handed back, for a
        later frame (_send_held_failure_notices) or the end or expiry of
        the question (_deliver_held); never resent from here, which would
        spin for as long as the question is open.
        `muted`: Mute kept them back. They wait for Unmute (_alert_again).
        """
        if any_sent and not silent:
            self._note_delivered()
        resend_id, resend = None, ()
        lost = False
        with self.lock:
            mine = [n for n in self.action_failures_told
                    if n.state == "text" and n.carrier == text_id]
            if not mine:
                self._logger.info(
                    "Ignoring a receipt for failure notice %s: already "
                    "settled, or its episode is over.", text_id)
                return
            spent = max(n.attempts for n in mine)
            if held:
                self.action_failures_told = (
                    self.action_failures_told.difference(mine)
                    | {n._replace(state="pending", carrier=None,
                                  attempts=max(0, n.attempts - 1))
                       for n in mine})
                self._confirm_held = True
            elif muted:
                self._move_failure_notices("text", text_id, "muted")
            elif silent or any_sent:
                self._move_failure_notices("text", text_id, "told")
                return
            elif spent >= NOTIFY_ATTEMPTS:
                self._move_failure_notices("text", text_id, "lost")
                lost = True
                self._logger.error(
                    "The printer action failure notice was not delivered "
                    "after %d attempts; giving up on it for now.", spent)
            else:
                self._logger.warning(
                    "The printer action failure notice was not delivered "
                    "(attempt %d of %d); sending it again.",
                    spent, NOTIFY_ATTEMPTS)
                self._move_failure_notices("text", text_id, "pending")
                resend_id, resend = self._take_failure_notices()
        if held:
            # Also without a frame, once the question ends or expires.
            self._arm_held_retry()
        if muted or (lost and spent < NOTIFY_ATTEMPTS
                     + notify.TELL_AGAIN_ROUNDS):
            self._tell_later(self._alert_again, muted=muted)
        if resend:
            self._send_failure_text(resend_id, resend)

    def _action_texts(self):
        """Text id -> ActionText of our own actions' texts not yet
        settled. **Caller holds self.lock.** Made on first use."""
        texts = self.__dict__.get("_action_text_map")
        if texts is None:
            texts = self.__dict__.setdefault("_action_text_map", {})
        return texts

    def _send_action_text(self, text_id, text, attempt):
        """Send the text of our own action (ActionText). Never under a
        lock. Settled by its receipt, or here when nothing was queued."""
        held = []
        with self.lock:
            line = self._action_texts().get(text_id)
        try:
            attempted, delivered = self.notify_all(
                text, buttons=True, respect_confirm=True, wait=False,
                on_settled=self._receipt(
                    held, text, None, lambda any_sent, **how:
                        self._action_text_settled(any_sent, text_id, attempt,
                                                  **how)),
                on_held=held.append, event="action",
                about=line.about if line is not None else None)
        except Exception as exc:                           # noqa: BLE001
            self._logger.error(
                "Printer action message dispatch failed before it could be "
                "queued: %s", self.redact(str(exc)))
            self._action_text_settled(False, text_id, attempt)
            return
        if attempted and not delivered:
            self._action_text_settled(False, text_id, attempt)
        elif not attempted:
            self._action_text_settled(True, text_id, attempt, silent=True,
                                      held=self._held_by_confirm())

    def _action_text_settled(self, any_sent, text_id, attempt, silent=False,
                             held=False):
        """The receipt for the text of our own action. Never under a lock.

        Delivered, or nothing to send: done. Held back only by a pending
        Yes/No: kept, and sent when the question ends or expires
        (_deliver_held); holding spends no send. Otherwise it goes again at
        once, as a failure notice does, until NOTIFY_ATTEMPTS sends have
        failed or its print is over. A report of an earlier send changes
        nothing.
        """
        if any_sent and not silent:
            self._note_delivered()
        resend = None
        with self.lock:
            texts = self._action_texts()
            line = texts.get(text_id)
            if line is None or line.held or line.attempts != attempt:
                return
            if silent and held:
                texts[text_id] = line._replace(held=True)
                self._confirm_held = True
            elif silent or any_sent:
                del texts[text_id]
                return
            elif line.serial != self.print_serial:
                # Its print is over; the next one does not hear of it.
                del texts[text_id]
                return
            elif line.attempts >= NOTIFY_ATTEMPTS:
                del texts[text_id]
                self._logger.error(
                    "The printer action message was not delivered after %d "
                    "attempts; giving up on it.", line.attempts)
                return
            else:
                resend = texts[text_id] = line._replace(
                    attempts=line.attempts + 1)
                self._logger.warning(
                    "The printer action message was not delivered (attempt "
                    "%d of %d); sending it again.",
                    line.attempts, NOTIFY_ATTEMPTS)
        if resend is None:
            # Also without a frame, once the question ends or expires.
            self._arm_held_retry()
        else:
            self._send_action_text(text_id, resend.text, resend.attempts)

    def _tell_backend_scoring_cpus(self):
        """The plan's scoring CPUs, for the backend's next daemon start."""
        plan, backend = getattr(self, "cpu_plan", None), self.backend
        if plan is not None and backend is not None:
            backend.score_cpus = tuple(plan.score)

    def _thread_calculation(self):
        """Select the CPU affinity mask shared by every inference backend.

        ExecuTorch ignores every thread-count knob -- its XNNPACK pool is
        not driven by torch.set_num_threads() or OMP_NUM_THREADS
        (measured: 327-347% CPU while asking for 2 threads). CPU affinity
        is the only lever that works, so the "CPU Cores Used" setting
        is translated into a cpuset rather than a thread count. RKNN, AWNN
        and Vulkan use the same mask for their CPU-side input, runtime and
        output work even though their main model executes on an accelerator.

        The AI and sharpness-scoring sets come from one plan
        (cpu_affinity.plan_cpu_sets): AI never gets the last performance
        core, which the frame sampler uses. Only the sampler thread is
        pinned to it; the OctoPrint main thread is never pinned.
        """
        with _CPU_PLAN_LOCK:
            self._plan_cpus()

    def _refresh_cpu_plan(self):
        """The AI CPUs, planned again when the CPUs are not the ones the plan
        was made for (hotplug, a power mode, a changed cpuset).

        For the backend before every start, and for the detection run. A
        core that has no plan yet keeps what it has.
        """
        if getattr(self, "cpu_topology", None) is None:
            return getattr(self, "ai_cpus", None)
        with _CPU_PLAN_LOCK:
            self._plan_cpus(refresh=True)
            return self.ai_cpus

    def _follow_cpu_changes(self, now):
        """Plan again when CPUs came or went under a running detection. The
        next frame then restarts the daemon on the new AI CPUs, and the
        camera input is placed again (FramePictureSink._place_thread)."""
        topology = getattr(self, "cpu_topology", None)
        if topology is None or now - self._cpus_checked_at < CPU_CHECK_EVERY:
            return
        self._cpus_checked_at = now
        if cpu_affinity.process_cpus() != topology.allowed:
            self._refresh_cpu_plan()

    def _plan_cpus(self, refresh=False):
        """Make and publish the plan, under _CPU_PLAN_LOCK. A refresh that
        finds the same CPUs changes and logs nothing."""
        raw = cpu_affinity.read_cpu_topology()
        topology = cpu_affinity.detect_cpu_topology(raw)
        share = schema.normalize_cpu_share(
            self.cpu_speed_control, schema.BY_KEY["cpuSpeedControl"].default,
            legacy=True)
        plan = cpu_affinity.plan_cpu_sets(topology, share)
        if refresh:
            if (topology, plan) == (self.cpu_topology,
                                    getattr(self, "cpu_plan", None)):
                return
            if topology != self.cpu_topology:
                self._logger.warning(
                    "The CPUs changed (allowed %s, were %s); planning again.",
                    ",".join(str(cpu) for cpu in sorted(topology.allowed)),
                    ",".join(str(cpu) for cpu in sorted(
                        self.cpu_topology.allowed)))
        self.cpu_topology = topology
        self.cpu_plan = plan
        self.sampler_problem = None
        self._tell_backend_scoring_cpus()
        self.ai_cpus = frozenset(plan.ai)
        self.num_threads = len(plan.ai)
        description = cpu_affinity.describe_cpu_plan(topology, plan, share)

        def values_for(metric):
            """Format the available per-CPU values for one topology metric."""
            values = []
            for cpu_id in sorted(topology.allowed):
                value = (raw.get("cpus", {}).get(cpu_id) or {}).get(metric)
                if value is not None:
                    values.append(f"{cpu_id}={value}")
            return ",".join(values) or "unavailable"

        self._logger.info(
            "CPU topology: allowed=%s; capacity=%s; max_freq=%s; "
            "performance pool=%s; method=%s; %s",
            ",".join(str(cpu) for cpu in sorted(topology.allowed)),
            values_for("capacity"), values_for("max_freq"),
            ",".join(str(cpu) for cpu in topology.performance_pool),
            topology.method, description,
        )
        if (plan.mode == "unavailable"
                and topology.method != cpu_affinity.NOT_PINNABLE):
            # Inference then runs unpinned on what the platform allowed;
            # say so instead of quietly using cores that are not confirmed
            # performance cores.
            self._logger.warning(
                "CPU affinity unavailable: no confirmed performance core "
                "among the allowed CPUs %s; inference is not pinned and "
                "the frame sampler is not placed",
                ",".join(str(cpu) for cpu in sorted(topology.allowed)))

    # What perform_action() actually did, for the message that reports it.
    # 0 is absent on purpose: "notify only" performs nothing, so there is
    # nothing to announce.
    ACTION_NAMES = {1: "Pause request sent", 2: "Stop request sent"}

    def perform_action(self, action=None, is_job=None):
        """Pause (1), cancel (2) or do nothing (0). Returns nothing.

        `action` is the value the caller DECIDED on; it defaults to the live
        setting for callers that have no decision to carry. The detection
        path passes its own, so a settings save landing between the
        generation check and this call cannot change what runs. The platform
        asks is_job once more (Host.pause_print): no raises OtherJob.
        """
        action = self.action if action is None else action
        # Throttled per action: a refused Pause must not hide the first
        # "Stopping print..." when the user changes the action to Stop.
        if action == 1:
            self._log_repeating(("action-request", 1), logging.WARNING,
                                "Pausing print...")
            ask_printer(self.pause_print, is_job)
            self._logger.warning("Pause request accepted.")
        elif action == 2:
            self._log_repeating(("action-request", 2), logging.WARNING,
                                "Stopping print...")
            ask_printer(self.cancel_print, is_job)
            self._logger.warning("Stop request accepted.")
        else:
            self._logger.info("No interference with the printing process.")

    def start_ai_thread(self):
        """Start the detection thread, waiting out any previous one.

        Runs on its own short-lived starter thread to avoid blocking
        OctoPrint event handlers.
        """
        with self.thread_lock:
            self.want_ai_running = True
            self.stop_event.set()      # ask any previous worker to stop
            # ...and retire its run: a late failure of it is not this one's.
            with self._run_lock:
                self.detect_generation += 1
            if self.ai_starter_active:
                # One starter is enough. It re-reads want_ai_running on
                # every pass, so it will act on this decision -- and it can
                # only still be marked active if it has not yet reached the
                # critical section where it gives up, so it WILL see this.
                return
            self.ai_starter_active = True
            self.ai_starter_token += 1
            token = self.ai_starter_token
            self.ai_starter = threading.Thread(
                target=self._start_ai_thread_blocking, args=(token,),
                name="pinozcam-start")
            self.ai_starter.daemon = True
            self.ai_starter.start()

    def _release_starter_locked(self, token):
        """Mark no starter active. **Call with thread_lock already held.**

        Guarded by token so a starter that is finishing cannot clear the flag
        belonging to a NEWER starter that replaced it.
        """
        if self.ai_starter_token == token:
            self.ai_starter_active = False

    def _start_ai_thread_blocking(self, token):
        """Wait out the previous detection thread, then start a new one.

        Runs on its own thread; only one starter may run at once. The pipe
        protocol is strictly synchronous, so two interleaving frames
        desynchronise every later reply. Starting is conditional on the
        intent still being "running" and the plugin not shutting down, both
        read fresh under thread_lock.

        There is no limit on the wait. An AI program that hangs while it
        starts holds the old thread for minutes (START_TIMEOUT is 120 s for
        the load and again for the self-check). Giving up earlier would
        leave the rest of the print unwatched.

        `token` stops a finishing starter from clearing a NEWER one's flag.
        """
        began = time.monotonic()
        log_at = began + STARTER_WAIT_LOG
        try:
            while True:
                with self.thread_lock:
                    if not self.want_ai_running:
                        self._logger.info(
                            "Detection start superseded before it happened; "
                            "not starting.")
                        self._release_starter_locked(token)
                        return
                    if self.shutting_down.is_set():
                        self._logger.info(
                            "Shutting down; not starting a detection "
                            "thread.")
                        self._release_starter_locked(token)
                        return
                    previous = self.ai_thread
                    if previous is None or not previous.is_alive():
                        # The new run's generation; the worker captures it
                        # (with the print serial) under _run_lock.
                        with self._run_lock:
                            self.detect_generation += 1
                        self.stop_event.clear()
                        self.ai_running = True
                        self.ai_thread = threading.Thread(
                            target=self.process_ai_image,
                            name="pinozcam-detect")
                        self.ai_thread.daemon = True
                        self.ai_thread.start()
                        self._release_starter_locked(token)
                        return
                    now = time.monotonic()
                    if now > log_at:
                        log_at = now + STARTER_WAIT_LOG
                        self._logger.warning(
                            "Previous detection thread has not stopped "
                            "after %.0f s. Detection starts when it ends.",
                            now - began)
                    self.stop_event.set()
                # Join outside thread_lock to avoid deadlock.
                previous.join(timeout=1)
        finally:
            # Only reached with the flag still set if this thread raised --
            # every ordinary exit already released it inside its own critical
            # section. Token-guarded so an exception here cannot clear a
            # newer starter's flag.
            with self.thread_lock:
                self._release_starter_locked(token)

    def stop_ai_thread(self):
        """Signal the detection thread to stop, without blocking.

        Clearing want_ai_running is what makes this authoritative: a starter
        currently waiting for the previous worker re-reads it and gives up,
        instead of starting a worker for a print that has already ended.

        Run generation is retired under the action gate so stop and action
        cannot overlap.
        """
        with self.thread_lock:
            self.want_ai_running = False
            # Retire the run: its late failure or recovery publishes nothing.
            with self._run_lock:
                self.detect_generation += 1
        self.ai_running = False
        with self.action_gate:
            self.run_generation += 1
        self.stop_event.set()
        self._stop_picture_input()

    def _shutdown_backend(self):
        """Release the inference daemon held by the detection thread."""
        backend, self.backend = self.backend, None
        if backend is not None:
            self.backend_kind = getattr(
                backend, "kind", getattr(self, "backend_kind", None))
            # Kept with the kind it explains, for the status after the run.
            self.backend_fallback = getattr(backend, "fallback", None)
            backend.stop()


def _tell_apart(job, other):
    """The name of the PrintFile `job` in a sentence that names `other` too:
    two jobs can have one name."""
    if job.name != other.name:
        return job.name
    if {job.on_printer, other.on_printer} == {True, False}:
        return job.name + (" on the storage of the printer"
                           if job.on_printer else "")
    return job.path or job.name


def _shorten(text, limit):
    """``text`` on one line, cut to ``limit`` characters.

    A longer text keeps its start and its end, joined by " ... ": the
    cause of a failure is often the last thing in it (a daemon's last
    stderr line).
    """
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    keep = limit - len(" ... ")
    return text[:keep // 2] + " ... " + text[len(text) - (keep - keep // 2):]

"""The core's lifecycle: startup, shutdown and the print events.

The platform calls core_startup() once it is up (reporting a failure
through startup_failed()), core_shutdown() when it stops, and
print_event() for each of its print events mapped onto PrintEvent
(pinozcam/host.py). Its own parts -- finding cameras, remote access --
it starts and stops around these.
"""

import os
import threading
import time

from . import cpu_class, nozcam_backend, rknn_library, runtime_repair
from .detect import backend_config
from .host import CapabilityMissing, PrinterState, PrintEvent, missing_capabilities
from .notify import TELL_AGAIN_ROUNDS
from .nozcam_backend import AiCannotStart, BackendUnavailable, NozcamBackend


class LifecycleMixin:
    """Mixed into the plugin class; see the module docstring."""

    # The startup and the repair of the runtime can probe at the same time;
    # the last result must be the newest.
    _probe_lock = threading.Lock()

    def core_startup(self, platform_start=None):
        """Load settings, then bring up the backend probe and the bots.

        `platform_start()`, when given, starts the platform's own parts
        (remote access, say) once settings and the backend are up and
        before any channel is requested, so a failure there leaves no
        channel connecting behind a failed startup.

        Raises when a step fails; the platform reports that through
        startup_failed(). Its cameras must already be found: the Undetect
        Zone check here asks picture_info().
        """
        missing = missing_capabilities(self)
        if missing:
            # Now and not in the first print, which would go unwatched.
            raise CapabilityMissing(
                "Required host hooks missing: " + ", ".join(missing))
        # Every setting, from settings_schema -- default, type, bounds and
        # the bespoke transforms all in one declaration.
        #
        # The platform may have stored a posted value before this plugin
        # validated it. A bad one must not raise here: that would end the
        # startup, with no detection until the next one. See _coerce.
        self.load_settings()
        self._thread_calculation()
        self.initialize_font()
        # No snapshot first, on purpose: no frame has been fetched so the
        # aspect half of the check is skipped and runs by itself on the first
        # real frame. The flip/rotate half needs only settings.
        self._sync_mask_signature()
        # Probed now rather than at the first print, so a missing binary is
        # visible in the startup log instead of minutes into a job.
        if cpu_class.rknpu_bound():
            # Where a librknnrt.so that the board does not have is
            # downloaded to, in the background; the probe below asks for it.
            nozcam_backend.downloaded_rknn = rknn_library.RknnLibrary(
                os.path.join(self.data_folder(), "rknn"), self._logger,
                self.shutting_down)
        # The probe asks for the check of the AI files, which reads them on
        # a thread of its own; _probe_backend comes again when one is bad.
        nozcam_backend.runtime_check = runtime_repair.RuntimeRepair(
            self.download_runtime, self._probe_backend, self.data_folder,
            self._logger, self.shutting_down)
        self._probe_backend(wait=False)
        note = self.accelerator_note()
        if note:
            self._logger.warning("%s", note)
        if platform_start is not None:
            platform_start()
        # Last, so nothing after it can fail a startup it has begun.
        # Network setup must not block the platform's startup sequence.
        self.start_channel_setup(telegram=True, discord=True)

    def _probe_backend(self, wait=True):
        """Select a backend and look at its files as detection does, and record
        the result for the status page. For the time without a detection
        run: a run records its own."""
        with self._probe_lock:
            self._probe_and_record(wait)

    def _probe_and_record(self, wait):
        config = backend_config(self)
        kind = fallback = error = None
        try:
            probe = NozcamBackend(
                self.plugin_dir, self._logger, backend=config[0],
                verbose=lambda: bool(getattr(self, "debug_logging", False)))
            probe.preflight(wait)
            kind = probe.kind
            # An auto-selected accelerator whose files are missing has
            # already switched to the CPU here; the status says so.
            fallback = getattr(probe, "fallback", None)
        except BackendUnavailable as exc:
            error = exc
        with self.lock, self._run_lock:
            if self.backend_config_in_use is not None:
                return
            # These records describe this configuration; /check drops them
            # once another one is saved (DetectMixin.backend_status).
            self.backend_status_config = config
            self.backend_kind, self.backend_fallback = kind, fallback
            self.backend_error = self.redact(str(error)) if error else None
            # The CPU payload is missing too (or is the only one, and is
            # missing): say "AI cannot start" now, not at the first print.
            # No chat notice: nothing is printing yet.
            self.ai_unavailable = (error.record(self.redact)
                                   if isinstance(error, AiCannotStart)
                                   else None)
        if error:
            self._logger.error("Inference backend unavailable: %s", error)
        else:
            self._logger.warning("Inference backend ready: %s",
                                 probe.describe())

    def accelerator_note(self):
        """One line for the log and the page: a damaged AI file and its
        repair, or an NPU that is there and not used; None when there is
        neither, or no such file and the CPU was chosen."""
        check = nozcam_backend.runtime_check
        if check is not None and check.problem:
            return check.problem
        if backend_config(self)[0] == "cpu":
            return None
        return nozcam_backend.accelerator_note()

    def startup_failed(self, exc):
        """Contain a startup failure inside the plugin, visibly."""
        self.ai_running = False
        self.backend_error = "PiNozCam startup failed: {}".format(self.redact(
            str(exc)))
        self._logger.exception("PiNozCam startup failed: %s", exc)

    def print_event(self, event, file=None, error=None, progress=None):
        """The platform reported a print event: a PrintEvent name, the
        job's PrintFile when known, and for LOST the platform's or the
        firmware's error text and the progress (0..100) when known.

        Returns False for a late event of an earlier print than the one
        running, which changes nothing; else True. Called on the
        platform's event thread as each event arrives, before any slow
        work of the platform's own.
        """
        # First, before anything below can block: the event is counted
        # against the print it belongs to now, so a chat that confirmed
        # an action on a newer print meanwhile is not answered by it.
        # Its messages go out on a thread of their own. A start is the
        # exception: it is never a late event (ActionTracker.event), and
        # it is counted only once the previous print is retired below, so
        # the tracker never names the new print while an old verdict can
        # still pass action_gate as the old one.
        current = (event == PrintEvent.STARTED
                   or self._track_or_assume_current(event, file))
        if not current:
            # A late event of an earlier print: the running print's
            # detection, confirmations and chat state stay as they are.
            self._logger.info("Print %s belongs to an earlier print (%s); "
                              "the running print is not affected.",
                              event, file.name if file else "no file")
            return False
        if event == PrintEvent.PAUSED and self._printer_state() in (
                PrinterState.PRINTING, PrinterState.RESUMING):
            # OctoPrint tells of a pause when its preparation is over, also
            # if somebody resumed at the printer meanwhile: RESUMED comes
            # first then, and no other event before the end of the print.
            self._logger.info("Print %s came late: the print goes on, and so "
                              "does the detection.", event)
            return False
        if event in (PrintEvent.STARTED, PrintEvent.RESUMED):
            self._logger.info("Print started, beginning AI image processing.")
            if event == PrintEvent.STARTED:
                self._logger.info("Count and results are cleared.")
                # The previous print is retired FIRST, in the same section
                # that clears what it would write into: its printer-action
                # generation, its print identity and its measurement all
                # move before anything of this print is published. Under
                # action_gate, so an old verdict either acts before this
                # (on the old print) or sees the new identity and does
                # nothing; under self.lock, so its evidence, window or
                # alert either lands before the clear (which removes it)
                # or is discarded (DetectMixin._verdict_is_current,
                # _alert_is_current). Lock order: action_gate, then lock.
                with self.action_tracker.starting(), self.action_gate, self.lock:
                    self.run_generation += 1
                    # A new print: its "AI cannot start" / "AI has
                    # started" notices start over (one of each per print;
                    # a resume is the same print).
                    self.print_serial = getattr(self, "print_serial", 0) + 1
                    # What Detection Start Delay counts from.
                    self.print_started_at = time.monotonic()
                    # The job the platform should be printing now; checked
                    # against the platform's own before a printer action.
                    self.print_file = file
                    self.measurement_epoch = getattr(
                        self, "measurement_epoch", 0) + 1
                    self.count = 0
                    self.ai_results.clear()
                    self.last_alarm = None
                    self.evidence = []
                    # bump_epoch rather than clear, so a camera read that
                    # started before this print cannot land afterwards.
                    self.frame_buffer.bump_epoch()
                    self.frames.invalidate()
                    self.detect_started_at = None
                    self.detect_frames = 0
                    self.last_ratio = None
                    self.criterion_met = self.notify_met = False
                    self.episode_action_level = 0
                    self.notify_attempts = 0
                    self.action_failures_told = frozenset()
                    # Retire receipts before resetting their counters.
                    self.alerts_inflight.clear()
                    self._alert_owed = None
                    self.notification_reach_to_max = False
                    self.notifications_sent = 0
                    self.last_notify_at = None
                # Only now, with the old print's verdicts retired: it can
                # no longer touch the printer or keep evidence or alerts.
                self._track_or_assume_current(event, file)
                self.alerts_muted = False
                self._new_confirm_scope()
            self.start_ai_thread()
        elif event in (PrintEvent.DONE, PrintEvent.FAILED,
                       PrintEvent.CANCELLED, PrintEvent.PAUSED,
                       PrintEvent.LOST):
            self._logger.info("Print ended, stopping AI image processing.")
            # Stop detection before any potentially blocking notification.
            self.stop_ai_thread()
            if event == PrintEvent.LOST:
                self._notify_print_lost(file, error, progress)
            # Any outstanding confirmation belonged to the print that ended.
            self._new_confirm_scope()
        return True

    def _track_or_assume_current(self, event, file):
        """_track_print_event, with a failure read as a current event."""
        try:
            return self._track_print_event(event, file)
        except Exception:                               # noqa: BLE001
            # Not proof the event is old: stop detection below anyway.
            self._logger.exception("Could not track the outcome of %s.",
                                   event)
            return True

    def _notify_print_lost(self, file, error, progress):
        """Tell every medium the platform lost the printer mid-print."""
        file = file or getattr(self, "print_file", None)
        # Truncated: it is the firmware's own string and goes into a chat.
        error = str(error or "").strip()
        where = ""
        if isinstance(progress, (int, float)) and not isinstance(progress, bool):
            where = " at %.0f%%" % progress
        name = (file.name if file else "").strip()
        text = (f"🔌 The print stopped{where}: the connection to the printer "
                "was lost.")
        if name:
            text += f"\nFile: {name}"
        if error:
            text += f"\nPrinter reported: {error[:200]}"
        text += ("\nFailure detection has stopped for this print. Check the "
                 "USB cable and reconnect.")
        self._logger.warning("The platform lost the printer; telling the "
                             "user. error=%r progress=%r", error[:200],
                             progress)
        self._print_lost = (getattr(self, "print_serial", 0), text,
                            1 + TELL_AGAIN_ROUNDS, file)
        self._tell_print_lost()

    def _tell_print_lost(self):
        """Send the notice of _notify_print_lost. If no chat gets it, it goes
        again after each pause (NotifyMixin._tell_later): no detection runs
        that could repeat it. It ends with the next print, or when it has
        gone often enough."""
        serial, text, left, file = self._print_lost
        if serial != getattr(self, "print_serial", 0) or not left:
            return
        self._print_lost = (serial, text, left - 1, file)
        if self.alerts_muted:
            # Not kept for Unmute: the print is over.
            self.notify_all(text, buttons=True, wait=False,
                            event="printer_lost")
        else:
            self._notify_lasting(text, self._tell_print_lost, "printer_lost",
                                 file=file)

    # Total time core_shutdown may take. Platforms run shutdown hooks in
    # sequence, and on a Pi a slow shutdown is one the user power-cycles
    # through -- worse than an unclean thread.
    SHUTDOWN_BUDGET = 12.0

    def core_shutdown(self):
        """Stop workers, notification clients and daemon within one budget."""
        self._logger.info("PiNozCam shutting down.")
        deadline = time.monotonic() + self.SHUTDOWN_BUDGET
        self.shutting_down.set()
        with self.thread_lock:
            self.want_ai_running = False
        self.ai_running = False
        self.stop_event.set()
        self._stop_picture_input()

        def slice_of(cap):
            """Limit one shutdown step by its cap and the shared budget."""
            return max(0.0, min(cap, deadline - time.monotonic()))
        # Retire setup generations before stopping channel clients.
        self.channels.retire()
        # Starter first and briefly -- it is about to give up or hand over,
        # both quick. The detection thread may have a frame in flight.
        channel_workers = self.channels.workers()
        workers = [(self.ai_starter, "detection starter", 2.0)]
        workers.extend((thread, "channel setup", 3.0)
                       for thread in channel_workers)
        workers.append((self.ai_thread, "detection", 5.0))
        for thread, what, cap in workers:
            if thread is not None and thread.is_alive():
                thread.join(timeout=slice_of(cap))
                if thread.is_alive():
                    self._logger.warning(
                        "%s thread still running at shutdown.", what)
        self.stop_notification_workers(timeout=slice_of(1.0))
        if self.discord_bot is not None:
            try:
                self.discord_bot.stop(timeout=slice_of(3.0))
            except Exception:
                self._logger.exception("Error stopping the Discord bot.")
        if self.telegram_bot is not None:
            try:
                self.telegram_bot.stop(timeout=slice_of(2.0))
            except Exception:
                self._logger.exception("Error stopping the Telegram bot.")
            self.telegram_server_running = False
        backend = self.backend
        if backend is not None:
            try:
                # kill(), not stop(): stop() waits for the lock that a frame
                # in flight holds for its whole deadline, which is longer
                # than the budget.
                backend.kill()
            except Exception:
                self._logger.exception("Error stopping the inference daemon.")
        self._logger.info("PiNozCam shutdown took %.1fs.",
                          self.SHUTDOWN_BUDGET - (deadline - time.monotonic()))

"""OctoPrint's side of the core's platform contract (pinozcam/host.py).

PinozcamPlugin inherits OctoPrintHostMixin: each hook turns OctoPrint's own
calls into the contract's plain values, so no OctoPrint object reaches the
core. The camera hooks are in camera.py.
"""
import copy
import re

from octoprint.events import Events

from pinozcam.host import (
    Host,
    HostError,
    OtherJob,
    PrinterActionError,
    PrinterActionUnconfirmed,
    PrinterState,
    PrinterStatus,
    PrintEvent,
    PrintFile,
    Temperature,
)

from . import runtime_package

# OctoPrint's print events -> the contract's. A cancel fires PrintCancelled
# and then PrintFailed; the core sees cancelled, then failed.
PRINT_EVENTS = {
    Events.PRINT_STARTED: PrintEvent.STARTED,
    Events.PRINT_RESUMED: PrintEvent.RESUMED,
    Events.PRINT_PAUSED: PrintEvent.PAUSED,
    Events.PRINT_DONE: PrintEvent.DONE,
    Events.PRINT_CANCELLED: PrintEvent.CANCELLED,
    Events.PRINT_FAILED: PrintEvent.FAILED,
}

# printer.get_state_id() -> the contract's states. Anything else is UNKNOWN
# with OctoPrint's own word kept as raw: a state a later OctoPrint adds, and
# on purpose NONE, STARTING and TRANSFERING_FILE. The chat buttons refuse
# those three, and the status shows their raw name.
# DETECT_BAUDRATE and OFFLINE_AFTER_ERROR are from older OctoPrint releases.
STATE_IDS = {
    "PRINTING": PrinterState.PRINTING,
    "PAUSING": PrinterState.PAUSING,
    "PAUSED": PrinterState.PAUSED,
    "RESUMING": PrinterState.RESUMING,
    "CANCELLING": PrinterState.FINISHING,
    "FINISHING": PrinterState.FINISHING,
    "OPERATIONAL": PrinterState.IDLE,
    "OPEN_SERIAL": PrinterState.CONNECTING,
    "CONNECTING": PrinterState.CONNECTING,
    "DETECT_SERIAL": PrinterState.CONNECTING,
    "DETECT_BAUDRATE": PrinterState.CONNECTING,
    "OFFLINE": PrinterState.DISCONNECTED,
    "CLOSED": PrinterState.DISCONNECTED,
    "CLOSED_WITH_ERROR": PrinterState.ERROR,
    "OFFLINE_AFTER_ERROR": PrinterState.ERROR,
    "ERROR": PrinterState.ERROR,
}
HEATER_NAME = re.compile(r"^(tool\d+|bed|chamber)$")

# The failures of OctoPrint's printer calls that belong to the platform: I/O
# and its communication thread. Anything else -- a missing attribute, a wrong
# type, a hook nobody wrote -- is a bug and must propagate, not read as an
# unknown printer. (CapabilityMissing is a NotImplementedError, which is a
# RuntimeError, so it is let through explicitly.)
PLATFORM_FAILURES = (OSError, RuntimeError)

# OctoPrint's pause_print, resume_print and cancel_print return quietly when
# they do nothing: no connection, the job already over, already paused, an
# SD transfer in progress. What tells a TAKEN request apart is the comm
# layer's state, which it switches inside the call itself -- setPause() to
# PAUSING or RESUMING, cancelPrint() to CANCELLING; the other state listed is
# where it goes on its own afterwards. Taken = not there before, there after.
# (A pause by someone else inside the microseconds between the two reads
# would read as ours; the printer pausing is then what was asked for anyway.)
TAKEN = {
    "pause": ("PAUSING", "PAUSED"),
    "resume": ("RESUMING", "PRINTING"),
    "cancel": ("CANCELLING",),
}
# In these the printer does it already, and its event is still to come.
ON_ITS_WAY = {"pause": ("PAUSING",), "resume": ("RESUMING",), "cancel": ("CANCELLING",)}
# The two reads say nothing certain when the state moved somewhere else
# during the call: a cancel can be taken AND finished before the second read
# (without position logging, cancelPrint() completes the preparation inside
# the call and the step back to OPERATIONAL may run at once), and a print
# can also end by itself just before a cancel that then does nothing. The
# job's progress does not separate them either (it is unknown without job
# metadata, and may already be the next job's). OctoPrint offers no
# acknowledgement of THIS call, so that case is PrinterActionUnconfirmed.


def _number(value):
    """A float, or None for anything that is not a plain number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


# OctoPrint's file origins (storage): "local" is streamed by OctoPrint
# itself; the printer's own SD card is "printer" in 2.x and "sdcard" in 1.x.
ON_PRINTER = {"local": False, "printer": True, "sdcard": True}


def job_file(name, path, origin):
    """A PrintFile for an OctoPrint job file, or None without a name."""
    if not name:
        return None
    return PrintFile(str(name), path, ON_PRINTER.get(origin)
                     if isinstance(origin, str) else None)


def event_print_file(payload):
    """The job file of a print event's payload, named as printer_status
    names it, or None."""
    payload = payload if isinstance(payload, dict) else {}
    return job_file(payload.get("name"), payload.get("path"),
                    payload.get("origin"))


def current_file(data):
    """The PrintFile of the job in OctoPrint's get_current_data(), or None."""
    # Not event_print_file: OctoPrint's frozendict need not be a dict.
    file = ((data or {}).get("job") or {}).get("file") or {}
    return job_file(file.get("name"), file.get("path"), file.get("origin"))


def _percent(progress):
    """PrintFailed's progress as 0..100: OctoPrint has sent both a fraction
    and a percentage there."""
    value = _number(progress)
    if value is None:
        return None
    return value * 100 if value <= 1 else value


def contract_event(event, payload):
    """The contract's (PrintEvent, PrintFile, error, progress) for an
    OctoPrint event, or None.

    None for anything but a print event, and for the PrintFailed (reason
    "cancelled") that OctoPrint sends after every PrintCancelled. That one
    repeats an end the core already had, and comes from a background
    thread once the print is logged -- possibly after the next print has
    started. A PrintFailed with reason "error" is OctoPrint losing the
    printer: LOST, with the printer's error text and how far it got."""
    name = PRINT_EVENTS.get(event)
    payload = payload if isinstance(payload, dict) else {}
    reason = str(payload.get("reason") or "").lower()
    if name is None or (name == PrintEvent.FAILED and reason == "cancelled"):
        return None
    if name == PrintEvent.FAILED and reason == "error":
        return (PrintEvent.LOST, event_print_file(payload),
                payload.get("error"), _percent(payload.get("progress")))
    return name, event_print_file(payload), None, None


class OctoPrintHostMixin(Host):
    """The hooks, implemented with OctoPrint's printer and settings."""

    def data_folder(self):
        """The plugin instance directory required by Host conformance."""
        return self.get_plugin_data_folder()

    def printer_status(self):
        """OctoPrint's state id, job progress, heaters and job file."""
        try:
            state_id = self._printer.get_state_id()
            data = self._printer.get_current_data() or {}
            heaters = self._printer.get_current_temperatures() or {}
        except NotImplementedError:
            raise
        except PLATFORM_FAILURES as exc:
            raise HostError("OctoPrint could not report the printer (%s)"
                            % type(exc).__name__) from exc
        # OctoPrint reports completion as a percentage from 0 to 100.
        progress = _number((data.get("progress") or {}).get("completion"))
        temperatures = {
            name: Temperature(_number(reading.get("actual")),
                              _number(reading.get("target")))
            for name, reading in heaters.items()
            if HEATER_NAME.match(str(name)) and isinstance(reading, dict)}
        return PrinterStatus(
            state=STATE_IDS.get(state_id, PrinterState.UNKNOWN),
            raw=str(state_id or ""), progress=progress,
            temperatures=temperatures,
            file=current_file(data))

    def _printer_action(self, verb, call, is_job=None):
        """Run one OctoPrint printer command and tell whether it was taken.

        Returns only when the comm layer switched into the command's
        transition (TAKEN). PrinterActionError is for certainly not sent:
        the state could not be read before the call, or the call returned
        quietly having changed nothing. A platform failure once the call
        has begun is PrinterActionUnconfirmed: OctoPrint may already have
        queued the command. OtherJob: is_job refused the current job.
        """
        taken = TAKEN[verb]
        try:
            before = self._printer.get_state_id()
        except NotImplementedError:
            raise
        except PLATFORM_FAILURES as exc:
            raise PrinterActionError(
                "OctoPrint could not read the printer state (%s)"
                % type(exc).__name__) from exc
        if is_job is not None:
            # One read of OctoPrint's memory, directly before the command.
            # The rest of the race belongs to OctoPrint: its command names
            # no job, so a job that starts between here and call() gets it.
            try:
                file = current_file(self._printer.get_current_data())
            except NotImplementedError:
                raise
            except PLATFORM_FAILURES:
                file = None
            if not is_job(file):
                raise OtherJob(file)
        try:
            call()
            after = self._printer.get_state_id()
        except NotImplementedError:
            raise
        except PLATFORM_FAILURES as exc:
            raise PrinterActionUnconfirmed(
                "OctoPrint failed partway through it: %s"
                % type(exc).__name__) from exc
        if before not in taken and after in taken:
            return
        if before in ON_ITS_WAY[verb] and after in taken:
            return                      # somebody asked for it a moment ago
        if before in taken or after == before:
            # Already there, or nothing moved: OctoPrint returned quietly.
            raise PrinterActionError(
                "OctoPrint did not send the %s request (the printer is %s)"
                % (verb, after or "in an unknown state"))
        raise PrinterActionUnconfirmed(
            "the printer went from %s to %s meanwhile" % (before, after))

    def pause_print(self, is_job=None):
        """OctoPrint queues the pause; PrintPaused follows on its event bus."""
        self._printer_action("pause", self._printer.pause_print, is_job)

    def resume_print(self, is_job=None):
        """As pause_print; PrintResumed follows."""
        self._printer_action("resume", self._printer.resume_print, is_job)

    def cancel_print(self, is_job=None):
        """As pause_print; PrintCancelled follows."""
        self._printer_action("cancel", self._printer.cancel_print, is_job)

    def instance_name(self):
        """OctoPrint's Appearance > Title, or None when it is blank."""
        name = self._settings.global_get(["appearance", "name"])
        name = str(name).strip() if name else ""
        return name or None

    def plugin_version(self):
        """The version OctoPrint read from the installed package."""
        return getattr(self, "_plugin_version", None)

    def download_runtime(self, folder):
        """With OctoPrint's own pip, from PyPI or the GitHub Release."""
        return runtime_package.download(folder, self.plugin_version(),
                                        self._settings)

    def push_to_page(self, kind, data):
        """A plugin message {"type": kind, kind: data} to open pages.
        Best effort: a push that fails is logged, never raised into the
        change that sent it."""
        manager = getattr(self, "_plugin_manager", None)
        if manager is None:
            return                  # not loaded by OctoPrint (a test double): no pages to tell
        try:
            manager.send_plugin_message(self._identifier, {"type": kind, kind: data})
        except Exception:                                   # noqa: BLE001
            self._logger.exception("Could not push %s to open pages", kind)

    # Settings: plugins.pinozcam.<key> in OctoPrint's config.yaml, the key
    # being the settings_schema one. Copies both ways, as the contract asks.

    def _settings_call(self, call, *args):
        try:
            return call(*args)
        except NotImplementedError:
            raise
        except PLATFORM_FAILURES as exc:
            raise HostError("OctoPrint could not access its settings (%s)"
                            % type(exc).__name__) from exc

    def setting_get(self, key):
        """The stored value, or the plugin default when unset."""
        return copy.deepcopy(self._settings_call(self._settings.get, [key]))

    def setting_set(self, key, value):
        self._settings_call(self._settings.set, [key], copy.deepcopy(value))

    def setting_remove(self, key):
        self._settings_call(self._settings.remove, [key])

    def settings_save(self):
        """Writes config.yaml; a failure there is a HostError.

        Always forced: OctoPrint clears its dirty flag before the file is
        actually replaced, so after a failed write a plain save() would
        return as if nothing were pending. The core only calls this after
        setting something, so there is always something to write.
        """
        self._settings_call(lambda: self._settings.save(force=True))

    def settings_exclusive(self):
        """The lock of OctoPrint's save, which writes config.yaml and then
        replaces the settings in memory by that file: a value set in
        between is gone, and the save after it writes the file without it.
        OctoPrint before 1.9 has no such lock."""
        settings = getattr(self._settings, "settings", None)
        lock = getattr(settings, "_lock", None)
        return super().settings_exclusive() if lock is None else lock

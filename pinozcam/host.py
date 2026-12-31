"""The contract between the shared core and a printer platform.

The core (detection, the Undetect Zone, notifications, the bots) runs the
same on every platform. What differs -- how the printer is driven, where
settings are stored, how a page is updated -- is asked of the platform
through the hooks on Host below. A platform's plugin class inherits Host
and implements them; OctoPrint is the first, Klipper (Moonraker) and
PrusaLink follow.

The camera is the platform's own business, all of it: finding cameras,
reading them (MJPEG and HTTP snapshots on OctoPrint; H.264/265 streams with
their own buffering elsewhere) and decoding. The core receives each picture
as the camera produced it, with a PictureInfo saying which camera it is and
what turn it still needs; the core applies that turn itself, so the turn
recorded for the Undetect Zone and the turn applied are always the same
one. Pictures arrive two ways: delivered to a PictureSink between
camera_start() and camera_stop() while a print is watched, and one at a
time from take_picture().

Rules every hook follows:

* Platform objects never cross. A hook returns the plain values defined
  here (PrinterStatus, PrintFile, ...), never an OctoPrint printer,
  settings or webcam object. These values are immutable all the way down:
  their mappings and sequences are read-only copies, so one can be shared
  between threads and kept without the platform changing it later. The
  one exception is a decoded image in a Picture: it is handed over, and
  the platform does not touch it afterwards.
* Unknown is a value, not an error. A reading hook that cannot tell
  returns UNKNOWN / None and does not raise. A platform failure it cannot
  describe raises HostError; the core then treats the reading as unknown
  (printer_status_or_unknown below).
* A required hook the platform has not implemented raises
  CapabilityMissing. That is a programming error, not an unknown reading:
  it is NOT a HostError, so the "unknown" fallback never swallows it, and
  missing_capabilities() lets the core refuse to start without it. The few
  optional hooks have an explicit "not available" default written here.
* Any core thread may call a hook: the detection thread, a bot's polling
  thread, a notification worker, a web request. Hooks must be thread-safe
  and bounded (a few seconds at most).
* A hook may be called while the core holds one of its own locks
  (action_gate around printer actions; mask_lock and _switch_lock around
  settings writes; lock around page pushes). A hook must therefore never
  wait for the core: it must not call into the core on the calling thread,
  and it must not block until a core callback running on another thread
  has finished either -- that thread may be waiting for the very lock the
  caller holds. A platform event caused by pause_print() is handed to the
  core asynchronously, as OctoPrint's event bus already does, and the hook
  returns without waiting for it to be handled. Likewise pictures reach a
  PictureSink only from the platform's own threads, never from inside
  camera_start() or any other hook call.
* When the platform calls into the core -- PictureSink.offer(), the print
  events -- it holds no lock its own hooks need: the core may call hooks
  on that same thread (an Undetect Zone realigning to a new turn saves
  settings).

The other direction -- platform events into the core -- is the PrintEvent
names below; the platform maps its own events onto them and hands them to
core.print_event(). Around its own startup and shutdown it calls
core_startup(platform_start) (a failure reported through
core.startup_failed(); platform_start starts the platform's own parts
before the channels) and core_shutdown() (pinozcam/lifecycle.py).
Platform code that sets and saves settings of its own does so under
core.settings_write_lock and settings_exclusive(), after
core._settle_owed() (pinozcam/settings_store.py).
"""
import contextlib
import inspect
import math
import numbers
import re
import types
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple


class HostError(Exception):
    """A platform call failed in a way the platform could not describe."""


class CapabilityMissing(NotImplementedError):
    """A required hook is not implemented by this platform.

    Deliberately not a HostError: code that turns a HostError into an
    unknown reading must not hide a hook nobody wrote.
    """


class PrinterActionError(HostError):
    """pause/resume/cancel was refused or could not reach the printer.

    The message is shown to the user, so it must say what happened in plain
    words and carry no secret.
    """


class OtherJob(PrinterActionError):
    """pause/resume/cancel was not sent: the platform runs another job than
    the one it was for (is_job said no). `current` is the PrintFile it shows,
    or None."""

    def __init__(self, current=None):
        super().__init__("the printer runs another job")
        self.current = current


class PrinterActionUnconfirmed(HostError):
    """The platform cannot tell whether it took pause/resume/cancel.

    Neither "sent" nor "not sent": the printer's state moved during the
    call in a way that fits both (a cancel that completed at once, or a
    print that ended by itself just before it). The core says exactly that
    and keeps waiting for the outcome event, which settles it if it comes.
    Not a PrinterActionError, which means it was certainly not sent.
    """


class PrinterState:
    """Normalised printer states. A platform maps its own onto these."""
    PRINTING = "printing"
    PAUSING = "pausing"
    PAUSED = "paused"
    RESUMING = "resuming"
    # Cancelling or finishing: the job is ending, nothing left to command.
    FINISHING = "finishing"
    IDLE = "idle"
    CONNECTING = "connecting"
    DISCONNECTED = "disconnected"
    # Disconnected because of an error (firmware, serial, host).
    ERROR = "error"
    # The platform reported a state this list has no name for.
    UNKNOWN = "unknown"

    ALL = (PRINTING, PAUSING, PAUSED, RESUMING, FINISHING, IDLE,
           CONNECTING, DISCONNECTED, ERROR, UNKNOWN)
    # A job exists that pause/resume/stop can act on.
    ACTIVE = (PRINTING, PAUSING, PAUSED, RESUMING)
    # They say something of a job, and the others of the printer alone.
    OF_A_JOB = (*ACTIVE, FINISHING)


class PrintEvent:
    """Platform events the core reacts to.
    The platform hands each one to core.print_event(name, file, error,
    progress) on its own event thread as soon as it arrives -- before any
    slow handling of its own -- with the job's PrintFile when it knows it.
    The core counts prints from these, so a late event is still about the
    print it came from; it changes nothing (print_event returns False).
    An end the platform reports twice is handed over once. error and
    progress (0..100) are for LOST, when known."""
    STARTED = "started"
    RESUMED = "resumed"
    PAUSED = "paused"
    DONE = "done"
    CANCELLED = "cancelled"
    FAILED = "failed"
    # The platform lost the printer mid-print (USB dropped, firmware
    # error). Carries error/progress/name when known.
    LOST = "lost"

    ALL = (STARTED, RESUMED, PAUSED, DONE, CANCELLED, FAILED, LOST)


@dataclass(frozen=True)
class Temperature:
    """One heater. None when the platform does not know."""
    actual: Optional[float] = None
    target: Optional[float] = None


@dataclass(frozen=True)
class PrintFile:
    """The file being printed, as the user would recognise it.

    on_printer: True when the printer runs the job from its own storage
        (an SD card): its firmware may then open other files within the
        same job -- Marlin's M32, M32 P subroutines and their return --
        and the platform's job file follows without a new start. False
        when the platform feeds the printer this file itself, so the job
        keeps it to the end. None when unknown. Not part of a file's
        identity (equality ignores it).
    """
    name: str
    path: Optional[str] = None
    on_printer: Optional[bool] = field(default=None, compare=False)


def same_job(a, b):
    """Whether two PrintFiles can name one job: True, False, or None when
    the files alone do not tell. The one rule for all who ask: a printer
    action (DetectMixin._platform_job_moved), a print event and a chat's
    request (ActionTracker).

    The same name on the other storage is another job. So is another file,
    except on the printer's own storage: its firmware opens files there
    within one job (PrintFile.on_printer). Nothing known is no difference:
    a reading that failed does not switch the detection's action off, and an
    event without a file is the open print's. A chat's request needs more
    (NotifyMixin._is_print). The paths tell files apart if both are known.
    """
    if a is None or b is None:
        return True
    stores = {a.on_printer, b.on_printer} - {None}
    if len(stores) > 1:
        return False
    if a.path == b.path if a.path and b.path else a.name == b.name:
        return True
    return None if stores == {True} else False


def other_job(expected, current):
    """The PrintFile `current`, which the platform shows, when it is another
    job than `expected`; else None. A start of unknown storage can be on the
    printer's own, whose firmware opens other files, but not a file that the
    platform feeds (DetectMixin._platform_job_moved)."""
    if same_job(expected, current) is not False:
        return None
    if expected.on_printer is None and current.on_printer is not False:
        return None
    return current


def shows_other_job(file, shown):
    """Whether the state and the numbers that the platform gives with the
    PrintFile `shown` may be those of another print than `file`.

    For a message, so stricter than other_job, which is for a printer action:
    a message can leave out what is not certain. Two names on a storage that
    nobody knows are two prints here, and so is a job without a file. Two on
    the printer's own are not: its firmware opens files within one job.
    Without `file` it is about the job that the platform shows.
    """
    if file is None or shown is None:
        return file is not None
    same = same_job(file, shown)
    return not (same or same is None and file.on_printer and shown.on_printer)


@dataclass(frozen=True)
class PrinterStatus:
    """What the printer is doing, at the moment of the call.

    state: one of PrinterState.ALL.
    raw: the platform's own word for the state, for logs and for showing
        the user something better than "unknown". Never a secret.
    progress: percent 0..100 of the current job, None when unknown or no job.
    temperatures: heater name -> Temperature, names "tool0".."toolN",
        "bed", "chamber"; a heater the platform does not report is absent.
        Stored as a read-only copy of what was passed in.
    file: the current job's file, None when there is no job or it is unknown.
    """
    state: str = PrinterState.UNKNOWN
    raw: str = ""
    progress: Optional[float] = None
    temperatures: Mapping[str, Temperature] = field(default_factory=dict)
    file: Optional[PrintFile] = None

    def __post_init__(self):
        if self.state not in PrinterState.ALL:
            raise ValueError("unknown printer state %r" % (self.state,))
        temperatures = dict(self.temperatures)
        for name, value in temperatures.items():
            if not isinstance(value, Temperature):
                raise TypeError("temperature %r is not a Temperature" % name)
        # A copy, so the caller's dict cannot change this snapshot later,
        # and read-only, so no reader can change it for the others.
        object.__setattr__(self, "temperatures",
                           types.MappingProxyType(temperatures))


# What makes a camera's name look like a URL: "://" anywhere, a network-path
# reference ("//user:pass@cam/snap"), a known scheme without the slashes
# ("rtsp:cam/live"), or a "user:password@" part. It catches the usual forms
# and is not a secret detector: a platform builds these names from stable
# identifiers, never from a URL.
_URL_LIKE = re.compile(
    r"://|^\s*//|^\s*(?:https?|rtsps?|rtmps?|rtp|srt|udp|tcp|wss?|ftp|file)"
    r"\s*:|[^\s/:@]+:[^\s/@]*@", re.IGNORECASE)


def _is_pil_image(value) -> bool:
    """A real PIL image. Pillow is imported only when a decoded picture is
    offered, so the contract itself needs nothing beyond the standard
    library."""
    try:
        from PIL import Image
    except ImportError:
        return False
    return isinstance(value, Image.Image)


@dataclass(frozen=True)
class PictureInfo:
    """Which camera a picture came from, and the turn it still needs.

    source, detail: which camera. Compared for equality only -- the
        Undetect Zone tells a different camera by them -- and shown to the
        user, so never a URL or a password (what looks like one is
        refused; see _URL_LIKE for what that catches). OctoPrint
        sends source "provider" with detail "<plugin>/<webcam name>",
        "custom" with a fingerprint of the PiNozCam Custom camera URL, and
        "global" with "" for its default snapshot URL.
    flip_h, flip_v, rotate90: the turn the core still applies, in this
        order: mirror left-right, mirror top-bottom, rotate 90 degrees
        counter-clockwise. Together they give all eight orientations:
        rotate 180 is flip_h + flip_v; rotate 90 clockwise is all three.
        This is what is left to do, not what the user ticked: a camera or
        streamer that already turns its picture sends all False.
    """
    source: str
    detail: str = ""
    flip_h: bool = False
    flip_v: bool = False
    rotate90: bool = False

    def __post_init__(self):
        for name in ("source", "detail"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError("PictureInfo.%s must be text" % name)
            if _URL_LIKE.search(value):
                raise ValueError("PictureInfo.%s must not be a URL" % name)
        for name in ("flip_h", "flip_v", "rotate90"):
            if not isinstance(getattr(self, name), bool):
                raise TypeError("PictureInfo.%s must be a bool" % name)


@dataclass(frozen=True)
class Picture:
    """One picture as the camera produced it, before any turn.

    data: a complete JPEG as bytes -- the core decodes it only if it keeps
        the picture, which spares a Pi most decodes of a fast MJPEG stream
        -- or a decoded PIL.Image.Image (an H.264/265 decoder's output),
        which is handed over: the platform does not touch it afterwards.
        Nothing else, however image-like.
    info: the PictureInfo it was taken under. Read with the picture, not
        before or after it, so a turn changed meanwhile cannot be filed
        against a picture that did not get it.
    captured_at: when the camera produced it, on this process's
        time.monotonic() clock -- a platform with its own timestamps (a
        decoder's) converts them. A finite number; the clock's origin is
        arbitrary, so small or negative values are fine. NaN and infinity
        are refused: an infinite time would never grow old. If only its
        arrival is known, the end of it: a slow camera is not a stale one.
    began_at: the earliest time at which the camera can have taken it, on the
        same clock: when a snapshot was asked for, when its part of a stream
        began. A picture from before a save does not go to the webhook that
        the save allowed. -inf if unknown: then none goes there.
    """
    data: Any
    info: PictureInfo
    captured_at: float
    began_at: float = -math.inf

    def __post_init__(self):
        if isinstance(self.data, bytearray):
            object.__setattr__(self, "data", bytes(self.data))
        if not isinstance(self.data, bytes) and not _is_pil_image(self.data):
            raise TypeError("Picture.data must be JPEG bytes or a PIL image")
        if not isinstance(self.info, PictureInfo):
            raise TypeError("Picture.info must be a PictureInfo")
        if (isinstance(self.captured_at, bool)
                or not isinstance(self.captured_at, numbers.Real)):
            raise TypeError("Picture.captured_at must be a monotonic time")
        if not math.isfinite(self.captured_at):
            raise ValueError("Picture.captured_at must be finite")
        if not isinstance(self.began_at, numbers.Real):
            raise TypeError("Picture.began_at must be a monotonic time")


class PictureSink:
    """Where a platform delivers pictures, between camera_start(sink) and
    camera_stop(). The core makes a new one for every watched print and
    closes it when the print ends. A reader keeps the sink it began under
    (camera_start), so one that is late from the previous print meets that
    closed sink and cannot reach this one.
    """

    def offer(self, picture: Picture, paced: bool = False) -> bool:
        """Hand over one picture, from the platform's own reader thread.

        Bounded -- at most one decode, turn and sharpness measurement --
        and never waits for detection. True when the core took it; False
        when it did not need it (too soon after the last) or this sink is
        closed. A False is not retried.

        True is a receipt, not a verdict. While the daemon scores the frames
        (native_sampler.py) the picture was only handed to the core's
        sampler thread: a newer one may replace it there, and a settings
        change may still refuse it. So a
        platform must not show, count or store a picture because of it; the
        core publishes the live view itself, after its queue has accepted
        the picture.

        paced: True when the platform already spaces its pictures out (a
        snapshot poll, ten a second or so): the core considers every one.
        False for a camera's own stream rate: a shallow buffer considers
        every frame unmeasured; once deep enough, the core drops frames
        inside the sampling interval without decoding. While the
        daemon scores the frames, a JPEG picture is scored from a small
        crop whatever `paced` says, and kept as it is, undecoded.
        """
        raise NotImplementedError

    def place_reader(self) -> None:
        """Called on the platform's reader thread before it starts anything
        that serves this sink (a frame source and its own threads).

        The core may move the calling thread to the CPUs it keeps for the
        reader, and lower its priority; on Linux, threads started from it
        afterwards inherit both. Never raises. offer() places the thread
        too, so a platform without helper threads need not call this.
        """
        return None

    def fail(self, error) -> None:
        """Report structural producer termination and close this input.

        Camera setup outages and protocol reconnects remain platform-owned;
        this is for a producer that has exited unexpectedly. The core may
        replace the closed input at most three times in the watched run,
        including replacements triggered by settings saves. The error is
        diagnostic only and is not retained as a platform object.
        """
        raise NotImplementedError

    @property
    def closed(self) -> bool:
        """True once the core wants nothing more here; a reader may stop."""
        raise NotImplementedError


class Host:
    """The hooks a platform implements. See the module docstring."""

    # ---- printer (required) ----------------------------------------------

    def printer_status(self) -> PrinterStatus:
        """The printer's state, job progress, temperatures and file."""
        raise CapabilityMissing("printer_status")

    def pause_print(self, is_job=None) -> None:
        """Ask the printer to pause the current job.

        is_job(file) says whether the PrintFile that the platform shows now
        (None: unknown) is still the job to pause. Ask it directly before the
        command, after every slow read, and raise OtherJob when it says no.
        None: any job. A platform may leave this argument out; its command
        then goes to the job that runs when it arrives.

        Three outcomes, never inferred from a guess:
        * return -- the platform took THIS request (not that the printer
          has paused: printer_status() may still say printing or pausing,
          and the paused event arrives later);
        * PrinterActionError -- it certainly did not send it (refused, no
          printer, nothing to pause);
        * PrinterActionUnconfirmed -- it cannot tell. A platform without a
          reliable acknowledgement says so rather than guessing either way,
          and so does a failure once the request may have left: only what
          happened before it can prove it was not sent.
        """
        raise CapabilityMissing("pause_print")

    def resume_print(self, is_job=None) -> None:
        """Ask the printer to resume a paused job. As pause_print."""
        raise CapabilityMissing("resume_print")

    def cancel_print(self, is_job=None) -> None:
        """Ask the printer to cancel the current job. As pause_print."""
        raise CapabilityMissing("cancel_print")

    # ---- settings (required) ---------------------------------------------
    #
    # Values are JSON-like: None, bool, numbers, str, and lists/dicts of
    # those. The core owns what it is given: setting_get returns a value
    # the core may change without changing what is stored, and setting_set
    # keeps a copy, so changing the passed value afterwards changes nothing.
    # Only setting_set + settings_save change the stored settings.

    def setting_get(self, key: str):
        """The stored value of PiNozCam setting `key`, or None when unset.

        `key` is a settings_schema key ("maskSignature"), never a platform
        path. The core coerces and bounds the value itself.
        """
        raise CapabilityMissing("setting_get")

    def setting_set(self, key: str, value) -> None:
        """Store a copy of value; it is not durable until settings_save()."""
        raise CapabilityMissing("setting_set")

    def setting_remove(self, key: str) -> None:
        """Forget a stored value (an upgrade dropping a retired key)."""
        raise CapabilityMissing("setting_remove")

    def settings_save(self) -> None:
        """Make every setting_set/remove so far durable.

        Raise HostError when that failed: the core then keeps its runtime
        values in step with what was actually stored.
        """
        raise CapabilityMissing("settings_save")

    def settings_exclusive(self):
        """A context manager: no other save of the platform's settings, by
        the platform itself or another plugin, happens while it is held.

        For a platform whose save reads the settings back from the file: a
        value set meanwhile would be lost, and nobody would hear of it. The
        core holds it from the first setting_set to the end of
        settings_save, and calls only the settings hooks inside. May be
        entered again by the same thread. The default keeps nothing away.
        """
        return contextlib.nullcontext()

    # ---- camera (required) -----------------------------------------------

    def camera_start(self, sink: PictureSink) -> None:
        """Start delivering pictures to sink, from the platform's own
        thread, until camera_stop().

        Returns at once. Reading the camera, retrying one that is down and
        reconnecting are the platform's; the core notices a camera that
        sends nothing. Called again with a new sink: deliver there from now
        on. The core makes these calls one at a time, in order, and closes
        a sink before it replaces or stops it.

        Each reader, request or piece of work takes the sink it belongs to
        when it begins, before it waits on anything, and offers only there
        -- never to whichever sink is current when it finishes. A read
        begun before a camera_stop()/camera_start() thus ends in the old,
        closed sink; only work begun afterwards reaches the new one.
        """
        raise CapabilityMissing("camera_start")

    def camera_stop(self) -> None:
        """Stop delivering. Returns at once, without waiting for the reader
        thread: a picture it still offers meets a closed sink."""
        raise CapabilityMissing("camera_stop")

    def take_picture(self) -> Optional[Picture]:
        """One picture now, or None when no camera answered.

        For a chat's Check or /hi, a notification, the live view between
        prints. Bounded by the platform's own size and time limits; may be
        called while pictures are being delivered.
        """
        raise CapabilityMissing("take_picture")

    def picture_info(self) -> Optional[PictureInfo]:
        """The PictureInfo the next picture will carry, without taking
        one; None when no camera is configured. The Undetect Zone uses it
        before any picture has arrived (right after a settings save)."""
        raise CapabilityMissing("picture_info")

    # ---- storage (required) ----------------------------------------------

    def data_folder(self) -> str:
        """A directory this instance may write its own files to."""
        raise CapabilityMissing("data_folder")

    # ---- optional, with their "not available" defaults -------------------

    def instance_name(self) -> Optional[str]:
        """The name the user gave this printer or host, or None."""
        return None

    def plugin_version(self) -> Optional[str]:
        """The installed version of PiNozCam, or None."""
        return None

    def push_to_page(self, kind: str, data) -> None:
        """Send a live update to open pages. No page, nothing to do."""
        return None

    def board_mark(self, mark: str, salt: str) -> Optional[str]:
        """A text that tells this board from another one, to keep in the
        settings: hashed with `salt`, without a serial number to read. `mark`
        is the one kept so far. None when that is another board's: the
        settings came with a copied SD card or a backup. A platform that
        cannot tell gives `mark` back."""
        return mark

    def picture_link(self, jpeg_bytes: bytes) -> Optional[str]:
        """An address that opens this one picture from anywhere, without a
        login and for a limited time, for a message that can only carry an
        address. None when the platform has none to give. Everybody who has
        the address can see the picture, so ask only for a message whose user
        chose it, and never write the address to a log."""
        return None

    def push_ready(self) -> bool:
        """Whether a browser is registered for notifications (push_send) and
        can be reached now."""
        return False

    def push_send(self, message: dict, done: set) -> int:
        """Send one notification to the registered browsers.

        ``message`` has "title", "body", "time" (ms), "tag" (the same for
        every repetition) and, if there is one, "image" (an address). The
        browsers in ``done`` have it already; each one that takes it is added
        there. Returns how many others can still get it at another try.
        Raises HostError with the reason when nothing could be sent.
        """
        return 0

    def download_runtime(self, folder: str) -> str:
        """Download the runtime package that the installed PiNozCam asks for,
        the same version from the same place, into the empty ``folder``, and
        return the path of its Wheel. Nothing is installed.

        For a file that the disk damaged (runtime_repair). Blocks until it
        is done. Raises HostError with what pip said when that did not work,
        and when this platform cannot do it.
        """
        raise HostError("ERROR: PiNozCam cannot download packages here")

    def runtime_roots(self) -> Tuple[str, ...]:
        """Directories a source checkout may keep static/bin + static/models
        in, for running without an installed runtime Wheel. () for none."""
        return ()


# The hooks a platform must implement, for conformance checks.
REQUIRED_HOOKS = (
    "printer_status", "pause_print", "resume_print", "cancel_print",
    "setting_get", "setting_set", "setting_remove", "settings_save",
    "camera_start", "camera_stop", "take_picture", "picture_info",
    "data_folder",
)
OPTIONAL_HOOKS = (
    "board_mark", "download_runtime", "instance_name", "plugin_version",
    "push_to_page", "picture_link", "push_ready", "push_send",
    "runtime_roots", "settings_exclusive",
)


def missing_capabilities(host) -> Tuple[str, ...]:
    """The required hooks `host` still inherits from Host, in order.

    The core checks this before it starts: a platform without one of these
    must not start detection that would later be unable to act.
    """
    cls = type(host)
    return tuple(name for name in REQUIRED_HOOKS
                 if getattr(cls, name, None) is getattr(Host, name))


def ask_printer(hook, is_job) -> None:
    """hook(is_job) for pause_print, resume_print or cancel_print; hook()
    when the platform left the argument out."""
    try:
        inspect.signature(hook).bind(is_job)
    except (TypeError, ValueError):
        hook()
    else:
        hook(is_job)


def printer_status_or_unknown(host, logger=None) -> PrinterStatus:
    """host.printer_status(), with a platform failure read as unknown.

    Only HostError becomes unknown: an alert must still go out when the
    platform cannot say what the printer is doing. CapabilityMissing and
    any other exception propagate -- a hook nobody wrote, or an adapter
    bug, is not a printer state.
    """
    try:
        return host.printer_status()
    except HostError as exc:
        if logger is not None:
            logger.warning("Printer status unavailable: %s", exc)
        return PrinterStatus(state=PrinterState.UNKNOWN, raw="unavailable")


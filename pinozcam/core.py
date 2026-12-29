"""Shared PiNozCam state and behavior for each printer platform."""

import os
import secrets
import threading
import time

from . import settings_schema as schema
from .channels import ChannelManager
from .confirm import ConfirmMixin
from .detect import DetectMixin
from .framebuffer import FrameBuffer
from .framestore import FrameStore
from .lifecycle import LifecycleMixin
from .mask import MASK_GRID, MaskMixin
from .notify import ActionTracker, NotifyMixin
from .settings import SettingsMixin
from .votes import Votes

# Lower bound of the per-process evidence id start (see evidence_seq).
EVIDENCE_ID_BASE = 1 << 31


class PinozcamCore(ConfirmMixin, MaskMixin, DetectMixin, NotifyMixin,
                   SettingsMixin, LifecycleMixin):
    """Allocate shared state; the platform supplies hooks and resources."""

    def __init__(self, resource_root):
        """Initialise state without touching the camera, printer or network."""
        self.lock = threading.Lock()
        # Never join a worker while holding the state lock it needs.
        self.thread_lock = threading.Lock()
        self.stop_event = threading.Event()
        # Linearise run retirement with printer actions under a dedicated lock.
        self.action_gate = threading.Lock()
        self.run_generation = 0
        self.ai_thread = None
        self.ai_starter = None
        # "A worker should exist at all" -- distinct from stop_event, which a
        # starter legitimately clears. The only thing the starter acts on.
        self.want_ai_running = False
        # Whether a starter is between "spawned" and "returned". NOT derived
        # from ai_starter.is_alive(): a starter that has decided to give up is
        # still alive for a moment, and in that window nobody would spawn.
        self.ai_starter_active = False
        # Which starter owns ai_starter_active, so one that is finishing
        # cannot clear the flag of the starter that replaced it.
        self.ai_starter_token = 0
        # Set once, by on_shutdown. The starter has to tell "this print
        # ended" from "the plugin is going away".
        self.shutting_down = threading.Event()

        # Mirror schema defaults until OctoPrint loads persisted settings.
        for _setting in schema.SETTINGS:
            if _setting.attr is None:
                continue
            _value = _setting.default
            if _setting.parse is not None:
                _value = _setting.parse(_value, None)
            elif _setting.kind is bool:
                _value = bool(_value)
            setattr(self, _setting.attr, _value)
        self.discord_bot = None
        # Mute applies to every channel and resets for each print.
        self.alerts_muted = False

        # Confirmation nonces are scoped, single-use and lock-protected.
        self.confirm_lock = threading.Lock()
        # Confirmed chat actions waiting for the printer to carry them out,
        # so the chat that asked hears the outcome, and which print each
        # is about (notify.py ActionTracker).
        self.action_tracker = ActionTracker()
        # Guard complete mask-retarget transactions; helpers may re-enter.
        self.mask_lock = threading.RLock()
        # One switch change at a time -- settings save, a chip click,
        # auto-off: the stored value, the runtime value, the board's control
        # file and the push to pages all belong to the same change, or a slow
        # request can publish a value a newer one already replaced.
        # Taken before mask_lock and lock.
        self._switch_lock = threading.RLock()
        # Every set-then-save of settings, ours and the platform side's,
        # one at a time, and the values a failed one still owes
        # (pinozcam/settings_store.py). After mask_lock, before lock.
        self.settings_write_lock = threading.RLock()
        self._settings_owed = {}
        self.confirm_tokens = {}
        self.confirm_scope = 0

        self.notify_met = False

        self.mask_image_data = '0' * (MASK_GRID * MASK_GRID)
        # Set when the Undetect Zone can no longer be trusted against the
        # current frame. Polled by the tab through /check -- a warning that
        # only reaches the log is one the user never sees. While set, the
        # mask is also NOT applied (mask.py): coordinates drawn on a
        # different camera would black out an arbitrary region of this one.
        self.mask_warning = None
        # Counted by the geometry watcher when the frame SOURCE or its
        # aspect moved -- a different camera as far as statistics are
        # concerned -- and the count the detection thread last reset for:
        # while they differ, it resets the ratio window and the evidence
        # rather than mixing two cameras' frames in one measurement
        # (MaskMixin.camera_changed).
        self.camera_changes = 0
        self._camera_changes_reset = 0
        # Coordinate system of the last SOURCE frame:
        # {source, detail, aspect, flipH, flipV, rotate90}.
        self.frame_geometry = None
        # The mask as it was BEFORE an automatic realignment, so a browser
        # echoing back its stale grid can be told apart from a redraw.
        # The zones that were realigned since the user drew one: an open page may
        # still have one of them. A flip and a rotation make 8 at most.
        self._masks_before_retarget = set()
        # A mask signature the platform could not save yet, and when to
        # try an unfinished reconciliation again (mask.py).
        self._mask_signature_unsaved = None
        self._mask_retry_at = None
        self.count = 0
        self.welcome_text = "PiNozCam connected"
        # Size of the drawn placeholder pictures (no camera, text). NOT the
        # model canvas: that is the backend's, taken from the model at
        # every daemon start (NozcamBackend.canvas). Frames, boxes, the
        # mask and evidence all stay in camera pixels whatever it is.
        self.proc_img_width = 640
        self.proc_img_height = 384
        self.font = None
        self.ai_running = False
        self.num_threads = 1
        self.ai_cpus = None
        self.backend = None
        self.backend_kind = None
        self.backend_error = None
        # Everything the browser can be shown: the newest analysed frame
        # as DATA (its picture, boxes normalised to 0..1, an increasing id),
        # the two it replaced, the shared JPEG cache, and the sampler's
        # most recent grab. Nothing is drawn or encoded until asked --
        # /check reports metadata, /frame.jpg encodes on demand -- and
        # there is ONE invalidate for the lot. See framestore.py.
        self.frames = FrameStore()
        # Active core input ownership, including platform outage recovery.
        # The live view uses it to avoid opening a competing camera reader.
        self.sampler_active = False
        self._active_picture_sink = None
        self._camera_lifecycle_lock = threading.RLock()
        # Bumped by a settings save (settings.py), but only when the value
        # of customSnapshotURL changes. This retires the current sink and
        # creates a new platform producer. This is distinct from the settings
        # generation that protects a detection decision's parameters.
        self._camera_source_generation = 0
        # Camera-outage watch (detect.py _camera_watch).
        self.camera_ok_at = time.monotonic()
        self.camera_alerted = False
        # The judged pictures of the Black Box (votes.py).
        self.ai_results = Votes()
        # Candidate frames waiting for the detector; see framebuffer.py.
        self.frame_buffer = FrameBuffer(
            capacity=self.frame_buffer_capacity,
            max_age=self.frame_buffer_max_age)
        # Seconds between samples. No zero/off value -- the sampler is the
        # detector's only frame source, and pausing is Enable AI's job.
        self.frame_sample_interval = 0.2
        self.last_elapsed_time = None
        # Alarming frames worth keeping a picture of, a min-heap keyed on
        # time (detect.py _push_evidence) so the cap evicts the OLDEST
        # entry once EVIDENCE_KEEP is exceeded.
        self.evidence = []
        # The /evidence/<id> id. It starts at a random point above 2**31 in
        # each process. If a restarted process began at 0 again, a tab with
        # the same list of ids would keep the pictures of the last print.
        # Above 2**31 it never meets an id of an older version, which
        # counted from 0.
        self.evidence_seq = EVIDENCE_ID_BASE + secrets.randbelow(
            EVIDENCE_ID_BASE)
        # Single-flight refresh for the between-print live view.
        self._live_snapshot_lock = threading.Lock()
        self._live_snapshot_thread = None
        # A frame is alarming when its raw detected area exceeds the Failure
        # Area Threshold; the criterion is the fraction of alarming frames in
        # the window.
        self.detect_started_at = None
        self.detect_frames = 0
        self.last_ratio = None
        # Edge-trigger notifications while the criterion remains true.
        self.criterion_met = False
        # Highest printer action already applied in the current episode.
        self.episode_action_level = 0
        self.notification_reach_to_max = False
        self.notifications_sent = 0
        # monotonic() of the last alert that actually reached someone, or
        # None. What notifyInterval is measured from.
        self.last_notify_at = None
        # Alerts of this episode in a row that no chat got. After
        # NOTIFY_ATTEMPTS of them the frames send no more; one more follows
        # after each pause (DetectMixin._alert_again).
        self.notify_attempts = 0
        # Pending alert IDs map to (print_serial, episode) of the print and
        # episode that sent them; a pause or stop of that print, or a reset
        # of its measurement, does not retire them.
        self.alerts_inflight = {}
        self.alert_seq = 0
        # Bumped by every settings save. A frame records it with its verdict
        # and re-checks before the printer is touched, so a decision made
        # under one parameter set is never executed under another.
        self.settings_generation = 0
        self.telegram_server_running = False
        # Declared here so teardown can check it unconditionally.
        # A TelegramBot, or None. It owns the telebot instance and the
        # polling thread; the plugin only says start, stop and send.
        self.telegram_bot = None
        # Why the Telegram chip is red, or None when it is not. Set by
        # telegram_verify, which runs after setup rather than gating it.
        self.telegram_error = None
        # The last check of the saved Discord pair; see _verify_channel.
        self.discord_error = None
        # True while the last message to the saved webhook did not arrive.
        self.webhook_failed = False
        # When its address or Send Picture was changed last. An older picture
        # does not go to it (DetectMixin._process_one_frame).
        self.webhook_changed_at = self.picture_link_changed_at = 0.0
        # ChannelManager decides when a channel is rebuilt. It has the
        # generation of each channel, the pending markers, the two locks and
        # the worker. This object supplies only what a channel is: how to
        # rebuild one, how to verify one, and the two halves of a welcome
        # (channels.py).
        self.channels = ChannelManager(
            get_logger=lambda: self._logger,
            shutting_down=self.shutting_down,
            setup=self._setup_channel,
            verify=self._verify_channel,
            welcome_image=self._welcome_image,
            welcome_send=self._welcome_send)
        # name -> (Queue, worker thread). One resident worker per medium, so
        # a slow Telegram cannot delay a Discord alert and a broken network
        # cannot accumulate threads. Created on first use.
        self.notify_queues = {}
        self.notify_queue_lock = threading.Lock()

        self.plugin_dir = os.fspath(resource_root)

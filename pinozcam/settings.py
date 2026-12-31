"""PiNozCam's own settings: reading, cleaning and applying a save.

Every value is read and stored through the settings hooks of
pinozcam/host.py (setting_get/set/remove, settings_save), keyed by the
settings_schema key, so the same code serves every platform. What stays
with the platform is how its settings page posts values and where they are
kept: it hands the posted values to save_settings() together with a
`store` callable that stores them its own way.
"""

import logging
import threading
import time
import uuid

from . import credentials
from . import settings_schema as schema
from .host import HostError
from .settings_store import SettingsStoreMixin

# Module loggers of the code (logging.getLogger(__name__) fallbacks), set
# with the platform's own plugin logger by apply_log_level().
CODE_LOGGERS = ("pinozcam", "octoprint_pinozcam")
# The level apply_log_level() last gave each logger, by logger name, in this
# process. A logger whose level is neither unset nor this one was set by
# someone else (OctoPrint's Logging page, logging.yaml) after us.
_LEVELS_SET = {}
_LEVELS_LOCK = threading.Lock()


class SettingsMixin(SettingsStoreMixin):
    """Mixed into the plugin class; see the module docstring."""

    NUMERIC_SETTINGS = schema.numeric()
    # Settings restricted to a few choices (schema `normalize`).
    NORMALIZED_SETTINGS = tuple(s for s in schema.SETTINGS
                                if s.normalize is not None)
    STRING_SETTINGS = schema.strings()
    WHITESPACE_FREE_SETTINGS = schema.whitespace_free()

    def _detection_fingerprint(self):
        """Return settings whose changes invalidate accumulated results."""
        return tuple(getattr(self, attr)
                     for attr in schema.resetting_attrs())

    def _detection_inputs(self):
        """Return every setting a detection step reads (schema `detection`).
        A save that leaves them all as they were -- Debug Logging, the chat
        channels, notification limits -- retires no frame and no cache."""
        return tuple(getattr(self, attr)
                     for attr in schema.detection_attrs())

    def _clean_setting_string(self, key, value):
        """Remove whitespace according to the setting's schema policy."""
        if key in self.WHITESPACE_FREE_SETTINGS:
            return "".join(value.split())
        return value.strip()

    def _sanitise_settings(self, data):
        """Coerce and clamp posted values before the platform stores them."""
        cleaned = dict(data)
        for key in self.STRING_SETTINGS:
            if key in cleaned and cleaned[key] is None:
                # Dropping null preserves the stored value; "" clears it.
                self._logger.warning(
                    "Ignoring null for %s; keeping the stored value", key)
                cleaned.pop(key)
            elif key in cleaned and not isinstance(cleaned[key], str):
                self._logger.warning(
                    "Coercing %s from %s to str", key,
                    type(cleaned[key]).__name__)
                cleaned[key] = str(cleaned[key])
            if key in cleaned and isinstance(cleaned[key], str):
                fixed = self._clean_setting_string(key, cleaned[key])
                if fixed != cleaned[key]:
                    self._logger.info("Removed whitespace from %s", key)
                cleaned[key] = fixed

        # Keep IDs as strings: Discord values can exceed JS integer precision.
        id_checks = {
            "telegramChatID": credentials.telegram_chat_id_error,
            "discordChannelID": credentials.discord_channel_id_error,
            "webhookURL": credentials.webhook_url_error,
        }
        for key, validate in id_checks.items():
            if key not in cleaned:
                continue
            problem = validate(cleaned[key])
            if problem:
                self._logger.warning(
                    "Ignoring invalid %s: %s", key, problem)
                cleaned.pop(key)
        # Validated before the generic clamp below, which would otherwise
        # turn an invalid value (0.6, 1.5, True) into a valid one.
        for setting in self.NORMALIZED_SETTINGS:
            key = setting.key
            if key not in cleaned:
                continue
            raw = cleaned[key]
            try:
                value = setting.normalize(raw, setting.default, legacy=False)
            except ValueError:
                self._logger.warning(
                    "Ignoring unusable value for %s: %r", key, raw)
                cleaned.pop(key)
                continue
            if float(raw) != value:
                # An old page's retired choice (CPU Cores Used 100%).
                self._logger.info(
                    "%s %r is no longer offered; saving %r", key, raw, value)
            cleaned[key] = value
        for key, (convert, low, high) in self.NUMERIC_SETTINGS.items():
            if key not in cleaned:
                continue
            try:
                value = convert(cleaned[key])
            except (TypeError, ValueError):
                self._logger.warning(
                    "Ignoring unusable value for %s: %r", key, cleaned[key])
                cleaned.pop(key)
                continue
            if value != value:                      # NaN
                self._logger.warning("Ignoring NaN for %s", key)
                cleaned.pop(key)
                continue
            cleaned[key] = min(high, max(low, value))
        return cleaned

    def save_settings(self, data, store):
        """Clean posted settings, have the platform store them, apply them.

        `store(cleaned)` is the platform's: it stores the cleaned values
        the way its settings page expects (OctoPrint's own on_settings_save
        merges them and writes config.yaml after the request), and may
        refresh whatever of its own depends on them. It is called under
        _switch_lock, mask_lock and settings_write_lock and must not call
        into the core. It must raise, if at all, before it stores anything:
        then nothing is applied and the exception propagates. So does a
        HostError from storing a value an earlier failed change still owes
        (pinozcam/settings_store.py), before store() is called.

        Afterwards the runtime values are published with one generation
        (and, where the old votes no longer count, with an empty window),
        the Undetect Zone is reconciled with the camera, and the switches
        are pushed to open pages. Corrections made here (a retired key
        removed, a client-posted signature put back, a stale zone echo
        refused) are setting_set/remove calls that the platform's own save
        of the posted values makes durable.
        """
        with self._switch_lock:
            with self.mask_lock:
                old_custom_snapshot_url = self.custom_snapshot_url

                data = self._sanitise_settings(data)
                for key in schema.SERVER_OWNED + ("maskSignature", "printerId"):
                    data.pop(key, None)

                previous_mask = self.mask_image_data
                debug_before = self.debug_logging
                with self.settings_write_lock:
                    posted_mask = self._store_posted(data, store)
                mask_redrawn = posted_mask != previous_mask
                (telegram_changed, discord_changed, detection_changed,
                 measurement_over) = self._publish_settings(
                    data, old_custom_snapshot_url, posted_mask)
                # Only a save that flips the switch overrides a level set
                # on OctoPrint's Logging page; any other save keeps it.
                flipped = self.debug_logging != debug_before
                self.apply_log_level(force=flipped)
                # The repeating-warning limits start over on a flip
                # (DetectMixin._debug_logging_flipped); a core without
                # the detection part has none.
                restart_limits = getattr(self, "_debug_logging_flipped", None)
                if flipped and restart_limits is not None:
                    restart_limits()
                # Names only: a value may be a token or an address.
                self._logger.info("Plugin settings saved (%s).",
                                  ", ".join(sorted(data)) or "nothing posted")
                # re-initialize the parameters
                self._thread_calculation()
                # Compute the signature after the platform selected the
                # effective camera (in store()).
                if mask_redrawn:
                    # A redrawn mask belongs to the frame shown by the editor.
                    self.mask_warning = None
                    self._masks_before_retarget.clear()
                    self._store_mask_signature(
                        dict(self.frame_geometry) if self.frame_geometry
                        else self._camera_signature())
                else:
                    self._sync_mask_signature()
            self.initialize_font()
            self.notification_reach_to_max = False
            if detection_changed:
                # Retire buffered and in-flight frames from the previous
                # settings. A save that changes no detection input (Debug
                # Logging, the chat channels) keeps them: they are as
                # valid as before. Bumped after the settings are applied:
                # the detector drops a frame it took before this bump
                # (DetectMixin._process_one_frame) and counts the first
                # one taken after it and after the reset below, if any.
                self.frame_buffer.bump_epoch()
                self.frames.invalidate()
            self._sync_picture_input()
            if measurement_over:
                # Again: a frame judged since the values were published may
                # have used a camera or a zone that was still being applied.
                self.reset_measurement()
                self._logger.info(
                    "Detection parameters changed; window and evidence reset, "
                    "warming up again.")
            # Rebuild only the channels this save changed, off the request
            # thread.
            self.start_channel_setup(telegram=telegram_changed,
                                     discord=discord_changed, welcome=True)
            self._push_switches()

    def _store_posted(self, data, store):
        """save_settings()'s part under settings_write_lock: settle what is
        owed, have the platform store the posted values, correct them.
        Returns the Undetect Zone to apply."""
        # Posted keys replace whatever is owed for them -- once the
        # platform has stored them, not before: if anything fails first,
        # they stay owed. If something else owed cannot be stored, the
        # platform's save of the posted values would write it as it is
        # now: the save fails instead.
        self._settle_owed(skip=data)
        previous_mask = self.mask_image_data
        posted_mask = data.get("maskImageData", previous_mask)
        if posted_mask != previous_mask \
                and posted_mask in self._masks_before_retarget:
            # Reject a stale editor echo after automatic mask realignment.
            # Before the platform stores it: it would be on the disk with the
            # signature of the new one.
            self._logger.info(
                "Ignoring an Undetect Zone echoed from a page that was "
                "loaded before the mask was realigned.")
            data["maskImageData"] = posted_mask = previous_mask
        store(data)
        self._replaced_owed(data)

        # The platform does not remove keys absent from current
        # defaults; a retired key left behind is retried next save.
        for retired_key in schema.RETIRED_KEYS:
            try:
                self.setting_remove(retired_key)
            except HostError as exc:
                self._logger.warning(
                    "Could not remove the retired setting %s: %s",
                    retired_key, exc)

        return posted_mask

    def _publish_settings(self, data, old_custom_snapshot_url,
                          posted_mask):
        """Parse the saved values and publish them all with one generation.

        Returns (telegram_changed, discord_changed, detection_changed,
        measurement_over). Under mask_lock. The settings generation moves,
        and the frame being judged is dropped, only when a detection input
        changed (the Undetect Zone, or a setting whose schema `detection`
        is True). measurement_over: the votes in the window were judged
        with other settings than the new ones (a schema `resets` setting,
        the zone, the camera), and the window was emptied.
        """
        # Parse into locals, then publish all values with one generation.
        new_enable_AI = schema.parse_bool(
            data.get("enableAI", self.enable_AI), self.enable_AI)
        new_debug_logging = schema.parse_bool(
            data.get("debugLogging", self.debug_logging), self.debug_logging)
        new_ai_backend = data.get("aiBackend", self.ai_backend)
        if new_ai_backend not in schema.BY_KEY["aiBackend"].choices:
            self._logger.warning(
                "Unknown aiBackend %r; keeping %r.",
                new_ai_backend, self.ai_backend)
            new_ai_backend = self.ai_backend
        new_enable_telegram = schema.parse_bool(
            data.get("enableTelegram", self.enable_telegram),
            self.enable_telegram)
        new_enable_discord = schema.parse_bool(
            data.get("enableDiscord", self.enable_discord),
            self.enable_discord)
        new_enable_webhook = schema.parse_bool(
            data.get("enableWebhook", self.enable_webhook),
            self.enable_webhook)
        new_webhook_picture = schema.parse_bool(
            data.get("webhookPicture", self.webhook_picture),
            self.webhook_picture)
        new_webhook_picture_link = schema.parse_bool(
            data.get("webhookPictureLink", self.webhook_picture_link),
            self.webhook_picture_link)
        new_action = int(data.get("action", self.action))
        new_ai_start_delay = int(data.get("aiStartDelay", self.ai_start_delay))
        new_img_sensitivity = float(data.get(
            "imgSensitivity", self.img_sensitivity))
        new_scores_threshold = float(data.get(
            "scoresThreshold", self.scores_threshold))
        new_max_count = int(data.get("maxCount", self.max_count))
        # The stored value, as load_settings() reads it.
        new_enable_max_failure_count_notification = self._coerce(
            schema.BY_KEY["enableMaxFailureCountNotification"],
            self.setting_get("enableMaxFailureCountNotification"))
        new_count_time = int(data.get("countTime", self.count_time))
        new_frame_buffer_max_age = int(data.get(
            "frameBufferMaxAge", self.frame_buffer_max_age))
        new_frame_buffer_capacity = int(data.get(
            "frameBufferCapacity", self.frame_buffer_capacity))
        new_cpu_speed_control = float(data.get(
            "cpuSpeedControl", self.cpu_speed_control))
        new_custom_snapshot_url = data.get(
            "customSnapshotURL", self.custom_snapshot_url)
        new_max_notification = int(data.get(
            "maxNotification", self.max_notification))
        new_notify_interval = int(data.get(
            "notifyInterval", self.notify_interval))
        new_detection_interval = max(0, int(
            data.get("detectionInterval", self.detection_interval)))
        new_failure_ratio = float(
            data.get("failureRatio", self.failure_ratio))
        # Stored in seconds; the UI and settings API use milliseconds.
        new_frame_sample_interval = min(1000, max(10, int(data.get(
            "frameSampleInterval",
            int(round(self.frame_sample_interval * 1000)))))) / 1000.0
        new_telegram_bot_token = data.get(
            "telegramBotToken", self.telegram_bot_token)
        new_telegram_chat_id = data.get("telegramChatID", self.telegram_chat_id)
        new_discord_bot_token = data.get("discordBotToken", self.discord_bot_token)
        new_discord_channel_id = data.get(
            "discordChannelID", self.discord_channel_id)
        new_webhook_url = data.get("webhookURL", self.webhook_url)
        credentials.hide_webhook_url(new_webhook_url)

        # Clamp server-side; img_sensitivity is a C++ divisor.
        new_img_sensitivity = min(1.0, max(1e-4, new_img_sensitivity))
        new_scores_threshold = min(1.0, max(0.0, new_scores_threshold))
        new_failure_ratio = min(1.0, max(0.01, new_failure_ratio))
        new_count_time = max(10, new_count_time)
        new_frame_buffer_max_age = max(4, min(16, new_frame_buffer_max_age))
        new_frame_buffer_capacity = max(2, min(16, new_frame_buffer_capacity))
        camera_source_changed = (
            new_custom_snapshot_url != old_custom_snapshot_url)
        # Values and generation must become visible atomically, and the
        # window of the old values must end with them: else a frame judged
        # in between would carry out the new action on the old votes. Under
        # action_gate, so an action decided under the old values has reached
        # the printer before the new ones are visible, or never does.
        with self.action_gate, self.lock:
            # What THIS save changes, against what is published right
            # now. Compared inside the lock: an overlapping save may
            # already have published, and a later comparison could take a
            # disable for "no change" and skip the revocation.
            telegram_changed = (
                new_telegram_bot_token != self.telegram_bot_token
                or new_telegram_chat_id != self.telegram_chat_id
                or new_enable_telegram != self.enable_telegram)
            discord_changed = (
                new_discord_bot_token != self.discord_bot_token
                or new_discord_channel_id != self.discord_channel_id
                or new_enable_discord != self.enable_discord)
            if (new_webhook_url != self.webhook_url
                    or new_enable_webhook != self.enable_webhook):
                self.webhook_failed = False
            detection_before = self._detection_inputs()
            judged_with = self._detection_fingerprint()
            mask_redrawn = posted_mask != self.mask_image_data
            self.mask_image_data = posted_mask
            self.enable_AI = new_enable_AI
            self.debug_logging = new_debug_logging
            self.ai_backend = new_ai_backend
            self.enable_telegram = new_enable_telegram
            self.enable_discord = new_enable_discord
            self.action = new_action
            self.ai_start_delay = new_ai_start_delay
            self.img_sensitivity = new_img_sensitivity
            self.scores_threshold = new_scores_threshold
            self.max_count = new_max_count
            self.enable_max_failure_count_notification = \
                new_enable_max_failure_count_notification
            self.count_time = new_count_time
            self.frame_buffer_max_age = new_frame_buffer_max_age
            self.frame_buffer_capacity = new_frame_buffer_capacity
            self.cpu_speed_control = new_cpu_speed_control
            self.custom_snapshot_url = new_custom_snapshot_url
            self.max_notification = new_max_notification
            self.notify_interval = new_notify_interval
            self.detection_interval = new_detection_interval
            self.failure_ratio = new_failure_ratio
            self.frame_sample_interval = new_frame_sample_interval
            self.telegram_bot_token = new_telegram_bot_token
            self.telegram_chat_id = new_telegram_chat_id
            self.discord_bot_token = new_discord_bot_token
            self.discord_channel_id = new_discord_channel_id
            self.enable_webhook = new_enable_webhook
            if (new_webhook_url != self.webhook_url
                    or new_webhook_picture != self.webhook_picture
                    or new_webhook_picture_link != self.webhook_picture_link):
                self.webhook_changed_at = time.monotonic()
            if new_webhook_picture_link != self.webhook_picture_link:
                self.picture_link_changed_at = time.monotonic()
            self.webhook_url = new_webhook_url
            self.webhook_picture = new_webhook_picture
            self.webhook_picture_link = new_webhook_picture_link
            # Rebuild the active source only when its URL changes.
            if camera_source_changed:
                self._camera_source_generation += 1
            detection_changed = (mask_redrawn or camera_source_changed
                                 or detection_before
                                 != self._detection_inputs())
            if detection_changed:
                self.settings_generation += 1
            measurement_over = (mask_redrawn or camera_source_changed
                                or judged_with
                                != self._detection_fingerprint())
            if measurement_over:
                self._restart_measurement()
            # Offers made under the old settings die in the transaction
            # that publishes the new ones; the rebuild is asynchronous.
            # So do outcomes owed to a chat under the old ones.
            if telegram_changed:
                self._revoke_confirms("telegram")
                self.action_tracker.retire_channel("telegram")
            if discord_changed:
                self._revoke_confirms("discord")
                self.action_tracker.retire_channel("discord")
        return (telegram_changed, discord_changed, detection_changed,
                measurement_over)

    def set_channel_enabled(self, channel, on):
        """Switch Telegram, Discord or the webhook on or off from its
        status chip.

        Only that switch: a full settings save also retires the frame
        buffer and re-runs camera setup, which a click on a chip must not.
        Returns False, changing nothing, when the platform could not save
        the switch. Raises HostError when it could not save it and could
        not put it back either (see _store_settings): not in effect, but
        not provably unchanged.
        """
        key, attr = {"telegram": ("enableTelegram", "enable_telegram"),
                     "discord": ("enableDiscord", "enable_discord"),
                     "webhook": ("enableWebhook", "enable_webhook")}[channel]
        on = bool(on)
        # The stored and the runtime value change together: an older click
        # finishing after a newer one must not leave them apart. Stored
        # first, so a switch the platform could not save is not in effect.
        with self._switch_lock:
            if not self._store_settings(
                    {key: on}, "the %s switch" % channel.capitalize()):
                return False
            with self.lock:
                changed = getattr(self, attr) != on
                setattr(self, attr, on)
                if changed:
                    self._revoke_confirms(channel)
                    self.action_tracker.retire_channel(channel)
                    if channel == "webhook":
                        self.webhook_failed = False
            # The webhook has nothing to set up.
            if changed and channel != "webhook":
                self.start_channel_setup(telegram=channel == "telegram",
                                         discord=channel == "discord",
                                         welcome=True)
            self._push_switches()
        if changed:
            self._logger.info("%s turned %s (status chip).",
                              channel.capitalize(), "on" if on else "off")
        return True

    def page_stamp(self):
        """When a reading for the page was taken, so that the page keeps the
        newest one. The clock of the day may be set back, so this is the
        other one. `boot` tells the page that it started again."""
        return {"at": time.monotonic(), "boot": self.frames.boot}

    def switch_state(self):
        """The switches a chip changes, stamped so a page keeps the newest:
        the time is taken BEFORE the values are read, so a reading that
        raced a change carries an older stamp than the push that change
        sends afterwards."""
        stamp = self.page_stamp()
        return dict(stamp, enabled={
            "telegram": bool(self.enable_telegram),
            "discord": bool(self.enable_discord),
            "webhook": bool(self.enable_webhook),
            "remote": schema.parse_bool(
                self.setting_get("enableRemote"), False)})

    def _push_switches(self):
        """Tell open pages the switches now (called at the end of each
        change, under _switch_lock, so pushes leave in change order)."""
        self.push_to_page("switches", self.switch_state())

    def _coerce(self, setting, raw):
        """Coerce one stored value, falling back on invalid input."""
        if setting.normalize is not None:
            # A stored value: an old one maps to a valid choice, an
            # unusable one gives the default. Never raises.
            return setting.normalize(raw, setting.default, legacy=True)
        if setting.parse is not None:
            if raw is None:
                # Unset: setting_get gives None for that, and a parser told
                # None keeps the attribute's current value -- nothing yet,
                # on the first load. The default is what an unset key means.
                raw = setting.default
            try:
                return setting.parse(raw, getattr(self, setting.attr, None))
            except (TypeError, ValueError):
                return setting.parse(setting.default, None)
        if setting.kind is bool:
            return schema.parse_bool(raw, setting.default)
        if setting.kind is str:
            value = setting.default if raw is None else str(raw)
            value = self._clean_setting_string(setting.key, value)
            if setting.choices and value not in setting.choices:
                self._logger.warning("Unknown %s %r; using %r.",
                                     setting.key, value, setting.default)
                return setting.default
            return value
        if setting.kind in (int, float):
            try:
                return setting.clamp(setting.kind(raw))
            except (TypeError, ValueError):
                return setting.default
        return setting.default if raw is None else raw

    def load_settings(self):
        """Mirror every declared setting onto its runtime attribute."""
        for setting in schema.SETTINGS:
            if setting.attr is None:
                continue
            setattr(self, setting.attr,
                    self._coerce(setting, self.setting_get(setting.key)))
        credentials.hide_webhook_url(self.webhook_url)
        self.apply_log_level()
        self._ensure_printer_id()

    def load_log_level(self):
        """Read Debug Logging alone and apply it.

        For the platform's startup, before the steps that come ahead of
        load_settings() (camera discovery) get to write anything. Best
        effort: a settings read that fails here keeps the current value;
        load_settings() reads every setting again and reports a failure.
        """
        setting = schema.BY_KEY["debugLogging"]
        try:
            self.debug_logging = self._coerce(
                setting, self.setting_get(setting.key))
        except Exception:                                  # noqa: BLE001
            pass
        self.apply_log_level()

    def apply_log_level(self, force=False):
        """Debug Logging on: everything (DEBUG). Off: warnings and errors.

        Off is the default, to spare the SD card: an INFO line per checked
        frame is about one line a second for the whole print. Set on the
        plugin's own logger and on the code's module loggers, so a save
        takes effect at once, without a restart.

        Priority between the switch and OctoPrint's Logging page:
          * the switch alone gates the high-rate lines -- the per-frame
            "scores=" line and the daemon's stderr -- whatever the logger
            level (detect.py, nozcam_backend.py);
          * the Logging page sets the level of everything else. A level it
            gave one of these loggers (live, or from logging.yaml at
            startup) is kept: a logger is changed here only while its level
            is unset or still the one this method last gave it;
          * except when the switch itself is flipped (`force`): that is an
            explicit request, and sets every one of these loggers.
        """
        level = logging.DEBUG if self.debug_logging else logging.WARNING
        loggers = [logging.getLogger(name) for name in CODE_LOGGERS]
        own = getattr(self, "_logger", None)
        if own is not None:
            loggers.append(own)
        with _LEVELS_LOCK:
            for logger in loggers:
                if not hasattr(logger, "setLevel"):
                    continue
                name = getattr(logger, "name", None)
                current = getattr(logger, "level", logging.NOTSET)
                ours = _LEVELS_SET.get(name)
                if (not force and current != logging.NOTSET
                        and current != ours):
                    continue
                logger.setLevel(level)
                _LEVELS_SET[name] = level

    def _ensure_printer_id(self):
        """This printer's identity: made on the first load ever, and again
        when the settings came from another board (a copied SD card, a
        restored backup). Else both printers would answer one press of a
        button in a Discord channel that they share."""
        if not self.printer_id:
            self._make_printer_id()
            return
        stored = self.setting_get("printerMachine") or ""
        mark = self.board_mark(stored, self.printer_id)
        if mark is None:
            self._logger.warning(
                "These settings were made on another board: this printer gets "
                "a new identity.")
            self._make_printer_id()
        elif mark != stored:
            try:
                self._store_settings({"printerMachine": mark})
            except HostError as exc:
                self._logger.error("%s", exc)

    def new_printer_id(self):
        """The user says that this board is another printer than the one in
        its settings, which were copied."""
        self._make_printer_id()
        # Its client answers for the id that it was started with.
        self.start_channel_setup(discord=True)

    def _make_printer_id(self):
        """Generated here and not declared as a default: a default would be
        the same on every installation, and the id is there to tell them apart.

        Saved immediately: if the process dies before the first settings
        save, the next start would mint a different id and every button in
        every message already sent would stop matching. When the platform
        cannot store or save it now, the id is still used: it is owed
        (pinozcam/settings_store.py), so the next save of any setting
        stores it first, and a reload before then keeps it.
        """
        with self.settings_write_lock, self.settings_exclusive():
            self.printer_id = (self._settings_owed.get("printerId")
                               or uuid.uuid4().hex)
            self._settings_owed["printerId"] = self.printer_id
            mark = self.board_mark("", self.printer_id)
            if mark != (self.setting_get("printerMachine") or ""):
                self._settings_owed["printerMachine"] = mark
            try:
                self._settle_owed()
                self.settings_save()
            except HostError as exc:
                self._logger.error(
                    "Could not save this printer's new identity yet (%s); "
                    "it is used now and saved with the next settings save.",
                    exc)
        self._logger.info(
            "Generated this printer's identity: %s. It tells this instance "
            "apart from others sharing a Discord channel; it is not a "
            "credential and authorises nothing.", self.printer_id)

"""OctoPrint's side of the settings: defaults, restricted paths, the save.

Reading, cleaning and applying the values is the core's
(pinozcam/settings.py); what is OctoPrint's is how the settings page posts
them and how they are stored.
"""

import copy
import time

import octoprint.plugin
from flask import has_request_context
from flask_login import current_user
from octoprint.access.permissions import Permissions

from pinozcam import settings_schema as schema

from .gateway import names

# The default Sensitivity up to 1.1.1, on every board: Medium.
_OLD_DEFAULT_LEVEL = {"scoresThreshold": 0.87, "imgSensitivity": 0.04,
                      "failureRatio": 0.05}
# On by default up to settings version 1. A user who entered one of these
# values had the channel on.
_CHANNELS = {"enableTelegram": ("telegramBotToken", "telegramChatID"),
             "enableDiscord": ("discordBotToken", "discordChannelID")}


class ConfigMixin:
    """Mixed into PinozcamPlugin; see the module docstring."""

    def get_settings_restricted_paths(self):
        """Restrict credentials and camera-derived secrets to admins."""
        return {"admin": schema.restricted()}

    def get_settings_defaults(self):
        """Every setting and its default, from settings_schema."""
        return schema.defaults()

    def get_settings_version(self):
        """1: the default Sensitivity depends on the board.
        2: Telegram and Discord are off by default.
        3: a new gateway has another name by default."""
        return 3

    def on_settings_migrate(self, target, current):
        """Keep what the user has when a default changes.

        OctoPrint stores a value only if it differs from the default, so the
        old default is not in config.yaml. A new installation has nothing
        stored: the new defaults apply.
        """
        stored = self._settings.get_all_data(
            merged=False, incl_defaults=False) or {}
        if current is None:
            self._keep_sensitivity(stored)
        if current is None or current < 2:
            for switch, secrets in _CHANNELS.items():
                if switch not in stored and any(map(stored.get, secrets)):
                    self._settings.set([switch], True)
        if stored.get("remoteWorkerUrl") and not stored.get("remoteWorkerName"):
            self._settings.set(
                ["remoteWorkerName"], names.gateway_name("", stored["remoteWorkerUrl"]))

    def _keep_sensitivity(self, stored):
        """Three values make a Sensitivity. One or two stored values mean
        that the user kept the old default of the others. Those are stored
        here where the default is Strict now; else the update would change a
        part of what the user set."""
        if not any(key in stored for key in _OLD_DEFAULT_LEVEL):
            return
        for key, value in _OLD_DEFAULT_LEVEL.items():
            if key not in stored:
                self._settings.set([key], value)

    def on_settings_load(self):
        """The stored settings as the settings page reads them, with every
        setting limited to a few choices (CPU Cores Used) normalized: a
        value saved by an older version (100%) is shown as the choice it
        now runs as (75%). Only the reply changes; the stored value is
        replaced by the next save."""
        data = octoprint.plugin.SettingsPlugin.on_settings_load(self)
        for setting in schema.SETTINGS:
            if setting.normalize is not None and setting.key in data:
                data[setting.key] = setting.normalize(
                    data[setting.key], setting.default, legacy=True)
        return data

    def on_settings_save(self, data):
        """Validate, persist and atomically publish posted settings.

        Under _switch_lock, like every other switch change, so the remote
        switch is handled in the same change.
        """
        data = self._without_hidden(data)
        with self._switch_lock:
            remote_was_on = self._settings.get_boolean(["enableRemote"])
            had_links = self.webhook_picture_link
            remote_form = self.remote_form()
            self.save_settings(data, self._store_posted_settings)
            if had_links and not self.webhook_picture_link:
                self.remote_forget_pictures()   # the user wants no link any more
            self.remote_settings_saved(remote_was_on, remote_form)
        # What was corrected since (_store_posted_settings has written the
        # rest). Writes nothing when nothing was.
        self._settings.save(trigger_event=True)

    def _without_hidden(self, data):
        """`data` without the settings that OctoPrint hides from this user.

        A page that got null for them can only post an empty value back.
        OctoPrint shows the "admin" paths of a plugin to every user with
        the SETTINGS permission (1.8 to 2.0), not to administrators alone:
        such a user sees the values and may change them. A save outside a
        request has no user.
        """
        if (not has_request_context()
                or current_user.has_permission(Permissions.SETTINGS)):
            return data
        hidden = [path[0]
                  for path in self.get_settings_restricted_paths()["admin"]]
        return {key: value for key, value in data.items()
                if key not in hidden}

    def _store_posted_settings(self, data):
        """save_settings()'s `store`: OctoPrint merges the cleaned values,
        and config.yaml has them before the detection uses them.

        A full disk makes the save fail. Then the old values are back: else a
        Save that showed an error would stop the next print, and a restart
        would undo it without a word."""
        # A provider plugin may have been enabled since startup. First: it
        # reads no setting, and when it fails nothing is merged yet, so
        # the stored and the runtime values cannot part.
        self.initialize_cameras()
        # One change for a lease renewal, which reads both under this lock:
        # the old start with the new time could be over already.
        with self.settings_exclusive(), self._remote_control_lock:
            before = copy.deepcopy(self._settings.get_all_data(
                merged=False, incl_defaults=False))
            try:
                octoprint.plugin.SettingsPlugin.on_settings_save(
                    self, self.remote_clock_restarted(data, time.time()))
                # The event makes the other open pages read the settings
                # again. OctoPrint's own save, which follows, sends it only
                # if it has something to write.
                self._settings.save(force=True, trigger_event=True)
            except BaseException:
                if before:
                    self._settings.set([], before)
                else:
                    self._settings.clean_all_data()
                raise

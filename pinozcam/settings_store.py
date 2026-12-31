"""Setting and saving PiNozCam's settings as one change.

A platform keeps every setting in one store and its save writes all of
them, so a value set for one change goes to disk with whichever save comes
next -- a save made for some other change included. Two rules follow, and
every core path that sets and saves settings keeps them by going through
_store_settings():

- One writer at a time (settings_write_lock). A change sets its values,
  saves, and when the save fails puts them back, all before any other
  writer saves; otherwise that writer's save would make a refused value
  durable.
- Nothing is left owed. A value that could not be put back after a failed
  save, or one that could not be stored yet (a new printer id), is owed:
  it is stored before the next save, and while it cannot be, nothing is
  saved.

Platform code that sets and saves settings of its own takes the same lock
and calls _settle_owed() first. The lock comes after _switch_lock and
mask_lock and before lock; nothing that holds it takes any of the others.
A platform's own save (of other plugins, of the platform's settings page)
does not go through here: settings_exclusive() of the host, taken directly
after the lock, keeps it away from the set and the save.
"""

from .host import HostError


class SettingsStoreMixin:
    """Mixed into the plugin class; see the module docstring.

    Needs settings_write_lock (an RLock) and _settings_owed (a dict).
    """

    def _put_setting(self, key, value):
        """Store one value; None means unset."""
        if value is None:
            self.setting_remove(key)
        else:
            self.setting_set(key, value)

    def _settle_owed(self, skip=()):
        """Store every owed value, before a save. HostError propagates when
        one still cannot be stored: the save must not go ahead then. Call
        it holding settings_write_lock.

        Owed keys in `skip` are about to be replaced by the caller and are
        not stored here, but they stay owed: only the caller knows when
        its replacement has succeeded, and clears them then
        (_replaced_owed). Until then a failure anywhere -- here, in the
        caller's own preparation, in its save -- leaves them owed.
        """
        for key, value in list(self._settings_owed.items()):
            if key in skip:
                continue
            self._put_setting(key, value)
            del self._settings_owed[key]

    def _replaced_owed(self, keys):
        """The caller's values for `keys` are now stored in their place:
        what was owed for them is no longer owed."""
        for key in keys:
            self._settings_owed.pop(key, None)

    def _store_settings(self, values, what=None):
        """Store and save `values` (setting key -> value) as one change.

        Returns True when saved, False when the platform could not save
        (HostError) and every key is back as it was. When a key could not
        be put back either, it is owed (see the module docstring) and
        HostError is raised: the change is not in effect, but what is
        stored is not yet what was saved, so it cannot be called
        unchanged. Anything else -- a bug, a missing hook, while saving or
        while putting back -- propagates, after the same undo.
        """
        what = what or ", ".join(values)
        with self.settings_write_lock, self.settings_exclusive():
            try:
                # An owed key this change replaces is put back to its owed
                # value if this change fails too.
                before = dict(
                    (key, self._settings_owed[key]) if key in self._settings_owed
                    else (key, self.setting_get(key)) for key in values)
            except HostError as exc:
                self._logger.error("Could not save %s: %s", what, exc)
                return False
            try:
                self._settle_owed(skip=values)
            except HostError as exc:
                self._logger.error(
                    "Could not save %s: an earlier change could not be put "
                    "back yet (%s).", what, exc)
                return False
            try:
                for key, value in values.items():
                    self.setting_set(key, value)
                self.settings_save()
            except BaseException as exc:
                unrestored = self._undo_settings(before)
                if not isinstance(exc, HostError):
                    raise
                if unrestored:
                    raise HostError(
                        "Could not save %s, nor put %s back; it is put back "
                        "before the next save." % (what, ", ".join(unrestored))
                    ) from exc
                self._logger.error("Could not save %s: %s", what, exc)
                return False
            self._replaced_owed(values)
            return True

    def _undo_settings(self, before):
        """Put each key back after a failed save. Returns the keys that
        could not be (HostError); they are owed. Anything else propagates,
        with that key and every one not yet tried owed."""
        unrestored = []
        pending = list(before.items())
        while pending:
            key, value = pending[0]
            try:
                self._put_setting(key, value)
            except HostError:
                self._settings_owed[key] = value
                unrestored.append(key)
                self._logger.exception("Could not put the %s setting back.",
                                       key)
            except BaseException:
                self._settings_owed.update(pending)
                raise
            pending.pop(0)
        return unrestored

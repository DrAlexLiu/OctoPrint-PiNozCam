"""What remote access needs from OctoPrint itself.

RemoteAccessMixin remembers the port OctoPrint serves on, reads OctoPrint's
autologinLocal setting and refuses a request that is not an administrator's.
Remote access itself is in remote_fixed.py and gateway/. remote_fixed.py and
api.py use this mixin.
"""

import json

from flask import Response
from octoprint.access.permissions import Permissions


class RemoteAccessMixin:
    """Mixed into PinozcamPlugin; see the module docstring."""

    remote_port = 5000

    def on_startup(self, host, port):
        """Remember the port OctoPrint is really serving on."""
        self.remote_port = int(port)

    def remote_autologin_local(self):
        """True when OctoPrint would log a 'local' visitor in automatically."""
        try:
            return bool(self._settings.global_get_boolean(["accessControl", "autologinLocal"]))
        except Exception:  # noqa: BLE001
            return True  # unknown: refuse rather than risk it

    def _remote_admin_only(self):
        try:
            if Permissions.ADMIN.can():
                return None
        except Exception:  # noqa: BLE001
            pass
        return Response(
            json.dumps({"ok": False, "message": "administrator only"}),
            status=403,
            mimetype="application/json",
        )

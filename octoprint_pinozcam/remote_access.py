"""What remote access needs from OctoPrint itself.

RemoteAccessMixin remembers the port OctoPrint serves on, reads OctoPrint's
autologinLocal setting and refuses a request that is not an administrator's.
Remote access itself is in remote_fixed.py and gateway/. remote_fixed.py and
api.py use this mixin.
"""

import json
import socket

from flask import Response
from octoprint.access.permissions import Permissions


class RemoteAccessMixin:
    """Mixed into PinozcamPlugin; see the module docstring."""

    remote_port = 5000
    remote_host = "127.0.0.1"

    def on_startup(self, host, port):
        """Remember where OctoPrint is really serving: on 127.0.0.1, or only on
        one address of this computer (server.host)."""
        self.remote_port, self.remote_host = int(port), "127.0.0.1"
        if host == "::":
            try:  # both kinds of address, or with --ipv6 only that one
                socket.create_connection(("127.0.0.1", self.remote_port), 2).close()
            except OSError:
                self.remote_host = "::1"
        elif host not in (None, "", "0.0.0.0", "localhost"):
            self.remote_host = host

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

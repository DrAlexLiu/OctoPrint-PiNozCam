"""The link to the picture of an alert (Host.picture_link), for messages to a
phone: it goes through the gateway of remote access and opens this one picture
for a limited time. The pictures and the links are in gateway/pictures.py; the
board serves them (gateway/board.py picture_request).
"""

import os
import threading
import time

from .gateway import pictures

DIAL_AGAIN_SECONDS = 3600  # not more often than this (_remote_link_is_older)


class RemotePicturesMixin:
    """Part of FixedRemoteMixin (remote_fixed.py)."""

    _remote_picture_store = None
    _remote_dialled_again = None  # when: time.monotonic()

    def _remote_pictures(self):
        if self._remote_picture_store is None:
            self._remote_picture_store = pictures.Store(
                os.path.join(self._remote_gateway_dir(), pictures.FOLDER)
            )
        return self._remote_picture_store

    def picture_link(self, jpeg_bytes):
        """An address that opens this JPEG for pictures.SECONDS without a
        login, or None: Send Picture Link or remote access is off, this printer
        is not on a gateway, the gateway is too old for links, or the picture is
        too large. Never raises: the message then goes without a link."""
        try:
            return self._remote_picture_link(jpeg_bytes)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("No link to the picture: %s", type(exc).__name__)
            return None

    def _remote_picture_link(self, jpeg):
        session = self._settings.get(["remoteSession"])
        if (
            not session
            or not self._settings.get_boolean(["enableRemote"])
            or not self._remote_registered()
        ):
            return None
        config = self._remote_gateway().board_config()
        if config is None:
            return None
        build = self._remote_gateway_build(config["origin"])
        if build < pictures.BUILD:
            if build:
                self._remote_link_is_older()
            return None
        store = self._remote_pictures()
        kept = store.add(jpeg)
        if kept is None:
            return None
        if self._settings.get(["remoteSession"]) != session or not self.webhook_picture_link:
            # Remote access or Send Picture Link went off since: all links have ended. If one goes
            # off after this look, remote_forget_pictures finds this picture.
            store.remove(*kept)
            return None
        return pictures.link(config, *kept)

    def _remote_gateway_build(self, origin):
        """The build of the gateway at `origin` as it said it to the board on
        its last link (clients.json), or 0."""
        gateway = (self._remote_board_state() or {}).get("gateway") or {}
        build = gateway.get("build")
        return build if type(build) is int and gateway.get("origin") == origin else 0

    def _remote_link_is_older(self):
        """The gateway said an older build when the board dialled. If it was
        updated since, one of Cloudflare's servers still had the old one then:
        dial again, for the next message. Not on this thread, which sends an
        alert."""
        last, now = self._remote_dialled_again, time.monotonic()
        if self._settings.get_int(["remoteGatewayBuild"]) < pictures.BUILD or (
            last is not None and now - last < DIAL_AGAIN_SECONDS
        ):
            return
        self._remote_dialled_again = now
        self._logger.info("Remote access: the gateway was updated; the board connects again.")
        threading.Thread(
            target=self._remote_gateway().dial_again, name="pinozcam-remote-dial", daemon=True
        ).start()

    def remote_forget_pictures(self):
        """Delete the kept pictures, which ends every link at once. Never
        raises: the switch-off that asks for it must go on."""
        try:
            left = self._remote_pictures().clear()
        except Exception as exc:  # noqa: BLE001
            left = type(exc).__name__
        if left:
            self._logger.error(
                "Remote access: the kept pictures of alerts could not be deleted (%s); their "
                "links end after %d hours at the latest.",
                left,
                pictures.SECONDS // 3600,
            )

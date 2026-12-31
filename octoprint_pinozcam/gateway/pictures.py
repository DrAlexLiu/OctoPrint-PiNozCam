"""The pictures of the last alerts, each behind a link that ends by itself.

    https://<gateway>/<printer>/__pinozcam_picture/<id>.<end>.<signature>.jpg

A printer with a gateway of its own has it without /<printer>.

A phone notification needs an address for its picture, and nobody can log in
there, so the address carries the right itself: it opens this one picture until
<end> and nothing else. The plugin keeps the picture and makes the link
(remote_pictures.py). The Worker checks the link (worker/src/picture.ts);
board.py checks it again and sends the file. The printer and its credential
version are signed too, so a new gateway password ends every link. When remote
access goes off, the plugin deletes the pictures.

Files, because the plugin and board.py are two programs, and because a link
must outlive a restart of OctoPrint. At most KEEP small files, written once for
an alert, do not wear an SD card; memory is short on a board with 512 MB.

Standard library only: board.py loads this file by its path.
"""

import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time

PATH = "/__pinozcam_picture/"
FOLDER = "pictures"  # in the board's run dir
BUILD = 12  # the first Worker that knows these links
# From an alert in the evening to the look at the phone in the morning. The
# Worker takes no later end (constants.ts PICTURE_MAX_S).
SECONDS = 16 * 3600
CLOCK_SLACK = 600
KEEP = 10
MAX_BYTES = 256 * 1024
# Requests a minute, of one link and of all together: 60 pictures are at most
# 2 Mbit/s of the home's upload. The Worker counts too, but each of Cloudflare's
# servers alone.
PER_MINUTE = 30
ALL_PER_MINUTE = 60

JPEG_START = b"\xff\xd8\xff"
LINK = re.compile(
    re.escape(PATH) + r"([0-9a-f]{32})\.([1-9][0-9]{9,11})\.([A-Za-z0-9_-]{43})\.jpg\Z"
)
FILE = re.compile(r"([0-9a-f]{32})\.([1-9][0-9]{9,11})\.jpg\Z")


def sign(key, printer, cred_version, ident, end):
    """The signature of a link; worker/src/records.ts pictureSignature makes the same."""
    message = "pzpicture.v1.%s.%d.%s.%s" % (printer, cred_version, ident, end)
    mac = hmac.new(key.encode(), message.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def link(config, ident, end):
    """The address of a kept picture. `config`: the object of gateway.json."""
    printer = config["printer"]
    signature = sign(config["boardKey"], printer, config["credVersion"], ident, end)
    place = config["origin"] + ("" if config.get("root") else "/" + printer)
    return "%s%s%s.%s.%s.jpg" % (place, PATH, ident, end, signature)


class Store(object):
    """The kept pictures in one folder. The plugin adds and clears; the board
    answers requests and deletes what has ended."""

    def __init__(self, folder):
        self.folder = folder
        self._lock = threading.Lock()
        self._last = None  # (digest, id, end) of the newest picture
        self._minute, self._asked = 0, {}

    def _file(self, ident, end):
        return os.path.join(self.folder, "%s.%s.jpg" % (ident, end))

    def add(self, jpeg, now=None):
        """Keep a picture. Returns (id, end), or None if it is no JPEG or too
        large. The same picture again (an alert that is sent once more, or to
        another channel) keeps its link. Raises OSError if the disk fails."""
        if not isinstance(jpeg, bytes) or not jpeg.startswith(JPEG_START):
            return None
        if len(jpeg) > MAX_BYTES:
            return None
        now = time.time() if now is None else now
        digest = hashlib.sha256(jpeg).digest()
        with self._lock:
            if self._last is not None and self._last[0] == digest:
                _, ident, end = self._last
                left = int(end) - now
                if SECONDS / 2 < left <= SECONDS and os.path.isfile(self._file(ident, end)):
                    return ident, end
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
            ident, end = secrets.token_hex(16), str(int(now) + SECONDS)
            path = self._file(ident, end)
            # The final name at once: nobody knows it before this returns.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(jpeg)
            except OSError:
                self._unlink(path)
                raise
            self._last = digest, ident, end
        self.prune(now)
        return ident, end

    def answer(self, path, key, printer, cred_version, now=None):
        """(status, picture) for a request: 200 and the JPEG, or 404, 410 (it
        has ended) or 429 and None."""
        now = time.time() if now is None else now
        m = LINK.match(path if isinstance(path, str) else "")
        if m is None:
            return 404, None
        ident, end, signature = m.groups()
        if not hmac.compare_digest(signature, sign(key, printer, cred_version, ident, end)):
            return 404, None
        if self._often(ident, now):
            return 429, None
        if int(end) <= now:
            return 410, None
        try:
            with open(self._file(ident, end), "rb") as fh:
                jpeg = fh.read(MAX_BYTES + 1)
        except OSError:
            return 404, None
        # A board without power may have left half a file.
        if len(jpeg) > MAX_BYTES or not jpeg.startswith(JPEG_START):
            return 404, None
        return 200, jpeg

    def _often(self, ident, now):
        with self._lock:
            if self._minute != int(now // 60):
                self._minute, self._asked = int(now // 60), {}
            self._asked[ident] = self._asked.get(ident, 0) + 1
            return self._asked[ident] > PER_MINUTE or sum(self._asked.values()) > ALL_PER_MINUTE

    def remove(self, ident, end):
        self._unlink(self._file(ident, end))

    def clear(self):
        """Delete every picture: all links end. Returns how many are left,
        which is 0 unless the disk fails."""
        with self._lock:
            self._last = None
            for name in self._names():
                self._unlink(os.path.join(self.folder, name))
            return len(self._names())

    def prune(self, now=None):
        """Delete what has ended and what is more than KEEP."""
        now = time.time() if now is None else now
        kept = []
        for name in self._names():
            m = FILE.match(name)
            if m and now < int(m.group(2)) <= now + SECONDS + CLOCK_SLACK:
                kept.append((int(m.group(2)), name))
            else:
                self._unlink(os.path.join(self.folder, name))
        for _, name in sorted(kept)[:-KEEP]:
            self._unlink(os.path.join(self.folder, name))

    def _names(self):
        try:
            return os.listdir(self.folder)
        except OSError:
            return []

    @staticmethod
    def _unlink(path):
        try:
            os.unlink(path)
        except OSError:
            pass

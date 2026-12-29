"""Rockchip's librknnrt.so, downloaded by a board that has none.

The Rockchip NPU works only through this library of Rockchip's. Most board
images have it; where it is missing, or too old for our models, the board
downloads the official file from Rockchip's own repository. setup.py does it
while the plugin is installed on the board (INSTALLED). Only if that failed,
the plugin does it at its start, into its data folder. PiNozCam does not
ship, mirror or commit the file, and never writes into a system folder.
nozcam_backend decides which library the NPU daemon gets.

Standard library only: setup.py loads this file before anything is installed.
"""

import glob
import hashlib
import http.client
import mmap
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

LIBRARY = "librknnrt.so"
# The version our .rknn models are made with, from the commit that Rockchip
# tagged v2.3.2. Change all five values together.
VERSION = (2, 3, 2)
COMMIT = "42aa1d426c0a9e0869b6374edba009f7208a1926"
URL = ("https://raw.githubusercontent.com/airockchip/rknn-toolkit2/" + COMMIT
       + "/rknpu2/runtime/Linux/librknn_api/aarch64/" + LIBRARY)
SIZE = 7726232
SHA256 = "d31fc19c85b85f6091b2bd0f6af9d962d5264a4e410bfb536402ec92bac738e8"

# Where setup.py puts the library: beside this file, in the installed plugin.
INSTALLED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rknn")

# Seconds before the next try after a failed one: a printer often starts
# before its Wi-Fi does, and a board without internet must not try all day.
RETRY_AFTER = (60, 600, 3600, 86400)
# Longest silence of the server, and longest whole download, in seconds.
SILENCE_LIMIT = 30
DOWNLOAD_LIMIT = 1800

_VERSION_TEXT = re.compile(rb"librknnrt version: (\d+)\.(\d+)\.(\d+)")
_versions = {}
_intact = {}


def version_of(path):
    """The version a librknnrt.so names in its own text, as (2, 3, 2), or
    None. A file is read once, until it changes."""
    try:
        stat = os.stat(path)
        key = (path, stat.st_size, stat.st_mtime_ns)
        if key not in _versions:
            with open(path, "rb") as handle, mmap.mmap(
                    handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
                found = _VERSION_TEXT.search(data)
                _versions[key] = found and tuple(map(int, found.groups()))
        return _versions[key]
    except (OSError, ValueError):
        return None


def needed(own):
    """Whether a board needs the download: ``own``, the path of its own
    library, is None or names a version older than our models'."""
    if own is None:
        return True
    version = version_of(own)
    return version is not None and version < VERSION


def _digest(path):
    """The SHA256 of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def complete(folder):
    """Whether our library is in ``folder``, undamaged. The file is read once
    in each process, until it changes: the disk can damage it later than
    RknnLibrary.download checked it, and the size stays the same."""
    path = os.path.join(folder, LIBRARY)
    try:
        stat = os.stat(path)
        if stat.st_size != SIZE:
            return False
        key = (path, stat.st_size, stat.st_mtime_ns, stat.st_ino)
        if key not in _intact:
            _intact[key] = _digest(path) == SHA256
        return _intact[key]
    except OSError:
        return False


def version_text(version):
    """(2, 3, 2) as "2.3.2"; None as "of unknown version"."""
    return ".".join(map(str, version)) if version else "of unknown version"


class DownloadFailed(Exception):
    """Why a download gave no usable file, in words for the user."""


class RknnLibrary:
    """The downloaded library in ``folder``, and the thread that gets it.

    ``stopping`` is the plugin's shutdown event.
    """

    def __init__(self, folder, logger, stopping):
        self.folder = folder
        self.path = os.path.join(folder, LIBRARY)
        # One line for the user while the library is on its way or could not
        # be downloaded; None otherwise.
        self.problem = None
        self._logger = logger
        self._stopping = stopping
        self._lock = threading.Lock()
        self._thread = None
        self._remove_leftovers()

    def _remove_leftovers(self):
        """Delete the temporary files of killed downloads.

        Only by age: another process may be downloading into this folder. It
        writes to its file all the time and stops after DOWNLOAD_LIMIT.
        """
        for part in glob.glob(glob.escape(self.path) + "*.part"):
            try:
                if time.time() - os.stat(part).st_mtime > DOWNLOAD_LIMIT:
                    os.unlink(part)
            except OSError:
                continue

    def present(self):
        """True when the downloaded library is there."""
        return complete(self.folder)

    def fetch(self, wanted):
        """Download in the background while ``wanted()``; returns at once.
        Does nothing while an earlier call is still at it."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self.problem = (
                "PiNozCam is downloading the Rockchip NPU library (%s) from "
                "Rockchip. The NPU is not used until then." % LIBRARY)
            self._thread = threading.Thread(
                target=self._run, args=(wanted,), daemon=True,
                name="pinozcam-rknn-library")
            self._thread.start()

    def _run(self, wanted):
        """Try until the library is there or no longer wanted."""
        failures = 0
        try:
            while not self._stopping.is_set() and wanted():
                self._logger.info("Downloading %s %s from %s", LIBRARY,
                                  version_text(VERSION), URL)
                try:
                    self.download()
                except DownloadFailed as exc:
                    if self._stopping.is_set():
                        return
                    self.problem = (
                        "The Rockchip NPU library (%s) could not be "
                        "downloaded: %s. The NPU is not used; PiNozCam tries "
                        "again later." % (LIBRARY, exc))
                    # The user reads it once; the later tries only add lines.
                    (self._logger.info if failures else
                     self._logger.warning)("%s", self.problem)
                    delay = RETRY_AFTER[min(failures, len(RETRY_AFTER) - 1)]
                    failures += 1
                    self._stopping.wait(delay)
                else:
                    self._logger.warning(
                        "Rockchip NPU library %s downloaded from Rockchip to "
                        "%s. The NPU is used the next time detection starts.",
                        version_text(VERSION), self.path)
                    break
            self.problem = None
        except Exception:                                  # noqa: BLE001
            self.problem = None
            self._logger.exception("The download of %s stopped.", LIBRARY)

    def download(self):
        """Get, check and store the library, or raise DownloadFailed.

        The file has another name until its size and checksum are right and
        it is on the disk, so neither a broken download nor a power cut
        leaves a file that present() accepts. That name is this download's
        own: another process may be downloading into the same folder.
        """
        digest, size = hashlib.sha256(), 0
        end = time.monotonic() + DOWNLOAD_LIMIT
        try:
            os.makedirs(self.folder, exist_ok=True)
            handle, part = tempfile.mkstemp(
                prefix=LIBRARY + ".", suffix=".part", dir=self.folder)
        except OSError as exc:
            raise DownloadFailed("cannot write to %s (%s)" % (
                self.folder, exc.strerror or exc)) from exc
        try:
            with os.fdopen(handle, "wb") as out:
                request = urllib.request.Request(
                    URL, headers={"User-Agent": "PiNozCam"})
                with urllib.request.urlopen(
                        request, timeout=SILENCE_LIMIT) as reply:
                    while size <= SIZE:
                        block = reply.read(65536)
                        if not block:
                            break
                        if self._stopping.is_set():
                            raise DownloadFailed("PiNozCam is stopping")
                        if time.monotonic() > end:
                            raise DownloadFailed("the connection is too slow")
                        size += len(block)
                        digest.update(block)
                        out.write(block)
                if size < SIZE:
                    raise DownloadFailed("the connection ended after %d of "
                                         "%d bytes" % (size, SIZE))
                if size != SIZE or digest.hexdigest() != SHA256:
                    raise DownloadFailed("the file is not the one that "
                                         "Rockchip published (wrong checksum)")
                out.flush()
                os.fsync(out.fileno())
            os.chmod(part, 0o644)
            os.replace(part, self.path)
            # Read here, in the background, so that nobody waits for it later.
            complete(self.folder)
        except (OSError, http.client.HTTPException) as exc:
            if (isinstance(exc, urllib.error.URLError)
                    and not isinstance(exc, urllib.error.HTTPError)):
                raise DownloadFailed("no connection to %s (%s)" % (
                    urllib.parse.urlsplit(URL).hostname,
                    exc.reason)) from exc
            raise DownloadFailed(str(exc) or type(exc).__name__) from exc
        finally:
            try:
                os.unlink(part)
            except OSError:
                pass

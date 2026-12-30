"""The AI program and its models: are they still as they were installed?

An SD card can damage a file years after its installation. A wrong byte in a
model gives wrong results without an error, and installing the plugin again
does not replace the runtime package: for pip it is still there. So each start
compares the files of the runtime with the checksums that its Wheel brought
(RECORD), and a damaged file is never run. The platform downloads that Wheel
again from where it came from (Host.download_runtime), and each file that is
not as the Wheel has it is replaced, one by one.

Nothing is removed first, and a good file is never touched: a Wheel that has
other content for one is not taken. A new file takes the place of the damaged
one only when all of it is on the disk and correct. So a power cut or a failed
download leaves the board as it was: the good files go on working, and the
next start finds the damaged ones again.

nozcam_backend asks reason() before it runs a file. Nothing here blocks the
start of the platform: the work is done on a thread.
"""

import base64
import contextlib
import csv
import glob
import hashlib
import io
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
import zlib

from .credentials import redact
from .host import HostError

# The folders of a runtime package whose files are checked.
FOLDERS = ("bin", "models")
# Seconds before the next try after the server could not be reached: a printer
# often starts before its Wi-Fi does. Then only the next start tries again.
RETRY_AFTER = (60, 600, 3600, 21600)
# Free space for a repair, as a multiple of the files that are checked: the
# download and the new files.
SPACE = 2
# The name of a new file until it is complete, and the seconds after which
# such a file is one that a power cut left behind.
NEW, LEFT_BEHIND = (".pinozcam-", ".new"), 3600

# What pip says when the server cannot be reached or does not answer now. With
# no answer from PyPI it can also say no more than that it finds no version.
_NO_SERVER = re.compile(
    r"Max retries exceeded|NameResolution|name resolution|Name or service not"
    r"|NewConnectionError|ConnectionError|Connection (?:refused|reset|broken|aborted)"
    r"|timed out|ReadTimeout|ConnectTimeout|unreachable|IncompleteRead"
    r"|ProtocolError|SSLError|HTTP error (?:403|408|429|5\d\d)"
    r"|from versions: none", re.I)
_NO_SPACE = re.compile(r"No space left|Errno 28\b|[Dd]isk quota")
_NO_ACCESS = re.compile(r"Read-only file system|Permission denied|Errno (?:1|13|30)\b")

_GUIDE = 'Read "When the AI model is damaged" in the installation guide.'
_WORN_OUT = ("The new files are damaged too. The SD card or the disk can be "
             "worn out.")
_OTHER = "The download is not the package that this board uses. " + _GUIDE


class _Failed(Exception):
    """Why a repair did not work, in words for the user. ``again``: the same
    can work later."""

    def __init__(self, text, again=False):
        super().__init__(text)
        self.again = again


# ---- RECORD ----------------------------------------------------------------------

def _rows(handle):
    """The lines of a RECORD that have its three fields."""
    return [row for row in csv.reader(handle) if len(row) == 3]


def _checksum(row):
    """The SHA256 in one line of a RECORD, or None."""
    if not row[1].startswith("sha256="):
        return None
    text = row[1][len("sha256="):]
    try:
        digest = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).hex()
    except ValueError:
        return None
    return digest if len(digest) == 64 else None


def _read_rows(path):
    """The lines of an installed RECORD; none when it cannot be read."""
    try:
        with open(path, encoding="utf-8", errors="replace", newline="") as handle:
            return _rows(handle)
    except (OSError, ValueError, csv.Error):
        return []


# ---- files -----------------------------------------------------------------------

def _digest(source):
    """The SHA256 of what an open file still holds."""
    digest = hashlib.sha256()
    for block in iter(lambda: source.read(1 << 20), b""):
        digest.update(block)
    return digest.hexdigest()


def _put(target, source, digest):
    """Make the file ``target`` from the open file ``source``: all of it, with
    this SHA256 when the disk gives it back, or not at all."""
    folder = os.path.dirname(target)
    os.makedirs(folder, exist_ok=True)
    mode = 0o644                                # and what the old one had
    with contextlib.suppress(OSError):
        mode |= os.stat(target).st_mode & 0o777
    handle, new = tempfile.mkstemp(prefix=NEW[0], suffix=NEW[1], dir=folder)
    try:
        with open(handle, "w+b") as file:
            shutil.copyfileobj(source, file, 1 << 20)
            file.flush()
            os.fsync(file.fileno())
            if hasattr(os, "posix_fadvise"):
                # So the next lines read the disk and not the memory.
                os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            file.seek(0)
            if _digest(file) != digest:
                raise _Failed(_WORN_OUT)
        os.chmod(new, mode)
        os.replace(new, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(new)
        raise


def _free(folder):
    """The free bytes of the disk that ``folder`` is on."""
    while folder and not os.path.isdir(folder):
        folder = os.path.dirname(folder)
    return shutil.disk_usage(folder).free


class RuntimeRepair:
    """Checks each runtime package that is used, and repairs it.

    ``download(folder)`` is Host.download_runtime. ``changed()`` is called on
    the thread of a package when a file is found damaged and when all are good
    again. ``data_folder()`` is the folder of this instance; the download goes
    there. ``stopping`` is the shutdown event.
    """

    def __init__(self, download, changed, data_folder, logger, stopping):
        self.download, self.changed = download, changed
        self.data_folder, self.logger = data_folder, logger
        self.stopping = stopping
        self._packages = {}                     # folder -> _Package
        self._last = None                       # the one in use

    @property
    def problem(self):
        """One line for the user while something is damaged; None otherwise."""
        package = self._last
        return package.problem if package else None

    def look(self, folder, paths=()):
        """Check the installed runtime package in ``folder`` in the background,
        and repair it when a file is damaged. ``paths`` are the files that are
        about to run. Returns at once."""
        package = self._packages.setdefault(folder, _Package(self, folder))
        self._last = package
        package.look(paths)

    def reason(self, path, wait=True):
        """Why ``path`` must not be run, in words for the user, or None.

        The first question about a file reads it, some seconds on a slow
        board. With ``wait`` False only an answer that is there counts. A
        folder that look() does not know (a source checkout) is not checked.
        """
        package = self._packages.get(os.path.dirname(os.path.dirname(path)))
        return package.reason(path, wait) if package else None


class _Package:
    """One installed runtime package: its check and its repair, on one thread."""

    def __init__(self, owner, folder):
        self._owner, self._logger = owner, owner.logger
        self._folder = folder
        self._site, self._module = os.path.split(folder)
        self.problem = None
        self._lock = threading.Lock()           # the four below
        self._looked = False
        self._thread = None
        self._again = True                      # a download follows
        self._used = set()                      # files that somebody wants to run
        self._reading = threading.Lock()        # one file at a time
        self._digests = {}                      # path -> (stat, SHA256)

    # ---- the questions -----------------------------------------------------------

    def look(self, paths):
        with self._lock:
            self._used.update(paths)
            if not self._looked:
                self._looked = True
                self._start()

    def reason(self, path, wait):
        checksums = self._checksums()
        if self._good(path, checksums.get(path), wait):
            if (wait and self.problem and self._thread is None
                    and not self._bad(checksums)):
                self.problem = None             # the user repaired it
            return None
        with self._lock:
            self._used.add(path)
            if self._thread is None and self.problem is None:
                self._start()                   # damaged since the last look
            again = self._again
        return "%s %s; %s" % (
            os.path.basename(path),
            "is missing" if not os.path.exists(path) else
            "is damaged" if checksums.get(path) else "cannot be checked",
            "PiNozCam downloads it again" if again else
            "PiNozCam could not repair it")

    # ---- the check ---------------------------------------------------------------

    def _version(self):
        """The version of the package, from its own module, or None."""
        with contextlib.suppress(OSError):
            with open(os.path.join(self._folder, "__init__.py"),
                      encoding="utf-8", errors="replace") as handle:
                found = re.search(r"^VERSION = ['\"](.+)['\"]", handle.read(), re.M)
            return found and found.group(1)
        return None

    def _infos(self):
        """The folders with what pip knows about the runtime packages here. An
        update that was cut off can leave the one of another version behind:
        of more than one, those of this version count."""
        infos = [name for name in os.listdir(self._site)
                 if re.match(r"pinozcam_runtime.*\.dist-info\Z", name)]
        if len(infos) > 1:
            end = "-%s.dist-info" % self._version()
            infos = [name for name in infos if name.endswith(end)] or infos
        return [os.path.join(self._site, name) for name in infos]

    def _checksums(self):
        """{path: {SHA256, ...}} for the files in bin/ and models/. A file
        without a checksum is not good: then the disk damaged RECORD, or the
        name of its folder.
        """
        try:
            infos = self._infos()
        except OSError:
            infos = []                          # the disk does not even say that
        found = {}
        for info in infos:
            for row in _read_rows(os.path.join(info, "RECORD")):
                parts = row[0].split("/")
                if (len(parts) == 3 and parts[0] == self._module
                        and parts[1] in FOLDERS
                        and re.match(r"[A-Za-z0-9._+-]+\Z", parts[2])):
                    found.setdefault(os.path.join(self._site, *parts), set()).update(
                        filter(None, [_checksum(row)]))
        return found

    def _digest_of(self, path, wait=True):
        """The SHA256 of a file; None when ``wait`` is False and nobody read
        it yet. A file whose size, time and inode are the same is read once."""
        stat = os.stat(path)
        key = (stat.st_size, stat.st_mtime_ns, stat.st_ino)
        known = self._digests.get(path)
        if known is None or known[0] != key:
            if not wait:
                return None
            with self._reading:
                known = self._digests.get(path)
                if known is None or known[0] != key:
                    with open(path, "rb") as handle:
                        known = self._digests[path] = (key, _digest(handle))
        return known[1]

    def _good(self, path, known, wait=True):
        """Whether a file has one of these checksums. True when that is not
        known yet and ``wait`` is False."""
        if not known:
            return False
        try:
            digest = self._digest_of(path, wait)
        except OSError:
            return False                        # missing, or the disk cannot read it
        return digest is None or digest in known

    def _bad(self, checksums):
        with self._lock:
            paths = self._used.union(checksums)
        return [path for path in sorted(paths)
                if not self._good(path, checksums.get(path))]

    # ---- the repair --------------------------------------------------------------

    def _start(self):
        """Under _lock."""
        self._again = True
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="pinozcam-runtime-repair")
        self._thread.start()

    def _run(self):
        try:
            self._check_and_repair()
        except Exception:                                      # noqa: BLE001
            self._logger.exception("The check of the AI files stopped.")
            if self.problem:
                self._give_up("The AI is damaged on this board.", _GUIDE)
        finally:
            with self._lock:
                self._thread = None

    def _check_and_repair(self):
        self._sweep()
        bad = self._bad(self._checksums())
        if not bad:
            return
        damaged = "The AI is damaged on this board (%s)." % ", ".join(
            [os.path.basename(path) for path in bad[:3]] + ["..."] * (len(bad) > 3))
        if self._owner.stopping.is_set():
            return
        self._tell("%s PiNozCam downloads it again." % damaged)
        stopping = self._owner.stopping
        for delay in RETRY_AFTER + (None,):
            try:
                if not stopping.is_set():
                    self._repair()
            except _Failed as exc:
                if not stopping.is_set():
                    if not exc.again:
                        self._give_up(damaged, exc)
                        return
                    if delay is None:
                        self._give_up(damaged, "%s Make sure that it has internet, "
                                      "then restart the board." % exc)
                        return
                    self._tell("%s PiNozCam could not download it: %s Make sure "
                               "that it has internet. PiNozCam tries again later."
                               % (damaged, exc))
                    stopping.wait(delay)
                if stopping.is_set():
                    return
            else:
                if not stopping.is_set():
                    self.problem = None
                    self._logger.warning("The AI files are good again.")
                    self._owner.changed()
                return

    def _give_up(self, damaged, why):
        with self._lock:
            self._again = False
        self._tell("%s PiNozCam could not repair it: %s" % (damaged, why))

    def _tell(self, text):
        self.problem = redact(text)
        self._logger.warning("%s", self.problem)
        self._owner.changed()

    def _repair(self):
        """Download the Wheel and replace the damaged files, or raise
        _Failed."""
        if self._repaired():
            return
        try:
            work = self._work()
            shutil.rmtree(work, ignore_errors=True)
            os.makedirs(work)
        except Exception as exc:  # noqa: BLE001 -- the platform's own too
            raise self._why(str(exc)) from exc
        try:
            need = SPACE * sum(map(os.path.getsize, filter(
                os.path.isfile, self._checksums())))
            if min(_free(work), _free(self._folder)) < need:
                raise _Failed("The disk is full. Make %d MB free, then restart the "
                              "board." % max(1, round(need / 1e6)))
            if self._owner.stopping.is_set():
                return
            self._logger.info("Downloading the runtime package again.")
            wheel = self._owner.download(work)
            if not self._owner.stopping.is_set() and not self._repaired():
                self._put_back(wheel)
                if not self._repaired():        # it cannot be read back
                    raise _Failed(_WORN_OUT)
        except (HostError, OSError) as exc:
            self._logger.warning("%s", redact(str(exc)))
            raise self._why(str(exc)) from exc
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _repaired(self):
        """The user or another OctoPrint on this board did it meanwhile."""
        return not self._bad(self._checksums())

    def _put_back(self, path):
        """Replace each file that is not as this Wheel has it."""
        try:
            with zipfile.ZipFile(path) as wheel:
                info, rows = self._contents(wheel)
                names, new = {}, {}             # by path: in the Wheel, SHA256
                for row in rows:
                    parts = row[0].split("/")
                    if _checksum(row) and (parts[0] == info or parts[1] in FOLDERS):
                        target = os.path.join(self._site, *parts)
                        names[target], new[target] = row[0], _checksum(row)
                with self._lock:
                    used = set(self._used)
                if not used.issubset(new) or any(
                        self._good(target, known)
                        and not self._good(target, {new.get(target)})
                        for target, known in self._checksums().items()):
                    raise _Failed(_OTHER)       # another board, or another build
                for target, checksum in new.items():
                    if not self._good(target, {checksum}):
                        with wheel.open(names[target]) as source:
                            _put(target, source, checksum)
                self._put_record(info, rows)
        except (zipfile.BadZipFile, zlib.error, EOFError, KeyError, ValueError,
                csv.Error) as exc:
            raise _Failed(_WORN_OUT) from exc

    def _contents(self, wheel):
        """(name of its .dist-info, lines of its RECORD) of a Wheel, when it is
        this package in the installed version."""
        info = next((name.partition("/")[0] for name in wheel.namelist()
                     if re.match(r"[^/]+\.dist-info/RECORD\Z", name)), None)
        if (info not in [os.path.basename(folder) for folder in self._infos()]
                and not re.match(r"pinozcam_runtime[a-z0-9_]*-%s\.dist-info\Z"
                                 % re.escape(self._version() or ""), info or "")):
            raise _Failed(_OTHER)
        with wheel.open(info + "/RECORD") as handle:
            rows = _rows(io.TextIOWrapper(handle, "utf-8", newline=""))
        names = [row[0].split("/") for row in rows]
        if self._module not in [parts[0] for parts in names] or any(
                parts[0] not in (self._module, info) or len(parts) < 2
                or {"", ".", ".."}.intersection(parts) for parts in names):
            raise _Failed(_OTHER)
        return info, rows

    def _put_record(self, info, rows):
        """Write RECORD again when it is not as in the Wheel. The lines that
        pip added for its own files stay."""
        path = os.path.join(self._site, info, "RECORD")
        old, names = _read_rows(path), [row[0] for row in rows]
        new = rows + [
            row for row in old if row[0] not in names and "\0" not in row[0]
            and (row[0].startswith(info + "/") or "/__pycache__/" in row[0])]
        if sorted(old) == sorted(new):
            return
        text = io.StringIO(newline="")
        csv.writer(text).writerows(new)         # with the line ends of pip
        data = text.getvalue().encode("utf-8")
        _put(path, io.BytesIO(data), hashlib.sha256(data).hexdigest())

    def _work(self):
        """The folder for the download."""
        return os.path.join(self._owner.data_folder(), "repair-" + self._module)

    def _sweep(self):
        """Remove what a power cut in a repair left behind."""
        with contextlib.suppress(Exception):    # no such folder: _repair says so
            shutil.rmtree(self._work(), ignore_errors=True)
        for path in glob.glob(os.path.join(
                glob.escape(self._folder), "**", NEW[0] + "*" + NEW[1]),
                recursive=True):
            with contextlib.suppress(OSError):
                if abs(time.time() - os.stat(path).st_mtime) > LEFT_BEHIND:
                    os.unlink(path)

    @staticmethod
    def _why(text):
        """The _Failed for what pip or the system said."""
        if _NO_SPACE.search(text):
            return _Failed("The disk is full. Make space, then restart the board.")
        if _NO_ACCESS.search(text):
            return _Failed("PiNozCam cannot write to its own folder. " + _GUIDE)
        if _NO_SERVER.search(text):
            return _Failed("The board cannot get it from the server.", again=True)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        errors = [line for line in lines if line.startswith("ERROR:")] or lines
        return _Failed("%s %s" % (errors[-1][:200].rstrip(".") + "." if errors
                                  else "The download failed.", _GUIDE))

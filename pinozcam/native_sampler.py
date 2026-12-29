"""The host's end of the sampling channel (src/PROTOCOL.md).

A native daemon that announces ``selection_channel`` scores camera frames on
its own thread, on the CPU kept for it, while the model runs. This module is
everything the host needs for that:

* ChannelOffer    the socket pair of one daemon start.
* SamplingChannel one daemon process's channel: the only user of its socket,
                  one request at a time.
* NativeFrameBuffer  FrameBuffer that has its pictures scored by the daemon.
                  The queue itself is FrameBuffer's, here in Python.
* EntrySlot       the camera's side: one picture in work, one waiting.

Only scores come from the daemon. The detector takes its next frame without
asking it, so it never waits for the score in progress, and what the queue
holds is still there when a daemon starts, stops or fails.

Contexts. The daemon answers for one context id at a time, and an id is never
used twice. This buffer has a new one for every span in which its candidates
belong together, which is what its epoch and its lifetime already describe:

    print start, settings save that changes a detection input, Undetect
    Zone realigned, another camera                       bump_epoch()
    detection run ended or restarted, camera source or
    URL changed, pause, camera reader failed             close(), new buffer
    daemon restarted                                     another channel

Retiring a context is one short step under the buffer's own lock: the
pictures are released at once, whoever holds the core's locks never waits for
the daemon, and a score still on its way finds its span over. The daemon is
told next, by the thread that talks to it anyway, and from then on refuses an
inference under the old one.

Locks: the core's own locks, then a channel turn, then the buffer's condition.
Nothing here waits for the daemon with the condition held.
"""
import contextlib
import errno
import logging
import os
import select
import socket
import threading
import time

from . import cropdec, native_wire
from .framebuffer import FrameBuffer
from .nozcam_backend import next_context_id

# What the candidates of one buffer may hold in bytes while the daemon scores
# them: JPEG data, or 4 bytes a pixel for a decoded picture (Pillow's storage).
# A single picture always fits, whatever its size (NativeFrameBuffer.put). The
# larger limit is one 8192 x 8192 picture decoded; five decoded 1080p frames
# are 41 MB.
HELD_BYTES = 256 << 20
LOWMEM_HELD_BYTES = 64 << 20

# Longest wait for one request, the protocol's limit.
CALL_TIMEOUT = native_wire.SAMPLER_TIMEOUT_S
# For the two requests of an orderly end.
FINISH_TIMEOUT = 0.5
# Command 5 can reach the daemon with a newer context between the choice of an
# id here and its arrival there; the next id is newer again.
CONTEXT_ATTEMPTS = 5


class ChannelError(Exception):
    """The channel ended or broke; nothing more goes through it."""


class ContextRetired(Exception):
    """The span of candidates a request belongs to is over."""


class SamplingChannel:
    """The host's end of one daemon process's channel. Thread-safe.

    Requests go out inside a turn, one thread at a time:

        with channel.turn():
            context = channel.open()
            status, score = channel.score(context, ...)

    A failure -- a timeout, a broken or unexpected answer, the daemon gone --
    closes the channel for good and raises ChannelError. Only a new context
    can come too late, which open() deals with; a score names the context the
    daemon has.
    """

    def __init__(self, sock, score_cpus=(), logger=None,
                 max_jpeg_bytes=native_wire.MAX_JPEG_BYTES):
        sock.setblocking(False)
        self._sock = sock
        self._logger = logger or logging.getLogger(__name__)
        self.score_cpus = tuple(sorted(score_cpus))
        self.max_jpeg_bytes = max_jpeg_bytes
        self._cv = threading.Condition(threading.Lock())
        self._busy = False
        self._closed = False
        self._seq = 0
        # (kind, detail) of the end. "closed" and "exit" are ordinary: the
        # host closed it, or the daemon stopped. Anything else means that
        # this daemon's channel does not work.
        self.failure = None
        # Used only inside a turn. The context the daemon has: 0 for none.
        self.context = 0
        # The newest context sent in a CONFIG or RESET, set before it goes
        # out: the daemon has it or is about to. Read by
        # NozcamBackend.measure_jpeg from any thread.
        self.sent_context = 0
        self._checked = False

    @property
    def alive(self):
        """False once nothing more can go through it."""
        return not self._closed

    @property
    def broken(self):
        """True when it failed in a way another daemon start would repeat."""
        failure = self.failure
        return failure is not None and failure[0] not in ("closed", "exit")

    @property
    def cut_off(self):
        """True when the daemon went away with a request on its way. For a
        channel nobody closed yet: that a request is on its way."""
        failure = self.failure
        return self._busy if failure is None else failure[0] == "exit"

    # ---- turns and closing ---------------------------------------------

    @contextlib.contextmanager
    def turn(self, timeout=None):
        """The channel for the calling thread, for a request or a few."""
        with self._cv:
            if not self._cv.wait_for(
                    lambda: self._closed or not self._busy, timeout):
                raise ChannelError("the channel is busy")
            if self._closed:
                raise ChannelError(self._why())
            self._busy = True
        try:
            yield self
        finally:
            with self._cv:
                self._busy = False
                if self._closed:
                    self._sock.close()
                self._cv.notify_all()

    def _why(self):
        return self.failure[1] if self.failure else "closed"

    def close(self, detail="closed by the host", kind="closed"):
        """End the channel now, from any thread, without waiting.

        A request in progress in another thread is woken and fails; that
        thread then closes the descriptor.
        """
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self.failure = (kind, detail)
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # the daemon's end is gone already
            if not self._busy:
                self._sock.close()
            self._cv.notify_all()

    def fail(self, kind, detail):
        """Close after a failure; returns the ChannelError to raise."""
        self.close(detail, kind)
        return ChannelError(self._why())

    def finish(self):
        """An orderly end, before the daemon is stopped. Bounded."""
        try:
            with self.turn(timeout=FINISH_TIMEOUT):
                context = self.context or 1
                counts = dict(zip(native_wire.STATS_COUNTERS, self._call(
                    native_wire.SCMD_STATS, native_wire.PlainRequest, context,
                    timeout=FINISH_TIMEOUT).counters))
                self._call(native_wire.SCMD_CLOSE, native_wire.PlainRequest,
                           context, timeout=FINISH_TIMEOUT)
            self._logger.debug(
                "Sharpness filter: %d frames rated in %.1f ms each",
                counts["scored"],
                counts["score_ns_total"] / 1e6 / max(1, counts["scored"]))
        except (ChannelError, ContextRetired):
            pass
        self.close("the daemon was stopped")

    # ---- one request -----------------------------------------------------

    def _call(self, cmd, kind, *fields, timeout=None):
        """The checked reply to one request, inside a turn."""
        timeout = CALL_TIMEOUT if timeout is None else timeout
        # A request that cannot be packed (WireError) was never sent.
        seq = self._seq % native_wire.U32_MAX + 1
        request = kind(seq, *fields)
        buffers = native_wire.pack_sampler_request(cmd, request)
        self._seq = seq
        deadline = time.monotonic() + timeout
        try:
            self._send(buffers, deadline)
            status, length = native_wire.HEADER.unpack(
                self._receive(native_wire.HEADER.size, deadline))
            if length > native_wire.MAX_SAMPLER_REPLY:
                raise self.fail("protocol", "a reply of %d bytes" % length)
            reply = native_wire.parse_sampler_reply(
                cmd, status, self._receive(length, deadline))
            native_wire.check_sampler_echo(request, reply)
        except socket.timeout:
            # The text is shown to the user, the command only logged.
            self._logger.debug("Sampling channel: no answer to command %d",
                               cmd)
            raise self.fail("timeout", "the AI process did not answer for "
                            "%g s" % timeout) from None
        except OSError as exc:
            raise self.fail("exit", "the daemon's end closed (%s)"
                            % (exc.strerror or exc)) from exc
        except native_wire.WireError as exc:
            raise self.fail("protocol", "reply to command %d: %s"
                            % (cmd, exc)) from exc
        except BaseException as exc:
            # The next request would read what is left of this answer.
            self.close("command %d was cut off by %s"
                       % (cmd, type(exc).__name__), "protocol")
            raise
        if (status == native_wire.STATUS_STALE
                and cmd in (native_wire.SCMD_CONFIG, native_wire.SCMD_RESET)):
            raise ContextRetired(reply.detail)
        if status != native_wire.STATUS_OK:
            raise self.fail(
                "daemon" if status == native_wire.STATUS_FAILED
                else "protocol",
                "command %d refused with status %d: %s"
                % (cmd, status, reply.detail))
        return reply

    def _wait(self, event, deadline):
        """Block until the socket is ready for `event`, or socket.timeout."""
        remaining = deadline - time.monotonic()
        # poll, not select: OctoPrint may have more than 1024 descriptors.
        poller = select.poll()
        poller.register(self._sock.fileno(), event)
        if remaining <= 0 or not poller.poll(remaining * 1000.0):
            raise socket.timeout()

    def _send(self, buffers, deadline):
        # Not joined first: every copy of a camera's JPEG goes through the
        # cache the AI cores share, which costs inference time on a small one.
        left = [memoryview(data) for data in buffers]
        while left:
            try:
                sent = self._sock.sendmsg(left)
            except BlockingIOError:
                self._wait(select.POLLOUT, deadline)
                continue
            while left and sent >= len(left[0]):
                sent -= len(left.pop(0))
            if left:
                left[0] = left[0][sent:]

    def _receive(self, count, deadline):
        chunks = []
        while count:
            try:
                chunk = self._sock.recv(min(count, 65536))
            except BlockingIOError:
                self._wait(select.POLLIN, deadline)
                continue
            if not chunk:
                raise OSError(errno.EPIPE, "end of file")
            chunks.append(chunk)
            count -= len(chunk)
        return b"".join(chunks)

    # ---- the commands ----------------------------------------------------

    def open(self):
        """A new context, the only one the daemon answers for from now on."""
        for _ in range(CONTEXT_ATTEMPTS):
            context = next_context_id()
            self.sent_context = context
            try:
                if self.context:
                    self._adopt(context, self._call(
                        native_wire.SCMD_RESET, native_wire.PlainRequest,
                        context))
                else:
                    self._configure(context)
                return context
            except ContextRetired:
                continue
        raise self.fail("protocol", "the daemon accepts no new context")

    def _configure(self, context):
        """CONFIG: the first context, and the CPUs of the scoring thread."""
        reply = self._call(native_wire.SCMD_CONFIG, native_wire.ConfigRequest,
                           context, self.score_cpus)
        self._adopt(context, reply)
        if self.score_cpus and (reply.affinity_errno
                                or reply.cpus != self.score_cpus):
            # Never score on a CPU that belongs to AI, or on a LITTLE one.
            raise self.fail("cpus", "the sharpness filter runs on CPUs %s "
                            "instead of %s (errno %d)" % (
                                native_wire.format_cpu_list(reply.cpus)
                                or "(unknown)",
                                native_wire.format_cpu_list(self.score_cpus),
                                reply.affinity_errno))

    def _adopt(self, context, reply):
        if reply.previous_context != self.context:
            raise self.fail("protocol", "the daemon left context %d, the "
                            "host %d" % (reply.previous_context,
                                         self.context))
        self.context = context

    def score(self, context, size, rect, vfirst, data):
        """SCORE: (cropdec status, score) of the source rectangle `rect`."""
        reply = self._call(
            native_wire.SCMD_SCORE, native_wire.ScoreRequest, context,
            *tuple(size) + tuple(rect) + (
                native_wire.SCORE_VFIRST if vfirst else 0, data))
        return {native_wire.SCORE_OK: cropdec.OK,
                native_wire.SCORE_UNSUPPORTED: cropdec.UNSUPPORTED}.get(
                    reply.result, cropdec.DECODE_ERROR), reply.score

    def self_check(self, context):
        """Once per channel: this daemon scores as Pillow does."""
        if self._checked:
            return
        problem = cropdec.self_check(_CheckScorer(self, context))
        if problem is not None:
            raise self.fail("self-check", "the daemon's sharpness values are "
                            "not Pillow's (%s)" % problem)
        self._checked = True


class _CheckScorer:
    """cropdec.self_check()'s scorer, over the channel."""

    def __init__(self, channel, context):
        self._channel, self._context = channel, context

    def score(self, data, rect, vfirst):
        """(status, score) of the source rectangle `rect` of JPEG `data`."""
        return self._channel.score(self._context, cropdec.jpeg_size(data),
                                   rect, vfirst, data)


class ChannelOffer:
    """One daemon start's socket pair, until INFO says whether it is used.

        offer = ChannelOffer.make(score_cpus)       # None: no socket pair
        try:
            Popen(..., env=offer.environ(env), pass_fds=offer.pass_fds)
        finally:
            offer.sent()
        channel = offer.accept(native, logger)      # after INFO; None: legacy
        offer.drop()                                # the start failed

    An old daemon ignores the variables and the descriptor.
    """

    def __init__(self, score_cpus):
        self._host, self._child = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_STREAM)
        self._score_cpus = tuple(sorted(score_cpus))
        self.pass_fds = (self._child.fileno(),)

    @classmethod
    def make(cls, score_cpus):
        """An offer, or None out of descriptors.

        Without `score_cpus` -- a system that cannot pin threads, or no CPU
        known to be fast -- the scoring thread runs where the process may.
        """
        if not hasattr(socket, "AF_UNIX") or not hasattr(select, "poll"):
            return None
        try:
            return cls(score_cpus)
        except OSError:
            return None  # out of descriptors: the daemon starts without it

    def environ(self, env):
        """`env` (None: this process's) with this start's two variables."""
        env = dict(os.environ if env is None else env)
        env.pop("PZ_SCORE_CPUS", None)
        if self._score_cpus:
            env["PZ_SCORE_CPUS"] = native_wire.format_cpu_list(
                self._score_cpus)
        env["PZ_SCORE_FD"] = str(self.pass_fds[0])
        return env

    def sent(self):
        """The child has its copy, or there is no child: close this one."""
        self._child.close()

    def accept(self, native, logger=None):
        """The channel, when this process's INFO announced one.

        `native` is its native_wire.NativeVision, or None.
        """
        if native is None or not native.selection_channel:
            self.drop()
            return None
        sock, self._host = self._host, None
        return SamplingChannel(sock, self._score_cpus, logger,
                               native.max_jpeg_bytes)

    def drop(self):
        """Close what accept() has not handed over."""
        self._child.close()
        if self._host is not None:
            self._host.close()


def _cost(image):
    """Bytes a candidate's picture keeps in memory, at least 1."""
    data = getattr(image, "data", None)
    if isinstance(data, bytes):
        return max(1, len(data))
    width, height = getattr(image, "size", (1, 1))
    return max(1, width * height * 4)


class NativeFrameBuffer(FrameBuffer):
    """FrameBuffer that has its pictures scored by the daemon.

    The queue and its rules are FrameBuffer's. What this adds is the way to
    the daemon while there is a channel: scorer() for the producer, a context
    for every span, and that context on each frame taken, so that the daemon
    refuses it once the span is over. The channel is found in take(), between
    two frames of the detector, and given up when it fails; the candidates
    stay either way.

    One producer, any number of consumers. Only sync(), a scorer()'s score()
    and the first take() on a channel talk to the daemon.
    """

    # Until connect(): where channels come from, whether the owner still
    # wants anything, and whom to tell that a context is over.
    _source = None
    _wanted = staticmethod(lambda: True)
    _on_retired = staticmethod(lambda: None)
    _max_bytes = HELD_BYTES
    _logger = logging.getLogger(__name__)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # All under _cv. _span counts what retires candidates: a request
        # notes it before and has to find it unchanged after.
        self._channel = None
        self._span = 0
        self._context = None     # its context id; None: not opened yet

    def connect(self, source, wanted=None, on_retired=None, max_bytes=None,
                logger=None):
        """Use the channel `source()` returns, whenever there is a live one.

        wanted: False once the owner is finished with this buffer; no score
            is used after that. Asked with the buffer locked, so it must not
            take a lock.
        on_retired: called after a context was retired, from the thread that
            did it and with that thread's locks: it only wakes the thread
            that then calls sync().
        """
        self._source = source
        self._wanted = wanted or self._wanted
        self._on_retired = on_retired or self._on_retired
        self._max_bytes = max_bytes or self._max_bytes
        self._logger = logger or self._logger

    @property
    def native(self):
        """True while the daemon scores the pictures."""
        return self._channel is not None

    # ---- spans and contexts ----------------------------------------------

    def _retire(self):
        """End the current span. Call with _cv held."""
        self._span += 1
        self._context = None
        self._items = []

    def _check(self, channel, span):
        """Raise ContextRetired when `span` is over. Call with _cv held."""
        if (self._closed or self._channel is not channel
                or self._span != span or not self._wanted()):
            raise ContextRetired()

    def _enter(self, channel, span):
        """The context of `span`, inside a turn; opened by its first user."""
        with self._cv:
            self._check(channel, span)
            context = self._context
        if context is None:
            context = channel.open()
            with self._cv:
                self._check(channel, span)
                self._context = context
        elif context != channel.context:
            raise ChannelError("another camera input took it over")
        return context

    def sync(self):
        """Tell the daemon now that a context is over, not with the next
        frame: a frame already chosen under it must not start an inference.
        """
        with self._cv:
            channel, span = self._channel, self._span
            if channel is None or self._context is not None:
                return
        try:
            with channel.turn():
                self._enter(channel, span)
        except ContextRetired:
            pass
        except ChannelError as exc:
            self._fall_back(channel, exc)

    # ---- the way to the daemon and back ----------------------------------

    def _follow_backend(self):
        """Move to the running daemon's channel, if there is another one."""
        if self._source is None or self._closed or not self._wanted():
            return
        channel = self._source()
        if channel is None or channel is self._channel or not channel.alive:
            return
        try:
            with channel.turn():
                context = channel.open()
                channel.self_check(context)
                with self._cv:
                    if self._closed:
                        return
                    # Nothing was judged under this context yet, so it is
                    # good for a span that began meanwhile as well.
                    self._channel, self._context = channel, context
        except ChannelError as exc:
            self._logger.warning(
                "Sharpness filter: the daemon cannot rate the frames (%s); "
                "Python does it.", exc)
            return
        self._logger.info(
            "Sharpness filter: the daemon rates the frames%s",
            " on CPU %s" % native_wire.format_cpu_list(channel.score_cpus)
            if channel.score_cpus else "")

    def _fall_back(self, channel, exc):
        """The channel ended: go on without it, with the same candidates."""
        with self._cv:
            if self._channel is not channel:
                return
            self._channel = self._context = None
        self._logger.log(
            logging.WARNING if channel.broken else logging.INFO,
            "Sharpness filter: the daemon's sampling channel ended (%s); "
            "Python rates the frames.", exc)

    # ---- the producer ----------------------------------------------------

    def scorer(self, picture, epoch):
        """The daemon's scorer for one picture, or None without a channel.

        It has score(data, rect, vfirst), as cropdec.self_check() takes it.
        That raises ContextRetired when the picture's span is over, and
        ChannelError when the channel ended, after this buffer went back to
        Python.
        """
        channel = self._channel
        return (None if channel is None
                else _PictureScorer(self, channel, epoch))

    def _score(self, channel, epoch, data, rect, vfirst):
        size = cropdec.jpeg_size(data)
        if (len(data) > channel.max_jpeg_bytes
                or max(size) > native_wire.MAX_SOURCE_SIDE):
            return cropdec.UNSUPPORTED, 0.0  # not one the wire carries
        with self._cv:
            span = self._span
            if epoch != self._epoch:
                raise ContextRetired()
            self._check(channel, span)
        try:
            with channel.turn():
                answer = channel.score(self._enter(channel, span), size, rect,
                                       vfirst, data)
        except ChannelError as exc:
            self._fall_back(channel, exc)
            raise
        with self._cv:
            self._check(channel, span)
        return answer

    def put(self, image, score, captured_at, epoch=None, began_at=None):
        """FrameBuffer.put, and a byte limit while the daemon scores.

        Every JPEG is a candidate then, whatever its size. The worst ones go
        until the rest fits; one picture stays, even over the limit.
        """
        with self._cv:
            accepted = super().put(image, score, captured_at, epoch, began_at)
            if accepted and self._channel is not None:
                while (len(self._items) > 1 and self._max_bytes
                       < sum(_cost(c.image) for c in self._items)):
                    self._drop(min(self._items, key=lambda c: (
                        c.score, c.captured_at)))
                    self._counts["evicted"] += 1
            return accepted

    # ---- the consumer ----------------------------------------------------

    def take(self, timeout=0.0):
        """FrameBuffer.take, with the context the frame is judged under."""
        deadline = time.monotonic() + timeout
        self._follow_backend()
        while True:
            with self._cv:
                best = super().take(max(0.0, deadline - time.monotonic()))
                if best is None or self._channel is None:
                    return best
                if self._context is not None:
                    return best._replace(context_id=self._context)
                span = self._span
            # Its span has no context yet: a frame Pillow scored right after
            # the last one was retired. No score is in progress then, which
            # would have opened it.
            self.sync()
            with self._cv:
                if self._span == span:
                    # Without a channel by now: an id of its own.
                    return best._replace(context_id=self._context or 0)

    # ---- the rest of FrameBuffer -----------------------------------------

    def bump_epoch(self):
        """FrameBuffer.bump_epoch. Never waits for the daemon."""
        with self._cv:
            epoch = super().bump_epoch()
            self._retire()
            native = self._channel is not None
        if native:
            self._on_retired()
        return epoch

    def clear(self):
        """Drop every candidate and release the images."""
        with self._cv:
            self._retire()
            native = self._channel is not None
        if native:
            self._on_retired()

    def close(self):
        """Refuse further puts and wake every waiting consumer.

        Never waits for the daemon. The channel stays open, for the buffer
        that follows on the same daemon.
        """
        with self._cv:
            self._retire()
            self._channel = None
            super().close()


class _PictureScorer:
    """NativeFrameBuffer.scorer()'s answer."""

    def __init__(self, buffer, channel, epoch):
        self._bound = (channel, epoch)
        self._buffer = buffer

    def score(self, data, rect, vfirst):
        """(status, score) of the source rectangle `rect` of JPEG `data`."""
        return self._buffer._score(*self._bound + (data, rect, vfirst))


class EntrySlot:
    """One job in work, at most one waiting, on a thread of its own.

    The camera reader hands its picture over and reads on. A newer picture
    replaces the one still waiting (``replaced`` counts them); one already in
    work is finished. The thread starts with the first job, from the thread
    that submits it, and inherits that thread's CPUs.
    """

    def __init__(self, work, idle, name):
        self._work = work
        self._idle = idle
        self._name = name
        self._cv = threading.Condition(threading.Lock())
        self._job = None
        self._poked = False
        self._closed = False
        self._thread = None
        self.replaced = 0

    def submit(self, job):
        """Leave `job` for the thread. False when the slot is closed."""
        with self._cv:
            if self._closed:
                return False
            self.replaced += self._job is not None
            self._job = job
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name=self._name, daemon=True)
                self._thread.start()
            self._cv.notify()
            return True

    def poke(self):
        """Have the thread call idle() soon. Never waits."""
        with self._cv:
            self._poked = True
            self._cv.notify()

    def close(self):
        """Drop the waiting job and end the thread, without waiting for it."""
        with self._cv:
            self._closed = True
            self._job = None
            self._cv.notify()

    def _run(self):
        while True:
            with self._cv:
                while not (self._closed or self._poked
                           or self._job is not None):
                    self._cv.wait()
                if self._closed:
                    return
                poked, self._poked = self._poked, False
                job, self._job = self._job, None
            if poked:
                self._idle()
            if job is not None:
                self._work(job)
                job = None  # not kept while waiting for the next one

"""Telling the user, and letting them answer.

Telegram and Discord, each configured by one credential pair -- a bot token
plus a chat or channel id -- and each interactive: messages carry buttons and
clicks come back. The webhook (webhook.py), configured by one address, is
one-way. Also the credential redaction every log line on these paths
goes through, because the services put the URL -- which IS the credential --
into their exception messages.

Part of the shared core: the printer is reached only through the platform
hooks of pinozcam/host.py (printer_status, pause_print, resume_print,
cancel_print, instance_name), never through a platform object; so are the
browsers that get notifications (push_ready, push_send). ImageMixin
supplies current_view_image, create_no_camera_image and notification_image;
acquisition goes through Host.take_picture.
"""

import queue
import threading
import time
import uuid
import weakref
from collections import namedtuple
from contextlib import contextmanager
from io import BytesIO

from . import credentials, webhook
from .discord_bot import DiscordBot
from .discord_bot import buttons as discord_buttons
from .discord_bot import confirm_buttons as discord_confirm_buttons
from .host import (
    HostError,
    OtherJob,
    PrinterActionError,
    PrinterActionUnconfirmed,
    PrinterState,
    PrintEvent,
    PrintFile,
    Temperature,
    ask_printer,
    printer_status_or_unknown,
    same_job,
    shows_other_job,
)
from .telegram_bot import OTHER_CHAT_TEXT as TELEGRAM_OTHER_CHAT_TEXT
from .telegram_bot import RETIRED_TEXT as TELEGRAM_RETIRED_TEXT
from .telegram_bot import TelegramBot
from .telegram_bot import buttons as telegram_buttons
from .telegram_bot import confirm_buttons as telegram_confirm_buttons
from .telegram_bot import reply_target as telegram_reply_target
from .telegram_bot import send_draft as telegram_send_draft

MUTED_LINE = ("All alerts are muted for this print -- on Telegram AND "
              "Discord. They come back on automatically when the next print "
              "starts.")

# A message that reached no chat, for example while the network was down,
# is told again after this many seconds if it is still true (_tell_later).
TELL_AGAIN_AFTER = 180.0
# How often one message goes again when no detection runs that could see if
# it is still true. 60 times are 3 hours.
TELL_AGAIN_ROUNDS = 60

# What a message is about, for the webhook (webhook_payload). `file` is the
# PrintFile of the print it tells of, None the job that the platform shows.
# `refused`: PiNozCam found a failure in that print and did not touch the
# printer, because it runs another job by now. `picture_to`: the webhook
# address when the picture was taken, the only one that may get it or a link to
# it, or "" if Send Picture and Send Picture Link were off then (None: the
# address when the message is queued). `linked`: whether Send Picture Link was on
# when the picture was taken, for the browsers (None: when the message is
# queued).
# `id`: the MessageId, the same for every repetition of the message, so that a
# receiver can drop doubles (None: it has none).
About = namedtuple("About", "file refused picture_to id linked",
                   defaults=(None, False, None, None, None))


class MessageId(str):
    """The webhook's `id` of one message. It knows the addresses that have
    accepted the message, and lives as long as somebody keeps it: the notice
    that can still send the message again."""

    def __new__(cls, value=None):
        self = super().__new__(cls, value or uuid.uuid4())
        self.accepted = set()               # under the core's self.lock
        return self


def job_of(metadata):
    """The PrintFile that get_printer_status() read, or None."""
    if "on_printer" not in metadata:
        return None
    return PrintFile(metadata["name"], metadata["path"],
                     metadata["on_printer"])


class AlertReceipt:
    """Collect final delivery outcomes and report once when all finish."""

    def __init__(self, expected, on_final, logger):
        """Track ``expected`` final delivery reports and call once."""
        self._lock = threading.Lock()
        self._expected = expected
        self._finished = 0
        self._sent = 0
        self._on_final = on_final
        self._logger = logger

    def report(self, sent):
        """One medium's final word. The last report triggers on_final."""
        with self._lock:
            self._finished += 1
            self._sent += 1 if sent else 0
            if self._finished != self._expected:
                return
            any_sent = self._sent > 0
        try:
            self._on_final(any_sent)
        except Exception:                               # noqa: BLE001
            self._logger.exception("Alert receipt callback failed.")


# The thread an outcome message goes out on, when the event thread sends it.
OUTCOME_THREAD = "pinozcam-action-outcome"


class ActionWatch:
    """A chat's confirmed action, waiting for the platform to carry it out.

    follow_up(text) reaches the chat that asked. The outcome goes out once
    and only after the chat's first reply, however the two race: whichever
    of replied() and outcome() comes second returns the text to send, and
    nothing waits on a timer. retire() ends it for good -- a refusal, an
    error, a Save that changes its channel, the end of its print -- even
    when an event has already picked it up.
    """

    def __init__(self, event, channel, generation, follow_up, deadline,
                 epoch):
        self.event = event
        self.channel = channel
        # That channel's settings when it was made (ActionTracker.owns).
        self.generation = generation
        self.follow_up = follow_up
        self.deadline = deadline
        # The print it is about, as ActionTracker numbers them.
        self.epoch = epoch
        self._lock = threading.Lock()
        self._replied = False
        self._outcome = None
        self._over = False

    def retire(self):
        """Nothing is sent for this request from now on."""
        with self._lock:
            self._over = True

    def replied(self):
        """The first reply is out (or failed). Returns the outcome to send
        now if it came first, else None."""
        with self._lock:
            if self._over:
                return None
            self._replied = True
            if self._outcome is None:
                return None
            self._over = True
            return self._outcome

    def outcome(self, text):
        """The platform carried it out. Returns text if it can go now; None
        if retired, or if replied() is still to come and will send it."""
        with self._lock:
            if self._over or self._outcome is not None:
                return None
            self._outcome = text
            if not self._replied:
                return None
            self._over = True
            return text


class ActionTracker:
    """Which print each confirmed action is about, and which still wait.

    The core numbers prints from the events it receives: a start opens the
    next number, an end closes it. The platform hands each event over as
    it arrives, before any slow handling, so the number it gets is the
    print it belongs to however late the rest of it runs. A request is
    about the print the platform shows when it is made; when the core has
    not heard that print start yet -- its last print ended, or the
    platform names a different file -- the request is for the next number,
    and the old print's late events cannot answer it.

    Once the new start has arrived, an event of another job than the open
    print's is a late one of an earlier print (OctoPrint sends a
    failed from a background thread, after the next print may have
    started). It is not current: it changes nothing here, and the platform
    ignores it too -- no stopping the running print's detection. Where the
    files alone do not tell (same_job: a job on the printer's own storage
    that opened another file), the event is current when the platform's
    state says the same as the event.

    Not told apart: the same file printed again while the old print's
    events are still queued ahead of the core. Until the new start
    arrives, the two look the same.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.watches = []
        self.epoch = 0
        # "none" before any event (a print may already be running when the
        # core comes up), "open" from a start to its end, "ended" after.
        self.phase = "none"
        self.file = None
        # Starts that have arrived and wait for the core's action_gate.
        self.starts = 0
        # Bumped by every Save that changes a channel's settings.
        self.generations = {}

    def add(self, event, channel, follow_up, deadline, file):
        """Register a watch for a request about to be made. If the core or
        the platform does not know its file, it is about the open print:
        only the text of the outcome depends on it, not the request."""
        with self.lock:
            current = (self.phase == "open"
                       and same_job(file, self.file) is not False)
            watch = ActionWatch(event, channel,
                                self.generations.get(channel, 0), follow_up,
                                deadline,
                                self.epoch if current else self.epoch + 1)
            self.watches.append(watch)
        return watch

    def owns(self, watch):
        """Whether its channel's settings are still the ones it was made
        under -- checked again just before sending, since an event may
        already have taken it off the list retire_channel clears."""
        with self.lock:
            return self.generations.get(watch.channel, 0) == watch.generation

    def pending(self):
        """The watches still registered (for tests)."""
        with self.lock:
            return list(self.watches)

    def retire(self, watch):
        """End one watch: its request failed."""
        with self.lock:
            if watch in self.watches:
                self.watches.remove(watch)
        watch.retire()

    def retire_channel(self, channel):
        """End every watch of a channel whose settings just changed."""
        with self.lock:
            self.generations[channel] = self.generations.get(channel, 0) + 1
            gone = [w for w in self.watches if w.channel == channel]
            self.watches = [w for w in self.watches if w.channel != channel]
        for watch in gone:
            watch.retire()

    @contextmanager
    def starting(self):
        """Around a start until the core has retired the print before it. An
        action that holds action_gate meanwhile reads the numbers of the old
        print, and looks at `starts` in its last check."""
        with self.lock:
            self.starts += 1
        try:
            yield
        finally:
            with self.lock:
                self.starts -= 1

    def mark(self):
        """The number of the open print and its phase: it is another one
        after that print's end and after the next start."""
        with self.lock:
            return self.epoch, self.phase

    def unclear(self, event, file):
        """True when only the platform's state can tell if `event` is the
        open print's (event()'s `agrees`)."""
        with self.lock:
            return (event != PrintEvent.STARTED and self.phase == "open"
                    and same_job(file, self.file) is None)

    def event(self, event, file, now, agrees=False):
        """Number one platform event. Returns (current, due).

        current is False for a late event of an earlier print than the open
        one, which changes nothing. agrees: the platform's state says the
        same as the event (see unclear). due are the watches the event
        answers.
        Watches of an older print, or of this print when this event ends
        it, are retired; those for a print still to come are kept.
        """
        terminal = event not in (PrintEvent.STARTED, PrintEvent.PAUSED,
                                 PrintEvent.RESUMED)
        with self.lock:
            if event != PrintEvent.STARTED and self.phase == "open":
                same = same_job(file, self.file)
                if same is False or (same is None and not agrees):
                    return False, []
            if event == PrintEvent.STARTED or (not terminal
                                               and self.phase != "open"):
                # A start, or a pause/resume of a print that was already
                # running when the core came up.
                self.epoch += 1
                self.phase, self.file = "open", file
            elif terminal:
                if self.phase == "none":
                    self.epoch += 1
                    self.file = file
                # A second end belongs to the print the first one closed.
                self.phase = "ended"
            due, keep, gone = [], [], []
            for watch in self.watches:
                if watch.deadline < now or watch.epoch < self.epoch:
                    gone.append(watch)
                elif watch.epoch > self.epoch:
                    keep.append(watch)
                elif watch.event == event:
                    due.append(watch)
                elif terminal:
                    gone.append(watch)
                else:
                    keep.append(watch)
            self.watches = keep
        for watch in gone:
            watch.retire()
        return True, due


class NotifyMixin:
    """Mixed into each platform's plugin class; see the module docstring."""

    MUTED_TEXT = ("🔇 " + MUTED_LINE + " Send /hi (Telegram) or press Check "
                  "to see the camera meanwhile.")
    UNMUTED_TEXT = "🔊 Alerts are back on."
    # A confirmed action's reply, the same on both media. The platform has
    # ACCEPTED the request when it returns -- the printer may still be
    # pausing -- so say the request went out, never that it is done.
    ACTION_SENT_TEXT = {
        "pause": "Pause request sent to {printer}.",
        "resume": "Resume request sent to {printer}.",
        "stop": "Stop request sent to {printer}.",
    }
    ACTION_FAILED_TEXT = "Could not {action} the print on {printer}: {reason}"
    # The Yes of an earlier print, or one used or withdrawn already.
    CONFIRM_STALE_TEXT = ("That button is no longer valid. Press Pause or Stop "
                          "again if you still want it.")
    # The platform could not tell whether it took the request. Said as
    # such; the outcome message below still follows if the printer does it.
    ACTION_UNCONFIRMED_TEXT = (
        "PiNozCam could not confirm that {printer} took the {action} request "
        "({detail}). If it does, a message follows here; press Check to see "
        "the printer now.")
    # The second message, to the chat that asked, once the platform reports
    # the outcome (print_event). "Request sent" alone does not say whether
    # the printer did it.
    ACTION_EVENT = {"pause": PrintEvent.PAUSED, "resume": PrintEvent.RESUMED,
                    "stop": PrintEvent.CANCELLED}
    ACTION_DONE_TEXT = {
        PrintEvent.PAUSED: "⏸️ The print on {printer} is paused.",
        PrintEvent.RESUMED: "▶️ The print on {printer} has resumed.",
        PrintEvent.CANCELLED: ("⏹️ The print on {printer} was stopped. "
                               "There is no active print job now."),
    }
    # An outcome that has not come within this long is not reported: a pause
    # much later, by someone else, is not the answer to this request.
    ACTION_WATCH_SECONDS = 120

    # The answer to !help (handle_discord_command).
    DISCORD_HELP = (
        "PiNozCam commands: `!check` -- the current camera view and "
        "printer status. `!status` -- printer status only, no image. "
        "`!pause` / `!resume` / `!stop` -- control the print (asks you "
        "to confirm first). `!mute` / `!unmute` -- toggle alerts. "
        "`!help` -- this message."
    )

    # Re-export shared credential helpers through the plugin mixin.
    TELEGRAM_TOKEN_RE = credentials.TELEGRAM_TOKEN_RE
    TELEGRAM_CHAT_RE = credentials.TELEGRAM_CHAT_RE
    DISCORD_CHANNEL_RE = credentials.DISCORD_CHANNEL_RE
    DISCORD_TOKEN_RE = credentials.DISCORD_TOKEN_RE

    redact = staticmethod(credentials.redact)
    describe_telegram_problem = staticmethod(
        credentials.describe_telegram_problem)
    describe_discord_problem = staticmethod(
        credentials.describe_discord_problem)
    telegram_chat_id_error = staticmethod(
        credentials.telegram_chat_id_error)
    discord_channel_id_error = staticmethod(
        credentials.discord_channel_id_error)
    webhook_url_error = staticmethod(credentials.webhook_url_error)

    def _timed(self, what, fn):
        """Run fn, log elapsed time and return its result with milliseconds."""
        started = time.monotonic()
        try:
            return fn(), (time.monotonic() - started) * 1000.0
        finally:
            self._logger.info("[timing] %s took %.0f ms", what,
                              (time.monotonic() - started) * 1000.0)

    def discord_send_draft(self, token, channel_id, image=None, caption=""):
        """Test unsaved Discord credentials without adding buttons."""
        stream = None
        if image is not None:
            stream = BytesIO()
            image.save(stream, format="JPEG")
            stream.seek(0)
        bot = DiscordBot(token, channel_id, self._logger,
                         self.handle_discord_command)
        if not bot.verify():
            raise RuntimeError(bot.last_error)
        if not bot.send(content=caption, image=stream, silent=True):
            raise RuntimeError(
                "Discord accepted the credentials but refused the message. "
                "The usual cause is channel permissions: the bot needs View "
                "Channel, Send Messages and Attach Files in that channel.")
        return True

    def handle_telegram_command(self, command, call):
        """Execute one authorised Telegram message or button command."""
        if call is None:
            if command == "/hi":
                image, caption = self.check_reply()
                self.telegram_send_with_reply(image=image, caption=caption,
                                              reply_buttons=4,
                                              disable_notification=True)
                return None
            return ("I am PiNozCam. Send or click /hi or click Check button "
                    "from previous messages to see the current camera view "
                    "and printer info.")

        message_id = call.message.message_id
        data = command
        if data.split(":")[0] in ("yes", "no"):
            parts = data.split(":")
            verb = parts[0]
            action = parts[1] if len(parts) > 2 else ""
            nonce = parts[2] if len(parts) > 2 else ""
            if not action:
                self.telegram_send_with_reply(
                    caption="That button is from an older message and no "
                            "longer works. Press Pause or Stop again.",
                    reply_buttons=0, disable_notification=True)
                return
            if verb == "no":
                self._drop_confirm(action, nonce, channel="telegram")
                self._logger.info(
                    "Telegram user declined %s (message %s)",
                    action, message_id)
                self.telegram_send_with_reply(
                    caption="Never Mind.", reply_buttons=0,
                    disable_notification=True)
                return
            verdict, asked = self._consume_confirm(action, nonce, "telegram")
            if verdict == "expired":
                self.telegram_send_with_reply(
                    caption=f"You have to respond within "
                            f"{self.CONFIRM_TTL} seconds.",
                    reply_buttons=0, disable_notification=True)
            elif verdict != "ok":
                self._logger.warning(
                    "Ignoring a Telegram %s confirmation that is no "
                    "longer valid (earlier print, already used, or "
                    "declined).", action)
                self.telegram_send_with_reply(
                    caption=self.CONFIRM_STALE_TEXT,
                    reply_buttons=0, disable_notification=True)
            else:
                # Same re-check as the Discord side: the print can end
                # between the offer and the tap. Pause or cancel then does
                # nothing, and must not be reported as done.
                problem = self._action_state_problem(action)
                if problem is not None:
                    self._logger.info(
                        "Telegram confirmation of %s refused: %s", action,
                        problem)
                    self.telegram_send_with_reply(
                        caption=problem, reply_buttons=0,
                        disable_notification=True)
                    return
                self._logger.info("Telegram user confirmed %s", action)
                self._request_action(
                    action, "telegram",
                    lambda text: self.telegram_send_with_reply(
                        caption=text, reply_buttons=0,
                        disable_notification=True),
                    self._telegram_follow_up(), asked)
            return
        if call.data == "check":
            self._logger.info(
                "User clicked 'Check' button for message ID: %s", message_id)
            image, caption = self.check_reply()
            self.telegram_send_with_reply(image=image, caption=caption,
                                          reply_buttons=4,
                                          disable_notification=True)
        elif call.data in ("mute", "unmute"):
            # One flag for every chat: muting here silences Discord too.
            # Set, never toggled -- the button says which way it goes.
            self._set_muted(call.data == "mute")
            self._logger.info(
                "User clicked '%s' for message ID: %s",
                "Mute" if self.alerts_muted else "Unmute", message_id)
            self.telegram_send_with_reply(
                caption=(self.MUTED_TEXT if self.alerts_muted
                         else self.UNMUTED_TEXT),
                reply_buttons=0, disable_notification=True)
        # Printer state, not message bookkeeping, authorises actions.
        elif call.data in ("pause", "stop"):
            action, nonce, problem = self._ask_confirm(call.data, "telegram")
            if problem is not None:
                self._logger.info(
                    "Telegram %s offer refused: %s", action, problem)
                self.telegram_send_with_reply(
                    caption=problem, reply_buttons=0,
                    disable_notification=True)
                return None
            self._logger.info("User clicked '%s' button for message ID: %s",
                              call.data.capitalize(), message_id)
            self.telegram_send_with_reply(
                caption=f"Are you sure you want to {action} the print job?",
                reply_buttons=2, disable_notification=True,
                confirm=(action, nonce))
        return None

    def telegram_verify(self):
        """Ask Telegram whether the saved credentials work, or None.

        Delegates; see TelegramBot.verify for why it runs AFTER setup and
        why it does not publish its own answer.
        """
        bot = self.telegram_bot
        if bot is None:
            return "Telegram is not set up."
        return bot.verify()

    # ---- the four things ChannelManager calls back into ----------------

    def _setup_channel(self, name):
        """Rebuild one channel. Returns whether it came up."""
        if name == "telegram":
            self._timed("telegram setup", self.setup_telegram_bot)
            return self.telegram_server_running
        self._timed("discord setup", self.setup_discord_bot)
        return self.discord_bot is not None

    def _verify_channel(self, name, guard):
        """Check one channel's credentials and colour its chip.

        `guard()` says whether this generation still owns the settings, so
        a slow answer for credentials that have already been replaced
        publishes nothing.

        Only a refusal is kept. After a power cut the board starts before the
        router, and no network at that moment says nothing about the token:
        the bot itself shows how its connection is from then on.
        """
        def refused(bot):
            return getattr(bot, "refused", True)
        if name == "telegram":
            if not (self.enable_telegram and self.telegram_server_running):
                return
            bot = self.telegram_bot            # the client being verified
            error = self.telegram_verify()
            if guard():
                self.telegram_error = error if refused(bot) else None
                if getattr(bot, "token_refused", False):
                    # The TOKEN is refused (a wrong chat is a 400): stop
                    # THIS client, and detach it only while it is still the
                    # one in place -- a later Save may have replaced it.
                    with self.lock:
                        if self.telegram_bot is bot:
                            self.telegram_bot = None
                            self.telegram_server_running = False
                    bot.stop(wait=False)
            return
        bot = self.discord_bot
        if bot is not None:
            # The answer itself, not bot.last_error afterwards: READY
            # clears that, and READY proves the token, not the channel.
            error, _ms = self._timed("discord verify", bot.check)
            if guard():
                self.discord_error = error if refused(bot) else None

    def _welcome_image(self):
        """The picture a welcome carries. Slow: it fetches a camera frame."""
        image, _ms = self._timed(
            "welcome camera fetch",
            lambda: self.notification_image(self.welcome_text))
        return image

    # How long a welcome waits for the Discord gateway: discord_deliver
    # drops the buttons before READY, and setup returns before it.
    WELCOME_GATEWAY_WAIT = 15.0

    def _welcome_send(self, media, image, current=None):
        """Deliver the welcome to the channels that are still current.

        `current(names)` returns the channels whose setup this welcome
        belongs to and that no later Save has replaced. Asked per channel
        right before its send: a send can take seconds (the Discord wait,
        a Telegram upload) during which a Save can move the OTHER channel,
        and its welcome would then go out through the new client.
        Each send also goes through the client, and to the destination,
        read before that check -- never through what a later Save has put
        in place since.
        """
        if "discord" in media:
            media = self._await_discord_gateway(media)
        # Sent once the bot is up, so it carries the buttons.
        text = ("PiNozCam is connected to this printer. From now on, press "
                "Check below at any time to see the camera and the printer "
                "status; Pause, Stop and Mute work from here too. You can "
                "also send /hi (Telegram) or !check (Discord). Send !help "
                "in Discord for the full command list.")
        # The same gate an alert passes.
        configured = {n: c for n, c, _muted, _send in self._media()}
        for name in media:
            if not configured.get(name):
                continue
            if name == "telegram":
                bot = self.telegram_bot
                # The chat too: a chat-only Save rewrites it on this client.
                pinned = {"bot": bot, "chat_id": getattr(bot, "chat_id", None)}
                send = self._send_telegram
            else:
                bot = self.discord_bot
                pinned = {"bot": bot}
                send = self._send_discord
            if current is not None and name not in current((name,)):
                continue
            try:
                self._timed("welcome send to " + name,
                            lambda send=send, pinned=pinned:
                            send(text, image, True, True, **pinned))
            except Exception as exc:                        # noqa: BLE001
                self._logger.error("%s message failed: %s", name,
                                   self.redact(str(exc)))

    def _await_discord_gateway(self, media):
        """Hold the welcome until Discord can carry its buttons.

        Returns the media still to send. A bot replaced while waiting is
        dropped: the setup that replaced it sends its own welcome. A bot
        that gave up (a bad token closes the gateway for good) ends the
        wait at once; its send then fails.
        """
        bot = self.discord_bot
        deadline = time.monotonic() + self.WELCOME_GATEWAY_WAIT
        while bot is not None and not bot.connected and bot.running:
            if time.monotonic() >= deadline:
                self._logger.warning(
                    "Discord gateway not connected after %.0f s; the "
                    "welcome goes without buttons.",
                    self.WELCOME_GATEWAY_WAIT)
                break
            if self.shutting_down.wait(0.1):
                return ()
        if bot is None or self.discord_bot is not bot:
            return tuple(name for name in media if name != "discord")
        return media

    # ---- what the rest of the plugin still calls -----------------------

    def start_channel_setup(self, telegram=False, discord=False,
                            welcome=False):
        """Start selected channels away from the caller's request thread."""
        return self.channels.request(telegram=telegram, discord=discord,
                                     welcome=welcome)

    def channel_setup_running(self, channel=None):
        """True while that channel's setup is still connecting."""
        return self.channels.running(channel)

    def setup_telegram_bot(self):
        """(Re)start Telegram when enabled and fully configured.

        A running client whose token is unchanged is kept and given the
        new chat id. Only one getUpdates consumer per token exists, so
        every replacement is a hand-over of the update stream; the fewer,
        the better, and a chat change needs none.
        """
        if self.shutting_down.is_set():
            self.stop_telegram_bot()
            return
        if not (self.enable_telegram and self.telegram_bot_token
                and self.telegram_chat_id):
            self.stop_telegram_bot()
            # Not an error: no credentials means the user has not
            # configured Telegram, which is the default state.
            self._logger.info(
                "Telegram is not configured; not starting the bot.")
            return
        bot = self.telegram_bot
        if (bot is not None and bot.running
                and bot.token == self.telegram_bot_token):
            bot.chat_id = str(self.telegram_chat_id)
            self.telegram_server_running = True
            return
        self.stop_telegram_bot()
        bot = TelegramBot(self.telegram_bot_token, self.telegram_chat_id,
                          self._logger, self.handle_telegram_command,
                          source_problem=self._telegram_source_problem)
        try:
            running = bot.start()
        except Exception:
            bot.stop(wait=False)
            raise
        if self.shutting_down.is_set():
            bot.stop(wait=False)
            return
        with self.lock:
            # The lock the verifier detaches under.
            self.telegram_bot = bot
            self.telegram_server_running = running
            if not running:
                # Refused at getMe: no verification will run to say why.
                self.telegram_error = bot.last_error

    def _telegram_source_problem(self, token, chat_id):
        """Why a Telegram command through `token` from `chat_id` is refused
        under the settings committed by the last Save, or None.

        Read under the lock on_settings_save publishes under, so the three
        values are one Save's. The client asking may be one that Save has
        already replaced on paper and not yet stopped: it still gets the
        current answer.
        """
        with self.lock:
            enabled = self.enable_telegram
            current_token = self.telegram_bot_token
            current_chat = self.telegram_chat_id
        if not (enabled and token == current_token):
            return TELEGRAM_RETIRED_TEXT
        if str(chat_id) != str(current_chat):
            return TELEGRAM_OTHER_CHAT_TEXT
        return None

    def stop_telegram_bot(self):
        """Detach and stop the active Telegram client."""
        with self.lock:
            bot, self.telegram_bot = self.telegram_bot, None
            self.telegram_server_running = False
        if bot is not None:
            # Not waiting for its long poll: the replacing client ends it.
            # Shutdown, which must wait, stops the bot itself.
            bot.stop(wait=False)

    def telegram_send_with_reply(self, image=None, caption='',
                                 reply_buttons=0,
                                 disable_notification=False, confirm=None,
                                 bot=None, chat_id=None):
        """Send Telegram content with optional controls or confirmation.

        `bot` and `chat_id` pin the client and destination. Unpinned, a
        reply made while a command is being handled goes back through the
        client that command arrived on and to its chat (see
        telegram_bot.reply_target); anything else goes through the current
        client to the current chat.
        """
        if bot is None or chat_id is None:
            source_bot, source_chat = telegram_reply_target()
            if source_bot is not None:
                bot = bot or source_bot
                chat_id = chat_id or source_chat
        if bot is None:
            bot = self.telegram_bot
        if bot is None:
            return False
        keyboard = None
        if reply_buttons == 2:
            if not confirm:
                # Refusing is the safe direction: a Yes/No row with no
                # nonce cannot be answered, so sending one would offer the
                # user a button that never works.
                self._logger.error(
                    "Refusing to send a Telegram confirmation with no "
                    "token; this is a programming error.")
                return False
            keyboard = telegram_confirm_buttons(*confirm)
        elif reply_buttons == 4:
            # Read printer state directly so both channels show the same action.
            keyboard = telegram_buttons(
                paused=self._printer_state() == PrinterState.PAUSED,
                muted=self.alerts_muted)
        message_id = bot.send(caption=caption,
                              image=self._jpeg_file("telegram", image,
                                                    quality="web_low"),
                              keyboard=keyboard,
                              silent=disable_notification, chat_id=chat_id)
        return message_id is not None

    def telegram_send_draft(self, token, chat_id, image=None, caption=""):
        """Send with credentials that are NOT the saved ones, for Test."""
        telegram_send_draft(token, chat_id, image=image, caption=caption)

    def setup_discord_bot(self):
        """Restart Discord when enabled and fully configured."""
        self.stop_discord_bot()
        # A new pair is unchecked until _verify_channel answers for it.
        self.discord_error = None
        if self.shutting_down.is_set():
            return
        # See setup_telegram_bot: unticked means no gateway at all.
        if not (self.enable_discord and self.discord_bot_token
                and self.discord_channel_id):
            return
        bot = DiscordBot(self.discord_bot_token, self.discord_channel_id,
                         self._logger, self.handle_discord_command,
                         printer_id=self.printer_id)
        try:
            bot.start()
        except Exception:
            bot.stop(timeout=0)
            raise
        if self.shutting_down.is_set():
            bot.stop(timeout=0)
            return
        self.discord_bot = bot

    def stop_discord_bot(self):
        """Stop the Discord client, if one is running."""
        bot, self.discord_bot = self.discord_bot, None
        if bot is not None:
            bot.stop()

    def _media(self):
        """Every medium a message can go out through.

        (name, configured, muted, send) per medium. Adding a third service
        means adding a row here; it must never mean adding a call site.
        """
        media = (
            ("telegram",
             bool(self.enable_telegram and self.telegram_bot_token
                  and self.telegram_chat_id),
             bool(self.alerts_muted),
             self._send_telegram),
            ("discord",
             # Also while its setup runs: a Save leaves it without a client
             # for 3 to 8 s, and an alert of that moment must be tried
             # again, not dropped.
             bool(self.enable_discord
                  and (self.discord_bot is not None
                       or (self.discord_bot_token and self.discord_channel_id
                           and self.channel_setup_running("discord")))),
             bool(self.alerts_muted),
             self._send_discord),
            ("webhook",
             bool(self.enable_webhook and self.webhook_url
                  and not self.webhook_url_error(self.webhook_url)),
             bool(self.alerts_muted),
             self._send_webhook),
        )
        # No row without a browser: then nothing says a word about it.
        if self.push_ready():
            media += (("push", True, bool(self.alerts_muted),
                       self._send_push),)
        return media

    def _send_telegram(self, caption, image, buttons, silent, bot=None,
                       chat_id=None):
        """Send one Telegram message and return final success.

        `bot` and `chat_id` pin the client and destination a caller has
        just checked; see TelegramBot.send.
        """
        sent = bool(self.telegram_send_with_reply(
            image=image, caption=caption,
            reply_buttons=4 if buttons else 0,
            disable_notification=silent, bot=bot, chat_id=chat_id))
        return self._how_sent("telegram", image, sent)

    def _encoded(self, name, image, encode):
        """encode(image), the JPEG of `image` for the medium `name`, or None
        when that fails: then the message goes out as text, in the same try.

        An error in here is none of the network. It does not count as a try,
        and another one would only repeat it: the picture remembers that this
        medium has none of it, for the next try and for the next round.
        """
        without = image.__dict__.setdefault("pinozcam_no_jpeg", set())
        if name in without:
            return None
        try:
            return encode(image)
        except Exception as exc:                          # noqa: BLE001
            without.add(name)
            self._logger.error("Could not make the picture for %s; the "
                               "message goes as text: %s", name, exc)
            return None

    def _jpeg_file(self, name, image, **options):
        """The picture for a chat as an open JPEG file, or None."""
        def encode(image):
            stream = BytesIO()
            image.convert("RGB").save(stream, format="JPEG", **options)
            stream.seek(0)
            return stream
        return None if image is None else self._encoded(name, image, encode)

    def _how_sent(self, name, image, sent):
        """What a sender returns: SENT_AS_TEXT when a message went out
        without its picture (_encoded)."""
        if sent and image is not None and name in getattr(
                image, "pinozcam_no_jpeg", ()):
            return self.SENT_AS_TEXT
        return sent

    def _send_discord(self, caption, image, buttons, silent, bot=None):
        """One message to Discord. Returns False on failure.

        discord_deliver, not a notify-level helper: the mute check belongs
        to notify_all, which applies it to every medium by the same rule.
        """
        components = None
        if buttons:
            # Derived here rather than passed in, so the two media cannot be
            # given different ideas of whether the printer is paused.
            components = discord_buttons(
                self.printer_id,
                paused=self._printer_state() == PrinterState.PAUSED,
                muted=self.alerts_muted)
        return self._how_sent("discord", image, self.discord_deliver(
            bot=bot, image=image, caption=caption, components=components,
            silent=silent))

    def _send_webhook(self, caption, image, buttons, silent, payload,
                      picture_to):
        """One message to the saved webhook, which has no buttons and no
        silent messages; `payload` has the caption. Returns False when it was
        switched off since, SENT_AS_TEXT when the picture stayed here, and
        SENT_BEFORE when this address has accepted the message (its id)
        already: then it goes again only for a chat that did not get it.

        Asked at each try: a save since may have cleared Send Picture, or
        changed the address. The text follows the newest address, the picture
        goes only to `picture_to`, the one that it was allowed for.
        """
        with self.lock:
            on, url = self.enable_webhook, self.webhook_url
            allowed = self.webhook_picture and url == picture_to
            linked = self.webhook_picture_link and url == picture_to
            accepted = getattr(payload.get("id"), "accepted", set())
            if on and url in accepted:
                return self.SENT_BEFORE
        if not (on and url):
            return False
        picture = None
        if image is not None and (allowed or linked):
            picture = self._encoded("webhook", image, webhook.jpeg)
        if picture and linked:
            payload = self.webhook_picture_url(payload, picture)
        self.webhook_post(url, payload, picture if allowed else None)
        with self.lock:
            accepted.add(url)
        shown = picture and (allowed or "picture_url" in payload)
        return True if shown or image is None else self.SENT_AS_TEXT

    def _picture_address(self, jpeg):
        """The platform's link to this picture, or None: the message goes in
        any case. Only for a user who selected Send Picture Link."""
        try:
            return self.picture_link(jpeg)
        except Exception as exc:                            # noqa: BLE001
            self._logger.warning("No link to the picture: %s",
                                 type(exc).__name__)
            return None

    def webhook_picture_url(self, payload, jpeg):
        """`payload` with the link to this picture, if there is one."""
        link = self._picture_address(jpeg)
        return dict(payload, picture_url=link) if link else payload

    # The messages that browsers get, and what each title says about them.
    PUSH_TITLES = {
        "failure": "print failure",
        "action": "print failure",
        "action_failed": "pause or stop failed",
        "camera_lost": "camera lost",
        "camera_back": "the camera is back",
        "ai_error": "the AI does not work",
        "ai_back": "the AI works again",
        "printer_lost": "connection to the printer lost",
    }

    def _push_message(self, event, caption, about=None):
        """One message as a notification (Host.push_send): made with the
        message and not with each try, so its time is the event's."""
        label = self.printer_label()
        lines = caption.split("\n")
        if lines[0] == f"Printer: {label}":
            del lines[0]                    # the title says it
        return {"title": f"{label}: {self.PUSH_TITLES[event]}",
                "body": "\n".join(lines), "time": int(time.time() * 1000),
                "tag": (about.id if about is not None else None)
                or str(uuid.uuid4())}

    def _push_picture(self, image):
        """The address of the picture that a phone can open without a login,
        or None. Send Picture Link counts for browsers, too: now and when the
        picture was taken (_send_push)."""
        jpeg = (self._encoded("push", image, webhook.jpeg)
                if self.webhook_picture_link else None)
        return self._picture_address(jpeg) if jpeg else None

    def _send_push(self, caption, image, buttons, silent, message, state):
        """One notification to every registered browser; it has no buttons
        and no silent form. `state` is this message's own, for its tries: a
        browser that has it does not get it again, and the last try is a
        success when one of them has it."""
        state["tries"] += 1
        if image is not None and state["tries"] == 1 and state["linked"]:
            address = self._push_picture(image)
            if address:
                message["image"] = address
        last = state["tries"] >= self.NOTIFY_SEND_ATTEMPTS
        try:
            left = self.push_send(message, state["done"])
        except HostError:
            if not (last and state["done"]):
                raise
            left = 0
        if left and not last:
            raise HostError(f"{left} of the browsers did not take it.")
        if not state["done"]:
            return False
        return (True if image is None or "image" in message
                else self.SENT_AS_TEXT)

    def webhook_payload(self, event, caption, earlier=False, about=None):
        """The JSON object of one message, without its picture.

        Made with the message and not with each try: the next print can run
        at a later one. `earlier`: the message itself is about an earlier
        print, so it names neither the file nor the state of the one that
        runs now. The platform can show the next job before its start
        arrives here: a message about a known print (`about`) names that
        print's file, and no state of another job.
        """
        about = about or About()
        # With a lost printer its job is over, whatever the platform shows.
        lost = event == "printer_lost"
        try:
            status = printer_status_or_unknown(self, self._logger)
            state, shown = status.state, status.file
        except Exception:                                 # noqa: BLE001
            # An adapter bug must not keep an alert back.
            self._logger.exception("Could not read the printer status; the "
                                   "webhook message goes without it.")
            state = shown = None
        action = self.action
        if (earlier or about.refused
                or state in PrinterState.OF_A_JOB
                and (lost or shows_other_job(about.file, shown))):
            # `shown` is of the reading that `state` is from.
            state = None
        file = about.file
        if not (file or earlier or lost):
            file = shown
        if about.refused:
            action = 0
        return webhook.build_payload(
            event, caption, self.printer_label(),
            file.name if file is not None else None,
            None if state == PrinterState.UNKNOWN else state,
            action, self.plugin_version(), about.id or str(uuid.uuid4()))

    def _message_id(self, *key):
        """The MessageId of the message that `key` names: the same for the
        same key, and another one after a restart. Who can send the message
        again keeps it: what it knows is gone with the last reference."""
        space = self.__dict__.setdefault("_message_ids", uuid.uuid4())
        messages = self.__dict__.setdefault("_messages",
                                            weakref.WeakValueDictionary())
        name = str(uuid.uuid5(space, repr(key)))
        return messages.setdefault(name, MessageId(name))

    def webhook_post(self, url, payload, image):
        """POST one message to `url`, a saved or an unsaved address, with the
        picture `image` or its JPEG bytes. Raises webhook.WebhookError."""
        failed = True
        try:
            webhook.send(url, payload, image)
            failed = False
        finally:
            with self.lock:
                if url == self.webhook_url:
                    self.webhook_failed = failed

    # Messages one medium may have waiting. Small on purpose: this is an
    # alert channel, not a mail spool, and a backlog of stale spaghetti
    # warnings helps nobody. Overflow drops the OLDEST -- see _enqueue.
    NOTIFY_QUEUE_MAX = 8
    # How many times a worker retries one message before giving up on it.
    NOTIFY_SEND_ATTEMPTS = 3
    # What a sender returns for True when it left out the picture, or when an
    # earlier round of the same message was enough.
    SENT_AS_TEXT = "text only"
    SENT_BEFORE = "accepted in an earlier round"

    def _medium_worker(self, name, send, work):
        """Drain one medium's bounded queue in order."""
        while True:
            job = work.get()
            try:
                if job is None:                     # shutdown sentinel
                    return
                caption, image, buttons, silent, receipt, extra = job
                if self.shutting_down.is_set():
                    if receipt is not None:
                        receipt.report(False)
                    return
                sent = False
                started = time.monotonic()
                for attempt in range(1, self.NOTIFY_SEND_ATTEMPTS + 1):
                    try:
                        how = send(caption, image, buttons, silent, *extra)
                        if how:
                            sent = True
                            if how not in (self.SENT_AS_TEXT,
                                           self.SENT_BEFORE):
                                how = ("with a picture" if image
                                       else "text only")
                            self._logger.info(
                                "%s message sent in %.1f s (try %d, %s).",
                                name, time.monotonic() - started, attempt,
                                how)
                            break
                    except Exception as exc:        # noqa: BLE001
                        self._logger.error("%s message failed: %s", name,
                                           self.redact(str(exc)))
                    if attempt == self.NOTIFY_SEND_ATTEMPTS:
                        self._logger.error(
                            "Giving up on a %s message after %d attempts.",
                            name, attempt)
                        break
                    # The retry belongs here, not in the detection loop:
                    # one attempt per frame would make its spacing depend on
                    # how fast the board judges a picture.
                    if self.shutting_down.wait(2.0 * attempt):
                        # Shutting down mid-job: the message did not go out,
                        # and the receipt must not be left dangling.
                        if receipt is not None:
                            receipt.report(False)
                        return
                # The medium's FINAL word, success or exhausted retries --
                # this is what lets the alert path account for delivery
                # instead of for queueing.
                if receipt is not None:
                    receipt.report(sent)
            except Exception:                       # noqa: BLE001
                self._logger.exception("Notification worker error.")
            finally:
                work.task_done()

    def _enqueue(self, name, send, job):
        """Hand one message to a medium's worker. Never blocks.

        Returns True if it was accepted. A full queue drops the OLDEST
        waiting message rather than this one: the newest alert describes
        the printer as it is NOW, and the stale one it replaces described a
        state the user can no longer act on.

        The dropped message's receipt is reported only after
        notify_queue_lock is released: its on_settled may send again
        (DetectMixin._failure_text_settled, _alert_settled), which comes
        back here on this same thread, and the lock is not reentrant.
        """
        evicted_receipts = []
        try:
            return self._enqueue_locked(name, send, job, evicted_receipts)
        finally:
            for receipt in evicted_receipts:
                try:
                    receipt.report(False)
                except Exception:                       # noqa: BLE001
                    self._logger.exception(
                        "Receipt of a dropped message failed.")

    def _enqueue_locked(self, name, send, job, evicted_receipts):
        """_enqueue's part under notify_queue_lock. Receipts of dropped
        messages go to evicted_receipts, never reported here."""
        with self.notify_queue_lock:
            if self.shutting_down.is_set():
                return False
            entry = self.notify_queues.get(name)
            if entry is None:
                work = queue.Queue(maxsize=self.NOTIFY_QUEUE_MAX)
                thread = threading.Thread(
                    target=self._medium_worker, args=(name, send, work),
                    name=f"pinozcam-notify-{name}")
                thread.daemon = True
                self.notify_queues[name] = (work, thread)
                thread.start()
                entry = (work, thread)
            work = entry[0]
            while True:
                try:
                    work.put_nowait(job)
                    return True
                except queue.Full:
                    try:
                        evicted = work.get_nowait()
                        work.task_done()
                        self._logger.warning(
                            "%s queue is full; dropped the oldest waiting "
                            "message.", name)
                        if evicted is not None and evicted[4] is not None:
                            evicted_receipts.append(evicted[4])
                    except queue.Empty:
                        return False

    def stop_notification_workers(self, timeout=1.0):
        """Discard queued sends, wake every worker and join within timeout."""
        with self.notify_queue_lock:
            entries = list(self.notify_queues.items())
            self.notify_queues = {}

        for _name, (work, _thread) in entries:
            while True:
                try:
                    job = work.get_nowait()
                except queue.Empty:
                    break
                try:
                    if job is not None and job[4] is not None:
                        job[4].report(False)
                finally:
                    work.task_done()
            work.put_nowait(None)

        deadline = time.monotonic() + max(0.0, timeout)
        for name, (_work, thread) in entries:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                self._logger.warning(
                    "%s notification worker still running at shutdown.",
                    name)

    def _tell_later(self, again, muted=False, notice=None):
        """A message reached no chat: call `again()` once, on a thread of its
        own, after TELL_AGAIN_AFTER seconds. Never under self.lock.

        With `muted`, Mute kept the message back: no pause, `again()` is
        called when Unmute is pressed. Unmute ends a pause too.

        `again`, a method of this object, looks for itself if there is still
        something to tell, and it only queues messages. One call of it waits
        at a time: a new request starts the pause anew. With `notice` (see
        _notify_lasting) nothing changes if a newer one was sent since.
        """
        if self.shutting_down.is_set():
            return
        timer = None
        if not muted:
            timer = threading.Timer(TELL_AGAIN_AFTER, self._tell_now, (again,))
            timer.daemon = True
        with self.lock:
            if self._outdated(again, notice):
                return
            waiting = self.__dict__.setdefault("_telling_later", {})
            old, waiting[again] = waiting.get(again), timer
        if old is not None:
            old.cancel()
        if timer is not None:
            timer.start()
        elif not self.alerts_muted:
            # Unmute was pressed just before this.
            self._tell_now(again)

    def _outdated(self, again, notice):
        """Whether `again` has a newer notice than `notice`. Under self.lock."""
        return (notice is not None
                and self.__dict__.get("_lasting", {}).get(again) is not notice)

    def _tell_no_more(self, again, notice=None):
        """End the wait of `again()` without a call. Returns whether it still
        waited. `notice` as in _tell_later. Never under self.lock."""
        with self.lock:
            if self._outdated(again, notice):
                return False
            waiting = self.__dict__.get("_telling_later", {})
            if again not in waiting:
                return False
            timer = waiting.pop(again)
        if timer is not None:
            timer.cancel()
        return True

    def _tell_now(self, again):
        """Call `again()` now, if it still waits. Never under self.lock."""
        if self._tell_no_more(again) and not self.shutting_down.is_set():
            again()

    def _notify_lasting(self, text, again, event, state=0, file=None):
        """Queue a notice about a state that lasts, outside the alert quota.
        If no chat gets it, `again()` is called later (_tell_later). `state`
        is another number when the state has ended and come back: until then
        the same text is the same message to the webhook. `file` is that of
        the print it is about. Never under self.lock."""
        # A receipt can come late: the state has ended and come back since,
        # and `again` waits for the second notice. The first one ends no wait.
        notice = object()

        def settled(any_sent):
            if any_sent:
                self._tell_no_more(again, notice)
            else:
                self._tell_later(again, notice=notice)
        with self.lock:
            self.__dict__.setdefault("_lasting", {})[again] = notice
        self._tell_no_more(again)               # this notice is the newest
        message_id = self._message_id(event, self.print_serial, state, text)
        # Kept for its repetitions, until `again` has another notice.
        self.__dict__.setdefault("_lasting_ids", {})[again] = message_id
        attempted, _ = self.notify_all(text, buttons=True, wait=False,
                                       on_settled=settled, event=event,
                                       about=About(file, id=message_id))
        if not attempted and self.alerts_muted:
            self._tell_later(again, muted=True)

    def _set_muted(self, muted):
        """Mute or Unmute was pressed; it counts for every chat. After Unmute
        the chats are told what they missed, if it is still true."""
        self.alerts_muted = muted
        if muted:
            return
        with self.lock:
            waiting = list(self.__dict__.get("_telling_later", ()))
        for again in waiting:
            self._tell_now(again)

    def notify_all(self, caption, image=None, buttons=False, silent=False,
                   respect_mute=True, respect_confirm=False, only=None,
                   wait=True, on_settled=None, on_held=None, event="message",
                   earlier=False, about=None):
        """Send one message through every configured medium.

        Returns ``(attempted, delivered)``. With ``wait=False``, ``delivered``
        counts jobs accepted by workers, not messages delivered by transports.
        When supplied, ``on_settled(any_sent)`` reports the final result once
        all queued calls finish; the webhook's counts only when no chat is a
        target. ``only`` limits the targeted media.
        ``on_held(name)`` is called for each medium that only an open Yes/No
        question keeps the message from, before anything is sent.
        ``event`` is the kind of message, ``earlier`` says that it is about
        an earlier print, and ``about`` is its About; only the webhook tells
        them (webhook_payload), and browsers get only some kinds of messages
        (PUSH_TITLES).
        """
        if self.shutting_down.is_set():
            return 0, 0
        attempted = delivered = 0
        targets, chat_held = [], False
        for name, configured, muted, send in self._media():
            if only is not None and name not in only:
                continue
            if not configured:
                self._logger.info("No message to %s: it is off or not set "
                                  "up.", name)
                continue
            if name == "push" and event not in self.PUSH_TITLES:
                continue
            if respect_mute and muted:
                self._logger.info("No message to %s: alerts are muted.", name)
                continue
            # Hold off while a Yes/No is outstanding on THAT medium, so a new
            # alert does not push the question the user is answering off
            # their screen. Per medium, so a pending Discord question does
            # not silence Telegram.
            if respect_confirm and self._confirm_pending(name):
                self._logger.info("No message to %s: a Yes/No question is "
                                  "still open there.", name)
                chat_held = True
                if on_held is not None:
                    on_held(name)
                continue
            attempted += 1
            picture, extra = image, ()
            if name == "webhook":
                with self.lock:
                    picture = (image if self.webhook_picture
                               or self.webhook_picture_link else None)
                    picture_to = self.webhook_url
                if about is not None and about.picture_to is not None:
                    picture_to = about.picture_to
                try:
                    extra = (self.webhook_payload(event, caption, earlier,
                                                  about), picture_to)
                except Exception:                           # noqa: BLE001
                    # The chats still get theirs.
                    self._logger.exception("The webhook message failed.")
                    continue
            elif name == "push":
                linked = about.linked if about is not None else None
                if linked is None:
                    linked = self.webhook_picture_link
                extra = (self._push_message(event, caption, about),
                         {"tries": 0, "done": set(), "linked": linked})
            if not wait:
                targets.append((name, send, picture, extra))
                continue
            try:
                sent = send(caption, picture, buttons, silent, *extra)
                self._logger.info("Message to %s %s.", name,
                                  "sent" if sent else "not sent")
                if sent:
                    delivered += 1
            except Exception as exc:                        # noqa: BLE001
                self._logger.error("%s message failed: %s", name,
                                   self.redact(str(exc)))
        if not wait and targets:
            # The receipt's expected count must be final BEFORE the first
            # job is queued: a worker can report the moment its job lands,
            # and an expected count still growing at that point would fire
            # on_settled early. Hence the two phases.
            #
            # Next to a chat the webhook does not count: a receiver in the
            # home network also answers while no chat can be reached, and
            # one that hangs would hold back the chats' result. That is also
            # so while a chat only waits for the answer to its question.
            counted = {target[0] for target in targets}
            if chat_held or counted & {"telegram", "discord"}:
                counted.discard("webhook")
            settling = None
            if on_settled is not None and counted:
                settling = AlertReceipt(len(counted), on_settled,
                                        self._logger)
            for name, send, picture, extra in targets:
                receipt = settling if name in counted else None
                try:
                    accepted = self._enqueue(
                        name, send,
                        (caption, picture, buttons, silent, receipt, extra))
                except Exception as exc:                  # noqa: BLE001
                    self._logger.error(
                        "%s message could not be queued: %s", name,
                        self.redact(str(exc)))
                    accepted = False
                self._logger.info("Message to %s %s.", name,
                                  "queued" if accepted else "not queued")
                if accepted:
                    delivered += 1
                elif receipt is not None:
                    # Never queued, never will be sent -- the receipt hears
                    # it here or waits forever.
                    receipt.report(False)
            if on_settled is not None and not counted and delivered:
                on_settled(False)       # the webhook alone has it
        return attempted, delivered

    def discord_deliver(self, image=None, caption="", components=None,
                        silent=False, bot=None):
        """Post one Discord message via the bot transport.

        `bot` pins the client (a Test that has just checked it); by default
        the current one.
        """
        if bot is None:
            bot = self.discord_bot
        if bot is None:
            return False
        stream = self._jpeg_file("discord", image)
        # Buttons only while the gateway is up. A button whose click goes
        # nowhere is worse than no button: Discord answers the user with
        # "The application did not respond in time", which reads as a broken
        # plugin rather than a dropped connection.
        if components and not bot.connected:
            components = None
        return bot.send(content=caption, image=stream, components=components,
                        silent=silent)

    def _printer_state(self):
        """The printer's normalised state; unknown when the platform
        cannot say (a missing hook still raises -- see host.py)."""
        return printer_status_or_unknown(self, self._logger).state

    def _action_state_problem(self, action):
        """Return why action is invalid for the current printer state."""
        return self._state_problem(action, self._printer_state())

    def _state_problem(self, action, state):
        """_action_state_problem for a state that has been read already."""
        if state == PrinterState.UNKNOWN:
            # Not "no active print": the print may well be running. Asking
            # anyway is the one thing not to do with a state nobody knows.
            return ("PiNozCam cannot tell what {} is doing right now, so it "
                    "did not ask it to {}.".format(self.printer_label(),
                                                   action))
        # Named, because several printers can share one chat.
        no_job = "There is no active print job on {}.".format(
            self.printer_label())
        if action == "pause":
            if state in (PrinterState.PRINTING, PrinterState.RESUMING):
                return None
            if state in (PrinterState.PAUSED, PrinterState.PAUSING):
                return "The print on {} is already paused.".format(
                    self.printer_label())
            return no_job
        if action == "resume":
            if state in (PrinterState.PAUSED, PrinterState.PAUSING):
                return None
            if state in (PrinterState.PRINTING, PrinterState.RESUMING):
                return "The print on {} is not paused.".format(
                    self.printer_label())
            return no_job
        if action == "stop":
            if state in PrinterState.ACTIVE:
                return None
            return no_job
        return None

    def _print_now(self):
        """The print a question asked now is about, and the printer's state:
        ((the core's number of the print, the tracker's mark, the file that
        the platform shows), state). State and file are of one status read,
        so they are of one print. The numbers are read before it: should the
        print change meanwhile, the three do not match and _is_print
        refuses."""
        serial = getattr(self, "print_serial", 0)
        mark = self.action_tracker.mark()
        status = printer_status_or_unknown(self, self._logger)
        return (serial, mark, status.file), status.state

    def _ask_confirm(self, command, channel):
        """Make the Yes/No question for the button `command` ("pause" or
        "stop"). Returns (action, nonce, problem): Pause is Resume while the
        printer is paused, and `problem` says why nothing is asked.

        No offer for a printer that cannot honour it: a Yes/No over an idle
        printer is a live Stop button waiting for the NEXT print to start
        inside its TTL. And none for a print that the platform cannot name:
        its Yes could be for any print.
        """
        asked, state = self._print_now()
        action = ("resume" if command == "pause"
                  and state == PrinterState.PAUSED else command)
        problem = self._state_problem(action, state)
        if problem is None and not self._known_file(asked[2]):
            problem = self._state_problem(action, PrinterState.UNKNOWN)
        if problem is not None:
            return action, None, problem
        return action, self._issue_confirm(action, channel, asked), None

    @staticmethod
    def _known_file(file):
        return file is not None and bool(file.path or file.name)

    def _is_print(self, asked, file):
        """True while the print of _print_now() still runs, `file` being
        what the platform shows now. **Caller holds action_gate**, so no
        print starts in the core meanwhile.

        Stricter than a printer action of the detection (same_job): there,
        what nobody knows is no difference, and another file on the
        printer's own storage may be the same job. Here both files must be
        known and the same, and the platform must say the same of their
        storage: the user can answer again, and a wrong stop cannot be
        undone. The same file printed again is not told apart until its
        start, or the end before it, has reached the core; a start that waits
        for this gate has.
        """
        serial, mark, asked_file = asked
        return (serial == getattr(self, "print_serial", 0)
                and mark == self.action_tracker.mark()
                and not self.action_tracker.starts
                and self._known_file(asked_file) and self._known_file(file)
                and asked_file.on_printer == file.on_printer
                and same_job(asked_file, file) is True)

    def _request_action(self, action, channel, reply, follow_up, asked):
        """Ask the platform for a confirmed action and answer the user.

        `asked` is the print the user confirmed it for (_print_now). That
        print and its state are checked right before the platform is asked,
        and the print once more by the platform (Host.pause_print): the next
        print may have taken its place since the question.
        reply(text) answers now: "request sent", the refusal, or "could not
        confirm". Accepted means the platform took the request, not that
        the printer did it;
        follow_up(text) is how to reach the same chat when the platform
        reports the outcome (print_event); a Save that changes
        `channel` retires it. Returns whether the platform took it.
        """
        hook = {"pause": self.pause_print, "resume": self.resume_print,
                "stop": self.cancel_print}[action]
        watch = None
        try:
            # Under action_gate, like a printer action of the detection: a
            # print start takes it too. No message is sent in here.
            with self.action_gate:
                status = printer_status_or_unknown(self, self._logger)
                problem = (self._state_problem(action, status.state)
                           if status.state == PrinterState.UNKNOWN
                           or self._is_print(asked, status.file)
                           else self.CONFIRM_STALE_TEXT)
                if problem is None:
                    # Registered before the request: a platform may deliver
                    # the outcome before the hook returns (OctoPrint fires
                    # PrintResumed inside resume_print). It is about the
                    # print the platform shows now.
                    watch = self.action_tracker.add(
                        self.ACTION_EVENT[action], channel, follow_up,
                        time.monotonic() + self.ACTION_WATCH_SECONDS,
                        status.file)
                    ask_printer(hook, lambda file: self._is_print(asked, file))
        except OtherJob:
            self.action_tracker.retire(watch)
            problem = self.CONFIRM_STALE_TEXT
        except PrinterActionUnconfirmed as exc:
            # Maybe taken: the watch stays, so the outcome still reaches
            # this chat if the printer does it (and an ending print drops it).
            self._logger.warning("Could not confirm the printer took %s: %s",
                                 action, self.redact(str(exc)))
            try:
                reply(self.ACTION_UNCONFIRMED_TEXT.format(
                    printer=self.printer_label(), action=action, detail=exc))
            finally:
                self._action_replied(watch)
            return False
        except PrinterActionError as exc:
            self.action_tracker.retire(watch)
            self._logger.warning("The printer did not take %s: %s", action,
                                 self.redact(str(exc)))
            reply(self.ACTION_FAILED_TEXT.format(
                action=action, printer=self.printer_label(), reason=exc))
            return False
        except BaseException:
            # A hook nobody wrote, or a bug: nothing will settle this request.
            if watch is not None:
                self.action_tracker.retire(watch)
            raise
        if problem is not None:
            self._logger.info("The confirmed %s was not sent to the printer: "
                              "%s", action, problem)
            reply(problem)
            return False
        try:
            reply(self.ACTION_SENT_TEXT[action].format(
                printer=self.printer_label()))
        finally:
            self._action_replied(watch)
        return True

    def _action_replied(self, watch):
        """The first reply is out: if the outcome came first, send it now,
        on this thread, so it still arrives second."""
        text = watch.replied()
        if text is not None:
            self._send_action_outcome(watch, text)

    def _track_print_event(self, event, file=None):
        """Count a print event (a PrintEvent name, and the job's PrintFile
        when known). Returns False when it is a late event of an earlier
        print than the one running, else True.

        print_event (lifecycle.py) calls this first for every print event,
        before any slow work, so the event is counted against the print it
        belongs to (ActionTracker), and each chat whose confirmed action on
        that print it completes is told. Called on the platform's event
        thread: an outcome whose first reply is already out goes on a
        thread of its own (OUTCOME_THREAD); one still waiting for its reply
        is sent by the request's thread right after it.
        """
        # Read before the tracker's lock: it is a call into the platform.
        agrees = (self.action_tracker.unclear(event, file)
                  and self._platform_agrees(event))
        current, due = self.action_tracker.event(event, file,
                                                 time.monotonic(), agrees)
        if not due:
            return current
        text = self.ACTION_DONE_TEXT[event].format(printer=self.printer_label())
        ready = [watch for watch in due if watch.outcome(text) is not None]
        if ready:
            threading.Thread(target=self._send_action_outcomes,
                             args=(ready, text), name=OUTCOME_THREAD,
                             daemon=True).start()
        return current

    # Seconds the platform's state may come after its event: OctoPrint 2.0
    # fires the failed print of a lost printer from a thread of its own while
    # it changes the state.
    STATE_FOLLOWS_WITHIN = 1.0

    def _platform_agrees(self, event):
        """True when the platform's state is the one `event` reports. An
        unknown state proves nothing: a print that may still be running is
        watched on. Holds the event thread for STATE_FOLLOWS_WITHIN at most,
        and only for an event whose file does not tell its print."""
        until = time.monotonic() + self.STATE_FOLLOWS_WITHIN
        while True:
            state = self._printer_state()
            if event == PrintEvent.PAUSED:
                agrees = state in (PrinterState.PAUSING, PrinterState.PAUSED)
            elif event == PrintEvent.RESUMED:
                agrees = state in (PrinterState.RESUMING, PrinterState.PRINTING)
            else:
                agrees = (state != PrinterState.UNKNOWN
                          and state not in PrinterState.ACTIVE)
            if agrees or time.monotonic() >= until:
                return agrees
            time.sleep(0.05)

    def _send_action_outcomes(self, watches, text):
        """Send one outcome to each chat that asked."""
        for watch in watches:
            self._send_action_outcome(watch, text)

    def _send_action_outcome(self, watch, text):
        if self.shutting_down.is_set() or not self.action_tracker.owns(watch):
            return
        try:
            watch.follow_up(text)
        except Exception:                               # noqa: BLE001
            self._logger.exception("Could not send the outcome of a "
                                   "confirmed action.")

    def _telegram_follow_up(self):
        """Reach the chat this command came from, later, from any thread --
        or nobody, once that client or chat is not the configured one."""
        source_bot, source_chat = telegram_reply_target()
        bot = source_bot or self.telegram_bot
        chat = source_chat or (bot.chat_id if bot is not None else None)

        def follow_up(text):
            if bot is None or bot is not self.telegram_bot:
                return
            # A chat-only Save keeps the client (setup_telegram_bot), so
            # the client alone does not say the chat is still configured.
            if self._telegram_source_problem(bot.token, chat) is not None:
                return
            self.telegram_send_with_reply(
                caption=text, reply_buttons=0, disable_notification=True,
                bot=bot, chat_id=chat)
        return follow_up

    def _discord_follow_up(self):
        """As _telegram_follow_up, for the Discord channel. Every Discord
        settings change builds a new client (setup_discord_bot)."""
        bot = self.discord_bot

        def follow_up(text):
            if bot is None or bot is not self.discord_bot:
                return
            bot.send(content=text, silent=True)
        return follow_up

    def handle_discord_command(self, command, interaction):
        """Run one command, from a button click or a typed message.

        interaction is None for typed commands, in which case replies go to
        the channel instead of back through the interaction token.
        """
        def reply(text, components=None, image=None):
            """Send one reply to an interaction or channel."""
            stream = self._jpeg_file("discord", image)
            bot = self.discord_bot
            if interaction is not None and bot is not None:
                bot.followup(interaction, text, components=components,
                             image=stream, silent=True)
            elif bot is not None:
                bot.send(content=text, image=stream, components=components,
                         silent=True)

        if command.startswith("confirm:"):
            parts = command.split(":")
            action = parts[1] if len(parts) > 1 else ""
            token = parts[2] if len(parts) > 2 else ""
            verdict, asked = self._consume_confirm(action, token, "discord")
            if verdict == "stale":
                self._logger.warning(
                    "Ignoring a Discord %s button that does not match the "
                    "current request (earlier print, already used, or "
                    "withdrawn by Cancel).", action or "confirm")
                reply(self.CONFIRM_STALE_TEXT, components=[])
                return
            if verdict == "expired":
                reply("That request expired. Press it again if you still "
                      "want it.", components=[])
                return
            # The print state may have changed since confirmation was offered.
            problem = self._action_state_problem(action)
            if problem is not None:
                self._logger.info(
                    "Discord confirmation of %s refused: %s", action,
                    problem)
                reply(problem, components=[])
                return
            self._logger.info("Discord user confirmed %s", action)
            self._request_action(action, "discord",
                                 lambda text: reply(text, components=[]),
                                 self._discord_follow_up(), asked)
            return
        if command.startswith("cancel"):
            # Cancel must invalidate the paired confirmation nonce.
            parts = command.split(":")
            action = parts[1] if len(parts) > 1 else ""
            token = parts[2] if len(parts) > 2 else None
            if action:
                self._drop_confirm(action, token, channel="discord")
            else:
                # An old message whose button predates the action-carrying
                # id. Withdraw everything rather than leave a live Yes.
                self._new_confirm_scope()
            reply("Never mind.", components=[])
            return

        if command == "help":
            reply(self.DISCORD_HELP)
        elif command == "status":
            title, state, progress, nozzle, bed, meta = self.get_printer_status()
            body = (f"Printer: {title}\nStatus: {state}\nProgress: {progress}\n"
                    f"Nozzle: {nozzle}\u00b0C\nBed: {bed}\u00b0C")
            if meta:
                body += "\nFile: {}".format(meta.get("name", "Unknown"))
            reply(body)
        elif command == "check":
            # Camera and printer availability are independent.
            image, caption = self.check_reply()
            # _printer_state(), the one way this file asks, so the label on
            # this row cannot disagree with an alert's row.
            reply(caption, image=image,
                  components=discord_buttons(
                      self.printer_id,
                      paused=self._printer_state() == PrinterState.PAUSED,
                      muted=self.alerts_muted))
        elif command in ("mute", "unmute"):
            # One target-state flag mutes both media idempotently.
            self._set_muted(command == "mute")
            # The same text in both chats, from one constant. It says "all
            # alerts", because one Mute counts for both.
            reply(self.MUTED_TEXT if self.alerts_muted else self.UNMUTED_TEXT)
        elif command in ("pause", "resume", "stop"):
            # A confirmation step, for the same reason the Telegram path has
            # one: a mis-tap should not end a nine-hour print. The buttons
            # make it one more tap rather than a typed word.
            action, token, problem = self._ask_confirm(command, "discord")
            if problem is not None:
                reply(problem)
                return
            reply(f"Confirm: {action} the print? "
                  f"(valid for {self.CONFIRM_TTL}s)",
                  components=discord_confirm_buttons(
                      self.printer_id, action, token))

    def _discord_status(self):
        """Return the Discord status-chip state: UNSET without a token and
        channel, OFF when set up but switched off."""
        if not (self.discord_bot_token and self.discord_channel_id):
            return "UNSET"
        if not self.enable_discord:
            return "OFF"
        bot = self.discord_bot
        # Ahead of MUTED: muted or not, it cannot post. discord_error is
        # the channel check's refusal, post_error a refused post.
        if bot is not None and (self.discord_error
                                or getattr(bot, "post_error", None)):
            return "FAILED"
        if self.alerts_muted:
            return "MUTED"
        if bot is None:
            # Configured but not set up YET is not the same as not
            # configured -- see channel_setup_running().
            if (self.discord_bot_token and self.discord_channel_id
                    and self.channel_setup_running("discord")):
                return "CONNECTING"
            return "OFF"
        if bot.connected:
            return "ON"
        return "FAILED" if bot.last_error else "CONNECTING"

    def _webhook_status(self):
        """The webhook's status chip: UNSET without an address, OFF when
        switched off, ERROR when the last message did not arrive."""
        if not self.webhook_url:
            return "UNSET"
        if not self.enable_webhook:
            return "OFF"
        if self.webhook_failed or self.webhook_url_error(self.webhook_url):
            return "ERROR"
        return "MUTED" if self.alerts_muted else "ON"

    def check_reply(self):
        """Build the shared Telegram/Discord camera and printer reply."""
        title, state, progress, nozzle_temp, bed_temp, file_metadata = (
            self.get_printer_status())
        caption = (f"Printer: {title}\nStatus: {state}\n"
                   f"Progress: {progress}\nNozzle Temp: {nozzle_temp}°C\n"
                   f"Bed Temp: {bed_temp}°C")
        if file_metadata:
            caption += f"\nFile: {file_metadata.get('name', 'Unknown')}"
        # The user-facing view is unmasked; camera failures use a placeholder.
        try:
            image = self.current_view_image()
        except Exception as exc:                        # noqa: BLE001
            self._logger.warning("Check could not get a frame: %s",
                                 self.redact(str(exc)))
            image = None
        if image is None:
            caption += ("\n⚠️ No camera connected -- failure detection is "
                        "blind, but the print above is unaffected.")
            image = self.create_no_camera_image()
        return image, caption

    def printer_label(self):
        """Return the appearance name or a stable short instance label."""
        name = self.instance_name()
        if name and str(name).strip():
            return str(name).strip()
        if self.printer_id:
            return f"printer-{self.printer_id[:8]}"
        # No name and no id yet: only reachable before the first settings
        # load, and "Unnamed" is at least not the word None.
        return "Unnamed printer"

    # Normalised state -> what the user reads, and whether the job's
    # progress means anything in it.
    STATE_TEXT = {
        PrinterState.PRINTING: ("🖨️ Printing", True),
        PrinterState.PAUSING: ("⏸️ Pausing", True),
        PrinterState.PAUSED: ("⏸️ Paused", True),
        PrinterState.RESUMING: ("▶️ Resuming", True),
        PrinterState.FINISHING: ("⏹️ Finishing", True),
        PrinterState.IDLE: ("⏹️ Idle", False),
        PrinterState.CONNECTING: ("🔌 Connecting to the printer", False),
        # The disconnected states have names and are not "Unknown". The
        # printer and the camera can fail independently, and the user looks
        # here to see which one it is. It also changes what the buttons can
        # do: Pause and Stop have nothing to command.
        PrinterState.DISCONNECTED: ("🔌 Printer disconnected", False),
        PrinterState.ERROR: ("🔌 Printer disconnected (error)", False),
    }

    def get_printer_status(self):
        """Return job progress, temperatures and current-file metadata."""
        title = self.printer_label()
        status = printer_status_or_unknown(self, self._logger)
        state, has_progress = self.STATE_TEXT.get(status.state, (None, False))
        if state is None:
            # Unknown: better to show the platform's own word than to hide
            # it behind a question mark alone.
            state = "❓ {}".format(status.raw or "Unknown")
        progress = status.progress if has_progress else 0
        progress = f"{progress:.1f}%" if progress is not None else "0.0%"
        nozzle_temp = (status.temperatures.get("tool0") or Temperature()).actual
        bed_temp = (status.temperatures.get("bed") or Temperature()).actual
        file_metadata = ({"name": status.file.name, "path": status.file.path,
                          "on_printer": status.file.on_printer}
                         if status.file is not None else {})
        return (title, state, progress,
                0 if nozzle_temp is None else nozzle_temp,
                0 if bed_temp is None else bed_temp, file_metadata)

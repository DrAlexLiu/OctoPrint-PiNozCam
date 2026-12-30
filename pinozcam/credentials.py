"""Credential helpers shared by transport modules.

This file contains only local validation and safe redaction helpers used by
notifications and UI validation paths.
"""

import re
import threading
from urllib.parse import urlsplit

# Match known credential-like text fragments so logs stay safe.
SECRET_RE = re.compile(
    r"(?:/webhooks/\d+/[\w-]+)"
    r"|(?:/interactions/\d+/[\w.-]+)"
    r"|(?:/api/webhook/[^\s\"'<>]+)"
    r"|(?:/__pinozcam_picture/[^\s\"'<>]+)"
    r"|(?:/bot\d+:[\w-]+)"
    r"|(?:\b\d{5,20}:[\w-]{30,}\b)"
    r"|(?:\b[\w-]{24,28}\.[\w-]{6}\.[\w-]{27,}\b)"
    r"|(?://[^/\s:@]+:[^/\s@]+@)")

TELEGRAM_TOKEN_RE = re.compile(r"^\d{6,}:[\w-]{30,}$")
TELEGRAM_CHAT_RE = re.compile(r"^-?[0-9]{5,}$")

DISCORD_CHANNEL_RE = re.compile(r"^[0-9]{17,19}$")
# Discord's API accepts ids up to 2**63 - 1 (NUMBER_TYPE_MAX above it),
# so no 20-digit id can reach a channel.
DISCORD_ID_MAX = 2 ** 63 - 1
DISCORD_TOKEN_RE = re.compile(r"^[\w-]{24,28}\.[\w-]{6}\.[\w-]{27,}$")


def telegram_chat_id_error(value):
    """Validate Telegram chat-id shape.

    Empty values are valid and treated as "not configured".
    """
    value = "" if value is None else str(value).strip()
    if value and not TELEGRAM_CHAT_RE.match(value):
        return ("Telegram Chat ID must be at least 5 digits, optionally "
                "starting with a minus sign for a group.")
    return None


def discord_channel_id_error(value):
    """Validate Discord channel-id shape.

    Empty values are valid and treated as "not configured".
    """
    value = "" if value is None else str(value).strip()
    if value and not (DISCORD_CHANNEL_RE.match(value)
                      and int(value) <= DISCORD_ID_MAX):
        return ("Discord Channel ID must be 17-19 digits, at most "
                "9223372036854775807.")
    return None


# The hosts that http:// may go to: they are in the own network by their look,
# and few of them have a certificate. A private IP address (100.64.0.0/10 is
# Tailscale), a name without a dot, or an ending that no public name has. A
# number alone is an IP address in another spelling. The page has the same
# pattern, test_webhook.py compares them.
HOME_HOST = (
    r"^(?:(?:::ffff:)?(?:(?:10|127)(?:\.[0-9]{1,3}){3}"
    r"|(?:192\.168|169\.254|172\.(?:1[6-9]|2[0-9]|3[01])"
    r"|100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7]))(?:\.[0-9]{1,3}){2})"
    r"|::1|(?:f[cd][0-9a-f]{2}|fe[89ab][0-9a-f]):.*"
    r"|(?![0-9]+\.?$|0x)[a-z0-9_-]+\.?"
    r"|[a-z0-9_.-]+\.(?:local|lan|home|home\.arpa|internal|intranet|private"
    r"|localdomain|localhost|fritz\.box|ts\.net)\.?)$")
WEBHOOK_URL_PROBLEM = (
    "Webhook URL must start with https:// and have a host. http:// works only "
    "for an address in your own network, for example http://192.168.1.20:8123.")


def webhook_url_error(value):
    """Validate a webhook address. The sentence quotes nothing of it.

    Empty values are valid and treated as "not configured".
    """
    value = "" if value is None else str(value).strip()
    if not value:
        return None
    try:
        parts = urlsplit(value)
        # .port raises ValueError for anything but a port number. requests
        # ends the host at a backslash, urlsplit does not, and that one
        # removes a tab or a line break: looked for in the text itself. The
        # page has the same characters: \s is another set there, so both name
        # those that only one of them has.
        valid = (parts.scheme in ("http", "https") and parts.hostname
                 and parts.port != 0
                 and not re.match(r"[^/]*//[^/?#]*[\\\s\x1c-\x1f\x85\ufeff]", value)
                 and (parts.scheme == "https"
                      or re.match(HOME_HOST, parts.hostname)))
    except ValueError:
        valid = False
    if not valid:
        return WEBHOOK_URL_PROBLEM
    return None


# What redact() hides of the webhook addresses seen lately, as patterns, the
# newest last. No general pattern can find them: any path can be a secret.
WEBHOOK_PATTERNS_MAX = 100
_webhook_lock = threading.Lock()
_webhook_patterns = []
_webhook_re = None


def hide_webhook_url(url):
    """Have redact() hide the login, the path and the query of this webhook
    address from now on, together and alone."""
    global _webhook_patterns, _webhook_re
    rest = str(url or "").partition("://")[2]
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    target = rest[len(authority):].partition("#")[0]
    path, _, query = target.partition("?")
    # Not "/" and the like: they hide nothing and every line has them. And
    # not a longer path that only starts the same.
    found = [re.escape(part) + r"(?![\w/-])"
             for part in (target, path, query) if len(part) > 3]
    if "@" in authority:
        found.append(re.escape(authority.rpartition("@")[0] + "@"))
    if not found:
        return
    with _webhook_lock:
        kept = [p for p in _webhook_patterns if p not in found]
        _webhook_patterns = (kept + found)[-WEBHOOK_PATTERNS_MAX:]
        # The longest first: an address before its parts.
        _webhook_re = re.compile("|".join(
            sorted(_webhook_patterns, key=len, reverse=True)))


def is_refusal(status):
    """Whether an HTTP status says that the credentials are wrong, and not
    only that the service is busy (429) or has an error of its own."""
    return 400 <= status < 500 and status not in (408, 429)


def redact(text):
    """Redact credential-like fragments before writing to logs."""
    if not text:
        return text
    text = str(text)
    if _webhook_re is not None:
        text = _webhook_re.sub("<redacted>", text)
    return SECRET_RE.sub("<redacted>", text)


def describe_pieces(value):
    """Return a shape summary for user-facing errors without leaking secrets."""
    pieces = value.split()
    if not pieces:
        return "nothing but whitespace"
    if len(pieces) == 1:
        return f"one piece of {len(pieces[0])} characters"

    def kind(part):
        """Name one piece's character class, without quoting it."""
        if part.isdigit():
            return "digits"
        if part.isalpha():
            return "letters"
        return "mixed"

    lengths = ", ".join(str(len(part)) for part in pieces[:-1])
    kinds = ", ".join(kind(part) for part in pieces)
    return (f"{len(pieces)} pieces of {lengths} and "
            f"{len(pieces[-1])} characters ({kinds})")


def describe_telegram_problem(token, chat_id):
    """Describe why Telegram credentials cannot be used yet, or return None."""
    if not token:
        return ("the Telegram Bot Token field is empty. Get one from "
                "@BotFather with /mybots -> your bot -> API Token.")
    if not chat_id:
        return ("the Telegram Chat ID field is empty. Send your bot any "
                "message first, then read the id from "
                "api.telegram.org/bot<TOKEN>/getUpdates.")
    if ":" not in token and any(ch.isspace() for ch in token):
        repaired = re.sub(r"\s+", ":", token, count=1)
        if TELEGRAM_TOKEN_RE.match(repaired):
            return ("the Bot Token has a space where its colon should be. "
                    "Everything else is there -- replace that space with a "
                    "colon, so it reads <digits>:<the rest>.")
        return ("the Bot Token has no colon and contains whitespace. "
                f"What arrived is {describe_pieces(token)}. A token is one "
                "piece: 6 or more digits, a colon, then about 35 letters, "
                "digits, underscores or dashes.")
    if any(ch.isspace() for ch in token):
        return ("the Bot Token contains a space or a line break: it "
                f"arrived as {describe_pieces(token)}. A token has none -- "
                "re-copy it from @BotFather in one piece.")
    if TELEGRAM_CHAT_RE.match(token):
        return ("the Bot Token field holds what looks like a chat id "
                f"({len(token)} digits, no colon). The two fields may be "
                "swapped: a token looks like 123456789:AA... ")
    if ":" not in token:
        return ("the Bot Token has no colon. A token is the bot's numeric "
                "id, then a colon, then about 35 more characters -- this "
                f"value is {len(token)} characters with no colon, so it "
                "looks like only part of one was pasted.")
    if not TELEGRAM_TOKEN_RE.match(token):
        head, _, tail = token.partition(":")
        return (f"the Bot Token is not the right shape: {len(head)} digits "
                f"before the colon and {len(tail)} characters after it. "
                "BotFather issues 6 or more digits and about 35 characters.")
    chat_error = telegram_chat_id_error(chat_id)
    if chat_error:
        return chat_error
    return None


def describe_discord_problem(token, channel_id):
    """Describe why Discord credentials cannot be used yet, or return None."""
    if not token and not channel_id:
        return ("both Discord fields are empty. Create an application at "
                "discord.com/developers, add a Bot, copy its token, and "
                "invite it to your server; then right-click the channel "
                "and Copy Channel ID.")
    if not token:
        return ("the Discord Bot Token field is empty. The Channel ID "
                "alone cannot send anything -- both are needed.")
    if not channel_id:
        return ("the Discord Channel ID field is empty. Turn on Developer "
                "Mode in Discord (User Settings -> Advanced), then "
                "right-click the channel and Copy Channel ID.")
    if (DISCORD_CHANNEL_RE.match(token)
            and DISCORD_TOKEN_RE.match(channel_id)):
        return ("the two Discord fields look swapped -- the Bot Token "
                "field holds a channel id and the Channel ID field holds "
                "a token.")
    channel_error = discord_channel_id_error(channel_id)
    if channel_error:
        if channel_id.startswith("http"):
            return ("the Channel ID is a URL, not an id. A channel link "
                    "ends with the id; Copy Channel ID gives just the "
                    "digits.")
        return (f"{channel_error} Right-click the channel -> Copy Channel ID, with "
                "Developer Mode on.")
    if not DISCORD_TOKEN_RE.match(token):
        if any(ch.isspace() for ch in token):
            return ("the Bot Token contains whitespace. What arrived is "
                    f"{describe_pieces(token)}. A token is one piece of "
                    "three dot-separated parts.")
        parts = len(token.split("."))
        return ("the Bot Token is not the expected shape. A token is three "
                f"parts separated by dots; what arrived is {len(token)} "
                f"characters in {parts} parts. Copy the token "
                "from the Bot page, not the Client Secret or the "
                "Application ID from the General Information page.")
    return None

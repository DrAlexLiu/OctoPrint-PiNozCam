"""The webhook: one HTTP POST with JSON per message, to an address of the user.

Home Assistant, Node-RED, n8n and the like start an automation from it. It is
one-way: no buttons and no answers. The path of such an address is what makes
it secret, so no error text and no log line has a part of it.

Part of the shared core: NotifyMixin gives it the values, this file knows the
format of the message and the transport.
"""

import base64
import ipaddress
import json
import logging
import re
import socket
from datetime import datetime
from http.client import responses
from io import BytesIO
from urllib.parse import urlsplit

import requests

from . import credentials

# Seconds to connect, and to wait for the answer.
TIMEOUT = (5, 10)
# The Action on Failure (settings_schema "action") by name.
ACTIONS = ("none", "pause", "stop")
# The longest JPEG. A template of Home Assistant can hold 262,144 characters:
# the message and this picture as base64 fit.
PICTURE_MAX = 180_000


class WebhookError(Exception):
    """The message was not accepted. The text names no part of the address."""


class _HideAddress(logging.Filter):
    """urllib3 writes the path of every request in its DEBUG lines, and the
    address in its warning about an answer with a malformed header."""

    def filter(self, record):
        text = record.getMessage()
        hidden = credentials.redact(text)
        if hidden != text:
            record.msg, record.args = hidden, ()
        return True


# One by one: a logger's filter does not see the lines of the loggers below it.
for _name in ("connection", "connectionpool", "util.retry"):
    logging.getLogger("urllib3." + _name).addFilter(_HideAddress())


def place(url):
    """Scheme and host: all that a text for the user may name of `url`."""
    scheme, _, rest = url.partition("://")
    host = re.split(r"[/?#]", rest, maxsplit=1)[0].rpartition("@")[2]
    return f"{scheme.lower()}://{host}"


def build_payload(event, message, printer, file, state, action, version,
                  message_id):
    """The JSON object of one message, without its picture (send)."""
    return {
        "id": message_id,
        "event": event,
        "message": message,
        "printer": printer,
        "file": file,
        "state": state,
        "action": ACTIONS[action],
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "version": version,
    }


def jpeg(image):
    """The picture as a JPEG of at most PICTURE_MAX bytes: first with less
    quality, then smaller."""
    # A copy: save() keeps its options on the picture, and the chats save the
    # same one at this moment.
    image = image.convert("RGB")
    while True:
        for quality in (80, 65, 50):
            stream = BytesIO()
            image.save(stream, format="JPEG", quality=quality)
            if stream.tell() <= PICTURE_MAX:
                return stream.getvalue()
        image = image.resize((image.width * 3 // 4, image.height * 3 // 4))


def _leads_home(url):
    """If the host of this address has an address that the internet does not
    route: a private one, or the 100.64.0.0/10 of a VPN. One is enough: at home
    a name often has a public IPv6 address besides it."""
    parts = urlsplit(url)
    for info in socket.getaddrinfo(parts.hostname, parts.port or 80,
                                   type=socket.SOCK_STREAM):
        address = ipaddress.ip_address(info[4][0].partition("%")[0])
        if not (getattr(address, "ipv4_mapped", None) or address).is_global:
            return True
    return False


def send(url, payload, image=None):
    """POST `payload` to `url`, with the picture `image` if there is one: a
    PIL image, or the bytes of its jpeg(). Raises WebhookError unless the
    answer is a 2xx. The answer's body is not read.

    http:// does not encrypt. credentials.webhook_url_error() lets it through
    only for a host that looks like one of the own network; here the name must
    also lead there, and no proxy gets the message.

    TIMEOUT counts from one received byte to the next: a server that sends
    its answer byte by byte can hold a call for longer.
    """
    credentials.hide_webhook_url(url)
    if image is not None:
        if not isinstance(image, bytes):
            image = jpeg(image)
        payload = dict(payload, image=base64.b64encode(image).decode("ascii"))
    # A name can hold half a character pair; UTF-8 has no code for that.
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8", "replace")
    version = payload["version"]
    headers = {"Content-Type": "application/json",
               "User-Agent": f"PiNozCam/{version}" if version else "PiNozCam"}
    try:
        # As urllib3 writes it, percent-encoded.
        credentials.hide_webhook_url(
            requests.Request("POST", url).prepare().url)
        plain = url[:5].lower() == "http:"
        if plain and not _leads_home(url):
            problem = ("The name in the address leads out of your network. "
                       "Use an address with https://.")
        else:
            with requests.post(
                    url, data=body, headers=headers, timeout=TIMEOUT,
                    proxies={"http": None, "all": None} if plain else None,
                    allow_redirects=False, stream=True) as response:
                problem = _status_problem(response.status_code)
    except Exception as exc:                            # noqa: BLE001
        problem = _describe(exc)
    # Raised here, so that it does not carry the error with the address.
    if problem:
        raise WebhookError(problem)


def _status_problem(status):
    """Why an answer with this HTTP status is a failure, or None."""
    if 200 <= status < 300:
        return None
    if 300 <= status < 400:
        return (f"The server answered with a redirect (HTTP {status}). Enter "
                "the address that it leads to.")
    name = responses.get(status)
    return "The server answered HTTP {}.".format(
        f"{status} ({name})" if name else status)


def _describe(exc):
    """Why the POST failed. str(exc) holds the address, so it is not used."""
    if isinstance(exc, requests.exceptions.SSLError):
        if "certificate verify failed" in str(exc).lower():
            return "The TLS certificate of the server is not valid."
        return ("The TLS connection failed. Is this an address that starts "
                "with http://?")
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return f"There was no connection after {TIMEOUT[0]} s."
    if isinstance(exc, requests.exceptions.Timeout):
        return f"The server did not answer in {TIMEOUT[1]} s."
    cause = exc
    while cause is not None:
        if isinstance(cause, socket.gaierror):
            return "The host name was not found."
        if isinstance(cause, ConnectionRefusedError):
            return "The server refused the connection."
        cause = cause.__cause__ or cause.__context__
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "The connection failed."
    return f"The message could not be sent ({type(exc).__name__})."

"""Notifications for browsers: the list of browsers, and its page.

A browser that has OctoPrint open through the remote address asks for
notifications ("Notify this device"). Its subscription comes here: the address
at the push service of its maker, and its keys. PiNozCam keeps it on the board,
in <plugin data folder>/push_devices.json (0600), and not at Cloudflare: only an
administrator of OctoPrint may add or remove a browser, the gateway cannot tell
who that is, and so no list of them is there. It is not in config.yaml either,
which every page of an administrator reads. The messages go through board.py
and the gateway (gateway/push.py), which encrypts them.

  GET  /push/state    the browsers (names only), and whether they can be reached
  POST /push/add      a subscription; it is kept if it takes a first message
  POST /push/remove   {"id": ...}
  POST /push/test     a message to all of them

A browser belongs to one installation: after Unlock, or on a copied SD card that
became another printer, the old ones are not used any more.
"""

import json
import os
import re
import secrets
import tempfile
import threading
import time

import flask
import octoprint.plugin

from pinozcam.host import HostError

from .gateway import push

DEVICES_NAME = "push_devices.json"
# All text, "added" (seconds) too.
FIELDS = ("id", "name", "endpoint", "p256dh", "auth", "key", "install", "added")
B64 = {"p256dh": r"[A-Za-z0-9_-]{87}", "auth": r"[A-Za-z0-9_-]{22}", "key": r"[A-Za-z0-9_-]{87}"}
# Why nothing was sent (gateway/push.py), in words.
PROBLEMS = {
    "off": "Remote access is off. Select Enable Remote Access first.",
    "offline": "The gateway cannot be reached now. Try again in one minute.",
    "old": "The gateway is too old for notifications. In Remote Control, press Update gateway.",
    "often": "Too many notifications in one minute. Try again in one minute.",
    "timeout": "The gateway did not answer. Try again in one minute.",
    "no board": "Remote access does not run now. Try again in one minute.",
}
# "old", but the gateway was updated since the board dialled.
DIALS_AGAIN = "The board connects to the gateway again. Try again in one minute."
# Why one browser did not get a message.
OUTCOMES = {
    "gone": "This browser does not take notifications any more. Add it again.",
    "refused": "PiNozCam does not know the push service of this browser. "
    "Use Chrome, Edge, Firefox or Safari.",
    "failed": "The push service of this browser did not answer.",
}


def outcome_text(outcome):
    if re.match(r"http [1-5][0-9]{2}\Z", outcome):
        return "The push service of this browser answered %s." % outcome.upper()
    return OUTCOMES.get(outcome, OUTCOMES["failed"])


class Devices:
    """The browsers, on the disk and in memory. "gone": the names of the last
    ones that took no more messages, so that the page can say so."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"devices": [], "gone": []}
        try:
            with open(path) as fh:
                data = json.load(fh)
            devices = [{k: str(d[k]) for k in FIELDS} for d in data["devices"]]
            gone = [{k: str(g[k]) for k in ("name", "install", "at")} for g in data["gone"]]
            self.data = {"devices": devices, "gone": gone}
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _write(self, devices, gone):
        """OSError: nothing changed."""
        data = {"devices": devices, "gone": gone}
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), prefix=".push-")  # 0600
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh)
            os.replace(tmp, self.path)
        except OSError:
            os.unlink(tmp)
            raise
        self.data = data

    def of(self, install):
        with self.lock:
            return [dict(d) for d in self.data["devices"] if install and d["install"] == install]

    def gone(self, install):
        with self.lock:
            return [dict(g) for g in self.data["gone"] if install and g["install"] == install]

    def add(self, device, replaces=None):
        """In place of the browser `replaces`, or of one with the same address."""
        with self.lock:
            kept = [
                d
                for d in self.data["devices"]
                if d["install"] == device["install"]
                and d["id"] != replaces
                and d["endpoint"] != device["endpoint"]
            ]
            if len(kept) >= push.MAX_BROWSERS:
                return False
            self._write([*kept, device], [])
            return True

    def remove(self, ids, now=None):
        """With `now`, they took no more messages, and the page tells it."""
        with self.lock:
            out = [d for d in self.data["devices"] if d["id"] in ids]
            if out:
                gone = self.data["gone"]
                if now is not None:
                    gone = [
                        *gone,
                        *(
                            {"name": d["name"], "install": d["install"], "at": str(now)}
                            for d in out
                        ),
                    ][-3:]
                self._write([d for d in self.data["devices"] if d["id"] not in ids], gone)
        return len(out)


class BrowserPushMixin:
    """Mixed into PinozcamPlugin; see the module docstring."""

    _push_store = None
    _push_store_lock = threading.Lock()
    _push_problems = {}  # id -> why the last message did not reach it

    def _push_devices(self):
        with self._push_store_lock:
            if self._push_store is None:
                self._push_store = Devices(
                    os.path.join(self.get_plugin_data_folder(), DEVICES_NAME)
                )
            return self._push_store

    def _push_list(self):
        return self._push_devices().of(self._settings.get(["remoteInstallId"]) or "")

    def _push_reachable(self):
        return bool(self._settings.get_boolean(["enableRemote"])) and self._remote_registered()

    # ------------------------------------------------- hooks of the core
    def push_ready(self):
        # Asked for every message: a fault here must not cost the other channels theirs.
        try:
            return bool(self._push_list()) and self._push_reachable()
        except Exception:  # noqa: BLE001
            self._logger.exception("The browsers for notifications could not be read.")
            return False

    def push_send(self, message, done):
        devices = [d for d in self._push_list() if d["id"] not in done]
        if not devices:
            return 0
        outcomes = self._push_order(message, devices)
        done.update(i for i, outcome in outcomes.items() if outcome == "ok")
        return sum(1 for o in outcomes.values() if o not in ("ok", "gone", "refused"))

    def push_status(self):
        """The status chip: UNSET without a browser."""
        try:
            devices = self._push_list()
            if not devices:
                return "UNSET"
            if not self._push_reachable():
                return "OFF"
            if all(d["id"] in self._push_problems for d in devices):
                return "ERROR"
            return "MUTED" if self.alerts_muted else "ON"
        except Exception:  # noqa: BLE001 -- a part of every /check
            self._logger.exception("The browsers for notifications could not be read.")
            return "UNSET"

    # ------------------------------------------------------------ sending
    def _push_order(self, message, devices):
        """{id: outcome} of a message for these browsers. A browser that
        takes no more messages is removed. HostError: nothing was sent."""
        answer = push.ask(self._remote_gateway_dir(), message, devices)
        results = answer.get("results")
        if results is None:
            text = PROBLEMS.get(answer["error"], PROBLEMS["offline"])
            if (
                answer["error"] == "old"
                and (self._settings.get_int(["remoteGatewayBuild"]) or 0) >= push.BUILD
            ):
                self._remote_link_is_older()
                text = DIALS_AGAIN
            self._push_note({d["id"]: text for d in devices})
            raise HostError(text)
        outcomes = {d["id"]: results.get(d["id"], "failed") for d in devices}
        self._push_note({k: "" if v == "ok" else outcome_text(v) for k, v in outcomes.items()})
        gone = [d for d in devices if outcomes[d["id"]] == "gone"]
        for device in devices:
            if outcomes[device["id"]] != "ok":
                self._logger.warning(
                    "No notification on %s: %s",
                    device["name"],
                    outcome_text(outcomes[device["id"]]),
                )
        if gone:
            try:
                self._push_devices().remove([d["id"] for d in gone], int(time.time()))
            except OSError:
                self._logger.exception("The list of browsers could not be saved.")
        return outcomes

    def _push_note(self, news):
        """Keep why a message did not arrive ("": it did), of the browsers on the list."""
        problems = dict(self._push_problems, **news)
        self._push_problems = {
            d["id"]: problems[d["id"]] for d in self._push_list() if problems.get(d["id"])
        }

    def _push_text(self, body):
        """A message that is no alert."""
        return {
            "title": self.printer_label(),
            "body": body,
            "time": int(time.time() * 1000),
            "tag": "pinozcam-no-alert",
        }

    # ---------------------------------------------------------- endpoints
    def _push_new(self, body):
        """The browser that `body` describes, or None."""
        subscription = body.get("subscription")
        keys = subscription.get("keys") if isinstance(subscription, dict) else None
        if not isinstance(keys, dict):
            return None
        device = {
            "id": secrets.token_hex(4),
            "endpoint": subscription.get("endpoint"),
            "p256dh": keys.get("p256dh"),
            "auth": keys.get("auth"),
            "key": body.get("key"),
            "install": self._settings.get(["remoteInstallId"]) or "",
            "added": str(int(time.time())),
        }
        # The gateway knows the push services, and refuses all other addresses.
        rules = dict(B64, endpoint=r"https://[\x21-\x7e]{1,1016}", install=r"[0-9a-f]{32}")
        for field, rule in rules.items():
            if not (isinstance(device[field], str) and re.match(rule + r"\Z", device[field])):
                return None
        name = re.sub(r"[^A-Za-z0-9 ().,_-]", "", str(body.get("name") or ""))[:40].strip()
        return dict(device, name=name or "Browser")

    @octoprint.plugin.BlueprintPlugin.route("/push/state", methods=["GET"])
    def push_state(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        install = self._settings.get(["remoteInstallId"]) or ""
        registered = self._remote_registered()
        problem = None
        if not registered:
            problem = "unregistered"
        elif not self._settings.get_boolean(["enableRemote"]):
            problem = "off"
        elif (self._settings.get_int(["remoteGatewayBuild"]) or 0) < push.BUILD:
            problem = "old"
        return flask.jsonify(
            ok=True,
            problem=problem,
            address=self._remote_gateway().state()["printer"]["address"] if registered else "",
            max=push.MAX_BROWSERS,
            devices=[
                {
                    "id": d["id"],
                    "name": d["name"],
                    "added": int(d["added"]),
                    "problem": self._push_problems.get(d["id"], ""),
                }
                for d in self._push_devices().of(install)
            ],
            gone=[
                {"name": g["name"], "at": int(g["at"])} for g in self._push_devices().gone(install)
            ],
        )

    @octoprint.plugin.BlueprintPlugin.route("/push/add", methods=["POST"])
    def push_add(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        body = self._remote_body()
        device = self._push_new(body)
        if device is None:
            return flask.jsonify(
                ok=False, message="This browser gave no usable address for notifications."
            ), 400
        replaces = str(body.get("replaces") or "")
        others = [
            d
            for d in self._push_list()
            if d["id"] != replaces and d["endpoint"] != device["endpoint"]
        ]
        full = "The list has %d devices, and that is the maximum. Remove one first." % (
            push.MAX_BROWSERS
        )
        if len(others) >= push.MAX_BROWSERS:
            return flask.jsonify(ok=False, message=full)
        # The first message shows the user that it works. A browser that does
        # not get it is not on the list, so nobody relies on it.
        try:
            outcome = self._push_order(
                self._push_text("This device gets the alerts of this printer."), [device]
            )[device["id"]]
        except HostError as exc:
            return flask.jsonify(ok=False, message=str(exc))
        if outcome != "ok":
            return flask.jsonify(ok=False, message=outcome_text(outcome))
        try:
            if not self._push_devices().add(device, replaces):
                return flask.jsonify(ok=False, message=full)
        except OSError:
            self._logger.exception("The list of browsers could not be saved.")
            return flask.jsonify(ok=False, message="The device could not be saved.")
        self._logger.info("Notifications: %s was added.", device["name"])
        return flask.jsonify(ok=True, id=device["id"])

    @octoprint.plugin.BlueprintPlugin.route("/push/remove", methods=["POST"])
    def push_remove(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        try:
            self._push_devices().remove([str(self._remote_body().get("id") or "")])
        except OSError:
            self._logger.exception("The list of browsers could not be saved.")
            return flask.jsonify(ok=False, message="The device could not be removed.")
        return flask.jsonify(ok=True)

    @octoprint.plugin.BlueprintPlugin.route("/push/test", methods=["POST"])
    def push_test(self):
        denied = self._remote_admin_only()
        if denied:
            return denied
        devices = self._push_list()
        if not devices:
            return flask.jsonify(ok=False, message="Add a device first.")
        try:
            outcomes = self._push_order(
                self._push_text("PiNozCam test message. Alerts of this printer can reach you."),
                devices,
            )
        except HostError as exc:
            return flask.jsonify(ok=False, message=str(exc))
        failed = [
            "%s: %s" % (d["name"], outcome_text(outcomes[d["id"]]))
            for d in devices
            if outcomes[d["id"]] != "ok"
        ]
        sent = len(devices) - len(failed)
        words = ["Sent to %d device%s." % (sent, "" if sent == 1 else "s")] if sent else []
        return flask.jsonify(ok=not failed, message=" ".join(words + failed))

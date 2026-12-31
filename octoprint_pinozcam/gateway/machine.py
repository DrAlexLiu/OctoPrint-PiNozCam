"""Which board an installation's remote access identity belongs to.

The install ID and board key live in OctoPrint's config.yaml, so cloning an
SD card or restoring an OctoPrint backup on a second board copies them. The
control plane (control.py) therefore stores facts of the hardware next to
the identity and compares them at startup.

Used are the board's own serial number (device tree, /proc/cpuinfo, the
Mac's platform UUID) and the burned-in addresses of its network adapters.
/etc/machine-id is not: a cloned card carries it along, and a container gets
a new one with every update. A host that shows no such fact (some containers)
is never called a copy; board.py's "duplicate" state covers it.

Only hashes salted with the install ID are stored, so config.yaml and its
backups do not carry the serial number or a MAC address. Pure standard library.
"""

import hashlib
import json
import os
import re
import subprocess
import sys

# Fillers some boards ship instead of a serial number of their own.
_FILLER = re.compile(
    r"(?:0+|f+|x+|1234567890|0123456789abcdef|c3d9b8674f4b94f6|none|unknown|default|"
    r"to be filled by o\.?e\.?m\.?|system serial number)\Z"
)
_MAC = re.compile(r"[0-9a-f]{2}(?::[0-9a-f]{2}){5}\Z")
MACS_MAX = 16


def _read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(65536).decode("utf-8", "replace").replace("\0", "").strip()
    except OSError:
        return ""


def _serial(root):
    serial = _read(os.path.join(root, "proc/device-tree/serial-number"))
    if not serial:
        found = re.search(r"^Serial\s*:\s*(\S+)", _read(os.path.join(root, "proc/cpuinfo")), re.M)
        serial = found.group(1) if found else ""
    serial = serial.lower()
    return "" if len(serial) < 6 or _FILLER.match(serial) else serial


def _macs(root):
    """Addresses of real adapters as the hardware gives them: not of bridges
    and other virtual interfaces (no `device`), not random or set by software
    (addr_assign_type, the locally-administered bit)."""
    base = os.path.join(root, "sys/class/net")
    try:
        names = os.listdir(base)
    except OSError:
        return []
    out = set()
    for name in names:
        path = os.path.join(base, name)
        mac = _read(os.path.join(path, "address")).lower()
        if (
            os.path.exists(os.path.join(path, "device"))
            and _read(os.path.join(path, "addr_assign_type")) == "0"
            and _MAC.match(mac)
            and not int(mac[:2], 16) & 3
            and mac != "00:00:00:00:00:00"
        ):
            out.add(mac)
    return sorted(out)


def _mac_uuid():
    try:
        out = subprocess.run(
            ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    found = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
    return found.group(1).lower() if found else ""


def facts(root="/", platform=sys.platform):
    """{"id": <serial or "">, "macs": [...]} of this board."""
    if platform == "darwin":
        return {"id": _mac_uuid(), "macs": []}
    return {"id": _serial(root), "macs": _macs(root)}


def fingerprint(found, install):
    """`found` (facts()) as salted hashes, the form that is stored."""

    def digest(kind, value):
        text = "\0".join(("pinozcam-machine", install, kind, value))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]

    return {
        "id": digest("id", found["id"]) if found.get("id") else "",
        "macs": sorted(digest("mac", m) for m in found.get("macs") or ()),
    }


def parse(text):
    """A stored fingerprint; an empty one for anything else."""
    try:
        o = json.loads(text) if text else {}
    except (TypeError, ValueError):
        o = {}
    o = o if isinstance(o, dict) else {}
    macs = o.get("macs")
    return {
        "id": o["id"] if isinstance(o.get("id"), str) else "",
        "macs": [m for m in macs if isinstance(m, str)] if isinstance(macs, list) else [],
    }


def dump(fp):
    """The setting's text, "" for a host without facts."""
    return (
        json.dumps({"id": fp["id"], "macs": fp["macs"]}, sort_keys=True)
        if fp["id"] or fp["macs"]
        else ""
    )


def differs(stored, now):
    """True only if both name the same kind of fact and it is another
    board's. The serial number decides where both have one: an adapter may
    be swapped or moved. Nothing to compare is no difference."""
    if stored["id"] and now["id"]:
        return stored["id"] != now["id"]
    return bool(stored["macs"] and now["macs"]) and not set(stored["macs"]) & set(now["macs"])


def same(stored, now):
    """True only if both name the same fact: this is that board. Nothing to
    compare proves nothing."""
    if stored["id"] and now["id"]:
        return stored["id"] == now["id"]
    return bool(set(stored["macs"]) & set(now["macs"]))


def mark(stored, salt, found):
    """The text to keep for this board (`found`: facts()) beside an identity,
    which is the salt; `stored` is the one kept so far. None if that is of
    another board: the identity was copied."""
    kept, now = parse(stored), fingerprint(found, salt)
    return None if differs(kept, now) else dump(merged(kept, now))


def merged(stored, now):
    """What to keep for the same board: today's facts and the adapters seen
    before (one may be missing at boot)."""
    macs = list(now["macs"]) + [m for m in stored["macs"] if m not in now["macs"]]
    return {"id": now["id"] or stored["id"], "macs": sorted(macs[:MACS_MAX])}

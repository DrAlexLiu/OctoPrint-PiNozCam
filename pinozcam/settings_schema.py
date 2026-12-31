"""Canonical settings metadata used by the plugin and validation tools."""

# Keep this module independent of OctoPrint so validation tools can import it.
# Older 64x64 masks are expanded by mask._mask_matrix().
MASK_GRID = 128


class Setting:
    """One setting: what it is called, what it holds, what bounds it.

    `key`    the name in config.yaml and in the posted JSON
    `attr`   the plugin attribute it is mirrored to, or None if nothing
             reads it as one (maskSignature is handled by mask.py)
    `kind`   int, float, str, bool, or None for a value stored verbatim
    `lo`/`hi`  inclusive bounds, or None. Present means it is clamped.
    `choices`  allowed values for a string enum
    `strip`  "ends" or "all" -- whitespace removal on the way in and out
    `secret` restricted to admins over the REST API
    `resets` changing it invalidates the detection window and evidence
    `detection`  False for a setting no detection step reads (logging,
             chat channels, notification limits): a save that changes only
             such settings keeps the frame being judged, the frame caches
             and the camera input. True (the default) for everything else,
             and always for a `resets` setting.
    `parse`  callable(raw, current) for the few that are not uniform
    `board_default`  callable() giving this board's default, or None for
             `default`; asked once, on first use. Like any default it only
             fills an unset key: a value the user saved always wins.
    `normalize`  callable(raw, default, *, legacy) for a value restricted
             to a few choices; it runs before any clamp. legacy=True (a
             stored value being loaded) maps it to a valid one or returns
             `default`; legacy=False (a posted value) raises ValueError
             for anything that is not valid.
    """

    __slots__ = ("key", "attr", "kind", "declared_default", "lo", "hi",
                 "choices", "strip", "secret", "resets", "detection",
                 "parse", "note", "board_default", "_board_value",
                 "normalize")

    def __init__(self, key, attr=None, kind=None, default=None, lo=None,
                 hi=None, choices=None, strip=None, secret=False,
                 resets=False, parse=None, note="", board_default=None,
                 detection=True, normalize=None):
        """Describe one setting's storage, validation and reset behavior."""
        self.key = key
        self.attr = attr
        self.kind = kind
        self.declared_default = default
        self.board_default = board_default
        self._board_value = None
        self.lo = lo
        self.hi = hi
        self.choices = choices
        self.strip = strip
        self.secret = secret
        self.resets = resets
        self.detection = bool(detection or resets)
        self.parse = parse
        self.note = note
        self.normalize = normalize

    @property
    def default(self):
        """The default on this board: board_default's answer, if it gives
        one, else the declared default. Every reader (OctoPrint's defaults,
        the constructor, the load fallback) sees the same value."""
        if self.board_default is None:
            return self.declared_default
        if self._board_value is None:
            try:
                value = self.board_default()
            except Exception:
                value = None
            self._board_value = (
                self.declared_default if value is None else value,)
        return self._board_value[0]

    def clamp(self, value):
        """`value` brought inside the declared bounds."""
        if self.lo is not None:
            value = max(self.lo, value)
        if self.hi is not None:
            value = min(self.hi, value)
        return value


def parse_bool(raw, fallback):
    """Parse common boolean representations without string truthiness."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
    return bool(fallback)


def _board_cpu_speed_control():
    """cpuSpeedControl's default on this board: 0.75 (3 of 4 cores) where
    every core is a Cortex-A53, else None (0.5)."""
    # Imported here: the probe reads /proc, and tools that only want the
    # declarations never reach it.
    from .nozcam_backend import board_cpu_speed_control
    return board_cpu_speed_control()


# Level 2 of the Sensitivity slider, Strict (LEVELS in pinozcam.js): the
# default where the 1280x736 model runs. The defaults declared in SETTINGS are
# level 3, Medium, for the 640x384 and 640x352 models of an ARM CPU. On the
# test prints, Strict with the large model gives about the same alarms, right
# and false ones, as Medium with the 640x384 model.
STRICT_LEVEL = {"scoresThreshold": 0.90, "imgSensitivity": 0.05,
                "failureRatio": 0.08}


def _board_sensitivity(key):
    """The board_default of a sensitivity setting: its Strict value where
    the 1280x736 model runs, else None (Medium)."""
    def strict_or_none():
        from .nozcam_backend import board_runs_large_model
        return STRICT_LEVEL[key] if board_runs_large_model() else None
    return strict_or_none


# CPU Cores Used: the share of the performance cores the AI may use. Only
# three tiers, so at least one performance core is always left for the
# sharpness scoring and the system.
CPU_SHARE_TIERS = (0.25, 0.5, 0.75)
# The former 100% setting, from a stored value or an old settings page.
_LEGACY_FULL_SHARE = 0.75
# The range the former setting accepted (a fraction, 1% to 100%).
_LEGACY_LOW, _LEGACY_HIGH = 0.01, 1.0


def _finite_number(raw):
    """`raw` as a finite float, or None. Booleans are not numbers here:
    True must never read as a full-core share."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value


def _legacy_fraction(raw):
    """A stored value of the former setting as a fraction, or None.

    100 and "100%" are honoured only because a historical import may have
    kept the share as a percentage; any other value above 1 is unusable,
    not a percentage."""
    if isinstance(raw, str) and raw.strip().endswith("%"):
        percent = _finite_number(raw.strip()[:-1])
        if percent is None or not 1.0 <= percent <= 100.0:
            return None
        return percent / 100.0
    value = _finite_number(raw)
    if value == 100.0:
        return 1.0
    if value is None or not _LEGACY_LOW <= value <= _LEGACY_HIGH:
        return None
    return value


def normalize_cpu_share(raw, default, *, legacy):
    """The CPU Cores Used value for `raw`: 0.25, 0.5 or 0.75.

    The one normalizer for every entry point: load, the settings API,
    save, the Speed Test and the runtime's CPU plan.

    legacy=True is for a value already stored. Unset gives `default`. A
    value the former setting accepted (1% to 100%, and 100 or "100%" from
    a historical import) maps to the nearest tier, ties to the lower one,
    so 1.0 becomes 0.75. Anything else -- booleans, NaN, infinities,
    malformed or out-of-range values -- gives `default`, never a full-core
    share.

    legacy=False is for a posted value: a tier or its numeric string is
    kept; 1 (an old page's 100%) becomes 0.75; everything else raises
    ValueError, so the caller refuses it before anything is stored.
    """
    if legacy:
        if raw is None:
            return default
        value = _legacy_fraction(raw)
        if value is None:
            return default
        return min(CPU_SHARE_TIERS,
                   key=lambda tier: (abs(value - tier), tier))
    value = _finite_number(raw)
    if value in CPU_SHARE_TIERS:
        return CPU_SHARE_TIERS[CPU_SHARE_TIERS.index(value)]
    if value == 1.0:
        return _LEGACY_FULL_SHARE
    raise ValueError("CPU Cores Used must be 25%%, 50%% or 75%%, not %r"
                     % (raw,))


def _ms_to_seconds(raw, current):
    """Convert the wire-format sampling interval from ms to seconds."""
    if raw is None:
        return current
    return min(1000, max(10, int(raw))) / 1000.0


SETTINGS = (
    Setting("maskImageData", "mask_image_data", str,
            default="0" * (MASK_GRID * MASK_GRID), strip="ends"),
    # The signature derives from the camera URL and is therefore restricted.
    Setting("maskSignature", None, default={}, secret=True),

    # Stable opaque instance identifier used to route shared-channel buttons.
    Setting("printerId", "printer_id", str, default="", detection=False),
    # Salted hashes of the board that printerId was made on (Host.board_mark).
    Setting("printerMachine", None, str, default="", strip="ends", secret=True),

    Setting("enableAI", "enable_AI", bool, default=True),
    # Off: the plugin's loggers and the board program of Remote Control keep
    # warnings and errors only, to spare the SD card. On: everything,
    # including one line per checked frame, message and remote request.
    Setting("debugLogging", "debug_logging", bool, default=False,
            detection=False),
    # Backend selection is applied when the next detector process starts.
    # Every kind that _resolve_backend accepts must be in this list. A save
    # refuses any other value (settings.py), so a missing kind could not be
    # chosen by hand. Auto would still work, and nobody would notice.
    Setting("aiBackend", "ai_backend", str, default="auto",
            choices=("auto", "cpu", "rknn", "awnn", "acl", "bpu", "vulkan",
                     "coreml")),
    Setting("action", "action", int, default=0, lo=0, hi=2),
    Setting("aiStartDelay", "ai_start_delay", int, default=0, lo=0,
            hi=60000),
    # Zero means no added delay between detections.
    Setting("detectionInterval", "detection_interval", int, default=0,
            lo=0, hi=3600),
    # This, scoresThreshold and failureRatio are one Sensitivity level, so
    # their defaults change together (STRICT_LEVEL).
    Setting("imgSensitivity", "img_sensitivity", float, default=0.04,
            lo=1e-4, hi=1.0, resets=True,
            board_default=_board_sensitivity("imgSensitivity")),
    Setting("scoresThreshold", "scores_threshold", float, default=0.87,
            lo=0.0, hi=1.0, resets=True,
            board_default=_board_sensitivity("scoresThreshold")),
    # votes.py counts all pictures of an hour, however fast the board is.
    Setting("countTime", "count_time", int, default=120, lo=10, hi=3600,
            resets=True),
    Setting("frameSampleInterval", "frame_sample_interval", int,
            default=200, lo=10, hi=1000, resets=True, parse=_ms_to_seconds,
            note="milliseconds on the wire, seconds in the attribute"),
    # Buffer settings apply when the next detection run starts.
    Setting("frameBufferMaxAge", "frame_buffer_max_age", int,
            default=4, lo=4, hi=16),
    Setting("frameBufferCapacity", "frame_buffer_capacity", int,
            default=5, lo=2, hi=16),
    Setting("failureRatio", "failure_ratio", float, default=0.05, lo=0.01,
            hi=1.0, board_default=_board_sensitivity("failureRatio")),

    # 50% of the performance cores, or 75% (3 of 4) on boards whose cores
    # are all Cortex-A53: Pi 3, Zero 2 W.
    # Only CPU_SHARE_TIERS are valid; normalize_cpu_share() runs first, so
    # the clamp below never turns an invalid value into a valid one.
    Setting("cpuSpeedControl", "cpu_speed_control", float, default=0.5,
            lo=CPU_SHARE_TIERS[0], hi=CPU_SHARE_TIERS[-1],
            board_default=_board_cpu_speed_control,
            normalize=normalize_cpu_share),
    Setting("maxNotification", "max_notification", int, default=0, lo=0,
            hi=60000, detection=False),
    # Alerts suppressed by this throttle are dropped rather than queued.
    Setting("notifyInterval", "notify_interval", int, default=60, lo=0,
            hi=3600, detection=False),
    Setting("customSnapshotURL", "custom_snapshot_url", str, default="",
            strip="all", secret=True,
            note="an IP camera URL routinely carries user:pass@"),

    Setting("enableTelegram", "enable_telegram", bool, default=False,
            detection=False),
    Setting("telegramBotToken", "telegram_bot_token", str, default="",
            strip="ends", secret=True, detection=False),
    Setting("telegramChatID", "telegram_chat_id", str, default="",
            strip="ends", secret=True, detection=False),
    Setting("enableDiscord", "enable_discord", bool, default=False,
            detection=False),
    Setting("discordBotToken", "discord_bot_token", str, default="",
            strip="ends", secret=True, detection=False),
    Setting("discordChannelID", "discord_channel_id", str, default="",
            strip="ends", secret=True, detection=False),
    Setting("enableWebhook", "enable_webhook", bool, default=False,
            detection=False),
    Setting("webhookURL", "webhook_url", str, default="", strip="ends",
            secret=True, detection=False,
            note="whoever has the address can start the automation behind it"),
    Setting("webhookPicture", "webhook_picture", bool, default=False,
            detection=False),
    Setting("webhookPictureLink", "webhook_picture_link", bool, default=False,
            detection=False),

    # Remote access through the user's own Cloudflare account.
    Setting("enableRemote", None, bool, default=False),
    Setting("cloudflareApiToken", None, str, default="", strip="ends", secret=True,
            note="Account -> Workers Scripts -> Edit, for the one-click setup"),
    # Found by Lock from the token (server-owned, see SERVER_OWNED).
    Setting("cloudflareAccountId", None, str, default="", strip="all", secret=True),
    # The gateway Worker's name: the first label of the printer's address.
    # Stored by Lock, never posted by the page. "" while there is none.
    Setting("remoteWorkerName", None, str, default="", strip="all", secret=True),
    # The gateway origin, https://<worker>.<subdomain>.workers.dev; set by Lock.
    Setting("remoteWorkerUrl", None, str, default="", strip="all", secret=True),
    Setting("remoteBoardKey", None, str, default="", strip="all", secret=True,
            note="authenticates this board to its Worker"),
    # Remote access at a fixed address: the login and the auto-off.
    Setting("remoteAppUser", None, str, default="", strip="all", secret=True,
            note="gateway login; defaults to the OctoPrint user who sets it up"),
    Setting("remoteAppPassword", None, str, default="", strip="all", secret=True),
    Setting("remoteAutoOffMinutes", None, int, default=0, lo=0, hi=129600),
    # When remote access was last turned on (epoch s; 0 = off); the auto-off clock.
    Setting("remoteOnSince", None, float, default=0.0, secret=True),
    # The remote session that switch-on started (opaque; "" = off). The
    # board keys its auto-off clock by it (control.json "session").
    Setting("remoteSession", None, str, default="", strip="all", secret=True),
    Setting("remoteMaxFps", None, int, default=20, lo=0, hi=30),
    # OctoApp gets a page of ours as its camera: direct (WebRTC) video, MJPEG
    # where that does not work (gateway/board.py, app_settings). Only the paid
    # OctoApp opens it; the free one gets MJPEG again by itself.
    Setting("remoteOctoAppDirect", None, bool, default=False),
    # The gateway. The draft printer name is the form's; everything after it
    # is written by Lock, Save credentials and Unlock only (SERVER_OWNED).
    Setting("remotePrinterName", None, str, default="", strip="all", secret=True,
            note="also that of its gateway; on a shared one its path, e.g. cm4 for /cm4/"),
    # The install ID of the Lock that gave this printer a gateway of its own.
    # It counts while it is that of now (gateway/control.py, _alone). Empty: the
    # printer was locked before 1.1.2rc7, on a gateway that others can share.
    Setting("remoteOwnGateway", None, str, default="", strip="all", secret=True),
    Setting("remoteInstallId", None, str, default="", strip="all", secret=True),
    # Salted hashes of the board the identity was made on (gateway/machine.py):
    # tells a cloned SD card or a restored backup from the original.
    Setting("remoteMachine", None, str, default="", strip="ends", secret=True),
    Setting("remoteSubdomain", None, str, default="", strip="all", secret=True),
    Setting("remoteRegisteredPrinter", None, str, default="", strip="all", secret=True),
    Setting("remoteCredVersion", None, int, default=0, lo=0, hi=2 ** 31 - 1, secret=True),
    Setting("remoteGatewayBuild", None, int, default=0, lo=0, hi=2 ** 31 - 1, secret=True),
    Setting("remoteGatewayVersion", None, str, default="", strip="all", secret=True,
            note="PiNozCam's version the gateway was last seen with"),
    Setting("remoteGatewayState", None, str, default="unlocked", strip="all", secret=True,
            choices=("unlocked", "locked", "remove_unconfirmed")),

    # Retained only for compatibility with existing configuration files.
    Setting("maxCount", "max_count", int, default=2, lo=1, hi=100,
            detection=False),
    Setting("enableMaxFailureCountNotification",
            "enable_max_failure_count_notification", bool, default=True,
            detection=False),
    Setting("riseFactor", None, float, default=0.5, lo=0.01, hi=5.0),
)

BY_KEY = {s.key: s for s in SETTINGS}

# Set by the server (remote access setup, the printer's identity), never by the
# settings form: a page loaded before would otherwise post its stale values back.
SERVER_OWNED = (
    "printerMachine",
    "remoteWorkerUrl", "remoteBoardKey", "remoteOnSince", "remoteSession",
    "cloudflareAccountId", "remoteWorkerName", "remoteInstallId",
    "remoteMachine", "remoteSubdomain", "remoteRegisteredPrinter",
    "remoteCredVersion", "remoteGatewayBuild", "remoteGatewayVersion",
    "remoteGatewayState", "remoteOwnGateway",
)

# Obsolete keys of older versions, removed from config.yaml on the next
# settings save. Why some of them are not needed:
# aiCpuModel: the board class decides the one CPU model at install time
# (pinozcam/cpu_class.py).
# remoteDevStateFile: the plugin runs the board program from its own run dir
# (gateway/board_process.py).
# liveWebrtc: a video that cannot play gives way to snapshots by itself.
# printLayoutThreshold: the boxes on the picture are the ones that count, from
# scoresThreshold up.
RETIRED_KEYS = (
    "blurThreshold", "notifyRatio", "aiCpuModel", "remoteDevStateFile",
    "remoteKeepToken", "liveWebrtc", "printLayoutThreshold",
)


def defaults():
    """The dict OctoPrint registers, so an unset key still reads sanely."""
    return {s.key: s.default for s in SETTINGS}


def numeric():
    """{key: (converter, low, high)} for every bounded number."""
    return {s.key: (s.kind, s.lo, s.hi) for s in SETTINGS
            if s.kind in (int, float) and s.lo is not None}


def strings():
    """Keys whose value is a string and must never be stored as null."""
    return tuple(s.key for s in SETTINGS if s.kind is str)


def whitespace_free():
    """Return keys whose internal whitespace is always invalid."""
    return frozenset(s.key for s in SETTINGS if s.strip == "all")


def restricted():
    """Keys the REST API returns to administrators only."""
    return [[s.key] for s in SETTINGS if s.secret]


def resetting_attrs():
    """Attributes whose change makes the accumulated statistics stale."""
    return tuple(s.attr for s in SETTINGS if s.resets and s.attr)


def detection_attrs():
    """Attributes a detection step reads: a save that changes one of them
    retires the frame being judged and the frame caches."""
    return tuple(s.attr for s in SETTINGS if s.detection and s.attr)

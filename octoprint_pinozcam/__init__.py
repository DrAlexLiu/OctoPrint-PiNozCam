import os
import threading

import octoprint.access
import octoprint.plugin

from pinozcam.core import PinozcamCore

# Preserve the package-level mask-helper API.
from pinozcam.mask import (
    MASK_ASPECT_TOL,
    MASK_GRID,
    _grid_flip_h,
    _grid_flip_v,
    _grid_rot90_ccw,
    _grid_rot90_cw,
    _grid_to_string,
)

from .api import ApiMixin
from .browser_push import BrowserPushMixin
from .camera import CameraMixin
from .config import ConfigMixin
from .octoprint_host import OctoPrintHostMixin, contract_event
from .remote_access import RemoteAccessMixin
from .remote_fixed import FixedRemoteMixin

__all__ = [
    "PinozcamPlugin",
    "MASK_GRID", "MASK_ASPECT_TOL",
    "_grid_flip_h", "_grid_flip_v", "_grid_rot90_ccw", "_grid_rot90_cw",
    "_grid_to_string",
]


class PinozcamPlugin(PinozcamCore,
                     CameraMixin,
                     ConfigMixin,
                     ApiMixin,
                     RemoteAccessMixin,
                     FixedRemoteMixin,
                     BrowserPushMixin,
                     OctoPrintHostMixin,
                     octoprint.plugin.StartupPlugin,
                     octoprint.plugin.ShutdownPlugin,
                     octoprint.plugin.TemplatePlugin,
                     octoprint.plugin.WizardPlugin,
                     octoprint.plugin.SettingsPlugin,
                     octoprint.plugin.AssetPlugin,
                     octoprint.plugin.BlueprintPlugin,
                     octoprint.plugin.EventHandlerPlugin):
    """Assemble the plugin's focused mixins and OctoPrint interfaces.

    Mixins precede OctoPrint base classes so their hook implementations win
    method-resolution order.
    """

    def __init__(self):
        """Initialise state without touching the camera, printer or network."""
        PinozcamCore.__init__(self, resource_root=os.path.dirname(__file__))
        # Reading the board's file and moving the chip picker happen together,
        # so an older reading cannot undo a newer one's pick.
        self._remote_pick_lock = threading.Lock()
        # Fixed-URL remote access (remote_fixed.py): the control file has
        # its own lock, so a lease renewal never queues behind a settings
        # save on _switch_lock; its loops wait on _remote_halt, which is set
        # once the gateway is stopped and the board has "off".
        self._remote_control_lock = threading.RLock()
        self._remote_halt = threading.Event()
        # Only one speed-test daemon may run at a time.
        self._test_inference_lock = threading.Lock()
        self._camera_producer_lock = threading.RLock()
        self._camera_producer = None
        # .name of the provider config that served the last snapshot, or
        # None. The Live Camera toggle hides itself on any mismatch.
        self.snapshot_source_name = None
        # name -> last message logged and how many identical failures
        # followed, so a down camera does not write a line every tick.
        self._camera_failures = {}
        self.cameras = []
        self.snap_new_method = False

    # Thermal zone `type` values meaning "this is the CPU", in preference
    # order: zone0 is the GPU or the PMIC on some SoCs, and reporting those
    # would be quietly wrong rather than merely unavailable.
    CPU_THERMAL_TYPES = ("cpu-thermal", "cpu_thermal", "soc_thermal",
                         "x86_pkg_temp", "coretemp", "CPU-therm")

    def get_cpu_temperature(self):
        """CPU temperature in Celsius, or 0 where there is no sensor.

        Read on every board, not only on a Raspberry Pi: /sys/class/thermal
        exists on essentially every ARM SoC and on x86.
        """
        base = "/sys/class/thermal"
        candidates = []
        try:
            zones = sorted(name for name in os.listdir(base)
                           if name.startswith("thermal_zone"))
        except OSError:
            return 0
        for zone in zones:
            try:
                with open(os.path.join(base, zone, "type")) as f:
                    kind = f.read().strip()
            except OSError:
                kind = ""
            if kind in self.CPU_THERMAL_TYPES:
                candidates.insert(0, zone)          # a named CPU zone wins
            else:
                candidates.append(zone)
        for zone in candidates:
            try:
                with open(os.path.join(base, zone, "temp")) as f:
                    milli = int(f.read().strip())
            except (OSError, ValueError):
                continue
            celsius = milli / 1000.0
            # Some drivers park an unused zone at 0 or at a sentinel like
            # -274; publishing that is worse than saying nothing.
            if 1.0 <= celsius <= 150.0:
                return celsius
        return 0

    def on_after_startup(self):
        """Find OctoPrint's cameras, start the core, then remote access."""
        try:
            self._after_startup_impl()
        except Exception as exc:                           # noqa: BLE001
            # Contain plugin startup failures inside the plugin lifecycle.
            self.startup_failed(exc)

    def _after_startup_impl(self):
        """Perform startup work under the lifecycle exception boundary."""
        # First, so Debug Logging off already holds for camera discovery.
        self.load_log_level()
        # Before the core: its Undetect Zone check asks picture_info().
        self.initialize_cameras()
        self.core_startup(self._start_remote_parts)

    def _start_remote_parts(self):
        """core_startup()'s platform step: after settings and the backend,
        before the channels. Without remote access (a full SD card, for
        example) the detection and the chats go on."""
        # The fixed address: pass the switch to the board, run the auto-off clock.
        try:
            self.start_remote_fixed()
        except Exception:                               # noqa: BLE001
            self._logger.exception("Remote access did not start.")

    def on_event(self, event, payload):
        """Hand OctoPrint's print events to the core (print_event)."""
        delivered = contract_event(event, payload)
        if delivered is None:
            # Not a print event, or the PrintFailed after a PrintCancelled:
            # that print's end was handled in full at the cancel, and this
            # copy can come after the next print has started.
            return
        # Counted first: the log below can wait on a handler, and an event
        # of this print counted after a newer print's request would be
        # taken for that print's outcome.
        try:
            self.print_event(*delivered)
        finally:
            self._logger.info("%s: %s", event, payload)

    def on_shutdown(self):
        """Turn the fixed-URL gateway off, then stop the core within its
        budget."""
        # First and quick: remote access must not outlive the plugin, and
        # the board otherwise waits for its lease to lapse. shutdown=True:
        # unlike a disable, nothing in this process may start it again. A
        # start_remote_fixed() that already runs on another thread checks
        # the flag again under its lock.
        try:
            self.stop_remote_fixed(shutdown=True)
        except Exception:                                   # noqa: BLE001
            self._logger.exception("Error turning the remote gateway off.")
        self.core_shutdown()

    def on_plugin_disabled(self):
        """Disabled at runtime: remote access goes off with it, the setting
        stays, and start_remote_fixed() resumes its auto-off clock in a new
        session (this process published "off").

        PiNozCam is a restart-needing plugin (AssetPlugin, BlueprintPlugin),
        so OctoPrint 1.11 and 2.0 do not call this from the Plugin Manager:
        disable_plugin raises PluginNeedsRestart, the plugin keeps running
        until the restart, and on_shutdown turns remote access off then. It
        stays for any caller that does disable it live.

        OctoPrint can call the enable and disable hooks while it loads
        plugins, before it sets _logger and _settings. There is nothing to
        stop then. There is no on_plugin_enabled for that reason: an error
        in it can stop OctoPrint from starting. A start comes only from
        on_after_startup, which OctoPrint also calls for a plugin enabled
        at runtime."""
        if getattr(self, "_settings", None) is None or getattr(self, "_logger", None) is None:
            return
        try:
            self.stop_remote_fixed()
        except Exception:                                   # noqa: BLE001
            self._logger.exception("Error turning the remote gateway off.")

    def is_blueprint_csrf_protected(self):
        """Require CSRF tokens on this plugin's endpoints."""
        return True

    def is_template_autoescaped(self):
        """Opt in to Jinja autoescaping, which 1.13.0 will enforce anyway."""
        return True

    def get_template_vars(self):
        """Expose the installed plugin version to PiNozCam templates."""
        return {"plugin_version": self._plugin_version}

    def get_template_configs(self):
        """Return PiNozCam tab, settings and wizard templates."""
        return [
            dict(type="tab", custom_bindings=True),
            dict(type="settings", name="PiNozCam", custom_bindings=True,
                 template="pinozcam_settings.jinja2"),
            dict(type="wizard", name="PiNozCam", custom_bindings=True,
                 template="pinozcam_wizard.jinja2"),
        ]

    def get_wizard_version(self):
        """Bump to show the wizard again after a change that needs a choice."""
        return 1

    def is_wizard_required(self):
        """Offer the wizard once per wizard version through OctoPrint."""
        return True

    def get_wizard_details(self):
        """Extra data for the wizard template. None needed."""
        return {}

    def _any_camera_configured(self):
        """True if some camera source is configured. Does not fetch."""
        if self.custom_snapshot_url:
            return True
        # Not the raw webcam.snapshot key: OctoPrint 1.9 migrates it into
        # the classicwebcam plugin and removes the original, so reading it
        # directly reports "no camera" on a 1.9+ machine that has one.
        if self._default_snapshot_url():
            return True
        return bool(self.cameras)

    def on_wizard_finish(self, handled):
        """Log what the first-run wizard ended up configuring."""
        self._logger.info(
            "Setup wizard finished (handled=%s): action=%s, camera=%s",
            handled, self.action,
            "configured" if self._any_camera_configured() else "none")

    def get_assets(self):
        """The JavaScript and CSS OctoPrint should serve for this plugin."""
        # The order matters. pinozcam_mask.js registers a Knockout binding
        # that the PiNozCam tab uses, and pinozcam.js uses the live and
        # remote scripts, so it comes last.
        return dict(js=["js/lib/qrcode.js", "js/pinozcam_mask.js",
                        "js/pinozcam_live.js", "js/pinozcam_remote.js",
                        "js/pinozcam.js"],
                    css=["css/pinozcam.css"],
                    )

    def get_update_information(self, *args, **kwargs):
        """Return the GitHub-release update configuration.

        A stable version tracks stable releases. OctoPrint compares a
        pre-release with a pip URL by inequality (python_unequal), so it
        would offer the older 1.1.1 to 1.1.2rc1+a72. _PrereleaseCheck checks
        a pre-release instead: it offers newer pre-releases and newer stable
        versions, never an older one, and ignores the build suffix after "+".
        """
        check = dict(
            displayName="PiNozCam",
            displayVersion=self._plugin_version,
            type="github_release",
            current=self._plugin_version,
            user="DrAlexLiu",
            repo="OctoPrint-PiNozCam",
            prerelease=False,
            # update method: pip
            pip=(
                "https://github.com/DrAlexLiu/"
                "OctoPrint-PiNozCam/archive/{target}.zip")
        )
        if _is_prerelease(self._plugin_version):
            check.update(type="python_checker",
                         python_checker=_PRERELEASE_CHECK,
                         current=self._plugin_version.split("+", 1)[0])
        return dict(pinozcam=check)


def _is_prerelease(version):
    """True for a pre-release (rc, beta, dev), by OctoPrint's own rule."""
    try:
        from octoprint.util.version import is_stable
        return not is_stable(version)
    except Exception:                                     # noqa: BLE001
        return False      # unknown: the stable check


class _PrereleaseCheck:
    """The update check of a pre-release: OctoPrint's own github_release
    check with pre-releases included and the versions compared by order
    ("python": remote newer than installed), not by inequality.

    A python_checker, because OctoPrint itself turns any github_release
    check of a pre-release with a pip URL into python_unequal.
    """

    def get_latest(self, target, check, full_data=False, online=True):
        """OctoPrint's (information, is_current) for `check`."""
        from octoprint.plugins.softwareupdate.version_checks import github_release
        return github_release.get_latest(target, dict(
            check, type="github_release", prerelease=True,
            release_compare="python", force_base=False), online=online)

    def __repr__(self):
        # OctoPrint keys its version cache on the repr of the check; an
        # address would make every start check again.
        return "PiNozCam pre-release check"


_PRERELEASE_CHECK = _PrereleaseCheck()


__plugin_name__ = "PiNozCam"
__plugin_pythoncompat__ = ">=3.7,<4"
# Detection is local. The optional parts (Telegram, Discord, the webhook and
# remote access) send pictures and printer data to other services. The Plugin
# Manager shows this link to a user who decides whether to install; the page on
# plugins.octoprint.org has the same one.
__plugin_privacypolicy__ = (
    "https://pinozcam.readthedocs.io/en/latest/#-private-by-default"
)


def __plugin_load__():
    """Entry point OctoPrint calls to construct the plugin."""
    global __plugin_implementation__
    plugin = PinozcamPlugin()
    __plugin_implementation__ = plugin

    global __plugin_hooks__
    __plugin_hooks__ = {
        "octoprint.plugin.softwareupdate.check_config": plugin.get_update_information,
        # Without this line OctoPrint never creates PLUGIN_PINOZCAM_CONTROL,
        # and _require_control() (api.py) quietly falls back to ADMIN-only:
        # administrators notice nothing, the "users" group gets 403.
        "octoprint.access.permissions": plugin.get_additional_permissions,
    }

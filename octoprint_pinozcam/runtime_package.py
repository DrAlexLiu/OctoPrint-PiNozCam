"""Downloads the Wheel of the runtime package again with OctoPrint's own pip.

For pinozcam/runtime_repair.py, which replaces damaged files with it. The
requirement is the one that the installed plugin brings in its metadata, a
version on PyPI or a file of a GitHub Release, so the Wheel comes from the
same place and is the same one. Nothing is installed or removed here.
"""
import email.parser
import glob
import os
import re
import shlex

from octoprint.util.pip import create_pip_caller

from pinozcam.host import HostError

# The end of pip's output that goes into the log.
LAST_LINES = 15
# The folder that the plugin is installed in.
SITE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Options of the Plugin Manager's pip that only an installation has.
INSTALL_ONLY = ("--user", "--break-system-packages", "--no-warn-script-location",
                "--no-warn-conflicts", "--compile", "--no-compile", "--upgrade", "-U",
                "--force-reinstall", "--ignore-installed", "-I")
# What setup.py writes: one version, or one Wheel of a release of this project.
REQUIREMENT = re.compile(
    r"pinozcam-runtime(?:-[a-z0-9]+)?(?: ?==[A-Za-z0-9.+!]+"
    r"| ?@ ?https://github\.com/DrAlexLiu/OctoPrint-PiNozCam/releases/download/"
    r"[A-Za-z0-9.+_/-]+\.whl)\Z")


def requirement(site, version):
    """What the plugin in ``site`` asks pip for to get its runtime package, or
    None. ``version`` is the version of the plugin that runs: an update that
    was cut off can leave the metadata of another one behind. By hand, because
    Python 3.7 has no importlib.metadata.
    """
    for name in os.listdir(site):
        path = os.path.join(site, name, "METADATA")
        if (not re.match(r"octoprint[-_.]pinozcam-.*\.dist-info\Z", name, re.I)
                or not os.path.isfile(path)):
            continue
        with open(path, encoding="utf-8", errors="replace") as handle:
            metadata = email.parser.HeaderParser().parse(handle)
        if metadata.get("Version") == version:
            for need in metadata.get_all("Requires-Dist") or ():
                if REQUIREMENT.match(need):
                    return need
    return None


def download(folder, version, settings):
    """Download that Wheel into the empty ``folder`` and return its path.
    Blocks; raises HostError.

    With the pip and the options that the Plugin Manager uses, so it works
    where the installation of the plugin worked.
    """
    try:
        need = requirement(SITE, version)
        if need is None:
            raise HostError("ERROR: PiNozCam does not know where the package came from")
        caller = create_pip_caller(
            command=settings.global_get(["server", "commands", "localPipCommand"]))
        if not caller.available:
            raise HostError("ERROR: OctoPrint found no pip that it can use")
        options = shlex.split(
            settings.global_get(["plugins", "pluginmanager", "pip_args"]) or "")
        code, out, err = caller.execute(
            "download", "--no-deps", "--only-binary=:all:", "--no-cache-dir",
            "--no-input", "--disable-pip-version-check", "--dest", folder, need,
            *[option for option in options if option not in INSTALL_ONLY])
    except HostError:
        raise
    except Exception as exc:  # noqa: BLE001 -- OctoPrint's and sarge's own
        raise HostError("ERROR: pip did not run (%s: %s)"
                        % (type(exc).__name__, exc)) from exc
    wheels = glob.glob(os.path.join(glob.escape(folder), "*.whl"))
    if code != 0 or len(wheels) != 1:
        lines = [line.rstrip() for line in list(out or ()) + list(err or ())
                 if line.strip()]
        raise HostError("\n".join(lines[-LAST_LINES:]) or
                        "ERROR: pip ended with code %s" % code)
    return wheels[0]

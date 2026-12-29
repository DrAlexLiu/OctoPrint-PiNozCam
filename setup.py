import glob
import importlib.util
import os
import struct
import sys
import sysconfig
import threading

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py

plugin_version = "1.1.2rc3"
runtime_version = "1.1.2rc3"
plugin_license = "AGPL-3.0-only"
plugin_url = "https://github.com/DrAlexLiu/OctoPrint-PiNozCam"

# Native inference is supplied by a target-specific runtime dependency.
plugin_requires = [
    "pillow",
    "pyTelegramBotAPI",
    "websocket-client",
]

# Build metadata selects one target runtime. Accelerator variants share the
# platform tag of their CPU architecture and are distinguished by
# distribution/version name.
_ARCH_PLAT = {
    "armhf": "linux_armv7l",
    "armhf-a72": "linux_armv7l",
    "armhf-a53": "linux_armv7l",
    "armhf-lowmem": "linux_armv7l",
    "aarch64": "linux_aarch64",
    "aarch64-a72": "linux_aarch64",
    "aarch64-a53": "linux_aarch64",
    "aarch64-lowmem": "linux_aarch64",
    "aarch64-sdot": "linux_aarch64",
    "aarch64-rknn3566": "linux_aarch64",
    "aarch64-rknn3576": "linux_aarch64",
    "aarch64-rknn3588": "linux_aarch64",
    "aarch64-awnn": "linux_aarch64",
    "aarch64-bpu-x5": "linux_aarch64",
    "aarch64-awnnt527": "linux_aarch64",
    "aarch64-vulkan": "linux_aarch64",
    "x86_64": "linux_x86_64",
    "x86_64-vulkan": "linux_x86_64",
    "macos_arm64": "macosx_14_0_arm64",
}
# Targets with a published native runtime.
_RUNNABLE_ARCHES = {
    "armhf",
    "armhf-a72",
    "armhf-a53",
    "armhf-lowmem",
    "aarch64",
    "aarch64-a72",
    "aarch64-a53",
    "aarch64-lowmem",
    "aarch64-sdot",
    "aarch64-rknn3566",
    "aarch64-rknn3576",
    "aarch64-rknn3588",
    "aarch64-awnn",
    "aarch64-bpu-x5",
    "aarch64-awnnt527",
    "aarch64-vulkan",
    "x86_64",
    "x86_64-vulkan",
    "macos_arm64",
}
# Map platform tags to CPU ABI; accelerator type is detected separately.
_HOST_CPU_ARCH = {
    "linux_armv7l": "armhf",
    "linux_armv8l": "armhf",  # a 64-bit kernel, seen by a 32-bit system
    "linux_aarch64": "aarch64",
    "linux_x86_64": "x86_64",
}
_X86_VULKAN_GPU_VENDORS = frozenset(("0x1002", "0x10de", "0x8086"))

_host = sysconfig.get_platform().replace("-", "_").replace(".", "_")
_host_cpu_arch = _HOST_CPU_ARCH.get(_host)
# macOS reports macosx_<major>_<minor>_arm64, which changes with every
# OS release, so it cannot be a key in _HOST_CPU_ARCH. uname is stable.
if _host_cpu_arch is None and os.uname().sysname == "Darwin" \
        and os.uname().machine.lower() in ("arm64", "aarch64"):
    _host_cpu_arch = "macos_arm64"
# A 32-bit Raspberry Pi userspace may report an aarch64 kernel platform.
# Interpreter pointer size decides which daemon can actually execute.
_HOST_PLAT_OVERRIDE = None
if struct.calcsize("P") * 8 == 32 and _host in ("linux_aarch64", "linux_armv8l"):
    _host_cpu_arch = "armhf"
    _HOST_PLAT_OVERRIDE = _ARCH_PLAT["armhf"]

_TARGET_ARCH = os.environ.get("PINOZCAM_ARCH", "").strip()
if _TARGET_ARCH and _TARGET_ARCH not in _ARCH_PLAT:
    print("PINOZCAM_ARCH must be one of: {}".format(", ".join(sorted(_ARCH_PLAT))))
    sys.exit(-1)
_TARGET_PLAT = _ARCH_PLAT.get(_TARGET_ARCH)

# Fail closed when an ambient build has no published runtime target.
if not _TARGET_ARCH and not os.environ.get("PINOZCAM_ALLOW_HOST_WHEEL"):
    _runnable_plats = {_ARCH_PLAT[_a] for _a in _RUNNABLE_ARCHES}
    # Compare the RESOLVED architecture, not the raw platform string. On
    # Linux the two are the same ("linux_aarch64" either way), but macOS
    # reports the running OS version (macosx_26_0_arm64) while the Wheel tag
    # is pinned at the minimum supported one (macosx_14_0_arm64), so a
    # literal comparison rejects every Mac newer than 14.0 -- including the
    # ones that can run the daemon perfectly well.
    _host_plat_for_check = _ARCH_PLAT.get(_host_cpu_arch, _host)
    if _host_plat_for_check not in _runnable_plats:
        print(f"This host ({_host}) has no shipped daemon binary, so a wheel "
              "built here would install but never infer.")
        print("Set the target architecture explicitly:")
        for _arch in sorted(_RUNNABLE_ARCHES):
            print(f"    PINOZCAM_ARCH={_arch:<14} -> {_ARCH_PLAT[_arch]}")
        print("or PINOZCAM_ALLOW_HOST_WHEEL=1 for a UI-only local "
              "development wheel.")
        sys.exit(-1)


# The CPU board class (pinozcam/cpu_class.py): loaded by path, not imported
# through the package, because the core's other modules need Pillow, which
# need not be installed yet at this point of a fresh install. The plugin
# decides with the same functions at start, so both agree on one board.
def _load_core_module(name):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "pinozcam", name + ".py")
    spec = importlib.util.spec_from_file_location(
        "pinozcam_setup_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_cpu_class = _load_core_module("cpu_class")
_rknn_library = _load_core_module("rknn_library")


# Keep build-time hardware probes independent of runtime dependencies.
def _device_tree_compatible():
    """Return the device tree's compatible entries, empty when there is none."""
    try:
        with open("/proc/device-tree/compatible", "rb") as handle:
            return handle.read().split(b"\x00")
    except OSError:
        return []


def _detect_rockchip_chip():
    """Return the Rockchip SoC name from the device tree, if present."""
    for entry in _device_tree_compatible():
        if not entry.startswith(b"rockchip,"):
            continue
        candidate = entry[len(b"rockchip,"):]
        if b"-" not in candidate:
            return candidate.decode("ascii", "replace")
    return None


def _board_rknn_library():
    """Return the path of the board's own librknnrt.so, or None."""
    return next((p for p in (
        "/usr/lib/librknnrt.so",
        "/usr/lib/aarch64-linux-gnu/librknnrt.so",
        "/usr/local/lib/librknnrt.so") if os.path.exists(p)), None)


def _rknn_runtime_present():
    """Return whether a supported Rockchip userspace runtime is installed and
    the NPU is not switched off."""
    return (not _cpu_class.rknpu_switched_off()
            and _board_rknn_library() is not None)


def _awnn_runtime_present():
    """Return whether the Allwinner NPU device and runtime are available."""
    if not os.path.exists("/dev/vipcore"):
        return False
    return any(os.path.exists(p) for p in (
        "/usr/local/lib/libNBGlinker.so", "/usr/lib/libNBGlinker.so"))


def _acl_runtime_present():
    """Return whether the Ascend device and CANN userspace are available.

    Mirrors nozcam_backend._acl_runtime_present. Duplicated rather than
    imported because that module needs Pillow, which may not be installed
    yet at this point of a fresh install.
    """
    if not os.path.exists("/dev/davinci0"):
        return False
    for root in ("/usr/local/Ascend/ascend-toolkit/latest",
                 os.path.expanduser("~/Ascend/ascend-toolkit/latest")):
        for sub in ("lib64", "aarch64-linux/lib64"):
            if os.path.exists(os.path.join(root, sub, "libascendcl.so")):
                return True
    return False


# Duplicated from nozcam_backend rather than imported: that module does
# "from PIL import Image", which need not be installable yet at this point in
# a fresh install. The two copies must stay in step.
_AWNN_V113_LIB_DIRS = (
    "/usr/local/lib",
    "/usr/lib",
    "/usr/lib/walnutpi/walnutpi.npu/walnutpi_npu/_awnn_lib/t527/lib",
)


def _detect_allwinner_vip_chip():
    """Return the Allwinner SoC name from the device tree, or None."""
    for entry in _device_tree_compatible():
        if entry.startswith(b"allwinner,"):
            return entry[len(b"allwinner,"):].decode("ascii", "replace")
    return None


def _awnn_t527_runtime_present():
    """Return whether this is a T527 carrying the VIPLite v1.13 runtime.

    Tested before the A733 check because it is the more specific claim: both
    chips expose /dev/vipcore, so the SoC name is what separates them.
    """
    if not os.path.exists("/dev/vipcore"):
        return False
    if _detect_allwinner_vip_chip() != "t527":
        return False
    return any(os.path.exists(os.path.join(directory, "libVIPlite.so"))
               for directory in _AWNN_V113_LIB_DIRS)


# Duplicated from nozcam_backend rather than imported: that module does
# "from PIL import Image", which need not be installable yet during a fresh
# install. The two copies must stay in step.
_BPU_LIB_PATHS = (
    "/usr/lib/libdnn.so",
    "/usr/lib/aarch64-linux-gnu/libdnn.so",
    "/usr/local/lib/libdnn.so",
)

_SUPPORTED_BPU_CHIPS = _cpu_class.BPU_CHIPS


def _detect_drobotics_chip():
    """Return the D-Robotics SoC name from the device tree, or None."""
    for entry in _device_tree_compatible():
        text = entry.decode("ascii", "replace").strip()
        if "," not in text:
            continue
        vendor, _, chip = text.partition(",")
        if vendor.strip().lower() == "d-robotics":
            return chip.strip().lower()
    return None


def _bpu_runtime_present():
    """Return whether the D-Robotics BPU runtime and device are installed.

    The X5 exposes no dedicated node -- the BPU is reached through libdnn
    over /dev/ion -- so both the device and the library are required.
    """
    if not os.path.exists("/dev/ion"):
        return False
    return any(os.path.exists(path) for path in _BPU_LIB_PATHS)


def _detect_nvidia_tegra():
    """Return whether the device tree identifies an NVIDIA Tegra SoC."""
    return any(entry.startswith(b"nvidia,tegra")
               for entry in _device_tree_compatible())


def _vulkan_runtime_present():
    """Return whether this 64-bit ARM or x86 host has a Vulkan loader and a
    glibc that the GPU Wheel runs on."""
    if (struct.calcsize("P") * 8 != 64
            or not _cpu_class.glibc_fits_gpu_wheel()):
        return False
    machine = os.uname().machine.lower()
    multiarch = {
        "aarch64": "aarch64-linux-gnu",
        "arm64": "aarch64-linux-gnu",
        "x86_64": "x86_64-linux-gnu",
        "amd64": "x86_64-linux-gnu",
    }.get(machine)
    if multiarch is None:
        return False
    return any(os.path.exists(p) for p in (
        f"/lib/{multiarch}/libvulkan.so.1",
        f"/usr/lib/{multiarch}/libvulkan.so.1",
        "/usr/local/lib/libvulkan.so.1",
    ))


def _detect_x86_vulkan_gpu():
    """Return whether x86 PCI data shows a supported display GPU vendor."""
    if _host_cpu_arch != "x86_64":
        return False
    for device in glob.glob("/sys/bus/pci/devices/*"):
        try:
            with open(os.path.join(device, "class")) as handle:
                pci_class = handle.read().strip().lower()
            with open(os.path.join(device, "vendor")) as handle:
                vendor = handle.read().strip().lower()
        except OSError:
            continue
        if (pci_class.startswith("0x03")
                and vendor in _X86_VULKAN_GPU_VENDORS):
            return True
    return False


# PEP 440 local versions distinguish accelerator builds sharing one ABI tag.
_VERSION_SUFFIX = {
    "armhf-a72": "+a72",
    "armhf-a53": "+a53",
    "armhf-lowmem": "+lowmem",
    "aarch64-a72": "+a72",
    "aarch64-a53": "+a53",
    "aarch64-lowmem": "+lowmem",
    "aarch64-sdot": "+sdot",
    "aarch64-rknn3566": "+rknn3566",
    "aarch64-rknn3576": "+rknn3576",
    "aarch64-rknn3588": "+rknn3588",
    "aarch64-awnn": "+awnn",
    "aarch64-bpu-x5": "+bpux5",
    "aarch64-awnnt527": "+awnnt527",
    "aarch64-vulkan": "+vulkan",
    "x86_64-vulkan": "+vulkan",
}
if _TARGET_ARCH in _VERSION_SUFFIX:
    plugin_version = plugin_version + _VERSION_SUFFIX[_TARGET_ARCH]

try:
    from setuptools.command.bdist_wheel import bdist_wheel as _bdist_wheel
except ImportError:
    try:
        from wheel.bdist_wheel import bdist_wheel as _bdist_wheel
    except ImportError:
        _bdist_wheel = None

if _bdist_wheel is not None:
    class bdist_wheel(_bdist_wheel):
        """A wheel tagged for a platform, never `any`."""

        def finalize_options(self):
            """Mark the wheel platform-specific after normal setup."""
            _bdist_wheel.finalize_options(self)
            self.root_is_pure = False

        def get_tag(self):
            """Return a Python-agnostic tag for the selected Linux target."""
            # Python code is ABI-neutral; only the native runtime is platformed.
            _python, _abi, plat = _bdist_wheel.get_tag(self)
            return "py3", "none", (
                _TARGET_PLAT or _HOST_PLAT_OVERRIDE or plat)
    _WHEEL_CMDCLASS = {"bdist_wheel": bdist_wheel}
else:
    # A source installation does not require Wheel build support.
    _WHEEL_CMDCLASS = {}


class build_py(_build_py):
    """Also gets Rockchip's librknnrt.so, where the board needs it."""

    def run(self):
        """Copy the plugin's files, then download the library beside them.

        Only for the board that runs this setup.py. A Wheel made for other
        computers must never contain the library: its licence does not let
        us pass it on.
        """
        super().run()
        if (_TARGET_ARCH or os.environ.get("PINOZCAM_ALLOW_HOST_WHEEL")
                or getattr(self, "editable_mode", False)
                or not str(_runtime_target).startswith("rknn")
                or not _rknn_library.needed(_board_rknn_library())):
            return
        folder = os.path.join(self.build_lib, "pinozcam", "rknn")
        print("PiNozCam downloads the Rockchip NPU library from %s"
              % _rknn_library.URL)
        try:
            _rknn_library.RknnLibrary(
                folder, None, threading.Event()).download()
        except _rknn_library.DownloadFailed as exc:
            # Not a reason to stop: the plugin tries again at its start and
            # the CPU does the work until then.
            print("The Rockchip NPU library could not be downloaded: %s"
                  % exc)


setup_parameters = {
    "license": plugin_license,
    "version": plugin_version,
    "install_requires": list(plugin_requires),
    "url": plugin_url,
    "project_urls": {"Homepage": plugin_url},
}

setup_parameters["cmdclass"] = {"build_py": build_py, **_WHEEL_CMDCLASS}

# Metadata describing which external runtime setup.py requests.
_ARCH_RUNTIME = {
    "armhf": "armhf",
    "armhf-a72": "armhf_a72",
    "armhf-a53": "armhf_a53",
    "armhf-lowmem": "armhf_lowmem",
    "aarch64": "aarch64",
    "aarch64-a72": "aarch64_a72",
    "aarch64-a53": "aarch64_a53",
    "aarch64-lowmem": "aarch64_lowmem",
    "aarch64-sdot": "aarch64_sdot",
    "aarch64-rknn3566": "rknn3566",
    "aarch64-rknn3576": "rknn3576",
    "aarch64-rknn3588": "rknn3588",
    "aarch64-awnn": "awnn",
    "aarch64-awnnt527": "awnnt527",
    "aarch64-bpu-x5": "bpu_x5",
    "aarch64-acl": "acl",
    "aarch64-vulkan": "vulkan",
    "macos_arm64": "macos_arm64",
    "x86_64": "x86_64",
    "x86_64-vulkan": "vulkan_x86_64",
}
# This runs for the AMBIENT case too: it is the real distribution path.
# OctoPrint's Plugin Manager runs `pip install <source archive>` directly on
# the target board, so setup.py can name the one runtime dependency that board
# needs instead of downloading every backend.
#
# PINOZCAM_ARCH stays meaningful on top of this for the one case
# detection cannot cover: pre-building a wheel on a DIFFERENT machine than
# the one it will be installed on (e.g. a CI box with no NPU hardware of
# its own, producing an aarch64-rknn3588 wheel for later distribution).
# The selection rule itself is cpu_class.install_target, shared with the
# plugin: at start the plugin looks for this same target first, so the Wheel
# installed here is the one it runs. An accelerator target needs the vendor
# library as well as the chip (an RDK X5 without libdnn gets the CPU runtime
# of its board class). On a Rockchip board the running NPU driver is enough:
# a missing librknnrt.so is downloaded from Rockchip during this installation
# (build_py above). A CPU-only ARM board gets the ONE runtime of its board
# class, which holds the one CPU model for that class. There is no second CPU
# model and no fallback from one CPU model to another.
# An explicit PINOZCAM_ARCH names the target itself ("aarch64" is the
# standard class).
if _TARGET_ARCH:
    _runtime_target = _ARCH_RUNTIME.get(_TARGET_ARCH)
else:
    if _host_cpu_arch in _cpu_class.ARM_TAGS:
        _board_class, _board_class_reason = _cpu_class.detect(_host_cpu_arch)
    else:
        _board_class, _board_class_reason = _cpu_class.STANDARD, None
    _runtime_target = _cpu_class.install_target(
        _host_cpu_arch, _board_class,
        rockchip_chip=_detect_rockchip_chip(),
        rknn_runtime=_rknn_runtime_present() or _cpu_class.rknpu_bound(),
        t527_runtime=_awnn_t527_runtime_present(),
        bpu_chip=_detect_drobotics_chip(),
        bpu_runtime=_bpu_runtime_present(),
        awnn_runtime=_awnn_runtime_present(),
        acl_runtime=_acl_runtime_present(),
        tegra=_detect_nvidia_tegra(),
        vulkan_loader=_vulkan_runtime_present(),
        x86_gpu=_detect_x86_vulkan_gpu(),
    )
    if (_host_cpu_arch in _cpu_class.ARM_TAGS and _runtime_target
            == _cpu_class.runtime_target(_host_cpu_arch, _board_class)):
        print("PiNozCam CPU board class: %s (%s)"
              % (_board_class, _board_class_reason))

# The GitHub source archive contains only the plugin. The outer pip process
# installs one immutable target Wheel, pinned to this exact version. The
# CPU and GPU runtimes are published to PyPI (see _PYPI_PUBLISHED_DISTS) and
# resolve through the normal index; every other target has no PyPI project
# and keeps depending on the matching GitHub Release asset by direct PEP 508
# URL, not a nested installer or custom downloader.
_RUNTIME_REQUIREMENTS = {
    "armhf": (
        "pinozcam-runtime",
        "pinozcam_runtime-%s-py3-none-manylinux2014_armv7l.whl",
    ),
    "aarch64": (
        "pinozcam-runtime",
        "pinozcam_runtime-%s-py3-none-manylinux2014_aarch64.whl",
    ),
    # One runtime per CPU board class (pinozcam/cpu_class.py), each with
    # its one CPU model; the standard class is "armhf" / "aarch64" above.
    "armhf_a72": (
        "pinozcam-runtime-a72",
        "pinozcam_runtime_a72-%s-py3-none-manylinux2014_armv7l.whl",
    ),
    "armhf_a53": (
        "pinozcam-runtime-a53",
        "pinozcam_runtime_a53-%s-py3-none-manylinux2014_armv7l.whl",
    ),
    "armhf_lowmem": (
        "pinozcam-runtime-lowmem",
        "pinozcam_runtime_lowmem-%s-py3-none-manylinux2014_armv7l.whl",
    ),
    "aarch64_a72": (
        "pinozcam-runtime-a72",
        "pinozcam_runtime_a72-%s-py3-none-manylinux2014_aarch64.whl",
    ),
    "aarch64_a53": (
        "pinozcam-runtime-a53",
        "pinozcam_runtime_a53-%s-py3-none-manylinux2014_aarch64.whl",
    ),
    "aarch64_lowmem": (
        "pinozcam-runtime-lowmem",
        "pinozcam_runtime_lowmem-%s-py3-none-manylinux2014_aarch64.whl",
    ),
    # The sdot class (cpu_class.SDOT_PARTS), aarch64 only.
    "aarch64_sdot": (
        "pinozcam-runtime-sdot",
        "pinozcam_runtime_sdot-%s-py3-none-manylinux2014_aarch64.whl",
    ),
    "x86_64": (
        "pinozcam-runtime",
        "pinozcam_runtime-%s-py3-none-manylinux2014_x86_64.whl",
    ),
    "macos_arm64": (
        "pinozcam-runtime",
        "pinozcam_runtime-%s-py3-none-macosx_14_0_arm64.whl",
    ),
    "rknn3566": (
        "pinozcam-runtime-rknn3566",
        "pinozcam_runtime_rknn3566-%s-py3-none-linux_aarch64.whl",
    ),
    "rknn3576": (
        "pinozcam-runtime-rknn3576",
        "pinozcam_runtime_rknn3576-%s-py3-none-linux_aarch64.whl",
    ),
    "rknn3588": (
        "pinozcam-runtime-rknn3588",
        "pinozcam_runtime_rknn3588-%s-py3-none-linux_aarch64.whl",
    ),
    "awnn": (
        "pinozcam-runtime-a733",
        "pinozcam_runtime_a733-%s-py3-none-linux_aarch64.whl",
    ),
    "bpu_x5": (
        "pinozcam-runtime-rdkx5",
        "pinozcam_runtime_rdkx5-%s-py3-none-linux_aarch64.whl",
    ),
    "awnnt527": (
        "pinozcam-runtime-t527",
        "pinozcam_runtime_t527-%s-py3-none-linux_aarch64.whl",
    ),
    "vulkan": (
        "pinozcam-runtime-gpu",
        "pinozcam_runtime_gpu-%s-py3-none-manylinux_2_35_aarch64.whl",
    ),
    "vulkan_x86_64": (
        "pinozcam-runtime-gpu",
        "pinozcam_runtime_gpu-%s-py3-none-manylinux_2_35_x86_64.whl",
    ),
}
_RUNTIME_RELEASE_BASE = (
    "https://github.com/DrAlexLiu/OctoPrint-PiNozCam/releases/download")
# Dists actually published to PyPI (publish-pypi.yml, "cpu" and "gpu"
# targets only). Everything else -- the NPU-specific runtimes and the CPU
# board-class runtimes (a72, a53, lowmem, sdot) -- has no PyPI project and must
# keep resolving from the GitHub Release asset.
_PYPI_PUBLISHED_DISTS = frozenset(("pinozcam-runtime", "pinozcam-runtime-gpu"))

if (not _TARGET_ARCH and _host_cpu_arch in _cpu_class.ARM_TAGS
        and _runtime_target not in _RUNTIME_REQUIREMENTS):
    # An Ascend NPU: it has no released Wheel. The plugin looks for the CPU
    # runtime of the board class next (_cpu_runtime_candidates).
    print("PiNozCam does not support the NPU of this board yet (%s). It uses "
          "the CPU." % _runtime_target)
    _runtime_target = _cpu_class.runtime_target(_host_cpu_arch, _board_class)

if _runtime_target in _RUNTIME_REQUIREMENTS:
    _runtime_dist, _runtime_wheel = _RUNTIME_REQUIREMENTS[_runtime_target]
    if _runtime_dist in _PYPI_PUBLISHED_DISTS:
        _runtime_requirement = f"{_runtime_dist}=={runtime_version}"
    else:
        _runtime_filename = _runtime_wheel % runtime_version
        _runtime_url = (f"{_RUNTIME_RELEASE_BASE}/{runtime_version}/"
                        f"{_runtime_filename}")
        _runtime_requirement = f"{_runtime_dist} @ {_runtime_url}"
    setup_parameters.setdefault("install_requires", []).append(
        _runtime_requirement)
    print(f"PiNozCam runtime target: {_runtime_target}")
    print(f"PiNozCam runtime dependency: {_runtime_requirement}")

setup(**setup_parameters)

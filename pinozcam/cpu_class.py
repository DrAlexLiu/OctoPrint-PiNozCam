"""Which CPU model a CPU-only ARM board runs: its board class.

A CPU-only board gets exactly one CPU model, the one for its board class,
delivered as one runtime Wheel per class. There is no CPU-to-CPU fallback (no
Winograd -> standard); if that model fails, AI cannot start. Only an
accelerator (GPU / NPU / BPU / CoreML) falls back, to the CPU model its own
runtime Wheel carries.

The class, and the runtime target as a whole (install_target), are decided
twice from the same pure functions, so both answers agree on one board:
  * at install time, by setup.py, which names the one runtime Wheel of this
    class as the plugin's dependency (setup.py loads this file by path:
    Pillow and the rest of the core need not be installed yet);
  * at plugin start, by nozcam_backend, which looks for that runtime and,
    when only another class's runtime is installed (an SD card moved to a
    different board), says "AI cannot start" and asks for a reinstall
    instead of running the wrong model.

Classes (memory first, then core type; boards whose cores are all Arm
Cortex-A53 / A72 without SDOT are the Winograd boards):
  lowmem    Winograd board below LOWMEM_THRESHOLD_MIB, or MemTotal unknown
            (Pi Zero 2 W): 640x352, partial Winograd r5f5
  a53       every core Cortex-A53 (Pi 3): 640x352, full Winograd
  a72       any other Winograd board: Cortex-A72 (Pi 4, CM4) or A53 + A72
            (RK3399): 640x384, full Winograd
  sdot      (aarch64 only) every core one of SDOT_PARTS (Cortex-A55, A76,
            A78, A78AE) reporting asimddp, alone (Pi 5, Jetson Orin CPU,
            RK3566) or mixed (RK3588, A733, Q6A): 640x384 with the
            requantized int8 Winograd operator (wino8, 16 layers)
  standard  everything else (unmeasured cores, armhf on SDOT cores, any
            doubt): 640x384

Standard library only, Python 3.7+.
"""

import glob
import os
import re

STANDARD = "standard"
A72 = "a72"
A53 = "a53"
LOWMEM = "lowmem"
SDOT = "sdot"
CLASSES = (STANDARD, A72, A53, LOWMEM, SDOT)

# The CPU runtimes that come in one Wheel per class. Every other target
# (x86_64, macOS, the GPU and NPU runtimes) ships one CPU model for all
# its boards and has no class.
ARM_TAGS = ("armhf", "aarch64")

# Distribution and Python module of each class's runtime Wheel. The
# standard class keeps the names every earlier release used.
RUNTIME_DISTS = {
    STANDARD: "pinozcam-runtime",
    A72: "pinozcam-runtime-a72",
    A53: "pinozcam-runtime-a53",
    LOWMEM: "pinozcam-runtime-lowmem",
    SDOT: "pinozcam-runtime-sdot",
}
RUNTIME_MODULES = {
    STANDARD: "pinozcam_runner",
    A72: "pinozcam_runner_a72",
    A53: "pinozcam_runner_a53",
    LOWMEM: "pinozcam_runner_lowmem",
    SDOT: "pinozcam_runner_sdot",
}

# Short user-facing names, for the "installed on another board" message.
# The standard class is every board that is not below, from an unmeasured
# core to a Pi 5 with a 32-bit system, so its name gives no example.
LABELS = {
    STANDARD: "a board that uses the standard model",
    A72: "a Cortex-A72 board such as the Pi 4 / CM4",
    A53: "a Cortex-A53 board such as the Pi 3",
    LOWMEM: "a low-memory board such as the Pi Zero 2 W",
    SDOT: "a 64-bit Cortex-A55 / A76 / A78 board such as the Pi 5",
}

# A Winograd board whose MemTotal is below this is the lowmem class.
# 512 MB boards report about 427-457 MiB, 1 GB boards 900 MiB or more.
LOWMEM_THRESHOLD_MIB = 768

# Cores whose boards get a Winograd model, by Arm part number, on any board
# and vendor: Cortex-A53 (Pi 3 / Zero 2 W, Allwinner H616/H618, ...) and
# Cortex-A72 (Pi 4, ...). Neither has SDOT, and there the Winograd model
# beats XNNPACK's int8 3x3 kernels (measured 1.24-1.39x on CM4, Pi 3 and
# Zero 2 W, 1.47x / 1.62x at 4 / 2 cores on an Orange Pi Zero2). Every core
# must be one of these parts and none may report asimddp: on SDOT cores the
# Winograd model is slower (1.65x on the Cortex-A78AE of a Jetson Orin).
# Other cores without SDOT (A35, A57, A73, ...) are unmeasured and stay
# standard until measured.
CORTEX_A53 = "0xd03"
CORTEX_A72 = "0xd08"
WINOGRAD_PARTS = {CORTEX_A53: "Cortex-A53", CORTEX_A72: "Cortex-A72"}

# The cores whose boards get the wino8 model (the sdot class), by Arm part
# number. The requantized int8 Winograd operator
# (pinozcam::wino8_conv3x3_nhwc.out) needs SDOT and is AArch64 code. Every
# core must be one of these parts and report asimddp, so the model is right
# for whichever of them the AI runs on; on a big.LITTLE board that is only
# the big ones (cpu_affinity.py). Measured against the plain model, with the
# same alarms:
#   Cortex-A55    RDK X5, 4 cores    541 -> 501 ms  (-7.4%)
#   Cortex-A76    Pi 5, 2 cores      358 -> 312 ms  (-12.9%)
#   Cortex-A78AE  Orin CPU, 3 cores  267 -> 235 ms  (-11.9%)
#   Cortex-A78    not measured: the core that the A78AE is made from
# Unmeasured parts stay standard.
CORTEX_A55 = "0xd05"
CORTEX_A76 = "0xd0b"
CORTEX_A78 = "0xd41"
CORTEX_A78AE = "0xd42"
SDOT_PARTS = {CORTEX_A55: "Cortex-A55", CORTEX_A76: "Cortex-A76",
              CORTEX_A78: "Cortex-A78", CORTEX_A78AE: "Cortex-A78AE"}
SDOT_TAGS = ("aarch64",)

# Class runtimes that a board class also runs, after its own. An SDOT board
# can still have the standard runtime of an older version. Its plain model
# runs on any core, so a board whose plugin is newer than its runtime keeps
# that one model instead of refusing. This is a choice between installed
# Wheels before the start, never a second try: if the model of the chosen
# runtime fails, AI cannot start.
ALSO_RUNS = {SDOT: (STANDARD,)}


def class_tags(cpu_class):
    """The machine tags that have a runtime of this class."""
    return SDOT_TAGS if cpu_class == SDOT else ARM_TAGS


def class_targets():
    """Every (machine tag, class) that has a runtime Wheel, in order."""
    return [(tag, cls) for tag in ARM_TAGS for cls in CLASSES
            if tag in class_tags(cls)]


def runtime_classes(cpu_class):
    """The classes whose runtime a board of this class runs, own first."""
    return (cpu_class,) + ALSO_RUNS.get(cpu_class, ())


def runtime_target(machine_tag, cpu_class):
    """The runtime target of a class: "aarch64", "aarch64_a72", ...

    The standard class keeps the plain architecture name.
    """
    if cpu_class == STANDARD:
        return machine_tag
    return f"{machine_tag}_{cpu_class}"


# The accelerator SoCs that have a runtime Wheel of their own.
RKNN_CHIPS = ("rk3566", "rk3576", "rk3588")
BPU_CHIPS = ("x5",)


def rknpu_bound():
    """Whether Rockchip's NPU driver (RKNPU) runs an NPU on this board.

    The driver alone is not enough: some images have it and switch the NPU
    off (rknpu_switched_off). The driver of the mainline kernel (rocket) does
    not count, librknnrt.so does not work with it.
    """
    return bool(glob.glob("/sys/bus/platform/drivers/RKNPU/*.npu"))


def rknpu_switched_off():
    """Whether the operating system has a Rockchip board's NPU switched off
    in the device tree, as a fresh Armbian for the Radxa Zero 3 does."""
    states = []
    for path in glob.glob("/proc/device-tree/npu@*/status"):
        try:
            with open(path, "rb") as handle:
                states.append(handle.read().strip(b"\x00"))
        except OSError:
            continue
    return bool(states) and all(state == b"disabled" for state in states)


# The GPU Wheels are tagged manylinux_2_35: pip refuses them on a system with
# an older glibc (JetPack 5, Ubuntu 20.04 and Debian 11 have 2.31), and then
# the whole plugin installation stops.
GPU_WHEEL_GLIBC = (2, 35)


def glibc_fits_gpu_wheel():
    """Whether pip can install a GPU Wheel here: glibc 2.35 or newer.

    An unreadable version counts as too old: another C library has none, and
    pip refuses the GPU Wheels there too.
    """
    try:
        text = os.confstr("CS_GNU_LIBC_VERSION")
    except (AttributeError, OSError, ValueError):
        return False
    found = re.match(r"glibc (\d+)\.(\d+)", text or "")
    return (found is not None
            and tuple(map(int, found.groups())) >= GPU_WHEEL_GLIBC)


def install_target(machine_tag, board_class=STANDARD, *,
                   rockchip_chip=None, rknn_runtime=False,
                   t527_runtime=False, bpu_chip=None, bpu_runtime=False,
                   awnn_runtime=False, acl_runtime=False, tegra=False,
                   vulkan_loader=False, x86_gpu=False):
    """The runtime target that setup.py installs on this machine.

    Pure function of the hardware probes, which setup.py and nozcam_backend
    each make with their own copies: setup.py names this target's Wheel as
    the plugin's dependency, and the plugin looks for this target first at
    start, so both pick the same Wheel. An accelerator target needs the
    vendor userspace library as well as the chip; without the library the
    board gets the CPU runtime of its board class. ``rknn_runtime`` is also
    True where only the library is missing (rknpu_bound): setup.py
    downloads it (rknn_library.py). ``vulkan_loader`` is False where the
    system is too old for the GPU Wheel. Returns names such as
    "rknn3566", "vulkan_x86_64", "aarch64_a53" or "x86_64"; None for an
    unknown machine.
    """
    if machine_tag == "aarch64":
        if rockchip_chip in RKNN_CHIPS and rknn_runtime:
            return "rknn" + rockchip_chip[2:]
        if t527_runtime:
            return "awnnt527"
        if bpu_chip in BPU_CHIPS and bpu_runtime:
            return f"bpu_{bpu_chip}"
        if awnn_runtime:
            return "awnn"
        if acl_runtime:
            return "acl"
        if tegra and vulkan_loader:
            return "vulkan"
    elif machine_tag == "x86_64" and x86_gpu and vulkan_loader:
        return "vulkan_x86_64"
    if machine_tag in ARM_TAGS:
        return runtime_target(machine_tag, board_class)
    return machine_tag


def read_board_model():
    """Return the device-tree model string, or None when unreadable."""
    for path in ("/proc/device-tree/model",
                 "/sys/firmware/devicetree/base/model"):
        try:
            with open(path, "rb") as handle:
                return handle.read().split(b"\x00")[0].decode(
                    "utf-8", "replace").strip()
        except OSError:
            continue
    return None


def read_cpuinfo():
    """Return /proc/cpuinfo as text, or None when unreadable."""
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8",
                  errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def parse_cpuinfo(text):
    """Return one dict per processor: implementer, part, features."""
    cores = []
    current = None
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key = key.strip().lower()
        value = value.strip()
        if key == "processor":
            current = {"implementer": None, "part": None, "features": None}
            cores.append(current)
        elif current is None:
            continue
        elif key == "cpu implementer":
            current["implementer"] = value.lower()
        elif key == "cpu part":
            current["part"] = value.lower()
        elif key == "features":
            current["features"] = value.split()
    return cores


def read_meminfo():
    """Return /proc/meminfo as text, or None when unreadable."""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8",
                  errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def parse_mem_total_mib(text):
    """Return MemTotal from /proc/meminfo text in MiB, or None.

    None for anything unexpected: no text, no MemTotal line, a value that is
    not a positive integer, or a unit other than kB.
    """
    if not text:
        return None
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if not sep or key.strip() != "MemTotal":
            continue
        fields = value.split()
        if len(fields) != 2 or fields[1] != "kB":
            return None
        try:
            amount = int(fields[0])
        except ValueError:
            return None
        return amount / 1024.0 if amount > 0 else None
    return None


def sysconf_mem_total_mib():
    """Physical memory in MiB from sysconf, or None.

    The fallback for systems without /proc/meminfo, macOS above all, which
    would otherwise count as "MemTotal unknown" and so as low-memory. On
    Linux it equals MemTotal.
    """
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):
        return None
    if pages <= 0 or page_size <= 0:
        return None
    return pages * page_size / 1048576.0


def mem_total_mib():
    """MemTotal in MiB: /proc/meminfo, else sysconf, else None (unknown)."""
    mib = parse_mem_total_mib(read_meminfo())
    return mib if mib is not None else sysconf_mem_total_mib()


def is_low_memory(mem_total):
    """True below LOWMEM_THRESHOLD_MIB, and when MemTotal is unknown."""
    return mem_total is None or mem_total < LOWMEM_THRESHOLD_MIB


# A Raspberry Pi gives its video chip a fixed part of the memory (gpu_mem).
# With 512 MB, MemTotal was 457 MiB at gpu_mem=32, 425 at 64 and 362 at 128,
# the default of OctoPi 1.1.0. At 128 one check of a Zero 2 W took 10 to 13 s
# in place of 2.5 s, and the SD card was in use as swap.
VIDEO_MEMORY_MIB = 400


def video_memory_too_large(board_model, mem_total):
    """Whether the video chip of this Raspberry Pi takes memory the AI needs.

    True only for a Raspberry Pi whose MemTotal is known and below
    VIDEO_MEMORY_MIB: every other board with so little memory has another
    reason for it, and no gpu_mem to change.
    """
    return bool(board_model and board_model.startswith("Raspberry Pi")
                and mem_total is not None and mem_total < VIDEO_MEMORY_MIB)


def winograd_board(board_model, cpuinfo_text, machine_tag):
    """Return (eligible, reason): is this a Winograd board?

    Pure function of its inputs. The decision rests on the CPU cores only;
    board_model just names the board in the reason. Every doubt answers
    False: a CPU list that cannot be parsed, a core that is not an Arm
    Cortex-A53 or Cortex-A72, or any core with the asimddp (SDOT) feature,
    where XNNPACK's own int8 kernels are already the faster path.
    """
    if machine_tag not in ARM_TAGS:
        return False, f"not an ARM Linux CPU runtime ({machine_tag})"
    if not cpuinfo_text:
        return False, "/proc/cpuinfo is unreadable"
    cores = parse_cpuinfo(cpuinfo_text)
    if not cores:
        return False, "/proc/cpuinfo lists no processors"
    counts = {}
    for core in cores:
        if (core["implementer"] != "0x41"
                or core["part"] not in WINOGRAD_PARTS):
            sdot = ("; it reports asimddp (SDOT)"
                    if "asimddp" in (core["features"] or ()) else "")
            return False, (
                f"CPU implementer {core['implementer']} part {core['part']} "
                f"is not an Arm Cortex-A53 or Cortex-A72{sdot}")
        if not core["features"]:
            # Missing or empty: SDOT cannot be ruled out, so unknown.
            return False, "/proc/cpuinfo has no CPU feature list"
        if "asimddp" in core["features"]:
            return False, "CPU reports asimddp (SDOT)"
        name = WINOGRAD_PARTS[core["part"]]
        counts[name] = counts.get(name, 0) + 1
    cpus = " + ".join(f"{n} x {name}" for name, n in sorted(counts.items()))
    return True, f"{board_model or 'unknown board'}, {cpus}, no SDOT"


def winograd_a53_only(cpuinfo_text):
    """True when every core in /proc/cpuinfo is an Arm Cortex-A53.

    Pure function. Only meaningful once winograd_board said eligible;
    anything else (no text, no cores, an A72 among them) answers False.
    """
    if not cpuinfo_text:
        return False
    cores = parse_cpuinfo(cpuinfo_text)
    return bool(cores) and all(
        core["implementer"] == "0x41" and core["part"] == CORTEX_A53
        for core in cores)


def sdot_board(board_model, cpuinfo_text, machine_tag):
    """Return (eligible, reason): does this board get the wino8 model?

    Pure function of its inputs, like winograd_board. Every doubt answers
    False: not AArch64, a CPU list that cannot be parsed, a core that is
    not an Arm part in SDOT_PARTS, or a core without asimddp.
    """
    if machine_tag not in SDOT_TAGS:
        return False, f"the wino8 model is AArch64 only ({machine_tag})"
    if not cpuinfo_text:
        return False, "/proc/cpuinfo is unreadable"
    cores = parse_cpuinfo(cpuinfo_text)
    if not cores:
        return False, "/proc/cpuinfo lists no processors"
    counts = {}
    for core in cores:
        if (core["implementer"] != "0x41"
                or core["part"] not in SDOT_PARTS):
            return False, (
                f"CPU implementer {core['implementer']} part {core['part']} "
                f"is not an Arm {', '.join(sorted(SDOT_PARTS.values()))}")
        if "asimddp" not in (core["features"] or ()):
            return False, "CPU does not report asimddp (SDOT)"
        name = SDOT_PARTS[core["part"]]
        counts[name] = counts.get(name, 0) + 1
    cpus = " + ".join(f"{n} x {name}" for name, n in sorted(counts.items()))
    return True, f"{board_model or 'unknown board'}, {cpus}, SDOT"


def classify(board_model, cpuinfo_text, machine_tag, mem_total):
    """Return (class, reason) for one board. Pure function of its inputs.

    Memory decides first: a Winograd board below LOWMEM_THRESHOLD_MIB, or
    whose MemTotal is unknown, is lowmem. With enough memory the core type
    decides: all Cortex-A53 is a53, any other Winograd board a72. Of the
    other boards, an sdot_board is sdot (memory is no input there); the
    rest, and anything that is not an ARM CPU runtime, is standard.
    """
    eligible, reason = winograd_board(board_model, cpuinfo_text, machine_tag)
    if not eligible:
        sdot, sdot_reason = sdot_board(board_model, cpuinfo_text,
                                       machine_tag)
        if sdot:
            return SDOT, sdot_reason
        return STANDARD, reason
    if mem_total is None:
        memory = "MemTotal unknown"
    else:
        relation = ">=" if mem_total >= LOWMEM_THRESHOLD_MIB else "<"
        memory = (f"MemTotal {int(mem_total)} MiB {relation} "
                  f"{LOWMEM_THRESHOLD_MIB} MiB")
    if is_low_memory(mem_total):
        return LOWMEM, f"{reason}; {memory}"
    if winograd_a53_only(cpuinfo_text):
        return A53, f"{reason}; {memory}, all cores Cortex-A53"
    return A72, f"{reason}; {memory}"


def detect(machine_tag):
    """Return (class, reason) for this machine. Any surprise is standard."""
    try:
        return classify(read_board_model(), read_cpuinfo(), machine_tag,
                        mem_total_mib())
    except Exception as exc:  # noqa: BLE001 -- install must not fail here
        return STANDARD, f"board check failed: {exc!r}"

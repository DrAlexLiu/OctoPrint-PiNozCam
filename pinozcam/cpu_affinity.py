"""Backend-independent CPU topology and inference-affinity selection."""
import os
from collections import namedtuple

from .settings_schema import CPU_SHARE_TIERS

DEFAULT_SYSFS_ROOT = "/sys/devices/system/cpu"

# Minimum relative tier gap treated as a heterogeneous-core boundary.
_MIN_GAP_RATIO = 0.15

CpuTopology = namedtuple(
    "CpuTopology",
    ["allowed", "performance_pool", "is_heterogeneous", "method"])

CpuSelection = namedtuple("CpuSelection", ["cpus", "description"])


def _read_int_file(path):
    """Read one integer sysfs attribute, returning None if unavailable."""
    try:
        with open(path, encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


DEFAULT_HWMON_ROOT = "/sys/class/hwmon"

PowerState = namedtuple("PowerState", ["undervoltage"])


def _read_undervoltage(hwmon_root=DEFAULT_HWMON_ROOT):
    """Return True/False for present under-voltage, or None if unreadable.

    The Raspberry Pi firmware exposes this through a hwmon device named
    ``rpi_volt``. Its index is not stable -- it follows driver probe order,
    and on a Jetson Orin index 1 is an NVMe drive -- so the device is located
    by name. Absence means "cannot tell", never "healthy".

    ``in0_lcrit_alarm`` reflects the voltage *now*. It is deliberately not
    mixed with vcgencmd's latched history bits, which stay set for the rest
    of the boot after a single dip, so a board that sagged once would
    otherwise be reported as under-voltage forever. Reading it also needs no
    privileges, where /dev/vcio is root-only on some images and
    video-group on others.

    There is deliberately no companion "clock is capped" reading. On a
    Raspberry Pi the firmware throttles below Linux: measured on a sagging
    Pi 3B+, ``scaling_cur_freq`` reported a steady 1400000 in the same
    instant the firmware reported 600 MHz. cpufreq cannot see this, so a
    check built on it would confidently report full speed while the board
    ran at 43% of it.
    """
    try:
        entries = sorted(os.listdir(hwmon_root))
    except OSError:
        return None
    for entry in entries:
        device = os.path.join(hwmon_root, entry)
        try:
            with open(os.path.join(device, "name"),
                      encoding="utf-8") as handle:
                if handle.read().strip() != "rpi_volt":
                    continue
        except (OSError, ValueError):
            continue
        value = _read_int_file(os.path.join(device, "in0_lcrit_alarm"))
        if value is None:
            return None
        return value != 0
    return None


def read_power_state(hwmon_root=DEFAULT_HWMON_ROOT):
    """Return present board power state; the field is None if unmeasurable.

    None where the machine does not expose it, so a caller can distinguish
    "measured healthy" from "not measurable" and say nothing rather than
    claim the power supply is fine.
    """
    return PowerState(undervoltage=_read_undervoltage(hwmon_root))


def process_cpus():
    """Return the CPUs this process may use, as the platform granted them.

    Asked for the process (its main thread), not the calling thread: this
    plugin narrows only its own sampler threads, never the main thread, so
    the answer is the taskset/cgroup/systemd grant and not a mask the
    plugin set itself. Linux leaves offline CPUs out of it. One system
    call: cheap enough to look for a change.
    """
    try:
        return frozenset(os.sched_getaffinity(os.getpid()))
    except (AttributeError, OSError):
        # Fall back to every CPU visible to Python.
        try:
            return frozenset(range(os.cpu_count() or 1))
        except Exception:                           # noqa: BLE001
            return frozenset((0,))


# Upper bound for one CPU id in a sysfs cpu list; a malformed range must
# not allocate a set of millions of ids.
_MAX_CPU_ID = 8192


def _parse_cpu_list(text):
    """Parse a sysfs cpu list ("0-3,8") into a frozenset; None if malformed."""
    text = text.strip()
    if not text:
        return frozenset()
    cpus = set()
    for part in text.split(","):
        low, dash, high = part.partition("-")
        try:
            low = int(low)
            high = int(high) if dash else low
        except ValueError:
            return None
        if low < 0 or high < low or high >= _MAX_CPU_ID:
            return None
        cpus.update(range(low, high + 1))
    return frozenset(cpus)


def _read_cpu_list_file(path):
    """Read one sysfs cpu-list attribute, returning None if unavailable."""
    try:
        with open(path, encoding="utf-8") as handle:
            return _parse_cpu_list(handle.read())
    except (OSError, ValueError):
        return None


# CpuTopology.method where a process cannot choose its CPUs (macOS).
NOT_PINNABLE = "not-pinnable"


def read_cpu_topology(sysfs_root=DEFAULT_SYSFS_ROOT, allowed_cpus=None):
    """Read per-CPU capacity, maximum frequency and SMT siblings without
    raising.

    Every present CPU is read, not only the allowed ones: the core tiers
    of the real hardware are judged first and only then intersected with
    the allowed set, so an allowed set holding only LITTLE cores is not
    mistaken for a homogeneous board. ``siblings`` is the CPU's
    ``topology/thread_siblings_list`` (itself included), or None.
    ``performance`` is what the kernel itself calls the performance CPUs of
    a hybrid Intel (``/sys/devices/cpu_core/cpus``), None anywhere else.
    ``pinnable`` is False where a process cannot choose its CPUs (macOS).
    """
    allowed = (frozenset(allowed_cpus) if allowed_cpus is not None
               else process_cpus())
    present = _read_cpu_list_file(os.path.join(sysfs_root, "present"))
    cpus = {}
    for cpu_id in sorted(allowed | (present or frozenset())):
        base = os.path.join(sysfs_root, f"cpu{cpu_id}")
        siblings = _read_cpu_list_file(
            os.path.join(base, "topology", "thread_siblings_list"))
        if siblings is None:
            siblings = _read_cpu_list_file(
                os.path.join(base, "topology", "core_cpus_list"))
        cpus[cpu_id] = {
            "capacity": _read_int_file(os.path.join(base, "cpu_capacity")),
            "max_freq": _read_int_file(
                os.path.join(base, "cpufreq", "cpuinfo_max_freq")),
            "siblings": siblings or None,
        }
    # /sys/devices/system/cpu -> /sys/devices/cpu_core
    devices = os.path.dirname(os.path.dirname(os.path.abspath(sysfs_root)))
    return {"allowed": allowed, "cpus": cpus,
            "performance": _read_cpu_list_file(
                os.path.join(devices, "cpu_core", "cpus")) or None,
            "pinnable": (allowed_cpus is not None
                         or hasattr(os, "sched_setaffinity"))}


def _metric_values(per_cpu, allowed, metric):
    """{cpu_id: value} for every allowed CPU that has a real reading."""
    values = {}
    for cpu_id in allowed:
        value = (per_cpu.get(cpu_id) or {}).get(metric)
        if value is not None:
            values[cpu_id] = value
    return values


def _reliable_split(per_cpu, allowed, metric):
    """Try to split `allowed` into a performance-core pool using one
    metric ("capacity" or "max_freq").

    Sorts the DISTINCT values seen, finds the single largest gap
    between consecutive values, and -- if that gap is big enough
    relative to its lower neighbour (see _MIN_GAP_RATIO) -- returns
    every CPU at or above the gap. This is a max-gap split, not an
    "equals the maximum" split: on
    [414,414,414,414,1002,1002,1024,1024] the gap is 414->1002 and the
    pool is every CPU >= 1002, i.e. {4,5,6,7}, not just the two CPUs
    that happen to read exactly 1024.

    Returns a list of cpu ids (unsorted), or None if this metric has no
    reading at all for `allowed`, or no gap worth trusting -- flat
    values, a single distinct reading, or a gap that looks like DVFS/
    measurement noise rather than a real cluster boundary.
    """
    values = _metric_values(per_cpu, allowed, metric)
    distinct = sorted(set(values.values()))
    if len(distinct) < 2:
        return None                # nothing to compare: flat, or empty
    best_gap, lower, upper = max(
        ((distinct[i + 1] - distinct[i], distinct[i], distinct[i + 1])
         for i in range(len(distinct) - 1)),
        key=lambda gap_lower_upper: gap_lower_upper[0])
    if lower <= 0 or (best_gap / float(lower)) < _MIN_GAP_RATIO:
        return None                # too small to trust as a real split
    return [cpu_id for cpu_id, value in values.items() if value >= upper]


def _pool_sort_key(per_cpu):
    """Sort key for performance-pool order: capacity desc, then
    max_freq desc, then CPU number asc.

    Only affects which cores select_ai_cpus prefers first WITHIN a
    tier, never how many cores end up in the pool. A missing reading
    sorts as if it were the lowest possible value, so a CPU with a real
    reading always outranks one without -- relevant when a CPU reached
    the pool through one metric (e.g. max_freq, during fallback) but
    has no reading at all for the other.
    """
    def key(cpu_id):
        """Return one CPU's descending-capacity/frequency sort tuple."""
        info = per_cpu.get(cpu_id) or {}
        capacity = info.get("capacity")
        max_freq = info.get("max_freq")
        return (-(capacity if capacity is not None else -1),
                -(max_freq if max_freq is not None else -1),
                cpu_id)
    return key


def _one_per_physical_core(ordered, per_cpu):
    """Keep the first CPU of every physical core, in the given order.

    SMT siblings share one core's execution units, so inference and
    scoring must never get the two logical CPUs of the same core; each
    core is represented by its highest-priority logical CPU. CPUs
    without a sibling reading count as their own core (ARM, or an
    unreadable topology directory).
    """
    covered = set()
    chosen = []
    for cpu_id in ordered:
        if cpu_id in covered:
            continue
        chosen.append(cpu_id)
        covered.add(cpu_id)
        covered.update((per_cpu.get(cpu_id) or {}).get("siblings") or ())
    return tuple(chosen)


def detect_cpu_topology(raw_topology):
    """Pure function: raw sysfs readings -> a CpuTopology. No IO.

    Detection order: the kernel's own list of performance CPUs (hybrid
    Intel), whose three tiers and small frequency gaps the numbers below
    cannot tell apart. Then try cpu_capacity; if it gives no
    trustworthy gap (missing entirely, missing for most CPUs, or
    present but flat), fall back to cpuinfo_max_freq; if that also
    gives no trustworthy gap, call the board homogeneous. Never
    guesses a split that the numbers do not support.

    The tiers are judged on every CPU the readings cover (all present
    CPUs, see read_cpu_topology) and only then intersected with
    `allowed`: an allowed set of LITTLE cores alone yields a
    heterogeneous topology with an EMPTY pool, never a pool of LITTLE
    cores.

    A CPU whose value is unreadable for whichever metric found the
    split is left out of performance_pool -- it is not CONFIRMED to be
    a performance core, so it is not included on a guess. It still
    appears in `allowed`.

    performance_pool holds one representative logical CPU per physical
    core (SMT siblings collapsed), in priority order. It is empty where
    nothing can be pinned: a plan for cores nobody is held to would be
    shown as if it were in force, and the daemon would refuse to score.
    """
    allowed = frozenset(raw_topology.get("allowed") or ())
    if not raw_topology.get("pinnable", True):
        return CpuTopology(allowed=allowed, performance_pool=(),
                           is_heterogeneous=False, method=NOT_PINNABLE)
    per_cpu = raw_topology.get("cpus") or {}
    hardware = allowed | frozenset(per_cpu)
    named = raw_topology.get("performance")
    for metric in ("core type", "capacity", "max_freq"):
        tier = (named if metric == "core type"
                else _reliable_split(per_cpu, hardware, metric))
        if tier is not None:
            ordered = sorted((cpu_id for cpu_id in tier if cpu_id in allowed),
                             key=_pool_sort_key(per_cpu))
            return CpuTopology(
                allowed=allowed,
                performance_pool=_one_per_physical_core(ordered, per_cpu),
                is_heterogeneous=True, method=metric)
    return CpuTopology(
        allowed=allowed,
        performance_pool=_one_per_physical_core(sorted(allowed), per_cpu),
        is_heterogeneous=False, method="homogeneous")


# The only CPU shares (cpuSpeedControl) the runtime plans with: the very
# choices the settings accept.
CPU_SHARES = CPU_SHARE_TIERS

CpuPlan = namedtuple("CpuPlan", ["ai", "score", "mode"])


def plan_cpu_sets(topology, share):
    """Pure: (CpuTopology, 0.25 | 0.5 | 0.75) -> CpuPlan. No IO.

    The one place the AI and sharpness-scoring CPU sets are decided (the
    rule is part of src/PROTOCOL.md). N is the number of performance
    physical cores in the allowed set (topology.performance_pool,
    priority-ordered representatives):

    * N == 0: ``unavailable`` -- no confirmed performance core (for
      example an allowed set of LITTLE cores only) or no way to pin
      (macOS); nothing is pinned.
    * N == 1: ``shared-single-core`` -- AI and scoring share that core.
    * N >= 2: ``separate`` -- AI gets the first k cores with
      k = min(N - 1, max(1, round(N * share))), Python's
      round-half-to-even (6 cores at 75%: round(4.5) == 4), and scoring
      gets the LAST core. The scoring core does not depend on the share,
      so changing the setting never moves the scoring thread.

    `share` must be exactly one of CPU_SHARES; anything else (booleans and
    the 1.0 of older versions too) is a ValueError -- the callers pass
    stored values through settings_schema.normalize_cpu_share() first. The
    native daemon applies these sets and never recomputes the split.
    """
    if isinstance(share, bool) or share not in CPU_SHARES:
        raise ValueError(
            "CPU share must be one of 0.25, 0.5 or 0.75, not %r" % (share,))
    pool = tuple(topology.performance_pool)
    if not pool:
        return CpuPlan(ai=(), score=(), mode="unavailable")
    if len(pool) == 1:
        return CpuPlan(ai=pool, score=pool, mode="shared-single-core")
    wanted = min(len(pool) - 1, max(1, int(round(len(pool) * share))))
    return CpuPlan(ai=pool[:wanted], score=(pool[-1],), mode="separate")


def _cpu_text(cpus):
    """Ascending comma list of CPU ids."""
    return ",".join(str(cpu_id) for cpu_id in sorted(cpus))


def describe_cpu_plan(topology, plan, share):
    """One log/status line for a CpuPlan."""
    pool_size = len(topology.performance_pool)
    unit = "performance core" if topology.is_heterogeneous else "core"
    if plan.mode == "unavailable":
        if topology.method == NOT_PINNABLE:
            return "AI affinity: none (this system does not pin threads)"
        if topology.is_heterogeneous and topology.allowed:
            return ("AI affinity: none (no performance core among the "
                    "allowed CPUs %s)" % _cpu_text(topology.allowed))
        return "AI affinity: none (no CPUs)"
    if plan.mode == "shared-single-core":
        return ("AI affinity: %s (the only %s; the sharpness filter shares it)"
                % (_cpu_text(plan.ai), unit))
    return ("AI affinity: %s (%d%% of %d %ss); sharpness filter: %s"
            % (_cpu_text(plan.ai), int(round(share * 100)), pool_size, unit,
               _cpu_text(plan.score)))


def select_ai_cpus(cpu_speed_control, topology):
    """Pure function: (cpuSpeedControl, CpuTopology) -> CpuSelection.

    Compatibility wrapper over plan_cpu_sets: the AI set of the plan for
    one of CPU_SHARES. On every board with two or more performance cores
    the last one is left for sharpness scoring; on a heterogeneous board
    the LITTLE cores are outside the pool anyway. An unavailable plan
    selects no CPU (inference is not pinned).
    """
    plan = plan_cpu_sets(topology, cpu_speed_control)
    return CpuSelection(
        cpus=frozenset(plan.ai),
        description=describe_cpu_plan(topology, plan, cpu_speed_control))


SamplerPlacement = namedtuple("SamplerPlacement", ["cpus", "renice"])


def select_sampler_cpus(topology, ai_cpus):
    """Pure function: where the frame sampler thread runs. No IO.

    The plan's scoring core: the last core of the performance pool, which
    plan_cpu_sets never gives to AI when the pool has two or more cores,
    so scoring every camera frame never takes time from inference and the
    remaining cores stay with the system. On a single-core pool the
    sampler shares that core and `renice` asks for the daemon's niceness
    so it yields to inference. For an AI set that did not come from the
    plan (it holds the last core), the lowest-priority free core is used,
    or the pool at the daemon's niceness when none is free. LITTLE cores
    are never chosen: the pool holds none.

    Returns None when there is nothing to decide: no topology, AI not
    pinned (no ai_cpus), or an empty pool.
    """
    if topology is None or not ai_cpus:
        return None
    pool = tuple(topology.performance_pool)
    if not pool:
        return None
    if len(pool) == 1:
        return SamplerPlacement(cpus=frozenset(pool), renice=True)
    ai_cpus = frozenset(ai_cpus)
    free = [cpu_id for cpu_id in pool if cpu_id not in ai_cpus]
    if free:
        return SamplerPlacement(cpus=frozenset((free[-1],)), renice=False)
    return SamplerPlacement(cpus=frozenset(pool), renice=True)

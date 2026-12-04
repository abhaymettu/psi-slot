"""Pressure signals and the admission verdict.

Linux: CPU brakes iff PSI `some avg10 > psi_max` AND busy over the data CPUs >= busy_min.
Memory brakes iff memory PSI `full avg10 > mem_full_max` or MemAvailable/MemTotal < mem_floor.
macOS: brakes iff the kernel memory pressure level is critical (4) or free memory % < mac_free_min.
Missing or unparsable signals fail open: the verdict admits and names what was unavailable.
"""

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field

DEFAULTS = {"psi_max": 40.0, "busy_min": 0.90, "mem_full_max": 10.0, "mem_floor": 0.05, "mac_free_min": 10.0}
ENV = {
    "psi_max": "PSI_SLOT_PSI_MAX",
    "busy_min": "PSI_SLOT_BUSY_MIN",
    "mem_full_max": "PSI_SLOT_MEM_FULL_MAX",
    "mem_floor": "PSI_SLOT_MEM_FLOOR",
    "mac_free_min": "PSI_SLOT_MAC_FREE_MIN",
}
MAC_CRITICAL = 4


def thresholds(env=None):
    env = os.environ if env is None else env
    out = {}
    for key, default in DEFAULTS.items():
        try:
            out[key] = float(env.get(ENV[key]) or default)
        except ValueError:
            out[key] = default
    return out


def proc_root():
    return os.environ.get("PSI_SLOT_PROC") or "/proc"


# ---------- Linux readers ----------

def parse_psi(text):
    """'some avg10=1.00 avg60=... total=N' lines -> {'some': {'avg10': 1.0, ...}, 'full': {...}}."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        fields = {}
        for kv in parts[1:]:
            key, sep, val = kv.partition("=")
            if not sep:
                raise ValueError(f"bad PSI field: {kv!r}")
            fields[key] = float(val)
        out[parts[0]] = fields
    if "some" not in out or "avg10" not in out["some"]:
        raise ValueError("PSI text has no 'some avg10'")
    return out


def read_psi(resource, root=None):
    try:
        with open(os.path.join(root or proc_root(), "pressure", resource)) as f:
            return parse_psi(f.read())
    except (OSError, ValueError):
        return None


def parse_stat_cpus(text):
    """Per-CPU lines of /proc/stat -> {cpu: (total_jiffies, idle_plus_iowait_jiffies)}."""
    out = {}
    for line in text.splitlines():
        if line.startswith("cpu") and line[3:4].isdigit():
            name, *vals = line.split()
            v = [int(x) for x in vals]
            if len(v) < 4:
                raise ValueError(f"short /proc/stat line: {line!r}")
            # user nice system idle iowait irq softirq steal; guest time is already inside user and nice.
            out[int(name[3:])] = (sum(v[:8]), v[3] + (v[4] if len(v) > 4 else 0))
    if not out:
        raise ValueError("no per-CPU lines in /proc/stat")
    return out


def read_stat(root=None):
    try:
        with open(os.path.join(root or proc_root(), "stat")) as f:
            return parse_stat_cpus(f.read())
    except (OSError, ValueError):
        return None


def busy_between(a, b, cpus):
    """Busy fraction over `cpus` between two snapshots; None when no time elapsed on them."""
    total = idle = 0
    for c in cpus:
        if c in a and c in b:
            total += b[c][0] - a[c][0]
            idle += b[c][1] - a[c][1]
    if total <= 0:
        return None
    return min(1.0, max(0.0, 1.0 - idle / total))


def idle_cores_between(a, b, cpus):
    """Idle cores (summed idle fraction) over `cpus` between two snapshots."""
    out = 0.0
    for c in cpus:
        if c in a and c in b:
            total = b[c][0] - a[c][0]
            if total > 0:
                out += (b[c][1] - a[c][1]) / total
    return out


def sample_busy(cpus, window, root=None):
    a = read_stat(root)
    if a is None:
        return None
    time.sleep(window)
    b = read_stat(root)
    return None if b is None else busy_between(a, b, cpus)


def parse_meminfo(text):
    out = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0])
    return out


def read_meminfo(root=None):
    try:
        with open(os.path.join(root or proc_root(), "meminfo")) as f:
            info = parse_meminfo(f.read())
        return info if "MemTotal" in info and "MemAvailable" in info else None
    except OSError:
        return None


# ---------- Decisions (pure) ----------

def cpu_brake(psi10, busy, t):
    """Joint CPU rule. Returns a brake reason or ''."""
    if psi10 is None or busy is None:
        return ""
    if psi10 > t["psi_max"] and busy >= t["busy_min"]:
        return (f"cpu saturated: psi some avg10 {psi10:.1f} > {t['psi_max']:g} "
                f"and data busy {busy * 100:.0f}% >= {t['busy_min'] * 100:.0f}%")
    return ""


def mem_brake(mem_full10, avail_frac, t):
    reasons = []
    if mem_full10 is not None and mem_full10 > t["mem_full_max"]:
        reasons.append(f"memory stalled: psi full avg10 {mem_full10:.1f} > {t['mem_full_max']:g}")
    if avail_frac is not None and avail_frac < t["mem_floor"]:
        reasons.append(f"memory low: available {avail_frac * 100:.1f}% < {t['mem_floor'] * 100:g}%")
    return "; ".join(reasons)


def mac_brake(level, free_pct, t):
    reasons = []
    if level is not None and level >= MAC_CRITICAL:
        reasons.append(f"memory pressure critical (level {level})")
    if free_pct is not None and free_pct < t["mac_free_min"]:
        reasons.append(f"memory free {free_pct:g}% < {t['mac_free_min']:g}%")
    return "; ".join(reasons)


@dataclass
class Verdict:
    admit: bool
    reason: str
    signals: dict = field(default_factory=dict)

    def as_dict(self):
        return {"verdict": "admit" if self.admit else "brake", "reason": self.reason, "signals": self.signals}


def _finish(brakes, missing, signals):
    brakes = [b for b in brakes if b]
    if brakes:
        return Verdict(False, "; ".join(brakes), signals)
    reason = "headroom clear"
    if missing:
        reason += "; unavailable: " + ", ".join(missing) + " (fail open)"
    return Verdict(True, reason, signals)


def assess_linux(data_cpus, t, window=1.0, always_busy=False, root=None):
    signals, missing = {}, []
    cpu = read_psi("cpu", root)
    psi10 = cpu["some"]["avg10"] if cpu else None
    signals["cpu_psi_some_avg10"] = psi10
    if psi10 is None:
        missing.append("cpu psi")
    busy = None
    if psi10 is not None and (always_busy or psi10 > t["psi_max"]):
        busy = sample_busy(data_cpus, window, root)
        if busy is None:
            missing.append("cpu busy")
    elif always_busy:
        busy = sample_busy(data_cpus, window, root)
    signals["data_busy"] = None if busy is None else round(busy, 4)

    mem = read_psi("memory", root)
    full10 = mem["full"]["avg10"] if mem and "full" in mem and "avg10" in mem["full"] else None
    signals["mem_psi_full_avg10"] = full10
    if full10 is None:
        missing.append("memory psi")
    info = read_meminfo(root)
    avail = info["MemAvailable"] / info["MemTotal"] if info and info["MemTotal"] > 0 else None
    signals["mem_available_frac"] = None if avail is None else round(avail, 4)
    if avail is None:
        missing.append("meminfo")
    return _finish([cpu_brake(psi10, busy, t), mem_brake(full10, avail, t)], missing, signals)


# ---------- macOS readers ----------

def parse_memory_pressure(text):
    """`memory_pressure -Q` -> free percentage, or None."""
    m = re.search(r"memory free percentage:\s*([0-9]+(?:\.[0-9]+)?)%", text)
    return float(m.group(1)) if m else None


_UNITS = {"K": 1 / 1024, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024}


def parse_swapusage(text):
    """`sysctl vm.swapusage` -> {'total_mb': .., 'used_mb': .., 'free_mb': ..}, or None."""
    out = {}
    for key in ("total", "used", "free"):
        m = re.search(rf"{key} = ([0-9]+(?:\.[0-9]+)?)([KMGT])", text)
        if not m:
            return None
        out[f"{key}_mb"] = round(float(m.group(1)) * _UNITS[m.group(2)], 2)
    return out


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def assess_mac(t):
    signals, missing = {}, []
    raw = _run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip()
    level = int(raw) if raw.isdigit() else None
    free = parse_memory_pressure(_run(["memory_pressure", "-Q"]))
    swap = parse_swapusage(_run(["sysctl", "vm.swapusage"]))
    signals.update({"mac_pressure_level": level, "mem_free_pct": free, "swap": swap})
    if level is None:
        missing.append("pressure level")
    if free is None:
        missing.append("memory_pressure")
    return _finish([mac_brake(level, free, t)], missing, signals)


def assess(data_cpus, t=None, window=1.0, always_busy=False):
    t = t or thresholds()
    if sys.platform.startswith("linux"):
        return assess_linux(data_cpus, t, window, always_busy)
    if sys.platform == "darwin":
        return assess_mac(t)
    return _finish([], [f"no pressure source on {sys.platform}"], {})

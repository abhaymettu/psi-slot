"""Control-plane / data-plane CPU partition."""

import os
from dataclasses import dataclass, field


def parse_cpu_list(text):
    """'0-1,4' -> {0, 1, 4}. 'none' or '' -> empty set. Raises ValueError on anything else."""
    text = (text or "").strip()
    if text.lower() in ("", "none"):
        return set()
    cpus = set()
    for part in text.split(","):
        part = part.strip()
        lo, sep, hi = part.partition("-")
        if not lo.isdigit() or (sep and not hi.isdigit()):
            raise ValueError(f"bad CPU list: {text!r}")
        lo_i, hi_i = int(lo), int(hi) if sep else int(lo)
        if hi_i < lo_i:
            raise ValueError(f"bad CPU range: {part!r}")
        cpus.update(range(lo_i, hi_i + 1))
    return cpus


def format_cpu_list(cpus):
    """{0, 1, 2, 5} -> '0-2,5'."""
    out, run = [], []
    for c in sorted(cpus):
        if run and c == run[-1] + 1:
            run.append(c)
            continue
        if run:
            out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
        run = [c]
    if run:
        out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
    return ",".join(out) or "none"


def fence_supported():
    return hasattr(os, "sched_setaffinity")


def universe():
    """CPUs this process may run on; an outer fence or container limit is respected."""
    if hasattr(os, "sched_getaffinity"):
        return set(os.sched_getaffinity(0))
    return set(range(os.cpu_count() or 1))


def default_reserve(univ):
    cpus = sorted(univ)
    return set(cpus[: 2 if len(cpus) >= 6 else 1])


@dataclass
class Partition:
    universe: set
    reserve: set
    data: set
    fenced: bool
    note: str = ""
    extra: dict = field(default_factory=dict)

    def as_dict(self):
        return {
            "universe": format_cpu_list(self.universe),
            "reserve": format_cpu_list(self.reserve),
            "data": format_cpu_list(self.data),
            "data_count": len(self.data),
            "fenced": self.fenced,
            "note": self.note,
        }


def make_partition(reserve_spec=None, univ=None):
    """Split the universe into reserved (control plane) and data CPUs.

    reserve_spec None means the default; otherwise a CPU list, or 'none'.
    """
    univ = set(univ) if univ is not None else universe()
    if reserve_spec is None:
        reserve_spec = os.environ.get("PSI_SLOT_RESERVE") or None
    reserve = default_reserve(univ) if reserve_spec is None else parse_cpu_list(reserve_spec) & univ
    data = univ - reserve
    note = ""
    if not data:
        reserve, data = set(), set(univ)
        note = "fence off: no CPUs left for the data plane"
    elif not reserve:
        note = "fence off: nothing reserved"
    fenced = bool(reserve) and fence_supported()
    if reserve and not fence_supported():
        note = "fence unavailable on this platform (no sched_setaffinity); partition sizes thread pools only"
    return Partition(univ, reserve, data, fenced, note)


def default_slots(data):
    return max(1, len(data) // 3)


def cores_per_slot(data, slots):
    return max(1, len(data) // max(1, slots))

"""Benchmark: control-plane latency and admission false brakes under a CPU swarm.

Arms (same probe in each): baseline (no load), unfenced, quota (CFS CPUQuota sized to the data CPUs), fenced
(affinity to the data CPUs). Every number is computed from the arm's own window. See DESIGN.md, section Bench.
"""

import json
import math
import os
import platform
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

from . import __version__
from .partition import format_cpu_list, make_partition
from .pressure import busy_between, idle_cores_between, read_psi, read_stat, thresholds
from .slots import read_meta, slot_path, try_lock

LINUX = sys.platform.startswith("linux")
FALSE_BRAKE_IDLE = 0.5  # a brake is false when the data CPUs hold at least this many idle cores
ARMS = ("baseline", "unfenced", "quota", "quota-tight", "fenced")
QUOTA_ARMS = ("quota", "quota-tight")

SWARM = r"""
import os, sys, time
h, d = int(sys.argv[1]), float(sys.argv[2])
r, w = os.pipe()
pids = []
for _ in range(h):
    pid = os.fork()
    if pid == 0:
        os.close(r)
        end, n = time.monotonic() + d, 0
        while time.monotonic() < end:
            n += 1
        os.write(w, f"{n}\n".encode())
        os._exit(0)
    pids.append(pid)
os.close(w)
for pid in pids:
    os.waitpid(pid, 0)
data = b""
while True:
    chunk = os.read(r, 65536)
    if not chunk:
        break
    data += chunk
print(sum(int(x) for x in data.split()))
"""

PROBE = r"""
import json, os, sys, time
s, true = float(sys.argv[1]), sys.argv[2]
wake, spawn = [], []
end = time.monotonic() + s
next_spawn = time.monotonic()
while True:
    now = time.monotonic()
    if now >= end:
        break
    if now >= next_spawn:
        t0 = time.perf_counter()
        pid = os.posix_spawn(true, [true], {})
        os.waitpid(pid, 0)
        spawn.append((time.perf_counter() - t0) * 1e3)
        next_spawn = now + 0.1
        continue
    t0 = time.perf_counter()
    time.sleep(0.001)
    wake.append((time.perf_counter() - t0) * 1e3 - 1.0)
print(json.dumps({"wake": wake, "spawn": spawn}))
"""


def pct(values, q):
    """Nearest-rank percentile."""
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(q / 100.0 * len(s)) - 1))
    return s[k]


def _own_parent_slice(text=None):
    """Parent slice of this process's cgroup v2 path, e.g. 'app.slice' for /user.slice/.../app.slice/x.scope."""
    try:
        if text is None:
            with open("/proc/self/cgroup") as f:
                text = f.read()
        path = text.strip().split("::", 1)[1]
    except (OSError, IndexError):
        return None
    parts = path.strip("/").split("/")
    return parts[-2] if len(parts) >= 2 and parts[-2].endswith(".slice") else None


def scope_prefix():
    """A transient-scope launcher for the swarm, as a sibling of this process's cgroup, or (None, reason)."""
    if not LINUX or not shutil.which("systemd-run"):
        return None, "no systemd-run"
    parent = _own_parent_slice()
    base = ["systemd-run", "--scope", "--quiet", "--collect"]
    user = base[:1] + ["--user"] + base[1:] + ([f"--slice={parent}"] if parent else [])
    system = (["sudo", "-n"] + base + [f"--uid={os.getuid()}", f"--gid={os.getgid()}"]
              + ([f"--slice={parent}"] if parent and "user@" not in open("/proc/self/cgroup").read() else []))
    for mode, prefix in (("user scope", user), ("system scope via sudo", system)):
        try:
            ok = subprocess.run(prefix + ["-p", "CPUQuota=100%", "true"], capture_output=True, timeout=15).returncode == 0
        except (OSError, subprocess.SubprocessError):
            ok = False
        if ok:
            return prefix, mode
    return None, "systemd-run --scope unavailable"


def _snap():
    psi = read_psi("cpu") if LINUX else None
    return time.monotonic(), (psi["some"].get("total") if psi else None), (read_stat() if LINUX else None)


def _true_path():
    return shutil.which("true") or "/bin/true"


def _throttle_reader(unit, system):
    """Reader of (nr_periods, nr_throttled) for a transient scope, or None."""
    cmd = ["systemctl"] + ([] if system else ["--user"]) + ["show", "-p", "ControlGroup", "--value", f"{unit}.scope"]
    try:
        cg = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    path = f"/sys/fs/cgroup{cg}/cpu.stat"
    if not cg or not os.path.exists(path):
        return None

    def read():
        try:
            with open(path) as f:
                st = dict(line.split() for line in f if line.strip())
            return int(st["nr_periods"]), int(st["nr_throttled"])
        except (OSError, KeyError, ValueError):
            return None
    return read


def arm_load(arm, part):
    """(workers, CPUQuota percent or None, fenced) for a loaded arm."""
    n, d = len(part.universe), len(part.data)
    return {"unfenced": (2 * n, None, False), "quota": (2 * n, d * 100, False),
            "quota-tight": (d, 100, False), "fenced": (2 * n, None, True)}[arm]


def swarm_command(arm, part, prefix, unit, dur):
    """(argv, CPUs to pin or None, workers, quota %) for a loaded arm. Workers keep the default nice (0) everywhere."""
    hogs, quota, fenced = arm_load(arm, part)
    cmd = [sys.executable, "-I", "-c", SWARM, str(hogs), str(dur)]
    if prefix:
        cmd = prefix + [f"--unit={unit}"] + (["-p", f"CPUQuota={quota}%"] if quota else []) + cmd
    return cmd, (set(part.data) if fenced else None), hogs, quota


def run_arm(arm, part, seconds, prefix, mode, t, tag=""):
    swarm = throttle = None
    hogs = 0
    dur = seconds + 1.5
    if arm != "baseline":
        unit = f"psi-slot-bench-{os.getpid()}-{tag}{arm}"
        cmd, pin, hogs, quota = swarm_command(arm, part, prefix, unit, dur)
        preexec = (lambda: os.sched_setaffinity(0, pin)) if pin else None
        swarm = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, preexec_fn=preexec)
        time.sleep(0.5)
        if prefix and quota:
            throttle = _throttle_reader(unit, system=mode.startswith("system"))
    a = _snap()
    ta = throttle() if throttle else None
    probe = subprocess.run([sys.executable, "-I", "-c", PROBE, str(seconds), _true_path()],
                           capture_output=True, text=True, timeout=seconds + 30)
    b = _snap()
    tb = throttle() if throttle else None
    samples = json.loads(probe.stdout)
    throughput = None
    if swarm:
        out, _ = swarm.communicate(timeout=dur + 30)
        throughput = round(int(out.strip()) / dur) if out.strip().isdigit() else None
    window = b[0] - a[0]
    row = {"arm": arm, "workers": hogs,
           "throttled_period_share": ((tb[1] - ta[1]) / max(1, tb[0] - ta[0])) if ta and tb else None,
           "wake_p50_ms": pct(samples["wake"], 50), "wake_p95_ms": pct(samples["wake"], 95),
           "wake_p99_ms": pct(samples["wake"], 99), "wake_max_ms": max(samples["wake"]) if samples["wake"] else None,
           "wake_n": len(samples["wake"]),
           "spawn_p50_ms": pct(samples["spawn"], 50), "spawn_p99_ms": pct(samples["spawn"], 99),
           "worker_iters_per_s": throughput,
           "psi_share_pct": None, "idle_cores": None, "data_idle_cores": None, "data_busy": None,
           "psi_only_brake": None, "joint_brake": None}
    if a[1] is not None and b[1] is not None:
        row["psi_share_pct"] = 100.0 * (b[1] - a[1]) / 1e6 / window
    if a[2] and b[2]:
        row["idle_cores"] = idle_cores_between(a[2], b[2], part.universe)
        row["data_idle_cores"] = idle_cores_between(a[2], b[2], part.data)
        row["data_busy"] = busy_between(a[2], b[2], part.data)
    if row["psi_share_pct"] is not None and row["data_busy"] is not None:
        row["psi_only_brake"] = row["psi_share_pct"] > t["psi_max"]
        row["joint_brake"] = row["psi_only_brake"] and row["data_busy"] >= t["busy_min"]
    for k, v in row.items():
        if isinstance(v, float):
            row[k] = round(v, 4)
    return row


def _cli_env():
    env = dict(os.environ)
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.pop("PSI_SLOT_HELD", None)
    env["PSI_SLOT_PSI_MAX"] = "101"  # these runs time slot mechanics; the CPU brake is measured by the arms
    return env


def _cli(*args):
    return [sys.executable, "-m", "psi_slot", *args]


def bench_nested():
    with tempfile.TemporaryDirectory() as d:
        env = {**_cli_env(), "PSI_SLOT_DIR": d}
        t0 = time.monotonic()
        try:
            rc = subprocess.run(_cli("run", "--slots", "1", "--", *_cli("run", "--slots", "1", "--", _true_path())),
                                env=env, timeout=10, capture_output=True).returncode
        except subprocess.TimeoutExpired:
            rc = None
        return {"seconds": round(time.monotonic() - t0, 3), "completed": rc == 0, "limit_s": 10}


def bench_stale_recovery():
    with tempfile.TemporaryDirectory() as d:
        env = {**_cli_env(), "PSI_SLOT_DIR": d}
        holder = subprocess.Popen(_cli("run", "--slots", "1", "--", "sleep", "30"), env=env)
        lock = slot_path(d, 0)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if os.path.exists(lock) and read_meta(lock).get("child_pid"):
                fd = try_lock(lock)
                if fd is None:
                    break
                os.close(fd)
            time.sleep(0.02)
        waiter = subprocess.Popen(_cli("run", "--slots", "1", "--", sys.executable, "-c",
                                       "import time; print(time.time())"),
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        waiter.stderr.readline()  # "psi-slot: waiting for a slot": the waiter is polling before the kill
        child = read_meta(lock).get("child_pid")
        t_kill = time.time()
        os.kill(holder.pid, signal.SIGKILL)
        if child:
            try:
                os.killpg(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
        holder.wait()
        out, _ = waiter.communicate(timeout=30)
        try:
            return {"seconds": round(float(out.strip()) - t_kill, 3), "recovered": True}
        except ValueError:
            return {"seconds": None, "recovered": False}


def summarize(rows, t):
    arms = {}
    for arm in ARMS:
        rs = [r for r in rows if r["arm"] == arm]
        if not rs:
            continue
        med = {}
        for k in rs[0]:
            vals = [r[k] for r in rs if isinstance(r[k], (int, float)) and not isinstance(r[k], bool)]
            if vals:
                med[k] = round(statistics.median(vals), 4)
        med["reps"] = len(rs)
        for rule in ("psi_only", "joint"):
            brakes = [r for r in rs if r[f"{rule}_brake"]]
            med[f"{rule}_brakes"] = len(brakes)
            med[f"{rule}_false_brakes"] = sum(1 for r in brakes if (r["data_idle_cores"] or 0) >= FALSE_BRAKE_IDLE)
        arms[arm] = med
    derived = {}
    base, unf = arms.get("baseline", {}), arms.get("unfenced", {})
    if "wake_p99_ms" in base and "wake_p99_ms" in unf:
        derived["vacuous_guard"] = (unf["wake_p99_ms"] >= 2 * base["wake_p99_ms"]
                                    and unf["wake_p99_ms"] >= base["wake_p99_ms"] + 1.0)
    fen = arms.get("fenced", {})
    if derived.get("vacuous_guard") and fen.get("wake_p99_ms"):
        derived["unfenced_over_fenced_p99"] = round(unf["wake_p99_ms"] / max(fen["wake_p99_ms"], 1e-3), 2)
    if fen.get("worker_iters_per_s") and unf.get("worker_iters_per_s"):
        derived["fenced_throughput_share"] = round(fen["worker_iters_per_s"] / unf["worker_iters_per_s"], 3)
    return arms, derived


def to_markdown(result):
    m = result["meta"]
    lines = [f"# psi-slot bench, {m['platform']} {m['kernel']}, {m['cpus']} CPUs",
             "",
             f"Control CPUs {m['reserve']}, data CPUs {m['data']}. {m['hogs']} busy-loop workers in the unfenced, quota "
             f"(CPUQuota {100 * len(m['data_cpus'])}%) and fenced arms; quota-tight runs {len(m['data_cpus'])} "
             f"workers at CPUQuota 100%. {m['seconds']} s windows, {m['reps']} reps, medians shown. Swarm placement: {m['placement']}. "
             f"Thresholds: PSI {m['thresholds']['psi_max']:g}%, data busy {m['thresholds']['busy_min']:g}.",
             "",
             "| Arm | wake p50 ms | wake p99 ms | wake max ms | spawn p99 ms | PSI some % | idle cores | data idle "
             "| data busy | throttled | worker iters/s | psi-only brakes (false) | joint brakes (false) |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for arm, a in result["arms"].items():
        def f(k, nd=2):
            v = a.get(k)
            return "n/a" if v is None else f"{v:.{nd}f}"
        thr = a.get("worker_iters_per_s")
        lines.append(f"| {arm} | {f('wake_p50_ms')} | {f('wake_p99_ms')} | {f('wake_max_ms')} | {f('spawn_p99_ms')} "
                     f"| {f('psi_share_pct', 1)} | {f('idle_cores')} | {f('data_idle_cores')} | {f('data_busy')} "
                     f"| {f('throttled_period_share')} "
                     f"| {'n/a' if thr is None else f'{thr:,.0f}'} "
                     f"| {a['psi_only_brakes']}/{a['reps']} ({a['psi_only_false_brakes']}) "
                     f"| {a['joint_brakes']}/{a['reps']} ({a['joint_false_brakes']}) |")
    for arm, why in result["skipped"].items():
        lines.append(f"| {arm} | skipped: {why} |" + " |" * 11)
    d = result["derived"]
    lines += ["", f"Vacuous guard (unfenced p99 >= 2x baseline and +1 ms): {d.get('vacuous_guard')}."]
    if "unfenced_over_fenced_p99" in d:
        lines.append(f"Unfenced p99 over fenced p99: {d['unfenced_over_fenced_p99']}x.")
    if "fenced_throughput_share" in d:
        lines.append(f"Fenced worker throughput as a share of unfenced: {d['fenced_throughput_share']}.")
    lines.append(f"Nested run, 1-slot pool: {result['nested']['seconds']} s, completed {result['nested']['completed']}.")
    lines.append(f"Stale slot recovery after SIGKILL: {result['stale_recovery']['seconds']} s.")
    lines.append("")
    lines.append(f"A false brake is a brake while the data CPUs hold at least {FALSE_BRAKE_IDLE} idle cores.")
    return "\n".join(lines) + "\n"


def run_bench(seconds=3.0, reps=3, reserve=None, quota=True):
    part = make_partition(reserve)
    t = thresholds()
    hogs = 2 * len(part.universe)
    prefix, placement = scope_prefix()
    arms, skipped = ["baseline", "unfenced"], {}
    for name in QUOTA_ARMS:
        if quota and prefix:
            arms.append(name)
        else:
            skipped[name] = "disabled" if not quota else placement
    if part.fenced:
        arms.append("fenced")
    else:
        skipped["fenced"] = part.note or "no fence"
    background = read_psi("cpu") if LINUX else None
    rows = []
    for rep in range(reps):
        for arm in arms:
            row = run_arm(arm, part, seconds, prefix or [], placement, t, tag=f"r{rep}-")
            row["rep"] = rep
            rows.append(row)
            time.sleep(1.0)
    arm_summary, derived = summarize(rows, t)
    meta = {"psi_slot": __version__, "platform": sys.platform, "kernel": platform.release(),
            "machine": platform.machine(), "python": platform.python_version(), "cpus": len(part.universe),
            "reserve": format_cpu_list(part.reserve), "data": format_cpu_list(part.data),
            "data_cpus": sorted(part.data), "hogs": hogs,
            "seconds": seconds, "reps": reps, "placement": placement if prefix else f"same cgroup ({placement})",
            "thresholds": t, "false_brake_idle_cores": FALSE_BRAKE_IDLE,
            "background_cpu_psi_avg10": background["some"]["avg10"] if background else None,
            "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    return {"meta": meta, "arms": arm_summary, "derived": derived, "skipped": skipped, "rows": rows,
            "nested": bench_nested(), "stale_recovery": bench_stale_recovery()}


def main(args):
    result = run_bench(args.seconds, args.reps, args.reserve_cpus, quota=not args.no_quota)
    md = to_markdown(result)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w") as f:
            json.dump(result, f, indent=2, sort_keys=True)
            f.write("\n")
        with open(os.path.splitext(args.out)[0] + ".md", "w") as f:
            f.write(md)
    print(md, end="")
    return 0

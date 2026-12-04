"""psi-slot: bounded, fenced, pressure-admitted runs for data-plane work."""

import argparse
import json
import os
import random
import sys
import time

from . import __version__
from .partition import cores_per_slot, default_slots, format_cpu_list, make_partition
from .pressure import assess, thresholds
from .run import child_env, make_preexec, supervise
from .slots import SetupError, acquire, ensure_dir, holders, state_dir

EXIT_SETUP = 75
EXIT_BRAKED = 2
NICE = 10


def _say(msg):
    print(f"psi-slot: {msg}", file=sys.stderr, flush=True)


def _env_float(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def _pool_size(args, part):
    if args.slots:
        return args.slots
    raw = os.environ.get("PSI_SLOT_SLOTS", "")
    return int(raw) if raw.isdigit() and int(raw) > 0 else default_slots(part.data)


def _partition(args):
    try:
        return make_partition(args.reserve_cpus)
    except ValueError as e:
        _say(str(e))
        sys.exit(EXIT_SETUP)


def brake_wait(part, t):
    """Backpressure: wait while the host is saturated; aging bound PSI_SLOT_BRAKE_MAX_S."""
    max_wait = _env_float("PSI_SLOT_BRAKE_MAX_S", 600.0)
    start, delay, said = time.monotonic(), 0.5, False
    while True:
        verdict = assess(part.data, t, window=1.0)
        if verdict.admit:
            return verdict
        waited = time.monotonic() - start
        if waited >= max_wait:
            _say(f"braked {waited:.0f}s, starting anyway: {verdict.reason}")
            return verdict
        if not said:
            _say(f"braked: {verdict.reason}")
            said = True
        time.sleep(min(delay * random.uniform(0.75, 1.25), max(0.0, max_wait - waited)))
        delay = min(10.0, delay * 2)


def cmd_run(args):
    cmd = args.cmd
    if not cmd:
        _say("run needs a command after --")
        return EXIT_SETUP
    grace = _env_float("PSI_SLOT_GRACE_S", 5.0)
    label = args.label or os.path.basename(cmd[0])

    if args.slots < 0:
        _say("--slots must be 1 or more")
        return EXIT_SETUP
    if os.environ.get("PSI_SLOT_HELD") == "1":
        # Nested: the outer run already holds a slot and set the fence; re-acquiring could deadlock.
        try:
            return supervise(cmd, dict(os.environ), make_preexec(None, 0), args.max_s, grace)
        except (OSError, ValueError) as e:
            _say(f"cannot start {cmd[0]}: {e}")
            return EXIT_SETUP

    part = _partition(args)
    slots = _pool_size(args, part)
    cores = cores_per_slot(part.data, slots)
    try:
        d = ensure_dir(state_dir())
        held = acquire(d, slots, model=args.model, on_wait=lambda: _say("waiting for a slot"))
    except SetupError as e:
        _say(f"cannot use the slot pool, not starting: {e}")
        return EXIT_SETUP
    try:
        meta = {"label": label, "pid": os.getpid(), "child_pid": None, "start": time.time(),
                "cores": cores, "slot": held.name, "data": format_cpu_list(part.data)}
        held.write_meta(meta)
        brake_wait(part, thresholds())

        def on_start(pid):
            meta["child_pid"] = pid
            held.write_meta(meta)

        preexec = make_preexec(part.data if part.fenced else None, NICE)
        env = child_env(os.environ, cores, label)
        try:
            return supervise(cmd, env, preexec, args.max_s, grace, pass_fds=(held.fd,), on_start=on_start)
        except (OSError, ValueError) as e:
            _say(f"cannot start {cmd[0]}: {e}")
            return EXIT_SETUP
        except Exception as e:  # SubprocessError from preexec, e.g. affinity refused
            _say(f"cannot fence or start {cmd[0]}: {e}")
            return EXIT_SETUP
    finally:
        held.release()


def _tree_usage(pgid):
    """Linux: (rss_mb, cpu_s) summed over the holder's process group."""
    if not sys.platform.startswith("linux") or not pgid:
        return None, None
    page, tick = os.sysconf("SC_PAGE_SIZE"), os.sysconf("SC_CLK_TCK")
    rss = cpu = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as f:
                rest = f.read().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        if int(rest[2]) == pgid:
            cpu += (int(rest[11]) + int(rest[12])) / tick
            rss += int(rest[21]) * page
    return round(rss / 2**20, 1), round(cpu, 1)


def snapshot(args):
    part = _partition(args)
    t = thresholds()
    slots = []
    for h in holders(state_dir()):
        if h.get("held"):
            h["age_s"] = round(time.time() - h["start"], 1) if h.get("start") else None
            h["rss_mb"], h["cpu_s"] = _tree_usage(h.get("child_pid"))
        slots.append(h)
    verdict = assess(part.data, t, window=args.window, always_busy=True)
    return {"version": __version__, "partition": part.as_dict(), "slots": slots,
            "thresholds": t, **verdict.as_dict()}


def cmd_status(args):
    snap = snapshot(args)
    if args.json:
        print(json.dumps(snap, indent=2, sort_keys=True))
        return 0
    p = snap["partition"]
    print(f"partition  control {p['reserve']}  data {p['data']}  fenced {'yes' if p['fenced'] else 'no'}"
          + (f"  ({p['note']})" if p["note"] else ""))
    held = [s for s in snap["slots"] if s.get("held")]
    print(f"slots      {len(held)} held of {len(snap['slots'])} files")
    for s in held:
        print(f"  {s['slot']:<8} pid {s.get('child_pid') or s.get('pid')}  {s.get('label', '?')}  "
              f"age {s.get('age_s')}s  rss {s.get('rss_mb')} MB  cpu {s.get('cpu_s')} s")
    sig = ", ".join(f"{k} {v}" for k, v in snap["signals"].items() if v is not None)
    print(f"pressure   {sig or 'none'}")
    print(f"verdict    {snap['verdict']}: {snap['reason']}")
    return 0


def cmd_check(args):
    part = _partition(args)
    verdict = assess(part.data, thresholds(), window=args.window)
    if args.json:
        print(json.dumps(verdict.as_dict(), sort_keys=True))
    else:
        print(f"{'admit' if verdict.admit else 'brake'}: {verdict.reason}")
    return 0 if verdict.admit else EXIT_BRAKED


def cmd_bench(args):
    from .bench import main as bench_main
    return bench_main(args)


def build_parser():
    p = argparse.ArgumentParser(prog="psi-slot", description=__doc__)
    p.add_argument("--version", action="version", version=f"psi-slot {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="run a command in a slot, fenced to the data CPUs")
    r.add_argument("--slots", type=int, default=0, help="pool size (default: data CPUs // 3, min 1)")
    r.add_argument("--reserve-cpus", default=None, help="control-plane CPUs, e.g. 0-1 (default: 1 or 2 lowest)")
    r.add_argument("--model", action="store_true", help="take the exclusive model lock instead of a slot")
    r.add_argument("--max-s", type=float, default=None, help="wall-clock limit; the whole tree is torn down")
    r.add_argument("--label", default=None)
    r.set_defaults(func=cmd_run)

    for name, func, helptext in (("status", cmd_status, "holders, partition, pressure, verdict"),
                                 ("check", cmd_check, "admission probe: exit 0 admit, 2 brake")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("--json", action="store_true")
        s.add_argument("--reserve-cpus", default=None)
        s.add_argument("--window", type=float, default=1.0 if name == "check" else 0.5,
                       help="busy sampling window in seconds")
        s.set_defaults(func=func)

    b = sub.add_parser("bench", help="control-plane latency and false-brake benchmark")
    b.add_argument("--out", default=None, help="JSON path (a .md table is written beside it)")
    b.add_argument("--seconds", type=float, default=3.0)
    b.add_argument("--reps", type=int, default=3)
    b.add_argument("--reserve-cpus", default=None)
    b.add_argument("--no-quota", action="store_true", help="skip the CPUQuota arm")
    b.set_defaults(func=cmd_bench)
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = []
    if "--" in argv:
        i = argv.index("--")
        argv, cmd = argv[:i], argv[i + 1:]
    args = build_parser().parse_args(argv)
    args.cmd = cmd
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

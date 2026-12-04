#!/usr/bin/env python3
"""Hand mutants (C18). Each one breaks one claimed property; the claim tests must fail on every one.

usage: python3 tests/mutate.py [--workers N] [--only ID]
Each mutant runs in its own copy of src/ and tests/. A mutant is killed when its tests fail or time out.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LINUX = sys.platform.startswith("linux")

# (id, file, original text, mutated text, test selector, linux_only)
MUTANTS = [
    ("M01 joint gate AND->OR", "pressure.py",
     'if psi10 > t["psi_max"] and busy >= t["busy_min"]:', 'if psi10 > t["psi_max"] or busy >= t["busy_min"]:',
     "tests/test_pressure.py -k 'joint_cpu_rule or busy_is_over or assess_brakes or low_psi'", False),
    ("M02 psi boundary > -> >=", "pressure.py",
     'if psi10 > t["psi_max"] and busy', 'if psi10 >= t["psi_max"] and busy', "tests/test_pressure.py -k 'joint_cpu_rule or busy_is_over or assess_brakes or low_psi'", False),
    ("M03 busy boundary >= -> >", "pressure.py",
     'and busy >= t["busy_min"]:', 'and busy > t["busy_min"]:', "tests/test_pressure.py -k 'joint_cpu_rule or busy_is_over or assess_brakes or low_psi'", False),
    ("M04 busy over all CPUs, not data CPUs", "pressure.py",
     "busy = sample_busy(data_cpus, window, root)\n        if busy is None:",
     "busy = sample_busy(set(range(1024)), window, root)\n        if busy is None:", "tests/test_pressure.py -k 'joint_cpu_rule or busy_is_over or assess_brakes or low_psi'",
     False),
    ("M05 memory PSI boundary", "pressure.py",
     'mem_full10 > t["mem_full_max"]', 'mem_full10 >= t["mem_full_max"]', "tests/test_pressure.py -k memory", False),
    ("M06 memory floor boundary", "pressure.py",
     'avail_frac < t["mem_floor"]', 'avail_frac <= t["mem_floor"]', "tests/test_pressure.py -k memory", False),
    ("M07 missing signal fails closed", "pressure.py",
     'if psi10 is None or busy is None:\n        return ""', 'if psi10 is None or busy is None:\n        return "unknown"',
     "tests/test_pressure.py -k fail_open", False),
    ("M08 reserve size threshold 6 -> 7", "partition.py",
     "2 if len(cpus) >= 6 else 1", "2 if len(cpus) > 6 else 1", "tests/test_partition.py", False),
    ("M09 data plane = whole universe", "partition.py",
     "data = univ - reserve\n", "data = set(univ)\n", "tests/test_partition.py tests/test_run.py -k 'reserve or affinity'", False),
    ("M10 affinity never applied", "run.py",
     "os.sched_setaffinity(0, data_cpus)", "pass", "tests/test_run.py -k 'affinity or explicit_reserve'", True),
    ("M11 fenced to the reserve", "cli.py",
     "make_preexec(part.data if part.fenced", "make_preexec(part.reserve if part.fenced", "tests/test_run.py -k 'affinity or explicit_reserve'",
     True),
    ("M12 nested guard removed", "cli.py",
     'if os.environ.get("PSI_SLOT_HELD") == "1":', "if False:", "tests/test_run.py -k nested", False),
    ("M13 child not marked as held", "run.py",
     'env["PSI_SLOT_HELD"] = "1"', 'env["PSI_SLOT_HELD"] = "0"', "tests/test_run.py -k 'nested or child_environment'", False),
    ("M14 thread vars override the caller", "run.py",
     "env.setdefault(var, str(cores))", "env[var] = str(cores)", "tests/test_run.py -k child_environment", False),
    ("M15 shared lock instead of exclusive", "slots.py",
     "fcntl.LOCK_EX | fcntl.LOCK_NB", "fcntl.LOCK_SH | fcntl.LOCK_NB", "tests/test_slots.py -k bounded", False),
    ("M16 stale metadata not cleared", "slots.py",
     "if stale:\n            os.ftruncate(fd, 0)", "if False:\n            os.ftruncate(fd, 0)",
     "tests/test_slots.py -k 'crashed or sigkill'", False),
    ("M17 --model takes a compute slot", "cli.py",
     "acquire(d, slots, model=args.model,", "acquire(d, slots, model=False,", "tests/test_slots.py -k model", False),
    ("M18 no SIGKILL escalation", "run.py",
     "_signal_tree(proc.pid, signal.SIGKILL)", "_signal_tree(proc.pid, signal.SIGTERM)",
     "tests/test_run.py -k 'tears_down or background or exit_code'", False),
    ("M19 no child subreaper", "run.py",
     "    if LINUX:\n        become_subreaper()", "    if False:\n        become_subreaper()",
     "tests/test_run.py -k 'tears_down or background or exit_code'", True),
    ("M20 timeout exit code lost", "run.py",
     "if timed_out:\n        return 124", "if timed_out:\n        return rc", "tests/test_run.py -k 'tears_down or background or exit_code'", False),
    ("M21 no teardown after a normal exit", "run.py",
     "        teardown(proc, grace)\n        rc = proc.wait()",
     "        if timed_out or stop:\n            teardown(proc, grace)\n        rc = proc.wait()",
     "tests/test_run.py -k 'tears_down or background or exit_code'", False),
    ("M22 macOS free% parser takes one digit", "pressure.py",
     r'memory free percentage:\s*([0-9]+(?:\.[0-9]+)?)%', r'memory free percentage:\s*[0-9]*([0-9])%',
     "tests/test_pressure.py -k macos", False),
    ("M23 brake never waits", "cli.py",
     "        if verdict.admit:\n            return verdict", "        if True:\n            return verdict",
     "tests/test_run.py -k brake", True),
    ("M24 no PDEATHSIG", "run.py",
     "prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)", "pass", "tests/test_slots.py -k 'crashed or sigkill'", True),
    ("M25 status trusts metadata of a free slot", "slots.py",
     'out.append({"slot": name, "held": False, "stale_cleared": stale})',
     'out.append({"slot": name, "held": stale, "stale_cleared": stale})', "tests/test_slots.py -k 'crashed or sigkill'", False),
]


def run_mutant(m, timeout):
    """m = (id, file, old, new, selector, linux_only); old == new runs the unmutated baseline."""
    mid, fname, old, new, selector, _ = m
    with tempfile.TemporaryDirectory(prefix="psi-slot-mut-") as tmp:
        shutil.copytree(os.path.join(ROOT, "src"), os.path.join(tmp, "src"))
        shutil.copytree(os.path.join(ROOT, "tests"), os.path.join(tmp, "tests"))
        shutil.copy(os.path.join(ROOT, "pyproject.toml"), tmp)
        path = os.path.join(tmp, "src", "psi_slot", fname)
        with open(path) as f:
            text = f.read()
        if text.count(old) != 1:
            return mid, "ERROR", f"original text found {text.count(old)} times in {fname}"
        with open(path, "w") as f:
            f.write(text.replace(old, new))
        files, _, expr = selector.partition(" -k ")
        expr = expr.strip("'")
        cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *files.split()]
        if expr:
            cmd += ["-k", expr]
        env = {k: v for k, v in os.environ.items() if not k.startswith("PSI_SLOT_")}
        env["PYTHONPATH"] = os.path.join(tmp, "src")
        try:
            r = subprocess.run(cmd, cwd=tmp, env=env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return mid, "KILLED", "timeout"
        if r.returncode == 5:
            return mid, "ERROR", "no tests selected"
        tail = (r.stdout.strip().splitlines() or [""])[-1]
        if r.returncode not in (0, 1):  # 2 interrupted, 3 internal error, 4 usage error: not a test verdict
            return mid, "ERROR", f"pytest exit {r.returncode}: {(r.stdout + r.stderr).strip()[-300:]}"
        return mid, ("KILLED" if r.returncode != 0 else "SURVIVED"), tail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--only", default=None)
    ap.add_argument("--timeout", type=float, default=120)
    args = ap.parse_args()
    todo = [m for m in MUTANTS if (LINUX or not m[5]) and (not args.only or m[0].startswith(args.only))]
    skipped = [m[0] for m in MUTANTS if not LINUX and m[5]]
    # Vacuity guard: every selector must pass unmutated, or a "killed" verdict means nothing.
    baselines = sorted({m[4] for m in todo})
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        base = list(pool.map(lambda sel: run_mutant((f"baseline {sel}", "cli.py", "def main(", "def main(", sel, False),
                                                    args.timeout), baselines))
        bad = [b for b in base if b[1] != "SURVIVED"]
        if bad:
            for mid, verdict, detail in bad:
                print(f"BASELINE {verdict} {mid} ({detail})")
            print("baseline red: fix the suite before reading mutant verdicts")
            return 2
        print(f"baseline: {len(base)} selectors green unmutated")
        results = list(pool.map(lambda m: run_mutant(m, args.timeout), todo))
    for mid, verdict, detail in results:
        print(f"{verdict:8} {mid}  ({detail})")
    for mid in skipped:
        print(f"SKIPPED  {mid}  (Linux only)")
    killed = sum(1 for _, v, _ in results if v == "KILLED")
    print(f"mutants {killed}/{len(results)} killed")
    return 0 if killed == len(results) and len(results) >= 15 else 1


if __name__ == "__main__":
    sys.exit(main())

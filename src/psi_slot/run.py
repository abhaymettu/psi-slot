"""Supervisor: fence, size, start, time-bound and tear down one command tree."""

import ctypes
import ctypes.util
import os
import signal
import subprocess
import sys
import time

THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "RAYON_NUM_THREADS")
PR_SET_PDEATHSIG = 1
PR_SET_CHILD_SUBREAPER = 36
LINUX = sys.platform.startswith("linux")
_prctl = None


def _libc_prctl():
    global _prctl
    if _prctl is None and LINUX:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or None, use_errno=True)
        _prctl = libc.prctl
        _prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    return _prctl


def child_env(base, cores, label):
    env = dict(base)
    env["PSI_SLOT_HELD"] = "1"
    env["PSI_SLOT_CORES"] = str(cores)
    env["PSI_SLOT_LABEL"] = label
    for var in THREAD_VARS:
        env.setdefault(var, str(cores))
    return env


def make_preexec(data_cpus, nice):
    """Runs in the child between fork and exec. Affinity and nice are inherited by every descendant."""
    prctl = _libc_prctl()
    parent = os.getpid()

    def preexec():
        if data_cpus:
            os.sched_setaffinity(0, data_cpus)
        if nice:
            os.nice(nice)
        if prctl is not None:
            prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
            if os.getppid() != parent:  # supervisor died before the prctl took effect
                os._exit(137)

    return preexec


def become_subreaper():
    prctl = _libc_prctl()
    if prctl is not None:
        prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)


def process_table():
    """Linux: {pid: (ppid, pgrp)} from /proc. Empty elsewhere."""
    table = {}
    if not LINUX:
        return table
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as f:
                rest = f.read().rsplit(")", 1)[1].split()
            table[int(entry)] = (int(rest[1]), int(rest[2]))
        except (OSError, IndexError, ValueError):
            continue
    return table


def descendants(root, table=None):
    table = process_table() if table is None else table
    kids = {}
    for pid, (ppid, _) in table.items():
        kids.setdefault(ppid, []).append(pid)
    out, stack = [], list(kids.get(root, []))
    while stack:
        pid = stack.pop()
        out.append(pid)
        stack.extend(kids.get(pid, []))
    return out


def _signal_tree(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    for pid in descendants(os.getpid()):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


def _reap_others(main_pid):
    """Reap re-parented descendants (we are their subreaper) so they do not linger as zombies."""
    if not LINUX:
        return
    for pid in descendants(os.getpid()):
        if pid == main_pid:
            continue
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _tree_alive(proc):
    if proc.poll() is None or _group_alive(proc.pid):
        return True
    if LINUX:
        table = process_table()
        return any(_state(pid) != "Z" for pid in descendants(os.getpid(), table))
    return False


def _state(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return "Z"


def teardown(proc, grace):
    """SIGTERM the process group and every descendant, wait `grace`, SIGKILL what is left, reap."""
    _signal_tree(proc.pid, signal.SIGTERM)
    end = time.monotonic() + grace
    while time.monotonic() < end:
        _reap_others(proc.pid)
        if not _tree_alive(proc):
            return
        time.sleep(0.05)
    _signal_tree(proc.pid, signal.SIGKILL)
    end = time.monotonic() + 5.0
    while time.monotonic() < end:
        _reap_others(proc.pid)
        if not _tree_alive(proc):
            return
        time.sleep(0.02)


def supervise(cmd, env, preexec, max_s=None, grace=5.0, pass_fds=(), on_start=None):
    """Run cmd in its own process group; return its exit code (124 on timeout, 128+n on signal n)."""
    if LINUX:
        become_subreaper()
    stop = []

    def on_signal(signum, _frame):
        stop.append(signum)

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        proc = subprocess.Popen(cmd, env=env, preexec_fn=preexec, start_new_session=True, pass_fds=pass_fds)
    except BaseException:
        for s, h in old.items():
            signal.signal(s, h)
        raise
    try:
        if on_start:
            on_start(proc.pid)
        deadline = time.monotonic() + max_s if max_s else None
        timed_out = False
        while True:
            try:
                proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
            if stop:
                break
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                break
        teardown(proc, grace)
        rc = proc.wait()
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    if timed_out:
        return 124
    if stop and rc < 0:
        return 128 + stop[0]
    return 128 - rc if rc < 0 else rc

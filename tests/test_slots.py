import json
import os
import signal
import subprocess
import sys
import time

from conftest import LINUX, base_env, cli, pid_dead, wait_for
from psi_slot.slots import read_meta, slot_path, try_lock

RECORD = ("import sys, time; s = time.time(); time.sleep(float(sys.argv[2])); "
          "open(sys.argv[1], 'a').write(f'{s} {time.time()}\\n')")


def intervals(path):
    with open(path) as f:
        return [tuple(map(float, line.split())) for line in f if line.strip()]


def peak_overlap(spans):
    events = sorted([(s, 1) for s, _ in spans] + [(e, -1) for _, e in spans])
    cur = peak = 0
    for _, d in events:
        cur += d
        peak = max(peak, cur)
    return peak


def held_by_other(path):
    if not os.path.exists(path):
        return False
    fd = try_lock(path)
    if fd is None:
        return True
    os.close(fd)
    return False


def test_bounded_concurrency(state, tmp_path):
    """Claims: C10, C13."""
    log = tmp_path / "spans"
    env = base_env(state)
    procs = [subprocess.Popen(cli("run", "--slots", "2", "--", sys.executable, "-c", RECORD, str(log), "0.6"), env=env)
             for _ in range(6)]
    assert all(p.wait(timeout=60) == 0 for p in procs)
    spans = intervals(log)
    assert len(spans) == 6
    assert peak_overlap(spans) == 2  # never 3, and not trivially serialized


def test_crashed_holder_frees_its_slot(state, run_cli):
    """Claims: C18."""
    env = base_env(state)
    holder = subprocess.Popen(cli("run", "--slots", "1", "--", "sleep", "60"), env=env)
    lock = slot_path(str(state), 0)
    assert wait_for(lambda: read_meta(lock).get("child_pid") and held_by_other(lock))
    child = read_meta(lock)["child_pid"]
    os.kill(holder.pid, signal.SIGKILL)
    holder.wait()
    try:
        os.killpg(child, signal.SIGKILL)
    except ProcessLookupError:
        pass
    assert wait_for(lambda: pid_dead(child))
    snap = json.loads(run_cli("status", "--json").stdout)
    slot = [s for s in snap["slots"] if s["slot"] == "slot-0"][0]
    assert slot["held"] is False and slot["stale_cleared"] is True
    assert os.path.getsize(lock) == 0
    t0 = time.monotonic()
    r = run_cli("run", "--slots", "1", "--", "true", timeout=10)
    assert r.returncode == 0 and time.monotonic() - t0 < 5


def test_supervisor_sigkill_alone_keeps_capacity_accounted(state):
    """Killing only the supervisor: the direct child dies (PDEATHSIG on Linux) or still holds the slot fd. Claims: C17, C41."""
    env = base_env(state)
    holder = subprocess.Popen(cli("run", "--slots", "1", "--", "sleep", "3"), env=env)
    lock = slot_path(str(state), 0)
    assert wait_for(lambda: read_meta(lock).get("child_pid") and held_by_other(lock))
    child = read_meta(lock)["child_pid"]
    os.kill(holder.pid, signal.SIGKILL)
    holder.wait()
    if LINUX:  # PDEATHSIG: the child dies with its supervisor, well before its 3 s sleep ends
        assert wait_for(lambda: pid_dead(child), timeout=1.5)
    else:  # no PDEATHSIG: the child lives on and keeps the slot held
        assert not pid_dead(child) and held_by_other(lock)
    # Once the lock is free, the child is gone (or exiting).
    assert wait_for(lambda: not held_by_other(lock), timeout=6)
    assert wait_for(lambda: pid_dead(child), timeout=1)


def test_model_lock_is_exclusive_and_not_a_slot(state, tmp_path):
    """Claims: C20."""
    log = tmp_path / "model"
    env = base_env(state)
    procs = [subprocess.Popen(cli("run", "--model", "--", sys.executable, "-c", RECORD, str(log), "0.6"), env=env)
             for _ in range(3)]
    assert wait_for(lambda: held_by_other(os.path.join(str(state), "model.lock")))
    # A compute run with a 1-slot pool is not blocked by a model holder.
    t0 = time.monotonic()
    quick = subprocess.run(cli("run", "--slots", "1", "--", "true"), env=env, timeout=10)
    assert quick.returncode == 0 and time.monotonic() - t0 < 1.5
    assert all(p.wait(timeout=60) == 0 for p in procs)
    spans = intervals(log)
    assert len(spans) == 3 and peak_overlap(spans) == 1

import json
import os
import stat
import subprocess
import sys
import time

import pytest

from conftest import LINUX, FakeProc, base_env, cli, pid_dead, wait_for
from psi_slot.partition import cores_per_slot, fence_supported, make_partition
from psi_slot.slots import try_lock

needs_fence = pytest.mark.skipif(not fence_supported() or len(os.sched_getaffinity(0)) < 2,
                                 reason="needs sched_setaffinity and 2+ CPUs")

AFFINITY_TREE = r"""
import json, os, subprocess, sys, threading
out = {"child": sorted(os.sched_getaffinity(0))}
t = threading.Thread(target=lambda: out.__setitem__("thread", sorted(os.sched_getaffinity(0))))
t.start(); t.join()
g = subprocess.run([sys.executable, "-c", "import os, json; print(json.dumps(sorted(os.sched_getaffinity(0))))"],
                   capture_output=True, text=True)
out["grandchild"] = json.loads(g.stdout)
gg = subprocess.run(["sh", "-c", sys.executable + " -c 'import os; print(sorted(os.sched_getaffinity(0)))'"],
                    capture_output=True, text=True)
out["great_grandchild"] = json.loads(gg.stdout)
print(json.dumps(out))
"""


@needs_fence
def test_affinity_reaches_every_descendant(run_cli):
    """Claims: C5, C12, C13, C41."""
    univ = os.sched_getaffinity(0)
    part = make_partition(None, univ)
    r = run_cli("run", "--", sys.executable, "-c", AFFINITY_TREE)
    assert r.returncode == 0, r.stderr
    seen = json.loads(r.stdout)
    for who, cpus in seen.items():
        assert set(cpus) == part.data, who
        assert not set(cpus) & part.reserve, who


@needs_fence
def test_explicit_reserve(run_cli):
    """Claims: C4."""
    univ = sorted(os.sched_getaffinity(0))
    r = run_cli("run", "--reserve-cpus", str(univ[-1]), "--", sys.executable, "-c",
                "import os; print(sorted(os.sched_getaffinity(0)))")
    assert json.loads(r.stdout) == univ[:-1]


def test_nested_runs_do_not_deadlock(run_cli):
    """Claims: C21."""
    inner = cli("run", "--slots", "1", "--", *cli("run", "--slots", "1", "--", "true"))
    t0 = time.monotonic()
    r = run_cli("run", "--slots", "1", "--", *inner, timeout=20)
    assert r.returncode == 0, r.stderr
    assert time.monotonic() - t0 < 10
    assert "waiting for a slot" not in r.stderr


def test_child_environment(state, run_cli):
    """Claims: C22, C23, C24, C25."""
    env = base_env(state, OMP_NUM_THREADS="7")
    r = run_cli("run", "--slots", "2", "--label", "envcheck", "--", sys.executable, "-c",
                "import os, json; print(json.dumps(dict(os.environ)))", env=env)
    seen = json.loads(r.stdout)
    cores = cores_per_slot(make_partition().data, 2)
    assert seen["PSI_SLOT_HELD"] == "1"
    assert seen["PSI_SLOT_CORES"] == str(cores)
    assert seen["PSI_SLOT_LABEL"] == "envcheck"
    assert seen["OMP_NUM_THREADS"] == "7"  # caller wins
    for var in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS", "RAYON_NUM_THREADS"):
        assert seen[var] == str(cores)


def test_niced(run_cli):
    """Claims: C41."""
    r = run_cli("run", "--", sys.executable, "-c", "import os; print(os.nice(0))")
    assert int(r.stdout) == os.nice(0) + 10 or int(r.stdout) == 19


def test_unusable_state_dir_fails_closed(tmp_path, run_cli):
    """Claims: C19."""
    marker = tmp_path / "ran"
    not_a_dir = tmp_path / "file"
    not_a_dir.write_text("x")
    r = run_cli("run", "--", "touch", str(marker), env=base_env(not_a_dir))
    assert r.returncode == 75 and not marker.exists()
    assert "not starting" in r.stderr
    locked = tmp_path / "ro"
    locked.mkdir()
    os.chmod(locked, stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running as root: permissions not enforced")
        r = run_cli("run", "--", "touch", str(marker), env=base_env(locked / "state"))
        assert r.returncode == 75 and not marker.exists()
    finally:
        os.chmod(locked, stat.S_IRWXU)


TREE = r"""
import os, signal, subprocess, sys, time
pids = []
pids.append(subprocess.Popen(["sleep", "60"]).pid)
pids.append(subprocess.Popen([sys.executable, "-c",
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"]).pid)
if sys.platform.startswith("linux"):
    pids.append(subprocess.Popen(["setsid", "sleep", "61"]).pid)
    # Daemonized escaper: new session, and its parent exits at once, so it is re-parented away from this tree.
    out = subprocess.run(["sh", "-c", "setsid sleep 62 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True)
    pids.append(int(out.stdout))
with open(sys.argv[1], "w") as f:
    f.write(" ".join(map(str, pids + [os.getpid()])))
time.sleep(60)
"""


def test_timeout_tears_down_whole_tree(state, tmp_path, run_cli):
    """Claims: C42, C43, C44."""
    pidfile = tmp_path / "pids"
    env = base_env(state, PSI_SLOT_GRACE_S="1")
    t0 = time.monotonic()
    r = run_cli("run", "--max-s", "1.5", "--", sys.executable, "-c", TREE, str(pidfile), env=env, timeout=30)
    took = time.monotonic() - t0
    assert r.returncode == 124
    pids = [int(p) for p in pidfile.read_text().split()]
    assert len(pids) == (5 if LINUX else 3)
    assert wait_for(lambda: all(pid_dead(p) for p in pids), timeout=3), [p for p in pids if not pid_dead(p)]
    assert took < 8  # 1.5 s limit + 1 s grace for the SIGTERM-ignoring child + slack


def test_normal_exit_leaves_no_background_children(state, tmp_path, run_cli):
    """Claims: C43."""
    pidfile = tmp_path / "bg"
    r = run_cli("run", "--", "sh", "-c", f"sleep 60 & echo $! > {pidfile}", timeout=20)
    assert r.returncode == 0
    pid = int(pidfile.read_text())
    assert wait_for(lambda: pid_dead(pid), timeout=3)


def test_signal_to_supervisor_tears_down(state, tmp_path):
    """Claims: C43, C44."""
    pidfile = tmp_path / "pids"
    p = subprocess.Popen(cli("run", "--", sys.executable, "-c", TREE, str(pidfile)),
                         env=base_env(state, PSI_SLOT_GRACE_S="1"))
    assert wait_for(lambda: pidfile.exists() and pidfile.read_text().strip())
    p.terminate()
    assert p.wait(timeout=15) == 128 + 15
    pids = [int(x) for x in pidfile.read_text().split()]
    assert wait_for(lambda: all(pid_dead(x) for x in pids), timeout=3)


def test_exit_code_passthrough(run_cli):
    """Claims: C44."""
    assert run_cli("run", "--", "sh", "-c", "exit 3").returncode == 3


@pytest.mark.skipif(not LINUX, reason="fake procfs root is a Linux reader")
def test_brake_waits_then_admits(state, tmp_path):
    """Claims: C26, C28, C40."""
    proc = tmp_path / "proc"
    ncpu = len(os.sched_getaffinity(0))
    env = base_env(state, PSI_SLOT_PROC=proc, PSI_SLOT_PSI_MAX=40)
    with FakeProc(proc, max(ncpu, max(os.sched_getaffinity(0)) + 1), psi_cpu=85.0, busy=1.0) as fake:
        chk = subprocess.run(cli("check", "--window", "0.2"), env=env, capture_output=True, text=True, timeout=10)
        assert chk.returncode == 2 and chk.stdout.startswith("brake")
        p = subprocess.Popen(cli("run", "--", sys.executable, "-c", "import time; print(time.time())"),
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(2.0)
        assert p.poll() is None  # still braked
        probe = try_lock(os.path.join(str(state), "slot-0.lock"))
        assert probe is None  # the slot is held while the brake waits
        meta = json.loads(open(os.path.join(str(state), "slot-0.lock")).read())
        assert meta["label"] == os.path.basename(sys.executable) and meta["child_pid"] is None
        cleared = time.time()
        fake.set_cpu_psi(5.0)
        out, err = p.communicate(timeout=30)
        assert p.returncode == 0
        assert float(out) >= cleared
        assert "braked: cpu saturated" in err
        chk = subprocess.run(cli("check", "--window", "0.2"), env=env, capture_output=True, text=True, timeout=10)
        assert chk.returncode == 0


@pytest.mark.skipif(not LINUX, reason="fake procfs root is a Linux reader")
def test_brake_ages_out(state, tmp_path):
    """Claims: C39."""
    proc = tmp_path / "proc"
    env = base_env(state, PSI_SLOT_PROC=proc, PSI_SLOT_PSI_MAX=40, PSI_SLOT_BRAKE_MAX_S="1")
    with FakeProc(proc, max(os.sched_getaffinity(0)) + 1, psi_cpu=85.0, busy=1.0):
        r = subprocess.run(cli("run", "--", "true"), env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and "starting anyway" in r.stderr

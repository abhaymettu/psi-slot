"""Small contract checks: entry point, resolution orders, backoff schedules, bench arm construction."""

import json
import os
import subprocess
import sys

import pytest

from conftest import LINUX, base_env, cli
from psi_slot import cli as cli_mod
from psi_slot import partition, pressure, slots
from psi_slot.bench import (PROBE, SWARM, _cli_env, _own_parent_slice, arm_load, swarm_command)
from psi_slot.pressure import DEFAULTS, Verdict, thresholds


def test_entry_point_and_subcommands():
    """Claims: C1."""
    r = subprocess.run(cli("--version"), env=base_env("/nonexistent"), capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.startswith("psi-slot ")
    parser = cli_mod.build_parser()
    sub = [a for a in parser._actions if a.dest == "command"][0]
    assert set(sub.choices) == {"run", "status", "check", "bench"}


@pytest.mark.skipif(not hasattr(os, "sched_getaffinity"), reason="Linux affinity API")
def test_universe_is_process_affinity():
    """Claims: C2, C12 (unprivileged: this suite runs as a normal user)."""
    assert partition.universe() == set(os.sched_getaffinity(0))


def test_no_affinity_platform_sizes_without_fencing(monkeypatch):
    """Claims: C7."""
    monkeypatch.setattr(partition, "fence_supported", lambda: False)
    p = partition.make_partition(univ=set(range(8)))
    assert not p.fenced and "unavailable" in p.note
    assert p.data == set(range(2, 8))
    assert partition.cores_per_slot(p.data, 2) == 3


def test_state_dir_resolution(monkeypatch):
    """Claims: C8."""
    monkeypatch.setenv("PSI_SLOT_DIR", "/x/explicit")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/7")
    assert slots.state_dir() == "/x/explicit"
    monkeypatch.delenv("PSI_SLOT_DIR")
    assert slots.state_dir() == "/run/user/7/psi-slot"
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert slots.state_dir().endswith(f"psi-slot-{os.getuid()}")


def test_pool_size_resolution(state, run_cli):
    """Claims: C9, C22."""
    show = [sys.executable, "-c", "import os; print(os.environ['PSI_SLOT_CORES'])"]
    data = len(partition.make_partition().data)
    r = run_cli("run", "--slots", "1", "--", *show, env=base_env(state, PSI_SLOT_SLOTS="3"))
    assert int(r.stdout) == max(1, data // 1)
    r = run_cli("run", "--", *show, env=base_env(state, PSI_SLOT_SLOTS="3"))
    assert int(r.stdout) == max(1, data // 3)
    r = run_cli("run", "--", *show)
    assert int(r.stdout) == max(1, data // partition.default_slots(set(range(data))))


def test_slot_wait_backoff_schedule(tmp_path, monkeypatch):
    """Claims: C14, C15."""
    d = str(tmp_path)
    blockers = [slots.try_lock(slots.slot_path(d, i)) for i in range(2)]
    delays = []

    def fake_sleep(s):
        delays.append(round(s, 4))
        if len(delays) == 6:
            os.close(blockers[1])

    monkeypatch.setattr(slots.time, "sleep", fake_sleep)
    bounds = set()
    monkeypatch.setattr(slots.random, "uniform", lambda a, b: bounds.add((a, b)) or 1.0)
    waited = []
    held = slots.acquire(d, 2, on_wait=lambda: waited.append(1))
    assert held.name == "slot-1" and waited == [1]
    assert delays == [0.05, 0.1, 0.2, 0.4, 0.5, 0.5]
    assert bounds == {(0.75, 1.25)}
    held.release()
    os.close(blockers[0])


def test_brake_backoff_schedule(monkeypatch):
    """Claims: C38."""
    verdicts = [Verdict(False, "busy")] * 7 + [Verdict(True, "clear")]
    calls, delays = iter(verdicts), []
    monkeypatch.setattr(cli_mod, "assess", lambda *a, **k: next(calls))
    monkeypatch.setattr(cli_mod.time, "sleep", lambda s: delays.append(round(s, 4)))
    bounds = set()
    monkeypatch.setattr(cli_mod.random, "uniform", lambda a, b: bounds.add((a, b)) or 1.0)
    part = partition.make_partition(univ=set(range(4)))
    assert cli_mod.brake_wait(part, DEFAULTS).admit
    assert delays == [0.5, 1.0, 2.0, 4.0, 8.0, 10.0, 10.0]
    assert bounds == {(0.75, 1.25)}


def test_defaults_and_env_overrides():
    """Claims: C27, C34."""
    assert DEFAULTS == {"psi_max": 40.0, "busy_min": 0.90, "mem_full_max": 10.0, "mem_floor": 0.05,
                        "mac_free_min": 10.0}
    t = thresholds({"PSI_SLOT_PSI_MAX": "30", "PSI_SLOT_BUSY_MIN": "0.8", "PSI_SLOT_MEM_FULL_MAX": "5",
                    "PSI_SLOT_MEM_FLOOR": "0.1", "PSI_SLOT_MAC_FREE_MIN": "20"})
    assert t == {"psi_max": 30.0, "busy_min": 0.8, "mem_full_max": 5.0, "mem_floor": 0.1, "mac_free_min": 20.0}


def test_proc_root_env(monkeypatch, tmp_path):
    """Claims: C28."""
    monkeypatch.setenv("PSI_SLOT_PROC", str(tmp_path))
    (tmp_path / "pressure").mkdir()
    (tmp_path / "pressure" / "cpu").write_text("some avg10=12.50 avg60=0 avg300=0 total=0\n")
    (tmp_path / "meminfo").write_text("MemTotal: 100 kB\nMemAvailable: 40 kB\n")
    (tmp_path / "stat").write_text("cpu0 1 0 1 8 0 0 0 0 0 0\n")
    assert pressure.read_psi("cpu")["some"]["avg10"] == 12.5
    assert pressure.read_meminfo()["MemAvailable"] == 40
    assert pressure.read_stat() == {0: (10, 8)}


def test_macos_swap_never_gates(monkeypatch):
    """Claims: C35, C36."""
    outputs = {"kern.memorystatus_vm_pressure_level": "1\n",
               "-Q": "System-wide memory free percentage: 50%\n",
               "vm.swapusage": "vm.swapusage: total = 4096.00M  used = 4095.00M  free = 1.00M  (encrypted)\n"}
    monkeypatch.setattr(pressure, "_run", lambda cmd: outputs[cmd[-1]])
    v = pressure.assess_mac(DEFAULTS)
    assert v.admit and v.signals["swap"]["used_mb"] == 4095.0
    outputs["kern.memorystatus_vm_pressure_level"] = "4\n"
    assert not pressure.assess_mac(DEFAULTS).admit


def test_default_label_and_session(state, run_cli):
    """Claims: C25, C41."""
    code = ("import os, json; print(json.dumps({'label': os.environ['PSI_SLOT_LABEL'], "
            "'leader': os.getsid(0) == os.getpid() and os.getpgid(0) == os.getpid()}))")
    r = run_cli("run", "--", sys.executable, "-c", code)
    out = json.loads(r.stdout)
    assert out["label"] == os.path.basename(sys.executable) and out["leader"] is True


@pytest.mark.skipif(not LINUX, reason="/proc/self/fd")
def test_lock_fd_is_inherited(state, run_cli):
    """Claims: C17."""
    code = ("import os\nfor f in os.listdir('/proc/self/fd'):\n    try:\n        print(os.readlink('/proc/self/fd/' + f))\n"
            "    except OSError:\n        pass\n")
    r = run_cli("run", "--slots", "1", "--", sys.executable, "-c", code)
    assert os.path.join(str(state), "slot-0.lock") in r.stdout.split("\n")


def test_arm_construction():
    """Claims: C47, C48, C49, C50, C51, C52, C74."""
    part = partition.make_partition(univ=set(range(8)))
    assert arm_load("unfenced", part) == (16, None, False)
    assert arm_load("quota", part) == (16, 600, False)
    assert arm_load("quota-tight", part) == (6, 100, False)
    assert arm_load("fenced", part) == (16, None, True)
    prefix = ["systemd-run", "--user", "--scope"]
    for arm in ("unfenced", "quota", "quota-tight", "fenced"):
        cmd, pin, hogs, quota = swarm_command(arm, part, prefix, "u", 4.5)
        assert cmd[:3] == prefix and "nice" not in cmd and cmd[-2:] == [str(hogs), "4.5"]
        assert (f"CPUQuota={quota}%" in cmd) == bool(quota)
        assert pin == (part.data if arm == "fenced" else None)
    assert "nice" not in SWARM and "nice" not in PROBE


def test_parent_slice():
    """Claims: C70."""
    assert _own_parent_slice("0::/user.slice/user-1.slice/user@1.service/app.slice/x.scope\n") == "app.slice"
    assert _own_parent_slice("0::/system.slice/runner.service\n") == "system.slice"
    assert _own_parent_slice("0::/\n") is None


def test_mechanics_runs_disable_cpu_brake():
    """Claims: C72."""
    env = _cli_env()
    assert env["PSI_SLOT_PSI_MAX"] == "101" and "PSI_SLOT_HELD" not in env


def test_probe_samples():
    """Claims: C53, C54."""
    r = subprocess.run([sys.executable, "-I", "-c", PROBE, "0.35", "/bin/true" if os.path.exists("/bin/true")
                        else "/usr/bin/true"], capture_output=True, text=True, timeout=30)
    out = json.loads(r.stdout)
    assert len(out["wake"]) > 50 and all(w > -0.5 for w in out["wake"])
    assert 2 <= len(out["spawn"]) <= 5  # one spawn per 100 ms window

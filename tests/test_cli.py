import json
import os
import subprocess

from conftest import LINUX, base_env, cli, wait_for
from psi_slot.slots import read_meta, slot_path


def test_status_json(state, run_cli):
    """Claims: C16, C18."""
    holder = subprocess.Popen(cli("run", "--slots", "1", "--label", "holder-x", "--", "sleep", "20"),
                              env=base_env(state))
    try:
        lock = slot_path(str(state), 0)
        assert wait_for(lambda: read_meta(lock).get("child_pid"))
        snap = json.loads(run_cli("status", "--json").stdout)
        held = [s for s in snap["slots"] if s["held"]]
        assert len(held) == 1
        h = held[0]
        assert h["label"] == "holder-x" and h["pid"] == holder.pid and h["child_pid"]
        assert h["age_s"] >= 0
        assert {"start", "cores", "slot", "data"} <= set(h) and h["slot"] == "slot-0"
        if LINUX:
            assert h["rss_mb"] is not None and h["cpu_s"] is not None
        assert {"universe", "reserve", "data", "fenced"} <= set(snap["partition"])
        assert snap["verdict"] in ("admit", "brake") and snap["reason"]
        assert "thresholds" in snap and "signals" in snap
        text = run_cli("status").stdout
        assert "holder-x" in text and "verdict" in text
    finally:
        holder.terminate()
        holder.wait(timeout=15)


def test_check_json(run_cli):
    """Claims: C40."""
    r = run_cli("check", "--json", "--window", "0.2")
    body = json.loads(r.stdout)
    assert r.returncode == (0 if body["verdict"] == "admit" else 2)


def test_run_without_command(run_cli):
    """Claims: C19."""
    assert run_cli("run").returncode == 75


def test_negative_slots_and_bad_nested_command(state, run_cli):
    """Claims: C19, C21."""
    assert run_cli("run", "--slots", "-1", "--", "true", timeout=10).returncode == 75
    r = run_cli("run", "--", "/nonexistent/cmd", env=base_env(state, PSI_SLOT_HELD="1"), timeout=10)
    assert r.returncode == 75 and "Traceback" not in r.stderr


def test_bad_reserve_list(run_cli):
    """Claims: C4."""
    r = run_cli("run", "--reserve-cpus", "x-y", "--", "true")
    assert r.returncode == 75 and "bad CPU list" in r.stderr


def test_state_dir_mode(state, run_cli):
    """Claims: C8."""
    run_cli("run", "--", "true")
    assert os.stat(state).st_mode & 0o777 == 0o700

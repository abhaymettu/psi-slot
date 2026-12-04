import getpass
import json
import os
import socket

import pytest

from conftest import LINUX
from psi_slot.bench import FALSE_BRAKE_IDLE, main as bench_main, pct, run_bench, summarize
from psi_slot.cli import build_parser
from psi_slot.pressure import DEFAULTS

LIVE = os.environ.get("PSI_SLOT_LIVE") == "1"


def row(arm, p99, psi, data_busy, data_idle, rep=0):
    psi_only = psi > DEFAULTS["psi_max"]
    return {"arm": arm, "rep": rep, "wake_p50_ms": 0.1, "wake_p95_ms": p99 / 2, "wake_p99_ms": p99,
            "wake_max_ms": p99 * 2, "wake_n": 1000, "spawn_p50_ms": 1.0, "spawn_p99_ms": 2.0,
            "worker_iters_per_s": None if arm == "baseline" else 1000, "psi_share_pct": psi, "idle_cores": data_idle,
            "data_idle_cores": data_idle, "data_busy": data_busy, "psi_only_brake": psi_only,
            "joint_brake": psi_only and data_busy >= DEFAULTS["busy_min"]}


def test_summary_counts_false_brakes_and_guard():
    """Claims: C46, C59, C60, C61, C63, C64, C65, C71."""
    rows = [row("baseline", 0.5, 2, 0.1, 3.0), row("unfenced", 9.0, 90, 1.0, 0.0),
            row("quota", 8.0, 95, 0.75, 0.75), row("fenced", 0.6, 70, 1.0, 0.0)]
    arms, derived = summarize(rows, DEFAULTS)
    assert arms["quota"]["psi_only_false_brakes"] == 1 and arms["quota"]["joint_brakes"] == 0
    assert arms["unfenced"]["joint_brakes"] == 1 and arms["unfenced"]["joint_false_brakes"] == 0
    assert arms["fenced"]["joint_false_brakes"] == 0
    assert derived["vacuous_guard"] is True
    assert derived["unfenced_over_fenced_p99"] == 15.0
    assert arms["quota"]["wake_p99_ms"] == 8.0 and arms["baseline"]["wake_p99_ms"] == 0.5  # no mixing across arms
    assert derived["fenced_throughput_share"] == 1.0


def test_medians_across_reps():
    """Claims: C61, C63."""
    rows = [row("baseline", 0.5, 2, 0.1, 3.0, rep=i) for i in range(3)]
    rows += [row("unfenced", p, 90, 1.0, 0.0, rep=i) for i, p in enumerate((9.0, 1.0, 10.0))]
    rows += [row("fenced", p, 70, 1.0, 0.0, rep=i) for i, p in enumerate((0.5, 3.0, 0.9))]
    arms, derived = summarize(rows, DEFAULTS)
    assert arms["unfenced"]["wake_p99_ms"] == 9.0 and arms["fenced"]["wake_p99_ms"] == 0.9
    assert arms["unfenced"]["reps"] == 3
    assert derived["unfenced_over_fenced_p99"] == 10.0


def test_guard_refuses_a_flat_comparison():
    """Claims: C60, C62."""
    rows = [row("baseline", 1.0, 2, 0.1, 3.0), row("unfenced", 1.5, 90, 1.0, 0.0), row("fenced", 0.9, 70, 1.0, 0.0)]
    _, derived = summarize(rows, DEFAULTS)
    assert derived["vacuous_guard"] is False
    assert "unfenced_over_fenced_p99" not in derived


def test_pct_nearest_rank():
    """Claims: C53."""
    assert pct([5, 1, 3, 2, 4], 50) == 3
    assert pct(list(range(1, 101)), 99) == 99
    assert pct([], 50) is None


@pytest.mark.skipif(not (LINUX and LIVE), reason="live bench: Linux with PSI_SLOT_LIVE=1")
def test_live_bench():
    """Claims: C47, C55, C56, C57, C58, C59, C65, C66, C67, C70, C74, C75."""
    res = run_bench(seconds=2.0, reps=2)
    arms, d = res["arms"], res["derived"]
    if d["vacuous_guard"]:  # the latency comparison is only claimed when unfenced load degraded the probe
        assert arms["fenced"]["wake_p99_ms"] < arms["unfenced"]["wake_p99_ms"]
    else:
        assert "unfenced_over_fenced_p99" not in d
    assert arms["unfenced"]["joint_brakes"] >= 1  # real saturation is still caught
    assert arms["fenced"]["joint_false_brakes"] == 0
    assert arms["unfenced"]["worker_iters_per_s"] > 0 and arms["unfenced"]["data_busy"] is not None
    assert arms["unfenced"]["idle_cores"] is not None and arms["unfenced"]["psi_share_pct"] is not None
    if "quota-tight" in arms:  # the false-brake arm: pressure with idle data CPUs
        tight = [r for r in res["rows"] if r["arm"] == "quota-tight"]
        assert all(r["throttled_period_share"] > 0.5 for r in tight), tight
        assert any(r["psi_only_brake"] and r["data_idle_cores"] >= FALSE_BRAKE_IDLE for r in tight), tight
        assert arms["quota-tight"]["joint_false_brakes"] == 0
    assert res["nested"]["completed"] and res["stale_recovery"]["recovered"]


def test_output_has_no_host_identity(tmp_path):
    """Claims: C45, C66, C67, C68, C69, C73."""
    out = tmp_path / "r" / "res.json"
    args = build_parser().parse_args(["bench", "--seconds", "0.3", "--reps", "1", "--no-quota", "--out", str(out)])
    assert bench_main(args) == 0
    res = json.loads(out.read_text())
    assert (tmp_path / "r" / "res.md").read_text().startswith("# psi-slot bench")
    text = out.read_text() + (tmp_path / "r" / "res.md").read_text()
    defaults = build_parser().parse_args(["bench"])
    assert (defaults.seconds, defaults.reps) == (3.0, 3)
    assert set(res["meta"]) == {"psi_slot", "platform", "kernel", "machine", "python", "cpus", "reserve", "data",
                                "data_cpus", "hogs", "seconds", "reps", "placement", "thresholds",
                                "false_brake_idle_cores", "background_cpu_psi_avg10", "utc"}
    order = [r["arm"] for r in res["rows"]]
    assert order == (["baseline", "unfenced", "fenced"] if "fenced" in order else ["baseline", "unfenced"])
    assert res["stale_recovery"]["recovered"] and res["stale_recovery"]["seconds"] < 5
    for secret in {socket.gethostname(), getpass.getuser(), os.path.expanduser("~"), str(tmp_path)}:
        if secret and len(secret) > 2:
            assert secret not in text, secret
    assert set(res["meta"]) >= {"platform", "kernel", "cpus", "python"}
    assert res["nested"]["completed"] is True

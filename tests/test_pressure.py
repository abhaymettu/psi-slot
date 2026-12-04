import sys

import pytest

from conftest import FakeProc, fixture
from psi_slot import pressure
from psi_slot.pressure import (DEFAULTS, assess_linux, busy_between, cpu_brake, mac_brake, mem_brake,
                               parse_memory_pressure, parse_psi, parse_stat_cpus, parse_swapusage, thresholds)

T = dict(DEFAULTS)


@pytest.mark.parametrize("psi10,busy,brakes", [
    (40.0, 1.0, False),     # boundary: avg10 == psi_max admits
    (40.01, 0.90, True),    # boundary: busy == busy_min brakes
    (40.01, 0.8999, False),
    (95.0, 0.50, False),    # phantom PSI with idle data CPUs: admit
    (10.0, 1.0, False),     # busy without pressure: admit
    (70.0, 0.97, True),
])
def test_joint_cpu_rule(psi10, busy, brakes):
    """Claims: C32."""
    assert bool(cpu_brake(psi10, busy, T)) is brakes


def test_busy_is_over_data_cpus_only():
    """Claims: C30, C31."""
    # CPUs 0-1 (reserve) fully busy, data CPUs 2-7 idle over the interval.
    a = {c: (0, 0) for c in range(8)}
    b = {c: (100, 0 if c < 2 else 100) for c in range(8)}
    assert busy_between(a, b, set(range(2, 8))) == 0.0
    assert busy_between(a, b, set(range(8))) == pytest.approx(0.25)


def test_assess_brakes_only_when_data_cpus_are_busy(tmp_path):
    """Claims: C30, C31, C32."""
    busy = {c: (1.0 if c < 2 else 0.2) for c in range(8)}
    with FakeProc(tmp_path, 8, psi_cpu=85.0, busy=busy):
        v = assess_linux(set(range(2, 8)), T, window=0.3, root=str(tmp_path))
        assert v.admit, v.reason
        assert v.signals["data_busy"] == pytest.approx(0.2, abs=0.05)
    busy = {c: (0.0 if c < 2 else 1.0) for c in range(8)}
    with FakeProc(tmp_path, 8, psi_cpu=85.0, busy=busy):
        v = assess_linux(set(range(2, 8)), T, window=0.3, root=str(tmp_path))
        assert not v.admit and "cpu saturated" in v.reason


def test_low_psi_skips_busy_sampling(tmp_path, monkeypatch):
    """Claims: C29."""
    FakeProc(tmp_path, 4, psi_cpu=12.0, busy=1.0)
    monkeypatch.setattr(pressure, "sample_busy", lambda *a, **k: pytest.fail("sampled busy below psi_max"))
    assert assess_linux({1, 2, 3}, T, window=0.1, root=str(tmp_path)).admit


@pytest.mark.parametrize("full10,avail,brakes", [
    (10.0, 0.05, False),
    (10.01, 0.5, True),
    (0.0, 0.0499, True),
    (None, None, False),
])
def test_memory_rule(full10, avail, brakes):
    """Claims: C33."""
    assert bool(mem_brake(full10, avail, T)) is brakes


def test_assess_memory(tmp_path):
    """Claims: C33."""
    FakeProc(tmp_path, 4, psi_cpu=0.0, mem_full=25.0, avail_frac=0.5)
    v = assess_linux({1, 2, 3}, T, window=0.1, root=str(tmp_path))
    assert not v.admit and "memory stalled" in v.reason
    FakeProc(tmp_path, 4, psi_cpu=0.0, mem_full=0.0, avail_frac=0.02)
    v = assess_linux({1, 2, 3}, T, window=0.1, root=str(tmp_path))
    assert not v.admit and "memory low" in v.reason


def test_missing_signals_fail_open(tmp_path):
    """Claims: C37."""
    v = assess_linux({1, 2, 3}, T, window=0.1, root=str(tmp_path / "nothing"))
    assert v.admit
    for name in ("cpu psi", "memory psi", "meminfo"):
        assert name in v.reason
    assert "fail open" in v.reason


def test_garbage_signals_fail_open(tmp_path):
    """Claims: C37."""
    (tmp_path / "pressure").mkdir()
    (tmp_path / "pressure" / "cpu").write_text("some avg10=banana\n")
    (tmp_path / "pressure" / "memory").write_text("nonsense\n")
    (tmp_path / "stat").write_text("cpu0 x y\n")
    v = assess_linux({0}, T, window=0.1, root=str(tmp_path))
    assert v.admit and "cpu psi" in v.reason


def test_psi_high_but_busy_unreadable_fails_open(tmp_path):
    """Claims: C37."""
    FakeProc(tmp_path, 4, psi_cpu=90.0)
    (tmp_path / "stat").write_text("intr 0\n")
    v = assess_linux({1, 2, 3}, T, window=0.1, root=str(tmp_path))
    assert v.admit and "cpu busy" in v.reason


def test_parsers_on_real_linux_text():
    """Claims: C29, C30."""
    psi = parse_psi(fixture("linux-pressure-cpu.txt"))
    assert {"avg10", "avg60", "avg300", "total"} <= set(psi["some"])
    assert "full" in parse_psi(fixture("linux-pressure-memory.txt"))
    stat = parse_stat_cpus("cpu  1 2 3 4 5 6 7 8 9 10\ncpu0 10 0 10 70 10 0 0 0 5 0\nintr 1\n")
    assert stat == {0: (100, 80)}


def test_macos_parsers_on_real_output():
    """Claims: C35, C36."""
    assert parse_memory_pressure(fixture("macos-memory_pressure-Q.txt")) == 47.0
    assert parse_memory_pressure(fixture("macos-memory_pressure.txt")) == 47.0
    assert parse_memory_pressure("garbage") is None
    swap = parse_swapusage(fixture("macos-sysctl-vm.swapusage.txt"))
    assert swap == {"total_mb": 4096.0, "used_mb": 3311.69, "free_mb": 784.31}
    assert parse_swapusage("vm.swapusage: total = 2.00G  used = 512.00K  free = 1.50G")["total_mb"] == 2048.0
    assert parse_swapusage("nothing") is None


@pytest.mark.parametrize("level,free,brakes", [(1, 47.0, False), (4, 47.0, True), (2, 9.9, True),
                                               (2, 10.0, False), (None, None, False)])
def test_macos_rule(level, free, brakes):
    """Claims: C35."""
    assert bool(mac_brake(level, free, T)) is brakes


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_macos_live_signals():
    """Claims: C35, C36."""
    v = pressure.assess_mac(T)
    assert v.signals["mem_free_pct"] is not None
    assert v.signals["mac_pressure_level"] in (1, 2, 4)
    assert v.signals["swap"] is not None


def test_thresholds_from_env():
    """Claims: C27."""
    t = thresholds({"PSI_SLOT_PSI_MAX": "55", "PSI_SLOT_BUSY_MIN": "bad"})
    assert t["psi_max"] == 55.0 and t["busy_min"] == DEFAULTS["busy_min"]

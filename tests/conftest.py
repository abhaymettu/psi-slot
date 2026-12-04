import os
import subprocess
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
FIXTURES = os.path.join(ROOT, "tests", "fixtures")
LINUX = sys.platform.startswith("linux")


def fixture(name):
    with open(os.path.join(FIXTURES, name)) as f:
        return f.read()


def base_env(state_dir, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PSI_SLOT_", "OMP_", "OPENBLAS_", "MKL_",
                                                                       "NUMEXPR_", "RAYON_"))}
    env["PYTHONPATH"] = SRC + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PSI_SLOT_DIR"] = str(state_dir)
    env["PSI_SLOT_PSI_MAX"] = "101"  # hermetic: host CPU pressure never brakes a mechanics test (C13 sets 40)
    env.update({k: str(v) for k, v in extra.items()})
    return env


def cli(*args):
    return [sys.executable, "-m", "psi_slot", *args]


@pytest.fixture
def state(tmp_path):
    d = tmp_path / "state"
    return d


@pytest.fixture
def run_cli(state):
    def go(*args, env=None, timeout=30, **kw):
        return subprocess.run(cli(*args), env=env or base_env(state), timeout=timeout, capture_output=True,
                              text=True, **kw)
    return go


def pid_dead(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    if LINUX:
        try:
            with open(f"/proc/{pid}/stat") as f:
                return f.read().rsplit(")", 1)[1].split()[0] == "Z"
        except OSError:
            return True
    return False


def wait_for(pred, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class FakeProc:
    """A procfs root with pressure files, meminfo and a /proc/stat whose per-CPU counters advance by `busy`."""

    def __init__(self, root, ncpu, psi_cpu=10.0, busy=0.0, mem_full=0.0, avail_frac=0.5):
        self.root, self.ncpu = str(root), ncpu
        os.makedirs(os.path.join(self.root, "pressure"), exist_ok=True)
        self.busy = busy if isinstance(busy, dict) else {c: busy for c in range(ncpu)}
        self.counters = {c: [0, 0] for c in range(ncpu)}
        self.set_cpu_psi(psi_cpu)
        self.set_mem(mem_full, avail_frac)
        self._write_stat()
        self._stop = threading.Event()
        self._thread = None

    def _atomic(self, rel, text):
        path = os.path.join(self.root, rel)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, path)

    def set_cpu_psi(self, avg10):
        self._atomic("pressure/cpu", f"some avg10={avg10:.2f} avg60=0.00 avg300=0.00 total=1\n"
                                     "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")

    def set_mem(self, full10, avail_frac):
        self._atomic("pressure/memory", f"some avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
                                        f"full avg10={full10:.2f} avg60=0.00 avg300=0.00 total=0\n")
        total = 16_000_000
        self._atomic("meminfo", f"MemTotal:       {total} kB\nMemFree:        1000 kB\n"
                                f"MemAvailable:   {int(total * avail_frac)} kB\n")

    def _write_stat(self):
        lines = ["cpu  0 0 0 0 0 0 0 0 0 0"]
        for c, (total, idle) in self.counters.items():
            busy = total - idle
            lines.append(f"cpu{c} {busy} 0 0 {idle} 0 0 0 0 0 0")
        self._atomic("stat", "\n".join(lines) + "\n")

    def _tick(self):
        while not self._stop.wait(0.02):
            for c in self.counters:
                self.counters[c][0] += 100
                self.counters[c][1] += int(round(100 * (1 - self.busy[c])))
            self._write_stat()

    def __enter__(self):
        self._thread = threading.Thread(target=self._tick, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()

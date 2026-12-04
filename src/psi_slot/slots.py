"""Daemonless slot pool on flock(2).

A slot is an exclusive flock on <state>/slot-<i>.lock. The kernel drops the lock when the last process holding the
open file closes it, so a crashed holder frees its slot by itself. The JSON inside a lock file is metadata only:
a file whose lock is free is a free slot, whatever it says.
"""

import errno
import fcntl
import glob
import json
import os
import random
import tempfile
import time
from dataclasses import dataclass

MODEL = "model.lock"


class SetupError(Exception):
    """The slot pool cannot be used; `run` fails closed on this."""


def state_dir():
    if os.environ.get("PSI_SLOT_DIR"):
        return os.environ["PSI_SLOT_DIR"]
    if os.environ.get("XDG_RUNTIME_DIR"):
        return os.path.join(os.environ["XDG_RUNTIME_DIR"], "psi-slot")
    return os.path.join(tempfile.gettempdir(), f"psi-slot-{os.getuid()}")


def ensure_dir(path):
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except OSError as e:
        raise SetupError(f"state dir {path}: {e.strerror}") from e
    if not os.path.isdir(path) or not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        raise SetupError(f"state dir {path}: not a writable directory")
    return path


def slot_path(d, i):
    return os.path.join(d, f"slot-{i}.lock")


def try_lock(path):
    """Exclusive non-blocking lock. Returns the fd, None when held elsewhere; SetupError on any other failure."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as e:
        raise SetupError(f"{path}: {e.strerror}") from e
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except OSError as e:
        os.close(fd)
        if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None
        raise SetupError(f"{path}: flock: {e.strerror}") from e


@dataclass
class Held:
    fd: int
    path: str
    name: str

    def write_meta(self, meta):
        data = json.dumps(meta, sort_keys=True).encode()
        os.ftruncate(self.fd, 0)
        os.pwrite(self.fd, data, 0)

    def release(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def acquire(d, slots, model=False, on_wait=None, cap=0.5):
    """Block until a slot (or the model lock) is held. Polls with capped backoff and jitter."""
    if model:
        candidates = [(os.path.join(d, MODEL), "model")]
    else:
        candidates = [(slot_path(d, i), f"slot-{i}") for i in range(slots)]
    delay, waited = 0.05, False
    while True:
        for path, name in candidates:
            fd = try_lock(path)
            if fd is not None:
                return Held(fd, path, name)
        if not waited and on_wait:
            on_wait()
        waited = True
        time.sleep(delay * random.uniform(0.75, 1.25))
        delay = min(cap, delay * 2)


def read_meta(path):
    try:
        with open(path) as f:
            text = f.read()
        return json.loads(text) if text.strip() else {}
    except (OSError, ValueError):
        return {}


def holders(d):
    """Every slot file in d: held ones with their metadata, free ones as free.

    A free slot that still carries metadata is stale; its content is truncated while the probe holds the lock.
    """
    out = []
    if not os.path.isdir(d):
        return out
    paths = sorted(glob.glob(os.path.join(d, "slot-*.lock")), key=_slot_key) + glob.glob(os.path.join(d, MODEL))
    for path in paths:
        name = os.path.basename(path)[: -len(".lock")]
        try:
            fd = try_lock(path)
        except SetupError:
            continue
        if fd is None:
            out.append({"slot": name, "held": True, **read_meta(path)})
            continue
        stale = os.fstat(fd).st_size > 0
        if stale:
            os.ftruncate(fd, 0)
        os.close(fd)
        out.append({"slot": name, "held": False, "stale_cleared": stale})
    return out


def _slot_key(path):
    base = os.path.basename(path)
    digits = base[len("slot-"): -len(".lock")]
    return int(digits) if digits.isdigit() else 1 << 30

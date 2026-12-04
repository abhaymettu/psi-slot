# psi-slot design

Entry point: `src/psi_slot/cli.py` (`psi-slot run | status | check | bench`, also `python3 -m psi_slot`).

## Problem

A host runs two kinds of work. The control plane is small and latency-bound: an editor, an SSH session, an agent orchestrator, a terminal. The data plane is large and throughput-bound: builds, test suites, model evaluation, parallel agent jobs. When the data plane asks for every core, the control plane waits in the run queue behind it.

Two common fixes misfire on Linux:

1. `nice` ranks tasks inside one cgroup (and one autogroup). A job niced to +19 in another cgroup still takes a full share against the control plane.
2. CFS bandwidth control (`CPUQuota=`, `cpu.max`) caps average use, but a throttled group's runnable tasks count as stalled in pressure stall information (PSI). Global `/proc/pressure/cpu` then reads high while cores sit idle. An admission gate that reads PSI alone refuses work exactly when capacity is free.

psi-slot partitions CPUs instead of throttling them, and admits work on a joint signal that a quota cannot fake.

## Mechanisms

- **Control plane vs data plane.** The host's allowed CPUs split into a reserved set (control plane) and a data set. Every command psi-slot runs is pinned to the data set with `sched_setaffinity(2)` before `exec`. Affinity is inherited by every child process and thread, so a job that ignores thread-count hints still cannot leave the data set.
- **Bounded concurrency.** At most N commands hold a slot at once. A slot is an exclusive `flock(2)` on `slot-<i>.lock` in the state directory. No daemon. The kernel drops the lock when the last holder of the open file closes it, so a crashed run frees its slot without cleanup.
- **Admission control.** After a slot is held, the run starts only when the host is not saturated (Linux: joint CPU PSI and data-CPU busy; macOS: memory pressure).
- **Backpressure.** A braked run waits with capped exponential backoff and jitter, then re-reads the signal. Waiting runs hold no CPU.

## Partition

- Universe: the CPUs the calling process may use (`os.sched_getaffinity(0)`), so containers and outer fences are respected.
- Default reserve: the lowest 1 CPU of the universe when it has at most 5 CPUs, the lowest 2 when it has 6 or more. `--reserve-cpus LIST` (for example `0-1,4`, or `none`) overrides; IDs outside the universe are ignored.
- Data set: universe minus reserve. When the data set would be empty (a 1-CPU host), the fence is off and status says why.
- macOS has no `sched_setaffinity`. The fence is reported as unavailable; the partition still sizes thread pools.

## Slots

- State directory: `$PSI_SLOT_DIR`, else `$XDG_RUNTIME_DIR/psi-slot`, else `<tmp>/psi-slot-<uid>`. Created mode 0700.
- Pool size: `--slots N`, else `$PSI_SLOT_SLOTS`, else `max(1, len(data) // 3)`.
- Acquire: try `flock(LOCK_EX | LOCK_NB)` on each slot file in order; when all are busy, sleep and retry. The slot wait starts at 0.05 s, doubles to a 0.5 s cap, each sleep scaled by a uniform factor in [0.75, 1.25]. The holder writes JSON metadata into the lock file (label, supervisor pid, child pid, start time, cores, slot name, data CPUs).
- Label: `--label NAME`, else the base name of the command's first word.
- Inheritance: the lock descriptor is passed to the command. A slot is free only when the supervisor and every process holding that descriptor are gone. Killing the supervisor alone never silently frees capacity that is still in use.
- Stale metadata: a slot file whose lock is free is free, whatever its JSON says. `status` probes each lock with `LOCK_NB`, reports free slots as free, and truncates their stale JSON.
- Setup errors fail closed: when the state directory cannot be created or a lock call fails with anything but "would block", `run` exits 75 and never starts the command.
- `--model`: takes the exclusive `model.lock` instead of a compute slot. At most one `--model` command (a local model server) runs at a time; it is still fenced and supervised. Long-lived servers do not occupy compute slots.

## Nested runs

The command's environment carries `PSI_SLOT_HELD=1`. A `psi-slot run` that sees it acquires no slot, applies no brake and no new fence, and runs the command under the same supervisor rules. Without this, `psi-slot run -- make` where `make` calls `psi-slot run` deadlocks on a 1-slot pool.

## Thread-pool sizing

`cores = max(1, len(data) // slots)`. The command gets `PSI_SLOT_CORES=cores`, `PSI_SLOT_HELD=1`, `PSI_SLOT_LABEL`, and, only where the caller has not set them, `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, `NUMEXPR_NUM_THREADS`, `RAYON_NUM_THREADS` set to `cores`. The fence is the hard bound; the variables only make pools fit it.

## Admission signal

Linux, read in this order:

1. CPU: `some avg10` from `/proc/pressure/cpu` (`P`). When `P <= psi_max` (default 40), CPU admits without sampling.
2. Otherwise busy fraction `B` over the data CPUs only, from two reads of the per-CPU lines of `/proc/stat` (`window`, default 1 s): `B = 1 - (idle + iowait delta) / (total delta)`, summed over data CPUs. CPU brakes iff `P > psi_max AND B >= busy_min` (default 0.90).
3. Memory: brakes iff `/proc/pressure/memory` `full avg10 > mem_full_max` (default 10) or `MemAvailable / MemTotal < mem_floor` (default 0.05).

Why the joint rule: a CFS-throttled group raises `P` while its cores idle, so `B` stays low and the gate admits. Real saturation of the data set raises both. Busy is measured over the data set only, because work admitted there cannot run on the reserved CPUs; load on the reserve says nothing about room in the data set.

macOS: brakes iff `sysctl kern.memorystatus_vm_pressure_level` is 4 (critical) or the free percentage from `memory_pressure -Q` is below `mac_free_min` (default 10). `sysctl vm.swapusage` is reported, not gated (macOS swaps early by design).

Missing or unparsable signals fail open: the verdict is `admit` with reason `unavailable: <signal>`. The slot bound still holds, so a broken probe never removes the concurrency limit and never deadlocks work. Thresholds come from `PSI_SLOT_PSI_MAX`, `PSI_SLOT_BUSY_MIN`, `PSI_SLOT_MEM_FULL_MAX`, `PSI_SLOT_MEM_FLOOR`, `PSI_SLOT_MAC_FREE_MIN`. `PSI_SLOT_PROC` points the Linux readers at another procfs root (tests).

Brake loop (the slot is already held; the brake runs after it): backoff starts at 0.5 s, doubles to a 10 s cap, each sleep scaled by a uniform factor in [0.75, 1.25]. A run braked for `PSI_SLOT_BRAKE_MAX_S` (default 600) starts anyway and prints one line saying so (aging, so outside load cannot starve a job forever). `check` exits 0 on admit, 2 on brake.

## Supervisor

`run` starts the command in a new session (its own process group) with `preexec`: affinity to the data set (Linux), `nice(+10)`, and on Linux `PR_SET_PDEATHSIG=SIGKILL`. On Linux the supervisor is a child subreaper (`PR_SET_CHILD_SUBREAPER`), so descendants that call `setsid` and lose their parent are re-parented to it.

Teardown, on `--max-s` expiry, on SIGINT/SIGTERM to the supervisor, and after the command exits: SIGTERM to the process group and every live descendant, wait up to `PSI_SLOT_GRACE_S` (default 5), then SIGKILL the rest, then reap. Nothing the run started outlives it. Exit code: the command's, 124 on timeout, 128+n when killed by signal n.

Limit, stated: if the supervisor itself is SIGKILLed, the direct child dies by PDEATHSIG; any grandchildren keep running and keep the slot descriptor, so the slot stays held until they exit.

## Bench

`psi-slot bench [--out FILE] [--seconds S] [--reps R]` writes JSON and a Markdown table beside it. Every number below is computed by the bench from its own measurements in the same run.

Arms, each `S` seconds (default 3), repeated `R` times (default 3), all with the same latency probe. Each rep runs the arms in order baseline, unfenced, quota, quota-tight, fenced, with 1 s between arms, so slow drift in background load spreads over all arms.

- `baseline`: no load.
- `unfenced`: `H = 2 x len(universe)` busy-loop worker processes at nice 0, unpinned. Twice the CPU count models a swarm whose pools are sized past the machine (`make -j$((2 * nproc))`, `--workers` above the core count), and it makes a quota throttle (demand above the quota).
- `quota`: the same workers inside a transient scope with `CPUQuota = len(data) x 100%` (`systemd-run --user --scope`, else `sudo -n systemd-run --scope --uid`), the like-for-like alternative to the fence. Both quota arms are skipped with a reason when neither launcher works.
- `quota-tight`: `len(data)` workers in a transient scope with `CPUQuota=100%`: one job whose workers outnumber its quota, the shape that produces pressure with idle cores. This is the false-brake arm.
- `fenced`: the same `2 x len(universe)` workers pinned to the data set with `sched_setaffinity`, as `psi-slot run` pins them.

Workers run at nice 0 in every arm so the arms differ only in placement mechanism, and so the comparison models peers in other cgroups, where nice does not apply. When `systemd-run --scope` works, the swarm runs in its own transient scope in every arm (a sibling of the bench's own cgroup, under the same parent slice, default weight), so the probe and the swarm always sit in separate cgroups; otherwise the swarm shares the bench's cgroup in every arm and the quota arm is skipped. The JSON records which placement ran.

Per arm, from that arm's window only:

- Control-plane wake latency: an unpinned probe process at nice 0 (its own process, so no interpreter lock is shared with the bench) sleeps 1 ms repeatedly; latency = measured sleep minus 1 ms. p50, p95, p99 (nearest rank), max, in ms.
- Spawn latency: the same probe times `posix_spawn` plus `waitpid` of `true` (from PATH, else `/bin/true`) every 100 ms, wall clock. p50, p99 in ms.
- PSI share: delta of `/proc/pressure/cpu` `some total` over the window, divided by window length (exact stall fraction, the un-lagged form of `avg10`).
- Idle cores: idle+iowait delta over all universe CPUs from `/proc/stat`, in cores.
- Data busy: busy fraction over the data CPUs from `/proc/stat`.
- Throttled share (quota arms): delta of `nr_throttled` over delta of `nr_periods` in the scope's `cpu.stat` across the window; it shows whether the quota engaged.
- Worker throughput: loop iterations summed over all workers, divided by the swarm's run time (window plus 1.5 s of warm-up and tail, identical in every arm).
- Gate verdicts on the window: `psi_only` brakes iff PSI share > `psi_max`; `joint` brakes iff PSI share > `psi_max` and data busy >= `busy_min`.

Derived results. Per-arm values are medians across reps; every derived value below compares those medians.

- `vacuous_guard`: true iff the unfenced median p99 wake latency is at least 2x the baseline median p99 and at least 1 ms above it. When false, unfenced load did not degrade the probe (on an otherwise idle host, equal cgroup weights can already protect a light task) and `unfenced_over_fenced_p99` is not written.
- `unfenced_over_fenced_p99`: unfenced median p99 divided by fenced median p99 (above 1 means the fence helped).
- `fenced_throughput_share`: fenced median worker throughput divided by unfenced (the price of the reserve).
- Brake counts: per arm, how many reps `psi_only` and `joint` brake, and how many of those are false. A false brake is a brake in a rep whose data CPUs hold at least 0.5 idle cores between them (`idle + iowait` over the data CPUs from `/proc/stat`): admitted work runs on the data CPUs, so idle capacity there means the brake turned away work that had room.
- `nested`: wall time of `psi-slot run --slots 1 -- psi-slot run --slots 1 -- true`; must finish under 10 s.
- `stale_recovery`: a holder of a 1-slot pool runs `sleep 30`; once a second `run` is waiting, the holder's supervisor and the command's process group are SIGKILLed together; the result is the time from the kill to the waiting run's command start.

The `nested` and `stale_recovery` runs set `PSI_SLOT_PSI_MAX=101` so they time slot mechanics, not the CPU brake (which the arms measure).

What must not happen: `unfenced_over_fenced_p99` written while `vacuous_guard` is false; numbers mixed across arms or runs; host names, user names or filesystem paths in the output. The JSON `meta` holds only: psi-slot version, platform, kernel release, machine type, Python version, CPU count, reserve and data CPU lists, worker count, window, reps, swarm placement, thresholds, the false-brake idle bar, background CPU `avg10` read before the first arm, and a UTC timestamp.

## Not built

- cgroup `cpuset` / `AllowedCPUs`: needs root or delegation of the `cpuset` controller; affinity gives the same CPU fence unprivileged.
- A daemon or queue service: `flock` plus polling is enough at agent-job scale (seconds per job, not microseconds).
- Per-slot disjoint CPU subsets: slots share the data set so it stays work-conserving.
- IO and GPU admission.
- Windows.

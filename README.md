# psi-slot

Keep build, test and agent swarms off the CPUs your editor, SSH session and orchestrator need. One command wraps the heavy job: it waits for a slot, waits out real saturation, then runs pinned to the data-plane CPUs with its whole process tree bounded by a deadline.

Linux and macOS. Python 3.10+, standard library only, no daemon.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-dark.svg">
  <img alt="A command passes the slot pool and the admission gate, then runs pinned to data CPUs 2 to 7 while CPUs 0 and 1 stay reserved for the control plane" src="docs/architecture-light.svg">
</picture>

## Why

- **`nice` does not cross cgroups.** A job at nice 19 in another cgroup (or another autogroup) still takes a full share against your shell.
- **`CPUQuota` fakes saturation.** CFS bandwidth control throttles a group by leaving its runnable tasks off-CPU. PSI counts them as stalled, so `/proc/pressure/cpu` reads high while cores sit idle. A gate that trusts PSI alone turns work away exactly when there is room.

psi-slot fences instead of throttling, and admits on a signal a quota cannot fake.

## Use

```sh
pip install git+https://github.com/abhaymettu/psi-slot
psi-slot run -- make -j"$(nproc)"
psi-slot run --slots 2 --max-s 3600 --label eval -- python eval.py
psi-slot run --model -- llama-server -m model.gguf   # one model server at a time
psi-slot status                                      # holders, partition, pressure, verdict
psi-slot check && start-next-job                     # exit 0 admit, 2 brake
```

Inside a slot, size pools from `$PSI_SLOT_CORES`. `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`, `NUMEXPR_NUM_THREADS` and `RAYON_NUM_THREADS` default to it.

## How it works

- **Partition.** CPUs the caller may use split into a reserve (lowest 1 CPU up to 5 CPUs, lowest 2 from 6) and a data set. `--reserve-cpus 0-1` overrides.
- **Fence.** The command gets `sched_setaffinity(data)` and `nice +10` before `exec`. Every child and thread inherits both, so `--workers 64` oversubscribes the data CPUs, never the reserve.
- **Slots.** At most N runs hold `flock` on `slot-<i>.lock`. The lock descriptor is inherited by the command, so a crash frees the slot and a live orphan keeps it held. Nested runs (`PSI_SLOT_HELD=1`) take no second slot, so `make` calling `psi-slot` cannot deadlock.
- **Admission.** After the slot: brake while `PSI some avg10 > 40` **and** the data CPUs are at least 90% busy, or memory is stalled or nearly exhausted. Capped backoff with jitter; after 600 s the run starts anyway. On macOS: kernel memory pressure level and `memory_pressure` free percentage.
- **Supervisor.** Own process group, child subreaper on Linux, `--max-s` deadline. Teardown sends SIGTERM to the group and every descendant (including ones that called `setsid`), waits 5 s, then SIGKILL. Exit 124 on timeout.

Missing signals fail open, since slots still bound concurrency. Setup errors fail closed: exit 75, command not started.

## Measured

`psi-slot bench` compares one latency probe (1 ms sleeps, unpinned, nice 0) across five arms: no load; `2 x nproc` busy workers unpinned; the same workers under `CPUQuota` sized to the data CPUs; `len(data)` workers under `CPUQuota=100%`; and the same workers fenced. It reports wake-latency percentiles, spawn latency, exact PSI stall share per window, idle cores, data-CPU busy, quota throttling, worker throughput, and how often a PSI-only rule and the joint rule would have braked with idle data CPUs. Every number comes from the run's own windows; the comparison is withheld unless the unfenced arm degrades p99 latency at least 2x over baseline.

GitHub `ubuntu-latest` runner, 4 vCPU, kernel 7.0.0-1020-azure, control CPU 0, data CPUs 1-3, 8 workers (quota-tight: 3), 3 s windows, median of 5 reps:

| Arm | wake p99 ms | spawn p99 ms | PSI some % | idle cores | data busy | throughput vs unfenced | PSI-only false brakes | joint false brakes |
|---|---|---|---|---|---|---|---|---|
| baseline | 0.06 | 0.86 | 0 | 3.97 | 0.01 | n/a | 0/5 | 0/5 |
| unfenced | 0.06 | 2.25 | 84 | 0.00 | 1.00 | 1.00 | 0/5 | 0/5 |
| quota | 1.82 | 2.74 | 84 | 0.96 | 0.76 | 0.75 | 5/5 | 0/5 |
| quota-tight | 0.07 | 0.85 | 65 | 2.96 | 0.33 | 0.32 | 5/5 | 0/5 |
| fenced | 0.07 | 2.83 | 70 | 0.98 | 1.00 | 1.00 | 0/5 | 0/5 |

- **Quota hurts the control plane.** Sized to the data CPUs, `CPUQuota` lets the swarm burst across all 4 CPUs until it is throttled every period: p99 wake latency goes from 0.06 ms to 1.82 ms, and 1 core sits idle on average.
- **Quota fakes saturation.** Both quota arms read 65% to 84% PSI with idle capacity. A PSI-only gate brakes in every rep; the joint rule brakes in none.
- **What the fence costs depends on the machine.** On this runner the fenced swarm kept 0.998 of unfenced throughput, a historical result from December 4. On two clean 4 vCPU machines on December 22 it kept 0.725 and 0.704, and the unpinned probe's p99 fell 16.16x and 2.27x. Plan for losing about the share of cores you reserve. [Per-arm tables](benchmarks/results-linux-4cpu-clean-20261222.md).
- **Real saturation still brakes the joint rule** in every unfenced and fenced rep.
- **Equal cgroup weights already protect a 1 ms sleeper on an idle host**, so the unfenced arm stays at baseline and the bench withholds the fence-versus-unfenced latency ratio. The fence earns its keep where weights do not hold: heavy work in the same cgroup as the shell, weight inversions, and parent quotas. A busy 8 vCPU shared host is recorded in [`benchmarks/`](benchmarks/) too.

CI reruns the bench on every push.

## Verification

- 75 claims split from [`DESIGN.md`](DESIGN.md) by a reviewer from another model family, each tied to a test: [`docs/CLAIMS.md`](docs/CLAIMS.md).
- `python -m pytest -q`: partition, admission truth tables at their boundaries, fail-open and fail-closed paths, affinity of child, thread, grandchild and great-grandchild, `flock` concurrency, crash recovery, nested runs, model-lock exclusion, teardown with a SIGTERM-ignoring child and a daemonized escaper, and macOS parsers on captured `memory_pressure` and `sysctl` output.
- `python tests/mutate.py`: 25 hand mutants (the gate's AND turned to OR, each boundary flipped, busy measured over all CPUs, the fence aimed at the reserve, the subreaper or the SIGKILL escalation removed, a shared lock in place of an exclusive one, and more). The unmutated suite must pass first; every mutant must fail it.
- CI: `ubuntu-latest` (Python 3.10, 3.12) and `macos-latest`, live bench claims on Linux.

## Limits

- The fence protects the reserve only from work that goes through psi-slot. Unfenced neighbors still land there.
- macOS has no CPU affinity API; there psi-slot bounds slots, sizes pools, and brakes on memory pressure.
- If the supervisor itself is SIGKILLed, its direct child dies (Linux `PDEATHSIG`); grandchildren keep running and keep the slot held until they exit.

## References

1. Linux kernel, [PSI: Pressure Stall Information](https://docs.kernel.org/accounting/psi.html).
2. Linux kernel, [CFS Bandwidth Control](https://docs.kernel.org/scheduler/sched-bwc.html).
3. Linux kernel, [Control Group v2](https://docs.kernel.org/admin-guide/cgroup-v2.html), `cpu.max` and `cpu.stat`.
4. `sched_setaffinity(2)`, `flock(2)`, `prctl(2)` (`PR_SET_CHILD_SUBREAPER`, `PR_SET_PDEATHSIG`).
5. macOS `memory_pressure(1)`.

## License

MIT

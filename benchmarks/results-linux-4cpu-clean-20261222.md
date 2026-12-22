# psi-slot bench on two clean 4 vCPU machines, 22 December 2026

psi-slot 0.1.0 at commit `0684bf6`, Linux 7.0.0-38-generic. Rented machines started for this run, with nothing else on them.

```sh
psi-slot bench --seconds 3 --reps 3
```

Neither machine had `systemd-run`, so both quota arms were skipped. The quota result (PSI-only 5/5 false brakes, joint rule 0/5) was not repeated here. Values are medians of 3 repetitions as the benchmark printed them. Only the machine names are left out.

## Dedicated cores

Control CPUs 0, data CPUs 1-3. 8 busy-loop workers in the unfenced, quota (CPUQuota 300%) and fenced arms; quota-tight runs 3 workers at CPUQuota 100%. 3.0 s windows, 3 reps, medians shown. Swarm placement: same cgroup (no systemd-run). Thresholds: PSI 40%, data busy 0.9.

| Arm | wake p50 ms | wake p99 ms | wake max ms | spawn p99 ms | PSI some % | idle cores | data idle | data busy | throttled | worker iters/s | psi-only brakes (false) | joint brakes (false) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline | 0.06 | 0.09 | 4.38 | 2.98 | 0.2 | 3.95 | 2.96 | 0.01 | n/a | n/a | 0/3 (0) | 0/3 (0) |
| unfenced | 0.05 | 1.95 | 4.78 | 7.02 | 80.5 | 0.00 | 0.00 | 1.00 | n/a | 27,904,730 | 3/3 (0) | 3/3 (0) |
| fenced | 0.06 | 0.12 | 2.00 | 1.25 | 94.3 | 0.95 | 0.00 | 1.00 | n/a | 20,238,081 | 3/3 (0) | 3/3 (0) |
| quota | skipped: no systemd-run | | | | | | | | | | | |
| quota-tight | skipped: no systemd-run | | | | | | | | | | | |

Vacuous guard (unfenced p99 >= 2x baseline and +1 ms): True.
Unfenced p99 over fenced p99: 16.16x.
Fenced worker throughput as a share of unfenced: 0.725.
Nested run, 1-slot pool: 0.384 s, completed True.
Stale slot recovery after SIGKILL: 0.067 s.

## Shared cores

Control CPUs 0, data CPUs 1-3. 8 busy-loop workers in the unfenced, quota (CPUQuota 300%) and fenced arms; quota-tight runs 3 workers at CPUQuota 100%. 3.0 s windows, 3 reps, medians shown. Swarm placement: same cgroup (no systemd-run). Thresholds: PSI 40%, data busy 0.9.

| Arm | wake p50 ms | wake p99 ms | wake max ms | spawn p99 ms | PSI some % | idle cores | data idle | data busy | throttled | worker iters/s | psi-only brakes (false) | joint brakes (false) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline | 0.06 | 0.09 | 1.87 | 2.24 | 0.3 | 3.96 | 2.97 | 0.01 | n/a | n/a | 0/3 (0) | 0/3 (0) |
| unfenced | 0.05 | 1.94 | 5.91 | 5.67 | 81.2 | 0.00 | 0.00 | 1.00 | n/a | 28,155,356 | 3/3 (0) | 3/3 (0) |
| fenced | 0.06 | 0.86 | 3.75 | 0.71 | 94.1 | 0.93 | 0.00 | 1.00 | n/a | 19,826,853 | 3/3 (0) | 3/3 (0) |
| quota | skipped: no systemd-run | | | | | | | | | | | |
| quota-tight | skipped: no systemd-run | | | | | | | | | | | |

Vacuous guard (unfenced p99 >= 2x baseline and +1 ms): True.
Unfenced p99 over fenced p99: 2.27x.
Fenced worker throughput as a share of unfenced: 0.704.
Nested run, 1-slot pool: 0.409 s, completed True.
Stale slot recovery after SIGKILL: 0.057 s.

## Read beside the CI runner

| Machine | Fenced / unfenced iterations per second | Share | Guard met | p99, unfenced / fenced |
|---|---|---|---|---|
| GitHub runner, 4 vCPU, 5 reps | 21,210,749 / 21,257,678 | 0.998 | no | withheld |
| Dedicated cores, 3 reps | 20,238,081 / 27,904,730 | 0.725 | yes | 16.16x |
| Shared cores, 3 reps | 19,826,853 / 28,155,356 | 0.704 | yes | 2.27x |

The ratios come from unrounded times. These are different machines, kernels, swarm placements and repetition counts, so the table does not say how much of the lost throughput is the reserved core.

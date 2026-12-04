# psi-slot bench, linux 6.8.0-151-generic, 8 CPUs

Control CPUs 0-1, data CPUs 2-7. 16 busy-loop workers in the unfenced, quota (CPUQuota 600%) and fenced arms; quota-tight runs 6 workers at CPUQuota 100%. 3.0 s windows, 5 reps, medians shown. Swarm placement: user scope. Thresholds: PSI 40%, data busy 0.9.

| Arm | wake p50 ms | wake p99 ms | wake max ms | spawn p99 ms | PSI some % | idle cores | data idle | data busy | throttled | worker iters/s | psi-only brakes (false) | joint brakes (false) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline | 0.09 | 0.93 | 6.98 | 5.61 | 17.7 | 1.07 | 0.57 | 0.91 | n/a | n/a | 1/5 (1) | 0/5 (0) |
| unfenced | 0.08 | 3.55 | 11.27 | 28.16 | 73.9 | 0.01 | 0.00 | 1.00 | n/a | 27,109,791 | 5/5 (0) | 5/5 (0) |
| quota | 0.08 | 2.95 | 5.53 | 10.75 | 72.9 | 0.01 | 0.01 | 1.00 | 0.00 | 27,595,850 | 5/5 (0) | 5/5 (0) |
| quota-tight | 0.09 | 1.94 | 7.13 | 5.44 | 73.1 | 0.31 | 0.16 | 0.97 | 1.00 | 5,401,345 | 5/5 (0) | 5/5 (0) |
| fenced | 0.08 | 2.99 | 11.35 | 15.81 | 75.5 | 0.02 | 0.00 | 1.00 | n/a | 23,134,303 | 5/5 (0) | 5/5 (0) |

Vacuous guard (unfenced p99 >= 2x baseline and +1 ms): True.
Unfenced p99 over fenced p99: 1.19x.
Fenced worker throughput as a share of unfenced: 0.853.
Nested run, 1-slot pool: 0.322 s, completed True.
Stale slot recovery after SIGKILL: 0.378 s.

A false brake is a brake while the data CPUs hold at least 0.5 idle cores.

# psi-slot bench, linux 7.0.0-1020-azure, 4 CPUs

Control CPUs 0, data CPUs 1-3. 8 busy-loop workers in the unfenced, quota (CPUQuota 300%) and fenced arms; quota-tight runs 3 workers at CPUQuota 100%. 3.0 s windows, 5 reps, medians shown. Swarm placement: user scope. Thresholds: PSI 40%, data busy 0.9.

| Arm | wake p50 ms | wake p99 ms | wake max ms | spawn p99 ms | PSI some % | idle cores | data idle | data busy | throttled | worker iters/s | psi-only brakes (false) | joint brakes (false) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline | 0.06 | 0.06 | 0.12 | 0.86 | 0.2 | 3.97 | 2.98 | 0.01 | n/a | n/a | 0/5 (0) | 0/5 (0) |
| unfenced | 0.06 | 0.06 | 2.10 | 2.25 | 84.5 | 0.00 | 0.00 | 1.00 | n/a | 21,257,678 | 5/5 (0) | 5/5 (0) |
| quota | 0.06 | 1.82 | 2.79 | 2.74 | 84.1 | 0.96 | 0.73 | 0.76 | 1.00 | 15,944,500 | 5/5 (5) | 0/5 (0) |
| quota-tight | 0.06 | 0.07 | 1.92 | 0.85 | 65.3 | 2.96 | 2.01 | 0.33 | 1.00 | 6,850,638 | 5/5 (5) | 0/5 (0) |
| fenced | 0.06 | 0.07 | 2.63 | 2.83 | 69.9 | 0.98 | 0.00 | 1.00 | n/a | 21,210,749 | 5/5 (0) | 5/5 (0) |

Vacuous guard (unfenced p99 >= 2x baseline and +1 ms): False.
Fenced worker throughput as a share of unfenced: 0.998.
Nested run, 1-slot pool: 0.123 s, completed True.
Stale slot recovery after SIGKILL: 0.052 s.

A false brake is a brake while the data CPUs hold at least 0.5 idle cores.

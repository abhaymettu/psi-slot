# AGENTS.md

psi-slot runs data-plane commands (builds, test suites, model jobs) in a bounded slot pool, pinned off the control-plane CPUs, and admits them on a joint CPU-pressure and data-CPU-busy signal. Standard-library Python 3.10+, Linux and macOS, no runtime dependencies.

## Layout

| Path | Role |
|---|---|
| `DESIGN.md` | The contract: partition, slots, admission rule, supervisor, bench. Read first. |
| `docs/CLAIMS.md` | Claim IDs (`C1`...) and the tests that check each one. |
| `src/psi_slot/partition.py` | Control/data CPU split, CPU-list parsing, pool sizing. |
| `src/psi_slot/pressure.py` | PSI, `/proc/stat`, meminfo and macOS readers; the pure brake rules; `assess()`. |
| `src/psi_slot/slots.py` | `flock` slot pool, model lock, metadata, stale-slot probe. |
| `src/psi_slot/run.py` | Supervisor: preexec fence, child env, subreaper, timeout, teardown. |
| `src/psi_slot/cli.py` | `run`, `status`, `check`, `bench` (entry point). |
| `src/psi_slot/bench.py` | Benchmark arms and the Markdown/JSON report. |
| `tests/mutate.py` | Hand mutants; each must fail the claim tests. |
| `benchmarks/` | Recorded `psi-slot bench` output. Regenerate, never hand-edit. |

## Commands

```sh
python -m pip install pytest .
python -m pytest -q                       # unit + process tests, about 30 s
PSI_SLOT_LIVE=1 python -m pytest -q       # also the live bench claims (Linux, loads every CPU for about 20 s)
python tests/mutate.py --workers 2        # baseline must be green, then every mutant must be killed
psi-slot bench --out benchmarks/results-linux.json
```

## Rules for changes

- No runtime dependencies. `pytest` is the only test dependency.
- A change to a claimed behavior updates `DESIGN.md`, the claim's test (which names the claim ID), and its mutant in `tests/mutate.py` together.
- Tests stay hermetic: `tests/conftest.py` sets `PSI_SLOT_PSI_MAX=101` so host load never brakes a mechanics test; brake tests use the fake procfs root (`PSI_SLOT_PROC`).
- Setup errors fail closed (exit 75, command not started). Missing pressure signals fail open. Keep both directions.
- Nothing the run starts may outlive it; any new spawn path goes through `supervise()`.
- Bench output carries no host name, user name or path (`C68` test).
- Keep test parallelism at 2 workers or fewer; the live bench saturates the machine on purpose.

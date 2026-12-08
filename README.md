> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# charter_bus_ab

Enterprise charter bus commute line orthogonal A/B bucketing and morning-peak delay fault-breaker backend (`Python 3.11` standard library only, zero external runtime dependencies).

## Architecture Overview

`charter_bus_ab` provides deterministic experiment traffic splitting, mutually exclusive corridor arbitration, morning-peak delay & full-load miss guardrails, and tamper-evident audit receipts across 8 isolated submodules:

1. `shuttle_req_router`: Parses campus shuttle dispatch requests (stop density, tidal direction, coach seats, metro hub) and performs salted SHA-256 bucketing with strict single-vs-batch invariance.
2. `route_ortho_matrix`: Compiles orthogonal layers, validates UTC half-open `[start, end)` experiment windows, resolves mutex conflicts deterministically independent of input order, allocates integer basis points summing strictly to `10000` via the largest-remainder method, and binds compiled matrices to `config_hash`.
3. `srm_delay_watchdog`: Executes Sample Ratio Mismatch (SRM) chi-square hypothesis tests using pure-stdlib incomplete gamma functions alongside Welford single-pass online mean/variance reduction resilient to large constant offsets and zero-variance streams.
4. `ontime_fault_breaker`: Runs a morning-peak delay & full-load miss fault-breaker state machine (`CLOSED` -> `DEGRADED_WARN` -> `OPEN_TRIPPED` -> `ROLLED_BACK`), using max-shifted LogSumExp/Softmax calibration and Helmholtz free-energy thresholds to reject OOD tidal demand.
5. `commute_uplift_eval`: Evaluates per-bucket on-time arrival rate and seat occupancy uplift with Wilson score and Newcombe difference confidence intervals, cleanly separating empty buckets from zero-delay healthy buckets.
6. `bus_exp_registry`: Persists versioned experiment policies and layer definitions in SQLite WAL (`bus_wal_db.py`) using `BEGIN IMMEDIATE` optimistic locking (`expected_version`) and broadcasts `config_hash` cache invalidation to `route_ortho_matrix`, `ontime_fault_breaker`, and `shuttle_ab_ledger`.
7. `shuttle_ab_ledger`: Records SHA-256 hash-chained assignment, guardrail, trip, publish, and rollback receipts, verifies full chain integrity, caches summaries by `config_hash`, and supports atomic `fsync + os.replace` JSON export.
8. `commute_ab_probe`: Executes offline invariant probes covering batch invariance, `10000`-bps conservation, `Decimal` Softmax accuracy, OOD tidal rejection, and empty/zero-delay bucket safety.

## Quick Start

### Run Unit & Integration Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

### Run CLI Subcommands

```bash
PYTHONPATH=src python3 -m charter_bus_ab.cli demo
PYTHONPATH=src python3 -m charter_bus_ab.cli degraded
PYTHONPATH=src python3 -m charter_bus_ab.cli assign --corridor-id north_park --vehicle-seats 45
PYTHONPATH=src python3 -m charter_bus_ab.cli breaker --total-trips 100 --delayed-trips 4 --missed-trips 2
PYTHONPATH=src python3 -m charter_bus_ab.cli eval
```

### Run HTTP JSON API

```bash
PYTHONPATH=src python3 -m charter_bus_ab.server --host 0.0.0.0 --port 8000
```

Or via Docker Compose (mapped to host port `19622`):

```bash
docker compose up --build -d
curl -s http://127.0.0.1:19622/healthz
curl -s http://127.0.0.1:19622/routes
```

## HTTP Endpoints

- `GET /healthz`: Liveness status, active version, `config_hash`, and breaker state
- `GET /routes`: Endpoint catalog
- `POST /api/ab/assign`: Single or batch deterministic orthogonal routing with OOD gate
- `POST /api/ab/guardrail`: SRM chi-square test + Welford variance + breaker threshold evaluation
- `POST /api/ab/trip`: Optimistic-locked fault-breaker trip and optional rollback
- `GET /api/exp/state`: Active experiment snapshot and cache telemetry
- `POST /api/exp/publish`: Publish updated layers/policy under `expected_version` lock
- `POST /api/exp/rollback`: Roll back to a prior revision and invalidate downstream caches
- `POST /api/eval/uplift`: Seat occupancy and on-time uplift CIs + optional offline probe suite
- `GET /api/ledger/chain`: Verified SHA-256 hash-chained ledger entries and snapshot

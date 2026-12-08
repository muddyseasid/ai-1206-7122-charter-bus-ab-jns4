# Design Document — `charter_bus_ab`

## 1. System Architecture & Module Boundaries

`charter_bus_ab` is structured as 8 physically isolated submodules under `src/charter_bus_ab/`, orchestrated by `bus_coordinator.py` and backed by SQLite WAL (`bus_wal_db.py`). Cross-module communication strictly crosses public `contracts.py` and `service.py` facades and forms an acyclic dependency graph (DAG):

- `shuttle_req_router`: Leaf module. Canonicalizes dispatch requests and computes salted SHA-256 basis points (`[0, 10000)`).
- `route_ortho_matrix`: Leaf module. Compiles orthogonal layers, detects strict UTC `[start, end)` overlaps, arbitrates mutex domains order-independently, allocates basis points conserving `10000`, and caches compiled matrices keyed by `config_hash`.
- `srm_delay_watchdog`: Leaf module. Computes exact Pearson chi-square SRM p-values via regularized incomplete gamma and tracks morning-peak delay variance via Welford's single-pass accumulator.
- `ontime_fault_breaker`: Leaf module. Implements the fault-breaker state machine, max-shifted LogSumExp/Softmax risk calibration, Helmholtz free-energy OOD tidal rejection, and `config_hash`-bound policy cache.
- `commute_uplift_eval`: Leaf module. Computes Wilson score and Newcombe difference CIs for seat occupancy and on-time rate while isolating empty buckets from zero-delay buckets.
- `shuttle_ab_ledger`: Persists SHA-256 hash-chained receipts in `bus_wal_db.py`, verifies full-chain hashes, binds summary snapshots to `config_hash`, and performs atomic `fsync + os.replace` JSON export.
- `bus_exp_registry`: Coordinates SQLite WAL `BEGIN IMMEDIATE` optimistic locking across `publish`, `trip_breaker`, and `rollback`, recomputes `config_hash`, and broadcasts cache invalidation to `route_ortho_matrix`, `ontime_fault_breaker`, and `shuttle_ab_ledger`.
- `commute_ab_probe`: Offline invariant verification harness invoking public facades of `shuttle_req_router`, `route_ortho_matrix`, `ontime_fault_breaker`, and `commute_uplift_eval`.

## 2. Numerical Stability & Consistency Guarantees

### 2.1 Batch Invariance
`route_single` and `route_batch` execute identical per-request feature extraction and SHA-256 hashing (`SHA-256(f"{salt}|{unit_key}")[:8] mod 10000`). No batch-level mean/std normalization or shared mutable state participates in routing.

### 2.2 Largest Remainder Basis-Point Conservation
Variant weights are converted to exact quotas `(w_i / sum(w)) * 10000`, floored, and distributed one basis point at a time by descending fractional remainder with deterministic lexicographic tie-breaking on variant name. The resulting half-open intervals `[bps_start, bps_end)` partition `[0, 10000)` with zero gaps and exact sum `10000`.

### 2.3 Shifted LogSumExp, Softmax & Helmholtz Free Energy
Risk logits `z` at temperature `T` are shifted by `m = max(z / T)` before exponentiation so `exp(z_i/T - m) <= 1.0` with at least one term equal to `1.0`. Helmholtz free energy `F(z) = -T * LogSumExp(z / T)` flags flat-negative or anomalous tidal traffic above `free_energy_ood_threshold`.

### 2.4 Welford Online Variance & Zero-Variance Safety
Single-pass updates `delta = x - mean`, `mean += delta / n`, `m2 = max(0.0, m2 + delta * (x - mean))` avoid catastrophic cancellation under large constant offsets (`1e6 + eps`). Standard-error z-scores return explicit status codes when `count < 2` or `sample_variance <= 1e-12`.

## 3. Concurrency, Cache Invalidation & Atomic Persistence

- **Optimistic Locking**: `BusWalDatabase.begin_immediate()` acquires SQLite's `IMMEDIATE` write lock before comparing `expected_version == active_version`, preventing concurrent writers from overwriting newly published or tripped states.
- **Version-Bound Caches**: `route_ortho_matrix`, `ontime_fault_breaker`, and `shuttle_ab_ledger` maintain caches indexed by `config_hash`. Any version transition in `bus_exp_registry` atomically updates `config_hash` and broadcasts `invalidate_cache(new_config_hash)` to all three downstream modules.
- **Atomic Export**: `ShuttleAbLedgerService.export_json_atomic()` writes serialized JSON to a unique sibling temporary file, flushes via `os.fsync(fd)`, and atomically swaps via `os.replace()`.

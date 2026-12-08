# Specification — `charter_bus_ab`

## 1. Data Contracts

### 1.1 Shuttle Dispatch Request (`ShuttleDispatchRequest`)
| Field | Type | Constraints | Description |
|---|---|---|---|
| `dispatch_id` | `string` | `^[A-Za-z0-9_.:-]{2,80}$` | Unique dispatch trip identifier |
| `commuter_id` | `string` | `^[A-Za-z0-9_.:-]{2,80}$` | Commuter or passenger group ID |
| `corridor_id` | `string` | non-empty identifier (lowercased) | Campus shuttle corridor identifier |
| `stop_density_per_km` | `float` | finite, `> 0` | Average pickup stops per kilometer |
| `tidal_direction` | `string` | `inbound_morning` \| `outbound_evening` \| `bidirectional_loop` | Commute directional wave |
| `vehicle_seats` | `int` | `19` \| `33` \| `45` \| `53` | Charter coach seating capacity |
| `metro_hub` | `string` | non-empty identifier (uppercased) | Connecting subway transfer station |
| `departure_slot` | `string` | `HH:MM` 24-hour clock | Scheduled departure time slot |
| `traffic_unit` | `string` | `commuter` \| `dispatch` \| `corridor` | Hashing unit granularity |
| `risk_logits` | `list[float]` | optional finite floats | Multi-mode risk score vector |

### 1.2 Experiment Window & Layer Spec
- `start_utc`, `end_utc`: ISO-8601 strings with explicit timezone offset (`+08:00`, `Z`, etc.), normalized to UTC and evaluated over strict half-open intervals `[start_utc, end_utc)`.
- Overlapping windows inside the same `mutex_domain` raise `WindowConflictError` when `strict_overlap=true`.
- Adjacent windows where `a.end_utc == b.start_utc` do not conflict.
- Priority arbitration sorts active matching candidates by `(-priority, -specificity, experiment_id)`.

### 1.3 Uplift Bucket Observation
| Field | Type | Constraints |
|---|---|---|
| `total_trips` | `int` | `>= 0` |
| `ontime_trips` | `int` | `0 <= ontime_trips <= total_trips` |
| `occupied_seats` | `int` | `>= 0` |
| `total_seats` | `int` | `>= occupied_seats`, `> 0` if `total_trips > 0` |

Bucket status classifications:
- `EMPTY_BUCKET`: `total_trips == 0` or `total_seats == 0`; rates and CIs are `null`, excluded from difference comparisons without zero division.
- `ZERO_DELAY_BUCKET`: `total_trips > 0` and `ontime_trips == total_trips`; valid `delay_rate = 0.0` with non-degenerate Wilson CI.
- `ACTIVE_NOMINAL`: `0 < ontime_trips < total_trips`.

## 2. HTTP API Contract

All request errors, schema violations, negative/invalid numeric inputs, and strict window overlap rejections return **HTTP 400** with `{"error": "...", "code": "INVALID_REQUEST"}`. Optimistic lock version mismatches return **HTTP 409** with `{"error": "...", "code": "STALE_VERSION", "expected_version": ..., "actual_version": ...}`.

### Endpoints
- `GET /healthz` -> `200 {"status": "ok", "service": "charter_bus_ab", "version": int, "config_hash": str, "breaker_state": str}`
- `GET /routes` -> `200 {"routes": [...]}`
- `POST /api/ab/assign` -> `200 {"version": int, "config_hash": str, "breaker_state": str, "count": int, "assignments": [...]}`
- `POST /api/ab/guardrail` -> `200 {"version": int, "config_hash": str, "watchdog": {...}, "breaker": {...}}`
- `POST /api/ab/trip` -> `200 {"tripped": bool, "rolled_back": bool, "evaluation": {...}, "state": {...}}`
- `GET /api/exp/state` -> `200 {"state": {...}, "caches": {...}}`
- `POST /api/exp/publish` -> `200 {"receipt": {...}, "ledger_seq": int}`
- `POST /api/exp/rollback` -> `200 {"receipt": {...}, "ledger_seq": int}`
- `POST /api/eval/uplift` -> `200 {"uplift": {...}, "probe": {...}|null}`
- `GET /api/ledger/chain` -> `200 {"snapshot": {...}, "entries": [...]}`

## 3. CLI Specification

Invocation: `python3 -m charter_bus_ab.cli <subcommand>`
- `demo`: Executes nominal routing, guardrail, uplift, offline probe, and atomic ledger export.
- `degraded`: Executes dirty-data validation (overlapping window rejection, SRM alert, Welford large-offset & zero-variance safety, OOD tidal rejection, breaker trip & rollback, empty bucket isolation).
- `assign`: Routes a JSON file (`--input`) or single request specified by flags.
- `breaker`: Evaluates morning-peak delay and miss counts, optionally tripping & rolling back (`--trip --auto-rollback`).
- `eval`: Computes uplift report and offline probe suite.

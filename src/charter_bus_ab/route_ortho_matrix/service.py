"""Orthogonal route layer matrix compiler, UTC half-open window validator, and priority arbiter."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any, Mapping, Sequence

from charter_bus_ab.route_ortho_matrix.contracts import (
    TOTAL_BASIS_POINTS,
    CompiledExperiment,
    CompiledLayerMatrix,
    ExperimentSpec,
    LayerAssignmentDecision,
    MatrixCacheStats,
    OrthoMatrixError,
    VariantSlice,
    WindowConflict,
    WindowConflictError,
)


def parse_utc_timestamp(raw: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp with explicit offset or Z into normalized UTC datetime."""
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            raise OrthoMatrixError("Timestamp datetime must be timezone-aware")
        return raw.astimezone(timezone.utc)
    if not isinstance(raw, str) or not raw.strip():
        raise OrthoMatrixError("Timestamp must be a non-empty ISO-8601 string")
    text = raw.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise OrthoMatrixError(f"Invalid ISO-8601 timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        raise OrthoMatrixError(f"Timestamp missing timezone offset or Z suffix: {raw!r}")
    return parsed.astimezone(timezone.utc)


def allocate_basis_points_largest_remainder(
    variants: Sequence[tuple[str, float]],
    total_bps: int = TOTAL_BASIS_POINTS,
) -> tuple[VariantSlice, ...]:
    """Allocate integer basis points conserving exact sum == total_bps via Hamilton largest remainder."""
    if not variants:
        raise OrthoMatrixError("Experiment must define at least one variant")
    if total_bps <= 0:
        raise OrthoMatrixError("total_bps must be positive")

    cleaned: list[tuple[str, float]] = []
    seen_names: set[str] = set()
    for name, weight in variants:
        vname = str(name).strip()
        if not vname:
            raise OrthoMatrixError("Variant name cannot be empty")
        if vname in seen_names:
            raise OrthoMatrixError(f"Duplicate variant name: {vname}")
        seen_names.add(vname)
        w = float(weight)
        if not math.isfinite(w) or w < 0.0:
            raise OrthoMatrixError(f"Variant {vname!r} has invalid weight {weight!r}")
        cleaned.append((vname, w))

    weight_sum = sum(w for _, w in cleaned)
    if weight_sum <= 0.0:
        raise OrthoMatrixError("Sum of variant weights must be strictly positive")

    exact_quotas: list[tuple[int, str, float, int, float]] = []
    for idx, (vname, w) in enumerate(cleaned):
        exact = (w / weight_sum) * float(total_bps)
        floored = int(math.floor(exact))
        remainder = exact - floored
        exact_quotas.append((idx, vname, w, floored, remainder))

    remaining = total_bps - sum(item[3] for item in exact_quotas)
    # Deterministic tie-break: largest remainder desc, then variant name asc.
    by_remainder = sorted(
        exact_quotas,
        key=lambda item: (-round(item[4], 12), item[1]),
    )
    extra_map: dict[str, int] = {item[1]: 0 for item in exact_quotas}
    for i in range(remaining):
        extra_map[by_remainder[i % len(by_remainder)][1]] += 1

    slices: list[VariantSlice] = []
    cursor = 0
    for _, vname, w, floored, _ in exact_quotas:
        alloc = floored + extra_map[vname]
        slices.append(
            VariantSlice(
                name=vname,
                weight=w,
                bps_allocation=alloc,
                bps_start=cursor,
                bps_end=cursor + alloc,
            )
        )
        cursor += alloc

    if cursor != total_bps:
        raise OrthoMatrixError(f"Basis point conservation violated: {cursor} != {total_bps}")
    return tuple(slices)


class RouteOrthoMatrixService:
    """Manages orthogonal layers, strict UTC [start, end) windows, and order-independent arbitration."""

    def __init__(self, initial_config_hash: str = "seed-init") -> None:
        self._config_hash = initial_config_hash
        self._cache: dict[tuple[str, str, bool], CompiledLayerMatrix] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    @property
    def config_hash(self) -> str:
        """Current config_hash bound to the layer matrix cache."""
        return self._config_hash

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Clear cached compiled layers when upstream registry transitions config_hash."""
        evicted = len(self._cache)
        self._cache.clear()
        self._config_hash = new_config_hash
        self._invalidations += 1
        return evicted

    def cache_stats(self) -> MatrixCacheStats:
        """Return cache utilization and invalidation telemetry."""
        return MatrixCacheStats(
            config_hash=self._config_hash,
            cached_entries=len(self._cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
        )

    def parse_experiment(self, raw: Mapping[str, Any]) -> ExperimentSpec:
        """Validate and normalize a single experiment definition."""
        exp_id = str(raw.get("experiment_id", "")).strip()
        if not exp_id:
            raise OrthoMatrixError("experiment_id is required")
        mutex_domain = str(raw.get("mutex_domain", "default_domain")).strip() or "default_domain"
        priority = int(raw.get("priority", 0))
        specificity = int(raw.get("specificity", 0))
        start_utc = parse_utc_timestamp(raw.get("start_utc", ""))
        end_utc = parse_utc_timestamp(raw.get("end_utc", ""))
        if start_utc >= end_utc:
            raise OrthoMatrixError(
                f"Experiment {exp_id} requires strict half-open start_utc < end_utc"
            )
        tags_raw = raw.get("corridor_tags", ())
        corridor_tags = tuple(sorted({str(t).strip().lower() for t in tags_raw if str(t).strip()}))
        variants_raw = raw.get("variants", ())
        variants: list[tuple[str, float]] = []
        for item in variants_raw:
            if not isinstance(item, Mapping):
                raise OrthoMatrixError(f"Invalid variant entry in {exp_id}")
            variants.append((str(item.get("name", "")).strip(), float(item.get("weight", 0.0))))
        if not variants:
            raise OrthoMatrixError(f"Experiment {exp_id} has no variants")
        return ExperimentSpec(
            experiment_id=exp_id,
            mutex_domain=mutex_domain,
            priority=priority,
            specificity=specificity,
            start_utc=start_utc,
            end_utc=end_utc,
            corridor_tags=corridor_tags,
            variants=tuple(variants),
        )

    def detect_half_open_overlaps(
        self,
        specs: Sequence[ExperimentSpec],
    ) -> tuple[WindowConflict, ...]:
        """Detect overlapping [start, end) windows within identical mutex domains.

        Adjacent intervals such as [07:00, 08:00) and [08:00, 09:00) satisfy
        max_start == min_end and do NOT count as conflicts.
        """
        by_domain: dict[str, list[ExperimentSpec]] = {}
        for spec in specs:
            by_domain.setdefault(spec.mutex_domain, []).append(spec)

        conflicts: list[WindowConflict] = []
        for domain, items in sorted(by_domain.items()):
            ordered = sorted(items, key=lambda s: (s.start_utc, s.end_utc, s.experiment_id))
            for i in range(len(ordered)):
                for j in range(i + 1, len(ordered)):
                    a, b = ordered[i], ordered[j]
                    # Strict half-open intersection iff max(a.start, b.start) < min(a.end, b.end).
                    max_start = max(a.start_utc, b.start_utc)
                    min_end = min(a.end_utc, b.end_utc)
                    if max_start < min_end:
                        conflicts.append(
                            WindowConflict(
                                mutex_domain=domain,
                                first_experiment_id=a.experiment_id,
                                second_experiment_id=b.experiment_id,
                                overlap_start_utc=max_start.isoformat().replace("+00:00", "Z"),
                                overlap_end_utc=min_end.isoformat().replace("+00:00", "Z"),
                            )
                        )
        return tuple(conflicts)

    def compile_layer(
        self,
        layer_cfg: Mapping[str, Any],
        config_hash: str | None = None,
        strict_overlap: bool = True,
    ) -> tuple[CompiledLayerMatrix, bool]:
        """Compile and cache an orthogonal layer matrix under (config_hash, layer_id, strict_overlap)."""
        effective_hash = config_hash or self._config_hash
        if effective_hash != self._config_hash:
            self.invalidate_cache(effective_hash)

        layer_id = str(layer_cfg.get("layer_id", "")).strip()
        if not layer_id:
            raise OrthoMatrixError("layer_id is required")
        cache_key = (effective_hash, layer_id, bool(strict_overlap))
        if cache_key in self._cache:
            self._hits += 1
            return self._cache[cache_key], True

        self._misses += 1
        layer_type = str(layer_cfg.get("layer_type", "orthogonal")).strip() or "orthogonal"
        salt = str(layer_cfg.get("salt", layer_id)).strip() or layer_id
        raw_exps = layer_cfg.get("experiments", ())
        specs = [self.parse_experiment(item) for item in raw_exps]
        # Canonical deterministic order independent of input ordering.
        specs.sort(key=lambda s: (-s.priority, -s.specificity, s.experiment_id))

        conflicts = self.detect_half_open_overlaps(specs)
        if strict_overlap and conflicts:
            raise WindowConflictError(
                f"Detected {len(conflicts)} overlapping mutex windows in layer {layer_id}",
                conflicts=conflicts,
            )

        compiled_exps = tuple(
            CompiledExperiment(
                spec=spec,
                slices=allocate_basis_points_largest_remainder(spec.variants),
            )
            for spec in specs
        )
        matrix = CompiledLayerMatrix(
            layer_id=layer_id,
            layer_type=layer_type,
            salt=salt,
            config_hash=effective_hash,
            experiments=compiled_exps,
            conflicts=conflicts,
        )
        self._cache[cache_key] = matrix
        return matrix, False

    def assign_layer(
        self,
        layer_cfg: Mapping[str, Any],
        bps: int,
        corridor_id: str,
        at_utc: str | datetime,
        config_hash: str | None = None,
        strict_overlap: bool = True,
    ) -> LayerAssignmentDecision:
        """Assign an entity to the winning active experiment & variant in one layer."""
        now_utc = parse_utc_timestamp(at_utc)
        corridor_norm = corridor_id.strip().lower()
        matrix, cache_hit = self.compile_layer(
            layer_cfg,
            config_hash=config_hash,
            strict_overlap=strict_overlap,
        )

        # Filter active experiments matching strict half-open [start_utc, end_utc) and corridor tag.
        candidates: list[CompiledExperiment] = []
        for cexp in matrix.experiments:
            spec = cexp.spec
            if not (spec.start_utc <= now_utc < spec.end_utc):
                continue
            if spec.corridor_tags and corridor_norm not in spec.corridor_tags:
                continue
            candidates.append(cexp)

        if not candidates:
            return LayerAssignmentDecision(
                layer_id=matrix.layer_id,
                config_hash=matrix.config_hash,
                bps=bps,
                experiment_id=None,
                variant_name=None,
                mutex_domain=None,
                matched_candidates=(),
                arbitration_reason="no_active_experiment",
                cache_hit=cache_hit,
            )

        # Order-independent arbitration by (-priority, -specificity, experiment_id).
        candidates.sort(key=lambda c: (-c.spec.priority, -c.spec.specificity, c.spec.experiment_id))
        winner = candidates[0]
        vslice = winner.pick_variant(bps)
        reason = "single_match" if len(candidates) == 1 else "priority_arbitrated"
        return LayerAssignmentDecision(
            layer_id=matrix.layer_id,
            config_hash=matrix.config_hash,
            bps=bps,
            experiment_id=winner.spec.experiment_id,
            variant_name=vslice.name,
            mutex_domain=winner.spec.mutex_domain,
            matched_candidates=tuple(c.spec.experiment_id for c in candidates),
            arbitration_reason=reason,
            cache_hit=cache_hit,
        )

    def assign_all_layers(
        self,
        layers: Sequence[Mapping[str, Any]],
        layer_bps: Mapping[str, int],
        corridor_id: str,
        at_utc: str | datetime,
        config_hash: str | None = None,
        strict_overlap: bool = True,
    ) -> list[LayerAssignmentDecision]:
        """Evaluate all orthogonal layers in canonical layer_id order."""
        decisions: list[LayerAssignmentDecision] = []
        for layer_cfg in sorted(layers, key=lambda item: str(item.get("layer_id", ""))):
            lid = str(layer_cfg.get("layer_id", "")).strip()
            if lid not in layer_bps:
                raise OrthoMatrixError(f"Missing hashed basis points for layer {lid!r}")
            decisions.append(
                self.assign_layer(
                    layer_cfg=layer_cfg,
                    bps=layer_bps[lid],
                    corridor_id=corridor_id,
                    at_utc=at_utc,
                    config_hash=config_hash,
                    strict_overlap=strict_overlap,
                )
            )
        return decisions

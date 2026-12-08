"""Contracts for offline orthogonal routing, OOD rejection, and bucket safety probes."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class ProbeCheckItem:
    """Single assertion check outcome produced by the offline probe suite."""

    check_name: str
    passed: bool
    detail: str
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize single check outcome."""
        return asdict(self)


@dataclass(frozen=True)
class ProbeSuiteReport:
    """Aggregated offline probe verification suite report."""

    all_passed: bool
    total_checks: int
    passed_checks: int
    failed_checks: int
    checks: tuple[ProbeCheckItem, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize full probe suite report."""
        return {
            "all_passed": self.all_passed,
            "total_checks": self.total_checks,
            "passed_checks": self.passed_checks,
            "failed_checks": self.failed_checks,
            "checks": [c.to_dict() for c in self.checks],
        }

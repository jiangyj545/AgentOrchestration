"""Worker resource request validation for deployment manifests.

Enforces minimum CPU and memory requests per workload class,
preventing workers from being scheduled on underprovisioned nodes.
"""

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger(__name__)


class WorkloadClass(Enum):
    """Classification of worker types with distinct resource profiles."""

    CPU_INTENSIVE = "cpu_intensive"
    MEMORY_INTENSIVE = "memory_intensive"
    IO_BOUND = "io_bound"
    GENERAL = "general"
    LIGHTWEIGHT = "lightweight"


# Minimum resource requests per workload class (CPU in millicores, memory in MiB)
CLASS_MINIMUMS: Dict[WorkloadClass, Dict[str, float]] = {
    WorkloadClass.CPU_INTENSIVE: {"cpu_m": 500.0, "memory_mi": 256.0},
    WorkloadClass.MEMORY_INTENSIVE: {"cpu_m": 250.0, "memory_mi": 512.0},
    WorkloadClass.IO_BOUND: {"cpu_m": 200.0, "memory_mi": 128.0},
    WorkloadClass.GENERAL: {"cpu_m": 100.0, "memory_mi": 128.0},
    WorkloadClass.LIGHTWEIGHT: {"cpu_m": 50.0, "memory_mi": 64.0},
}

# Absolute floor — no worker may request less than this
ABSOLUTE_MINIMUMS: Dict[str, float] = {
    "cpu_m": 10.0,
    "memory_mi": 16.0,
}


@dataclass(frozen=True)
class ResourceRequest:
    """Immutable validated resource request."""

    cpu_m: float  # CPU in millicores
    memory_mi: float  # Memory in MiB
    workload_class: WorkloadClass

    def meets_minimums(self) -> bool:
        """Check if this request meets or exceeds class minimums."""
        mins = CLASS_MINIMUMS.get(self.workload_class, CLASS_MINIMUMS[WorkloadClass.GENERAL])
        return self.cpu_m >= mins["cpu_m"] and self.memory_mi >= mins["memory_mi"]

    def summary(self) -> str:
        """Human-readable summary for dashboards."""
        return (
            f"{self.workload_class.value} | "
            f"CPU: {self.cpu_m:.0f}m | "
            f"Memory: {self.memory_mi:.0f}Mi"
        )


@dataclass
class ValidationResult:
    """Outcome of a single manifest validation."""

    valid: bool
    worker_name: str
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    resource_request: Optional[ResourceRequest] = None


@dataclass
class CapacitySnapshot:
    """Point-in-time view of requested vs actual resources."""

    worker_name: str
    requested_cpu_m: float
    requested_memory_mi: float
    actual_cpu_m: Optional[float] = None
    actual_memory_mi: Optional[float] = None

    @property
    def cpu_utilization_ratio(self) -> Optional[float]:
        if self.actual_cpu_m is None or self.requested_cpu_m == 0:
            return None
        return min(self.actual_cpu_m / self.requested_cpu_m, 999.0)

    @property
    def memory_utilization_ratio(self) -> Optional[float]:
        if self.actual_memory_mi is None or self.requested_memory_mi == 0:
            return None
        return min(self.actual_memory_mi / self.requested_memory_mi, 999.0)

    def dashboard_row(self) -> str:
        cpu_s = f"{self.cpu_utilization_ratio:.1%}" if self.cpu_utilization_ratio is not None else "N/A"
        mem_s = f"{self.memory_utilization_ratio:.1%}" if self.memory_utilization_ratio is not None else "N/A"
        return (
            f"{self.worker_name:<25} | "
            f"req: {self.requested_cpu_m:.0f}m/{self.requested_memory_mi:.0f}Mi | "
            f"actual: {self.actual_cpu_m or 0:.0f}m/{self.actual_memory_mi or 0:.0f}Mi | "
            f"util: cpu={cpu_s} mem={mem_s}"
        )


class WorkerResourceValidator:
    """Validates worker deployment manifests against resource minimums.

    Usage:
        validator = WorkerResourceValidator()
        result = validator.validate_manifest(worker_name="analyzer", manifest={...})
        if not result.valid:
            for err in result.errors:
                print(err)
    """

    def __init__(
        self,
        class_minimums: Optional[Dict[WorkloadClass, Dict[str, float]]] = None,
        absolute_minimums: Optional[Dict[str, float]] = None,
    ):
        self._class_minimums = class_minimums or dict(CLASS_MINIMUMS)
        self._absolute_minimums = absolute_minimums or dict(ABSOLUTE_MINIMUMS)

    def _detect_workload_class(self, manifest: Dict[str, Any]) -> WorkloadClass:
        """Infer workload class from manifest labels/annotations.

        Falls back to GENERAL if no classification hint is found.
        """
        labels = manifest.get("labels", {}) or {}
        annotations = manifest.get("annotations", {}) or {}

        # Check explicit label
        class_hint = labels.get("workload.class") or annotations.get("workload-class")
        if class_hint:
            try:
                return WorkloadClass(class_hint.strip().lower())
            except ValueError:
                logger.warning("Unknown workload class '%s', falling back to general", class_hint)
                return WorkloadClass.GENERAL

        # Heuristic: detect from resource shape
        resources = manifest.get("resources", {}) or {}
        cpu = self._parse_cpu(resources.get("requests", {}).get("cpu", "0"))
        mem_str = resources.get("requests", {}).get("memory", "0")
        mem = self._parse_memory(mem_str)

        if mem > 512:
            return WorkloadClass.MEMORY_INTENSIVE
        if cpu > 500:
            return WorkloadClass.CPU_INTENSIVE
        if cpu <= 50 and mem <= 64:
            return WorkloadClass.LIGHTWEIGHT
        if cpu < 200 and mem < 256:
            return WorkloadClass.IO_BOUND

        return WorkloadClass.GENERAL

    @staticmethod
    def _parse_memory(value: str) -> float:
        """Parse memory string like '128Mi', '1Gi', '256' to MiB."""
        if not value:
            return 0.0
        value = str(value).strip()
        # Check known suffixes first (non-empty)
        multipliers = {"Ki": 1.0 / 1024, "Mi": 1.0, "Gi": 1024.0, "k": 1.0 / 1024, "M": 1.0, "G": 1024.0}
        for suffix, mult in multipliers.items():
            if value.endswith(suffix):
                num_str = value[: -len(suffix)].strip()
                try:
                    return float(num_str) * mult
                except ValueError:
                    return 0.0
        # No recognized suffix — treat as raw number in MiB
        try:
            return float(value)
        except ValueError:
            return 0.0

    @staticmethod
    def _parse_cpu(value: str) -> float:
        """Parse CPU string like '500m', '0.5', '2' to millicores."""
        if not value:
            return 0.0
        value = str(value).strip().lower()
        if value.endswith("m"):
            try:
                return float(value[:-1])
            except ValueError:
                return 0.0
        try:
            return float(value) * 1000.0  # cores → millicores
        except ValueError:
            return 0.0

    def validate_manifest(self, worker_name: str, manifest: Dict[str, Any]) -> ValidationResult:
        """Validate a single worker manifest.

        Args:
            worker_name: Identifier for the worker.
            manifest: Deployment manifest with resource specifications.

        Returns:
            ValidationResult with errors/warnings and parsed ResourceRequest.
        """
        errors: List[str] = []
        warnings: List[str] = []

        resources = manifest.get("resources", {})
        requests = resources.get("requests", {})

        # Check presence of requests
        if not requests:
            errors.append(
                f"Worker '{worker_name}' has no resource requests defined. "
                "Both 'cpu' and 'memory' must be specified."
            )
            return ValidationResult(valid=False, worker_name=worker_name, errors=errors)

        # Parse values
        cpu_m = self._parse_cpu(requests.get("cpu", ""))
        memory_mi = self._parse_memory(requests.get("memory", ""))

        # Check absolute minimums
        if cpu_m < self._absolute_minimums["cpu_m"]:
            errors.append(
                f"Worker '{worker_name}' CPU request ({cpu_m:.0f}m) is below "
                f"absolute minimum ({self._absolute_minimums['cpu_m']:.0f}m)."
            )
        if memory_mi < self._absolute_minimums["memory_mi"]:
            errors.append(
                f"Worker '{worker_name}' memory request ({memory_mi:.0f}Mi) is below "
                f"absolute minimum ({self._absolute_minimums['memory_mi']:.0f}Mi)."
            )

        # Detect class and check class-specific minimums
        workload_class = self._detect_workload_class(manifest)
        class_mins = self._class_minimums.get(workload_class, self._class_minimums[WorkloadClass.GENERAL])

        if cpu_m > 0 and cpu_m < class_mins["cpu_m"]:
            errors.append(
                f"Worker '{worker_name}' CPU request ({cpu_m:.0f}m) is below "
                f"{workload_class.value} minimum ({class_mins['cpu_m']:.0f}m)."
            )
        if memory_mi > 0 and memory_mi < class_mins["memory_mi"]:
            errors.append(
                f"Worker '{worker_name}' memory request ({memory_mi:.0f}Mi) is below "
                f"{workload_class.value} minimum ({class_mins['memory_mi']:.0f}Mi)."
            )

        # Warnings: no limits set (best practice)
        limits = resources.get("limits", {})
        if not limits:
            warnings.append(f"Worker '{worker_name}' has no resource limits set.")

        resource_req = ResourceRequest(cpu_m=cpu_m, memory_mi=memory_mi, workload_class=workload_class)
        is_valid = len(errors) == 0

        return ValidationResult(
            valid=is_valid,
            worker_name=worker_name,
            errors=errors,
            warnings=warnings,
            resource_request=resource_req,
        )

    def validate_batch(self, manifests: Dict[str, Dict[str, Any]]) -> List[ValidationResult]:
        """Validate multiple worker manifests.

        Args:
            manifests: Dict mapping worker name → manifest.

        Returns:
            List of ValidationResults (one per worker).
        """
        return [
            self.validate_manifest(worker_name=name, manifest=manifest)
            for name, manifest in manifests.items()
        ]

    def build_capacity_dashboard(self, results: List[ValidationResult]) -> List[CapacitySnapshot]:
        """Build capacity snapshots from validation results.

        Actual usage fields are left as None; callers populate with live metrics.
        """
        snapshots = []
        for r in results:
            if r.resource_request:
                snapshots.append(CapacitySnapshot(
                    worker_name=r.worker_name,
                    requested_cpu_m=r.resource_request.cpu_m,
                    requested_memory_mi=r.resource_request.memory_mi,
                ))
        return snapshots


def format_capacity_report(snapshots: List[CapacitySnapshot]) -> str:
    """Format a capacity report suitable for CI logs or dashboards.

    Shows requested vs actual resources with utilization ratios.
    """
    if not snapshots:
        return "No worker capacity data available."

    lines = [
        "Worker Capacity Report",
        "=" * 80,
        f"{'Worker':<25} | {'Requested':<22} | {'Actual':<20} | {'Utilization'}",
        "-" * 80,
    ]
    for s in snapshots:
        lines.append(s.dashboard_row())
    lines.append("-" * 80)
    lines.append(f"Total: {len(snapshots)} worker(s)")
    return "\n".join(lines)


# 2026-05-24T11:00:00 update

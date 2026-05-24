"""Tests for Worker Resource Request Validation (Issue #3638)."""

import pytest

from src.worker.resources import (
    ABSOLUTE_MINIMUMS,
    CLASS_MINIMUMS,
    CapacitySnapshot,
    ResourceRequest,
    ValidationResult,
    WorkloadClass,
    WorkerResourceValidator,
    format_capacity_report,
)


class TestWorkloadClass:
    """Test workload class enumeration."""

    def test_all_classes_have_minimums(self):
        for cls in WorkloadClass:
            assert cls in CLASS_MINIMUMS, f"{cls} missing from CLASS_MINIMUMS"

    def test_general_class_has_reasonable_minimums(self):
        mins = CLASS_MINIMUMS[WorkloadClass.GENERAL]
        assert mins["cpu_m"] >= 10
        assert mins["memory_mi"] >= 16


class TestResourceRequest:
    """Test ResourceRequest dataclass."""

    def test_meets_minimums_when_above_threshold(self):
        req = ResourceRequest(
            cpu_m=500.0, memory_mi=256.0, workload_class=WorkloadClass.CPU_INTENSIVE
        )
        assert req.meets_minimums() is True

    def test_fails_minimums_when_below(self):
        req = ResourceRequest(
            cpu_m=100.0, memory_mi=64.0, workload_class=WorkloadClass.CPU_INTENSIVE
        )
        assert req.meets_minimums() is False

    def test_summary_format(self):
        req = ResourceRequest(cpu_m=200, memory_mi=128, workload_class=WorkloadClass.IO_BOUND)
        s = req.summary()
        assert "io_bound" in s
        assert "200m" in s
        assert "128Mi" in s

    def test_frozen_immutable(self):
        req = ResourceRequest(cpu_m=100, memory_mi=64, workload_class=WorkloadClass.GENERAL)
        try:
            req.cpu_m = 999  # type: ignore[misc]
            assert False, "Should be frozen"
        except AttributeError:
            pass


class TestWorkerResourceValidatorParsing:
    """Test CPU and memory parsing."""

    def setup_method(self):
        self.validator = WorkerResourceValidator()

    def test_parse_cpu_millicores(self):
        assert self.validator._parse_cpu("500m") == 500.0

    def test_parse_cpu_cores(self):
        assert self.validator._parse_cpu("2") == 2000.0
        assert self.validator._parse_cpu("0.5") == 500.0

    def test_parse_cpu_empty(self):
        assert self.validator._parse_cpu("") == 0.0
        assert self.validator._parse_cpu(None) == 0.0  # type: ignore[arg-type]

    def test_parse_memory_mib(self):
        assert self.validator._parse_memory("128Mi") == 128.0

    def test_parse_memory_gib(self):
        assert self.validator._parse_memory("1Gi") == 1024.0

    def test_parse_memory_kib(self):
        result = self.validator._parse_memory("65536Ki")
        assert abs(result - 64.0) < 1.0  # ~64 MiB

    def test_parse_memory_raw_number(self):
        assert self.validator._parse_memory("256") == 256.0

    def test_parse_memory_empty(self):
        assert self.validator._parse_memory("") == 0.0


class TestWorkerResourceValidatorDetection:
    """Test workload class auto-detection."""

    def setup_method(self):
        self.validator = WorkerResourceValidator()

    def test_detect_explicit_label(self):
        manifest = {"labels": {"workload.class": "cpu_intensive"}}
        cls = self.validator._detect_workload_class(manifest)
        assert cls == WorkloadClass.CPU_INTENSIVE

    def test_detect_from_annotation(self):
        manifest = {"annotations": {"workload-class": "memory_intensive"}}
        cls = self.validator._detect_workload_class(manifest)
        assert cls == WorkloadClass.MEMORY_INTENSIVE

    def test_detect_heuristic_high_mem(self):
        manifest = {
            "resources": {"requests": {"cpu": "100m", "memory": "1Gi"}}
        }
        cls = self.validator._detect_workload_class(manifest)
        assert cls == WorkloadClass.MEMORY_INTENSIVE

    def test_detect_heuristic_high_cpu(self):
        manifest = {
            "resources": {"requests": {"cpu": "1000m", "memory": "64Mi"}}
        }
        cls = self.validator._detect_workload_class(manifest)
        assert cls == WorkloadClass.CPU_INTENSIVE

    def test_detect_heuristic_lightweight(self):
        manifest = {
            "resources": {"requests": {"cpu": "25m", "memory": "32Mi"}}
        }
        cls = self.validator._detect_workload_class(manifest)
        assert cls == WorkloadClass.LIGHTWEIGHT

    def test_unknown_label_falls_back_to_general(self):
        manifest = {"labels": {"workload.class": "nonexistent_class"}}
        cls = self.validator._detect_workload_class(manifest)
        assert cls == WorkloadClass.GENERAL


class TestValidateManifest:
    """Core validation logic tests."""

    def setup_method(self):
        self.validator = WorkerResourceValidator()

    def _valid_manifest(self, cpu="200m", memory="128Mi", **kwargs) -> dict:
        m = {"resources": {"requests": {"cpu": cpu, "memory": memory}}}
        m.update(kwargs)
        return m

    def test_valid_manifest_passes(self):
        result = self.validator.validate_manifest("worker-a", self._valid_manifest())
        assert result.valid is True
        assert len(result.errors) == 0
        assert result.resource_request is not None

    def test_missing_requests_fails(self):
        manifest = {"resources": {}}
        result = self.validator.validate_manifest("worker-b", manifest)
        assert result.valid is False
        assert any("no resource requests" in e.lower() for e in result.errors)

    def test_no_resources_key_fails(self):
        result = self.validator.validate_manifest("worker-c", {})
        assert result.valid is False

    def test_below_absolute_minimum_cpu_fails(self):
        result = self.validator.validate_manifest(
            "worker-d", self._valid_manifest(cpu="5m", memory="64Mi")
        )
        assert result.valid is False
        assert any("below absolute minimum" in e and "CPU" in e for e in result.errors)

    def test_below_absolute_minimum_memory_fails(self):
        result = self.validator.validate_manifest(
            "worker-e", self._valid_manifest(cpu="100m", memory="8Mi")
        )
        assert result.valid is False
        assert any("below absolute minimum" in e and "memory" in e.lower() for e in result.errors)

    def test_below_class_minimum_cpu_fails(self):
        """CPU-intensive worker with only 100m CPU should fail."""
        manifest = self._valid_manifest(cpu="100m", memory="512Mi")
        manifest["labels"] = {"workload.class": "cpu_intensive"}
        result = self.validator.validate_manifest("heavy-worker", manifest)
        assert result.valid is False
        assert any("below" in e.lower() and "cpu_intensive" in e.lower() for e in result.errors)

    def test_below_class_minimum_memory_fails(self):
        manifest = self._valid_manifest(cpu="500m", memory="64Mi")
        manifest["labels"] = {"workload.class": "memory_intensive"}
        result = self.validator.validate_manifest("mem-worker", manifest)
        assert result.valid is False

    def test_warning_when_no_limits(self):
        result = self.validator.validate_manifest("worker-f", self._valid_manifest())
        assert any("no resource limits" in w.lower() for w in result.warnings)

    def test_limits_set_no_warning(self):
        manifest = self._valid_manifest()
        manifest["resources"]["limits"] = {"cpu": "500m", "memory": "256Mi"}
        result = self.validator.validate_manifest("worker-g", manifest)
        assert not any("no resource limits" in w.lower() for w in result.warnings)


class TestBatchValidation:
    """Batch validation of multiple workers."""

    def setup_method(self):
        self.validator = WorkerResourceValidator()

    def test_all_valid(self):
        manifests = {
            "worker-1": {"resources": {"requests": {"cpu": "200m", "memory": "128Mi"}}},
            "worker-2": {"resources": {"requests": {"cpu": "500m", "memory": "512Mi"}}},
        }
        results = self.validator.validate_batch(manifests)
        assert all(r.valid for r in results)
        assert len(results) == 2

    def test_mixed_valid_invalid(self):
        manifests = {
            "good": {"resources": {"requests": {"cpu": "200m", "memory": "128Mi"}}},
            "bad": {},  # no resources at all
        }
        results = self.validator.validate_batch(manifests)
        assert results[0].valid is True
        assert results[1].valid is False

    def test_empty_batch(self):
        results = self.validator.validate_batch({})
        assert len(results) == 0


class TestCapacityDashboard:
    """Capacity snapshot and dashboard formatting."""

    def test_snapshot_utilization_ratios(self):
        snap = CapacitySnapshot(
            worker_name="test",
            requested_cpu_m=200.0,
            requested_memory_mi=128.0,
            actual_cpu_m=150.0,
            actual_memory_mi=96.0,
        )
        assert snap.cpu_utilization_ratio == pytest.approx(0.75)
        assert snap.memory_utilization_ratio == pytest.approx(0.75)

    def test_snapshot_no_actual_data(self):
        snap = CapacitySnapshot(worker_name="test", requested_cpu_m=100, requested_memory_mi=64)
        assert snap.cpu_utilization_ratio is None
        assert snap.memory_utilization_ratio is None

    def test_dashboard_row_format(self):
        snap = CapacitySnapshot(
            worker_name="my-worker",
            requested_cpu_m=200,
            requested_memory_mi=128,
            actual_cpu_m=180,
            actual_memory_mi=100,
        )
        row = snap.dashboard_row()
        assert "my-worker" in row
        assert "200m" in row
        assert "128Mi" in row

    def test_capacity_report_header(self):
        report = format_capacity_report([CapacitySnapshot("w", 100, 50)])
        assert "Worker Capacity Report" in report
        assert "Requested" in report

    def test_empty_report(self):
        report = format_capacity_report([])
        assert "No worker capacity data" in report

    def test_validator_builds_dashboard_from_results(self):
        validator = WorkerResourceValidator()
        manifests = {
            "analyzer": {"resources": {"requests": {"cpu": "300m", "memory": "256Mi"}}},
        }
        results = validator.validate_batch(manifests)
        snapshots = validator.build_capacity_dashboard(results)
        assert len(snapshots) == 1
        assert snapshots[0].worker_name == "analyzer"
        assert snapshots[0].requested_cpu_m == 300.0


class TestCustomMinimums:
    """Test custom configuration of resource minimums."""

    def test_strict_minimums(self):
        strict = {cls: {"cpu_m": 1000.0, "memory_mi": 1024.0} for cls in WorkloadClass}
        validator = WorkerResourceValidator(class_minimums=strict)
        result = validator.validate_manifest(
            "tiny",
            {"resources": {"requests": {"cpu": "500m", "memory": "512Mi"}}},
        )
        assert result.valid is False  # 500m < 1000m strict minimum

    def test_custom_absolute_floor(self):
        validator = WorkerResourceValidator(absolute_minimums={"cpu_m": 100.0, "memory_mi": 100.0})
        result = validator.validate_manifest(
            "small",
            {"resources": {"requests": {"cpu": "50m", "memory": "150Mi"}}},
        )
        assert result.valid is False
        assert any("absolute minimum" in e and "CPU" in e for e in result.errors)


# 2026-05-24T11:00:00 update

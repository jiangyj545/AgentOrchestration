import importlib.util
import os
import pytest
import asyncio

# Direct import to avoid triggering broken imports in src/orchestrator/__init__.py
_spec = importlib.util.spec_from_file_location(
    "scheduler", os.path.join(os.path.dirname(__file__), "..", "src", "orchestrator", "scheduler.py")
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
TaskScheduler = _mod.TaskScheduler


class TestTaskScheduler:
    def setup_method(self):
        self.scheduler = TaskScheduler()

    def test_enqueue_task(self):
        task_id = self.scheduler.enqueue({"type": "test", "payload": {}})
        assert task_id is not None

    def test_dequeue_task(self):
        self.scheduler.enqueue({"type": "test", "payload": {"data": 1}})
        import asyncio
        task = asyncio.run(self.scheduler.dequeue())
        assert task is not None
        assert task["type"] == "test"

    def test_enqueue_multiple_priorities(self):
        self.scheduler.enqueue({"type": "low"}, priority=1)
        self.scheduler.enqueue({"type": "high"}, priority=10)
        import asyncio
        task = asyncio.run(self.scheduler.dequeue())
        assert task["type"] == "high"

    def test_complete_task(self):
        self.scheduler.enqueue({"type": "test"})
        import asyncio
        task = asyncio.run(self.scheduler.dequeue())
        assert self.scheduler.complete(task["id"])

    def test_fail_task_with_retry(self):
        self.scheduler.enqueue({"type": "test"})
        import asyncio
        task = asyncio.run(self.scheduler.dequeue())
        assert self.scheduler.fail(task["id"])


# ======================================================================
# Regression tests for issue #1079
# Per-tenant concurrency, recovery scanner, deduplication, audit metadata
# ======================================================================


class TestTenantConcurrencyLimit:
    """Verify per-tenant concurrency enforcement during dequeue."""

    def setup_method(self):
        self.scheduler = TaskScheduler()
        self.scheduler.set_tenant_limit("tenant-a", 2)

    def test_dequeue_respects_tenant_limit(self):
        """With limit=2, the 3rd dequeue for the same tenant returns None."""
        self.scheduler.enqueue({"type": "work", "tenant_id": "tenant-a"})
        self.scheduler.enqueue({"type": "work", "tenant_id": "tenant-a"})
        self.scheduler.enqueue({"type": "work", "tenant_id": "tenant-a"})

        t1 = asyncio.run(self.scheduler.dequeue())
        t2 = asyncio.run(self.scheduler.dequeue())
        t3 = asyncio.run(self.scheduler.dequeue())

        assert t1 is not None
        assert t2 is not None
        # 3rd task exceeds the concurrency limit of 2
        assert t3 is None

    def test_different_tenants_independent(self):
        """Different tenants do not share the same concurrency counter."""
        self.scheduler.set_tenant_limit("tenant-b", 1)

        self.scheduler.enqueue({"type": "work", "tenant_id": "tenant-a"})
        self.scheduler.enqueue({"type": "work", "tenant_id": "tenant-b"})

        t1 = asyncio.run(self.scheduler.dequeue())
        t2 = asyncio.run(self.scheduler.dequeue())

        assert t1 is not None
        assert t2 is not None

    def test_complete_frees_capacity(self):
        """Completing a task frees a slot for the same tenant."""
        self.scheduler.enqueue({"type": "work", "tenant_id": "tenant-a"})
        self.scheduler.enqueue({"type": "work", "tenant_id": "tenant-a"})
        self.scheduler.enqueue({"type": "work", "tenant_id": "tenant-a"})

        t1 = asyncio.run(self.scheduler.dequeue())
        t2 = asyncio.run(self.scheduler.dequeue())
        t3 = asyncio.run(self.scheduler.dequeue())

        assert t1 is not None
        assert t2 is not None
        assert t3 is None  # limit hit

        # Complete one → free a slot
        self.scheduler.complete(t1["id"])

        t4 = asyncio.run(self.scheduler.dequeue())
        assert t4 is not None


class TestRecoveryRespectsTenantLimits:
    """Recovery scanner must enforce per-tenant concurrency on restart."""

    def setup_method(self):
        self.scheduler = TaskScheduler()

    def test_recovery_within_limit(self):
        """Tasks within the tenant limit should all be recovered."""
        self.scheduler.set_tenant_limit("t1", 3)

        snapshot = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
            "task-2": {"id": "task-2", "type": "work", "tenant_id": "t1"},
        }

        result = self.scheduler.recover(snapshot)
        assert len(result["recovered"]) == 2
        assert len(result["deferred"]) == 0

    def test_recovery_exceeds_limit(self):
        """Tasks beyond the tenant limit should be deferred."""
        self.scheduler.set_tenant_limit("t1", 2)

        snapshot = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
            "task-2": {"id": "task-2", "type": "work", "tenant_id": "t1"},
            "task-3": {"id": "task-3", "type": "work", "tenant_id": "t1"},
        }

        result = self.scheduler.recover(snapshot)
        assert len(result["recovered"]) == 2
        assert len(result["deferred"]) == 1
        assert result["deferred"][0]["id"] == "task-3"

    def test_recovery_no_limit_configured(self):
        """Without a tenant limit, all tasks should be recovered."""
        snapshot = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
            "task-2": {"id": "task-2", "type": "work", "tenant_id": "t1"},
            "task-3": {"id": "task-3", "type": "work", "tenant_id": "t1"},
        }

        result = self.scheduler.recover(snapshot)
        assert len(result["recovered"]) == 3
        assert len(result["deferred"]) == 0

    def test_recovery_multi_tenant(self):
        """Each tenant's limit is evaluated independently during recovery."""
        self.scheduler.set_tenant_limit("t1", 1)
        self.scheduler.set_tenant_limit("t2", 2)

        snapshot = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
            "task-2": {"id": "task-2", "type": "work", "tenant_id": "t1"},
            "task-3": {"id": "task-3", "type": "work", "tenant_id": "t2"},
            "task-4": {"id": "task-4", "type": "work", "tenant_id": "t2"},
            "task-5": {"id": "task-5", "type": "work", "tenant_id": "t2"},
        }

        result = self.scheduler.recover(snapshot)
        # t1: limit 1 → recover 1, defer 1
        # t2: limit 2 → recover 2, defer 1
        assert len(result["recovered"]) == 3
        assert len(result["deferred"]) == 2

    def test_recovered_tasks_tracked_in_flight(self):
        """Recovered tasks appear in the scheduler's in_flight dict."""
        self.scheduler.set_tenant_limit("t1", 5)

        snapshot = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
        }
        self.scheduler.recover(snapshot)

        assert "task-1" in self.scheduler._in_flight
        assert self.scheduler.get_tenant_in_flight_count("t1") == 1


class TestRecoveryDeduplication:
    """Recovery must not admit the same task twice."""

    def setup_method(self):
        self.scheduler = TaskScheduler()

    def test_duplicate_task_ids_skipped(self):
        """If the snapshot has duplicate task_ids, only one is recovered."""
        self.scheduler.set_tenant_limit("t1", 10)

        snapshot = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
        }
        # First recovery
        self.scheduler.recover(snapshot)

        # Second recovery with overlapping task
        snapshot2 = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
            "task-2": {"id": "task-2", "type": "work", "tenant_id": "t1"},
        }
        result = self.scheduler.recover(snapshot2)

        # task-1 should be duplicate_skipped, task-2 recovered
        assert len(result["recovered"]) == 1
        assert result["recovered"][0]["id"] == "task-2"
        # Still only 1 unique task for tenant t1 in the tenant tracker
        assert self.scheduler.get_tenant_in_flight_count("t1") == 2

    def test_audit_log_for_duplicate_skip(self):
        """Audit log records a duplicate_skipped decision."""
        self.scheduler.set_tenant_limit("t1", 10)

        snapshot = {"task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"}}
        self.scheduler.recover(snapshot)
        self.scheduler.recover(snapshot)

        audit = self.scheduler.get_audit_log()
        assert any(e["decision"] == "duplicate_skipped" for e in audit)


class TestAuditMetadata:
    """Recovery audit log must contain tenant_id and decision."""

    def setup_method(self):
        self.scheduler = TaskScheduler()

    def test_audit_entry_has_required_fields(self):
        self.scheduler.set_tenant_limit("t1", 1)

        snapshot = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
            "task-2": {"id": "task-2", "type": "work", "tenant_id": "t1"},
        }
        self.scheduler.recover(snapshot)

        audit = self.scheduler.get_audit_log()
        assert len(audit) == 2

        for entry in audit:
            assert "task_id" in entry
            assert "tenant_id" in entry
            assert "decision" in entry
            assert "timestamp" in entry
            assert entry["tenant_id"] == "t1"
            assert entry["decision"] in ("recovered", "deferred", "duplicate_skipped")

    def test_deferred_audit_has_reason_and_limit(self):
        self.scheduler.set_tenant_limit("t1", 1)

        snapshot = {
            "task-1": {"id": "task-1", "type": "work", "tenant_id": "t1"},
            "task-2": {"id": "task-2", "type": "work", "tenant_id": "t1"},
        }
        self.scheduler.recover(snapshot)

        audit = self.scheduler.get_audit_log()
        deferred_entries = [e for e in audit if e["decision"] == "deferred"]
        assert len(deferred_entries) == 1

        entry = deferred_entries[0]
        assert entry["reason"] == "tenant_concurrency_exceeded"
        assert entry["limit"] == 1
        assert "already_in_flight" in entry


class TestTenantLimitValidation:
    def test_zero_limit_raises(self):
        scheduler = TaskScheduler()
        with pytest.raises(ValueError):
            scheduler.set_tenant_limit("t1", 0)

    def test_negative_limit_raises(self):
        scheduler = TaskScheduler()
        with pytest.raises(ValueError):
            scheduler.set_tenant_limit("t1", -1)

# 2019-01-09T19:07:03 update

# 2019-02-18T12:30:02 update

# 2019-04-11T16:04:51 update

# 2019-04-17T16:25:46 update

# 2019-05-24T19:32:13 update

# 2019-07-02T12:54:25 update

# 2019-07-03T20:37:00 update

# 2019-08-21T19:37:17 update

# 2019-10-18T10:30:31 update

# 2019-10-25T09:01:38 update

# 2019-10-29T12:59:34 update

# 2019-11-05T10:07:06 update

# 2019-11-11T10:43:52 update

# 2020-01-17T13:40:02 update

# 2020-02-07T14:06:34 update

# 2020-04-03T08:53:40 update

# 2020-04-06T19:36:29 update

# 2020-05-12T11:51:05 update

# 2020-08-17T08:37:15 update

# 2020-09-15T10:39:38 update

# 2020-10-06T11:26:19 update

# 2020-10-21T13:32:43 update

# 2020-12-14T18:18:36 update

# 2020-12-23T17:15:03 update

# 2021-01-25T16:29:00 update

# 2021-02-23T11:23:50 update

# 2021-03-19T12:21:19 update

# 2021-07-29T18:48:25 update

# 2021-08-25T12:46:58 update

# 2021-09-09T16:27:13 update

# 2021-12-16T12:05:30 update

# 2022-05-07T14:05:12 update

# 2022-07-18T20:52:29 update

# 2022-07-31T18:42:26 update

# 2022-09-09T13:10:08 update

# 2023-01-04T15:16:57 update

# 2023-01-17T14:49:04 update

# 2023-02-15T13:51:30 update

# 2023-03-08T09:15:53 update

# 2023-03-23T16:32:20 update

# 2023-03-28T09:32:01 update

# 2023-05-05T17:28:22 update

# 2023-06-01T08:13:52 update

# 2023-06-20T09:58:10 update

# 2023-07-04T16:14:34 update

# 2023-07-17T20:49:40 update

# 2023-12-26T11:49:18 update

# 2024-05-27T11:00:06 update

# 2024-07-04T08:53:03 update

# 2024-07-18T16:19:02 update

# 2024-08-07T09:35:35 update

# 2024-08-22T14:32:14 update

# 2025-05-20T14:19:23 update

# 2025-07-17T17:54:48 update

# 2025-07-28T13:06:30 update

# 2025-12-22T19:05:25 update

# 2026-01-08T18:43:02 update

# 2026-01-12T16:53:28 update

# 2026-04-16T16:58:23 update

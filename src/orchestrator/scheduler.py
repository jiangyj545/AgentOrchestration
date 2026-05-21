"""Task Scheduler — Priority-based task queuing and dispatch."""

import asyncio
import heapq
import logging
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import uuid4

logger = logging.getLogger(__name__)


class PriorityQueue:
    def __init__(self):
        self._queue = []
        self._counter = 0

    def push(self, item: Any, priority: int = 0) -> None:
        heapq.heappush(self._queue, (-priority, self._counter, item))
        self._counter += 1

    def pop(self) -> Optional[Any]:
        if self._queue:
            return heapq.heappop(self._queue)[2]
        return None

    def peek(self) -> Optional[Any]:
        if self._queue:
            return self._queue[0][2]
        return None

    def __len__(self) -> int:
        return len(self._queue)


class TaskScheduler:
    """Priority-based task scheduler with per-tenant concurrency control and recovery.

    Supports:
    - Per-tenant concurrency limits via ``set_tenant_limit``
    - Recovery from process restarts via ``recover``
    - Audit logging of recovery decisions
    """

    def __init__(self):
        self._queues: Dict[str, PriorityQueue] = {}
        self._scheduled: Dict[str, float] = {}
        self._in_flight: Dict[str, Dict] = {}
        self._max_retries = 3

        # Per-tenant concurrency tracking
        self._tenant_limits: Dict[str, int] = {}  # tenant_id -> max_concurrent
        self._tenant_in_flight: Dict[str, Set[str]] = {}  # tenant_id -> set of task_ids

        # Audit log for recovery decisions
        self._audit_log: List[Dict] = []

    # ------------------------------------------------------------------
    # Tenant concurrency management
    # ------------------------------------------------------------------

    def set_tenant_limit(self, tenant_id: str, max_concurrent: int) -> None:
        """Set the maximum number of concurrent in-flight tasks for a tenant."""
        if max_concurrent < 1:
            raise ValueError("max_concurrent must be >= 1")
        self._tenant_limits[tenant_id] = max_concurrent
        if tenant_id not in self._tenant_in_flight:
            self._tenant_in_flight[tenant_id] = set()

    def _get_tenant(self, task: Dict) -> str:
        """Extract tenant_id from a task dict. Defaults to '__default__'."""
        return task.get("tenant_id", "__default__")

    def _check_tenant_capacity(self, tenant_id: str) -> bool:
        """Return True if the tenant still has capacity for one more in-flight task."""
        if tenant_id not in self._tenant_limits:
            return True  # no limit configured
        current = len(self._tenant_in_flight.get(tenant_id, set()))
        return current < self._tenant_limits[tenant_id]

    def _track_tenant_in_flight(self, tenant_id: str, task_id: str) -> None:
        """Record a task as in-flight for a tenant."""
        if tenant_id not in self._tenant_in_flight:
            self._tenant_in_flight[tenant_id] = set()
        self._tenant_in_flight[tenant_id].add(task_id)

    def _untrack_tenant_in_flight(self, tenant_id: str, task_id: str) -> None:
        """Remove a task from a tenant's in-flight set."""
        if tenant_id in self._tenant_in_flight:
            self._tenant_in_flight[tenant_id].discard(task_id)

    # ------------------------------------------------------------------
    # Core scheduling operations
    # ------------------------------------------------------------------

    def enqueue(self, task: Dict, queue: str = "default", priority: int = 0) -> str:
        task_id = str(uuid4())
        task["id"] = task_id
        task["enqueued_at"] = time.time()
        task["retries"] = 0

        if queue not in self._queues:
            self._queues[queue] = PriorityQueue()
        self._queues[queue].push(task, priority)
        return task_id

    def schedule(self, task: Dict, delay: float, queue: str = "default", priority: int = 0) -> str:
        task_id = str(uuid4())
        task["id"] = task_id
        self._scheduled[task_id] = time.time() + delay
        return task_id

    async def dequeue(self, queue: str = "default", timeout: float = 1.0) -> Optional[Dict]:
        now = time.time()
        expired = [tid for tid, t in self._scheduled.items() if t <= now]
        for tid in expired:
            task = self._scheduled.pop(tid)
            if task:
                self.enqueue(task, queue)

        if queue in self._queues and len(self._queues[queue]) > 0:
            task = self._queues[queue].pop()
            if task:
                tenant_id = self._get_tenant(task)

                # Check per-tenant concurrency limit
                if not self._check_tenant_capacity(tenant_id):
                    logger.warning(
                        "Tenant %s concurrency limit reached; re-queuing task %s",
                        tenant_id, task["id"],
                    )
                    # Put the task back at the front of the queue
                    self._queues[queue].push(task, task.get("priority", 0))
                    return None

                self._in_flight[task["id"]] = task
                self._track_tenant_in_flight(tenant_id, task["id"])
                return task
        return None

    def complete(self, task_id: str) -> bool:
        task = self._in_flight.pop(task_id, None)
        if task is not None:
            tenant_id = self._get_tenant(task)
            self._untrack_tenant_in_flight(tenant_id, task_id)
            return True
        return False

    def fail(self, task_id: str, queue: str = "default") -> bool:
        task = self._in_flight.pop(task_id, None)
        if task:
            tenant_id = self._get_tenant(task)
            self._untrack_tenant_in_flight(tenant_id, task_id)

            task["retries"] += 1
            if task["retries"] < self._max_retries:
                self.enqueue(task, queue, priority=task.get("priority", 0))
                return True
        return False

    # ------------------------------------------------------------------
    # Recovery scanner
    # ------------------------------------------------------------------

    def recover(self, in_flight_snapshot: Dict[str, Dict]) -> Dict[str, List[Dict]]:
        """Recover in-flight state after a process restart.

        Parameters
        ----------
        in_flight_snapshot : dict
            Mapping of task_id -> task dict as it existed before the crash.

        Returns
        -------
        dict with keys ``"recovered"`` and ``"deferred"``, each a list of task dicts.
        Tasks that violate per-tenant concurrency limits are deferred (not
        re-admitted to in_flight) so that the scheduler can re-dispatch them
        later when capacity is available.
        """
        recovered: List[Dict] = []
        deferred: List[Dict] = []

        # Group by tenant so we can do atomic per-tenant admission
        by_tenant: Dict[str, List[Dict]] = {}
        for task_id, task in in_flight_snapshot.items():
            tenant_id = self._get_tenant(task)
            by_tenant.setdefault(tenant_id, []).append(task)

        for tenant_id, tasks in by_tenant.items():
            # Deduplicate: same task_id could appear more than once in a
            # corrupt snapshot — only keep the first occurrence.
            seen_ids: Set[str] = set()
            unique_tasks: List[Dict] = []
            for t in tasks:
                tid = t.get("id")
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    unique_tasks.append(t)
            tasks = unique_tasks

            limit = self._tenant_limits.get(tenant_id)
            already_in_flight = len(self._tenant_in_flight.get(tenant_id, set()))
            tenant_recovered_count = 0

            for task in tasks:
                task_id = task["id"]

                # Dedup: skip if already tracked (e.g. from a previous partial recovery)
                if task_id in self._in_flight:
                    audit_entry = {
                        "task_id": task_id,
                        "tenant_id": tenant_id,
                        "decision": "duplicate_skipped",
                        "timestamp": time.time(),
                    }
                    self._audit_log.append(audit_entry)
                    logger.info("Recovery skipped duplicate task %s for tenant %s", task_id, tenant_id)
                    continue

                # Check concurrency capacity (per-tenant)
                if limit is not None and (already_in_flight + tenant_recovered_count) >= limit:
                    # Would exceed tenant limit — defer
                    audit_entry = {
                        "task_id": task_id,
                        "tenant_id": tenant_id,
                        "decision": "deferred",
                        "reason": "tenant_concurrency_exceeded",
                        "limit": limit,
                        "already_in_flight": already_in_flight,
                        "timestamp": time.time(),
                    }
                    self._audit_log.append(audit_entry)
                    deferred.append(task)
                    logger.info(
                        "Recovery deferred task %s for tenant %s (limit=%d)",
                        task_id, tenant_id, limit,
                    )
                    continue

                # Admit
                self._in_flight[task_id] = task
                self._track_tenant_in_flight(tenant_id, task_id)
                tenant_recovered_count += 1
                audit_entry = {
                    "task_id": task_id,
                    "tenant_id": tenant_id,
                    "decision": "recovered",
                    "timestamp": time.time(),
                }
                self._audit_log.append(audit_entry)
                recovered.append(task)
                logger.info("Recovery admitted task %s for tenant %s", task_id, tenant_id)

        return {"recovered": recovered, "deferred": deferred}

    def get_audit_log(self) -> List[Dict]:
        """Return the list of audit entries recorded by recovery operations."""
        return list(self._audit_log)

    def get_tenant_in_flight_count(self, tenant_id: str) -> int:
        """Return the number of currently in-flight tasks for a tenant."""
        return len(self._tenant_in_flight.get(tenant_id, set()))

# 2019-04-25T08:37:12 update

# 2019-06-04T16:40:00 update

# 2019-07-11T12:01:28 update

# 2019-08-02T12:20:21 update

# 2019-08-23T10:38:50 update

# 2019-10-31T13:55:52 update

# 2019-11-04T20:12:32 update

# 2019-12-13T12:22:36 update

# 2020-02-01T10:32:37 update

# 2020-02-26T09:44:38 update

# 2020-03-09T19:00:55 update

# 2020-05-01T18:40:34 update

# 2020-05-12T15:10:31 update

# 2020-06-30T13:24:19 update

# 2020-09-22T16:00:45 update

# 2020-10-20T10:52:48 update

# 2020-10-21T12:18:08 update

# 2020-11-06T12:35:01 update

# 2020-12-09T08:09:33 update

# 2021-01-07T08:20:36 update

# 2021-10-02T15:23:16 update

# 2021-10-06T16:14:57 update

# 2021-10-06T09:27:41 update

# 2021-11-19T08:37:40 update

# 2022-03-01T16:39:54 update

# 2022-05-26T13:43:07 update

# 2022-06-02T10:50:58 update

# 2022-06-14T10:46:48 update

# 2022-07-31T16:44:34 update

# 2022-08-30T18:20:12 update

# 2022-11-04T14:47:03 update

# 2022-12-06T10:36:49 update

# 2022-12-22T13:21:12 update

# 2022-12-26T12:24:50 update

# 2023-03-09T08:09:55 update

# 2023-05-01T10:07:37 update

# 2023-06-08T14:32:15 update

# 2023-07-14T17:24:18 update

# 2023-12-14T08:38:31 update

# 2024-02-20T13:43:58 update

# 2024-03-24T08:52:42 update

# 2024-03-28T15:27:17 update

# 2024-03-29T18:10:33 update

# 2024-04-15T20:18:31 update

# 2024-05-27T13:11:52 update

# 2024-05-27T16:42:56 update

# 2024-06-20T13:03:45 update

# 2024-06-28T12:32:58 update

# 2024-07-10T14:10:16 update

# 2024-07-26T14:18:59 update

# 2024-08-12T08:21:05 update

# 2024-08-21T16:58:40 update

# 2024-09-27T19:54:30 update

# 2024-10-21T13:47:42 update

# 2024-11-11T09:19:27 update

# 2024-12-24T08:23:41 update

# 2025-02-14T10:35:15 update

# 2025-03-31T18:09:40 update

# 2025-06-21T17:32:49 update

# 2025-07-21T16:52:28 update

# 2025-08-20T19:45:16 update

# 2025-11-04T18:54:24 update

# 2025-12-09T20:17:36 update

# 2026-01-12T15:42:32 update

# 2026-01-23T14:41:20 update

# 2026-03-18T14:43:07 update

# 2026-04-13T11:43:19 update

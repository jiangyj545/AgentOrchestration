"""Workflow Manager — Defines and executes multi-step agent workflows."""

import logging
from collections import deque
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Set
from uuid import uuid4

logger = logging.getLogger(__name__)


class StepStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class WorkflowStep:
    def __init__(
        self,
        name: str,
        handler: Callable,
        dependencies: Optional[List[str]] = None,
        retries: int = 0,
        timeout: int = 300,
    ):
        self.id = str(uuid4())
        self.name = name
        self.handler = handler
        self.dependencies = dependencies or []
        self.retries = retries
        self.timeout = timeout
        self.status = StepStatus.PENDING
        self.result: Any = None
        self.error: Optional[str] = None


class Workflow:
    def __init__(self, name: str, description: str = ""):
        self.id = str(uuid4())
        self.name = name
        self.description = description
        self.steps: List[WorkflowStep] = []
        self._step_map: Dict[str, WorkflowStep] = {}
        self.status = StepStatus.PENDING

    def add_step(self, step: WorkflowStep) -> "Workflow":
        self.steps.append(step)
        self._step_map[step.id] = step
        return self

    def get_step(self, step_id: str) -> Optional[WorkflowStep]:
        return self._step_map.get(step_id)

    def _build_dependency_graph(self) -> Dict[str, Set[str]]:
        """Build adjacency list: step_id -> set of dependent step_ids (reverse deps)."""
        graph: Dict[str, Set[str]] = {step.id: set() for step in self.steps}
        for step in self.steps:
            for dep_id in step.dependencies:
                if dep_id in graph:
                    graph[dep_id].add(step.id)
        return graph

    def _detect_cycle(self) -> Optional[List[str]]:
        """DFS cycle detection. Returns the cycle path if found, else None."""
        WHITE, GRAY, BLACK = 0, 1, 2
        color: Dict[str, int] = {step.id: WHITE for step in self.steps}
        path: Dict[str, Optional[str]] = {step.id: None for step in self.steps}

        def dfs(node_id: str) -> Optional[List[str]]:
            color[node_id] = GRAY
            step = self._step_map.get(node_id)
            if not step:
                color[node_id] = BLACK
                return None
            for dep_id in step.dependencies:
                if dep_id not in self._step_map:
                    continue
                if color[dep_id] == GRAY:
                    # Reconstruct cycle
                    cycle = [dep_id]
                    cur = node_id
                    while cur != dep_id:
                        cycle.append(cur)
                        cur = path.get(cur)
                        if cur is None:
                            break
                    cycle.append(dep_id)
                    return list(reversed(cycle))
                if color[dep_id] == WHITE:
                    path[dep_id] = node_id
                    result = dfs(dep_id)
                    if result:
                        return result
            color[node_id] = BLACK
            return None

        for step in self.steps:
            if color[step.id] == WHITE:
                result = dfs(step.id)
                if result:
                    return result
        return None

    def validate(self) -> List[str]:
        """Validate the workflow graph. Returns list of error messages (empty = valid)."""
        errors: List[str] = []
        step_ids = {step.id for step in self.steps}

        # Check for missing dependencies
        for step in self.steps:
            for dep_id in step.dependencies:
                if dep_id not in step_ids:
                    errors.append(
                        f"Step '{step.name}' ({step.id}) depends on unknown step ID '{dep_id}'"
                    )

        # Check for cycles
        cycle = self._detect_cycle()
        if cycle:
            names = [
                (self._step_map[sid].name if sid in self._step_map else sid)
                for sid in cycle
            ]
            errors.append(f"Cyclic dependency detected: {' -> '.join(names)}")

        return errors


class WorkflowManager:
    def __init__(self):
        self._workflows: Dict[str, Workflow] = {}
        self._audit_log: List[Dict[str, Any]] = []

    def create_workflow(self, name: str, description: str = "") -> Workflow:
        workflow = Workflow(name, description)
        self._workflows[workflow.id] = workflow
        return workflow

    def get_workflow(self, workflow_id: str) -> Optional[Workflow]:
        return self._workflows.get(workflow_id)

    def list_workflows(self) -> List[Workflow]:
        return list(self._workflows.values())

    def delete_workflow(self, workflow_id: str) -> bool:
        return self._workflows.pop(workflow_id, None) is not None

    def _record_audit(
        self,
        workflow_id: str,
        step_id: str,
        event: str,
        detail: str = "",
    ) -> None:
        self._audit_log.append({
            "workflow_id": workflow_id,
            "step_id": step_id,
            "event": event,
            "detail": detail,
        })

    def execute_workflow(self, workflow_id: str) -> bool:
        workflow = self._workflows.get(workflow_id)
        if not workflow:
            return False

        # Validate before execution — reject invalid graphs early
        validation_errors = workflow.validate()
        if validation_errors:
            for err in validation_errors:
                logger.warning("Workflow %s validation failed: %s", workflow_id, err)
                self._record_audit(workflow_id, "", "validation_error", err)
            workflow.status = StepStatus.FAILED
            return False

        workflow.status = StepStatus.RUNNING
        completed: Set[str] = set()
        failed: Set[str] = set()

        # Build reverse dependency map (fan-in): step_id -> set of steps that depend on it
        dependents: Dict[str, Set[str]] = {step.id: set() for step in workflow.steps}
        for step in workflow.steps:
            for dep_id in step.dependencies:
                if dep_id in dependents:
                    dependents[dep_id].add(step.id)

        # Track which steps are blocked by unresolved dependencies
        remaining = set(workflow._step_map.keys())

        while remaining:
            # Find steps whose dependencies are all satisfied (fan-in ready)
            ready = []
            for step_id in remaining:
                step = workflow._step_map[step_id]
                unresolved = [
                    d for d in step.dependencies
                    if d in failed or (d in remaining and d not in completed)
                ]
                if not unresolved:
                    ready.append(step)

            if not ready:
                # All remaining steps are blocked by failures — fan-in deadlock
                for sid in list(remaining):
                    step = workflow._step_map[sid]
                    step.status = StepStatus.SKIPPED
                    step.error = "Skipped: dependency failure in fan-in join"
                    self._record_audit(
                        workflow_id, sid, "skipped",
                        f"Dependency failure preserved; step '{step.name}' skipped",
                    )
                    remaining.discard(sid)
                workflow.status = StepStatus.FAILED
                logger.warning(
                    "Workflow %s: fan-in join blocked, %d steps skipped",
                    workflow_id, len(failed),
                )
                break

            for step in ready:
                step.status = StepStatus.RUNNING
                try:
                    result = step.handler()
                    step.result = result
                    step.status = StepStatus.COMPLETED
                    completed.add(step.id)
                    self._record_audit(workflow_id, step.id, "completed", "")
                except Exception as e:
                    step.error = str(e)
                    step.status = StepStatus.FAILED
                    failed.add(step.id)
                    remaining.discard(step.id)
                    self._record_audit(
                        workflow_id, step.id, "failed",
                        f"Error: {str(e)[:200]}",
                    )
                    logger.error(
                        "Step '%s' (%s) failed: %s", step.name, step.id, e,
                    )
                finally:
                    remaining.discard(step.id)

        if failed:
            workflow.status = StepStatus.FAILED
            return False

        workflow.status = StepStatus.COMPLETED
        return True

# 2019-03-27T19:58:07 update

# 2019-05-09T09:42:56 update

# 2019-12-03T10:07:42 update

# 2020-01-16T18:43:28 update

# 2020-03-20T10:40:15 update

# 2020-04-17T15:36:50 update

# 2020-05-04T14:44:01 update

# 2020-06-16T13:17:31 update

# 2020-08-05T17:00:24 update

# 2020-09-04T08:29:23 update

# 2020-09-09T17:52:02 update

# 2020-10-23T10:57:44 update

# 2020-12-05T20:55:47 update

# 2021-01-15T19:23:40 update

# 2021-02-03T20:43:12 update

# 2021-03-16T12:26:47 update

# 2021-04-20T14:33:28 update

# 2021-10-14T15:03:32 update

# 2021-10-21T17:24:55 update

# 2021-11-16T17:01:08 update

# 2021-11-22T09:51:21 update

# 2021-12-21T16:15:47 update

# 2022-03-23T16:52:27 update

# 2022-12-21T09:25:50 update

# 2023-01-09T09:55:25 update

# 2023-01-13T11:06:15 update

# 2023-01-26T11:00:59 update

# 2023-02-23T08:56:54 update

# 2023-05-17T08:07:16 update

# 2023-06-06T17:09:34 update

# 2023-06-13T10:35:28 update

# 2023-08-24T20:36:06 update

# 2023-10-30T19:10:13 update

# 2024-01-02T08:27:25 update

# 2024-01-24T12:13:15 update

# 2024-02-08T13:35:49 update

# 2024-05-07T16:09:24 update

# 2024-05-11T09:48:46 update

# 2024-05-21T19:25:41 update

# 2024-06-05T12:00:30 update

# 2024-06-25T09:40:26 update

# 2024-09-17T13:49:39 update

# 2024-10-14T17:39:35 update

# 2024-11-27T20:14:35 update

# 2024-12-25T19:31:41 update

# 2025-01-16T13:15:09 update

# 2025-02-05T14:06:59 update

# 2025-02-17T20:55:11 update

# 2025-04-30T19:36:53 update

# 2025-07-17T10:14:40 update

# 2025-08-29T12:13:15 update

# 2025-09-03T13:51:11 update

# 2025-09-19T16:08:24 update

# 2025-11-27T08:38:12 update

# 2026-01-27T13:23:38 update

# 2026-01-28T11:22:50 update

"""Regression tests for fan-in join dependency resolution (issue #3259)."""

import pytest

from src.orchestrator.workflow import (
    StepStatus,
    Workflow,
    WorkflowManager,
    WorkflowStep,
)


class TestWorkflowFanInJoins:
    """Fan-in: multiple upstream steps converge into one downstream step."""

    def setup_method(self):
        self.manager = WorkflowManager()

    def test_fan_in_all_succeed(self):
        """Downstream step runs after all dependencies complete (fan-in join)."""
        wf = self.manager.create_workflow("fan-in-success")

        results = {"a": None, "b": None, "c": None}

        step_a = WorkflowStep("fetch-a", lambda: results.update(a=1) or "a_done")
        step_b = WorkflowStep("fetch-b", lambda: results.update(b=2) or "b_done")
        step_c = WorkflowStep(
            "merge",
            lambda: results.update(c=results["a"] + results["b"]) or "merged=" + str(results["c"]),
            dependencies=[step_a.id, step_b.id],
        )

        wf.add_step(step_a).add_step(step_b).add_step(step_c)

        assert self.manager.execute_workflow(wf.id)
        assert step_a.status == StepStatus.COMPLETED
        assert step_b.status == StepStatus.COMPLETED
        assert step_c.status == StepStatus.COMPLETED
        assert results == {"a": 1, "b": 2, "c": 3}

    def test_fan_in_failure_preserved_downstream_skipped(self):
        """If any dependency fails in fan-in join, downstream is SKIPPED."""
        wf = self.manager.create_workflow("fan-in-fail-skip")

        step_ok = WorkflowStep("ok-step", lambda: "ok")
        step_fail = WorkflowStep("fail-step", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        step_downstream = WorkflowStep(
            "downstream",
            lambda: "should not run",
            dependencies=[step_ok.id, step_fail.id],
        )

        wf.add_step(step_ok).add_step(step_fail).add_step(step_downstream)

        result = self.manager.execute_workflow(wf.id)
        assert result is False
        assert wf.status == StepStatus.FAILED
        assert step_ok.status == StepStatus.COMPLETED
        assert step_fail.status == StepStatus.FAILED
        assert step_downstream.status == StepStatus.SKIPPED
        assert "dependency failure" in step_downstream.error

    def test_fan_in_partial_failure_audit_trail(self):
        """Audit log records skip reason without exposing private data."""
        wf = self.manager.create_workflow("fan-in-audit")

        step_good = WorkflowStep("good", lambda: None)
        step_bad = WorkflowStep("bad", lambda: (_ for _ in ()).throw(ValueError("secret_token=abc")))
        step_consumer = WorkflowStep(
            "consumer",
            lambda: None,
            dependencies=[step_good.id, step_bad.id],
        )

        wf.add_step(step_good).add_step(step_bad).add_step(step_consumer)
        self.manager.execute_workflow(wf.id)

        audit_entries = [e for e in self.manager._audit_log if e["step_id"] == step_consumer.id]
        assert len(audit_entries) >= 1
        entry = audit_entries[0]
        assert entry["event"] == "skipped"
        assert "dependency failure" in entry["detail"].lower()
        assert "secret_token" not in entry["detail"]

    def test_sequential_no_deps_still_works(self):
        """Backward-compatible: steps with no deps all complete."""
        wf = self.manager.create_workflow("sequential")

        ran = []
        wf.add_step(WorkflowStep("first", lambda: ran.append("first")))
        wf.add_step(WorkflowStep("second", lambda: ran.append("second")))
        wf.add_step(WorkflowStep("third", lambda: ran.append("third")))

        assert self.manager.execute_workflow(wf.id)
        # All steps completed (order not guaranteed for independent steps)
        assert len(ran) == 3
        assert set(ran) == {"first", "second", "third"}
        assert wf.status == StepStatus.COMPLETED


class TestWorkflowGraphValidation:
    """Pre-dispatch graph validation rejects invalid workflows."""

    def setup_method(self):
        self.manager = WorkflowManager()

    def test_cycle_detected_rejected(self):
        """Cyclic dependency causes validation failure before execution."""
        wf = self.manager.create_workflow("cycle")

        step_a = WorkflowStep("a", lambda: None)
        step_b = WorkflowStep("b", lambda: None, dependencies=[step_a.id])
        step_c = WorkflowStep("c", lambda: None, dependencies=[step_b.id])
        step_a.dependencies.append(step_c.id)

        wf.add_step(step_a).add_step(step_b).add_step(step_c)

        errors = wf.validate()
        assert len(errors) == 1
        assert "cyclic" in errors[0].lower()

        result = self.manager.execute_workflow(wf.id)
        assert result is False
        assert wf.status == StepStatus.FAILED

    def test_missing_dependency_rejected(self):
        """Reference to non-existent step ID fails validation."""
        wf = self.manager.create_workflow("missing-dep")

        step = WorkflowStep("lonely", lambda: None, dependencies=["nonexistent-id"])
        wf.add_step(step)

        errors = wf.validate()
        assert len(errors) == 1
        assert "unknown" in errors[0].lower()

    def test_valid_dag_passes(self):
        """Well-formed DAG passes validation and executes correctly."""
        wf = self.manager.create_workflow("valid-dag")

        s1 = WorkflowStep("s1", lambda: "x")
        s2 = WorkflowStep("s2", lambda: "y", dependencies=[s1.id])
        s3 = WorkflowStep("s3", lambda: "z", dependencies=[s1.id])
        s4 = WorkflowStep("s4", lambda: s2.result + s3.result, dependencies=[s2.id, s3.id])

        wf.add_step(s1).add_step(s2).add_step(s3).add_step(s4)

        assert wf.validate() == []
        assert self.manager.execute_workflow(wf.id)
        assert s4.result == "yz"


class TestWorkflowDependencyFailureStatus:
    """Ensure failed dependency status is preserved across fan-in barrier."""

    def setup_method(self):
        self.manager = WorkflowManager()

    def test_multiple_failures_all_propagate(self):
        """If 2 of 3 dependencies fail, downstream still skips."""
        wf = self.manager.create_workflow("multi-fail")

        s1 = WorkflowStep("ok", lambda: "ok")
        s2 = WorkflowStep("fail1", lambda: (_ for _ in ()).throw(RuntimeError("err1")))
        s3 = WorkflowStep("fail2", lambda: (_ for _ in ()).throw(RuntimeError("err2")))
        s4 = WorkflowStep("consumer", lambda: None, dependencies=[s1.id, s2.id, s3.id])

        wf.add_step(s1).add_step(s2).add_step(s3).add_step(s4)

        assert self.manager.execute_workflow(wf.id) is False
        assert s4.status == StepStatus.SKIPPED
        assert s1.status == StepStatus.COMPLETED
        assert s2.status == StepStatus.FAILED
        assert s3.status == StepStatus.FAILED

    def test_deep_chain_failure_cascades(self):
        """Failure deep in chain cascades to all transitive dependents."""
        wf = self.manager.create_workflow("deep-cascade")

        s1 = WorkflowStep("root", lambda: (_ for _ in ()).throw(RuntimeError("root_fail")))
        s2 = WorkflowStep("mid", lambda: None, dependencies=[s1.id])
        s3 = WorkflowStep("leaf", lambda: None, dependencies=[s2.id])

        wf.add_step(s1).add_step(s2).add_step(s3)

        assert self.manager.execute_workflow(wf.id) is False
        assert s1.status == StepStatus.FAILED
        assert s2.status == StepStatus.SKIPPED
        assert s3.status == StepStatus.SKIPPED


class TestWorkflowEdgeCases:
    def setup_method(self):
        self.manager = WorkflowManager()

    def test_empty_workflow(self):
        wf = self.manager.create_workflow("empty")
        assert self.manager.execute_workflow(wf.id)
        assert wf.status == StepStatus.COMPLETED

    def test_single_step_no_deps(self):
        wf = self.manager.create_workflow("single")
        step = WorkflowStep("solo", lambda: 42)
        wf.add_step(step)
        assert self.manager.execute_workflow(wf.id)
        assert step.result == 42

    def test_diamond_dependency_pattern(self):
        wf = self.manager.create_workflow("diamond")
        trace = []
        a = WorkflowStep("a", lambda: trace.append("a"))
        b = WorkflowStep("b", lambda: trace.append("b"), dependencies=[a.id])
        c = WorkflowStep("c", lambda: trace.append("c"), dependencies=[a.id])
        d = WorkflowStep("d", lambda: trace.append("d"), dependencies=[b.id, c.id])
        wf.add_step(a).add_step(b).add_step(c).add_step(d)
        assert self.manager.execute_workflow(wf.id)
        assert trace.index("a") < trace.index("b")
        assert trace.index("a") < trace.index("c")
        assert trace.index("b") < trace.index("d")
        assert trace.index("c") < trace.index("d")

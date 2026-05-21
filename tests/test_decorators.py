"""Regression tests for SDK decorators — sync/async function handling (issue #1145)."""

import asyncio
import pytest
from src.sdk.decorators import task, on_event, agent


# ---------------------------------------------------------------------------
# task() decorator — sync function support
# ---------------------------------------------------------------------------

class TestTaskDecoratorSync:
    """Sync functions should work without raising TypeError on await."""

    def test_sync_task_returns_value(self):
        @task(name="sync_add")
        def add(a, b):
            return a + b

        result = asyncio.run(add(2, 3))
        assert result == 5

    def test_sync_task_sets_config(self):
        @task(name="sync_fn", retries=2, timeout=60)
        def my_sync():
            return "ok"

        assert my_sync.__task_config__["name"] == "sync_fn"
        assert my_sync.__task_config__["retries"] == 2
        assert my_sync.__task_config__["timeout"] == 60
        assert my_sync.__task_config__["is_async"] is False

    def test_sync_task_no_name_uses_function_name(self):
        @task()
        def default_name():
            return 1

        assert default_name.__task_config__["name"] == "default_name"

    def test_sync_task_with_kwargs(self):
        @task()
        def greet(name="world"):
            return f"hello {name}"

        result = asyncio.run(greet(name="test"))
        assert result == "hello test"


class TestTaskDecoratorAsync:
    """Async functions should still be awaited with timeout enforcement."""

    def test_async_task_returns_value(self):
        @task(name="async_add")
        async def add(a, b):
            return a + b

        result = asyncio.run(add(10, 20))
        assert result == 30

    def test_async_task_sets_is_async_true(self):
        @task()
        async def my_async():
            return "ok"

        assert my_async.__task_config__["is_async"] is True

    def test_async_task_timeout_raises(self):
        @task(timeout=1)
        async def slow():
            await asyncio.sleep(10)

        with pytest.raises(TimeoutError, match="timed out"):
            asyncio.run(slow())


# ---------------------------------------------------------------------------
# on_event() decorator — sync function support
# ---------------------------------------------------------------------------

class TestOnEventDecoratorSync:

    def test_sync_event_handler(self):
        @on_event("click")
        def handle_click(data):
            return f"clicked: {data}"

        assert handle_click.__event_handler__ == "click"
        result = asyncio.run(handle_click("btn1"))
        assert result == "clicked: btn1"

    def test_sync_event_handler_no_return(self):
        @on_event("load")
        def on_load():
            pass  # no return

        result = asyncio.run(on_load())
        assert result is None


class TestOnEventDecoratorAsync:

    def test_async_event_handler(self):
        @on_event("submit")
        async def handle_submit(data):
            return f"submitted: {data}"

        result = asyncio.run(handle_submit("form1"))
        assert result == "submitted: form1"


# ---------------------------------------------------------------------------
# agent() decorator — smoke test (unchanged by this fix)
# ---------------------------------------------------------------------------

class TestAgentDecorator:

    def test_agent_config(self):
        @agent(name="TestBot", version="2.0.0", description="Test agent")
        class MyAgent:
            pass

        assert MyAgent.__agent_config__["name"] == "TestBot"
        assert MyAgent.__agent_config__["version"] == "2.0.0"

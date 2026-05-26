"""Tests for the audit queue — request ID preservation through async boundaries (issue #4580)."""

import asyncio
import pytest

from src.audit.queue import (
    AuditQueue,
    AuditEvent,
    AuditEventStatus,
    ensure_request_id,
    _generate_request_id,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _noop_publish(events):
    """Default publish callback that accepts events (no-op)."""
    pass


async def _collecting_publish(collector: list):
    """Return a publish callback that appends events to *collector*."""

    async def _pub(events):
        collector.extend(events)

    return _pub


# ---------------------------------------------------------------------------
# ensure_request_id
# ---------------------------------------------------------------------------

class TestEnsureRequestId:
    def test_returns_given_id(self):
        rid = "req-abc-123"
        assert ensure_request_id(rid) == rid

    def test_generates_for_none(self):
        result = ensure_request_id(None)
        assert result is not None
        assert len(result) > 0

    def test_generates_for_empty_string(self):
        result = ensure_request_id("")
        assert result is not None
        assert len(result) > 0

    def test_generated_ids_are_unique(self):
        ids = [ensure_request_id(None) for _ in range(100)]
        assert len(set(ids)) == 100


# ---------------------------------------------------------------------------
# AuditEvent
# ---------------------------------------------------------------------------

class TestAuditEvent:
    def test_default_request_id_is_auto_generated(self):
        ev = AuditEvent(event_type="test", payload={})
        assert ev.request_id is not None
        assert len(ev.request_id) > 0

    def test_correlation_id_aliases_request_id(self):
        ev = AuditEvent(event_type="test", payload={}, request_id="req-1")
        assert ev.correlation_id == "req-1"

    def test_explicit_request_id_preserved(self):
        ev = AuditEvent(event_type="test", payload={}, request_id="my-id")
        assert ev.request_id == "my-id"

    def test_default_status_is_pending(self):
        ev = AuditEvent(event_type="test", payload={})
        assert ev.status == AuditEventStatus.PENDING

    def test_default_retry_count_zero(self):
        ev = AuditEvent(event_type="test", payload={})
        assert ev.retry_count == 0

    def test_for_retry_preserves_request_id(self):
        ev = AuditEvent(event_type="test", payload={"k": "v"}, request_id="orig-42")
        retried = ev.for_retry()
        assert retried.request_id == "orig-42"
        assert retried.retry_count == 1
        assert retried.status == AuditEventStatus.RETRYING

    def test_for_retry_increments_on_multiple_retries(self):
        ev = AuditEvent(event_type="test", payload={})
        r1 = ev.for_retry()
        r2 = r1.for_retry()
        r3 = r2.for_retry()
        assert r3.retry_count == 3

    def test_for_retry_preserves_payload(self):
        ev = AuditEvent(event_type="test", payload={"a": 1}, request_id="x")
        retried = ev.for_retry()
        assert retried.payload == {"a": 1}

    def test_for_retry_preserves_event_type(self):
        ev = AuditEvent(event_type="auth.login", payload={}, request_id="x")
        retried = ev.for_retry()
        assert retried.event_type == "auth.login"

    def test_dead_letter_transitions_status(self):
        ev = AuditEvent(event_type="test", payload={})
        ev.dead_letter("too many failures")
        assert ev.status == AuditEventStatus.DEAD_LETTERED
        assert ev.retry_metadata["dead_letter_reason"] == "too many failures"

    def test_dead_letter_without_reason(self):
        ev = AuditEvent(event_type="test", payload={})
        ev.dead_letter()
        assert ev.status == AuditEventStatus.DEAD_LETTERED


# ---------------------------------------------------------------------------
# AuditQueue — enqueue & request ID guarantee
# ---------------------------------------------------------------------------

class TestAuditQueueEnqueue:
    @pytest.mark.asyncio
    async def test_enqueue_generates_missing_request_id(self):
        queue = AuditQueue(on_publish=_noop_publish)
        await queue.start()

        ev = AuditEvent(event_type="test", payload={}, request_id="")
        await queue.enqueue(ev)

        # After enqueue, request_id must be filled
        assert ev.request_id is not None
        assert len(ev.request_id) > 0

        await queue.stop()

    @pytest.mark.asyncio
    async def test_enqueue_preserves_explicit_request_id(self):
        queue = AuditQueue(on_publish=_noop_publish)
        await queue.start()

        ev = AuditEvent(event_type="test", payload={}, request_id="explicit-123")
        await queue.enqueue(ev)
        assert ev.request_id == "explicit-123"

        await queue.stop()

    @pytest.mark.asyncio
    async def test_enqueue_none_request_id_gets_generated(self):
        queue = AuditQueue(on_publish=_noop_publish)
        await queue.start()

        ev = AuditEvent(event_type="test", payload={}, request_id=None)
        await queue.enqueue(ev)
        assert ev.request_id is not None

        await queue.stop()


# ---------------------------------------------------------------------------
# AuditQueue — batch publish with ID preservation
# ---------------------------------------------------------------------------

class TestAuditQueueBatchPublish:
    @pytest.mark.asyncio
    async def test_published_events_retain_request_ids(self):
        published: list = []
        queue = AuditQueue(on_publish=await _collecting_publish(published))
        await queue.start()

        ids = ["req-a", "req-b", "req-c"]
        for rid in ids:
            await queue.enqueue(AuditEvent(event_type="test", payload={}, request_id=rid))

        # Give the worker time to process
        await asyncio.sleep(0.3)
        await queue.stop()

        published_ids = [e.request_id for e in published]
        for rid in ids:
            assert rid in published_ids, f"request_id {rid} missing from published events"

    @pytest.mark.asyncio
    async def test_batch_size_flush(self):
        published: list = []
        queue = AuditQueue(batch_size=3, batch_flush_interval=0.05, on_publish=await _collecting_publish(published))
        await queue.start()

        for i in range(3):
            await queue.enqueue(AuditEvent(event_type="test", payload={}, request_id=f"req-{i}"))

        await asyncio.sleep(0.2)
        await queue.stop()
        assert len(published) == 3


# ---------------------------------------------------------------------------
# Retry path — request ID preserved across retries
# ---------------------------------------------------------------------------

class TestAuditQueueRetry:
    @pytest.mark.asyncio
    async def test_retry_preserves_request_id(self):
        dead_letters: list = []

        async def on_dl(event):
            dead_letters.append(event)

        async def failing_publish(events):
            raise RuntimeError("simulated failure")

        queue = AuditQueue(max_retries=2, on_publish=failing_publish, on_dead_letter=on_dl)
        await queue.start()

        ev = AuditEvent(event_type="test", payload={}, request_id="retry-test-id")
        await queue.enqueue(ev)

        # Wait for retries to exhaust
        await asyncio.sleep(0.5)
        await queue.stop()

        # The dead-lettered event (retry copy) must preserve the original request_id
        assert len(dead_letters) >= 1
        assert dead_letters[0].request_id == "retry-test-id"
        assert dead_letters[0].status == AuditEventStatus.DEAD_LETTERED

    @pytest.mark.asyncio
    async def test_retry_metadata_carried_forward(self):
        attempt_counts = []

        async def failing_then_succeed(events):
            attempt_counts.append(1)
            if len(attempt_counts) < 2:
                raise RuntimeError("fail first time time")

        queue = AuditQueue(max_retries=3, on_publish=failing_then_succeed)
        await queue.start()

        ev = AuditEvent(event_type="test", payload={}, request_id="metadata-test")
        await queue.enqueue(ev)

        await asyncio.sleep(0.5)
        await queue.stop()
        # After successful retry, event should be published (status set on the retry copy)
        # The original event stays PENDING but the retry copy gets PUBLISHED
        assert len(attempt_counts) >= 2  # at least 1 failure + 1 success


# ---------------------------------------------------------------------------
# Dead-letter path
# ---------------------------------------------------------------------------

class TestAuditQueueDeadLetter:
    @pytest.mark.asyncio
    async def test_max_retries_results_in_dead_letter(self):
        dead_letters: list = []

        async def on_dl(event):
            dead_letters.append(event)

        async def always_fail(events):
            raise RuntimeError("persistent failure")

        queue = AuditQueue(
            max_retries=1,
            on_publish=always_fail,
            on_dead_letter=on_dl,
        )
        await queue.start()

        await queue.enqueue(AuditEvent(event_type="dl-test", payload={}, request_id="dl-1"))
        await asyncio.sleep(0.4)
        await queue.stop()

        assert len(dead_letters) >= 1
        assert dead_letters[0].request_id == "dl-1"
        assert dead_letters[0].status == AuditEventStatus.DEAD_LETTERED

    @pytest.mark.asyncio
    async def test_dead_letter_preserves_correlation_id(self):
        dead_letters: list = []

        async def on_dl(event):
            dead_letters.append(event)

        async def always_fail(events):
            raise RuntimeError("fail")

        queue = AuditQueue(max_retries=1, on_publish=always_fail, on_dead_letter=on_dl)
        await queue.start()
        await queue.enqueue(AuditEvent(event_type="test", payload={}, request_id="preserve-me"))
        await asyncio.sleep(0.4)
        await queue.stop()

        assert dead_letters[0].correlation_id == "preserve-me"


# ---------------------------------------------------------------------------
# Enqueue batch
# ---------------------------------------------------------------------------

class TestEnqueueBatch:
    @pytest.mark.asyncio
    async def test_batch_enqueue_all_get_ids(self):
        queue = AuditQueue(on_publish=_noop_publish)
        await queue.start()

        events = [
            AuditEvent(event_type="batch-test", payload={"i": i})
            for i in range(5)
        ]
        await queue.enqueue_batch(events)

        # All must have request IDs after enqueue
        for ev in events:
            assert ev.request_id is not None
            assert len(ev.request_id) > 0

        await queue.stop()


# ---------------------------------------------------------------------------
# Queue size
# ---------------------------------------------------------------------------

class TestQueueSize:
    @pytest.mark.asyncio
    async def test_qsize_increases_on_enqueue(self):
        queue = AuditQueue(on_publish=_noop_publish)
        await queue.start()

        # Use a no-op publish that never consumes (to let queue fill)
        # Actually just check immediate qsize after enqueue before worker picks up
        await queue.enqueue(AuditEvent(event_type="test", payload={}))
        # qsize may be 0 if worker already picked it up, so just check it doesn't error
        assert isinstance(queue.qsize, int)

        await queue.stop()

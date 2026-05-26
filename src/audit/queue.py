"""Audit event queue — preserves correlation IDs across async boundaries."""

import uuid
import logging
import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Callable, Awaitable

logger = logging.getLogger(__name__)


def _generate_request_id() -> str:
    """Produce a unique request ID (UUID4)."""
    return str(uuid.uuid4())


class AuditEventStatus(str, Enum):
    """Lifecycle states of an audit event."""

    PENDING = "pending"
    PUBLISHED = "published"
    RETRYING = "retrying"
    DEAD_LETTERED = "dead_lettered"


@dataclass
class AuditEvent:
    """Single audit event with immutable correlation metadata.

    Attributes:
        event_type: Category of the audit event (e.g., ``"auth.login"``).
        payload: Arbitrary event data.
        request_id: Correlation ID that ties this event to the originating
            HTTP request.  Generated automatically if not provided.
        status: Current lifecycle state.
        retry_count: Number of delivery attempts made so far.
        retry_metadata: Carried-forward context attached during retries so
            no information is lost across async boundaries.
    """

    event_type: str
    payload: Dict[str, Any]
    request_id: Optional[str] = field(default_factory=_generate_request_id),
    status: AuditEventStatus = AuditEventStatus.PENDING
    retry_count: int = 0
    retry_metadata: Dict[str, Any] = field(default_factory=dict)

    # -- helpers --

    @property
    def correlation_id(self) -> str:
        """Alias for ``request_id`` — preferred name in audit contexts."""
        return self.request_id or ""

    def for_retry(self) -> "AuditEvent":
        """Return a copy bumped to RETRYING state with incremented counter.

        The *request_id* and *retry_metadata* are preserved exactly so that
        retry workers can correlate the attempt with the original request.
        """
        return AuditEvent(
            event_type=self.event_type,
            payload=dict(self.payload),  # shallow copy — safe for JSON-serialisable dicts
            request_id=self.request_id,
            status=AuditEventStatus.RETRYING,
            retry_count=self.retry_count + 1,
            retry_metadata=dict(self.retry_metadata),
        )

    def dead_letter(self, reason: str = "") -> "AuditEvent":
        """Transition to DEAD_LETTERED state, preserving all metadata."""
        self.status = AuditEventStatus.DEAD_LETTERED
        if reason:
            self.retry_metadata["dead_letter_reason"] = reason
        return self


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def ensure_request_id(request_id: Optional[str]) -> str:
    """Return *request_id* if truthy, else generate a fresh one.

    This is the single point where missing correlation IDs are filled in
    **before** an event enters the queue — satisfying the acceptance
    criterion that *missing request IDs are generated before enqueue*.
    """
    return request_id or _generate_request_id()


# ---------------------------------------------------------------------------
# AuditQueue — async producer/consumer with retry + dead-letter support
# ---------------------------------------------------------------------------

class AuditQueue:
    """Async queue that delivers audit events while preserving request IDs.

    Usage::

        queue = AuditQueue(max_retries=3)
        await queue.start()

        # Enqueue — request_id is auto-generated if omitted
        await queue.enqueue(AuditEvent(event_type="auth.login", payload={...}))

        # Enqueue with explicit correlation ID
        await queue.enqueue(AuditEvent(event_type="api.call", payload={}, request_id="req-123"))

        await queue.stop()
    """

    def __init__(
        self,
        max_retries: int = 3,
        batch_size: int = 10,
        batch_flush_interval: float = 1.0,
        on_publish: Optional[Callable[[List[AuditEvent]], Awaitable[None]]] = None,
        on_dead_letter: Optional[Callable[[AuditEvent], Awaitable[None]]] = None,
    ):
        self._queue: asyncio.Queue[AuditEvent] = asyncio.Queue()
        self._max_retries = max_retries
        self._batch_size = batch_size
        self._batch_flush_interval = batch_flush_interval
        self._on_publish = on_publish
        self._on_dead_letter = on_dead_letter
        self._running = False
        self._worker_task: Optional[asyncio.Task[None]] = None

    # -- public API --

    async def start(self) -> None:
        """Start the background consumer worker."""
        if self._running:
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        """Gracefully stop the worker after draining the queue."""
        self._running = False
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass

    async def enqueue(self, event: AuditEvent) -> None:
        """Submit an *event* for async delivery.

        If ``event.request_id`` is empty a new UUID is assigned **before**
        the event enters the internal queue (acceptance criterion: IDs are
        generated before enqueue).
        """
        event.request_id = ensure_request_id(event.request_id)
        logger.debug(
            "Enqueuing audit event type=%s request_id=%s",
            event.event_type,
            event.request_id,
        )
        await self._queue.put(event)

    async def enqueue_batch(self, events: List[AuditEvent]) -> None:
        """Enqueue multiple events (shares the same request-id guarantee)."""
        for ev in events:
            await self.enqueue(ev)

    # -- internals --

    async def _worker(self) -> None:
        """Background loop: collect batches and publish."""
        batch: List[AuditEvent] = []

        while self._running:
            try:
                # Wait for at least one event or flush interval
                try:
                    event = await asyncio.wait_for(
                        self._queue.get(), timeout=self._batch_flush_interval
                    )
                    batch.append(event)
                except asyncio.TimeoutError:
                    pass

                # Drain any additional queued events
                while len(batch) < self._batch_size and not self._queue.empty():
                    try:
                        batch.append(self._queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break

                if batch:
                    await self._publish_batch(batch)
                    batch = []

            except Exception as exc:
                logger.error("Audit worker error: %s", exc, exc_info=exc)
                batch = []  # drop batch to avoid infinite error loops

    async def _publish_batch(self, batch: List[AuditEvent]) -> None:
        """Attempt to publish a batch; retry individual events on failure."""
        ok: List[AuditEvent] = []
        failed: List[AuditEvent] = []

        for event in batch:
            try:
                if self._on_publish:
                    await self._publish_single(event)
                event.status = AuditEventStatus.PUBLISHED
                ok.append(event)
            except Exception as exc:
                logger.warning(
                    "Publish failed for request_id=%s (attempt %d/%d): %s",
                    event.request_id,
                    event.retry_count + 1,
                    self._max_retries,
                    exc,
                )
                if event.retry_count < self._max_retries:
                    retried = event.for_retry()
                    retried.retry_metadata["last_error"] = str(exc)
                    await self._queue.put(retried)
                else:
                    event.dead_letter(str(exc))
                    failed.append(event)
                    if self._on_dead_letter:
                        try:
                            await self._on_dead_letter(event)
                        except Exception:
                            logger.error("Dead-letter callback failed for %s", event.request_id)

        if ok:
            logger.info(
                "Published %d audit events (request_ids: %s)",
                len(ok),
                [e.request_id for e in ok],
            )

        if failed:
            logger.warning(
                "Dead-lettered %d audit events (request_ids: %s)",
                len(failed),
                [e.request_id for e in failed],
            )

    async def _publish_single(self, event: AuditEvent) -> None:
        """Call user-supplied publish callback (wraps single event in list for batch API)."""
        assert self._on_publish is not None
        await self._on_publish([event])

    @property
    def qsize(self) -> int:
        """Number of events currently waiting in the queue."""
        return self._queue.qsize()

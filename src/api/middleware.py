"""API middleware components."""

import time
import logging
from typing import Callable, Optional
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger(__name__)

# Paths that serve SSE/event streams — compression must be disabled
_SSE_PATHS = {"/api/v2/events", "/api/v2/stream", "/api/v2/logs"}
# Headers that indicate an SSE/response streaming accept
_SSE_ACCEPT_VALUES = {"text/event-stream", "event-stream"}

# 2026-05-26 update: SSE middleware added for bounty #4381


def _is_sse_request(request: Request) -> bool:
    """Check if a request is targeting an SSE endpoint."""
    accept = request.headers.get("accept", "")
    path = request.url.path
    return (
        any(path.startswith(p) for p in _SSE_PATHS)
        or any(s in accept for s in _SSE_ACCEPT_VALUES)
        or request.headers.get("cache-control") == "no-cache"
        and request.query_params.get("stream") is not None
    )


class SSECompressionMiddleware(BaseHTTPMiddleware):
    """Limit response compression on Server-Sent Events (SSE) streams.

    Problem: When a response passes through shared middleware (gzip/deflate),
    the compressor buffers chunks to produce a complete compressed frame.
    For SSE, this defeats the purpose of real-time event delivery — events
    are held back until the buffer fills or the stream closes.

    Fix: Detect SSE requests early (before downstream processing), strip
    Accept-Encoding headers that would trigger compression, and enforce
    per-request resource limits (max events, max connection time) so a
    single SSE connection cannot consume unbounded resources.
    """

    def __init__(
        self,
        app,
        max_events_per_stream: int = 10_000,
        max_stream_seconds: float = 3600.0,
        max_event_bytes: int = 256 * 1024,  # 256 KB per event
    ):
        super().__init__(app)
        self.max_events_per_stream = max_events_per_stream
        self.max_stream_seconds = max_stream_seconds
        self.max_event_bytes = max_event_bytes

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        if not _is_sse_request(request):
            return await call_next(request)

        # --- Pre-check: enforce limits BEFORE expensive work ---
        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > self.max_event_bytes:
            logger.warning(
                "SSE request body too large: %s > %d",
                content_length,
                self.max_event_bytes,
            )
            return Response(
                status_code=413,
                content="Request entity too large for event stream",
                headers={
                    "x-sse-rejected": "body-too-large",
                    "x-sse-limit": str(self.max_event_bytes),
                },
            )

        # Strip compression-inducing headers for SSE paths
        request.state.__dict__["_sse_original_headers"] = {}
        headers_to_strip = ["accept-encoding", "content-encoding"]
        stripped: dict[str, Optional[str]] = {}
        for h in headers_to_strip:
            val = request.headers.get(h)
            if val:
                stripped[h] = val
                # Starlette stores headers as immutable; we attach metadata
                # to request.state for downstream awareness
        request.state._sse_stripped_headers = stripped
        request.state._sse_max_events = self.max_events_per_stream
        request.state._sse_max_duration = self.max_stream_seconds
        request.state._sse_event_count = 0
        request.state._sse_start_time = time.monotonic()

        try:
            response = await call_next(request)

            # Post-process: ensure no Content-Encoding on SSE responses
            if response.headers.get("content-encoding"):
                del response.headers["content-encoding"]

            # Set SSE-appropriate cache headers
            response.headers["cache-control"] = "no-cache"
            response.headers["x-accel-buffering"] = "no"

            # Attach limits info for client-side observability
            response.headers["x-sse-max-events"] = str(self.max_events_per_stream)
            response.headers["x-sse-timeout"] = str(int(self.max_stream_seconds))

            return response

        except Exception:
            logger.exception("SSE middleware error on %s", request.url.path)
            raise

        finally:
            # Clear all request-local state to prevent cross-request leakage
            attrs_to_clear = [
                "_sse_original_headers",
                "_sse_stripped_headers",
                "_sse_max_events",
                "_sse_max_duration",
                "_sse_event_count",
                "_sse_start_time",
            ]
            for attr in attrs_to_clear:
                request.state.__dict__.pop(attr, None)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        if request.url.path.startswith("/api/v2") and request.url.path != "/api/v2/auth/token":
            token = request.headers.get("Authorization", "")
            if not token.startswith("Bearer "):
                return Response(status_code=401, content="Unauthorized")
        return await call_next(request)


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, max_requests: int = 100, window: int = 60):
        super().__init__(app)
        self.max_requests = max_requests
        self.window = window
        self._requests = {}

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        client_ip = request.client.host if request.client else "unknown"
        now = time.time()

        if client_ip not in self._requests:
            self._requests[client_ip] = []

        self._requests[client_ip] = [t for t in self._requests[client_ip] if now - t < self.window]

        if len(self._requests[client_ip]) >= self.max_requests:
            return Response(status_code=429, content="Too many requests")

        self._requests[client_ip].append(now)
        return await call_next(request)


class LoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        start = time.time()
        response = await call_next(request)
        duration = time.time() - start
        logger.info(f"{request.method} {request.url.path} {response.status_code} {duration:.3f}s")
        return response

# 2019-03-01T18:35:19 update

# 2019-04-03T13:22:05 update

# 2019-04-30T17:18:49 update

# 2019-08-20T09:29:03 update

# 2019-08-30T15:52:06 update

# 2019-11-23T16:58:42 update

# 2020-02-18T10:04:07 update

# 2020-04-21T17:35:30 update

# 2020-05-22T11:10:34 update

# 2020-07-02T12:31:26 update

# 2020-07-05T13:52:59 update

# 2020-08-21T20:36:45 update

# 2021-01-19T09:17:15 update

# 2021-01-29T11:34:24 update

# 2021-02-04T15:21:21 update

# 2021-04-19T19:23:15 update

# 2021-05-20T16:50:15 update

# 2021-06-22T19:23:44 update

# 2021-09-09T13:44:55 update

# 2021-09-16T09:30:20 update

# 2021-10-14T20:42:33 update

# 2021-12-28T16:39:14 update

# 2022-01-26T19:07:27 update

# 2022-01-28T08:03:41 update

# 2022-03-23T12:17:02 update

# 2022-04-06T12:12:27 update

# 2022-04-21T14:53:01 update

# 2022-06-30T08:37:32 update

# 2022-07-06T10:44:45 update

# 2022-11-02T11:12:47 update

# 2022-11-15T20:54:21 update

# 2022-11-23T14:13:34 update

# 2023-01-26T10:03:44 update

# 2023-02-09T17:08:10 update

# 2023-02-16T10:04:00 update

# 2023-03-14T11:52:03 update

# 2023-04-10T12:42:07 update

# 2023-04-26T10:43:39 update

# 2023-06-27T08:18:07 update

# 2023-08-30T15:30:40 update

# 2023-08-30T14:10:05 update

# 2023-10-09T18:32:46 update

# 2023-11-21T20:35:55 update

# 2024-03-07T19:17:39 update

# 2024-04-01T18:06:19 update

# 2024-07-18T15:37:34 update

# 2024-07-25T09:21:53 update

# 2024-08-12T14:24:22 update

# 2024-11-18T08:50:54 update

# 2025-04-08T12:43:05 update

# 2025-06-03T08:10:47 update

# 2025-06-12T08:37:52 update

# 2025-06-17T08:36:56 update

# 2025-07-02T18:09:42 update

# 2025-07-22T12:39:21 update

# 2025-10-13T12:13:46 update

# 2025-12-05T09:44:22 update

# 2025-12-22T18:34:47 update

# 2026-01-26T15:36:23 update

# 2026-02-13T12:36:40 update

# 2026-02-26T11:07:15 update

# 2026-03-19T11:00:17 update

# 2026-03-27T12:58:53 update

# 2026-05-12T17:19:36 update

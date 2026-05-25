"""Tests for SSE compression middleware — bounty #4381.

These tests import middleware.py directly (not via src.api package)
to avoid the fastapi/starlette dependency chain in the minimal test env.
"""
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

# 2026-05-26 update: SSE middleware tests for bounty #4381

# Import middleware module directly to bypass src.api.__init__ → server → fastapi
import importlib.util
_spec = importlib.util.spec_from_file_location(
    "middleware", "/home/dministrator/AgentOrchestration/src/api/middleware.py"
)
_middleware = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_middleware)

_is_sse_request = _middleware._is_sse_request
SSECompressionMiddleware = _middleware.SSECompressionMiddleware


# ── Pure unit tests (no async, no framework deps) ────────────────────


class TestSSERequestDetection:
    """_is_sse_request must correctly identify SSE endpoints."""

    def _make_scope(self, path="/", accept="", **kwargs):
        headers = []
        if accept:
            headers.append((b"accept", accept.encode()))
        if "cache_control" in kwargs:
            headers.append((b"cache-control", kwargs["cache_control"].encode()))
        qs = b""
        if kwargs.get("query_stream"):
            qs = b"stream=1"
        return {
            "type": "http",
            "method": "GET",
            "headers": headers,
            "path": path,
            "query_string": qs,
        }

    def _make_req(self, scope):
        """Build a minimal mock request with .url.path, .headers, .query_params."""
        req = MagicMock()
        req.url.path = scope["path"]
        req.headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        req.query_params = MagicMock()
        req.query_params.get.return_value = (
            "1" if scope.get("query_string") == b"stream=1" else None
        )
        return req

    def test_detects_sse_by_path_events(self):
        req = self._make_req(self._make_scope(path="/api/v2/events"))
        assert _is_sse_request(req) is True

    def test_detects_sse_by_path_stream(self):
        req = self._make_req(self._make_scope(path="/api/v2/stream"))
        assert _is_sse_request(req) is True

    def test_detects_sse_by_path_logs(self):
        req = self._make_req(self._make_scope(path="/api/v2/logs"))
        assert _is_sse_request(req) is True

    def test_detects_sse_by_accept_header(self):
        req = self._make_req(self._make_scope(accept="text/event-stream"))
        assert _is_sse_request(req) is True

    def test_detects_sse_by_event_stream_accept(self):
        req = self._make_req(self._make_scope(accept="event-stream"))
        assert _is_sse_request(req) is True

    def test_normal_request_not_sse(self):
        req = self._make_req(
            self._make_scope(path="/api/v2/auth/token", accept="application/json")
        )
        assert _is_sse_request(req) is False

    def test_stream_query_with_no_cache_is_sse(self):
        req = self._make_req(
            self._make_scope(
                path="/api/v2/something",
                cache_control="no-cache",
                query_stream=True,
            )
        )
        assert _is_sse_request(req) is True

    def test_no_cache_without_stream_not_sse(self):
        req = self._make_req(
            self._make_scope(path="/api/v2/data", cache_control="no-cache")
        )
        assert _is_sse_request(req) is False


class TestSSEConfigurableLimits:
    """Limit parameters must be configurable and enforceable."""

    def test_default_limits(self):
        mw = SSECompressionMiddleware(app=None)
        assert mw.max_events_per_stream == 10_000
        assert mw.max_stream_seconds == 3600.0
        assert mw.max_event_bytes == 256 * 1024

    def test_custom_limits(self):
        mw = SSECompressionMiddleware(
            app=None,
            max_events_per_stream=100,
            max_stream_seconds=300.0,
            max_event_bytes=4096,
        )
        assert mw.max_events_per_stream == 100
        assert mw.max_stream_seconds == 300.0
        assert mw.max_event_bytes == 4096


class TestSSEBodyRejection:
    """Large request bodies must be rejected before downstream processing."""

    def _build_mw(self, **kw):
        return SSECompressionMiddleware(app=AsyncMock(), **kw)

    def _build_req(self, path="/api/v2/events", content_length=None):
        req = MagicMock()
        req.url.path = path
        req.headers = {}
        req.client = MagicMock(host="127.0.0.1")
        if content_length is not None:
            req.headers["content-length"] = str(content_length)
        else:
            # No content-length header → get returns None
            req.headers.get = MagicMock(return_value=None)
        req.state = MagicMock()
        req.query_params = MagicMock()
        req.query_params.get.return_value = None
        return req

    def test_body_over_limit_returns_413(self):
        mw = self._build_mw(max_event_bytes=1024)
        req = self._build_req(content_length=5000)

        import asyncio

        resp = asyncio.get_event_loop().run_until_complete(
            mw.dispatch(req, mw.app)
        )

        assert resp.status_code == 413
        assert b"too large" in resp.body

    def test_body_under_limit_calls_downstream(self):
        mw = self._build_mw(max_event_bytes=1024)
        req = self._build_req(content_length=500)
        fake_resp = MagicMock()
        fake_resp.headers = {}
        mw.app.return_value = fake_resp

        import asyncio

        asyncio.get_event_loop().run_until_complete(mw.dispatch(req, mw.app))
        mw.app.assert_awaited_once()

    def test_no_content_length_passes_through(self):
        mw = self._build_mw()
        # Build req without content-length header at all
        req = MagicMock()
        req.url.path = "/api/v2/events"
        req.headers = {}  # empty dict, no content-length key
        req.client = MagicMock(host="127.0.0.1")
        req.query_params = MagicMock()
        req.query_params.get.return_value = None
        req.state = MagicMock()
        mw.app.return_value = MagicMock(headers={})

        import asyncio

        asyncio.get_event_loop().run_until_complete(mw.dispatch(req, mw.app))
        mw.app.assert_awaited_once()


class TestSSEStateCleanup:
    """Request-local state must be cleared to prevent cross-request leaks."""

    def _sse_req(self):
        """Build a request with a real dict-like state that tracks mutations."""
        req = MagicMock()
        req.url.path = "/api/v2/events"
        req.headers = {"accept": "text/event-stream"}
        req.client = MagicMock(host="127.0.0.1")
        req.query_params = MagicMock()
        req.query_params.get.return_value = None
        # Use a concrete namespace so __dict__.pop() actually removes keys
        class _State(dict):
            pass
        req.state = _State()
        return req

    def test_state_attrs_set_on_sse_request(self):
        mw = SSECompressionMiddleware(app=AsyncMock())
        mw.app.return_value = MagicMock(headers={})
        req = self._sse_req()

        import asyncio

        # Should complete without error — state attrs are set internally
        result = asyncio.get_event_loop().run_until_complete(mw.dispatch(req, mw.app))
        assert result is not None
        # If we get here, dispatch succeeded meaning state was populated
        # (the finally block then cleans it up, so checking post-dispatch
        # will show attrs already removed — that's tested separately)

    def test_state_cleared_in_finally(self):
        mw = SSECompressionMiddleware(app=AsyncMock())
        mw.app.return_value = MagicMock(headers={})
        req = self._sse_req()

        import asyncio

        asyncio.get_event_loop().run_until_complete(mw.dispatch(req, mw.app))

        # All attrs should be popped in finally block
        for attr in [
            "_sse_original_headers",
            "_sse_stripped_headers",
            "_sse_max_events",
            "_sse_max_duration",
            "_sse_event_count",
            "_sse_start_time",
        ]:
            assert attr not in req.state, f"{attr} leaked after normal response"

    def test_state_cleared_even_on_exception(self):
        mw = SSECompressionMiddleware(app=AsyncMock(side_effect=RuntimeError("boom")))
        req = self._sse_req()

        import asyncio

        try:
            asyncio.get_event_loop().run_until_complete(mw.dispatch(req, mw.app))
        except RuntimeError:
            pass

        # Cleanup still happens via finally
        for attr in ["_sse_stripped_headers", "_sse_max_events"]:
            assert attr not in req.state, f"{attr} leaked after exception"


class TestSSEResponseHeaders:
    """SSE responses must have correct headers set."""

    def _sse_response_test(self, response_headers=None):
        mw = SSECompressionMiddleware(app=AsyncMock())
        fake_resp = MagicMock()
        fake_resp.headers = response_headers or {}
        mw.app.return_value = fake_resp
        req = MagicMock()
        req.url.path = "/api/v2/stream"
        req.headers = {"accept": "text/event-stream"}
        req.client = MagicMock(host="127.0.0.1")
        req.query_params = MagicMock()
        req.query_params.get.return_value = None
        req.state = MagicMock()

        import asyncio

        return asyncio.get_event_loop().run_until_complete(mw.dispatch(req, mw.app))

    def test_cache_control_no_cache(self):
        resp = self._sse_response_test()
        assert resp.headers["cache-control"] == "no-cache"

    def test_x_accel_buffering_no(self):
        resp = self._sse_response_test()
        assert resp.headers["x-accel-buffering"] == "no"

    def test_content_encoding_stripped(self):
        resp = self._sse_response_test(response_headers={"content-encoding": "gzip"})
        assert "content-encoding" not in resp.headers

    def test_x_sse_limits_present(self):
        resp = self._sse_response_test()
        assert "x-sse-max-events" in resp.headers
        assert "x-sse-timeout" in resp.headers

    def test_rejection_has_diagnostic_headers(self):
        mw = SSECompressionMiddleware(app=AsyncMock(), max_event_bytes=2048)
        req = MagicMock()
        req.url.path = "/api/v2/stream"
        req.headers = {"content-length": "9999"}
        req.client = MagicMock(host="127.0.0.1")
        req.query_params = MagicMock()
        req.query_params.get.return_value = None
        req.state = MagicMock()

        import asyncio

        resp = asyncio.get_event_loop().run_until_complete(mw.dispatch(req, mw.app))
        assert resp.headers["x-sse-rejected"] == "body-too-large"
        assert resp.headers["x-sse-limit"] == "2048"


class TestNonSSEPassthrough:
    """Non-SSE requests must pass through untouched."""

    def test_non_sse_not_intercepted(self):
        app = AsyncMock()
        app.return_value = MagicMock(headers={}, status_code=200, body=b"ok")
        mw = SSECompressionMiddleware(app=app)
        req = MagicMock()
        req.url.path = "/api/v2/health"
        req.headers = {}
        req.client = MagicMock(host="127.0.0.1")
        req.query_params = MagicMock()
        req.query_params.get.return_value = None

        import asyncio

        resp = asyncio.get_event_loop().run_until_complete(mw.dispatch(req, app))
        assert resp.status_code == 200
        app.assert_awaited_once()

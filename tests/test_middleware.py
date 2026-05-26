"""Tests for API middleware components, especially MethodMiddleware (issue #4694)."""

import pytest
from unittest.mock import AsyncMock

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Route

from src.api.middleware import MethodMiddleware, ALLOWED_METHODS


# ---------------------------------------------------------------------------
# Helper: build a minimal Starlette app with MethodMiddleware so we avoid
# importing create_app (which triggers a broken AgentStatus import chain).
# ---------------------------------------------------------------------------

def _make_app():
    """Return a TestClient-wrapped Starlette app with MethodMiddleware installed."""

    async def health(request):
        import json
        return Response(json.dumps({"status": "healthy"}), media_type="application/json")

    app = Starlette(routes=[Route("/health", health)])
    app.add_middleware(MethodMiddleware)
    return TestClient(app, raise_server_exceptions=False)


class TestMethodMiddleware:
    """Verify that unsafe HTTP methods are blocked before reaching handlers."""

    @pytest.fixture
    def client(self):
        return _make_app()

    # --- Allowed methods must pass through ---

    @pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
    def test_allowed_methods_pass(self, client, method):
        """Every standard method should NOT be rejected by MethodMiddleware."""
        req = getattr(client, method.lower())
        resp = req("/health")
        # MethodMiddleware returns "Method X not allowed"; Starlette's own 405 is "Method Not Allowed"
        assert resp.text != f"Method {method} not allowed", f"{method} was blocked by MethodMiddleware"

    def test_get_health(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200

    # --- Unsafe methods must be blocked with 405 ---

    @pytest.mark.parametrize("unsafe_method", ["TRACE", "CONNECT"])
    def test_unsafe_methods_blocked(self, client, unsafe_method):
        """TRACE and CONNECT must be rejected with 405."""
        resp = client.request(unsafe_method, "/health")
        assert resp.status_code == 405
        assert "not allowed" in resp.text.lower()

    def test_trace_blocked_on_api_path(self, client):
        """TRACE on any route should be 405."""
        resp = client.request("TRACE", "/api/something")
        assert resp.status_code == 405

    # --- Response headers ---

    def test_allow_header_present(self, client):
        """Blocked response must include Allow header listing accepted methods."""
        resp = client.request("TRACE", "/health")
        assert resp.status_code == 405
        allow = resp.headers.get("allow", "")
        for m in ["GET", "POST", "OPTIONS"]:
            assert m in allow, f"Allow header missing {m}: {allow}"

    # --- Isolation: no state leak after a blocked request ---

    def test_blocked_then_allowed(self, client):
        """A blocked TRACE followed by a normal GET should work normally."""
        blocked = client.request("TRACE", "/health")
        assert blocked.status_code == 405

        ok = client.get("/health")
        assert ok.status_code == 200


class TestAllowedMethodsConstant:
    """Verify the ALLOWED_METHODS set is well-formed."""

    def test_does_not_include_trace(self):
        assert "TRACE" not in ALLOWED_METHODS

    def test_does_not_include_connect(self):
        assert "CONNECT" not in ALLOWED_METHODS

    def test_includes_all_standard_methods(self):
        standard = {"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"}
        assert standard == ALLOWED_METHODS

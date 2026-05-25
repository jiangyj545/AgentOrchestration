"""Tests for websocket token auth (issue #4479)."""

import pytest
from fastapi.testclient import TestClient
from src.api.server import create_app


@pytest.fixture
def client():
    app = create_app()
    return TestClient(app)


class TestWSTokenAuth:
    """Require auth on websocket token minting — no unauthenticated access."""

    def test_ws_token_requires_auth(self, client):
        """POST /api/v2/auth/ws-token without Bearer token → 401."""
        r = client.post("/api/v2/auth/ws-token")
        assert r.status_code == 401

    def test_ws_token_invalid_auth(self, client):
        """POST /api/v2/auth/ws-token with malformed header → 401."""
        r = client.post("/api/v2/auth/ws-token", headers={"Authorization": "Basic abc"})
        assert r.status_code == 401

    def test_ws_token_mint_valid(self, client):
        """POST /api/v2/auth/ws-token with valid Bearer → 200 + token."""
        r = client.post(
            "/api/v2/auth/ws-token",
            headers={"Authorization": "Bearer test-identity-4479"},
        )
        assert r.status_code == 200
        data = r.json()
        assert "token" in data
        assert data["token"].startswith("ws_v1.")
        assert "expires_in" in data

    def test_ws_token_validate_requires_auth(self, client):
        """GET /api/v2/auth/ws-token/validate without auth → 401."""
        r = client.get("/api/v2/auth/ws-token/validate?token=fake")
        assert r.status_code == 401

    def test_ws_token_validate_not_found(self, client):
        """Validate a non-existent token → 404."""
        r = client.get(
            "/api/v2/auth/ws-token/validate?token=ws_v1.fake.sig",
            headers={"Authorization": "Bearer anyone"},
        )
        assert r.status_code == 404

    def test_ws_token_mint_then_validate(self, client):
        """Full flow: mint token, then validate it successfully."""
        mint_r = client.post(
            "/api/v2/auth/ws-token",
            headers={"Authorization": "Bearer user-xyz"},
        )
        assert mint_r.status_code == 200
        token = mint_r.json()["token"]

        val_r = client.get(
            f"/api/v2/auth/ws-token/validate?token={token}",
            headers={"Authorization": "Bearer user-xyz"},
        )
        assert val_r.status_code == 200
        data = val_r.json()
        assert data["valid"] is True
        assert data["identity"] == "user-xyz"

    def test_public_auth_token_still_works(self, client):
        """GET /api/v2/auth/token remains public (no auth required)."""
        r = client.get("/api/v2/auth/token")
        # Should not be 401 — this endpoint stays public
        assert r.status_code != 401

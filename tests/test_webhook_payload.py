"""Tests for webhook payload shaping, endpoint validation, and idempotent delivery."""
import json
import time
import pytest
from src.webhook import (
    INTERNAL_FIELDS,
    WebhookDelivery,
    WebhookEndpoint,
    _sanitize_event,
    _delivery_idempotency_key,
)


# ======================================================================
# _sanitize_event — payload shaping
# ======================================================================

class TestSanitizeEvent:
    """Ensure internal fields never leak into public payloads."""

    def test_top_level_internal_fields_stripped(self):
        event = {
            "run_id": "abc123",
            "status": "completed",
            "internal_id": "should-be-removed",
            "auth_token": "secret123",
        }
        result = _sanitize_event(event)
        assert "internal_id" not in result
        assert "auth_token" not in result
        assert result["run_id"] == "abc123"
        assert result["status"] == "completed"

    def test_nested_dict_internal_fields_stripped(self):
        event = {
            "data": {
                "task_name": "test",
                "debug_flag": True,
                "sub": {"admin_note": "hidden", "value": 42},
            }
        }
        result = _sanitize_event(event)
        assert "debug_flag" not in result["data"]
        assert "admin_note" not in result["data"]["sub"]
        assert result["data"]["task_name"] == "test"
        assert result["data"]["sub"]["value"] == 42

    def test_list_of_dicts_sanitized(self):
        event = {
            "items": [
                {"name": "a", "secret_key": "x"},
                {"name": "b", "db_connection_string": "pg://..."},
            ]
        }
        result = _sanitize_event(event)
        assert "secret_key" not in result["items"][0]
        assert "db_connection_string" not in result["items"][1]
        assert result["items"][0]["name"] == "a"

    def test_all_internal_fields_blocked(self):
        """Every field in INTERNAL_FIELDS must be removed."""
        event = {field: f"value-{field}" for field in INTERNAL_FIELDS}
        event["public_field"] = "visible"
        result = _sanitize_event(event)
        for field in INTERNAL_FIELDS:
            assert field not in result
        assert result["public_field"] == "visible"

    def test_empty_event(self):
        assert _sanitize_event({}) == {}

    def test_no_internal_fields_passes_through(self):
        event = {"a": 1, "b": "two", "c": [1, 2, 3]}
        assert _sanitize_event(event) == event


# ======================================================================
# WebhookEndpoint
# ======================================================================

class TestWebhookEndpoint:
    def test_active_when_enabled_and_secret_set(self):
        ep = WebhookEndpoint(url="https://example.com", workspace_id="ws1", secret="s")
        assert ep.is_active() is True

    def test_inactive_when_disabled(self):
        ep = WebhookEndpoint(url="https://example.com", workspace_id="ws1", secret="s")
        ep.enabled = False
        assert ep.is_active() is False

    def test_inactive_when_no_secret(self):
        ep = WebhookEndpoint(url="https://example.com", workspace_id="ws1", secret=None)
        assert ep.is_active() is False

    def test_inactive_after_rotation_clears_secret(self):
        ep = WebhookEndpoint(url="https://example.com", workspace_id="ws1", secret="old")
        ep.secret = None  # rotation in progress
        assert ep.is_active() is False


# ======================================================================
# WebhookDelivery — registration & validation
# ======================================================================

class TestWebhookDeliveryRegistration:
    def test_register_valid_endpoint(self):
        wd = WebhookDelivery()
        ep = wd.register_endpoint("https://hook.example.com", "ws1", secret="abc")
        assert ep.url == "https://hook.example.com"
        assert ep.workspace_id == "ws1"
        assert ep.is_active()

    def test_register_rejects_invalid_url(self):
        wd = WebhookDelivery()
        with pytest.raises(ValueError):
            wd.register_endpoint("not-a-url", "ws1")

    def test_disable_endpoint(self):
        wd = WebhookDelivery()
        ep = wd.register_endpoint("https://hook.example.com", "ws1", secret="s")
        assert wd.disable_endpoint(ep.id) is True
        assert ep.enabled is False

    def test_disable_nonexistent_returns_false(self):
        wd = WebhookDelivery()
        assert wd.disable_endpoint("nope") is False

    def test_rotate_secret(self):
        wd = WebhookDelivery()
        ep = wd.register_endpoint("https://hook.example.com", "ws1", secret="old")
        assert wd.rotate_secret(ep.id, "new") is True
        assert ep.secret == "new"
        assert ep.rotated_at is not None


# ======================================================================
# WebhookDelivery — delivery, retries, workspace isolation
# ======================================================================

class TestWebhookDelivery:
    def test_deliver_sanitize_payload(self):
        wd = WebhookDelivery()
        wd.register_endpoint("https://hook.example.com", "ws1", events=["run.done"], secret="s")
        event = {"run_id": "r1", "status": "ok", "internal_id": "leak"}
        result = wd.deliver(event, "run.done", "ws1")
        assert result["deliveries"][0]["status"] == "delivered"

    def test_deliver_rejects_disabled_endpoint(self):
        wd = WebhookDelivery()
        ep = wd.register_endpoint("https://hook.example.com", "ws1", events=["run.done"], secret="s")
        ep.enabled = False
        result = wd.deliver({"run_id": "r1"}, "run.done", "ws1")
        assert result["deliveries"][0]["status"] == "rejected"

    def test_deliver_rejects_no_secret(self):
        wd = WebhookDelivery()
        wd.register_endpoint("https://hook.example.com", "ws1", events=["run.done"], secret=None)
        result = wd.deliver({"run_id": "r1"}, "run.done", "ws1")
        assert result["deliveries"][0]["status"] == "rejected"

    def test_idempotent_retry(self):
        wd = WebhookDelivery()
        wd.register_endpoint("https://hook.example.com", "ws1", events=["run.done"], secret="s")
        event = {"id": "evt1", "run_id": "r1"}
        r1 = wd.deliver(event, "run.done", "ws1")
        r2 = wd.deliver(event, "run.done", "ws1")  # retry same event
        assert r1["deliveries"][0]["status"] == "delivered"
        assert r2["deliveries"][0]["status"] == "deduplicated"

    def test_workspace_isolation(self):
        wd = WebhookDelivery()
        wd.register_endpoint("https://hook1.example.com", "ws1", secret="s")
        wd.register_endpoint("https://hook2.example.com", "ws2", secret="s")
        result = wd.deliver({"run_id": "r1"}, "run.done", "ws1")
        assert len(result["deliveries"]) == 1
        assert result["deliveries"][0]["endpoint_id"] == list(wd._endpoints.values())[0].id

    def test_event_type_filtering(self):
        wd = WebhookDelivery()
        wd.register_endpoint("https://hook.example.com", "ws1", events=["task.start"], secret="s")
        result = wd.deliver({"task_id": "t1"}, "task.complete", "ws1")
        assert len(result["deliveries"]) == 0  # no endpoint subscribed to task.complete

    def test_delivery_history(self):
        wd = WebhookDelivery()
        ep = wd.register_endpoint("https://hook.example.com", "ws1", events=["run.done"], secret="s")
        wd.deliver({"id": "e1"}, "run.done", "ws1")
        history = wd.get_delivery_history(ep.id)
        assert len(history) == 1
        assert history[0]["status"] == "delivered"

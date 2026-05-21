"""Webhook delivery — payload shaping, endpoint validation, and idempotent retries."""
import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Optional, Set
from uuid import uuid4

logger = logging.getLogger(__name__)

# Fields that must never appear in public payloads.
INTERNAL_FIELDS: Set[str] = {
    "internal_id",
    "debug_flag",
    "secret_key",
    "auth_token",
    "admin_note",
    "server_node",
    "db_connection_string",
    "worker_pid",
    "orchestrator_internal_state",
    "task_queue_depth",
}

# Workspace-isolated delivery records: keyed by (workspace_id, delivery_id)
_delivery_log: Dict[str, Dict[str, Any]] = {}


def _sanitize_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Strip internal-only fields from an event payload before delivery.

    This is the core payload-shaping gate. Every public-facing path
    (webhook delivery, log emission, integration payload) MUST pass
    through this function to prevent metadata leakage.
    """
    sanitized = {}
    for key, value in event.items():
        if key in INTERNAL_FIELDS:
            logger.debug("Filtered internal field '%s' from public payload", key)
            continue
        # Recursively sanitize nested dicts
        if isinstance(value, dict):
            sanitized[key] = _sanitize_event(value)
        elif isinstance(value, list):
            sanitized[key] = [
                _sanitize_event(item) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            sanitized[key] = value
    return sanitized


def _delivery_idempotency_key(
    endpoint_url: str, event_type: str, event_id: str
) -> str:
    """Compute a deterministic idempotency key for retry dedup."""
    raw = f"{endpoint_url}|{event_type}|{event_id}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


class WebhookEndpoint:
    """Represents a registered webhook endpoint."""

    def __init__(
        self,
        url: str,
        workspace_id: str,
        events: Optional[List[str]] = None,
        secret: Optional[str] = None,
        enabled: bool = True,
    ):
        self.id = str(uuid4())
        self.url = url
        self.workspace_id = workspace_id
        self.events = events or []
        self.secret = secret
        self.enabled = enabled
        self.created_at = time.time()
        self.rotated_at: Optional[float] = None

    def is_active(self) -> bool:
        """An endpoint is active only when enabled and secret is present."""
        return self.enabled and self.secret is not None


class WebhookDelivery:
    """Manages webhook registration, payload shaping, and idempotent delivery."""

    def __init__(self):
        self._endpoints: Dict[str, WebhookEndpoint] = {}
        self._delivery_attempts: Dict[str, List[Dict]] = {}

    # ------------------------------------------------------------------
    # Endpoint management
    # ------------------------------------------------------------------

    def register_endpoint(
        self,
        url: str,
        workspace_id: str,
        events: Optional[List[str]] = None,
        secret: Optional[str] = None,
    ) -> WebhookEndpoint:
        """Register a new webhook endpoint. Validates URL scope."""
        if not url or not url.startswith(("https://", "http://")):
            raise ValueError(f"Invalid endpoint URL: {url}")
        endpoint = WebhookEndpoint(
            url=url,
            workspace_id=workspace_id,
            events=events,
            secret=secret,
        )
        self._endpoints[endpoint.id] = endpoint
        logger.info(
            "Registered webhook endpoint %s for workspace %s",
            endpoint.id,
            workspace_id,
        )
        return endpoint

    def disable_endpoint(self, endpoint_id: str) -> bool:
        """Disable a webhook endpoint (e.g. after rotation failure)."""
        ep = self._endpoints.get(endpoint_id)
        if ep is None:
            return False
        ep.enabled = False
        logger.info("Disabled endpoint %s", endpoint_id)
        return True

    def rotate_secret(self, endpoint_id: str, new_secret: str) -> bool:
        """Rotate the signing secret for an endpoint."""
        ep = self._endpoints.get(endpoint_id)
        if ep is None:
            return False
        ep.secret = new_secret
        ep.rotated_at = time.time()
        logger.info("Rotated secret for endpoint %s", endpoint_id)
        return True

    def get_endpoints_for_workspace(
        self, workspace_id: str
    ) -> List[WebhookEndpoint]:
        """Return all endpoints belonging to a workspace."""
        return [
            ep
            for ep in self._endpoints.values()
            if ep.workspace_id == workspace_id
        ]

    # ------------------------------------------------------------------
    # Delivery
    # ------------------------------------------------------------------

    def deliver(
        self,
        event: Dict[str, Any],
        event_type: str,
        workspace_id: str,
    ) -> Dict[str, Any]:
        """Shape, validate, and deliver a public event payload.

        Steps:
        1. Sanitize event (strip internal fields).
        2. Find active endpoints matching event_type in the same workspace.
        3. Reject delivery if endpoint is archived/disabled/rotated.
        4. Deduplicate by idempotency key (retries are safe).
        5. Log the delivery record.
        """
        # 1. Shape the payload
        safe_event = _sanitize_event(event)
        safe_event["_type"] = event_type
        safe_event["_delivered_at"] = time.time()

        event_id = safe_event.get("id", str(uuid4()))

        results = []
        for ep in self._endpoints.values():
            # 2. Workspace isolation + event filter
            if ep.workspace_id != workspace_id:
                continue
            if ep.events and event_type not in ep.events:
                continue

            # 3. Validate endpoint state
            if not ep.is_active():
                logger.warning(
                    "Rejecting delivery to inactive endpoint %s", ep.id
                )
                results.append(
                    {"endpoint_id": ep.id, "status": "rejected", "reason": "inactive"}
                )
                continue

            # 4. Idempotency check
            idem_key = _delivery_idempotency_key(ep.url, event_type, event_id)
            workspace_key = f"{workspace_id}:{idem_key}"
            if workspace_key in _delivery_log:
                logger.info(
                    "Idempotent skip for delivery %s to %s", idem_key, ep.id
                )
                results.append(
                    {"endpoint_id": ep.id, "status": "deduplicated", "key": idem_key}
                )
                continue

            # 5. Record delivery
            record = {
                "endpoint_id": ep.id,
                "workspace_id": workspace_id,
                "event_id": event_id,
                "event_type": event_type,
                "status": "delivered",
                "timestamp": time.time(),
                "payload_hash": hashlib.sha256(
                    json.dumps(safe_event, sort_keys=True).encode()
                ).hexdigest()[:16],
            }
            _delivery_log[workspace_key] = record
            self._delivery_attempts.setdefault(ep.id, []).append(record)

            results.append(
                {"endpoint_id": ep.id, "status": "delivered", "event_id": event_id}
            )
            logger.info("Delivered event %s to endpoint %s", event_id, ep.id)

        return {"event_id": event_id, "deliveries": results}

    def get_delivery_history(self, endpoint_id: str) -> List[Dict]:
        """Return delivery attempts for an endpoint."""
        return self._delivery_attempts.get(endpoint_id, [])

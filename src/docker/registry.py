"""Docker Registry Namespace Validation for release scripts.

Validates registry host and namespace against an approved allowlist
before any image push operation. Prevents publishing to unintended
or unapproved registry namespaces.
"""

import re
import logging
from dataclasses import dataclass, field
from typing import FrozenSet, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Default approved registries and their allowed namespaces
DEFAULT_ALLOWED_REGISTRIES: FrozenSet[str] = frozenset({
    "ghcr.io",
    "docker.io",
    "registry.gitlab.com",
})

DEFAULT_ALLOWED_NAMESPACES: FrozenSet[str] = frozenset({
    "orchestration-agent",
    "agent-orchestration",
})

# Tag format: alphanumeric, dots, hyphens, underscores; max 128 chars
TAG_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")


@dataclass(frozen=True)
class RegistryTarget:
    """Immutable representation of a validated registry target."""

    host: str
    namespace: str
    image: str
    tag: str

    def image_ref(self) -> str:
        """Return the full image reference (no secrets)."""
        return f"{self.host}/{self.namespace}/{self.image}:{self.tag}"

    def __str__(self) -> str:
        return self.image_ref()


@dataclass
class RegistryAllowlist:
    """Configurable allowlist for registry hosts and namespaces."""

    allowed_hosts: FrozenSet[str] = field(default_factory=lambda: DEFAULT_ALLOWED_REGISTRIES)
    allowed_namespaces: FrozenSet[str] = field(default_factory=lambda: DEFAULT_ALLOWED_NAMESPACES)

    def is_host_allowed(self, host: str) -> bool:
        """Check if a registry host is in the allowlist."""
        return host.lower().strip() in self.allowed_hosts

    def is_namespace_allowed(self, namespace: str) -> bool:
        """Check if a namespace is in the allowlist."""
        return namespace.lower().strip() in self.allowed_namespaces


class ReleasePushValidator:
    """Validates image references before Docker push operations.

    Performs two-stage validation:
    1. Tag format validation (syntax check)
    2. Registry + namespace allowlist check (security check)

    Both must pass before a push is permitted.
    """

    def __init__(self, allowlist: Optional[RegistryAllowlist] = None):
        self._allowlist = allowlist or RegistryAllowlist()
        self._validated_targets: List[RegistryTarget] = []

    @property
    def validated_targets(self) -> Tuple[RegistryTarget, ...]:
        """Return all targets that passed validation (immutable)."""
        return tuple(self._validated_targets)

    def validate_tag(self, tag: str) -> Tuple[bool, str]:
        """Validate tag format.

        Returns:
            (is_valid, error_message)
        """
        if not tag:
            return False, "Tag must not be empty"
        if len(tag) > 128:
            return False, f"Tag too long ({len(tag)} > 128 max)"
        if not TAG_PATTERN.match(tag):
            return False, (
                f"Invalid tag format: '{tag}'. "
                "Tags may contain only alphanumeric characters, dots, hyphens, and underscores."
            )
        return True, ""

    def parse_image_ref(self, image_ref: str) -> Optional[Tuple[str, str, str, str]]:
        """Parse a full image reference into (host, namespace, image, tag).

        Supports formats:
          host/namespace/image:tag
          host/namespace/image

        Returns None if the reference cannot be parsed.
        """
        if not image_ref:
            return None

        # Strip leading/trailing whitespace
        image_ref = image_ref.strip()

        # Split tag off the end
        tag = "latest"
        if ":" in image_ref:
            parts = image_ref.rsplit(":", 1)
            if "/" not in parts[-1]:  # colon is tag separator, not port
                image_ref = parts[0]
                tag = parts[-1]

        # Expect: host/namespace/image
        segments = image_ref.split("/")
        if len(segments) < 3:
            logger.warning("Cannot parse image ref (expected host/namespace/image): %s", image_ref)
            return None

        host = segments[0]
        namespace = segments[1]
        image = "/".join(segments[2:])  # handle nested image paths

        return (host, namespace, image, tag)

    def validate(self, image_ref: str) -> Tuple[bool, str, Optional[RegistryTarget]]:
        """Full validation pipeline: parse → tag check → allowlist check.

        Returns:
            (is_valid, error_message, validated_target_or_none)
        """
        # Stage 1: Parse
        parsed = self.parse_image_ref(image_ref)
        if not parsed:
            return False, f"Cannot parse image reference: '{image_ref}'", None

        host, namespace, image, tag = parsed

        # Stage 2: Validate tag format
        tag_ok, tag_err = self.validate_tag(tag)
        if not tag_ok:
            return False, f"Tag validation failed: {tag_err}", None

        # Stage 3: Check registry host allowlist
        if not self._allowlist.is_host_allowed(host):
            return False, (
                f"Registry host '{host}' is not in the approved allowlist. "
                f"Allowed: {sorted(self._allowlist.allowed_hosts)}"
            ), None

        # Stage 4: Check namespace allowlist
        if not self._allowlist.is_namespace_allowed(namespace):
            return False, (
                f"Namespace '{namespace}' is not approved for pushes. "
                f"Allowed: {sorted(self._allowlist.allowed_namespaces)}"
            ), None

        # All checks passed
        target = RegistryTarget(host=host, namespace=namespace, image=image, tag=tag)
        self._validated_targets.append(target)
        logger.info("Release target validated: %s", target.image_ref())
        return True, "", target

    def validate_batch(self, image_refs: List[str]) -> Tuple[List[RegistryTarget], List[str]]:
        """Validate multiple image references.

        Returns:
            (passed_targets, error_messages)
        """
        passed: List[RegistryTarget] = []
        errors: List[str] = []

        for ref in image_refs:
            ok, err, target = self.validate(ref)
            if ok and target:
                passed.append(target)
            else:
                errors.append(err or f"Unknown error validating '{ref}'")

        return passed, errors


def build_release_summary(targets: List[RegistryTarget]) -> str:
    """Build a human-readable release summary without sensitive values.

    Args:
        targets: Validated registry targets.

    Returns:
        Summary string suitable for CI logs.
    """
    if not targets:
        return "No release targets validated."

    lines = ["Release Summary:", "=" * 40]
    for t in targets:
        lines.append(f"  ✓ {t.image_ref()}")
    lines.append(f"Total: {len(targets)} image(s)")
    return "\n".join(lines)


# 2026-05-24T10:00:00 update

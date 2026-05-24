"""Tests for Docker Registry Namespace Validation (Issue #3688)."""

import pytest

from src.docker.registry import (
    DEFAULT_ALLOWED_NAMESPACES,
    DEFAULT_ALLOWED_REGISTRIES,
    RegistryAllowlist,
    RegistryTarget,
    ReleasePushValidator,
    build_release_summary,
    TAG_PATTERN,
)


class TestTagValidation:
    """Test tag format validation."""

    def setup_method(self):
        self.validator = ReleasePushValidator()

    def test_valid_simple_tag(self):
        ok, err = self.validator.validate_tag("v1.0.0")
        assert ok is True
        assert err == ""

    def test_valid_tag_with_dots_and_hyphens(self):
        ok, _ = self.validator.validate_tag("2026.05.24-beta.1")
        assert ok is True

    def test_valid_128_char_tag(self):
        tag = "a" * 128
        ok, _ = self.validator.validate_tag(tag)
        assert ok is True

    def test_empty_tag_rejected(self):
        ok, err = self.validator.validate_tag("")
        assert ok is False
        assert "empty" in err.lower()

    def test_too_long_tag_rejected(self):
        tag = "a" * 129
        ok, err = self.validator.validate_tag(tag)
        assert ok is False
        assert "too long" in err.lower()

    def test_invalid_characters_rejected(self):
        ok, err = self.validator.validate_tag("tag with spaces")
        assert ok is False
        assert "Invalid tag format" in err

    def test_tag_with_special_chars_rejected(self):
        ok, _ = self.validator.validate_tag("tag@bad!")
        assert ok is False

    def test_tag_with_unicode_rejected(self):
        ok, _ = self.validator.validate_tag("标签v1")
        assert ok is False


class TestImageRefParsing:
    """Test image reference parsing."""

    def setup_method(self):
        self.validator = ReleasePushValidator()

    def parse(self, ref):
        return self.validator.parse_image_ref(ref)

    def test_standard_ref(self):
        result = self.parse("ghcr.io/orchestration-agent/app:v1.0")
        assert result == ("ghcr.io", "orchestration-agent", "app", "v1.0")

    def test_ref_without_tag_defaults_to_latest(self):
        result = self.parse("docker.io/namespace/image")
        assert result == ("docker.io", "namespace", "image", "latest")

    def test_nested_image_path(self):
        result = self.parse("ghcr.io/org/team/subdir/image:2.0")
        assert result is not None
        assert result[0] == "ghcr.io"
        assert result[1] == "org"
        assert result[3] == "2.0"

    def test_empty_ref_returns_none(self):
        assert self.parse("") is None

    def test_insufficient_segments_returns_none(self):
        assert self.parse("just-image") is None
        assert self.parse("namespace/image") is None

    def test_whitespace_stripped(self):
        result = self.parse("  ghcr.io/ns/img:tag  ")
        assert result is not None
        assert result[0] == "ghcr.io"


class TestRegistryAllowlist:
    """Test allowlist configuration and checks."""

    def test_default_hosts_populated(self):
        allowlist = RegistryAllowlist()
        assert len(allowlist.allowed_hosts) > 0
        assert "ghcr.io" in allowlist.allowed_hosts

    def test_default_namespaces_populated(self):
        allowlist = RegistryAllowlist()
        assert len(allowlist.allowed_namespaces) > 0
        assert "orchestration-agent" in allowlist.allowed_namespaces

    def test_custom_allowlist(self):
        custom = RegistryAllowlist(
            allowed_hosts=frozenset({"my-registry.com"}),
            allowed_namespaces=frozenset({"myteam"}),
        )
        assert custom.is_host_allowed("my-registry.com")
        assert not custom.is_host_allowed("ghcr.io")
        assert custom.is_namespace_allowed("myteam")
        assert not custom.is_namespace_allowed("orchestration-agent")

    def test_host_check_case_insensitive(self):
        allowlist = RegistryAllowlist()
        assert allowlist.is_host_allowed("GHCR.IO")
        assert allowlist.is_host_allowed(" Ghcr.Io ")

    def test_namespace_check_case_insensitive(self):
        allowlist = RegistryAllowlist()
        assert allowlist.is_namespace_allowed("ORCHESTRATION-AGENT")


class TestReleasePushValidator:
    """End-to-end validation pipeline tests."""

    def setup_method(self):
        self.validator = ReleasePushValidator()

    def test_valid_target_passes(self):
        ok, err, target = self.validator.validate("ghcr.io/orchestration-agent/app:v1.0")
        assert ok is True
        assert err == ""
        assert target is not None
        assert target.host == "ghcr.io"
        assert target.namespace == "orchestration-agent"
        assert str(target) == "ghcr.io/orchestration-agent/app:v1.0"

    def test_unapproved_host_fails(self):
        ok, err, target = self.validator.validate("evil.com/namespace/img:tag")
        assert ok is False
        assert target is None
        assert "not in the approved allowlist" in err
        assert "evil.com" in err

    def test_unapproved_namespace_fails(self):
        ok, err, target = self.validator.validate("ghcr.io/attacker/img:tag")
        assert ok is False
        assert target is None
        assert "not approved" in err.lower()

    def test_bad_tag_fails_before_allowlist(self):
        """Tag validation runs before allowlist check."""
        ok, err, target = self.validator.validate("ghcr.io/orchestration-agent/img:bad tag!")
        assert ok is False
        assert "Tag validation failed" in err

    def test_empty_ref_fails(self):
        ok, err, target = self.validator.validate("")
        assert ok is False
        assert "Cannot parse" in err

    def test_validated_targets_accumulate(self):
        self.validator.validate("ghcr.io/orchestration-agent/a:1")
        self.validator.validate("ghcr.io/orchestration-agent/b:2")
        assert len(self.validator.validated_targets) == 2

    def test_failed_validation_not_recorded(self):
        self.validator.validate("evil.com/ns/img:tag")
        assert len(self.validator.validated_targets) == 0

    def test_batch_validation_mixed(self):
        refs = [
            "ghcr.io/orchestration-agent/good:v1",
            "evil.com/bad/img:tag",
            "docker.io/orchestration-agent/also-good:latest",
        ]
        passed, errors = self.validator.validate_batch(refs)
        assert len(passed) == 2
        assert len(errors) == 1


class TestRegistryTarget:
    """Test RegistryTarget data class."""

    def test_image_ref_format(self):
        target = RegistryTarget(
            host="ghcr.io",
            namespace="orchestration-agent",
            image="app",
            tag="v2.0",
        )
        assert target.image_ref() == "ghcr.io/orchestration-agent/app:v2.0"

    def test_str_representation(self):
        target = RegistryTarget(host="h", namespace="ns", image="img", tag="t")
        assert str(target) == "h/ns/img:t"

    def test_frozen_immutable(self):
        target = RegistryTarget(host="h", namespace="ns", image="img", tag="t")
        try:
            target.host = "changed"  # type: ignore[misc]
            assert False, "Should be frozen"
        except AttributeError:
            pass


class TestBuildReleaseSummary:
    """Test release summary generation."""

    def test_empty_targets(self):
        result = build_release_summary([])
        assert "No release targets" in result

    def test_single_target(self):
        targets = [RegistryTarget("ghcr.io", "orchestration-agent", "app", "v1")]
        result = build_release_summary(targets)
        assert "ghcr.io/orchestration-agent/app:v1" in result
        assert "Total: 1" in result

    def test_multiple_targets(self):
        targets = [
            RegistryTarget("ghcr.io", "orchestration-agent", "app", "v1"),
            RegistryTarget("docker.io", "orchestration-agent", "worker", "latest"),
        ]
        result = build_release_summary(targets)
        assert "✓" in result or "ok" in result.lower() or "app" in result
        assert "Total: 2" in result

    def test_no_secrets_in_summary(self):
        """Summary must never contain tokens or passwords."""
        targets = [RegistryTarget("ghcr.io", "ns", "img", "tag")]
        result = build_release_summary(targets)
        # Only contains registry metadata, no credentials
        assert "password" not in result.lower()
        assert "token" not in result.lower()
        assert "secret" not in result.lower()


class TestCustomAllowlistWithValidator:
    """Test validator with custom allowlist configuration."""

    def test_custom_hosts_only(self):
        allowlist = RegistryAllowlist(
            allowed_hosts=frozenset({"internal-registry.local"}),
            allowed_namespaces=frozenset({"deploy"}),
        )
        validator = ReleasePushValidator(allowlist=allowlist)

        ok, _, target = validator.validate("internal-registry.local/deploy/app:v1")
        assert ok is True
        assert target is not None

        # Default host should now fail
        ok2, _, _ = validator.validate("ghcr.io/deploy/app:v1")
        assert ok2 is False

    def test_docker_io_alternative_namespace(self):
        """docker.io with a non-default namespace should fail."""
        validator = ReleasePushValidator()
        ok, err, _ = validator.validate("docker.io/unknown-ns/img:tag")
        assert ok is False
        assert "not approved" in err.lower()


# 2026-05-24T10:00:00 update
